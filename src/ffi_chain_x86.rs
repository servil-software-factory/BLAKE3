//! x86-64 AVX-512 (32-lane double-pumped, 16-lane, and single-entry 16/32-lane
//! varlen) and AVX2 (9-lane hybrid, 8-lane, and single-entry 9-lane hybrid
//! varlen) fused multi-step hash-chain FFI wrappers for 32-byte
//! (`chain32_trunc16`, #584/#644) slots.

use super::{STACK_QUEUE_CAP, hash_chain_padded, scan_varlen_slice};
use crate::{CVWords, platform::Platform};

/// Minimum chain remainder padded into one 8-lane AVX2 call instead of serial
/// loops (on AVX-512/AVX2, 2 serial chains cost ~6.4 us/59 steps vs ~4.5 us
/// for an 8-lane padded AVX2 burst).
pub(super) const PAD_SIMD_MIN: usize = 2;

/// Minimum active nonzero chains and effective parallelism (`total_work / max_step`)
/// required for 32-lane double-pumped AVX-512 varlen (`~108 ns/step`) to beat
/// 16-lane in-register AVX-512 varlen (`~80 ns/step`) on wide AVX-512 (Zen 5).
/// Measured on EPYC 9255:
/// - `n = 180` (`work = 1,855, max = 15`): `10,338 -> 7,251 ns` (`-29.9%`)
/// - `n = 220` (`work = 2,205, max = 15`): `12,222 -> 8,663 ns` (`-29.1%`)
/// - Latency-bound waves (`n = 36, work = 169 <= 22 * 12 = 264`;
///   `n = 44, work = 219 <= 22 * 13 = 286`) stay on 16-lane (`1,137 ns` / `1,442 ns`),
///   avoiding latency-bound slowdowns.
const X32_VARLEN_MIN_NZ: usize = 24;
/// Minimum `total_work / max_step` ratio for 32-lane double-pumped AVX-512 varlen
/// dispatch (see [`X32_VARLEN_MIN_NZ`] above).
const X32_VARLEN_WORK_RATIO: u64 = 22;

type VarlenKernel = unsafe extern "C" fn(*const u8, *const u32, *const usize, u64, *const u32, *mut u8);

/// Shared AVX-512/AVX2 single-entry varlen call (`order == null` runs the
/// in-assembly counting sort and `st == 0` copy over `0..n`; non-null `order`
/// runs the LPT-ordered wave of `n` distinct indices `< init.len()`).
///
/// On wide AVX-512 cores (Zen 5), throughput-bound waves (`active_nz >= 24` and
/// `total_work > 22 * max_step`) dispatch to the 32-lane double-pumped `x32_varlen`
/// kernel (Phase 1 32-lane dual-pump -> Phase 2 16-lane in-register -> Phase 3
/// inline scalar lone-outlier drain).
///
/// # Safety
/// Caller must verify `platform` is `AVX512` or `AVX2`, `init.len() == steps.len() == out.len()`,
/// `PAD_SIMD_MIN <= n <= STACK_QUEUE_CAP <= 128`, and either `order` is null with
/// `n == init.len()` and every `steps[i] <= 64`, or `order` points to `n` distinct
/// indices `< init.len()` with `steps[idx] > 0`. `active_nz`, `total_work`, and
/// `max_step` are dispatch-tuning hints only; both AVX-512 kernels satisfy the same
/// memory and functional contract for any contract-valid input. Nothing on the stack
/// or in vector registers is wiped on return (matching the crate's crash-only contract).
#[inline]
unsafe fn call_varlen_x86(
    init: &[[u8; 32]],
    steps: &[u32],
    order: *const usize,
    n: usize,
    active_nz: usize,
    total_work: u64,
    max_step: u32,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; 16]],
    platform: Platform,
) -> bool {
    const _: () = assert!(STACK_QUEUE_CAP <= 128);
    const _: () = assert!(core::mem::size_of::<usize>() == 8);
    let Ok(n_u32) = u32::try_from(n) else {
        return false;
    };
    let n_and_flags = u64::from(n_u32) | (u64::from(rflags) << 32);
    let kernel: VarlenKernel = if matches!(platform, Platform::AVX512 { .. }) {
        let use_x32 =
            active_nz >= X32_VARLEN_MIN_NZ && total_work > X32_VARLEN_WORK_RATIO.saturating_mul(u64::from(max_step)) && crate::platform::wide_avx512();
        if use_x32 { ffi_x86::blake3_servil_avx512_chain32_x32_varlen_trunc16 } else { ffi_x86::blake3_servil_avx512_chain32_varlen_trunc16 }
    } else {
        ffi_x86::blake3_servil_avx2_chain32_varlen_trunc16
    };
    crate::ran_kernel(kernel as *const ());
    // Sound: caller established the AVX-512/AVX2 platform, equal slice lengths,
    // `n <= u32::MAX`, `usize` is 64-bit, `key` holds 8 `u32` words, and `order`
    // satisfies either the null-slice or distinct-wave-indices contract.
    unsafe {
        kernel(init.as_ptr().cast(), steps.as_ptr(), order, n_and_flags, key.as_ptr(), out.as_mut_ptr().cast());
    }
    true
}

/// Direct test hook to exercise the 32-lane double-pumped AVX-512 varlen kernel
/// on any AVX-512 host (regardless of `wide_avx512()`).
///
/// # Safety
/// Caller must verify `platform` is `AVX512`, `init.len() == steps.len() == out.len()`,
/// and either `order` is `None` with `init.len() <= 128` and every `steps[i] <= 64`,
/// or `order` is `Some(ord)` with distinct in-bounds indices `< init.len()` whose `steps > 0`.
#[cfg(test)]
pub(super) unsafe fn call_avx512_x32_varlen_direct<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    order: Option<&[usize]>,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; OUT]],
    platform: Platform,
) {
    const {
        assert!(IN == 32 && OUT == 16);
    }
    assert!(matches!(platform, Platform::AVX512 { .. }));
    assert_eq!(init.len(), steps.len());
    assert_eq!(init.len(), out.len());
    let (ord_ptr, n) = match order {
        Some(ord) => (ord.as_ptr(), ord.len()),
        None => (core::ptr::null(), init.len()),
    };
    let n_u32 = u32::try_from(n).expect("n fits u32");
    let n_and_flags = u64::from(n_u32) | (u64::from(rflags) << 32);
    crate::ran_kernel(ffi_x86::blake3_servil_avx512_chain32_x32_varlen_trunc16 as *const ());
    // Sound: AVX-512 platform verified above; caller established the slice and `order` contracts.
    unsafe {
        ffi_x86::blake3_servil_avx512_chain32_x32_varlen_trunc16(
            init.as_ptr().cast(),
            steps.as_ptr(),
            ord_ptr,
            n_and_flags,
            key.as_ptr(),
            out.as_mut_ptr().cast(),
        );
    }
}

/// Fast-path whole-slice varlen entry for waves with `<= 128` chains and
/// every `steps[i] <= 64`.
///
/// # Safety
/// Caller must ensure `init.len() == steps.len() == out.len()`.
#[inline(never)]
pub(super) unsafe fn try_hash_chains_varlen_slice(
    init: &[[u8; 32]],
    steps: &[u32],
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; 16]],
    platform: Platform,
) -> bool {
    if !matches!(platform, Platform::AVX512 { .. } | Platform::AVX2 { .. }) || init.len() != steps.len() || init.len() != out.len() {
        return false;
    }
    let Some((nz, total_work, max_step)) = scan_varlen_slice(steps, PAD_SIMD_MIN) else {
        return false;
    };
    // Sound: platform, equal lengths, `PAD_SIMD_MIN <= init.len() <= STACK_QUEUE_CAP`,
    // and `steps[i] <= 64` are verified above for the null-`order` whole-slice contract.
    unsafe { call_varlen_x86(init, steps, core::ptr::null(), init.len(), nz, total_work, max_step, key, rflags, out, platform) }
}

/// Evaluate an entire LPT-ordered wave directly against caller slices (`init`,
/// `steps`, `out`) inside a single AVX-512 or AVX2 assembly call.
///
/// # Safety
/// Caller must ensure `init.len() == steps.len() == out.len()` and that every
/// entry in `order` is distinct, strictly `< init.len()`, and has `steps[idx] > 0`.
#[inline]
pub(super) unsafe fn try_hash_chains_varlen_wave(
    init: &[[u8; 32]],
    steps: &[u32],
    order: &[usize],
    total_work: u64,
    max_step: u32,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; 16]],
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
    unsafe { call_varlen_x86(init, steps, order.as_ptr(), order.len(), order.len(), total_work, max_step, key, rflags, out, platform) }
}

pub(super) fn hash_chain_groups(init: &[[u8; 32]], steps: u32, key: &CVWords, rflags: u32, out: &mut [[u8; 16]], platform: Platform) -> usize {
    let mut done = 0usize;

    if matches!(platform, Platform::AVX512 { .. }) {
        let groups32 = init.len() / 32;
        if groups32 != 0 {
            crate::ran_kernel(ffi_x86::blake3_servil_avx512_chain32_x32_trunc16 as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `init` holds at
            // least `32 * groups32` readable 32-byte slots, `key` holds 8 `u32`
            // words, and `out` holds at least `32 * groups32` writable 16-byte
            // slots.
            unsafe {
                ffi_x86::blake3_servil_avx512_chain32_x32_trunc16(init.as_ptr().cast(), groups32 as u64, key.as_ptr(), rflags, out.as_mut_ptr().cast(), steps);
            }
            done += groups32 * 32;
        }
        let rem = init.len() - done;
        let groups16 = rem / 16;
        if groups16 != 0 {
            crate::ran_kernel(ffi_x86::blake3_servil_avx512_chain32_trunc16 as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `init[done..]`
            // holds at least `16 * groups16` readable 32-byte slots, `key`
            // holds 8 `u32` words, and `out[done..]` holds at least
            // `16 * groups16` writable 16-byte slots.
            unsafe {
                ffi_x86::blake3_servil_avx512_chain32_trunc16(
                    init[done..].as_ptr().cast(),
                    groups16 as u64,
                    key.as_ptr(),
                    rflags,
                    out[done..].as_mut_ptr().cast(),
                    steps,
                );
            }
            done += groups16 * 16;
        }
        let rem = init.len() - done;
        if rem >= 9 {
            hash_chain_padded::<16>(&init[done..], &mut out[done..], |pin, pout| {
                crate::ran_kernel(ffi_x86::blake3_servil_avx512_chain32_trunc16 as *const ());
                // Sound: `Platform::AVX512` verified AVX-512F+VL; `pin` holds
                // 16 initialized 32-byte chain slots, `key` holds 8 `u32`
                // words, and `pout` holds 16 writable 16-byte output slots.
                unsafe {
                    ffi_x86::blake3_servil_avx512_chain32_trunc16(pin, 1, key.as_ptr(), rflags, pout, steps);
                }
            });
            done += rem;
        }
    }

    if matches!(platform, Platform::AVX2 { .. } | Platform::AVX512 { .. }) {
        let rem = init.len() - done;
        // Dispatch 9-lane (8 AVX2 + 1 GPR scalar) hybrid when it reduces the
        // total SIMD burst count over pure 8-lane AVX2 (or divides evenly by 9),
        // preserving 0% regression at exact 8-multiples <= 48 (8, 16, 24, 32, 40, 48).
        let p9_bursts = (rem / 9) + usize::from((rem % 9) >= PAD_SIMD_MIN);
        if rem >= 9 && (rem.is_multiple_of(9) || p9_bursts < rem.div_ceil(8)) {
            let groups = rem / 9;
            crate::ran_kernel(ffi_x86::blake3_servil_avx2_p9_chain32_trunc16 as *const ());
            // Sound: `Platform::AVX2`/`AVX512` guarantee AVX2; `init[done..]`
            // holds at least `9 * groups` readable 32-byte slots, `key` holds
            // 8 `u32` words, and `out[done..]` holds at least `9 * groups`
            // writable 16-byte slots.
            unsafe {
                ffi_x86::blake3_servil_avx2_p9_chain32_trunc16(
                    init[done..].as_ptr().cast(),
                    groups as u64,
                    key.as_ptr(),
                    rflags,
                    out[done..].as_mut_ptr().cast(),
                    steps,
                );
            }
            done += groups * 9;
        }
        let rem = init.len() - done;
        let groups = rem / 8;
        if groups != 0 {
            crate::ran_kernel(ffi_x86::blake3_servil_avx2_chain32_trunc16 as *const ());
            // Sound: `Platform::AVX2`/`AVX512` guarantee AVX2; `init[done..]`
            // holds at least `8 * groups` readable 32-byte slots, `key` holds
            // 8 `u32` words, and `out[done..]` holds at least `8 * groups`
            // writable 16-byte slots.
            unsafe {
                ffi_x86::blake3_servil_avx2_chain32_trunc16(
                    init[done..].as_ptr().cast(),
                    groups as u64,
                    key.as_ptr(),
                    rflags,
                    out[done..].as_mut_ptr().cast(),
                    steps,
                );
            }
            done += groups * 8;
        }
        let rem = init.len() - done;
        if rem >= PAD_SIMD_MIN {
            hash_chain_padded::<8>(&init[done..], &mut out[done..], |pin, pout| {
                crate::ran_kernel(ffi_x86::blake3_servil_avx2_chain32_trunc16 as *const ());
                // Sound: `Platform::AVX2`/`AVX512` guarantee AVX2; `pin` holds
                // 8 initialized 32-byte chain slots, `key` holds 8 `u32` words,
                // and `pout` holds 8 writable 16-byte output slots.
                unsafe {
                    ffi_x86::blake3_servil_avx2_chain32_trunc16(pin, 1, key.as_ptr(), rflags, pout, steps);
                }
            });
            done += rem;
        }
    }

    done
}

#[cfg(test)]
pub(crate) fn entries_avx2() -> [(&'static str, *const ()); 2] {
    [
        ("avx2_chain32_trunc16", ffi_x86::blake3_servil_avx2_chain32_trunc16 as *const ()),
        ("avx2_chain32_varlen_trunc16", ffi_x86::blake3_servil_avx2_chain32_varlen_trunc16 as *const ()),
    ]
}

#[cfg(test)]
pub(crate) fn entries_avx512() -> [(&'static str, *const ()); 4] {
    [
        ("avx512_chain32_x32_trunc16", ffi_x86::blake3_servil_avx512_chain32_x32_trunc16 as *const ()),
        ("avx512_chain32_trunc16", ffi_x86::blake3_servil_avx512_chain32_trunc16 as *const ()),
        ("avx512_chain32_varlen_trunc16", ffi_x86::blake3_servil_avx512_chain32_varlen_trunc16 as *const ()),
        ("avx512_chain32_x32_varlen_trunc16", ffi_x86::blake3_servil_avx512_chain32_x32_varlen_trunc16 as *const ()),
    ]
}

mod ffi_x86 {
    unsafe extern "C" {
        pub fn blake3_servil_avx512_chain32_x32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx512_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx512_chain32_x32_varlen_trunc16(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub fn blake3_servil_avx512_chain32_varlen_trunc16(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub fn blake3_servil_avx2_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx2_p9_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx2_chain32_varlen_trunc16(
            init: *const u8,
            steps: *const u32,
            order: *const usize,
            n_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
    }
}
