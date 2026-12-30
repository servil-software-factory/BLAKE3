//! `blake3-servil-core` is BLAKE3-Servil on one thread: a fast [BLAKE3]
//! implementation with machine-checked assembly kernels for AArch64, x86-64
//! (Linux, Windows, bare-metal), RISC-V 64 (Tier 2), and Arm Cortex-M (Tier 2),
//! and every call that hashes on the thread that makes it. It produces the same
//! digests as official BLAKE3.
//! It starts no thread and uses no other core: the crate `blake3-servil`
//! is this one, whole, with the calls that do.
//!
//! # Examples
//!
//! ```
//! # fn main() -> Result<(), Box<dyn std::error::Error>> {
//! // Once per process, before any other call (see Startup self-test).
//! blake3_servil_core::initialize();
//!
//! // Hash an input all at once.
//! let hash1 = blake3_servil_core::convenience::hash(b"foobarbaz");
//!
//! // Hash an input incrementally.
//! let mut hasher = blake3_servil_core::convenience::Hasher::new(blake3_servil_core::Mode::Plain);
//! hasher.update(b"foo");
//! hasher.update(b"bar");
//! hasher.update(b"baz");
//! // finalize leaves the Hasher as it is: more updates may follow it.
//! let hash2 = hasher.finalize();
//! assert_eq!(hash1, hash2);
//!
//! // Extended output.
//! let mut output = [0; 1000];
//! let mut hasher = blake3_servil_core::convenience::Hasher::new(blake3_servil_core::Mode::Plain);
//! hasher.update(b"foobarbaz");
//! let mut output_reader = hasher.finalize_xof();
//! output_reader.fill(&mut output);
//! assert_eq!(hash1, output[..32]);
//!
//! // Access the raw 32-byte digest.
//! assert_eq!(hash1.as_bytes().len(), blake3_servil_core::OUT_LEN);
//!
//! // Many short messages in one call: a Batch borrows aligned Blocks.
//! use blake3_servil_core::{throughput::{self, Batch, Block}, Mode};
//! let blocks = [Block([0u8; 64]), Block([1u8; 64]), Block([2u8; 64])];
//! let batch = Batch::from_blocks(&blocks, 64);
//! let mut hashes = [[0u8; 32]; 3];
//! throughput::hash_many(Mode::Plain, &batch, &mut hashes);
//! assert_eq!(hashes[2], *blake3_servil_core::convenience::hash(&[2u8; 64]).as_bytes());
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
//!   hashing fast (batches, collections, many hashers fed in turns), tuned for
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
//! throughput call that takes it, [`throughput::update_each`], is tuned as
//! a throughput call.
//!
//! Start with the convenience calls; when a program needs more speed, it
//! moves to the throughput ones.
//!
//! | Your data | Call |
//! |---|---|
//! | One message in memory (now and then) | [`convenience::hash`] (or [`convenience::hash_with`]) |
//! | One message in memory, repeated call after call | [`throughput::hash_blocks`] (on aligned [`Block`](throughput::Block)s), or [`throughput::TreeHasher::hash`] directly on caller-owned `&[u8]` slices without copying into aligned blocks |
//! | One message arriving in pieces | [`convenience::Hasher`] |
//! | Many messages of one length, in one buffer | [`throughput::hash_many`] over a [`throughput::Batch`] |
//! | Many 16-, 32-, or 64-byte messages (a Merkle layer's leaves or digests) | [`throughput::hash_many`] over `&[[u8; N]]` (direct loads on AVX2 for 16/32 B, and on AVX-512, NEON, and SME2; short tails and SSE4.1 expand on the stack) or [`throughput::Batch::from_blocks_with`] (`blake3-servil` also provides owning `Packed<N>` and `OwnedBatch::new`) |
//! | Many messages of different lengths, in memory | [`throughput::hash_each`] |
//! | Many messages arriving at once (a server's uploads) | [`throughput::update_each`], then [`throughput::finalize_each`] |
//!
//! Each call returns once its hash is done, on the calling thread. For
//! long inputs and large batches on several cores, the crate
//! `blake3-servil` adds a multithreaded form of each, and for messages
//! that keep arriving its Pipeline
//! (`throughput::update_each` says when each is the one to use).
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
//! about two thirds of it.
//!
//! # Key-dependent timing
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
//! # Memory
//!
//! - **Strictly `#![no_std]`, zero `alloc`, zero threads**: this crate never
//!   links `std` or `alloc`, never spawns threads, and never allocates from a
//!   Rust global allocator.
//! - **A [`Hasher`] is 26 KiB**; place it statically or box it in an outer
//!   crate where stack size matters.
//! - **Every call uses bounded stack buffers (plus a single static `.bss`
//!   workspace on SME2 hosts) and makes zero OS syscalls after
//!   [`initialize`]**: [`convenience::hash`], [`throughput::hash_blocks`],
//!   [`throughput::hash_many`], [`throughput::hash_each`],
//!   [`throughput::update_each`], [`throughput::finalize_each`],
//!   [`Hasher::update`](convenience::Hasher::update),
//!   [`Hasher::finalize`](convenience::Hasher::finalize), and [`OutputReader`].
//!   All startup CPU feature probing runs eagerly inside [`initialize`]; after
//!   [`initialize`] returns, hashing performs no forbidden OS syscalls
//!   (verified under Linux `SECCOMP_MODE_STRICT`) and no re-probing (verified
//!   by unit tests). On AArch64 hosts with 512-bit SME2, whole 32 KiB+ flat
//!   walks lease a single 4 KiB-aligned 64 KiB `.bss` static workspace via a
//!   non-blocking atomic flag (falling back to a ~1.5 KiB-stack NEON fold if
//!   another thread holds the lease concurrently), requiring zero
//!   `mmap`/`pthread` calls.
//! - **Once per process**: [`initialize`] eagerly detects all CPU features and
//!   runs the startup self-test using stack buffers on the calling thread while
//!   it runs.
//! - **Nothing is wiped**: this crate does not clear what it held from
//!   memory, and offers no call that does. A key, the message bytes a
//!   [`Hasher`] holds and the chaining values made from them stay in the
//!   value, in the copies the kernels leave on the stack, and on SME2 hosts in
//!   the static 64 KiB `.bss` flat-walk workspace, until something else
//!   overwrites them. Official BLAKE3 offers `Zeroize` for its types.
//!
//! # Crash-only contract (no `catch_unwind`)
//!
//! In order to make `blake3-servil-core` as secure as possible, we support
//! *only* abort/crash on fault or panic, and disallow any recovery or catch
//! functionality. The benefits include preventing cryptographically-dangerous
//! re-use or disclosure of data after a fault, supporting our goal of
//! achieving full formal verification of `blake3-servil-core`'s public API,
//! and simplifying the code base so that our security and correctness auditing
//! can focus on remaining risks.
//!
//! `blake3-servil-core` builds out of the box under both `panic = "abort"`
//! and Cargo's default `panic = "unwind"` without requiring downstream
//! `Cargo.toml` edits: it carries zero unwind-cleanup logic, validates
//! preconditions up front where possible, and wraps post-preflight mutating
//! paths with a fail-stop abort guard (`self_test::Failed`). Under
//! `panic = "abort"` Rust terminates directly on panic; under
//! `panic = "unwind"`, the `Failed` guard invokes `fail_stop` before control
//! returns to `catch_unwind`, so any panic after mutation starts terminates
//! the process immediately regardless of panic strategy. If you require
//! `catch_unwind` recovery after a fault, be advised that `blake3-servil-core`
//! does not currently support that use case.
//! Your options include using a different implementation of BLAKE3 — such as
//! [official BLAKE3](https://github.com/BLAKE3-team/BLAKE3) (Rust/C), its
//! [reference implementation](https://github.com/BLAKE3-team/BLAKE3/blob/master/reference_impl/reference_impl.rs),
//! [Commonware](https://github.com/commonwarexyz/monorepo)
//! (`commonware-cryptography-blake3`), or Go implementations
//! ([`lukechampine.com/blake3`](https://github.com/lukechampine/blake3),
//! [`zeebo/blake3`](https://github.com/zeebo/blake3)) — or forking the source
//! code to add support for `catch_unwind` yourself.
//!
//! # Startup self-test and initialization contract
//!
//! **Every program calls [`initialize`] once before hashing or constructing
//! any prepared hasher**: any call that loads the detected platform (including
//! [`convenience::hash`], [`Hasher::new`](convenience::Hasher::new),
//! [`TreeHasher::new`](throughput::TreeHasher::new),
//! [`Compressor::new`](throughput::Compressor::new), and
//! `Mode::DeriveKey` context hashing) panics before `initialize` completes, in
//! every build, saying so. Pure `const` coordinate helpers (such as
//! [`throughput::left_len`]) and view constructors (`Block`, `Blocks`, `Batch`)
//! do not load the platform. The check costs nothing: it is part of the
//! platform load made when selecting kernels.
//!
//! **Caller startup coordination (Design by Contract):** call `initialize()`
//! once during single-threaded process startup (or under the caller's own
//! synchronization) before spawning hashing threads or calling `fork()`. Once
//! `initialize()` has returned, subsequent calls to `initialize()` from any
//! thread are idempotent no-ops. Calling `initialize()` concurrently from two
//! threads *before* initialization completes breaks this contract and
//! immediately fails-stop (`abort()` / `TerminateProcess` / trap) rather than
//! embedding OS sleep/wait or `fork()` recovery inside `blake3-servil-core`.
//! Multithreaded callers that want library-managed concurrent initialization
//! should call `blake3_servil::initialize_multithreaded(...)` (which
//! coordinates via `std::sync::OnceLock`).
//!
//! `initialize` runs a minimal "outside-the-box" self-test before the process
//! first hashes, well under a millisecond: one unified six-case chained pass
//! (~5.5 KiB total input, shared across x86-64 and AArch64) exercises the
//! scalar ALU, `.rodata` IV, active SIMD vector unit (NEON+SHA-3 / SSE4.1 /
//! AVX2 / AVX-512), and on SME2 hosts the 512-bit streaming matrix unit plus
//! live `rdsvl` check, comparing each folded result with reference values from
//! official BLAKE3 1.8.7 (and checking compiled x86-64 `LZCNT`/`BMI1` features
//! on the host CPU). Individual unrolled static assembly variants are proved by
//! Z3 and verified by unit tests rather than exercised on every process start.
//! A mismatch stops the process immediately and cannot be recovered via Rust
//! panic unwinding: the fail-stop path performs no diagnostic I/O, starts no
//! threads, installs no signal handlers, and arms or disarms no timers —
//! terminating via `abort()` (`SIGABRT`) on Unix,
//! `TerminateProcess(..., 0xC000_0409)` on Windows, or a looping architectural
//! trap (`ud2` / `brk #1` / `ebreak` / `udf #0`) on bare-metal targets
//! (`target_os = "none"`).
//!
//! # Build requirements
//!
//! This crate is strictly `#![no_std]` with zero `alloc` usage and zero Cargo
//! features (no `std` or `alloc` feature flags). `std::io` adapters
//! (`Hasher::update_reader`, `Write`, `OutputReader`'s `Read`/`Seek`),
//! heap-allocated batch helpers (`OwnedBatch::new`, `Packed<N>`), and
//! multithreading live in `blake3-servil`.
//!
//! It runs on 64-bit little-endian x86-64 (Linux GNU/musl, macOS, Windows,
//! and bare-metal `x86_64-unknown-none`), AArch64 (Linux GNU/musl, macOS,
//! Windows, and bare-metal `aarch64-unknown-none`), and RISC-V 64-bit (Linux
//! and bare-metal), plus 32-bit Arm Cortex-M (`thumbv8m.main-none-eabi` and
//! `thumbv8m.main-none-eabihf`, e.g. M33/M52/M55/M85). All kernels are
//! assembled directly by `rustc` via `core::arch::global_asm!` (no external C
//! compiler or `cc` build dependency is required). This crate runs its
//! assembly or not at all: for portable Rust or other targets, use official
//! BLAKE3.
//!
//! [BLAKE3]: https://blake3.io

#![cfg_attr(not(test), no_std)]

#[cfg(test)]
mod lifecycle_counts;
#[cfg(test)]
mod test;
#[cfg(test)]
mod test_support;

mod asm;
mod block;
pub mod convenience;
mod ct;
mod each;
pub mod throughput;

mod platform;

// Platform-specific implementations of the compression function, gated on
// `target_arch` (build.rs restricts supported targets to Tier 1 x86-64
// Linux/Windows/bare-metal and AArch64 Linux/macOS/bare-metal, plus Tier 2
// Intel macOS, Windows AArch64, FreeBSD/OpenBSD/NetBSD, RISC-V 64-bit, and
// Arm Cortex-M).
#[cfg(target_arch = "x86_64")]
#[path = "ffi_avx2.rs"]
mod avx2;
#[cfg(target_arch = "x86_64")]
#[path = "ffi_avx512.rs"]
mod avx512;
#[cfg(target_arch = "x86_64")]
#[path = "ffi_avx512_32.rs"]
mod avx512_32;
#[cfg(target_arch = "x86_64")]
#[path = "ffi_chunk_root.rs"]
mod chunk_root;
#[cfg(target_arch = "x86_64")]
mod ffi_output;
#[cfg(target_arch = "aarch64")]
#[path = "ffi_output_aarch64.rs"]
mod ffi_output;
mod ffi_packed;
mod ffi_tweak;
#[cfg(target_arch = "aarch64")]
#[path = "ffi_neon_hybrid.rs"]
mod neon_hybrid;
#[cfg(target_arch = "aarch64")]
#[path = "ffi_sme2.rs"]
mod sme2;
// Whole chunks and a partial one in one pass, on x86-64 (generated by
// tools/gen_x86.py, built with the SSE4.1 and AVX2 assembly).
#[cfg(target_arch = "arm")]
#[path = "ffi_cortex_m.rs"]
mod cortex_m;
#[cfg(target_arch = "x86_64")]
mod ffi_partial;
#[cfg(target_arch = "riscv64")]
#[path = "ffi_riscv.rs"]
mod riscv;
#[cfg(target_arch = "x86_64")]
#[path = "ffi_sse41.rs"]
mod sse41;

mod many;
#[cfg(any(target_os = "linux", target_os = "macos", target_os = "freebsd", target_os = "openbsd", target_os = "netbsd"))]
mod os;
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
mod output_common;
#[cfg(target_arch = "x86_64")]
mod pair;
mod self_test;
mod stack_vec;
mod trace;
mod tree;

pub(crate) use trace::*;

use core::cmp;
use core::fmt;
use platform::{MAX_SIMD_DEGREE, Platform};
use stack_vec::StackVec;

/// This build's version: the crate's version, and for any build but a
/// release's own commit, the commit built and, from a dirty tree, the Git
/// tree id of its working tree, e.g. `0.8.0+dev.<commit>.dirty.<tree>`.
/// The C library's `b3_version()` prints it (the standalone
/// `servil-software-factory/b3sum` tool prints its own build version).
pub use blake3_servil_version::BUILD_VERSION;

/// The number of bytes in a [`struct@Hash`], 32.
pub const OUT_LEN: usize = 32;

/// The number of bytes in a key, 32.
pub const KEY_LEN: usize = 32;

/// The number of bytes in a block, 64.
///
/// You don't usually need to think about this number. One case where it matters is calling
/// [`OutputReader::fill`] in a loop, where using a `buf` argument that's a multiple of `BLOCK_LEN`
/// avoids repeating work.
pub const BLOCK_LEN: usize = 64;

/// The number of bytes in a chunk, 1024.
///
/// You don't usually need to think about this number, but it often comes up in benchmarks, because
/// the maximum degree of parallelism used by the implementation equals the number of chunks.
pub const CHUNK_LEN: usize = 1024;

pub(crate) const MAX_DEPTH: usize = 54; // 2^54 * CHUNK_LEN = 2^64

// A chunk's CV is words while its blocks compress (the kernels' form); the
// hash_many interface hashes input bytes and parent nodes alike, so its
// output CVs are bytes.
pub(crate) type CVWords = [u32; 8];
pub(crate) type CVBytes = [u8; 32]; // little-endian

pub(crate) const IV: &CVWords = &[0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19];

// These are the internal domain-separation flags in the low bits (0 through 6)
// of the block flags word in the compression function.
pub(crate) const CHUNK_START: u8 = 1 << 0;
pub(crate) const CHUNK_END: u8 = 1 << 1;
const PARENT: u8 = 1 << 2;
pub(crate) const ROOT: u8 = 1 << 3;
pub(crate) const KEYED_HASH: u8 = 1 << 4;
const DERIVE_KEY_CONTEXT: u8 = 1 << 5;
pub(crate) const DERIVE_KEY_MATERIAL: u8 = 1 << 6;

/// An output of the default size, 32 bytes, which provides constant-time
/// equality checking.
///
/// `Hash` implements [`From`] and [`Into`] for `[u8; 32]`, and it provides
/// [`from_bytes`] and [`as_bytes`] for explicit conversions between itself and
/// `[u8; 32]`. However, byte arrays and slices don't provide constant-time
/// equality checking, which is often a security requirement in software that
/// handles private data. `Hash` doesn't implement [`Deref`] or [`AsRef`], to
/// avoid situations where a type conversion happens implicitly and the
/// constant-time property is accidentally lost.
///
/// [`From`]: https://doc.rust-lang.org/std/convert/trait.From.html
/// [`Into`]: https://doc.rust-lang.org/std/convert/trait.Into.html
/// [`as_bytes`]: #method.as_bytes
/// [`from_bytes`]: #method.from_bytes
/// [`Deref`]: https://doc.rust-lang.org/stable/std/ops/trait.Deref.html
/// [`AsRef`]: https://doc.rust-lang.org/std/convert/trait.AsRef.html
///
/// # Trait implementations
///
/// - `Clone` reproduces the digest byte for byte.
/// - `Copy` leaves the same digest available at both places.
/// - `Debug` prints all 32 bytes in lowercase hexadecimal inside `Hash("...")`,
///   even for a derived key.
/// - `Eq` treats digests with identical bytes as equal.
/// - `From` converts between the digest and its 32-byte array without
///   changing the bytes; array equality is not constant-time.
/// - `Hash` feeds the length 32 and then the 32 digest bytes to whatever
///   `core::hash::Hasher` the caller supplies, whose running time may
///   depend on those bytes.
/// - `PartialEq` compares digests, arrays and slices in constant time for
///   32-byte operands; a different length is unequal.
#[derive(Clone, Copy, Eq)]
#[repr(transparent)]
pub struct Hash([u8; OUT_LEN]);

impl Hash {
    /// The raw bytes of the `Hash`. Note that byte arrays don't provide
    /// constant-time equality checking, so if you need to compare hashes,
    /// prefer the `Hash` type.
    #[inline]
    pub const fn as_bytes(&self) -> &[u8; OUT_LEN] {
        &self.0
    }

    /// Create a `Hash` from its raw bytes representation.
    pub const fn from_bytes(bytes: [u8; OUT_LEN]) -> Self {
        Self(bytes)
    }

    /// The raw bytes of the `Hash`, as a slice. Useful for serialization. Note that byte arrays
    /// don't provide constant-time equality checking, so if you need to compare hashes, prefer
    /// the `Hash` type.
    #[inline]
    pub const fn as_slice(&self) -> &[u8] {
        self.0.as_slice()
    }

    /// Create a `Hash` from its raw bytes representation as a slice.
    ///
    /// Returns an error if the slice is not exactly 32 bytes long.
    pub fn from_slice(bytes: &[u8]) -> Result<Self, core::array::TryFromSliceError> {
        Ok(Self::from_bytes(bytes.try_into()?))
    }
}

impl From<[u8; OUT_LEN]> for Hash {
    #[inline]
    fn from(bytes: [u8; OUT_LEN]) -> Self {
        Self::from_bytes(bytes)
    }
}

impl From<Hash> for [u8; OUT_LEN] {
    #[inline]
    fn from(hash: Hash) -> Self {
        hash.0
    }
}

/// This implementation is constant-time (branchless integer assembly; on Arm
/// it leaves `PSTATE.DIT` as the calling thread has it, matching hashing).
impl PartialEq for Hash {
    #[inline]
    fn eq(&self, other: &Hash) -> bool {
        ct::eq_32(&self.0, &other.0)
    }
}

impl core::hash::Hash for Hash {
    #[inline]
    fn hash<H: core::hash::Hasher>(&self, state: &mut H) {
        self.0.hash(state);
    }
}

/// This implementation is constant-time (branchless integer assembly; on Arm
/// it leaves `PSTATE.DIT` as the calling thread has it, matching hashing).
impl PartialEq<[u8; OUT_LEN]> for Hash {
    #[inline]
    fn eq(&self, other: &[u8; OUT_LEN]) -> bool {
        ct::eq_32(&self.0, other)
    }
}

/// This implementation is constant-time if the target is 32 bytes long
/// (branchless integer assembly; on Arm it leaves `PSTATE.DIT` as the calling
/// thread has it, matching hashing).
impl PartialEq<[u8]> for Hash {
    #[inline]
    fn eq(&self, other: &[u8]) -> bool {
        ct::eq_slice_32(&self.0, other)
    }
}

impl fmt::Debug for Hash {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("Hash(\"")?;
        for &b in &self.0 {
            write!(f, "{b:02x}")?;
        }
        f.write_str("\")")
    }
}

/// Whether `hash_many` increments the chunk counter across inputs (`Yes` for
/// chunks, `No` for parent nodes and root blocks).
#[derive(Clone, Copy)]
pub(crate) enum IncrementCounter {
    Yes,
    No,
}

impl IncrementCounter {
    #[inline]
    fn yes(&self) -> bool {
        match self {
            IncrementCounter::Yes => true,
            IncrementCounter::No => false,
        }
    }
}

/// The widths the platform's many-lane kernels run at, in one pass each,
/// rising: SSE4.1 four lanes; AVX2 eight (and four); AVX-512 sixteen (and
/// eight, four), and thirty-two where the 32-input kernel runs
/// (wide_avx512, Zen 5 on Linux). Below the smallest, one and two lanes
/// have passes of their own as cheap as one.
/// `platform.hash_many` over `inputs`, on `rounded_lanes` where a wider
/// kernel takes the count in one pass: the spare lanes hash a copy of the
/// last input, into scratch. Past the widest kernel, the whole groups of
/// its width first, then the rest rounded.
///
/// On x86-64, every power of two from 4 through the platform's widest kernel
/// is a native lane width (so powers of two never pad and larger powers of two
/// divide evenly by the widest kernel). Taking `platform.hash_many` directly on
/// powers of two keeps the 1 KiB scratch buffer and extra dispatch copies out
/// of hot callers' stack frames and cold instruction cache lines (`#376`).
/// Non-x86 architectures have no rounding tables and call `platform.hash_many`
#[cfg(target_arch = "x86_64")]
mod x86_round {
    use super::*;

    pub(crate) fn lane_widths(platform: Platform) -> &'static [usize] {
        match platform {
            Platform::SSE41 => &[4],
            Platform::AVX2 => &[4, 8],
            Platform::AVX512 => {
                if platform::wide_avx512() {
                    &[4, 8, 16, 32]
                } else {
                    &[4, 8, 16]
                }
            }
        }
    }

    /// The lanes `count` whole inputs run on when the x86 kernels' cascade would
    /// take two or more passes for them (3 -> 4, 5..=7 -> 8, 9..=15 -> 16,
    /// 17..=31 -> 32 on wide AVX-512). Every power of two from 4 through the
    /// platform's widest kernel is present in `lane_widths`.
    pub(crate) fn rounded_lanes(platform: Platform, count: usize) -> Option<usize> {
        if count <= 2 {
            return None;
        }
        lane_widths(platform).iter().copied().find(|&w| w >= count).filter(|&w| w != count)
    }

    #[cold]
    #[inline(never)]
    pub(crate) fn hash_many_rounded_slow<const N: usize>(
        platform: Platform,
        inputs: &[&[u8; N]],
        key: &CVWords,
        counter: u64,
        increment_counter: IncrementCounter,
        flags: u8,
        flags_start: u8,
        flags_end: u8,
        out: &mut [u8],
    ) {
        let widest = *lane_widths(platform).last().expect("every x86-64 platform has non-empty lane widths");
        let mut inputs = inputs;
        let mut out = out;
        let mut counter = counter;
        if inputs.len() > widest && rounded_lanes(platform, inputs.len() % widest).is_some() {
            while inputs.len() > widest {
                let (head, rest) = inputs.split_at(widest);
                let (head_out, rest_out) = out.split_at_mut(widest * OUT_LEN);
                platform.hash_many(head, key, counter, increment_counter, flags, flags_start, flags_end, head_out);
                if increment_counter.yes() {
                    counter += widest as u64;
                }
                inputs = rest;
                out = rest_out;
            }
        }
        if let Some(lanes) = rounded_lanes(platform, inputs.len()) {
            ran(Ran::RoundedUp);
            let last = *inputs.last().expect("a count that rounds up is 3 or more");
            let mut padded = StackVec::<&[u8; N], 32>::new();
            padded.extend_from_slice(inputs);
            while padded.len() < lanes {
                padded.push(last);
            }
            #[cfg(test)]
            ROUNDED_WIDTH.with(|w| w.set(w.get() | padded.len()));
            let mut scratch = [0u8; 32 * OUT_LEN];
            platform.hash_many(&padded, key, counter, increment_counter, flags, flags_start, flags_end, &mut scratch[..lanes * OUT_LEN]);
            out[..inputs.len() * OUT_LEN].copy_from_slice(&scratch[..inputs.len() * OUT_LEN]);
        } else {
            platform.hash_many(inputs, key, counter, increment_counter, flags, flags_start, flags_end, out);
        }
    }
}

#[cfg(target_arch = "x86_64")]
use x86_round::*;

/// directly with no extra branch.
#[inline]
pub(crate) fn hash_many_rounded<const N: usize>(
    platform: Platform,
    inputs: &[&[u8; N]],
    key: &CVWords,
    counter: u64,
    increment_counter: IncrementCounter,
    flags: u8,
    flags_start: u8,
    flags_end: u8,
    out: &mut [u8],
) {
    #[cfg(target_arch = "x86_64")]
    if inputs.len().is_power_of_two() {
        platform.hash_many(inputs, key, counter, increment_counter, flags, flags_start, flags_end, out);
    } else {
        hash_many_rounded_slow(platform, inputs, key, counter, increment_counter, flags, flags_start, flags_end, out);
    }
    #[cfg(not(target_arch = "x86_64"))]
    platform.hash_many(inputs, key, counter, increment_counter, flags, flags_start, flags_end, out);
}

// Use SIMD parallelism to hash up to MAX_SIMD_DEGREE chunks at the same time
// on a single thread. Write out the chunk chaining values and return the
// number of chunks hashed. These chunks are never the root and never empty;
// those cases use a different codepath.
fn compress_chunks_parallel(input: &[u8], key: &CVWords, chunk_counter: u64, flags: u8, platform: Platform, out: &mut [u8]) -> usize {
    assert!(!input.is_empty(), "empty chunks below the root");
    assert!(input.len() <= MAX_SIMD_DEGREE * CHUNK_LEN, "compress_chunks_parallel exceeds MAX_SIMD_DEGREE chunks");

    let (whole, partial) = input.as_chunks::<CHUNK_LEN>();
    let mut chunks_array = StackVec::<&[u8; CHUNK_LEN], MAX_SIMD_DEGREE>::new();
    for chunk in whole {
        chunks_array.push(chunk);
    }
    // A whole chunk and a partial one, on AVX2 or AVX-512: their first
    // blocks side by side (pair.rs).
    #[cfg(target_arch = "x86_64")]
    if pair::takes(platform, input.len()) {
        out[..2 * OUT_LEN].copy_from_slice(&pair::parent(input, key, chunk_counter, flags, platform));
        return 2;
    }
    // Whole chunks that leave a lane spare, and a partial one: one pass,
    // the partial chunk in the spare lane.
    #[cfg(target_arch = "x86_64")]
    if ffi_partial::try_hash_chunks_with_partial(platform, &chunks_array, partial, key, chunk_counter, flags, out) {
        return chunks_array.len() + 1;
    }
    // Whole chunks and a partial one, on the NEON hybrids: where a q kernel
    // covers the count, the partial chunk runs on the scalar units beside
    // the whole chunks rather than after them.
    #[cfg(target_arch = "aarch64")]
    if !partial.is_empty() && neon_hybrid::partial_pays(chunks_array.len(), partial.len()) && neon_hybrid::sha3_detected() {
        // Sound: `partial_pays` verified the chunk count and `sha3_detected()` verified SHA-3 support; `out` holds enough room for `chunks_array.len() + 1` CVs.
        unsafe {
            neon_hybrid::hash_chunks_with_partial(&chunks_array, partial, key, chunk_counter, flags, CHUNK_START, CHUNK_END, out);
        }
        return chunks_array.len() + 1;
    }
    hash_many_rounded(platform, &chunks_array, key, chunk_counter, IncrementCounter::Yes, flags, CHUNK_START, CHUNK_END, out);

    // Hash the remaining partial chunk, if there is one. Note that the empty
    // chunk (meaning the empty message) is a different codepath.
    let chunks_so_far = chunks_array.len();
    if !partial.is_empty() {
        let counter = chunk_counter + chunks_so_far as u64;
        let mut chunk_state = ChunkState::new(key, counter, flags, platform);
        chunk_state.update(partial);
        *<&mut [u8; OUT_LEN]>::try_from(&mut out[chunks_so_far * OUT_LEN..][..OUT_LEN]).unwrap() = chunk_state.output().chaining_value();
        chunks_so_far + 1
    } else {
        chunks_so_far
    }
}

// Use SIMD parallelism to hash up to MAX_SIMD_DEGREE parents at the same time
// on a single thread. Write out the parent chaining values and return the
// number of parents hashed. (If there's an odd input chaining value left over,
// return it as an additional output.) These parents are never the root and
// never empty; those cases use a different codepath.
pub(crate) fn compress_parents_parallel(child_chaining_values: &[u8], key: &CVWords, flags: u8, platform: Platform, out: &mut [u8]) -> usize {
    assert_eq!(child_chaining_values.len() % OUT_LEN, 0, "chaining values are 32 bytes each");
    let num_children = child_chaining_values.len() / OUT_LEN;
    assert!((2..=2 * MAX_SIMD_DEGREE).contains(&num_children), "compress_parents_parallel expects 2..=2*MAX_SIMD_DEGREE children");

    let (parent_blocks, remainder) = child_chaining_values.as_chunks::<BLOCK_LEN>();
    let parents_so_far = parent_blocks.len();
    let flags = flags | PARENT;
    #[cfg(target_arch = "aarch64")]
    let on_sme2 = matches!(platform, Platform::SME2);
    #[cfg(not(target_arch = "aarch64"))]
    let on_sme2 = false;
    if on_sme2 {
        // SME2's parent kernel reads a contiguous run of 64-byte parent blocks
        // directly, without constructing a pointer table.
        #[cfg(target_arch = "aarch64")]
        // Sound: the platform is SME2 only where detection found SME2
        // with 512-bit streaming vectors.
        unsafe {
            sme2::hash_block_run(parent_blocks.as_flattened(), key, flags, out)
        };
    } else {
        let mut parents_array = StackVec::<&[u8; BLOCK_LEN], MAX_SIMD_DEGREE>::new();
        for parent in parent_blocks {
            parents_array.push(parent);
        }
        hash_many_rounded(
            platform,
            &parents_array,
            key,
            0, // Parents always use counter 0.
            IncrementCounter::No,
            flags,
            0, // Parents have no start flags.
            0, // Parents have no end flags.
            out,
        );
    }

    // If there's an odd child left over, it becomes an output.
    if !remainder.is_empty() {
        out[parents_so_far * OUT_LEN..][..OUT_LEN].copy_from_slice(remainder);
        parents_so_far + 1
    } else {
        parents_so_far
    }
}

// Hash a subtree with the walk (src/tree.rs, `children`), returning its two
// child chaining values directly without flattening and splitting a 64-byte
// block. This function is not used on inputs of 1 chunk or less.
#[inline]
pub(crate) fn compress_subtree_to_parent_node(input: &[u8], ahead: usize, key: &CVWords, chunk_counter: u64, flags: u8, platform: Platform) -> [CVBytes; 2] {
    assert!(input.len() > CHUNK_LEN, "compress_subtree_wide requires more than one chunk");
    let kernels = tree::PlatformKernels { key, flags, platform };
    tree::root_children(&kernels, input, ahead, chunk_counter)
}

// The root hash of a single-block input (`<= 64` bytes), in one kernel call
// without multi-block length arithmetic or 64-byte stack realignment; short
// inputs zero-fill `padded` lazily only on the `< 64` arm so exact 64-byte
// dynamic slices skip both 32-byte zeroing stores while preserving
// shrink-wrapped `TreeHasher::hash(&[u8])` codegen (#586, #589).
#[cfg(target_arch = "aarch64")]
#[inline]
pub(crate) fn hash_one_block_root(input: &[u8], key: &CVWords, flags: u8) -> Hash {
    assert!(input.len() <= BLOCK_LEN, "one block or less");
    match input.try_into() {
        Ok(last) => one_block_root(last, input.len(), key, flags),
        Err(_) => {
            let mut padded = [0u8; BLOCK_LEN];
            padded[..input.len()].copy_from_slice(input);
            one_block_root(&padded, input.len(), key, flags)
        }
    }
}

// The root hash of the one block `last`, zero-padded past `len`.
#[cfg(target_arch = "aarch64")]
#[inline(always)]
fn one_block_root(last: &[u8; BLOCK_LEN], len: usize, key: &CVWords, flags: u8) -> Hash {
    let last_len = u8::try_from(len).expect("block <= 64");
    let mut out = [0u8; OUT_LEN];
    // Sound: `blocks == 1`, so `hash_chunk_with` selects the single-block root
    // leaf kernel (`b1` / `b1_32`) and reads only `last` and `key`, writing 32
    // bytes to `out`.
    unsafe {
        neon_hybrid::hash_chunk_with::<true>(last.as_ptr(), 1, last, last_len, key, 0, flags, CHUNK_START, CHUNK_END | ROOT, &mut out);
    }
    Hash(out)
}

// The root hash of an input of one chunk or less, in one kernel call
// (`neon_hybrid::hash_chunk_slice`, on the rolled `c1`). Kept out of line so
// general cold callers (`convenience::hash` and
// `throughput::hash_multithreaded`) keep their small frames and I-cache
// footprint. The scalar kernel runs on every AArch64 core, so this path
// needs no platform check (#589).
#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn hash_one_chunk_root(input: &[u8], key: &CVWords, flags: u8) -> Hash {
    let mut out = [0u8; OUT_LEN];
    neon_hybrid::hash_chunk_slice::<false>(input, key, 0, flags, CHUNK_END | ROOT, &mut out);
    Hash(out)
}

/// Unfinalized BLAKE3 root [`Output`] node for a contiguous `input` starting at
/// chunk `counter` under `(key, flags, platform)`. Used directly by
/// [`convenience::hash_xof`] (avoiding a 26 KiB streaming `Hasher`) and by
/// [`Hasher::root_output`](crate::convenience::Hasher) for aligned staged tails
/// (avoiding a 10 KiB temporary `CvStack`).
pub(crate) fn subtree_output(input: &[u8], key: &CVWords, counter: u64, flags: u8, platform: Platform) -> Output {
    if input.len() <= CHUNK_LEN {
        let mut chunk = ChunkState::new(key, counter, flags, platform);
        chunk.update(input);
        return chunk.output();
    }
    let k = tree::PlatformKernels { key, flags, platform };
    let [left, right] = tree::root_children(&k, input, 0, counter);
    hasher::parent_output(&left, &right, key, flags, platform)
}

// The root hash of an input of one chunk or less. The whole blocks are read
// in place, the final one too when it is full; a short final block (and the
// empty block for the empty input) is copied into a zero-padded stack
// buffer only on the short-tail arm (so exact 64/128/.../1024-byte dynamic
// slices avoid unnecessary zero-fill stores). Kept out of line as on AArch64.
#[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
#[inline(never)]
fn hash_one_chunk_root_on(platform: Platform, input: &[u8], key: &CVWords, flags: u8) -> Hash {
    assert!(input.len() <= CHUNK_LEN, "one chunk or less");
    let blocks = cmp::max(1, input.len().div_ceil(BLOCK_LEN));
    let whole = (blocks - 1) * BLOCK_LEN;
    let tail = &input[whole..];
    let mut padded;
    let last: &[u8; BLOCK_LEN] = match tail.try_into() {
        Ok(full) => full,
        Err(_) => {
            padded = [0u8; BLOCK_LEN];
            padded[..tail.len()].copy_from_slice(tail);
            &padded
        }
    };
    let mut cv = *key;
    if blocks > 1 {
        platform.compress_blocks(&mut cv, &input[..whole], blocks - 1, 0, flags, CHUNK_START);
    }
    let last_flags = flags | if blocks == 1 { CHUNK_START } else { 0 } | CHUNK_END | ROOT;
    platform.compress_in_place(&mut cv, last, u8::try_from(tail.len()).expect("tail block <= 64"), 0, last_flags);
    Hash(crate::hasher::le_bytes(&cv))
}

// Zero-copy single-chunk root hash for zero-padded [`Blocks`]: reads the
// final block directly in place without stack padding or `copy_from_slice`.
#[cfg(target_arch = "x86_64")]
#[inline(never)]
fn hash_one_chunk_root_blocks_on(platform: Platform, input: crate::throughput::Blocks<'_>, key: &CVWords, flags: u8) -> Hash {
    Hash(chunk_root::chunk_root_blocks(platform, input, key, flags))
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn hash_one_chunk_root_blocks_on(_platform: Platform, input: crate::throughput::Blocks<'_>, key: &CVWords, flags: u8) -> Hash {
    let mut out = [0u8; OUT_LEN];
    let end_flags = CHUNK_END | ROOT;
    neon_hybrid::hash_chunk_blocks::<true>(input, key, 0, flags, end_flags, &mut out);
    Hash(out)
}

#[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
#[inline(never)]
fn hash_one_chunk_root_blocks_on(platform: Platform, input: crate::throughput::Blocks<'_>, key: &CVWords, flags: u8) -> Hash {
    assert!(input.len() <= CHUNK_LEN, "one chunk or less");
    let (prefix, last, last_len) = input.split_last_block();
    let mut cv = *key;
    if !prefix.is_empty() {
        platform.compress_blocks(&mut cv, prefix.as_flattened(), prefix.len(), 0, flags, CHUNK_START);
    }
    let last_flags = flags | if prefix.is_empty() { CHUNK_START } else { 0 } | CHUNK_END | ROOT;
    platform.compress_in_place(&mut cv, last, last_len, 0, last_flags);
    Hash(crate::hasher::le_bytes(&cv))
}

/// Run the startup self-test and detect the CPU: every program calls this
/// once before hashing or constructing prepared hashers (`Hasher::new`,
/// `TreeHasher::new`, `Compressor::new`; any call before `initialize` completes
/// panics). Under 0.2 ms, once per process (see the crate's documentation).
///
/// **Caller startup coordination:** call once during single-threaded startup
/// (or under caller-side synchronization) before spawning hashing threads or
/// calling `fork()`. After `initialize()` has returned, later calls from any
/// thread are idempotent no-ops; a concurrent call while the initial self-test
/// is still running breaks this contract and fails-stop immediately.
///
/// ```
/// blake3_servil_core::initialize();
/// let hash = blake3_servil_core::convenience::hash(b"foo");
/// ```
pub fn initialize() {
    self_test::ensure();
}

/// Internal cross-crate hooks shared solely with `blake3-servil`.
/// Hashing goes through the checked calls on `throughput::TreeHasher`;
/// no raw kernels, keys, flags, or `Platform` values cross this boundary (#460).
///
/// Positive control (opaque turn still exists):
/// ```no_run
/// blake3_servil_core::initialize();
/// let turn = blake3_servil_core::__private::Sme2Turn::acquire();
/// let _ = (turn.is_sme2(), turn.simd_degree(), blake3_servil_core::__private::has_sme2());
/// ```
///
/// Retired platform/bypass and scattered hidden items cannot be named on the public surface:
/// ```compile_fail,E0432
/// use blake3_servil_core::thread_support::Sme2Turn;
/// ```
/// ```compile_fail,E0432
/// use blake3_servil_core::__private::Platform;
/// ```
/// ```compile_fail,E0425
/// let _ = blake3_servil_core::__private::MAX_SIMD_DEGREE;
/// ```
/// ```compile_fail,E0425
/// let _ = blake3_servil_core::__private::slot_len(64);
/// ```
/// ```compile_fail,E0425
/// let _ = blake3_servil_core::throughput::blocks_per(64);
/// ```
/// ```compile_fail,E0599
/// use blake3_servil_core::throughput::Batch;
/// let _ = Batch::in_place;
/// ```
/// ```compile_fail,E0624
/// use blake3_servil_core::throughput::Part;
/// let _ = Part::from_checked_slots;
/// ```
/// ```compile_fail,E0599
/// use blake3_servil_core::throughput::TreeHasher;
/// let _ = TreeHasher::hash_on;
/// ```
/// ```compile_fail,E0624
/// use blake3_servil_core::throughput::TreeHasher;
/// let _ = TreeHasher::subtree_cv_under;
/// ```
/// ```compile_fail,E0624
/// use blake3_servil_core::throughput::TreeHasher;
/// let _ = TreeHasher::try_hash_group;
/// ```
/// Signature-independent check that retired hidden methods stay absent on
/// `TreeHasher` (any re-exposed inherent method shadows the trait constant
/// and fails compilation with E0308 on both stable and nightly):
/// ```
/// use blake3_servil_core::throughput::TreeHasher;
/// trait RetiredCheck {
///     #[allow(non_upper_case_globals)]
///     const hash_many_on: ();
///     #[allow(non_upper_case_globals)]
///     const try_hash_group_on: ();
///     #[allow(non_upper_case_globals)]
///     const try_hash_group: ();
/// }
/// impl RetiredCheck for TreeHasher {
///     const hash_many_on: () = ();
///     const try_hash_group_on: () = ();
///     const try_hash_group: () = ();
/// }
/// let (): () = TreeHasher::hash_many_on;
/// let (): () = TreeHasher::try_hash_group_on;
/// let (): () = TreeHasher::try_hash_group;
/// ```
/// ```compile_fail,E0599
/// use blake3_servil_core::throughput::TreeHasher;
/// let _ = TreeHasher::subtree_cv_on;
/// ```
/// ```compile_fail,E0599
/// use blake3_servil_core::throughput::TreeHasher;
/// let _ = TreeHasher::subtree_halves_on;
/// ```
/// ```compile_fail,E0599
/// use blake3_servil_core::throughput::TreeHasher;
/// let _ = TreeHasher::last_cv_on;
/// ```
#[doc(hidden)]
pub mod __private {
    pub use crate::many::assert_slots;
    pub use crate::platform::Sme2Turn;

    /// Blocks per message of `message_len` bytes (at least 1).
    #[inline]
    pub fn blocks_per(message_len: usize) -> usize {
        crate::block::blocks_per(message_len)
    }

    /// Reconstruct a checked `Part` from raw slot-aligned bytes of a validated
    /// `Prepared` batch (used by `blake3-servil`'s worker tasks; BLAKE3 #458).
    ///
    /// # Safety
    ///
    /// Same safety contract as `Part::from_checked_slots`.
    #[inline]
    pub unsafe fn part_from_checked_slots(bytes: &[u8], message_len: usize, slot: usize) -> crate::throughput::Part<'_> {
        // Sound: caller upholds the slot-alignment and zero-padding contract.
        unsafe { crate::throughput::Part::from_checked_slots(bytes, message_len, slot) }
    }

    /// Borrow a single already-validated zero-padded batch slot as
    /// [`crate::throughput::Blocks`] with zero copy and zero trailing-zero scan
    /// (used by `blake3-servil`'s `OwnedBatch::message_blocks`).
    ///
    /// # Safety
    ///
    /// Every byte past `len` in the final block of `blocks[..len.div_ceil(64)]`
    /// must be zero.
    #[inline]
    pub unsafe fn blocks_from_trusted_slot(blocks: &[crate::throughput::Block], len: usize) -> crate::throughput::Blocks<'_> {
        crate::throughput::Blocks::from_trusted_slot(blocks, len)
    }

    /// Checked subtree CV under an already-held [`Sme2Turn`].
    #[inline]
    pub fn tree_subtree_cv_under(tree: &crate::throughput::TreeHasher, turn: &Sme2Turn, level: u32, index: u64, input: &[u8]) -> crate::throughput::Cv {
        tree.subtree_cv_under(turn, level, index, input)
    }

    /// Internal subtree-halves helper for `blake3-servil` (`Pipeline` and
    /// `update_multithreaded`; not part of the public `TreeHasher` API).
    #[inline]
    pub fn tree_subtree_halves(tree: &crate::throughput::TreeHasher, level: u32, index: u64, input: &[u8]) -> [crate::throughput::Cv; 2] {
        tree.subtree_halves(level, index, input)
    }

    /// Internal subtree-callback update seam for `blake3-servil::throughput::update_multithreaded`
    /// (not part of the public `Hasher` API).
    #[inline]
    pub fn hasher_update_with<'h>(
        hasher: &'h mut crate::convenience::Hasher,
        input: &[u8],
        min_len: usize,
        halves: &dyn Fn(&crate::throughput::TreeHasher, u32, u64, &[u8]) -> [crate::throughput::Cv; 2],
    ) -> &'h mut crate::convenience::Hasher {
        hasher.update_with(input, min_len, halves)
    }

    /// Try the whole-block lanes with separate readable inputs.
    #[inline]
    pub fn tree_try_hash_group<'a>(
        tree: &crate::throughput::TreeHasher,
        count: usize,
        input: impl Fn(usize) -> &'a [u8],
        output: impl FnMut(usize, [u8; crate::OUT_LEN]),
    ) -> bool {
        tree.try_hash_group(count, input, output)
    }

    /// Hash a variable-length or non-power-of-two `Pipeline` member group
    /// (`<= 1 KiB` and `>= 4` two-chunk `1025..=2048 B` items) across SIMD
    /// lanes, returning `false` without writing if no SIMD cohort applies.
    #[inline]
    pub fn tree_try_hash_group_each<'a>(
        tree: &crate::throughput::TreeHasher,
        count: usize,
        input: impl Fn(usize) -> &'a [u8],
        output: impl FnMut(usize, [u8; crate::OUT_LEN]),
    ) -> bool {
        tree.try_hash_group_each(count, input, output)
    }

    /// Hash `count` independent single-block (`0..=64` B) messages, each under
    /// its own prepared [`TreeHasher`](crate::throughput::TreeHasher), using
    /// per-lane independent-CV SIMD (`output16`/`output8` on x86-64,
    /// `neon_output8` on AArch64) with zero key comparisons.
    #[inline]
    pub fn hash_independent_one_block<'a>(
        count: usize,
        tree: impl Fn(usize) -> &'a crate::throughput::TreeHasher,
        input: impl Fn(usize) -> &'a [u8],
        mut output: impl FnMut(usize, [u8; crate::OUT_LEN]),
    ) {
        #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
        let done = crate::output_common::hash_independent_one_block(count, &tree, &input, &mut output, crate::platform::Platform::detect());
        #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
        let done = 0usize;
        for i in done..count {
            output(i, *tree(i).hash(input(i)).as_bytes());
        }
    }

    /// Whether this process's detected platform uses a shared SME2 unit.
    #[inline]
    pub fn has_sme2() -> bool {
        crate::platform::Platform::detect().is_sme2()
    }

    /// Crash-only termination that cannot be recovered via Rust panic unwinding:
    /// performs no diagnostic I/O, starts no threads, installs no signal
    /// handlers, and arms or disarms no timers (`abort()` / `SIGABRT` on Unix,
    /// `TerminateProcess(0xC000_0409)` on Windows, looping hardware trap on
    /// bare-metal). Shared with `blake3-servil` so both crates use one
    /// fail-stop implementation.
    #[cold]
    pub fn fail_stop() -> ! {
        crate::self_test::fail_stop()
    }
}

/// A hashed key-derivation context returned by [`throughput::context_key`],
/// for passing to [`Mode::DeriveKeyWith`].
///
/// Wrapping the 32-byte key in a distinct type prevents accidentally passing a
/// raw `[u8; 32]` key or digest where a derived context key is required, and
/// prevents constructing a `ContextKey` except via [`throughput::context_key`]:
///
/// ```compile_fail,E0308
/// use blake3_servil_core::Mode;
/// let raw = [0u8; 32];
/// let _ = Mode::DeriveKeyWith(&raw);
/// ```
/// ```compile_fail,E0423
/// use blake3_servil_core::ContextKey;
/// let _ = ContextKey([0u8; 32]);
/// ```
/// ```compile_fail,E0624
/// use blake3_servil_core::ContextKey;
/// let _ = ContextKey::from_bytes([0u8; 32]);
/// ```
///
/// `ContextKey` is `#[repr(transparent)]` over `[u8; KEY_LEN]`, so FFI wrappers
/// (such as C bindings) may embed it in `#[repr(C)]` types or pass it across
/// `extern "C"` boundaries while safe Rust callers still cannot forge one from
/// arbitrary bytes.
///
/// # Trait implementations
///
/// - `Clone` copies the 32-byte context key.
/// - `Copy` preserves the 32-byte context key without moving.
/// - `Debug` prints `ContextKey([..])` without disclosing key bytes.
/// - `Eq` treats two context keys as equal exactly when their 32 bytes match.
/// - `PartialEq` compares the underlying 32 bytes (not constant-time).
#[repr(transparent)]
#[derive(Clone, Copy, PartialEq, Eq)]
pub struct ContextKey([u8; KEY_LEN]);

impl ContextKey {
    /// The 32-byte derived context key.
    #[inline]
    pub const fn as_bytes(&self) -> &[u8; KEY_LEN] {
        &self.0
    }

    #[inline]
    pub(crate) const fn from_bytes(bytes: [u8; KEY_LEN]) -> Self {
        Self(bytes)
    }
}

impl fmt::Debug for ContextKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("ContextKey([..])")
    }
}

/// Prepared BLAKE3 mode (immutable key words + domain flags), private so
/// nothing outside `domain` can mutate them independently or pair non-IV
/// words with plain-mode flags.
pub(crate) mod domain {
    use super::{CVWords, DERIVE_KEY_MATERIAL, IV, KEYED_HASH, Mode, platform, throughput};

    #[derive(Clone, Copy)]
    pub(crate) struct Domain {
        key: CVWords,
        flags: u8,
    }

    impl Domain {
        #[inline(always)]
        pub(crate) const fn plain() -> Self {
            Self { key: *IV, flags: 0 }
        }

        #[inline]
        pub(crate) fn from_mode(mode: Mode<'_>) -> Self {
            match mode {
                Mode::Plain => Self::plain(),
                Mode::Keyed(key) => Self { key: platform::words_from_le_bytes_32(key), flags: KEYED_HASH },
                Mode::DeriveKey(context) => {
                    Self { key: platform::words_from_le_bytes_32(throughput::context_key(context).as_bytes()), flags: DERIVE_KEY_MATERIAL }
                }
                Mode::DeriveKeyWith(context_key) => Self { key: platform::words_from_le_bytes_32(context_key.as_bytes()), flags: DERIVE_KEY_MATERIAL },
            }
        }

        #[inline(always)]
        pub(crate) const fn key(&self) -> &CVWords {
            &self.key
        }

        #[inline(always)]
        pub(crate) const fn flags(&self) -> u8 {
            self.flags
        }

        #[inline(always)]
        pub(crate) const fn is_plain(&self) -> bool {
            self.flags == 0
        }
    }
}

pub(crate) use domain::Domain;

/// Which of BLAKE3's three functions a call computes: the plain hash
/// ([`hash`](convenience::hash)), the keyed hash, or key derivation. Every call that takes a mode runs each one at the same
/// speed, but for `DeriveKey`, which first hashes its context string (once
/// per call; [`DeriveKeyWith`](Mode::DeriveKeyWith) takes it hashed
/// once for many calls).
///
/// # Trait implementations
///
/// - `Clone` preserves the function selected and any borrowed key or
///   context.
/// - `Copy` copies the selection without copying the bytes it borrows.
#[derive(Clone, Copy)]
pub enum Mode<'a> {
    /// The plain hash function, as [`hash`](convenience::hash).
    Plain,
    /// The keyed hash function with this key.
    Keyed(&'a [u8; KEY_LEN]),
    /// The key derivation function with this context string; the input
    /// is the key material.
    DeriveKey(&'a str),
    /// The key derivation function with its context string already hashed
    /// ([`context_key`](throughput::context_key)); the input is the key material.
    DeriveKeyWith(&'a ContextKey),
}

impl Mode<'_> {
    /// The key words and flags this mode hashes with, the plain mode's IV
    /// where it is: a public call's one way to its key. A copy of the IV
    /// put 32 bytes of stores on the stack before the message's loads of
    /// every call (October 24, the i7's disassembly of a caller); a
    /// constant mode folds to its constants, inlined.
    #[inline]
    pub(crate) fn key(self, room: &mut core::mem::MaybeUninit<CVWords>) -> (&CVWords, u8) {
        match self {
            Mode::Plain => (IV, 0),
            _ => {
                let (key, flags) = self.key_and_flags();
                (room.write(key), flags)
            }
        }
    }

    /// The key words and flags this mode hashes with.
    #[inline]
    pub(crate) fn key_and_flags(self) -> (CVWords, u8) {
        let domain = Domain::from_mode(self);
        (*domain.key(), domain.flags())
    }
}

/// The whole input on the calling thread, in the given mode: the one-chunk
/// kernel call up to CHUNK_LEN, the subtree walk above. hash(),
/// hash() in its modes and hash_multithreaded()'s short path all come
/// through here.
#[inline]
pub(crate) fn hash_serial(input: &[u8], key: &CVWords, flags: u8) -> Hash {
    hash_serial_from(Platform::detect(), input, key, flags, false)
}

/// [`hash_serial`] for zero-padded [`Blocks`] on an already-selected
/// `platform`: single-chunk inputs skip stack padding copies
/// (`chunk_root_blocks` / `hash_chunk_blocks::<true>` / `split_last_block`),
/// and AArch64 two-chunk inputs stay on the hot unrolled `c1u` kernel.
#[inline]
pub(crate) fn hash_serial_blocks_on(platform: Platform, input: crate::throughput::Blocks<'_>, key: &CVWords, flags: u8) -> Hash {
    if input.len() <= CHUNK_LEN {
        return hash_one_chunk_root_blocks_on(platform, input, key, flags);
    }
    #[cfg(target_arch = "aarch64")]
    if input.len() <= 2 * CHUNK_LEN {
        let children = neon_hybrid::hash_two_chunks_unrolled(input.as_bytes(), key, 0, flags);
        let mut cv = *key;
        let pair = [children[0], children[1]];
        let block: &[u8; BLOCK_LEN] = pair.as_flattened().try_into().unwrap();
        neon_hybrid::compress_in_place_unrolled(&mut cv, block, BLOCK_LEN as u8, 0, flags | PARENT | ROOT);
        return Hash(hasher::le_bytes(&cv));
    }
    hash_serial_from(platform, input.as_bytes(), key, flags, false)
}

/// [`hash_serial`] for occasional cold calls (`convenience`): prefetches the
/// kernel code first where that helps a call whose code has left the caches.
#[inline]
fn hash_serial_cold(input: &[u8], key: &CVWords, flags: u8) -> Hash {
    hash_serial_from(Platform::detect(), input, key, flags, true)
}

/// [`hash_serial`] from `platform`, and `cold` for a call now and then:
/// the startup self-test's way in, which has not run `Platform::detect`'s
/// check (it is that check). Always inlined, so each entry point has its
/// own copy with `cold` a constant, as hash_serial alone did before cold
/// calls had their path (one out-of-line copy taking `cold` as an argument
/// made convenience::hash of 512 B after other work 11.5% slower, the VM's
/// check).
#[inline(always)]
fn hash_serial_from(platform: Platform, input: &[u8], key: &CVWords, flags: u8, cold: bool) -> Hash {
    let turn = platform::Sme2Turn::take(platform, input.len() >= SME2_SIZED_LEN);
    // One comparison on the path of a chunk or less: everything else is
    // out of line, so that path's code stays as small as it was (a call
    // after other work fetches every line of it from DRAM).
    #[cfg(target_arch = "aarch64")]
    if cold && (CHUNK_LEN + 1..PREFETCH_BELOW).contains(&input.len()) {
        prefetch_cold(input.len(), turn.platform(), false);
    }
    #[cfg(not(target_arch = "aarch64"))]
    let _ = cold;
    hash_serial_on(input, key, flags, turn.platform())
}

/// Below this length a call now and then (`convenience`'s, and a fresh
/// Hasher's first update) prefetches its kernels' code: after other work
/// the call then fetches it from DRAM in parallel, not one miss at a time
/// (M4 Max, after other work: 4 KiB x0.61, 8 KiB x0.51, 16 KiB x0.66;
/// 32 KiB and up level, the hashing's own time dwarfing it; jobs
/// 971-975). It costs a call whose code is near 2-4%, which is why the
/// throughput calls, for call after call, take no prefetch.
/// A cold call of 2-8 KiB spends about a third of its time on its code
/// (10-24 KB of kernels and glue); from 3 KiB what remains is the kernels
/// starting before their lines arrive. Tried and set aside: prefetching
/// for a chunk or less (2-10% gained, less than the pause check costs);
/// prefetching the 16 KiB of Rust around the kernels too (every call
/// 400-500 ns slower: prefetches beyond some number in flight are
/// dropped); a rolled four-lane NEON path for calls after a pause (1.3 KB,
/// 1.2-1.5x slower: a four-lane NEON BLAKE3 is bound by its chains'
/// latency, where the hybrids' integer lanes fill the idle issue slots).
#[cfg(target_arch = "aarch64")]
const PREFETCH_BELOW: usize = 64 * 1024;

/// Prefetch the kernels hashing `len` bytes runs, for a call now and then:
/// a one-shot call's (prefetch_kernels), or with `fresh_hasher` a fresh
/// Hasher's first update's (prefetch_update_kernels).
#[cfg(target_arch = "aarch64")]
// Cold for layout: the path of a chunk or less falls through past its
// call, on the lines it had before the call existed.
#[cold]
#[inline(never)]
fn prefetch_cold(len: usize, platform: Platform, fresh_hasher: bool) {
    if fresh_hasher {
        prefetch_update_kernels(len, platform);
    } else {
        prefetch_kernels(len, platform);
    }
}

/// Prefetch the code of the kernels hashing `len` bytes on `platform`
/// runs: SME2's from 16 chunks, else the hybrids', chunks to root.
#[cfg(target_arch = "aarch64")]
fn prefetch_kernels(len: usize, platform: Platform) {
    #[cfg(target_arch = "aarch64")]
    if matches!(platform, Platform::SME2) && len >= SME2_SIZED_LEN {
        sme2::prefetch_code();
        // Below the flat walk, sixteen chunks' values merge on the hybrids.
        if !sme2::flat_takes(len) {
            neon_hybrid::prefetch_parent_code(16);
        }
        return;
    }
    // Below 16 chunks the SME2 platform runs the hybrids too; above 16 chunks
    // on non-SME2 NEON, mirror `tree::root_children`'s split walk (`BLAKE3 #223`).
    if matches!(platform, Platform::NEON | Platform::SME2) && neon_hybrid::sha3_detected() {
        let mut p = neon_hybrid::Prefetch::new();
        let values = prefetch_wide(&mut p, len);
        p.to_root(values);
        p.issue();
    }
}

/// Mirror `tree::root_children`'s 16-chunk split walk on NEON hybrids into `p`
/// so 17–63 chunk cold calls prefetch the exact chunk and parent kernels they
/// execute (`BLAKE3 #223`).
#[cfg(target_arch = "aarch64")]
fn prefetch_wide(p: &mut neon_hybrid::Prefetch<'_>, len: usize) -> usize {
    let chunks = len.div_ceil(CHUNK_LEN);
    if chunks <= 16 {
        p.chunks(len / CHUNK_LEN, len % CHUNK_LEN);
        return chunks;
    }
    let left = tree::left_len(len);
    let values = prefetch_wide(p, left) + prefetch_wide(p, len - left);
    p.parents(values)
}

/// Prefetch the code a fresh Hasher's update of `len` bytes runs: the
/// subtrees its loop cuts (hasher::subtree_len from counter 0, up to the last
/// chunk, which waits in the chunk state), each one's kernels, deduplicated.
#[cfg(target_arch = "aarch64")]
fn prefetch_update_kernels(len: usize, platform: Platform) {
    if !neon_hybrid::sha3_detected() {
        return;
    }
    let mut p = neon_hybrid::Prefetch::new();
    let mut prefetched_sme2 = false;
    let tail = len % STAGE_LEN;
    let (mut counter, mut left) = (0u64, len - tail);
    #[cfg(test)]
    let mut subtrees = 0u32;
    while left > CHUNK_LEN {
        #[cfg(test)]
        {
            subtrees += 1;
            assert!(subtrees < 64, "prefetch_update_kernels without end");
        }
        let subtree = hasher::subtree_len(counter, left);
        let chunks = subtree / CHUNK_LEN;
        if matches!(platform, Platform::SME2) && chunks >= 16 {
            if !prefetched_sme2 {
                sme2::prefetch_code();
                prefetched_sme2 = true;
            }
            if !sme2::flat_takes(subtree) {
                p.to_root(16);
            }
            counter += chunks as u64;
            left -= subtree;
            continue;
        }
        let values = prefetch_wide(&mut p, subtree);
        p.to_root(values);
        counter += chunks as u64;
        left -= subtree;
    }
    if tail > CHUNK_LEN {
        if matches!(platform, Platform::SME2) && tail >= SME2_SIZED_LEN {
            if !prefetched_sme2 {
                sme2::prefetch_code();
            }
            if !sme2::flat_takes(tail) {
                p.to_root(16);
            }
        } else {
            let values = prefetch_wide(&mut p, tail);
            p.to_root(values);
        }
    }
    p.issue();
}

/// The smallest input the SME2 kernels take part in: one group of sixteen
/// chunks. Below it the SME2 platform runs the NEON hybrids.
pub(crate) const SME2_SIZED_LEN: usize = 16 * CHUNK_LEN;

/// The fewest messages a batch has when the SME2 kernels take part: one
/// group of sixteen messages.
pub(crate) const SME2_SIZED_BATCH: usize = 16;

/// [`hash_serial`] with the tree's kernels chosen by the caller (a pool
/// piece runs the NEON hybrids); one chunk or less runs the scalar kernel
/// on every platform. Kept out of line so cold callers (`OneMessage|64 B`)
/// stay compact instead of pulling `chunk_root` inline across call sites.
#[inline(never)]
pub(crate) fn hash_serial_on(input: &[u8], key: &CVWords, flags: u8, platform: Platform) -> Hash {
    Hash(tree::hash(&tree::PlatformKernels { key, flags, platform }, input))
}

/// [`hash_many`] in the mode of `key` and `flags`, on the calling thread.
#[inline]
pub(crate) fn hash_many_serial(part: throughput::Part<'_>, key: &CVWords, flags: u8, out: &mut [[u8; OUT_LEN]]) {
    hash_many_serial_from(Platform::detect(), part, key, flags, out);
}

/// [`hash_many_serial`] from `platform` (the self-test's way in, as
/// [`hash_serial_from`]).
#[inline]
fn hash_many_serial_from(platform: Platform, part: throughput::Part<'_>, key: &CVWords, flags: u8, out: &mut [[u8; OUT_LEN]]) {
    let turn = platform::Sme2Turn::take(platform, many::sme2_sized(part.message_len(), part.slot(), out.len()));
    many::hash_many_on(part, key, flags, out, turn.platform());
}

mod hasher;
pub(crate) use hasher::{ChunkState, CvStack, Output};

mod incremental;
pub(crate) use incremental::*;

/// An incremental reader for extended output, returned by
/// [`Hasher::finalize_xof`](convenience::Hasher::finalize_xof).
///
/// Shorter BLAKE3 outputs are prefixes of longer ones, and explicitly requesting a short output is
/// equivalent to truncating the default-length output. Note that this is a difference between
/// BLAKE2 and BLAKE3.
///
/// # Security notes
///
/// Outputs shorter than the default length of 32 bytes (256 bits) provide less security. An N-bit
/// BLAKE3 output is intended to provide N bits of first and second preimage resistance and N/2
/// bits of collision resistance, for any N up to 256. Longer outputs don't provide any additional
/// security.
///
/// Avoid relying on the secrecy of the output offset, that is, the number of output bytes read or
/// the argument to [`set_position`](struct.OutputReader.html#method.set_position).
/// [_Block-Cipher-Based Tree Hashing_ by Aldo Gunsing](https://eprint.iacr.org/2022/283) shows
/// that an attacker who knows both the message and the key (if any) can easily determine the offset
/// of an extended output. For comparison, AES-CTR has a similar property: if you know the key, you
/// can decrypt a block from an unknown position in the output stream to recover its block index.
/// Callers with strong secret keys aren't affected in practice, but secret offsets are a [design
/// smell](https://en.wikipedia.org/wiki/Design_smell) in any case.
///
/// # Trait implementations
///
/// - `Clone` reads the same output from the same position, with an
///   independent cursor.
/// - `Debug` reports the position without disclosing the output or key.
#[derive(Clone)]
pub struct OutputReader {
    inner: Output,
    position_within_block: u8,
    cached_block: [u8; BLOCK_LEN],
    cache_valid: bool,
}

impl OutputReader {
    fn new(inner: Output) -> Self {
        Self { inner, position_within_block: 0, cached_block: [0; BLOCK_LEN], cache_valid: false }
    }

    // This helper function handles both the case where the output buffer is
    // shorter than one block, and the case where our position_within_block is
    // non-zero. Returns the remaining unfilled suffix of `buf`.
    fn fill_one_block<'a>(&mut self, buf: &'a mut [u8]) -> &'a mut [u8] {
        if !self.cache_valid {
            self.cached_block = self.inner.root_output_block();
            self.cache_valid = true;
        }
        let output_bytes = &self.cached_block[self.position_within_block as usize..];
        let take = cmp::min(buf.len(), output_bytes.len());
        let (head, tail) = buf.split_at_mut(take);
        head.copy_from_slice(&output_bytes[..take]);
        self.position_within_block += u8::try_from(take).expect("take <= BLOCK_LEN");
        if usize::from(self.position_within_block) == BLOCK_LEN {
            self.inner.counter += 1;
            self.position_within_block = 0;
            self.cache_valid = false;
        }
        tail
    }

    /// Fill a buffer with output bytes and advance the position of the
    /// `OutputReader`. It always fills the entire buffer.
    ///
    /// A partial output block is retained for subsequent short reads, so
    /// sequential reads don't recompute that block. Whole blocks continue
    /// through the vectorized output path. For streaming throughput, prefer
    /// a slice length that's a multiple of [`BLOCK_LEN`] (64 bytes).
    ///
    /// The maximum output size of BLAKE3 is 2<sup>64</sup>-1 bytes.
    ///
    /// # Panics
    ///
    /// If `buf` asks for bytes past that end (after seeking near it), in
    /// every build: the position cannot count them.
    pub fn fill(&mut self, mut buf: &mut [u8]) {
        if buf.is_empty() {
            return;
        }
        // Past the end the block counter would overflow: the position
        // wrapped to 0 in a release build, and a seek relative to it then
        // gave the output's first bytes again (BLAKE3 #423).
        assert!(buf.len() as u64 <= self.remaining(), "BLAKE3's output ends at 2^64 - 1 bytes");

        // If we're partway through a block, try to get to a block boundary.
        if self.position_within_block != 0 {
            buf = self.fill_one_block(buf);
            if buf.is_empty() {
                return;
            }
        }

        // The whole blocks at once (xof_many takes none as none), then the
        // tail block alone. Each guard here spares a root block computed for
        // nothing, which test_fill_computes_each_block_once counts.
        let full_blocks = buf.len() / BLOCK_LEN;
        let full_blocks_len = full_blocks * BLOCK_LEN;
        // Debug-only: structural postcondition of the partial-block branch above
        // (either we filled to boundary or `buf` became empty, so `full_blocks == 0`).
        debug_assert!(full_blocks == 0 || self.position_within_block == 0);
        let (full, rest) = buf.split_at_mut(full_blocks_len);
        self.inner.platform.xof_many(
            &self.inner.input_chaining_value,
            &self.inner.block,
            self.inner.block_len,
            self.inner.counter,
            self.inner.flags | ROOT,
            full,
        );
        self.inner.counter += full_blocks as u64;

        if !rest.is_empty() {
            // Debug-only: `rest` is the remainder after dividing by `BLOCK_LEN`.
            debug_assert!(rest.len() < BLOCK_LEN);
            let tail = self.fill_one_block(rest);
            // Debug-only: `fill_one_block` consumes all `< BLOCK_LEN` bytes of a fresh block.
            debug_assert!(tail.is_empty());
        }
    }

    /// Return the current read position in the output stream. The position of a
    /// new `OutputReader` starts at 0, and each call to [`fill`] moves the
    /// position forward by the number of bytes read.
    ///
    /// [`fill`]: #method.fill
    pub fn position(&self) -> u64 {
        self.inner.counter * BLOCK_LEN as u64 + self.position_within_block as u64
    }

    /// The output bytes left from the position to the output's end.
    #[inline]
    fn remaining(&self) -> u64 {
        u64::MAX - self.position()
    }

    /// Seek to a new read position in the output stream.
    pub fn set_position(&mut self, position: u64) {
        self.position_within_block = u8::try_from(position % BLOCK_LEN as u64).expect("remainder < 64");
        self.inner.counter = position / BLOCK_LEN as u64;
        self.cache_valid = false;
    }
}

// Don't derive(Debug), because the state may be secret.
impl fmt::Debug for OutputReader {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.debug_struct("OutputReader").field("position", &self.position()).finish()
    }
}
