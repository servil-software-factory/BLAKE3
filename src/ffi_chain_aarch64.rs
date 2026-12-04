//! AArch64 SME2 + integer hybrid (19-lane fixed / 18-lane varlen) and NEON 8+3
//! (11-lane) fused multi-step hash-chain FFI wrappers for 32-byte (`chain32_trunc16`,
//! #584/#607) and 36-byte (`chain36_trunc20`, N=20) chain slots.

use super::{STACK_QUEUE_CAP, hash_chain_padded};
use crate::{CVWords, platform::Platform};

/// Minimum chain count to enter the SME2 hybrid kernels instead of 11-lane NEON.
pub(super) const SME2_CHAIN_MIN: usize = 12;

/// Minimum chain count to engage SME2 on a 1-step non-multiple-of-19 fixed batch.
const SME2_STEP1_NONMULT_MIN: usize = 72;

/// Minimum total compressions for varlen chains to enter the single-entry
/// streaming 18-lane SME2 varlen kernel instead of 11-lane NEON varlen.
pub(super) const SME2_VARLEN_MIN_WORK: u64 = 960;

/// Minimum chain remainder padded into one SIMD group instead of scalar loops.
pub(super) const PAD_SIMD_MIN: usize = 3;

type Sme2FixedKernel = unsafe extern "C" fn(*const u8, *const u32, u32, u32, *mut u8, u64) -> u64;
type Sme2VarlenKernel = unsafe extern "C" fn(*const u8, *const u32, *const usize, u64, *const u32, u32, *mut u8) -> u64;
type NeonFixedKernel = unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8, u32);
type NeonVarlenKernel = unsafe extern "C" fn(*const u8, *const u32, *const usize, u64, *const u32, u32, *mut u8);

#[inline]
const fn fixed_kernels<const IN: usize, const OUT: usize>() -> (Sme2FixedKernel, NeonFixedKernel) {
    match (IN, OUT) {
        (32, 16) => (ffi_sme2::blake3_servil_sme2_chain32_trunc16, ffi_neon::blake3_servil_neon_p11_chain32_trunc16),
        (36, 20) => (ffi_sme2::blake3_servil_sme2_chain36_trunc20, ffi_neon::blake3_servil_neon_p11_chain36_trunc20),
        _ => panic!("unsupported chain shape"),
    }
}

#[inline]
const fn varlen_kernels<const IN: usize, const OUT: usize>() -> (Sme2VarlenKernel, NeonVarlenKernel) {
    match (IN, OUT) {
        (32, 16) => (ffi_sme2::blake3_servil_sme2_chain32_varlen_trunc16, ffi_neon::blake3_servil_neon_p11_chain32_varlen_trunc16),
        (36, 20) => (ffi_sme2::blake3_servil_sme2_chain36_varlen_trunc20, ffi_neon::blake3_servil_neon_p11_chain36_varlen_trunc20),
        _ => panic!("unsupported chain shape"),
    }
}

/// Whether a fixed-step call of `(count, steps)` should run on SME2 rather than
/// staying on pure NEON.
#[inline]
pub(super) fn fixed_use_sme2(platform: Platform, count: usize, steps: u32) -> bool {
    matches!(platform, Platform::SME2 { .. })
        && ((count >= 19 && count.is_multiple_of(19))
            || (count >= 38 && steps >= 2)
            || (count >= SME2_CHAIN_MIN && (steps >= 3 || count >= SME2_STEP1_NONMULT_MIN)))
}

/// Shared AArch64 single-entry varlen call.
///
/// # Safety
/// Caller must ensure `platform` is `NEON` or `SME2`, `init.len() == steps.len() == out.len()`,
/// and either `order` is null with `1 <= n == init.len() <= 128` and every `steps[i] <= 64`,
/// or `order` points to `n` distinct indices `< init.len() < usize::MAX` with `steps[idx] > 0`.
#[inline]
unsafe fn call_varlen_aarch64<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    order: *const usize,
    n: usize,
    active_nz: usize,
    total_work: u64,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) {
    const _: () = assert!(STACK_QUEUE_CAP <= 128);
    const _: () = assert!(core::mem::size_of::<usize>() == 8);
    let (k_sme2, k_neon) = varlen_kernels::<IN, OUT>();
    if matches!(platform, Platform::SME2 { .. }) && active_nz >= SME2_CHAIN_MIN && total_work >= SME2_VARLEN_MIN_WORK {
        let turn = crate::platform::Sme2Turn::take(platform, true);
        if matches!(turn.platform(), Platform::SME2 { .. }) {
            // Sound: `Platform::SME2` verified SME2 support, `key` holds 8 `u32` words,
            // and caller satisfied the null-slice or distinct-wave-indices contract. The
            // kernel checks SVL == 16 and `TPIDR2_EL0` reserved bytes before touching ZA
            // state or writing `out`, returning 16 iff all outputs were written.
            let svl = unsafe { k_sme2(init.as_ptr().cast(), steps.as_ptr(), order, n as u64, key.as_ptr(), rflags, out.as_mut_ptr().cast()) };
            drop(turn);
            if svl == 16 {
                crate::ran_kernel(k_sme2 as *const ());
                return;
            }
        }
    }
    crate::ran_kernel(k_neon as *const ());
    // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`, `usize` is 64-bit,
    // `key` holds 8 `u32` words, and caller satisfied the null-slice or distinct-wave contract.
    unsafe {
        k_neon(init.as_ptr().cast(), steps.as_ptr(), order, n as u64, key.as_ptr(), rflags, out.as_mut_ptr().cast());
    }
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
    if !matches!(platform, Platform::NEON { .. } | Platform::SME2 { .. }) || init.len() < PAD_SIMD_MIN || init.len() > STACK_QUEUE_CAP {
        return false;
    }
    let mut nz = 0usize;
    let mut total_work = 0u64;
    for &st in steps {
        if st > 64 {
            return false;
        }
        if st != 0 {
            nz += 1;
            total_work += u64::from(st);
        }
    }
    if nz < PAD_SIMD_MIN {
        return false;
    }
    // Sound: platform, `PAD_SIMD_MIN <= init.len() <= STACK_QUEUE_CAP <= 128`,
    // and `steps[i] <= 64` are verified above; caller guarantees equal slice lengths.
    unsafe { call_varlen_aarch64(init, steps, core::ptr::null(), init.len(), nz, total_work, key, rflags, out, platform) };
    true
}

/// Evaluate an entire LPT-ordered wave directly against caller slices (`init`,
/// `steps`, `out`) inside a single assembly call.
///
/// # Safety
/// Caller must ensure `init.len() == steps.len() == out.len()` and that every
/// entry in `order` is distinct, strictly `< init.len()`, and has `steps[idx] > 0`.
#[inline]
pub(super) unsafe fn try_hash_chains_varlen_wave<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    order: &[usize],
    total_work: u64,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) -> bool {
    if !matches!(platform, Platform::NEON { .. } | Platform::SME2 { .. }) || order.len() < PAD_SIMD_MIN {
        return false;
    }
    // Sound: platform and `order.len() >= PAD_SIMD_MIN` are verified above; caller
    // guarantees equal slice lengths and distinct in-bounds `order` indices with `steps > 0`.
    unsafe { call_varlen_aarch64(init, steps, order.as_ptr(), order.len(), order.len(), total_work, key, rflags, out, platform) };
    true
}

/// Evaluate `steps > 0` chain groups.
pub(super) fn hash_chain_groups<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: u32,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) -> usize {
    let (k_sme2, k_neon) = fixed_kernels::<IN, OUT>();
    let mut done = 0usize;

    if fixed_use_sme2(platform, init.len(), steps) {
        let turn = crate::platform::Sme2Turn::take(platform, true);
        if matches!(turn.platform(), Platform::SME2 { .. }) {
            let groups = init.len() / 19;
            let mut svl_ok = true;
            if groups != 0 {
                // Sound: `Platform::SME2` verified SME2 support and caller
                // guarantees `steps > 0`; `init` holds at least `19 * groups`
                // readable `IN`-byte slots, `key` holds 8 `u32` words, and `out`
                // holds at least `19 * groups` writable `OUT`-byte slots.
                let svl = unsafe { k_sme2(init.as_ptr().cast(), key.as_ptr(), rflags, steps, out.as_mut_ptr().cast(), groups as u64) };
                if svl == 16 {
                    crate::ran_kernel(k_sme2 as *const ());
                    done += groups * 19;
                } else {
                    svl_ok = false;
                }
            }
            if svl_ok {
                let rem = init.len() - done;
                if rem >= PAD_SIMD_MIN {
                    let mut pad_svl = 0u64;
                    hash_chain_padded::<19, IN, OUT>(&init[done..], &mut out[done..], |pin, pout| {
                        // Sound: `Platform::SME2` verified SME2 support and
                        // `steps > 0`; `pin` holds 19 initialized `IN`-byte
                        // chain slots, `key` holds 8 `u32` words, and `pout`
                        // holds 19 writable `OUT`-byte output slots.
                        pad_svl = unsafe { k_sme2(pin, key.as_ptr(), rflags, steps, pout, 1) };
                    });
                    if pad_svl == 16 {
                        crate::ran_kernel(k_sme2 as *const ());
                        done += rem;
                    }
                }
            }
            drop(turn);
            if done != 0 {
                return done;
            }
        }
    }

    if matches!(platform, Platform::NEON { .. } | Platform::SME2 { .. }) {
        let rem = init.len() - done;
        let groups = rem / 11;
        if groups != 0 {
            crate::ran_kernel(k_neon as *const ());
            // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`;
            // `init[done..]` holds at least `11 * groups` readable `IN`-byte
            // slots, `key` holds 8 `u32` words, and `out[done..]` holds at
            // least `11 * groups` writable `OUT`-byte slots.
            unsafe {
                k_neon(init[done..].as_ptr().cast(), groups as u64, key.as_ptr(), rflags, out[done..].as_mut_ptr().cast(), steps);
            }
            done += groups * 11;
        }
        let rem = init.len() - done;
        if rem >= PAD_SIMD_MIN {
            hash_chain_padded::<11, IN, OUT>(&init[done..], &mut out[done..], |pin, pout| {
                crate::ran_kernel(k_neon as *const ());
                // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`;
                // `pin` holds 11 initialized `IN`-byte chain slots, `key` holds 8
                // `u32` words, and `pout` holds 11 writable `OUT`-byte output slots.
                unsafe {
                    k_neon(pin, 1, key.as_ptr(), rflags, pout, steps);
                }
            });
            done += rem;
        }
    }

    done
}

#[cfg(test)]
pub(crate) fn entries_neon() -> [(&'static str, *const ()); 4] {
    [
        ("neon_p11_chain32_trunc16", ffi_neon::blake3_servil_neon_p11_chain32_trunc16 as *const ()),
        ("neon_p11_chain32_varlen_trunc16", ffi_neon::blake3_servil_neon_p11_chain32_varlen_trunc16 as *const ()),
        ("neon_p11_chain36_trunc20", ffi_neon::blake3_servil_neon_p11_chain36_trunc20 as *const ()),
        ("neon_p11_chain36_varlen_trunc20", ffi_neon::blake3_servil_neon_p11_chain36_varlen_trunc20 as *const ()),
    ]
}

#[cfg(test)]
pub(crate) fn entries_sme2() -> [(&'static str, *const ()); 4] {
    [
        ("sme2_chain32_trunc16", ffi_sme2::blake3_servil_sme2_chain32_trunc16 as *const ()),
        ("sme2_chain32_varlen_trunc16", ffi_sme2::blake3_servil_sme2_chain32_varlen_trunc16 as *const ()),
        ("sme2_chain36_trunc20", ffi_sme2::blake3_servil_sme2_chain36_trunc20 as *const ()),
        ("sme2_chain36_varlen_trunc20", ffi_sme2::blake3_servil_sme2_chain36_varlen_trunc20 as *const ()),
    ]
}

#[cfg(test)]
pub(crate) unsafe fn call_sme2_chain(init: *const u8, key: *const u32, flags: u32, steps: u32, out: *mut u8, groups: u64) -> u64 {
    // Sound: caller verified SME2 support and provided valid buffers covering
    // `19 * groups` 32-byte inputs, 8 `u32` key words, and `19 * groups` 16-byte outputs.
    unsafe { ffi_sme2::blake3_servil_sme2_chain32_trunc16(init, key, flags, steps, out, groups) }
}

#[cfg(test)]
pub(crate) unsafe fn call_sme2_chain_varlen(init: *const u8, steps: *const u32, order: *const usize, n: u64, key: *const u32, flags: u32, out: *mut u8) -> u64 {
    // Sound: caller verified SME2 support and provided valid buffers covering
    // every index in `order[..n]` (`steps[idx] > 0`) plus 8 `u32` key words.
    unsafe { ffi_sme2::blake3_servil_sme2_chain32_varlen_trunc16(init, steps, order, n, key, flags, out) }
}

#[cfg(test)]
pub(crate) unsafe fn call_sme2_chain36(init: *const u8, key: *const u32, flags: u32, steps: u32, out: *mut u8, groups: u64) -> u64 {
    // Sound: caller verified SME2 support and provided valid buffers covering
    // `19 * groups` 36-byte inputs, 8 `u32` key words, and `19 * groups` 20-byte outputs.
    unsafe { ffi_sme2::blake3_servil_sme2_chain36_trunc20(init, key, flags, steps, out, groups) }
}

#[cfg(test)]
pub(crate) unsafe fn call_sme2_chain36_varlen(
    init: *const u8,
    steps: *const u32,
    order: *const usize,
    n: u64,
    key: *const u32,
    flags: u32,
    out: *mut u8,
) -> u64 {
    // Sound: caller verified SME2 support and provided valid buffers covering
    // every index in `order[..n]` (`steps[idx] > 0`) plus 8 `u32` key words.
    unsafe { ffi_sme2::blake3_servil_sme2_chain36_varlen_trunc20(init, steps, order, n, key, flags, out) }
}

mod ffi_sme2 {
    unsafe extern "C" {
        pub fn blake3_servil_sme2_chain32_trunc16(init: *const u8, key: *const u32, flags: u32, steps: u32, out: *mut u8, groups: u64) -> u64;
        pub fn blake3_servil_sme2_chain32_varlen_trunc16(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n: u64,
            key: *const u32,
            flags: u32,
            out: *mut u8,
        ) -> u64;
        pub fn blake3_servil_sme2_chain36_trunc20(init: *const u8, key: *const u32, flags: u32, steps: u32, out: *mut u8, groups: u64) -> u64;
        pub fn blake3_servil_sme2_chain36_varlen_trunc20(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n: u64,
            key: *const u32,
            flags: u32,
            out: *mut u8,
        ) -> u64;
    }
}

mod ffi_neon {
    unsafe extern "C" {
        pub fn blake3_servil_neon_p11_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_neon_p11_chain32_varlen_trunc16(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n: u64,
            key: *const u32,
            flags: u32,
            out: *mut u8,
        );
        pub fn blake3_servil_neon_p11_chain36_trunc20(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_neon_p11_chain36_varlen_trunc20(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n: u64,
            key: *const u32,
            flags: u32,
            out: *mut u8,
        );
    }
}
