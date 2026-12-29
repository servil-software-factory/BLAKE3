//! Minimal "outside-the-box" startup self-test (#375): before a process first
//! hashes, one tiny Ferguson-chained pass of six cases (~5.5 KiB total input,
//! shared identically across x86-64 and AArch64) verifies every active
//! hardware ISA execution unit and the Rust glue around it against reference
//! values from official BLAKE3 1.8.7 (checked by `self_test_matches_official_blake3`).
//!
//! What this guards against (failures outside what Z3 machine-code proofs, CI,
//! and Causal Testing already establish):
//! - a hardware execution-unit fault, microcode erratum, or broken CPU feature
//!   detection (scalar ALU, active vector unit [NEON+SHA-3 / SSE4.1 / AVX2 /
//!   AVX-512], and on SME2 hosts the streaming matrix unit where `rdsvl`
//!   reports 64 bytes, i.e. 16 `u32` lanes);
//! - an OS / hypervisor / VM / emulator vector or ZA state-save bug (which
//!   this pass may observe, though it does not force a context switch);
//! - a wrong compilation target causing silent misexecution (`LZCNT`/`BMI1` ->
//!   `BSR`/`BSF` on pre-Haswell x86, caught by `compiled_features_present()`);
//! - a Rust/LLVM miscompilation, Rust↔`global_asm!` ABI mismatch, corrupted
//!   `.rodata` IV/constants, or link-time tampering that does not also disable
//!   this check.
//!
//! Individual unrolled static `global_asm!` lane-count variants (`k2..k10`,
//! `q2..q9`, `p2..p9`, `packed`, `counter`, `chain`, `output`, `partial`,
//! `avx512_32`) are formally proved by Z3 and verified by unit tests rather
//! than faulted into `.text` on every process start (#375).
//!
//! As Niels Ferguson suggested, the six cases chain: each writes the first 32
//! bytes of its output over the start of the next case's input (and keys the
//! keyed case), so any fault in those 32 bytes changes every subsequent value,
//! while faults in later bytes of a multi-output case are caught directly by
//! that case's fold; unusual alignments and lengths catch alignment/padding
//! faults.
//!
//! `initialize()` runs it once per process via `DETECTED`'s atomic low-byte
//! transition (`0 -> INITIALIZING -> platform`) and allocates nothing: its
//! case buffers (~6 KiB total, excluding kernel call frames; tested inside a
//! 128 KiB thread stack) live on the calling thread's stack while it runs.

use crate::platform::Platform;

/// One case: an input shape and the entry point that hashes it. Every
/// case reads its input from the start of the shared buffer, `offset`
/// bytes in where it has one.
#[derive(Clone, Copy)]
pub(crate) enum Case {
    /// hash() of `len` bytes starting `offset` bytes into the input.
    Hash { offset: usize, len: usize },
    /// hash_many() of `count` messages of `len` bytes, in slots of whole
    /// blocks, zero between messages, the batch's base `offset` bytes past
    /// an allocation's start.
    Many { offset: usize, len: usize, count: usize },
    /// keyed_hash() of `len` bytes, keyed by the previous case's output.
    Keyed { len: usize },
    /// derive_key() over `len` bytes.
    Derive { len: usize },
    /// `out` bytes of extended output from hashing `len` bytes, read
    /// from output position `skip`.
    Xof { len: usize, skip: u64, out: usize },
}

use Case::*;

const KIB: usize = 1024;

/// Unified six-case startup table shared across x86-64 and AArch64 (#375):
/// exercises scalar ALU, `.rodata` IV, active SIMD vector unit (NEON+SHA-3 /
/// SSE4.1 / AVX2 / AVX-512), SME2 streaming matrix unit where `rdsvl` reports
/// 64 bytes / 16 `u32` lanes (on SME2 hosts via the 17×64 B batch), tree
/// parent folding, batch dispatch + tail, `Keyed`/`DeriveKey` domain
/// separation, and `ChunkState` + `OutputReader` XOF seek/fill.
pub(crate) const CASES: &[Case] = &[
    // a block and a byte, unaligned: scalar path and IV
    Hash { offset: 1, len: 65 },
    // four chunks and a block, unaligned: active vector unit and tree fold
    Hash { offset: 3, len: 4 * KIB + 65 },
    // seventeen 64-byte messages, unaligned: batch dispatch, vector/SME2 unit and tail
    Many { offset: 1, len: 64, count: 17 },
    // keyed hashing: domain flags and key loading
    Keyed { len: 100 },
    // key derivation: context hashing and material flags
    Derive { len: 64 },
    // extended output from an unaligned position
    Xof { len: 100, skip: 37, out: 300 },
];

/// The largest input any case reads, offset included.
pub(crate) const INPUT_LEN: usize = 4 * KIB + 128;

/// The most output any case writes (`17 × 32 B` for `Many`, `300 B` for `Xof`).
pub(crate) const OUTPUT_LEN: usize = 17 * crate::OUT_LEN;

/// The largest batch a Many case lays out, offset included (`17 × 64 + 1`).
const BATCH_LEN: usize = 17 * 64 + 1;

/// The most messages a Many case holds.
const BATCH_COUNT: usize = 17;

/// Fill `input` with the starting bytes: little-endian words i * 0x9E3779B97F4A7C15.
#[cold]
pub(crate) fn fill(input: &mut [u8]) {
    for (i, word) in input.chunks_mut(8).enumerate() {
        let bytes = (i as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15).to_le_bytes();
        word.copy_from_slice(&bytes[..word.len()]);
    }
}

/// The context derive_key uses.
pub(crate) const CONTEXT: &str = "blake3-servil self-test";

/// A case's outputs as one 64-bit word: FNV-1a over their bytes. It needs
/// no hash of its own; a wrong output changes it but for a 2^-64 chance.
#[cold]
pub(crate) fn fold(bytes: &[u8]) -> u64 {
    bytes.iter().fold(0xcbf2_9ce4_8422_2325, |h, &b| (h ^ u64::from(b)).wrapping_mul(0x0000_0100_0000_01b3))
}

/// Run the cases in order, chained: before each, the first 32 bytes of the
/// previous case's output (zeros before the first) overwrite the start of
/// its input (of every message, in a batch), as much as it reads, and are
/// the key a keyed case takes; so every output depends on every earlier
/// one. `outputs` hashes one case into its buffer and returns how many
/// bytes it wrote; `check` sees each case's fold as it comes.
#[cold]
#[inline(never)]
pub(crate) fn chain(mut outputs: impl FnMut(Case, &[u8], &[u8; 32], &mut [u8]) -> usize, mut check: impl FnMut(usize, u64)) {
    let mut input = [0u8; INPUT_LEN];
    fill(&mut input);
    let mut out = [0u8; OUTPUT_LEN];
    let mut previous = [0u8; 32];
    for (index, &case) in CASES.iter().enumerate() {
        let (start, len, count) = match case {
            Hash { offset, len } => (offset, len, 1),
            Many { len, count, .. } => (0, len, count),
            Keyed { len } | Derive { len } | Xof { len, .. } => (0, len, 1),
        };
        let n = len.min(32);
        for message in 0..count {
            input[start + message * len..][..n].copy_from_slice(&previous[..n]);
        }
        let written = outputs(case, &input, &previous, &mut out);
        let output = &out[..written];
        check(index, fold(output));
        previous.copy_from_slice(&output[..32]);
    }
}

/// Each case's fold, from official BLAKE3 1.8.7 (the unit test
/// `self_test_matches_official_blake3` checks them, and prints this table
/// when it differs).
const EXPECTED: [u64; 6] = [0x64e806087be9bc85, 0xf457a07b621c80bd, 0xfbcd1940ee3fef65, 0x87d8b40e9f0d1f2a, 0xbfb199958d9d891c, 0x4046600f843ad985];

/// A case's outputs from this build, into `out`, through the entry points'
/// bodies from `platform`; returns `(written_len, sme2_verified)` where
/// `sme2_verified` is `true` only when a full 16-lane SME2 kernel actually
/// executed and was accepted by the live SVL/TPIDR2 guard.
#[cold]
pub(crate) fn outputs(platform: Platform, case: Case, input: &[u8], previous: &[u8; 32], out: &mut [u8]) -> (usize, bool) {
    let words = |key: &[u8; 32]| crate::platform::words_from_le_bytes_32(key);
    let mut digest = |hash: crate::Hash| {
        out[..32].copy_from_slice(hash.as_bytes());
        (32, false)
    };
    match case {
        Hash { offset, len } => digest(crate::hash_serial_from(platform, &input[offset..][..len], crate::IV, 0, false)),
        Many { offset, len, count } => many(platform, &input[..len * count], offset, len, &mut out[..count * crate::OUT_LEN]),
        Keyed { len } => digest(crate::hash_serial_from(platform, &input[..len], &words(previous), crate::KEYED_HASH, false)),
        Derive { len } => {
            let context = crate::hash_serial_from(platform, CONTEXT.as_bytes(), crate::IV, crate::DERIVE_KEY_CONTEXT, false);
            digest(crate::hash_serial_from(platform, &input[..len], &words(context.as_bytes()), crate::DERIVE_KEY_MATERIAL, false))
        }
        Xof { len, skip, out: n } => (xof(platform, &input[..len], skip, &mut out[..n]), false),
    }
}

/// Extended output of `input` from position `skip`, into `out`.
///
/// The single-chunk self-test case runs through `ChunkState` + `OutputReader`
/// directly on every target so `initialize()` avoids placing `Hasher`/`CvStack`
/// (~26 KiB) on the calling thread's stack and lets `--gc-sections` drop
/// `Hasher` in one-shot / `TreeHasher` binaries.
#[cold]
#[inline(never)]
fn xof(platform: Platform, input: &[u8], skip: u64, out: &mut [u8]) -> usize {
    assert!(input.len() <= crate::CHUNK_LEN, "self-test XOF case fits in one chunk");
    let mut chunk = crate::ChunkState::new(crate::IV, 0, 0, platform);
    chunk.update(input);
    let mut reader = crate::OutputReader::new(chunk.output());
    reader.set_position(skip);
    reader.fill(out);
    out.len()
}

/// hash_many() of `messages`, `len` bytes each, laid out in slots `offset`
/// bytes into a buffer of its own; the digests in `out`. Returns
/// `(out.len(), sme2_verified)`.
#[cold]
#[inline(never)]
fn many(platform: Platform, messages: &[u8], offset: usize, len: usize, out: &mut [u8]) -> (usize, bool) {
    let slot = crate::many::slot_len(len);
    let count = out.len() / crate::OUT_LEN;
    let mut buffer = [0u8; BATCH_LEN];
    let batch = &mut buffer[offset..][..slot * count];
    for (message, bytes) in batch.chunks_mut(slot).zip(messages.chunks(len.max(1))) {
        message[..len].copy_from_slice(&bytes[..len]);
    }
    let mut digests = [[0u8; crate::OUT_LEN]; BATCH_COUNT];
    // Sound: `buffer` is zero-initialized, `batch` spans `count` whole
    // `slot`-byte slots (`slot = slot_len(len)`), and only `message[..len]`
    // was written so trailing padding bytes `message[len..slot]` remain zero.
    let part = unsafe { crate::throughput::Part::from_checked_slots(batch, len, slot) };
    #[cfg(target_arch = "aarch64")]
    let sme2_verified = if matches!(platform, Platform::SME2) && len == crate::BLOCK_LEN && count >= 2 {
        let turn = crate::platform::Sme2Turn::take(platform, true);
        crate::many::hash_run(batch, crate::IV, 0, &mut digests[..count], turn.platform())
    } else {
        crate::hash_many_serial_from(platform, part, crate::IV, 0, &mut digests[..count]);
        false
    };
    #[cfg(not(target_arch = "aarch64"))]
    let sme2_verified = {
        crate::hash_many_serial_from(platform, part, crate::IV, 0, &mut digests[..count]);
        false
    };
    for (to, digest) in out.chunks_mut(crate::OUT_LEN).zip(&digests) {
        to.copy_from_slice(digest);
    }
    (out.len(), sme2_verified)
}

/// Run every startup self-test case and stop on the first that differs
/// from the reference, returning `(verified_platform, checked)` without
/// publishing. Separating verification from `platform.record()` guarantees
/// verification completes before publication, and on AArch64 ensures
/// `Platform::SME2` is published only if the SME2 matrix unit actually ran
/// and matched (falling back to verified `Platform::NEON` if SME2 declined).
#[cold]
fn run_checks() -> (Platform, usize) {
    // A kernel's panic, as a test plants it: the guard in ensure_slow
    // stops the process for it.
    #[cfg(test)]
    if PLANTED_FAILURE.load(core::sync::atomic::Ordering::Relaxed) {
        panic!("a kernel's panic, planted by a test");
    }
    compiled_features_present();
    let platform = Platform::detect_unchecked();
    let mut checked = 0;
    #[cfg(target_arch = "aarch64")]
    let mut sme2_verified = false;
    #[cfg(test)]
    let mut index = 0;
    chain(
        |case, input, previous, out| {
            let (written, ran_sme2) = outputs(platform, case, input, previous, out);
            #[cfg(target_arch = "aarch64")]
            {
                sme2_verified |= ran_sme2;
            }
            #[cfg(not(target_arch = "aarch64"))]
            let _ = ran_sme2;
            // A wrong digest a test plants in one case, as a CPU or build
            // that computes one would give.
            #[cfg(test)]
            {
                if index == PLANTED_WRONG_CASE.load(core::sync::atomic::Ordering::Relaxed) {
                    out[written - 1] ^= 1;
                }
                index += 1;
            }
            written
        },
        |index, folded| {
            checked += 1;
            if folded != EXPECTED[index] {
                fail_stop();
            }
        },
    );
    #[cfg(target_arch = "aarch64")]
    let platform = if matches!(platform, Platform::SME2) && !sme2_verified { Platform::NEON } else { platform };
    #[cfg(test)]
    if HOLD_RUN.load(core::sync::atomic::Ordering::Relaxed) {
        IN_RUN.store(true, core::sync::atomic::Ordering::Release);
        while HOLD_RUN.load(core::sync::atomic::Ordering::Acquire) {
            std::thread::yield_now();
        }
    }
    (platform, checked)
}

/// Run every startup self-test case and publish the verified platform once.
fn run() -> usize {
    let (platform, checked) = run_checks();
    platform.record();
    checked
}

/// Stop when this binary was compiled to assume an instruction that this
/// CPU runs as another one instead of trapping: x86's LZCNT and TZCNT
/// (BMI1) run as BSR and BSF on CPUs without them (Intel before Haswell),
/// silently giving other values (QEMU's Ivy Bridge: leading_zeros(1 << 20)
/// is 20, not 43). Every other instruction the compiler could assume traps
/// on a CPU without it (SIGILL), which already stops the program. The
/// check reads the CPU (CPUID) only in a build that assumes them.
fn compiled_features_present() {
    crate::platform::compiled_features_present();
}

/// Uncatchable crash-only termination: performs no diagnostic I/O, starts no
/// threads, installs no signal handlers, and arms or disarms no timers.
///
/// - Unix: calls `abort()` (`SIGABRT`).
/// - Windows: calls `TerminateProcess(GetCurrentProcess(), 0xC000_0409)`
///   (`STATUS_STACK_BUFFER_OVERRUN`, uncatchable by unwind/SEH), falling back
///   to a looping architectural trap.
/// - Bare metal (`target_os = "none"`): looping architectural trap (`ud2`,
///   `brk #1`, `ebreak`, or `udf #0`).
#[cfg(any(target_os = "linux", target_os = "macos", target_os = "freebsd", target_os = "openbsd", target_os = "netbsd"))]
#[cold]
pub(crate) fn fail_stop() -> ! {
    // Sound: `abort()` does not return.
    unsafe { crate::os::abort() }
}

#[cfg(any(target_os = "windows", target_os = "none"))]
#[cold]
fn arch_fail_stop() -> ! {
    #[cfg(target_arch = "x86_64")]
    // Sound: fail-stop loops over an architectural trap instruction so even an
    // exception handler that advances PC retraps and can never fall through.
    unsafe {
        core::arch::asm!("2:", "ud2", "jmp 2b", options(noreturn, nomem, nostack));
    }
    #[cfg(target_arch = "aarch64")]
    // Sound: fail-stop loops over an architectural trap instruction so even an
    // exception handler that advances PC retraps and can never fall through.
    unsafe {
        core::arch::asm!("2:", "brk #1", "b 2b", options(noreturn, nomem, nostack));
    }
    #[cfg(target_arch = "riscv64")]
    // Sound: fail-stop loops over an uncompressed 4-byte `ebreak`
    // (`.option norvc` prevents compressing `ebreak` + `j` into 4 total bytes)
    // so an exception handler advancing `mepc` by 2 or 4 retraps and never falls through.
    unsafe {
        core::arch::asm!(".option push", ".option norvc", "2:", "ebreak", "j 2b", ".option pop", options(noreturn, nomem, nostack));
    }
    #[cfg(target_arch = "arm")]
    // Sound: fail-stop loops over an architectural undefined-instruction trap
    // (`udf #0`) so even a fault handler advancing PC retraps and never falls through.
    unsafe {
        core::arch::asm!("2:", "udf #0", "b 2b", options(noreturn, nomem, nostack));
    }
}

#[cfg(target_os = "windows")]
#[cold]
pub(crate) fn fail_stop() -> ! {
    // STATUS_STACK_BUFFER_OVERRUN: hard process termination with the Windows
    // fail-fast-style exit code (uncatchable by Rust unwind/SEH handlers).
    const EXIT_FAIL_FAST: u32 = 0xC000_0409;
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetCurrentProcess() -> *mut core::ffi::c_void;
        fn TerminateProcess(h_process: *mut core::ffi::c_void, u_exit_code: u32) -> i32;
    }
    // Sound: terminates the current process unconditionally with `EXIT_FAIL_FAST`.
    unsafe {
        let _ = TerminateProcess(GetCurrentProcess(), EXIT_FAIL_FAST);
    }
    arch_fail_stop()
}

#[cfg(target_os = "none")]
#[cold]
pub(crate) fn fail_stop() -> ! {
    arch_fail_stop()
}

/// Test-only rendezvous hooks so a subprocess test can hold the real winner
/// inside `run()` while verifying publication ordering and concurrent-init fail-stop.
#[cfg(test)]
static HOLD_RUN: core::sync::atomic::AtomicBool = core::sync::atomic::AtomicBool::new(false);
#[cfg(test)]
static IN_RUN: core::sync::atomic::AtomicBool = core::sync::atomic::AtomicBool::new(false);

/// A failure a test plants in the self-test's run (test builds only), as
/// a CPU or build that computes wrong digests would fail it.
#[cfg(test)]
static PLANTED_FAILURE: core::sync::atomic::AtomicBool = core::sync::atomic::AtomicBool::new(false);

/// The case whose last output byte a test flips (test builds only); none
/// by default.
#[cfg(test)]
static PLANTED_WRONG_CASE: core::sync::atomic::AtomicUsize = core::sync::atomic::AtomicUsize::new(usize::MAX);

/// Run the self-test unless a verified platform has already been published in
/// `DETECTED`. `platform::is_initialized()` loads `DETECTED` with `Acquire`,
/// pairing with `Platform::record`'s `Release` store at the end of `run()`.
#[inline]
pub(crate) fn ensure() {
    if !crate::platform::is_initialized() {
        ensure_slow();
    }
}

/// Drop guard that turns any panic inside a crash-only critical section
/// (startup self-test or mid-mutation delegated update) into an uncatchable stop.
pub(crate) struct Failed;
impl Drop for Failed {
    fn drop(&mut self) {
        fail_stop();
    }
}

/// Startup self-test transition via `DETECTED`'s low byte (`0 -> INITIALIZING -> platform`).
///
/// Post-initialization calls return immediately (`AlreadyInitialized`). A
/// concurrent `initialize()` call while another thread is still running the
/// startup self-test violates the single-threaded startup-coordination contract
/// and immediately `fail_stop()`s (`ConcurrentInit`), eliminating OS wait
/// primitives and fork-mid-init state from `blake3-servil-core`.
#[cold]
#[inline(never)]
fn ensure_slow() {
    match crate::platform::try_begin_init() {
        crate::platform::InitClaim::Claimed => {
            let failed = Failed;
            run();
            core::mem::forget(failed);
        }
        crate::platform::InitClaim::AlreadyInitialized => {}
        crate::platform::InitClaim::ConcurrentInit => fail_stop(),
    }
}

#[cfg(test)]
mod test {
    use super::*;

    /// True when running under CI's emulated ISA runner (`BLAKE3_EMULATED=1`,
    /// or Cargo's target runner executable for this target architecture is
    /// Intel SDE or QEMU), where child startup and self-test execution are
    /// slower than on native hardware. Defined as a test-only macro so every
    /// call expands inside its `#[test]` body without adding non-test code.
    macro_rules! under_emulator {
        () => {{
            std::env::var_os("BLAKE3_EMULATED").is_some_and(|v| !v.is_empty() && v != "0") || {
                let var = if cfg!(target_arch = "x86_64") {
                    Some("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER")
                } else if cfg!(target_arch = "aarch64") {
                    Some("CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_RUNNER")
                } else {
                    None
                };
                var.and_then(std::env::var_os).is_some_and(|v| {
                    let s = v.to_string_lossy();
                    let exe = s.split_whitespace().next().unwrap_or("");
                    let name = std::path::Path::new(exe).file_name().and_then(|n| n.to_str()).unwrap_or("");
                    matches!(name, "sde" | "sde64") || name.starts_with("qemu-")
                })
            }
        }};
    }

    /// The startup run checks only the minimal six-case table and exercises
    /// each active hardware execution unit on this machine (#375).
    #[test]
    fn test_self_test_run_checks_every_case() {
        crate::RAN.with(|r| r.set(0));
        crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
        crate::RAN_KERNEL_WIDTHS.with(|v| v.borrow_mut().clear());
        let checked = run();
        assert_eq!(CASES.len(), 6, "startup self-test must stay at the minimal 6-case table (#375)");
        assert_eq!(checked, 6, "startup self-test must run only the 6 minimal cases, not per-kernel passes (#375)");
        assert!(
            CASES.iter().any(|c| matches!(c, Many { count, .. } if *count >= 17)),
            "startup self-test must include a >=17-message batch to cross 16-lane AVX-512/SME2 thresholds"
        );
        #[cfg(target_arch = "aarch64")]
        {
            assert_eq!(crate::RAN.with(|r| r.get()) & crate::Ran::TurnTaken as u32, 0, "unexpected SME2 turn contention in isolated self-test");
            let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
            // Exclude scalar integer entries (`c1`, `c1u`, `b1`, `b1_32`, `x1`) so only a real NEON
            // vector kernel satisfies the vector-unit check (#375).
            let neon_vec_entries: std::vec::Vec<usize> = crate::neon_hybrid::entries()
                .into_iter()
                .filter(|(n, _)| !matches!(n.as_str(), "c1" | "c1u" | "b1" | "b1_32" | "x1"))
                .map(|(_, p)| p as usize)
                .collect();
            assert!(ran.iter().any(|p| neon_vec_entries.contains(p)), "startup self-test must exercise a NEON vector kernel");
            if crate::platform::hardware_sme2_for_test() {
                let sme2_entries: std::vec::Vec<usize> = crate::sme2::entries().into_iter().map(|(_, p)| p as usize).collect();
                assert!(ran.iter().any(|p| sme2_entries.contains(p)), "startup self-test must exercise SME2 on SME2 hosts");
            }
        }
        #[cfg(target_arch = "x86_64")]
        {
            let widths = crate::RAN_KERNEL_WIDTHS.with(|v| v.borrow().clone());
            match Platform::detect_unchecked() {
                Platform::AVX512 => {
                    let legacy = crate::avx512::ffi::blake3_servil_hash_many_avx512 as *const () as usize;
                    let wide: std::vec::Vec<usize> = crate::avx512_32::entries().into_iter().map(|(_, p)| p as usize).collect();
                    let packed: std::vec::Vec<usize> = crate::ffi_packed::entries_avx512().into_iter().map(|(_, p)| p as usize).collect();
                    assert!(
                        widths.iter().any(|&(entry, count)| (entry == legacy || wide.contains(&entry) || packed.contains(&entry)) && count >= 16),
                        "startup self-test must reach the 16-lane AVX-512 FFI entry directly, saw {widths:?}"
                    );
                }
                Platform::AVX2 => {
                    let avx2 = crate::avx2::ffi::blake3_servil_hash_many_avx2 as *const () as usize;
                    assert!(
                        widths.iter().any(|&(entry, count)| entry == avx2 && count >= 8),
                        "startup self-test must reach the 8-lane AVX2 FFI entry directly, saw {widths:?}"
                    );
                }
                Platform::SSE41 => {
                    let sse41 = crate::sse41::ffi::blake3_servil_hash_many_sse41 as *const () as usize;
                    assert!(
                        widths.iter().any(|&(entry, count)| entry == sse41 && count >= 4),
                        "startup self-test must reach the 4-lane SSE4.1 FFI entry directly, saw {widths:?}"
                    );
                }
            }
        }
    }

    /// `is_initialized_word` rejects both `0` (uninitialized) and `1`
    /// (`INITIALIZING`) regardless of high-byte cache bits, and accepts
    /// published platform discriminants (`>= 3`).
    #[test]
    fn test_detected_init_word_encoding() {
        assert!(!crate::platform::is_initialized_word(0x0000));
        assert!(!crate::platform::is_initialized_word(0xff00));
        assert!(!crate::platform::is_initialized_word(0x0001));
        assert!(!crate::platform::is_initialized_word(0xff01));
        assert!(!crate::platform::is_initialized_word(0x0002));
        assert!(crate::platform::is_initialized_word(0x0003));
        assert!(crate::platform::is_initialized_word(0xff06));
    }

    /// Verifies `DETECTED` startup state transitions in isolated child processes:
    /// 1. While `initialize()` is mid-self-test, `is_initialized()` remains
    ///    `false`, `Platform::detect()` panics, and once verification completes,
    ///    `platform.record()` preserves high-byte cache bits and subsequent
    ///    concurrent `initialize()` calls are idempotent no-ops.
    /// 2. A concurrent `initialize()` call while another thread is still
    ///    running the startup self-test breaks the caller startup-coordination
    ///    contract and immediately `fail_stop()`s.
    #[test]
    fn test_detected_init_publication_and_concurrent_init_aborts_fail_stop() {
        use core::sync::atomic::Ordering::{Acquire, Release};
        const CHILD: &str = "BLAKE3_SERVIL_TEST_INIT_CONTRACT";
        if let Ok(mode) = std::env::var(CHILD) {
            crate::platform::seed_high_bits_for_test(0x0200);
            assert!(!crate::platform::is_initialized(), "high bits alone must not mark platform initialized");
            HOLD_RUN.store(true, Release);
            let winner = std::thread::spawn(crate::initialize);
            while !IN_RUN.load(Acquire) {
                std::thread::yield_now();
            }
            // Winner holds `DETECTED` low byte == `INITIALIZING` (1): publication
            // must not have occurred and `Platform::detect()` must still refuse.
            assert!(!crate::platform::is_initialized(), "platform must not be published before startup checks finish");
            assert!(std::panic::catch_unwind(crate::platform::Platform::detect).is_err(), "Platform::detect() must panic while initializing");
            if mode == "race" {
                // Violating caller startup coordination must fail-stop immediately.
                let _ = std::panic::catch_unwind(crate::initialize);
                std::process::exit(0);
            }
            HOLD_RUN.store(false, Release);
            winner.join().expect("winner completed");
            assert!(crate::platform::is_initialized());
            assert_ne!(crate::platform::high_bits_for_test() & 0x0200, 0, "platform.record() must preserve high-byte cache bits");
            // Post-init concurrent calls to `initialize()` are idempotent no-ops.
            let callers: std::vec::Vec<_> = (0..4).map(|_| std::thread::spawn(crate::initialize)).collect();
            for c in callers {
                c.join().expect("post-init initialize() is idempotent");
            }
            std::process::exit(0);
        }
        let run_child = |mode: &str| {
            let mut child = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "self_test::test::test_detected_init_publication_and_concurrent_init_aborts_fail_stop", "--nocapture", "--test-threads", "1"])
                .env(CHILD, mode)
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .expect("spawn child");
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(if under_emulator!() { 30 } else { 10 });
            loop {
                if let Some(status) = child.try_wait().expect("try_wait") {
                    return status;
                }
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!("child mode={mode} timed out");
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
        };
        let ok_status = run_child("publish");
        assert!(ok_status.success(), "publish child failed: {ok_status:?}");
        let race_status = run_child("race");
        #[cfg(unix)]
        {
            use std::os::unix::process::ExitStatusExt as _;
            assert_eq!(race_status.signal(), Some(6), "concurrent uninitialized initialize() must SIGABRT: {race_status:?}");
        }
        #[cfg(target_os = "windows")]
        assert_eq!(race_status.code(), Some(0xC000_0409u32 as i32), "concurrent uninitialized initialize() must fail-fast: {race_status:?}");
    }

    /// `outputs` as `chain` takes it: the bytes written into its buffer.
    /// On an SME2 host, if the SME2 kernel declines during startup (e.g., due
    /// to an unexpected SVL or TPIDR2 state), public `initialize()`
    /// must downgrade the verified platform to `Platform::NEON` and keep it
    /// downgraded on subsequent `initialize()` calls. Runs in its own nextest
    /// process on both native Arm and QEMU.
    #[cfg(target_arch = "aarch64")]
    #[test]
    fn test_declined_sme2_startup_publishes_neon_not_sme2() {
        use core::sync::atomic::Ordering::Relaxed;
        if !crate::platform::hardware_sme2_for_test() {
            return;
        }
        crate::sme2::PLANTED_SME2_DECLINE.store(true, Relaxed);
        crate::initialize();
        assert_eq!(Platform::detect(), Platform::NEON, "declined SME2 startup must publish verified NEON");
        assert!(!crate::__private::has_sme2(), "has_sme2() must be false after declined SME2 startup");
        // Clearing the decline flag and calling `initialize()` again must NOT
        // promote the already-published NEON selection back to SME2.
        crate::sme2::PLANTED_SME2_DECLINE.store(false, Relaxed);
        crate::initialize();
        assert_eq!(Platform::detect(), Platform::NEON, "subsequent initialize() must not promote NEON back to SME2");
        assert!(!crate::__private::has_sme2(), "has_sme2() must stay false after subsequent initialize()");
    }

    /// On an SME2 host without a declined kernel, public `initialize()`
    /// verifies and publishes `Platform::SME2`. Separate nextest test process.
    #[cfg(target_arch = "aarch64")]
    #[test]
    fn test_accepted_sme2_startup_publishes_sme2() {
        if !crate::platform::hardware_sme2_for_test() {
            return;
        }
        crate::initialize();
        assert_eq!(Platform::detect(), Platform::SME2, "accepted SME2 startup must publish SME2");
        assert!(crate::__private::has_sme2(), "has_sme2() must be true after accepted SME2 startup");
    }
}

/// The self-test's stop, verified in a child process.
#[cfg(all(test, unix))]
mod stops {
    use super::*;

    /// A wrong digest in any one case stops the process, naming that case:
    /// each of the startup chain's six cases, one child process each (all at
    /// once), with that case's last output byte flipped (BLAKE3 #238's
    /// extra mutations: no test made a case's comparison fail, so the check
    /// `folded != EXPECTED[index]` could be `false` and the self-test pass
    /// any digest).
    #[test]
    fn test_a_wrong_digest_in_any_case_stops_the_process() {
        use core::sync::atomic::Ordering::Relaxed;
        const CHILD: &str = "BLAKE3_SERVIL_TEST_WRONG_CASE";
        if let Some(case) = std::env::var_os(CHILD) {
            PLANTED_WRONG_CASE.store(case.to_str().unwrap().parse().unwrap(), Relaxed);
            run();
            std::process::exit(0);
        }
        let children: std::vec::Vec<_> = (0..CASES.len())
            .map(|case| {
                let child = std::process::Command::new(std::env::current_exe().unwrap())
                    .args(["--exact", "self_test::stops::test_a_wrong_digest_in_any_case_stops_the_process", "--nocapture", "--test-threads", "1"])
                    .env(CHILD, std::format!("{case}"))
                    .stdout(std::process::Stdio::null())
                    .stderr(std::process::Stdio::piped())
                    .spawn()
                    .expect("the test binary runs again");
                (case, child)
            })
            .collect();
        use std::os::unix::process::ExitStatusExt as _;
        for (case, child) in children {
            let out = child.wait_with_output().unwrap();
            assert_eq!(out.status.signal(), Some(6), "case {case}: the child stops: {:?}", out.status);
            assert!(
                out.stderr.is_empty(),
                "case {case}: crash-only fail-stop must do zero stderr I/O, got {:?}",
                std::string::String::from_utf8_lossy(&out.stderr)
            );
        }
    }

    /// A self-test that fails stops the process: no caller can catch it
    /// and go on hashing wrong digests (aborts with SIGABRT). Run in a child
    /// process of this test binary, which plants a kernel's panic and calls
    /// the self-test inside catch_unwind, as a careless caller might: the
    /// child must die of SIGABRT. With the guard broken it would catch the
    /// panic and exit 0 (the mutation check had the guard OPEN: no test made
    /// the self-test fail).
    #[test]
    fn test_a_failing_self_test_stops_the_process() {
        use core::sync::atomic::Ordering::Relaxed;
        const CHILD: &str = "BLAKE3_SERVIL_TEST_PLANTED_FAILURE";
        if std::env::var_os(CHILD).is_some() {
            crate::platform::seed_high_bits_for_test(0);
            PLANTED_FAILURE.store(true, Relaxed);
            let _ = std::panic::catch_unwind(ensure_slow);
            std::process::exit(0);
        }
        let out = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "self_test::stops::test_a_failing_self_test_stops_the_process", "--nocapture", "--test-threads", "1"])
            .env(CHILD, "1")
            .output()
            .expect("the test binary runs again");
        use std::os::unix::process::ExitStatusExt as _;
        assert_eq!(out.status.signal(), Some(6), "the child aborts (SIGABRT): {:?}", out.status);
    }

    /// Crash-only `fail_stop` must perform zero stderr I/O, must not clobber
    /// any pre-existing host `alarm()`, and must abort with `SIGABRT` even
    /// when `STDERR_FILENO` is closed.
    #[test]
    fn test_fail_stop_does_no_stderr_io_and_preserves_host_alarm() {
        use std::os::unix::process::ExitStatusExt as _;
        const CHILD: &str = "BLAKE3_SERVIL_TEST_CRASH_ONLY_STOP";
        if let Ok(mode) = std::env::var(CHILD) {
            if mode == "alarm" {
                extern "C" fn on_sigabrt(_sig: libc::c_int) {
                    let rem = unsafe { libc::alarm(0) };
                    // Exit 100 only if the original 45 s host alarm stayed armed (>= 20 s left),
                    // rejecting any regression that arms a short watchdog or clears it with alarm(0).
                    unsafe { libc::_exit(if rem >= 20 { 100 } else { 101 }) };
                }
                unsafe {
                    libc::signal(libc::SIGABRT, on_sigabrt as *const () as usize);
                    libc::alarm(45);
                }
            } else {
                unsafe {
                    libc::close(libc::STDERR_FILENO);
                }
            }
            PLANTED_WRONG_CASE.store(0, core::sync::atomic::Ordering::Relaxed);
            run();
            std::process::exit(0);
        }
        let out = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "self_test::stops::test_fail_stop_does_no_stderr_io_and_preserves_host_alarm", "--nocapture", "--test-threads", "1"])
            .env(CHILD, "alarm")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::piped())
            .output()
            .expect("spawn child");
        assert_eq!(out.status.code(), Some(100), "fail_stop must preserve host alarm(45) (>= 20s remaining): {:?}", out.status);
        assert!(out.stderr.is_empty(), "fail_stop must write zero bytes to stderr: {:?}", std::string::String::from_utf8_lossy(&out.stderr));

        let closed = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "self_test::stops::test_fail_stop_does_no_stderr_io_and_preserves_host_alarm", "--nocapture", "--test-threads", "1"])
            .env(CHILD, "closed")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::piped())
            .output()
            .expect("spawn child");
        assert_eq!(closed.status.signal(), Some(6), "closed-stderr fail_stop must SIGABRT: {:?}", closed.status);
        assert!(closed.stderr.is_empty());
    }

    /// `self_test::xof` uses `ChunkState` directly across all targets and
    /// matches fixed golden BLAKE3 XOF output up to a full 1 KiB chunk.
    #[test]
    fn test_self_test_xof_matches_official_on_full_chunk() {
        crate::initialize();
        let mut input = [0u8; crate::CHUNK_LEN];
        fill(&mut input);
        let platform = Platform::detect();
        let mut g = crate::test_support::Golden::new("self_test_xof_full_chunk");
        for &(len, skip, out_len) in &[(0usize, 0u64, 64usize), (100, 37, 300), (crate::CHUNK_LEN, 129, 256)] {
            let mut got = [0u8; 300];
            let written = xof(platform, &input[..len], skip, &mut got[..out_len]);
            assert_eq!(written, out_len);
            g.add(&got[..out_len]);
        }
        g.check(0x6be0_787a_4025_eab6);
    }

    /// Startup self-test must fit cleanly inside a 128 KiB thread stack on
    /// every platform (#509).
    #[test]
    fn test_self_test_fits_in_128kib_thread_stack() {
        let checked = std::thread::Builder::new()
            .name("self-test-128k".into())
            .stack_size(128 * 1024)
            .spawn(|| {
                let n = run();
                assert_eq!(
                    crate::convenience::hash(b"").as_bytes(),
                    &crate::test_support::from_hex("af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262")
                );
                n
            })
            .expect("spawn 128 KiB stack thread")
            .join()
            .expect("startup self-test must not overflow a 128 KiB thread stack");
        assert!(checked >= CASES.len(), "self-test ran fewer than CASES.len() checks");
    }
}

#[cfg(all(test, target_os = "windows"))]
mod windows_stops {
    use super::*;

    #[test]
    fn test_windows_fail_stop_terminates_without_stderr_io() {
        const CHILD: &str = "BLAKE3_WIN_STOP_CHILD";
        if std::env::var_os(CHILD).is_some() {
            PLANTED_WRONG_CASE.store(0, core::sync::atomic::Ordering::Relaxed);
            run();
            std::process::exit(0);
        }
        let out = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "self_test::windows_stops::test_windows_fail_stop_terminates_without_stderr_io", "--nocapture", "--test-threads", "1"])
            .env(CHILD, "1")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::piped())
            .output()
            .expect("spawn child");
        assert_eq!(out.status.code(), Some(0xC000_0409u32 as i32), "expected Windows fail-fast exit code: {:?}", out.status);
        assert!(out.stderr.is_empty(), "crash-only fail-stop must do zero stderr I/O: {:?}", std::string::String::from_utf8_lossy(&out.stderr));
    }
}
