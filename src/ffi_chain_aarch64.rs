//! AArch64 SME2 + 2-integer hybrid (18-lane) and NEON 8+3 (11-lane) fused
//! multi-step 32-byte hash-chain FFI wrappers (#584, #607).

use super::{CHAIN_IN_LEN, CHAIN_OUT_LEN, STACK_QUEUE_CAP, hash_chain_padded};
use crate::{CVWords, platform::Platform};

/// Minimum chain count to enter the 18-lane (16 SME2 + 2 integer) hybrid
/// kernels instead of 11-lane NEON (`<= 11` chains fit in one NEON group at
/// ~114 ns/step without touching streaming mode).
pub(super) const SME2_CHAIN_MIN: usize = 12;

/// Minimum chain count to engage SME2 on a 1-step non-multiple-of-18 fixed
/// batch (below 72 chains, a 1-step non-multiple batch stays on pure NEON to
/// avoid both padding overhead and the Apple M6 SME2->NEON mode-switch stall;
/// e.g. BLINCS active-24 step-1 capture drops from 1,187 ns to 312 ns).
const SME2_STEP1_NONMULT_MIN: usize = 72;

/// Minimum total compressions for `hash_chains_varlen_32_trunc16` to enter the
/// single-entry streaming 18-lane SME2 varlen kernel (avoids `smstart`/`smstop`
/// on tiny 1-step waves while accelerating BLINCS Verify `N = 24` [~705 comps],
/// WOTS+C 21 [~750], U-PORS 27 [~733], Top-Sign 48 [~2,257], and Batched 126
/// [~3,796]).
pub(super) const SME2_VARLEN_MIN_WORK: u64 = 64;

/// Minimum chain remainder padded into one SIMD group instead of pure scalar
/// integer loops (on Apple M6, 3 serial chains take ~133 ns/step vs ~114 ns/step
/// NEON or ~116 ns/step SME2).
pub(super) const PAD_SIMD_MIN: usize = 3;

/// Whether a fixed-step call of `(count, steps)` should run on SME2 rather than
/// staying on pure NEON.
#[inline]
pub(super) fn fixed_use_sme2(platform: Platform, count: usize, steps: u32) -> bool {
    matches!(platform, Platform::SME2 { .. })
        && ((count >= 18 && count.is_multiple_of(18))
            || (count >= 36 && steps >= 2)
            || (count >= SME2_CHAIN_MIN && (steps >= 3 || count >= SME2_STEP1_NONMULT_MIN)))
}

/// Fallback SIMD lane width for the Rust-side LPT loop (used on `Platform::NEON`
/// and whenever SME2 varlen is subthreshold or its `Sme2Turn` is contended).
#[inline]
pub(super) fn varlen_lane_width(_platform: Platform, _active_count: usize, _total_work: u64) -> usize {
    11
}

/// Fast-path whole-slice SME2 varlen entry for waves with `<= 128` chains and
/// every `steps[i] <= 64` (covering BLINCS Verify 24, WOTS+C 21, U-PORS 27,
/// Top-Sign 48, and Batched 126). Avoids allocating/zeroing Rust stack buffers
/// or NEON-vectorized copies adjacent to `smstart`/`smstop` (~1.45 us stall on
/// Apple M6); the assembly kernel copies `st == 0` slots and counting-sorts
/// into LPT order in pure integer registers before entering streaming mode.
///
/// # Safety
/// Caller must ensure `init.len() == steps.len() == out.len()`.
#[inline(never)]
pub(super) unsafe fn try_hash_chains_varlen_slice(
    init: &[[u8; CHAIN_IN_LEN]],
    steps: &[u32],
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; CHAIN_OUT_LEN]],
    platform: Platform,
) -> bool {
    if !matches!(platform, Platform::SME2 { .. }) || init.len() < SME2_CHAIN_MIN || init.len() > STACK_QUEUE_CAP {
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
    if nz < SME2_CHAIN_MIN || total_work < SME2_VARLEN_MIN_WORK {
        return false;
    }
    let turn = crate::platform::Sme2Turn::take(platform, true);
    if !matches!(turn.platform(), Platform::SME2 { .. }) {
        return false;
    }
    let kernel = ffi_sme2::blake3_servil_sme2_chain32_varlen_trunc16;
    // Sound: `Platform::SME2` verified SME2 support, `init.len() == steps.len() == out.len()`,
    // `12 <= init.len() <= 128`, every `steps[i] <= 64`, `key` holds 8 `u32` words,
    // and passing `order == null` instructs the kernel to handle `st == 0` copies
    // and in-assembly counting sort over `0..init.len()`. The kernel checks SVL == 16
    // and `TPIDR2_EL0` reserved bytes before touching ZA state and returns 16 iff
    // all `init.len()` outputs were written.
    let svl = unsafe { kernel(init.as_ptr().cast(), steps.as_ptr(), core::ptr::null(), init.len() as u64, key.as_ptr(), rflags, out.as_mut_ptr().cast()) };
    drop(turn);
    if svl != 16 {
        return false;
    }
    crate::ran_kernel(kernel as *const ());
    true
}

/// Evaluate an entire LPT-ordered wave directly against caller slices (`init`,
/// `steps`, `out`) inside a single SME2 `smstart`/`smstop` session (zero copy,
/// zero stack buffers, zero NEON transition). Returns `true` when the wave
/// completed on SME2, or `false` to fall back to the 11-lane NEON LPT loop.
///
/// # Safety
/// Caller must ensure `init.len() == steps.len() == out.len()` and that every
/// entry in `order` is distinct, strictly `< init.len()`, and has `steps[idx] > 0`.
#[inline]
pub(super) unsafe fn try_hash_chains_varlen_wave(
    init: &[[u8; CHAIN_IN_LEN]],
    steps: &[u32],
    order: &[usize],
    total_work: u64,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; CHAIN_OUT_LEN]],
    platform: Platform,
) -> bool {
    if !matches!(platform, Platform::SME2 { .. }) || order.len() < SME2_CHAIN_MIN || total_work < SME2_VARLEN_MIN_WORK {
        return false;
    }
    let turn = crate::platform::Sme2Turn::take(platform, true);
    if !matches!(turn.platform(), Platform::SME2 { .. }) {
        return false;
    }
    let kernel = ffi_sme2::blake3_servil_sme2_chain32_varlen_trunc16;
    // Sound: `Platform::SME2` verified SME2 support, `init.len() == steps.len() == out.len()`,
    // every `idx` in `order` is strictly `< init.len() < usize::MAX` with
    // `steps[idx] > 0` (caller filtered zeros and bounded indices), `key` holds
    // 8 `u32` words, and `order` holds `order.len()` distinct indices. The
    // kernel checks SVL == 16 and `TPIDR2_EL0` reserved bytes before touching
    // ZA/streaming state and returns 16 iff all `order.len()` outputs were written.
    let svl = unsafe { kernel(init.as_ptr().cast(), steps.as_ptr(), order.as_ptr(), order.len() as u64, key.as_ptr(), rflags, out.as_mut_ptr().cast()) };
    drop(turn);
    if svl != 16 {
        return false;
    }
    crate::ran_kernel(kernel as *const ());
    true
}

/// Evaluate `steps > 0` chain groups (`hash_chains_32_trunc16_on` returns early
/// when `steps == 0`).
pub(super) fn hash_chain_groups(
    init: &[[u8; CHAIN_IN_LEN]],
    steps: u32,
    key: &CVWords,
    rflags: u32,
    out: &mut [[u8; CHAIN_OUT_LEN]],
    platform: Platform,
) -> usize {
    let mut done = 0usize;

    if fixed_use_sme2(platform, init.len(), steps) {
        let turn = crate::platform::Sme2Turn::take(platform, true);
        if matches!(turn.platform(), Platform::SME2 { .. }) {
            let kernel = ffi_sme2::blake3_servil_sme2_chain32_trunc16;
            let groups = init.len() / 18;
            let mut svl_ok = true;
            if groups != 0 {
                // Sound: `Platform::SME2` verified SME2 support and caller
                // guarantees `steps > 0`; `init` holds at least `18 * groups`
                // readable 32-byte slots, `key` holds 8 `u32` words, and `out`
                // holds at least `18 * groups` writable 16-byte slots. The
                // kernel checks SVL == 16 and `TPIDR2_EL0` reserved bytes
                // before touching ZA/streaming state and returns 16 when work
                // ran and all `18 * groups` outputs were written.
                let svl = unsafe { kernel(init.as_ptr().cast(), key.as_ptr(), rflags, steps, out.as_mut_ptr().cast(), groups as u64) };
                if svl == 16 {
                    crate::ran_kernel(kernel as *const ());
                    done += groups * 18;
                } else {
                    svl_ok = false;
                }
            }
            if svl_ok {
                let rem = init.len() - done;
                if rem >= PAD_SIMD_MIN {
                    let mut pad_svl = 0u64;
                    hash_chain_padded::<18>(&init[done..], &mut out[done..], |pin, pout| {
                        // Sound: `Platform::SME2` verified SME2 support and
                        // `steps > 0`; `pin` holds 18 initialized 32-byte
                        // chain slots, `key` holds 8 `u32` words, and `pout`
                        // holds 18 writable 16-byte output slots.
                        pad_svl = unsafe { kernel(pin, key.as_ptr(), rflags, steps, pout, 1) };
                    });
                    if pad_svl == 16 {
                        crate::ran_kernel(kernel as *const ());
                        done += rem;
                    }
                }
            }
            // Drop `turn` before any 1..=2 chain scalar tail runs, and never
            // fall through from SME2 to NEON (avoids the ~840 ns Apple Silicon
            // streaming->NEON transition penalty).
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
            let kernel = ffi_neon::blake3_servil_neon_p11_chain32_trunc16;
            crate::ran_kernel(kernel as *const ());
            // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`;
            // `init[done..]` holds at least `11 * groups` readable 32-byte
            // slots, `key` holds 8 `u32` words, and `out[done..]` holds at
            // least `11 * groups` writable 16-byte slots.
            unsafe {
                kernel(init[done..].as_ptr().cast(), groups as u64, key.as_ptr(), rflags, out[done..].as_mut_ptr().cast(), steps);
            }
            done += groups * 11;
        }
        let rem = init.len() - done;
        if rem >= PAD_SIMD_MIN {
            hash_chain_padded::<11>(&init[done..], &mut out[done..], |pin, pout| {
                crate::ran_kernel(ffi_neon::blake3_servil_neon_p11_chain32_trunc16 as *const ());
                // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`;
                // `pin` holds 11 initialized 32-byte chain slots, `key` holds 8
                // `u32` words, and `pout` holds 11 writable 16-byte output slots.
                unsafe {
                    ffi_neon::blake3_servil_neon_p11_chain32_trunc16(pin, 1, key.as_ptr(), rflags, pout, steps);
                }
            });
            done += rem;
        }
    }

    done
}

#[cfg(test)]
pub(crate) fn entries_neon() -> [(&'static str, *const ()); 1] {
    [("neon_p11_chain32_trunc16", ffi_neon::blake3_servil_neon_p11_chain32_trunc16 as *const ())]
}

#[cfg(test)]
pub(crate) fn entries_sme2() -> [(&'static str, *const ()); 2] {
    [
        ("sme2_chain32_trunc16", ffi_sme2::blake3_servil_sme2_chain32_trunc16 as *const ()),
        ("sme2_chain32_varlen_trunc16", ffi_sme2::blake3_servil_sme2_chain32_varlen_trunc16 as *const ()),
    ]
}

#[cfg(test)]
pub(crate) unsafe fn call_sme2_chain(init: *const u8, key: *const u32, flags: u32, steps: u32, out: *mut u8, groups: u64) -> u64 {
    // Sound: caller verified SME2 support and provided valid buffers covering
    // `18 * groups` 32-byte inputs, 8 `u32` key words, and `18 * groups`
    // 16-byte outputs.
    unsafe { ffi_sme2::blake3_servil_sme2_chain32_trunc16(init, key, flags, steps, out, groups) }
}

#[cfg(test)]
pub(crate) unsafe fn call_sme2_chain_varlen(init: *const u8, steps: *const u32, order: *const usize, n: u64, key: *const u32, flags: u32, out: *mut u8) -> u64 {
    // Sound: caller verified SME2 support and provided valid buffers covering
    // every index in `order[..n]` (`steps[idx] > 0`) plus 8 `u32` key words.
    unsafe { ffi_sme2::blake3_servil_sme2_chain32_varlen_trunc16(init, steps, order, n, key, flags, out) }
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
    }
}

mod ffi_neon {
    unsafe extern "C" {
        pub fn blake3_servil_neon_p11_chain32_trunc16(init: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8, steps: u32);
    }
}
