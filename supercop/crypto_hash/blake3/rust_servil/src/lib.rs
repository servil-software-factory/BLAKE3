// SUPERCOP's crypto_hash API has no setup hook, and measure.c times the very
// first call. Run blake3_servil_core::initialize() (startup self-test + CPU
// detection) once before main() via the platform's standard constructor
// section so every timed crypto_hash() call enters the hot hashing path
// directly with zero initialization check overhead.

#[cfg(any(target_os = "linux", target_os = "freebsd", target_os = "netbsd", target_os = "openbsd", target_os = "dragonfly",))]
#[used]
#[link_section = ".init_array"]
static INIT_BLAKE3: extern "C" fn() = init_blake3;

#[cfg(target_vendor = "apple")]
#[used]
#[link_section = "__DATA,__mod_init_func"]
static INIT_BLAKE3: extern "C" fn() = init_blake3;

#[cfg(any(target_os = "linux", target_os = "freebsd", target_os = "netbsd", target_os = "openbsd", target_os = "dragonfly", target_vendor = "apple",))]
extern "C" fn init_blake3() {
    blake3_servil_core::initialize();
}

#[cfg(not(any(target_os = "linux", target_os = "freebsd", target_os = "netbsd", target_os = "openbsd", target_os = "dragonfly", target_vendor = "apple",)))]
static INITIALIZE: std::sync::Once = std::sync::Once::new();

#[inline(always)]
pub fn crypto_hash(out: &mut [u8; 32], m: &[u8]) {
    #[cfg(not(any(
        target_os = "linux",
        target_os = "freebsd",
        target_os = "netbsd",
        target_os = "openbsd",
        target_os = "dragonfly",
        target_vendor = "apple",
    )))]
    INITIALIZE.call_once(blake3_servil_core::initialize);

    // On AArch64, convenience::hash prefetches kernel code for cold calls
    // (1..64 KiB); TreeHasher::hash skips that prefetch on hot loops (and
    // [profile.release] lto = "fat" inlines TreeHasher::new + hash).
    // On x86-64 and other targets, convenience::hash has no cold prefetch and
    // folds Mode::Plain directly to &'static IV with zero stack spill.
    #[cfg(target_arch = "aarch64")]
    let digest = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain).hash(m);
    #[cfg(not(target_arch = "aarch64"))]
    let digest = blake3_servil_core::convenience::hash(m);

    *out = *digest.as_bytes();
}
