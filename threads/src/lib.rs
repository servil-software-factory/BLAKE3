//! `blake3-servil-multithreaded` adds multithreaded hashing, `std::io`
//! adapters, owning batches, and the streaming [`throughput::Pipeline`] on top
//! of [`blake3_servil_core`] (re-exported here whole), implementing the
//! mathematical [C2SP BLAKE3 specification][BLAKE3] (formalized in Lean 4 in
//! `c2sp/BLAKE3/`).
//!
//! Programs that only need single-threaded hashing depend on
//! [`blake3_servil_core`] directly.
//!
//! See [`# Contract`](#contract) below for everything this crate promises
//! callers — and what stays internal.
//!
//! # Examples
//!
//! ```
//! # fn main() -> Result<(), Box<dyn std::error::Error>> {
//! // Once per process, before any other call (see Startup self-test).
//! blake3_servil_multithreaded::initialize();
//!
//! // Hash an input all at once.
//! let hash1 = blake3_servil_multithreaded::convenience::hash(b"foobarbaz");
//!
//! // Hash an input incrementally.
//! let mut hasher = blake3_servil_multithreaded::convenience::Hasher::new(blake3_servil_multithreaded::Mode::Plain);
//! hasher.update(b"foo");
//! hasher.update(b"bar");
//! hasher.update(b"baz");
//! // finalize leaves the Hasher as it is: more updates may follow it.
//! let hash2 = hasher.finalize();
//! assert_eq!(hash1, hash2);
//!
//! // Extended output. OutputReader also implements Read and Seek.
//! let mut output = [0; 1000];
//! let mut hasher = blake3_servil_multithreaded::convenience::Hasher::new(blake3_servil_multithreaded::Mode::Plain);
//! hasher.update(b"foobarbaz");
//! let mut output_reader = hasher.finalize_xof();
//! output_reader.fill(&mut output);
//! assert_eq!(hash1, output[..32]);
//!
//! // Access the raw 32-byte digest.
//! assert_eq!(hash1.as_bytes().len(), blake3_servil_multithreaded::OUT_LEN);
//!
//! // Many short messages in one call: an OwnedBatch lays them out in Blocks.
//! use blake3_servil_multithreaded::{throughput::{self, OwnedBatch}, Mode};
//! let mut batch = OwnedBatch::new(64, 3);
//! for i in 0..3 {
//!     batch.set(i, &[i as u8; 64]);
//! }
//! let mut hashes = [[0u8; 32]; 3];
//! throughput::hash_many(Mode::Plain, &batch, &mut hashes);
//! assert_eq!(hashes[2], *blake3_servil_multithreaded::convenience::hash(&[2u8; 64]).as_bytes());
//! # Ok(())
//! # }
//! ```
//!
//! # Two kinds of call
//!
//! - **[`convenience`]**: one call per hash, every feature of BLAKE3 (the
//!   plain hash, the keyed hash, key derivation, extended output), any
//!   slice, the result returned, and the [`Hasher`]
//!   for a message fed in pieces. Tuned for a hash now and then, amid
//!   other work: where it helps, a call fetches its code back into the
//!   caches before it starts.
//! - **[`throughput`]**, for power users: every way this crate makes
//!   hashing fast (other cores, batches, collections), tuned for
//!   call after call: an occasional call amid other work may run slower
//!   than a convenience call would. The
//!   program takes on more of the work: inputs come as
//!   [`Block`](throughput::Block)s (64 bytes on a 64-byte boundary, so
//!   alignment is the type's), digests go into the program's places, and
//!   every call takes a [`Mode`].
//!
//! The [`Hasher`] runs on the calling thread; its
//! first update is treated as a call now and then (its code fetched first
//! where that helps), and its later updates as call after call. The
//! throughput calls that take it, [`throughput::update_multithreaded`]
//! and [`throughput::update_each`], are tuned as throughput calls.
//!
//! Start with the convenience calls; when a program needs more speed, it
//! moves to the throughput ones.
//!
//! | Your data | Call |
//! |---|---|
//! | One message in memory (now and then) | [`convenience::hash`], or for large inputs across cores [`throughput::hash_multithreaded`] |
//! | One message in memory, repeated call after call | [`throughput::hash_multithreaded`] (on `&[u8]`) or [`throughput::hash_blocks_multithreaded`] (on zero-padded [`throughput::Blocks`]) across cores, or on one thread [`throughput::TreeHasher`] (`.hash(..)`) or [`throughput::hash_blocks`] |
//! | One message arriving in pieces | [`convenience::Hasher`], or for speed [`throughput::update_multithreaded`] |
//! | Many messages of one length, in one buffer | [`throughput::hash_many_multithreaded`] over a [`throughput::Batch`] |
//! | Many 16-, 32-, or 64-byte messages (a Merkle layer's leaves or digests) | [`throughput::hash_many_multithreaded`] over [`throughput::Packed`] / `&[[u8; N]]` (compact storage; avoids refill copies in chains; full groups loaded directly on AVX-512, AVX2 [16/32 B], NEON, and SME2; short tails and SSE4.1 expand on the stack) or an owned [`throughput::OwnedBatch::new`] (note [`Batch::from_blocks`](throughput::Batch::from_blocks) requires whole-block lengths) |
//! | Many messages of different lengths, in memory | [`throughput::hash_each_multithreaded`] |
//! | Many messages arriving at once (a server's uploads) | [`throughput::Pipeline`] (`owned` for zero-copy caller-owned buffers such as `Vec<u8>` or `bytes::Bytes`, `room`/`commit` for streaming); on one thread, or holding each message's running state, [`throughput::update_each`] |
//! | Continuous stream of messages or batches (single or mixed [`Mode`]s) | [`throughput::Pipeline`] (`message` for the pipeline's default mode, `message_with` for a per-message [`Mode`]) |
//!
//! Each call returns once its hash is done, and uses other CPU cores
//! where that is faster (the forms without `multithreaded` stay on the
//! calling thread). As a current heuristic (not a frozen contract),
//! [`throughput::hash_multithreaded`] and
//! [`throughput::hash_many_multithreaded`] stay on the calling thread
//! below 512 KiB of compression-block bytes — raw input length for single
//! messages, and `count × max(64, round_up(message_len, 64))` for both
//! [`throughput::Batch`] and [`throughput::Packed<N>`] (so 8,192 messages
//! of 16, 32, or 64 bytes all equal 8,192 compressions and qualify) —
//! and at or above 512 KiB are eligible to use available worker threads
//! (batches also require at least two messages).
//!
//! Short messages hash fastest together: 1024 messages of 64 bytes in one
//! [`throughput::hash_many`] call take about a fifth of the time of 1024
//! [`convenience::hash`] calls.
//!
//! Select **keyed hashing or key derivation** with [`Mode`], supplied to
//! throughput calls and the [`Hasher`] constructor. See [Key-dependent
//! timing](#key-dependent-timing) for the key-independence contract.
//!
//! **Hashing now and then** (rather than nonstop) is slower per byte on
//! every hash function, since its code and data must come back into the
//! CPU's caches and a resting core runs slower at first: hashing 64 KiB
//! after a pause takes about three times as long as nonstop on an Apple M4
//! Max.
//!
//! **Apple M4 and later** have one matrix unit that this crate uses for
//! inputs of 16 KiB and more; when several threads of a program hash such
//! inputs at the same moment, one runs at full speed and the others at
//! about two thirds of it. The multithreaded calls share the work among
//! the cores themselves, so a program gets the most from one thread making
//! them.
//!
//! # Contract
//!
//! Everything below states what callers may rely on from `blake3-servil-multithreaded`
//! (preconditions, failure mode, timing, memory, threading, and build
//! boundaries), followed by what stays internal.
//!
//! ## Key-dependent timing
//!
//! Hashing code treats secret key bytes, including derived keys, as data:
//! they select neither branches, memory-access addresses, nor kernels.
//! For a fixed public call shape, grouped calls do the same work whether
//! their hashers' keys are equal or different. Key equality selects neither
//! groups nor temporary storage sizes.
//!
//! Public call shape includes the mode kind (plain, keyed, or key derivation),
//! message and output lengths, input layout, update boundaries, hasher indices,
//! and size hints. Dispatch may also depend on CPU features and available
//! processing resources. A batch supplied with one [`Mode`] shares a key by
//! construction. Plain mode's fixed key is public.
//!
//! This is a software-level key-independence contract. Elapsed time varies
//! with public call shape, scheduling, clock speed, and machine load. Caller
//! callbacks and I/O have their own timing properties. Applications choose
//! which lengths, modes, and operation patterns they expose to observers.
//!
//! ## Memory
//!
//! - **A [`Hasher`] is 26 KiB**; box it where that matters.
//! - **These single-threaded calls allocate nothing and make zero OS syscalls
//!   after [`initialize`]** (on 512-bit SME2 CPUs, 32 KiB+ flat walks lease a
//!   single 4 KiB-aligned 64 KiB `.bss` static workspace under a non-blocking
//!   atomic flag and fall back to bounded NEON stack scratch under contention):
//!   [`convenience::hash`], [`throughput::hash_blocks`],
//!   [`throughput::hash_many`], [`throughput::hash_each`],
//!   [`Hasher::update`](convenience::Hasher::update)
//!   and [`Hasher::finalize`](convenience::Hasher::finalize), and
//!   [`OutputReader`].
//!   [`Hasher::update_reader`](convenience::Hasher::update_reader) uses an 8 KiB
//!   stack buffer when unhinted or hinted at `< 8,192` bytes (promoting to a
//!   heap buffer once 8,192 bytes or more are read before EOF), or allocates a
//!   page-rounded heap buffer upfront when hinted at `>= 8,192` bytes (up to
//!   64 KiB unhinted / 256 KiB hinted on non-AArch64, and up to 1 MiB on
//!   AArch64 for SME2), freed when it returns.
//! - **Grouped incremental calls** use bounded stack tables and tree buffers.
//!   [`throughput::update_each`] allocates and frees nothing.
//! - **[`throughput::Pipeline`]** allocates its [`Limits`](throughput::Limits) rooms and message slots at construction, allocates nothing during steady-state message submission, hashing, and reaping on the calling thread or the workers, and frees its per-pipeline storage once the `Pipeline` and any surviving [`Room`](throughput::Room)s drop (returning only its worker-facing action ring, waker slot, and monotonic completion lines to the process free list).
//! - **[`throughput::hash_multithreaded`]** allocates nothing below 512 KiB,
//!   where it hashes on the calling thread. Above that length it keeps a list
//!   of the pieces it hands out, 56 bytes for each piece (most are of up
//!   to 128 KiB).
//!   The list is the calling thread's and stays with it:
//!   [`initialize_multithreaded`] makes 56 KiB of it ready on its own
//!   thread (1,024 pieces), a call that needs more pieces grows it, and
//!   the thread keeps it at that size (after 1 GiB on 16 CPUs without
//!   SME2, 578 KiB).
//!   A call that needs no more pieces than an earlier one on that thread
//!   allocates nothing. The pieces follow the cut and not the length
//!   alone: 1 GiB less one byte is cut into more pieces than 1 GiB.
//! - **Once per process**: the core startup self-test (stack buffers only;
//!   zero post-init syscalls or heap allocations in `blake3-servil-core`), and
//!   the pool threads started by [`initialize_multithreaded`]: `threads - 1` ordinary workers (plus one
//!   dedicated SME2 thread when `threads > 1` on a 512-bit SME2 CPU), where
//!   `None` picks the [`std::thread::available_parallelism`] estimate capped by
//!   permitted CPUs on the chosen node or process (see
//!   [`initialize_multithreaded`] for the exact count and sandbox caveats),
//!   each with the standard library's stack.
//! - **Nothing is wiped**: this crate does not clear what it held from
//!   memory, and offers no call that does. A key, the message bytes a
//!   [`Hasher`] or a Pipeline holds and the chaining values made from
//!   them stay in the value, in the copies the kernels leave on the
//!   stacks, and in the pool's and the Pipelines' storage, until
//!   something else overwrites them. The `BLAKE3-team/BLAKE3` `blake3` crate
//!   offers `Zeroize` for its types.
//!
//! ## Panics (crash-only contract)
//!
//! `blake3-servil-multithreaded` inherits `blake3-servil-core`'s crash-only contract: both
//! crates compile out of the box under `panic = "abort"` and Cargo's default
//! `panic = "unwind"`, `blake3-servil-core` carries zero unwind-cleanup logic,
//! and `catch_unwind` recovery is unsupported. A broken precondition panics
//! (aborting immediately via `fail_stop` on any guarded post-preflight
//! mutating path regardless of panic strategy), and this crate also ends the
//! whole process immediately with zero fail-stop I/O in the cases below:
//!
//! - Three breaches on a [`Pipeline`](throughput::Pipeline), since worker
//!   threads may read memory that unwinding would free or a moved-in owner
//!   or batch would be left in a half-submitted slot: dropping a `Pipeline`
//!   while its messages are still being hashed, unwinding out of
//!   [`Pipeline::scope`](throughput::Pipeline::scope) after submitting a
//!   lent slice via [`ScopedPipeline::lent`](throughput::ScopedPipeline::lent),
//!   and a panic inside `AsRef::as_ref` (for [`Pipeline::owned`](throughput::Pipeline::owned)) or
//!   [`Prepared::as_batch`](crate::throughput::Prepared::as_batch) /
//!   slot-geometry validation (for [`Pipeline::batch`](throughput::Pipeline::batch)) after the owner or
//!   batch has been moved into its slot. A server keeps active-work drops
//!   and lent-scope unwinds from happening when a client goes away: see
//!   "Giving up a message" on the Pipeline. In a child forked while such
//!   work was in flight, dropping the Pipeline or unwinding out of `scope`
//!   ends the child ([`initialize_multithreaded`]).
//! - A worker thread that the system refuses to start, and a panic on a
//!   worker thread, which speaks through the panic hook first
//!   ([`initialize_multithreaded`] tells both).
//! - A [`Waker`](core::task::Waker) of the program's that panics when it
//!   is woken, on whichever thread (the Pipeline's "Panics").
//! - A startup self-test that fails, and an x86-64 CPU without SSE4.1
//!   ([`initialize`]).
//! - A panic out of this crate's own hashing on a calling thread while
//!   workers hold that call's job: a fault of the crate's, which no
//!   input is known to cause.
//!
//! ## Startup self-test and initialization contract
//!
//! **Every program calls [`initialize`] (or [`initialize_multithreaded`])
//! once before hashing or constructing prepared hashers**: any call that loads
//! the detected platform before initialization completes (including
//! [`convenience::Hasher::new`], [`throughput::TreeHasher::new`], and
//! [`throughput::Compressor::new`]) panics, in every build, saying so.
//! **A program that makes multithreaded calls calls
//! [`initialize_multithreaded`]**: a multithreaded call before it panics (one
//! load per call).
//!
//! Call [`initialize`] once during single-threaded process startup (or under
//! caller-side synchronization); post-initialization calls are idempotent
//! no-ops, while concurrent uninitialized calls to `initialize` fail-stop
//! immediately. [`initialize_multithreaded`] coordinates concurrent startup
//! via `std::sync::OnceLock`.
//!
//! `initialize` runs a minimal "outside-the-box" self-test before the process
//! first hashes, well under a millisecond: one unified six-case chained pass
//! (~5.5 KiB total input, shared across x86-64 and AArch64) exercises the
//! scalar ALU, `.rodata` IV, active SIMD vector unit (NEON+SHA-3 / SSE4.1 /
//! AVX2 / AVX-512), and on SME2 hosts the 512-bit streaming matrix unit plus
//! live `rdsvl` check, comparing each folded result with pinned expected BLAKE3
//! digests (and checking compiled x86-64 `LZCNT`/`BMI1` features
//! on the host CPU). Individual unrolled static assembly variants are proved by
//! Z3 and verified by unit tests rather than exercised on every process start.
//! A mismatch stops the process immediately and cannot be recovered via Rust
//! panic unwinding: the fail-stop path performs no diagnostic I/O, starts no
//! threads, installs no signal handlers, and arms or disarms no timers —
//! terminating via `abort()` (`SIGABRT`) on Unix or
//! `TerminateProcess(..., 0xC000_0409)` on Windows.
//!
//! ## Build requirements
//!
//! `blake3-servil-multithreaded` requires the standard library (for its worker pool,
//! `std::io` adapters, and owning `Batch`/`Packed` storage; it has no `std`
//! Cargo feature). For `#![no_std]` with zero `alloc` or bare-metal
//! `x86_64-unknown-none` / `aarch64-unknown-none`, use `blake3-servil-core`
//! directly.
//!
//! All kernels are assembled directly by `rustc` via
//! `core::arch::global_asm!` (no external C compiler or `cc` build dependency
//! is required for the Rust libraries). This crate runs its assembly or not at
//! all: for portable Rust or other targets, use
//! [`BLAKE3-team/BLAKE3`](https://github.com/BLAKE3-team/BLAKE3).
//!
//! ## What stays internal
//!
//! Pre-1.0 Rust APIs may change between minor versions. Internal worker
//! scheduling heuristics, kernel selection, scratch buffer sizing, private
//! modules, and panic message wording are internal implementation details
//! rather than part of the caller contract.
//!
//! [BLAKE3]: https://c2sp.org/BLAKE3

pub use blake3_servil_core::{BLOCK_LEN, BUILD_VERSION, CHUNK_LEN, ContextKey, Hash, KEY_LEN, Mode, OUT_LEN, initialize};

mod block;
mod io;
mod wrappers;

pub(crate) use wrappers::Hasher;
pub use wrappers::OutputReader;

/// The convenience API: one call per hash, every feature of BLAKE3, and a
/// [`Hasher`] with [`Hasher::update_reader`] and [`std::io::Write`].
pub mod convenience {
    pub use crate::wrappers::Hasher;
    pub use blake3_servil_core::convenience::{hash, hash_with};

    use crate::{Mode, OutputReader};

    /// The extended output of `input` in `mode`: an [`OutputReader`] that
    /// gives as many bytes as the program reads and implements `Read` and `Seek`.
    #[inline]
    pub fn hash_xof(mode: Mode<'_>, input: &[u8]) -> OutputReader {
        OutputReader::from_core(blake3_servil_core::convenience::hash_xof(mode, input))
    }
}

pub(crate) use blake3_servil_core::__private::{Sme2Turn, assert_slots, has_sme2};
#[cfg(test)]
pub(crate) fn slot_len(len: usize) -> usize {
    len.checked_next_multiple_of(BLOCK_LEN).expect("batch slot length overflow").max(BLOCK_LEN)
}

mod sync;
use sync::{action_ring_sync, finish_sync, park_sync, pipeline_sync, waker_sync};

mod action_ring;
mod aligned;
mod finish;
mod lanes;
mod park;
mod pipeline;
mod pipeline_wire;
mod sme2_park;
mod waker;

#[cfg(test)]
mod forms_test;
/// The tests' helpers, the core's own file: this crate's tests use the
/// same messages, fixed values and guard pages.
#[cfg(test)]
#[path = "../../src/test_support.rs"]
#[allow(dead_code)] // Some serve the core's tests alone.
pub(crate) mod test;

/// A kind of path a call of this crate's ran, for its tests (the core
/// has its own record).
#[derive(Clone, Copy)]
#[allow(dead_code)]
pub(crate) enum Ran {
    Pool = 1,
    EqualMembers = 4,
    MemberAlone = 8,
    GroupedMembers = 16,
}
#[cfg(test)]
std::thread_local! {
    pub(crate) static RAN: core::cell::Cell<u32> = const { core::cell::Cell::new(0) };
}
#[inline(always)]
#[allow(dead_code)]
pub(crate) fn ran(kind: Ran) {
    #[cfg(test)]
    RAN.with(|r| r.set(r.get() | kind as u32));
    let _ = kind;
}

/// [`initialize`], and start the threads that the multithreaded calls
/// use: every program that makes such calls calls this once,
/// before them, in place of `initialize`. It starts `threads - 1` workers,
/// and each multithreaded call hashes on its calling thread and the
/// workers (calls made at once share the workers), and on CPUs with SME2
/// (Apple M4) the SME2 thread too. `None` uses the available logical CPUs,
/// limited on Linux to the allowed CPUs of one memory node (below). With
/// 1, calls hash on their calling
/// thread alone: no workers start, nor the SME2 thread. Otherwise it
/// starts the first worker and returns; the first worker starts the others
/// (each 20-30 us on Linux x86-64), and calls run on the workers started
/// so far. The
/// threads wait asleep whenever no call has work for them (their memory:
/// see [Memory](crate#memory)). Later calls return at once, and must ask
/// for the same number: another `Some` panics. A panic on a worker thread
/// (a bug in this crate, or a waker of the program's that panics when a
/// worker wakes it) ends the process, once the process's panic hook has
/// returned (the standard one prints the panic's message, and waits
/// where standard error does not take it), rather than leaving the call
/// that waits for that worker's piece waiting forever. A worker thread
/// that the system refuses to start ends the process too, for the same
/// reason, with one line on standard error: a limit on the process's
/// threads (`RLIMIT_NPROC`, a container's `pids.max`) or a lack of
/// memory can refuse one. The first worker is started by this call and
/// the others by the first worker, so the end can come shortly after
/// this call has returned, and the program cannot catch it: one that
/// runs under such a limit passes a count of threads that fits.
///
/// `None` counts logical CPUs, so on a CPU with SMT (Hyper-Threading) both
/// threads of each core, and that is the faster default. On an EPYC 9255,
/// the 16-input kernels leave much of a core waiting on its loads, and a
/// core's second thread fills that time: two threads hash 1.4-1.7 times
/// what one does, as with `BLAKE3-team/BLAKE3`. The 32-input AVX-512 kernel
/// (Linux) keeps a core busier on its own, so a second thread adds less
/// (1.1-1.3 times); even so, on 1 GiB 24 threads, one a core, took 4-14%
/// longer than 48. A thread slowed by the other thread on its core, by an
/// efficiency core or by another program takes fewer of a call's pieces,
/// and the pieces shrink toward the end of the input, so the slowest thread
/// finishes holding a small one. To leave CPUs to other work, pass fewer
/// threads. The count is also the one setting for energy against speed:
/// every thread started may be woken by a call, and while a `Pipeline` is
/// open one that finds no work looks for 5 us before it sleeps.
///
/// On Linux where the node topology is available and the system allows
/// it, workers stay on one memory node: the node of the initializing
/// thread's CPU or, where another node holds at least twice as many of
/// the CPUs that thread is allowed, the node that holds the most of
/// them. (The CPUs a
/// process is allowed need not lie evenly over the nodes, and its first
/// thread may start on a node that has one of them.)
/// On a machine with more than one last-level cache, each worker is kept
/// to a cache within that node.
/// A call wakes workers under its own cache first where it has any there.
/// Calling threads keep their own affinity and their buffer placement,
/// the initializing thread too: it may run on another node than the
/// workers.
/// To do this, on a Linux machine with more than one memory node, the
/// call reads the nodes' CPUs from `/sys/devices/system`, and the first
/// worker binds itself to the chosen node's with `sched_setaffinity`
/// before it starts the others, which inherit them (the SME2 thread
/// binds itself too).
/// All of this is for speed, and no call's result rests on it: what the
/// system does not tell or allow is left undone, each part by itself,
/// and the calls work as anywhere. Where the system shows no list of
/// memory nodes, or keeps from the process that list, the node of the
/// initializing CPU, that node's CPUs or the thread's own (a sandbox
/// may), or shows parts that do not agree (a node that is not online,
/// or does not hold its CPU), no node is chosen, and the workers start
/// with the initializing thread's CPUs. Another node is taken in place
/// of the initializing CPU's only where what the system shows of that
/// node agrees in the same way. Where it refuses a thread's
/// binding, to the node or later to a cache, that thread keeps the CPUs
/// it has. (A pool of one thread asked for by number,
/// `NonZeroUsize::new(1)`, has no workers: it reads no topology and
/// binds nothing.)
/// For each kind and size of call under 256 MiB, a caller with local
/// workers learns whether they or all the workers finish sooner.
///
/// The count `None` takes is the standard library's estimate
/// ([`std::thread::available_parallelism`], or 1 where it gives none)
/// capped by the thread's allowed CPUs (reading `/proc/thread-self/status`
/// on Linux when `sched_getaffinity` is refused) and, where a node is
/// chosen, by the node's allowed CPUs. It is taken before any thread is
/// bound, and a binding refused afterwards does not change it. Where the
/// system hides both `sched_getaffinity` and `/proc/thread-self/status`,
/// the estimate can still be as many as the machine has online: a program
/// kept to fewer CPUs there does better to pass its number. A request for
/// `n` threads starts `n - 1` workers whether or not the node, or the
/// process, has `n` CPUs.
///
/// Several programs each with a full pool share the machine without
/// trouble, and unevenly. On an i7-12700K (20 CPUs), N programs each
/// streaming 64 KiB messages hashed 26 GB/s alone, 37-41 together at 2
/// to 10, and 21-28 at 20 to 80 (400 to 1600 threads): the machine's
/// total holds, and oversubscription costs it 31% at one program a core
/// and 48% at four. What each program gets is the OS's choice among
/// equal threads: at 20 programs the luckiest got 2.6 times the
/// unluckiest, at 80, 8 times (bench-hashes #116, November 2026). A
/// program that needs a predictable share beside others sizes its pool
/// to its share of the machine.
///
/// The threads are this process's: fork before starting threads, or `exec` in
/// the child and initialize in the new process (POSIX restricts a pre-`exec`
/// child of a multithreaded process to async-signal-safe calls; this library's
/// fork guard does not make Rust allocation, TLS, or unwinding async-signal-safe).
/// As a diagnostic in a child forked after the pool started, every multithreaded
/// call and every new [`Pipeline`](throughput::Pipeline) panics, saying so (the
/// child has no pool workers). A Pipeline made before the fork is not to be used
/// in the child: its calls panic the same way once one needs a worker, including
/// while waiting for a free group or piece node when work was in flight at the
/// fork. Nor is it to be dropped there with work in flight at the fork, which
/// the child never sees finished: that drop, or unwinding out of
/// [`Pipeline::scope`](throughput::Pipeline::scope) after submitting a
/// lent slice, stops the child (a child that leaves by `_exit` or `exec`
/// runs neither).
///
/// Each thread that makes multithreaded calls keeps a little pool storage for
/// them (its piece cut, its job record, and — for pooled tree calls — its
/// chaining-value scratch; the two 1,024-piece vectors take 56 KiB together,
/// plus the job record), grown on its first pooled call of that kind and on
/// the first call that outgrows it, and otherwise untouched: a pooled call
/// whose pieces fit in its thread's existing piece cut (and, for pooled tree
/// calls including large items in [`hash_each_multithreaded`](throughput::hash_each_multithreaded),
/// its existing chaining-value scratch) does not grow the pool's scratch.
/// Batch jobs and the small-item pass of `hash_each_multithreaded` do not grow
/// the pool's chaining-value vector (small-item / single-thread `hash_each`
/// uses bounded stack waves in `blake3-servil-core`). This
/// call prepares the calling thread's pool storage for up to 1,024 pieces;
/// a call from an unprepared thread prepares its own on first use.
///
/// ```
/// blake3_servil_multithreaded::initialize_multithreaded(None);
/// let message = vec![0u8; 1 << 20];
/// let hash = blake3_servil_multithreaded::throughput::hash_multithreaded(blake3_servil_multithreaded::Mode::Plain, &message);
/// assert_eq!(hash, blake3_servil_multithreaded::convenience::hash(&message));
/// ```
pub fn initialize_multithreaded(threads: Option<core::num::NonZeroUsize>) {
    static STARTED: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    let started = *STARTED.get_or_init(|| {
        initialize();
        lanes::initialize(threads)
    });
    lanes::prepare_thread();
    if let Some(threads) = threads {
        assert_eq!(
            started,
            threads.get(),
            "blake3-servil: the multithreaded calls were started with {started} threads; initialize_multithreaded cannot change that to {threads}"
        );
    }
}

/// Internal test hooks for `blake3-servil-multithreaded`'s own integration tests.
/// Undocumented and unstable.
///
/// Retired scattered hidden items are no longer public on `blake3-servil-multithreaded`:
/// ```compile_fail,E0425
/// let _ = blake3_servil_multithreaded::__all_workers_parked();
/// ```
/// ```compile_fail,E0425
/// let _ = blake3_servil_multithreaded::__is_forked();
/// ```
/// ```compile_fail,E0599
/// use blake3_servil_multithreaded::throughput::Batch;
/// let _ = Batch::in_place;
/// ```
/// ```compile_fail,E0624
/// use blake3_servil_multithreaded::throughput::TreeHasher;
/// let _ = TreeHasher::subtree_cv_under;
/// ```
/// ```compile_fail,E0624
/// use blake3_servil_multithreaded::throughput::TreeHasher;
/// let _ = TreeHasher::try_hash_group;
/// ```
///
/// Retired 0.19.0 public API items must no longer compile:
/// ```compile_fail
/// use blake3_servil_multithreaded::{Mode, throughput::TreeHasher};
/// let th = TreeHasher::new(Mode::Plain);
/// let mut out = [[0u8; 16]; 1];
/// th.hash_many_trunc16(&[[0u8; 32]; 1][..], &mut out);
/// ```
/// ```compile_fail
/// use blake3_servil_multithreaded::{Mode, throughput::TreeHasher};
/// let th = TreeHasher::new(Mode::Plain);
/// let mut out = [[0u8; 16]; 1];
/// th.compress_chains_24_addr8_trunc16(&[[0u8; 16]], &[0], 1, &mut out);
/// ```
/// ```compile_fail
/// use blake3_servil_multithreaded::{Mode, throughput::TreeHasher};
/// let th = TreeHasher::new(Mode::Plain);
/// let _ = th.find_counter_range_at(&[0u8; 32], 0, 1, 0, 0);
/// ```
/// ```compile_fail
/// use blake3_servil_multithreaded::throughput::TreeHasher;
/// let _ = TreeHasher::root_output;
/// ```
/// ```compile_fail,E0624
/// use blake3_servil_multithreaded::{Mode, throughput::TreeHasher};
/// let _ = TreeHasher::new(Mode::Plain).subtree_halves(1, 0, &[0; 2048]);
/// ```
/// ```compile_fail,E0599
/// use blake3_servil_multithreaded::convenience::Hasher;
/// let _ = Hasher::update_with;
/// ```
#[doc(hidden)]
pub mod __private {
    /// Whether every worker of the multithreaded calls' pool is parked (false
    /// before [`crate::initialize_multithreaded`]).
    pub fn all_workers_parked() -> bool {
        crate::lanes::all_workers_parked()
    }

    /// Whether the process-wide `pthread_atfork` child handler has marked this
    /// process as a child forked after the pool started worker threads.
    pub fn is_forked() -> bool {
        crate::lanes::is_forked()
    }
}

/// The throughput API: the core's, the owning batch helpers, and the calls that use other cores.
pub mod throughput {
    pub use crate::block::{Batch, Block, Blocks, OwnedBatch, Packed, PipelineBatch, Prepared};
    pub use crate::pipeline::{Event, Limits, Message, Pipeline, ROOM_LEN, Room, ScopedPipeline, block_on};
    pub use blake3_servil_core::throughput::{
        Compressor, Cv, LastCv, MerklePaths, TreeHasher, hash_blocks, hash_each, hash_each_slices, hash_many, hash_many_keyed_one, left_len, level_of,
    };

    use crate::{Hash, Hasher, Mode, OUT_LEN};

    /// Hash a [`std::io::Read`] stream in `mode`, eligible to use the worker
    /// pool when beneficial.
    ///
    /// When `length_hint` is `Some(n)` with `n >= 256 KiB` and worker threads
    /// are available, streams `read(2)` directly through a right-sized
    /// [`Pipeline`] (`4..=32` rooms) at `t = 0` so I/O overlaps with parallel
    /// multi-core hashing. Smaller hinted streams (`< 256 KiB`) use the
    /// single-threaded hinted reader path, while unhinted streams start on the
    /// zero-alloc 8 KiB stack buffer and promote large inputs progressively via
    /// [`update_multithreaded`]. `length_hint` is never trusted for correctness
    /// (inaccurate hints still produce the exact BLAKE3 digest).
    ///
    /// # Panics
    ///
    /// Panics if [`initialize_multithreaded`](crate::initialize_multithreaded)
    /// has not been called or if the pool was invalidated by `fork()`. If
    /// `reader.read` panics while pool workers are hashing an earlier buffer,
    /// the process terminates immediately via crash-only `fail_stop` (never
    /// leaving a worker reading freed storage).
    ///
    /// ```
    /// # blake3_servil_multithreaded::initialize_multithreaded(None);
    /// use blake3_servil_multithreaded::{Mode, convenience, throughput};
    /// let data = vec![5u8; 512 * 1024];
    /// let got = throughput::hash_reader_multithreaded(Mode::Plain, &data[..], Some(data.len() as u64)).unwrap();
    /// assert_eq!(got, convenience::hash(&data));
    /// ```
    pub fn hash_reader_multithreaded(mode: Mode<'_>, reader: impl std::io::Read, length_hint: Option<u64>) -> std::io::Result<Hash> {
        crate::lanes::require();
        crate::io::hash_reader_mt(mode, reader, length_hint)
    }

    /// Feed each piece to its [`Hasher`], hashing full staged groups together across hashers.
    #[inline]
    pub fn update_each(hashers: &mut [Hasher], pieces: &[(usize, &[u8])]) {
        blake3_servil_core::throughput::update_each(Hasher::as_core_slice_mut(hashers), pieces);
    }

    /// The hash of each hasher in `hashers`, resetting each finished [`Hasher`].
    ///
    /// Accepts `&mut [Hasher]`, `&mut [&mut Hasher]`, or `&mut [Box<Hasher>]`.
    #[inline]
    pub fn finalize_each<H: core::borrow::BorrowMut<Hasher>>(hashers: &mut [H], out: &mut [[u8; OUT_LEN]]) {
        assert_eq!(hashers.len(), out.len(), "one digest per message named");
        const WINDOW: usize = 128;
        use core::mem::MaybeUninit;
        for (h_chunk, o_chunk) in hashers.chunks_mut(WINDOW).zip(out.chunks_mut(WINDOW)) {
            let n = h_chunk.len();
            let mut refs: [MaybeUninit<&mut blake3_servil_core::convenience::Hasher>; WINDOW] = [const { MaybeUninit::uninit() }; WINDOW];
            for (slot, item) in refs[..n].iter_mut().zip(h_chunk.iter_mut()) {
                slot.write(item.borrow_mut().as_mut());
            }
            // Sound: every slot in `refs[..n]` was initialized above with a unique
            // `&mut blake3_servil_core::convenience::Hasher` borrowed from `h_chunk`.
            let refs_slice = unsafe { core::slice::from_raw_parts_mut(refs.as_mut_ptr().cast::<&mut blake3_servil_core::convenience::Hasher>(), n) };
            blake3_servil_core::throughput::finalize_each(refs_slice, o_chunk);
        }
    }

    /// [`Hasher::update`](crate::convenience::Hasher::update), eligible to use
    /// other CPU cores above the split threshold (512 KiB per eligible aligned
    /// subtree, an implementation heuristic): always the same digest as
    /// single-threaded `update`. Shorter updates hash on the calling thread.
    /// One `Hasher` may take both calls. The program calls
    /// [`initialize_multithreaded`](crate::initialize_multithreaded) first.
    ///
    /// # Panics
    ///
    /// Panics if [`initialize_multithreaded`](crate::initialize_multithreaded)
    /// has not been called, if the pool was invalidated by `fork()`, or if the
    /// cumulative input length exceeds `2^64 - 1` bytes.
    ///
    /// ```
    /// # blake3_servil_multithreaded::initialize_multithreaded(None);
    /// use blake3_servil_multithreaded::{Mode, convenience::Hasher, throughput};
    /// let input = vec![7u8; 3 << 20];
    /// let mut hasher = Hasher::new(Mode::Plain);
    /// for piece in input.chunks(64 * 1024) {
    ///     throughput::update_multithreaded(&mut hasher, piece);
    /// }
    /// assert_eq!(hasher.finalize(), blake3_servil_multithreaded::convenience::hash(&input));
    /// ```
    #[inline]
    pub fn update_multithreaded<'h>(hasher: &'h mut Hasher, input: &[u8]) -> &'h mut Hasher {
        crate::lanes::require();
        // The short path first and inline, matching `hash_multithreaded`,
        // `hash_blocks_multithreaded`, and `hash_many_multithreaded`: below
        // `MIN_SPLIT_LEN - STAGE_LEN` (`496 KiB`, since `STAGE_LEN <= 16 KiB`
        // on every target), `stage.len() + input.len()` can never reach
        // `MIN_SPLIT_LEN`, so jump directly to `Hasher::update` without an
        // out-of-line hop through `update_with_internal` or cold vtable
        // materialization of `&lanes::subtree_halves`.
        if input.len() < crate::lanes::MIN_SPLIT_LEN - 16 * crate::CHUNK_LEN {
            return hasher.update(input);
        }
        hasher.update_with_internal(input, crate::lanes::MIN_SPLIT_LEN, &crate::lanes::subtree_halves)
    }

    /// [`hash_many`], eligible to use other CPU cores above the split
    /// threshold: always the same digests as single-threaded `hash_many`.
    ///
    /// ```
    /// # blake3_servil_multithreaded::initialize_multithreaded(None);
    /// use blake3_servil_multithreaded::Mode;
    /// let mut leaves = blake3_servil_multithreaded::throughput::OwnedBatch::new(256, 4096);
    /// (0..4096).for_each(|i| leaves.set(i, &[7u8; 256]));
    /// let mut hashes = vec![[0u8; 32]; 4096];
    /// blake3_servil_multithreaded::throughput::hash_many_multithreaded(Mode::Plain, &leaves, &mut hashes);
    /// assert!(hashes.iter().all(|h| h == blake3_servil_multithreaded::convenience::hash(&[7u8; 256]).as_bytes()));
    /// ```
    ///
    /// **Speed**: below 512 KiB of compression-block bytes (`count × max(64,
    /// round_up(message_len, 64))` for both [`Batch`] and [`Packed<N>`], so
    /// 4,096 × 36 B stays serial while 8,192 × 16 B, 32 B, 36 B, or 64 B all
    /// qualify; an implementation heuristic, not a frozen contract), or with
    /// fewer than two messages, it runs on the calling thread at
    /// [`hash_many`]'s speed. Larger batches are eligible to use available
    /// worker threads (on an Apple M4 Max, 64-byte messages from about 10
    /// down to 3 ns each). It shares the cores with other callers as
    /// [`hash_multithreaded`] does.
    // Inlined, so a constant mode folds to its constants (as
    // convenience::hash is: no mode stored for the call to read).
    #[inline(always)]
    pub fn hash_many_multithreaded<P: Prepared + ?Sized>(mode: Mode, batch: &P, out: &mut [[u8; OUT_LEN]]) {
        crate::lanes::require();
        let batch = batch.as_batch();
        // The short path first and inline, so a small batch costs what
        // hash_many costs (which checks its length against the digests);
        // everything the pool needs is behind the call after. The admission
        // gate counts at least one 64-byte compression per message so
        // Packed<16>/Packed<32> enter the pool at 8,192 messages like Batch;
        // once admitted, hash_many_over_pool keeps its storage-based piece cut.
        if out.len() < 2 || out.len().saturating_mul(batch.slot().max(crate::BLOCK_LEN)) < crate::lanes::MIN_SPLIT_LEN {
            return hash_many(mode, &batch, out);
        }
        // Check the output count against the whole batch before taking
        // `batch.part(0..out.len())`, which would otherwise silently hash a
        // prefix when `out` is too short.
        assert_eq!(Some(batch.bytes().len()), batch.slot().checked_mul(out.len()), "input holds one slot per output");
        let (kind, key, ctx_key) = crate::lanes::parts(mode);
        crate::lanes::hash_many_in(kind, key, ctx_key, batch.part(0..out.len()), out);
    }

    /// [`convenience::hash_with`](crate::convenience::hash_with), eligible to
    /// use other CPU cores above the split threshold: always the same
    /// [`Hash`](struct@Hash) as single-threaded hashing, accepting any `&[u8]`
    /// slice directly without block alignment or padding.
    ///
    /// ```
    /// # blake3_servil_multithreaded::initialize_multithreaded(None);
    /// use blake3_servil_multithreaded::{Mode, throughput};
    /// let message = vec![0u8; 1 << 20];
    /// let hash = throughput::hash_multithreaded(Mode::Plain, &message);
    /// assert_eq!(hash, blake3_servil_multithreaded::convenience::hash(&message));
    /// ```
    ///
    /// **Speed**, on an Apple M4 Max (16 cores): below 512 KiB (an
    /// implementation heuristic, not a frozen contract) it hashes on the
    /// calling thread, at [`convenience::hash_with`](crate::convenience::hash_with)'s
    /// speed; from 512 KiB it is eligible to
    /// use available worker threads too: about 14 GB/s at 1 MiB, 21 GB/s
    /// at 4 MiB, and 26 to 29 GB/s from 16 MiB, 2 to 5 times
    /// [`hash`](crate::convenience::hash). Idle workers park between calls
    /// and use no CPU once parked.
    ///
    /// **Several callers at once**: calls from several threads of one program
    /// share the cores in turn, each getting a fair part; a call that finds the
    /// cores all busy hashes on its own thread, at [`hash`](crate::convenience::hash)'s speed.
    ///
    /// **CPUs with performance and efficiency cores** (Intel's since Alder
    /// Lake): a multithreaded call or stream uses every core, and afterwards
    /// the OS sometimes leaves the calling thread on an efficiency core for a
    /// while, where single-threaded hashing runs at about half speed (AVX2's
    /// 256-bit operations run as two halves there). Measured on an i7-12700K
    /// under Linux 7.0: beside nonstop multithreaded streams, 7% of 16 KiB
    /// single-threaded hashes ran partly on an efficiency core, 2.2 times
    /// slower, about 6% on their average. A program that alternates the two
    /// and needs its single-threaded speed steady can keep that thread on the
    /// performance cores (`sched_setaffinity` on Linux).
    ///
    /// # Panics
    ///
    /// Panics if called before [`initialize_multithreaded`](crate::initialize_multithreaded).
    // Inlined, so a constant mode folds to its constants (as
    // convenience::hash is: no mode stored for the call to read).
    #[inline]
    pub fn hash_multithreaded(mode: Mode, input: &[u8]) -> Hash {
        crate::lanes::require();
        // The short path first and inline, so a small input costs what
        // hash costs; everything the pool needs is behind the call after.
        if input.len() < crate::lanes::MIN_SPLIT_LEN {
            // On AArch64, keep >= 32 KiB on `TreeHasher::hash` (no cold
            // kernel-code prefetch); below that threshold (and for every
            // `< MIN_SPLIT_LEN` input on x86-64, where `convenience` does no
            // prefetch), delegate directly to `convenience::hash` / `hash_with`
            // so `hash_multithreaded` shares the same compact cold entry point
            // as single-threaded hashing with no `Domain` copy or duplicated
            // inlined `chunk_root` code.
            #[cfg(target_arch = "aarch64")]
            if input.len() >= 32 * 1024 {
                return TreeHasher::new(mode).hash(input);
            }
            return match mode {
                Mode::Plain => blake3_servil_core::convenience::hash(input),
                _ => blake3_servil_core::convenience::hash_with(mode, input),
            };
        }
        let (kind, key, ctx_key) = crate::lanes::parts(mode);
        crate::lanes::hash_in(kind, key, ctx_key, input)
    }

    /// [`hash_blocks`], using other CPU cores for inputs of 512 KiB or more
    /// and returning the same digest.
    ///
    /// Use [`hash_multithreaded`] when you hold a plain `&[u8]`; use
    /// `hash_blocks_multithreaded` when you already hold zero-padded
    /// [`Blocks`] and want to skip copying a partial final block on short
    /// (`<= 1 KiB`) inputs while still splitting large inputs across the pool.
    ///
    /// ```
    /// # blake3_servil_multithreaded::initialize_multithreaded(None);
    /// use blake3_servil_multithreaded::{Mode, throughput::{self, Block, Blocks}};
    /// let mut buf = vec![Block([0x5a; 64]); 1];
    /// let blocks = Blocks::from_mut(&mut buf, 32);
    /// assert_eq!(
    ///     throughput::hash_blocks_multithreaded(Mode::Plain, blocks),
    ///     throughput::hash_blocks(Mode::Plain, blocks),
    /// );
    /// ```
    ///
    /// # Panics
    ///
    /// Panics if called before [`initialize_multithreaded`](crate::initialize_multithreaded).
    #[inline]
    pub fn hash_blocks_multithreaded(mode: Mode, input: Blocks<'_>) -> Hash {
        crate::lanes::require();
        if input.len() < crate::lanes::MIN_SPLIT_LEN {
            return blake3_servil_core::throughput::hash_blocks(mode, input);
        }
        let (kind, key, ctx_key) = crate::lanes::parts(mode);
        crate::lanes::hash_in(kind, key, ctx_key, input.as_bytes())
    }

    /// [`hash_each`], using other CPU cores for collections whose small items
    /// total 512 KiB or more (and for individual items of 512 KiB or more, as
    /// [`hash_multithreaded`] does), returning the same digests.
    /// Requires `out.len() == items.len()`.
    ///
    /// ```
    /// # blake3_servil_multithreaded::initialize_multithreaded(None);
    /// use blake3_servil_multithreaded::{Mode, throughput::{self, Block, Blocks}};
    /// let mut storage: Vec<Vec<Block>> = (0..100).map(|i| vec![Block([i as u8; 64]); (1000 * i as usize).div_ceil(64)]).collect();
    /// let items: Vec<Blocks<'_>> = storage.iter_mut().enumerate().map(|(i, b)| Blocks::from_mut(b, 1000 * i)).collect();
    /// let (mut a, mut b) = (vec![[0u8; 32]; 100], vec![[0u8; 32]; 100]);
    /// throughput::hash_each_multithreaded(Mode::Plain, &items, &mut a);
    /// throughput::hash_each(Mode::Plain, &items, &mut b);
    /// assert_eq!(a, b);
    /// ```
    pub fn hash_each_multithreaded(mode: Mode, items: &[Blocks<'_>], out: &mut [[u8; OUT_LEN]]) {
        crate::lanes::require();
        assert_eq!(items.len(), out.len(), "one digest per item");
        let tree = TreeHasher::new(mode);
        let total_bytes: u128 = items.iter().map(|i| i.len() as u128).sum();
        let alone_len = crate::lanes::each_alone_len(total_bytes);
        // Only pull items >= `alone_len` (both >= `MIN_SPLIT_LEN` and at least
        // one thread's fair share of the collection) out for whole-pool tree
        // hashing; smaller items (including medium-large items like 768 KiB in
        // a 35 MiB collection) hash concurrently in the single collection pass.
        let pooled_bytes: u128 = items.iter().map(|i| if i.len() >= alone_len { 0 } else { i.len() as u128 }).sum();
        if pooled_bytes < crate::lanes::MIN_SPLIT_LEN as u128 {
            crate::lanes::hash_each_under(&tree, items, alone_len, out);
        } else {
            crate::lanes::hash_each(&tree, items, pooled_bytes, alone_len, out);
        }
        for (item, out) in items.iter().zip(out.iter_mut()) {
            if item.len() >= alone_len {
                *out = *crate::lanes::hash_over_pool(&tree, item.as_bytes()).as_bytes();
            }
        }
    }

    /// [`hash_each_slices`], using other CPU cores for collections whose small
    /// items sum to at least 128 KiB and for each item of 128 KiB or more.
    ///
    /// Shares the same cross-message SIMD and work-stealing scheduling as
    /// [`hash_each_multithreaded`] without requiring 64-byte-aligned,
    /// zero-padded [`Blocks`].
    ///
    /// # Panics
    ///
    /// If `out.len() != items.len()`.
    pub fn hash_each_slices_multithreaded(mode: Mode, items: &[&[u8]], out: &mut [[u8; OUT_LEN]]) {
        crate::lanes::require();
        assert_eq!(items.len(), out.len(), "one digest per item");
        let tree = TreeHasher::new(mode);
        let total_bytes: u128 = items.iter().map(|i| i.len() as u128).sum();
        let alone_len = crate::lanes::each_alone_len(total_bytes);
        let pooled_bytes: u128 = items.iter().map(|i| if i.len() >= alone_len { 0 } else { i.len() as u128 }).sum();
        if pooled_bytes < crate::lanes::MIN_SPLIT_LEN as u128 {
            crate::lanes::hash_each_slices_under(&tree, items, alone_len, out);
        } else {
            crate::lanes::hash_each_slices(&tree, items, pooled_bytes, alone_len, out);
        }
        for (item, out) in items.iter().zip(out.iter_mut()) {
            if item.len() >= alone_len {
                *out = *crate::lanes::hash_over_pool(&tree, item).as_bytes();
            }
        }
    }
}
