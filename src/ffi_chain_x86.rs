//! x86-64 AVX-512 (32-lane double-pumped, 16-lane, and single-entry 16-lane
//! varlen) and AVX2 (8-lane and single-entry 8-lane varlen) fused multi-step
//! hash-chain FFI wrappers for 32-byte (`chain32_trunc16`, #584) and 36-byte
//! (`chain36_trunc20`, N=20) chain slots.

use super::{STACK_QUEUE_CAP, hash_chain_padded};
use crate::{CVWords, platform::Platform};

/// Minimum chain remainder padded into one 8-lane AVX2 call instead of serial
/// loops (on AVX-512/AVX2, 2 serial chains cost ~6.4 us/59 steps vs ~4.5 us
/// for an 8-lane padded AVX2 burst).
pub(super) const PAD_SIMD_MIN: usize = 2;

type FixedKernel = unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8, u32);
type VarlenKernel = unsafe extern "C" fn(*const u8, *const u32, *const usize, u64, *const u32, *mut u8);

#[inline]
const fn fixed_kernels<const IN: usize, const OUT: usize>() -> (FixedKernel, FixedKernel, FixedKernel) {
    match (IN, OUT) {
        (32, 16) => {
            (ffi_x86::blake3_servil_avx512_chain32_x32_trunc16, ffi_x86::blake3_servil_avx512_chain32_trunc16, ffi_x86::blake3_servil_avx2_chain32_trunc16)
        }
        (36, 20) => {
            (ffi_x86::blake3_servil_avx512_chain36_x32_trunc20, ffi_x86::blake3_servil_avx512_chain36_trunc20, ffi_x86::blake3_servil_avx2_chain36_trunc20)
        }
        _ => panic!("unsupported chain shape"),
    }
}

#[inline]
const fn varlen_kernels<const IN: usize, const OUT: usize>() -> (VarlenKernel, VarlenKernel) {
    match (IN, OUT) {
        (32, 16) => (ffi_x86::blake3_servil_avx512_chain32_varlen_trunc16, ffi_x86::blake3_servil_avx2_chain32_varlen_trunc16),
        (36, 20) => (ffi_x86::blake3_servil_avx512_chain36_varlen_trunc20, ffi_x86::blake3_servil_avx2_chain36_varlen_trunc20),
        _ => panic!("unsupported chain shape"),
    }
}

/// Shared AVX-512/AVX2 single-entry varlen call (`order == null` runs the
/// in-assembly counting sort and `st == 0` copy over `0..n`; non-null `order`
/// runs the LPT-ordered wave of `n` distinct indices `< init.len()`).
///
/// # Safety
/// Caller must verify `platform` is `AVX512` or `AVX2`, `init.len() == steps.len() == out.len()`,
/// `PAD_SIMD_MIN <= n <= STACK_QUEUE_CAP <= 128`, and either `order` is null with
/// `n == init.len()` and every `steps[i] <= 64`, or `order` points to `n` distinct
/// indices `< init.len()` with `steps[idx] > 0`.
#[inline]
unsafe fn call_varlen_x86<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    order: *const usize,
    n: usize,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) -> bool {
    const _: () = assert!(STACK_QUEUE_CAP <= 128);
    const _: () = assert!(core::mem::size_of::<usize>() == 8);
    let Ok(n_u32) = u32::try_from(n) else {
        return false;
    };
    let n_and_flags = u64::from(n_u32) | (u64::from(rflags) << 32);
    let (k_avx512, k_avx2) = varlen_kernels::<IN, OUT>();
    let kernel = if matches!(platform, Platform::AVX512 { .. }) { k_avx512 } else { k_avx2 };
    crate::ran_kernel(kernel as *const ());
    // Sound: caller established the AVX-512/AVX2 platform, equal slice lengths,
    // `n <= u32::MAX`, `usize` is 64-bit, `key` holds 8 `u32` words, and `order`
    // satisfies either the null-slice or distinct-wave-indices contract.
    unsafe {
        kernel(init.as_ptr().cast(), steps.as_ptr(), order, n_and_flags, key.as_ptr(), out.as_mut_ptr().cast());
    }
    true
}

/// Fast-path whole-slice varlen entry for waves with `<= 128` chains and
/// every `steps[i] <= 64`.
///
/// # Safety
/// Caller must ensure `init.len() == steps.len() == out.len()`.
#[inline(never)]
pub(super) unsafe fn try_hash_chains_varlen_slice<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) -> bool {
    if !matches!(platform, Platform::AVX512 { .. } | Platform::AVX2 { .. })
        || init.len() != steps.len()
        || init.len() != out.len()
        || init.len() < PAD_SIMD_MIN
        || init.len() > STACK_QUEUE_CAP
    {
        return false;
    }
    let mut nz = 0usize;
    for &st in steps {
        if st > 64 {
            return false;
        }
        if st != 0 {
            nz += 1;
        }
    }
    if nz < PAD_SIMD_MIN {
        return false;
    }
    // Sound: platform, equal lengths, `PAD_SIMD_MIN <= init.len() <= STACK_QUEUE_CAP`,
    // and `steps[i] <= 64` are verified above for the null-`order` whole-slice contract.
    unsafe { call_varlen_x86(init, steps, core::ptr::null(), init.len(), key, rflags, out, platform) }
}

/// Evaluate an entire LPT-ordered wave directly against caller slices (`init`,
/// `steps`, `out`) inside a single AVX-512 or AVX2 assembly call.
///
/// # Safety
/// Caller must ensure `init.len() == steps.len() == out.len()` and that every
/// entry in `order` is distinct, strictly `< init.len()`, and has `steps[idx] > 0`.
#[inline]
pub(super) unsafe fn try_hash_chains_varlen_wave<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    order: &[usize],
    _total_work: u64,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) -> bool {
    if !matches!(platform, Platform::AVX512 { .. } | Platform::AVX2 { .. })
        || init.len() != steps.len()
        || init.len() != out.len()
        || order.len() < PAD_SIMD_MIN
        || order.len() > STACK_QUEUE_CAP
    {
        return false;
    }
    // Sound: platform, equal lengths, and `PAD_SIMD_MIN <= order.len() <= STACK_QUEUE_CAP`
    // are verified above; caller guarantees distinct in-bounds `order` indices with `steps > 0`.
    unsafe { call_varlen_x86(init, steps, order.as_ptr(), order.len(), key, rflags, out, platform) }
}

pub(super) fn hash_chain_groups<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: u32,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) -> usize {
    let (k_avx512_x32, k_avx512, k_avx2) = fixed_kernels::<IN, OUT>();
    let mut done = 0usize;

    if matches!(platform, Platform::AVX512 { .. }) {
        let groups32 = init.len() / 32;
        if groups32 != 0 {
            crate::ran_kernel(k_avx512_x32 as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `init` holds at
            // least `32 * groups32` readable `IN`-byte slots, `key` holds 8 `u32`
            // words, and `out` holds at least `32 * groups32` writable `OUT`-byte
            // slots.
            unsafe {
                k_avx512_x32(init.as_ptr().cast(), groups32 as u64, key.as_ptr(), rflags, out.as_mut_ptr().cast(), steps);
            }
            done += groups32 * 32;
        }
        let rem = init.len() - done;
        let groups16 = rem / 16;
        if groups16 != 0 {
            crate::ran_kernel(k_avx512 as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `init[done..]`
            // holds at least `16 * groups16` readable `IN`-byte slots, `key`
            // holds 8 `u32` words, and `out[done..]` holds at least
            // `16 * groups16` writable `OUT`-byte slots.
            unsafe {
                k_avx512(init[done..].as_ptr().cast(), groups16 as u64, key.as_ptr(), rflags, out[done..].as_mut_ptr().cast(), steps);
            }
            done += groups16 * 16;
        }
        let rem = init.len() - done;
        if rem >= 9 {
            hash_chain_padded::<16, IN, OUT>(&init[done..], &mut out[done..], |pin, pout| {
                crate::ran_kernel(k_avx512 as *const ());
                // Sound: `Platform::AVX512` verified AVX-512F+VL; `pin` holds
                // 16 initialized `IN`-byte chain slots, `key` holds 8 `u32`
                // words, and `pout` holds 16 writable `OUT`-byte output slots.
                unsafe {
                    k_avx512(pin, 1, key.as_ptr(), rflags, pout, steps);
                }
            });
            done += rem;
        }
    }

    if matches!(platform, Platform::AVX2 { .. } | Platform::AVX512 { .. }) {
        let rem = init.len() - done;
        let groups = rem / 8;
        if groups != 0 {
            crate::ran_kernel(k_avx2 as *const ());
            // Sound: `Platform::AVX2`/`AVX512` guarantee AVX2; `init[done..]`
            // holds at least `8 * groups` readable `IN`-byte slots, `key` holds
            // 8 `u32` words, and `out[done..]` holds at least `8 * groups`
            // writable `OUT`-byte slots.
            unsafe {
                k_avx2(init[done..].as_ptr().cast(), groups as u64, key.as_ptr(), rflags, out[done..].as_mut_ptr().cast(), steps);
            }
            done += groups * 8;
        }
        let rem = init.len() - done;
        if rem >= PAD_SIMD_MIN {
            hash_chain_padded::<8, IN, OUT>(&init[done..], &mut out[done..], |pin, pout| {
                crate::ran_kernel(k_avx2 as *const ());
                // Sound: `Platform::AVX2`/`AVX512` guarantee AVX2; `pin` holds
                // 8 initialized `IN`-byte chain slots, `key` holds 8 `u32` words,
                // and `pout` holds 8 writable `OUT`-byte output slots.
                unsafe {
                    k_avx2(pin, 1, key.as_ptr(), rflags, pout, steps);
                }
            });
            done += rem;
        }
    }

    done
}

#[cfg(test)]
pub(crate) fn entries_avx2() -> [(&'static str, *const ()); 4] {
    [
        ("avx2_chain32_trunc16", ffi_x86::blake3_servil_avx2_chain32_trunc16 as *const ()),
        ("avx2_chain32_varlen_trunc16", ffi_x86::blake3_servil_avx2_chain32_varlen_trunc16 as *const ()),
        ("avx2_chain36_trunc20", ffi_x86::blake3_servil_avx2_chain36_trunc20 as *const ()),
        ("avx2_chain36_varlen_trunc20", ffi_x86::blake3_servil_avx2_chain36_varlen_trunc20 as *const ()),
    ]
}

#[cfg(test)]
pub(crate) fn entries_avx512() -> [(&'static str, *const ()); 6] {
    [
        ("avx512_chain32_x32_trunc16", ffi_x86::blake3_servil_avx512_chain32_x32_trunc16 as *const ()),
        ("avx512_chain32_trunc16", ffi_x86::blake3_servil_avx512_chain32_trunc16 as *const ()),
        ("avx512_chain32_varlen_trunc16", ffi_x86::blake3_servil_avx512_chain32_varlen_trunc16 as *const ()),
        ("avx512_chain36_x32_trunc20", ffi_x86::blake3_servil_avx512_chain36_x32_trunc20 as *const ()),
        ("avx512_chain36_trunc20", ffi_x86::blake3_servil_avx512_chain36_trunc20 as *const ()),
        ("avx512_chain36_varlen_trunc20", ffi_x86::blake3_servil_avx512_chain36_varlen_trunc20 as *const ()),
    ]
}

mod ffi_x86 {
    unsafe extern "C" {
        pub fn blake3_servil_avx512_chain32_x32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx512_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx512_chain32_varlen_trunc16(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub fn blake3_servil_avx2_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx2_chain32_varlen_trunc16(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub fn blake3_servil_avx512_chain36_x32_trunc20(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx512_chain36_trunc20(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx512_chain36_varlen_trunc20(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub fn blake3_servil_avx2_chain36_trunc20(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx2_chain36_varlen_trunc20(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
    }
}
