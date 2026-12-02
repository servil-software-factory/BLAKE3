//! x86-64 AVX-512 (16-lane) and AVX2 (8-lane) fused multi-step 32-byte
//! hash-chain FFI wrappers (#584).

use super::{CHAIN_IN_LEN, CHAIN_OUT_LEN, hash_chain_padded};
use crate::{CVWords, platform::Platform};

/// Minimum chain remainder padded into one 8-lane AVX2 call instead of serial
/// loops (on AVX-512/AVX2, 2 serial chains cost ~6.4 us/59 steps vs ~4.5 us
/// for an 8-lane padded AVX2 burst).
pub(super) const PAD_SIMD_MIN: usize = 2;

#[inline]
pub(super) fn varlen_lane_width(platform: Platform, active_count: usize, total_work: u64) -> usize {
    let _ = (active_count, total_work);
    match platform {
        Platform::AVX512 { .. } => 16,
        Platform::AVX2 { .. } => 8,
        Platform::SSE41 { .. } => 1,
    }
}

#[inline]
pub(super) unsafe fn try_hash_chains_varlen_slice(
    _init: &[[u8; CHAIN_IN_LEN]],
    _steps: &[u32],
    _key: &CVWords,
    _rflags: u32,
    _out: &mut [[u8; CHAIN_OUT_LEN]],
    _platform: Platform,
) -> bool {
    false
}

#[inline]
pub(super) unsafe fn try_hash_chains_varlen_wave(
    _init: &[[u8; CHAIN_IN_LEN]],
    _steps: &[u32],
    _order: &[usize],
    _total_work: u64,
    _key: &CVWords,
    _rflags: u32,
    _out: &mut [[u8; CHAIN_OUT_LEN]],
    _platform: Platform,
) -> bool {
    false
}

pub(super) fn hash_chain_groups(
    init: &[[u8; CHAIN_IN_LEN]],
    steps: u32,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; CHAIN_OUT_LEN]],
    platform: Platform,
) -> usize {
    let mut done = 0usize;

    if matches!(platform, Platform::AVX512 { .. }) {
        let groups = init.len() / 16;
        if groups != 0 {
            let kernel = ffi_x86::blake3_servil_avx512_chain32_trunc16;
            crate::ran_kernel(kernel as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `init` holds at
            // least `16 * groups` readable 32-byte slots, `key` holds 8 `u32`
            // words, and `out` holds at least `16 * groups` writable 16-byte
            // slots.
            unsafe {
                kernel(init.as_ptr().cast(), groups as u64, key.as_ptr(), rflags, out.as_mut_ptr().cast(), steps);
            }
            done += groups * 16;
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
        let groups = rem / 8;
        if groups != 0 {
            let kernel = ffi_x86::blake3_servil_avx2_chain32_trunc16;
            crate::ran_kernel(kernel as *const ());
            // Sound: `Platform::AVX2`/`AVX512` guarantee AVX2; `init[done..]`
            // holds at least `8 * groups` readable 32-byte slots, `key` holds
            // 8 `u32` words, and `out[done..]` holds at least `8 * groups`
            // writable 16-byte slots.
            unsafe {
                kernel(init[done..].as_ptr().cast(), groups as u64, key.as_ptr(), rflags, out[done..].as_mut_ptr().cast(), steps);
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
pub(crate) fn entries_avx2() -> [(&'static str, *const ()); 1] {
    [("avx2_chain32_trunc16", ffi_x86::blake3_servil_avx2_chain32_trunc16 as *const ())]
}

#[cfg(test)]
pub(crate) fn entries_avx512() -> [(&'static str, *const ()); 1] {
    [("avx512_chain32_trunc16", ffi_x86::blake3_servil_avx512_chain32_trunc16 as *const ())]
}

mod ffi_x86 {
    unsafe extern "C" {
        pub fn blake3_servil_avx512_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
        pub fn blake3_servil_avx2_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
    }
}
