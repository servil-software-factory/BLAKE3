//! Direct-load SIMD kernels for contiguous `Packed<16>`, `Packed<32>`,
//! `Packed<48>`, and `Packed<64>` batches across AVX-512, AVX2, Apple/AArch64
//! SME2, and AArch64 NEON `8+3` (#501, #583, #639).
//!
//! Full SIMD groups read contiguous packed messages directly from `input` into
//! `outputs` (`16` or `32`-byte digests) with zero 8 KiB
//! stack expansion and zero zero-word message additions; on AArch64 NEON,
//! `8..=10`-message remainders also finish in one 11-lane call — in place over
//! the final 11 messages when a prior group already ran (`done > 0`, zero
//! scratch and zero copies), or via an out-of-line size-matched `[[u8; N]; 11]`
//! input scratch (`176`/`352`/`528`/`704` B) and `[[u8; OUT]; 11]` output
//! scratch for a lone `8..=10`-message batch (#583).

use crate::{CHUNK_END, CHUNK_START, CVWords, ROOT, platform::Platform};

/// Bit 8 of `root_flags` requests 16-byte truncated digests (`OUT == 16`).
#[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
const PACKED_TRUNC16_BIT: u32 = 0x100;

/// Minimum AArch64 NEON remainder count hashed by padding into one 11-lane
/// `blake3_servil_neon_p11_packed{16,32,48}` call instead of expanding into a
/// 1 KiB block buffer and calling the `p8`/`p9`/`pn10` parent plans (#583).
///
/// Measured on Apple M6 (`mac-m6-timing`, `on_this_core()`, `Mode::Keyed`,
/// min of 9 x 20k warm calls, ns/call; jobs
/// `20261128T002745Z-john-example-blincs583586-{base3,cand3}`):
/// - `w = 7` / `18` are faster unpadded on `p7` (`Packed<32>`: `120.3` vs
///   `128.1 ns`, `242.2` vs `255.2 ns`), so padding starts at `8`.
/// - `w = 8..=10`: `Packed<16>` `139.0..146.1 -> 126.0..131.4 ns` (-6.9%..-13.3%),
///   `Packed<32>` `141.4..149.7 -> 128.3..130.0 ns` (-9.3%..-13.2%),
///   `Packed<48>` `143.8..155.9 -> 135.4..136.2 ns` (-5.7%..-12.6%).
/// - `w = 19..=21`: `Packed<16>` `251.2..265.2 -> 244.0..245.1 ns` (-2.9%..-7.6%),
///   `Packed<32>` `258.0..275.5 -> 253.4..257.0 ns` (-1.4%..-6.7%),
///   `Packed<48>` `265.4..281.0 -> 263.3..264.7 ns` (-0.8%..-5.8%).
///
/// Re-measuring the earlier inlined fixed-528-byte scratch (`67bf3eb6`, job
/// `20261128T034802Z-john-example-blincs586`) showed `+4.3..+8.5 ns` overhead
/// on tails and `+384 B` on `many::hash_packed`'s common frame. When a prior
/// group already ran (`done > 0`), at least 11 contiguous messages exist in
/// place, so the tail re-runs the final 11 slots directly (overlapping
/// `11 - rem` already-computed slots) with zero scratch or copies; only a lone
/// `8..=10` batch uses the out-of-line size-matched `neon_packed_tail::<N>`
/// (`[[0u8; N]; 11]`) scratch.
#[cfg(target_arch = "aarch64")]
const NEON_PACKED_PAD_MIN: usize = 8;

#[cfg(target_arch = "aarch64")]
#[inline]
fn neon_packed_kernel(len: usize) -> unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8) {
    match len {
        16 => ffi_neon::blake3_servil_neon_p11_packed16,
        32 => ffi_neon::blake3_servil_neon_p11_packed32,
        48 => ffi_neon::blake3_servil_neon_p11_packed48,
        64 => ffi_neon::blake3_servil_neon_p11_packed64,
        _ => unreachable!("asserted len in {{16, 32, 48, 64}}"),
    }
}

#[cfg(all(test, target_arch = "aarch64"))]
std::thread_local! {
    /// When `Some`, records `(inputs_ptr, outputs_ptr, groups)` for each NEON
    /// packed FFI invocation on this thread, letting tests distinguish in-place
    /// tails from stack-scratch tails without growing during unrelated tests.
    static NEON_PACKED_CALLS: core::cell::RefCell<Option<std::vec::Vec<(usize, usize, u64)>>> = const { core::cell::RefCell::new(None) };
}

#[cfg(target_arch = "aarch64")]
#[inline(always)]
unsafe fn call_neon_packed(
    kernel: unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8),
    inputs: *const u8,
    groups: u64,
    key: *const u32,
    root_flags: u32,
    outputs: *mut u8,
) {
    crate::ran_kernel(kernel as *const ());
    #[cfg(test)]
    let _ = NEON_PACKED_CALLS.try_with(|c| {
        if let Some(log) = c.borrow_mut().as_mut() {
            log.push((inputs as usize, outputs as usize, groups));
        }
    });
    // Sound: forwarded from caller's `unsafe fn` contract (`11 * groups * len`
    // readable input bytes and `11 * groups` writable 32-byte output slots).
    unsafe {
        kernel(inputs, groups, key, root_flags, outputs);
    }
}

/// Minimum x86-64 AVX-512 / AVX2 remainder padded directly into a packed SIMD
/// kernel (`32`/`16`-lane AVX-512 or `8`-lane AVX2) rather than falling back to
/// `hash_packed_expand` (`Block::ZERO` + `output8`/`output16` descriptors;
/// measured on EPYC 9255 / Ice Lake / Zen 3 at `-22%..-56%` faster).
#[cfg(target_arch = "x86_64")]
const X86_PACKED_PAD_MIN: usize = 3;
/// Minimum remainder for zero-copy in-place overlapping 8-lane AVX2 tail when
/// `done > 0` (beats 2 serial calls on Zen 3 for `N = 18 = 16 + 2`).
#[cfg(target_arch = "x86_64")]
const X86_PACKED_OVERLAP_MIN: usize = 2;

#[cfg(target_arch = "x86_64")]
#[inline]
fn avx512_packed_x32_kernel(len: usize) -> unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8) {
    match len {
        16 => ffi_x86::blake3_servil_avx512_packed16_x32,
        32 => ffi_x86::blake3_servil_avx512_packed32_x32,
        48 => ffi_x86::blake3_servil_avx512_packed48_x32,
        64 => ffi_x86::blake3_servil_avx512_packed64_x32,
        _ => unreachable!("asserted len in {{16, 32, 48, 64}}"),
    }
}

#[cfg(target_arch = "x86_64")]
#[inline]
fn avx512_packed_kernel(len: usize) -> unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8) {
    match len {
        16 => ffi_x86::blake3_servil_avx512_packed16,
        32 => ffi_x86::blake3_servil_avx512_packed32,
        48 => ffi_x86::blake3_servil_avx512_packed48,
        64 => ffi_x86::blake3_servil_avx512_packed64,
        _ => unreachable!("asserted len in {{16, 32, 48, 64}}"),
    }
}

#[cfg(target_arch = "x86_64")]
#[inline]
fn avx2_packed_kernel(len: usize) -> unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8) {
    match len {
        16 => ffi_x86::blake3_servil_avx2_packed16,
        32 => ffi_x86::blake3_servil_avx2_packed32,
        48 => ffi_x86::blake3_servil_avx2_packed48,
        _ => unreachable!("asserted len in {{16, 32, 48}}"),
    }
}

#[cfg(target_arch = "x86_64")]
#[inline(never)]
fn x86_packed_tail<const N: usize, const OUT: usize, const W: usize>(
    kernel: unsafe extern "C" fn(*const u8, u64, *const u32, u32, *mut u8),
    input: &[u8],
    key: &CVWords,
    root_flags: u32,
    outputs: &mut [[u8; OUT]],
) {
    const { assert!(N == 16 || N == 32 || N == 48 || N == 64, "packed messages are 16, 32, 48, or 64 bytes") };
    const { assert!(OUT == 16 || OUT == 32, "packed outputs are 16 or 32 bytes") };
    const { assert!(W == 8 || W == 16, "x86 packed tail width is 8 or 16") };
    assert!((X86_PACKED_PAD_MIN..W).contains(&outputs.len()), "x86 packed tail count must be in {X86_PACKED_PAD_MIN}..{W}");
    assert_eq!(input.len(), outputs.len() * N, "x86 packed tail input size mismatch");
    let mut pad_in = [[0u8; N]; W];
    pad_in.as_flattened_mut()[..input.len()].copy_from_slice(input);
    let mut pad_out = [[0u8; OUT]; W];
    crate::ran_kernel(kernel as *const ());
    // Sound: caller verified AVX-512 (W == 16) or AVX2 (W == 8), `kernel`
    // matches `(N, W)`, `pad_in` holds `W * N` initialized readable bytes, and
    // `pad_out` holds `W` writable `OUT`-byte slots (matching mode bits in `root_flags`).
    unsafe {
        kernel(pad_in.as_ptr().cast(), 1, key.as_ptr(), root_flags, pad_out.as_mut_ptr().cast());
    }
    outputs.copy_from_slice(&pad_out[..outputs.len()]);
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn neon_packed_tail<const N: usize, const OUT: usize>(input: &[u8], key: &CVWords, root_flags: u32, outputs: &mut [[u8; OUT]]) {
    const { assert!(N == 16 || N == 32 || N == 48 || N == 64, "packed messages are 16, 32, 48, or 64 bytes") };
    const { assert!(OUT == 16 || OUT == 32, "packed outputs are 16 or 32 bytes") };
    assert!((NEON_PACKED_PAD_MIN..11).contains(&outputs.len()), "NEON packed tail count must be in {NEON_PACKED_PAD_MIN}..11");
    assert_eq!(input.len(), outputs.len() * N, "NEON packed tail input size mismatch");
    let kernel = neon_packed_kernel(N);
    let mut pad_in = [[0u8; N]; 11];
    pad_in.as_flattened_mut()[..input.len()].copy_from_slice(input);
    let mut pad_out = [[0u8; OUT]; 11];
    // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`; `kernel`
    // matches `N`, so `pad_in` holds `11 * N` initialized readable bytes and
    // `pad_out` holds 11 writable `OUT`-byte slots (matching mode bits in `root_flags`).
    unsafe {
        call_neon_packed(kernel, pad_in.as_ptr().cast(), 1, key.as_ptr(), root_flags, pad_out.as_mut_ptr().cast());
    }
    outputs.copy_from_slice(&pad_out[..outputs.len()]);
}

/// Hash full SIMD groups (and padded or overlapping small-batch remainders on
/// x86-64 AVX-512/AVX2 and AArch64 NEON) of `len`-byte packed messages (`len`
/// in `{16, 32, 48, 64}`) on `platform`, writing one `OUT`-byte digest (`16` or
/// `32`) per message to `outputs` and returning the number of messages hashed.
///
/// Requires `input.len() == len * outputs.len()`.
#[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(unused_variables, unused_mut))]
pub(crate) fn hash_packed_groups<const OUT: usize>(input: &[u8], len: usize, key: &CVWords, flags: u8, outputs: &mut [[u8; OUT]], platform: Platform) -> usize {
    const { assert!(OUT == 16 || OUT == 32, "packed outputs are 16 or 32 bytes") };
    assert!(matches!(len, 16 | 32 | 48 | 64), "packed messages are 16, 32, 48, or 64 bytes, not {len}");
    assert_eq!(input.len(), len.checked_mul(outputs.len()).expect("packed input size overflow"), "packed input length must equal len * outputs.len()");
    let out_bit = if OUT == 16 { PACKED_TRUNC16_BIT } else { 0 };
    let root_flags = u32::from(flags | CHUNK_START | CHUNK_END | ROOT) | out_bit;
    let mut done = 0usize;

    #[cfg(target_arch = "aarch64")]
    if matches!(platform, Platform::SME2 { .. }) {
        let groups = outputs.len() / 16;
        if groups > 0 {
            let kernel: unsafe extern "C" fn(*const u8, *const u32, u32, *mut u8, u64) -> u64 = match len {
                16 => ffi_sme2::blake3_servil_sme2_packed16,
                32 => ffi_sme2::blake3_servil_sme2_packed32,
                48 => ffi_sme2::blake3_servil_sme2_packed48,
                64 => ffi_sme2::blake3_servil_sme2_packed64,
                _ => unreachable!("asserted len in {{16, 32, 48, 64}}"),
            };
            // Sound: `Platform::SME2` verified SME2 support; `input` holds at
            // least `16 * groups * len` bytes and `outputs` holds at least
            // `16 * groups` writable `OUT`-byte slots (matching mode bits in `root_flags`).
            // The kernel checks SVL == 16 via `rdsvl` before touching ZA/streaming
            // state and returns the live SVL; only when it returns 16 were the
            // outputs written.
            let svl = unsafe { kernel(input.as_ptr(), key.as_ptr(), root_flags, outputs.as_mut_ptr().cast(), groups as u64) };
            if svl == 16 {
                crate::ran_kernel(kernel as *const ());
                done += groups * 16;
            }
        }
        // Any remaining messages (either SVL != 16 on Linux, < 16 messages,
        // or the 11..15 tail after full SME2 groups) fall through to NEON 8+3.
    }

    #[cfg(target_arch = "aarch64")]
    if matches!(platform, Platform::NEON { .. } | Platform::SME2 { .. }) {
        let rem = outputs.len() - done;
        let groups = rem / 11;
        if groups > 0 {
            let kernel = neon_packed_kernel(len);
            // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`;
            // `input[done * len..]` has at least `11 * groups * len` readable
            // bytes and `outputs[done..]` has at least `11 * groups` writable
            // `OUT`-byte slots (matching mode bits in `root_flags`).
            unsafe {
                call_neon_packed(kernel, input[done * len..].as_ptr(), groups as u64, key.as_ptr(), root_flags, outputs[done..].as_mut_ptr().cast());
            }
            done += groups * 11;
        }
        let rem = outputs.len() - done;
        if rem >= NEON_PACKED_PAD_MIN {
            if done > 0 {
                // At least 11 contiguous messages already sit at the end of
                // `input` / `outputs` (`done >= 11` after NEON or `>= 16` after
                // SME2): finish the final 11 slots in place with zero scratch
                // buffer, zero zero-fill, and zero copies.
                let tail_start = outputs.len() - 11;
                let kernel = neon_packed_kernel(len);
                // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`;
                // `done > 0` guarantees `outputs.len() >= 11`, so
                // `input[tail_start * len..]` has `11 * len` readable bytes and
                // `outputs[tail_start..]` has 11 writable `OUT`-byte slots.
                unsafe {
                    call_neon_packed(kernel, input[tail_start * len..].as_ptr(), 1, key.as_ptr(), root_flags, outputs[tail_start..].as_mut_ptr().cast());
                }
            } else {
                match len {
                    16 => neon_packed_tail::<16, OUT>(input, key, root_flags, outputs),
                    32 => neon_packed_tail::<32, OUT>(input, key, root_flags, outputs),
                    48 => neon_packed_tail::<48, OUT>(input, key, root_flags, outputs),
                    64 => neon_packed_tail::<64, OUT>(input, key, root_flags, outputs),
                    _ => unreachable!("asserted len in {{16, 32, 48, 64}}"),
                }
            }
            done += rem;
        }
        return done;
    }

    #[cfg(target_arch = "x86_64")]
    {
        done += hash_packed_groups_x86::<OUT>(input, len, key, root_flags, outputs, platform, crate::platform::wide_avx512());
    }

    #[cfg(all(target_arch = "arm", blake3_cortex_m_mve))]
    if OUT <= 32 {
        done += crate::cortex_m::hash_packed_mve::<OUT>(input, len, key, flags | CHUNK_START | CHUNK_END | ROOT, outputs);
    }

    done
}

#[cfg(target_arch = "x86_64")]
#[inline]
fn hash_packed_groups_x86<const OUT: usize>(
    input: &[u8],
    len: usize,
    key: &CVWords,
    root_flags: u32,
    outputs: &mut [[u8; OUT]],
    platform: Platform,
    wide: bool,
) -> usize {
    let mut done = 0usize;

    if matches!(platform, Platform::AVX512 { .. }) {
        let groups32 = outputs.len() / 32;
        if groups32 > 0 {
            let kernel = avx512_packed_x32_kernel(len);
            crate::ran_kernel(kernel as *const ());
            crate::ran_kernel_width(kernel as *const (), groups32 * 32);
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `input` holds at
            // least `32 * groups32 * len` readable bytes and `outputs` holds at
            // least `32 * groups32` writable `OUT`-byte slots.
            unsafe {
                kernel(input.as_ptr(), groups32 as u64, key.as_ptr(), root_flags, outputs.as_mut_ptr().cast());
            }
            done += groups32 * 32;
        }
        let rem = outputs.len() - done;
        // When `done > 0` (`outputs.len() >= 32`), the 32-lane kernel is already
        // hot in L1I, so an overlapping `x32` tail finishes `rem >= 17` cleanly
        // with zero extra code footprint. For `17..=31` (`done == 0`), fall
        // through to the 16-lane kernel + fast tail so small verify workloads
        // never pull a cold 14 KiB `x32` kernel into the 32 KiB L1I cache.
        if wide && done > 0 && rem >= 17 {
            let kernel = avx512_packed_x32_kernel(len);
            let tail_start = outputs.len() - 32;
            crate::ran_kernel(kernel as *const ());
            crate::ran_kernel_width(kernel as *const (), 32);
            // Sound: `Platform::AVX512` verified AVX-512F+VL; top-of-function
            // asserted `input.len() == outputs.len() * len` and `done > 0`
            // guarantees `outputs.len() >= 32`, so `input[tail_start * len..]`
            // has `32 * len` readable bytes and `outputs[tail_start..]` has
            // `32` writable `OUT`-byte slots. Recomputing overlapping trailing
            // lanes writes identical deterministic digests in place.
            unsafe {
                kernel(input[tail_start * len..].as_ptr(), 1, key.as_ptr(), root_flags, outputs[tail_start..].as_mut_ptr().cast());
            }
            done += rem;
        }
        let rem = outputs.len() - done;
        let groups = rem / 16;
        if groups > 0 {
            let kernel = avx512_packed_kernel(len);
            crate::ran_kernel(kernel as *const ());
            crate::ran_kernel_width(kernel as *const (), groups * 16);
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `input[done * len..]`
            // holds at least `16 * groups * len` readable bytes and `outputs[done..]`
            // holds at least `16 * groups` writable `OUT`-byte slots.
            unsafe {
                kernel(input[done * len..].as_ptr(), groups as u64, key.as_ptr(), root_flags, outputs[done..].as_mut_ptr().cast());
            }
            done += groups * 16;
        }
        let rem = outputs.len() - done;
        // On wide AVX-512 (Zen 5), a single 16-lane AVX-512 call beats AVX2
        // and `output16` for every `rem in 3..=15` (-20%..-49%); on !wide
        // AVX-512 (Ice Lake), `rem in 9..=15` wins via 16-lane AVX-512
        // (-19%..-32%) while `rem in 3..=8` wins via 8-lane AVX2 (-12%..-21%).
        if rem >= X86_PACKED_PAD_MIN && (wide || rem >= 9) {
            let kernel = avx512_packed_kernel(len);
            if done > 0 {
                let tail_start = outputs.len() - 16;
                crate::ran_kernel(kernel as *const ());
                crate::ran_kernel_width(kernel as *const (), 16);
                // Sound: `done > 0` guarantees `outputs.len() >= 16`; recomputing
                // overlapping trailing lanes writes identical bytes in place.
                unsafe {
                    kernel(input[tail_start * len..].as_ptr(), 1, key.as_ptr(), root_flags, outputs[tail_start..].as_mut_ptr().cast());
                }
            } else {
                match len {
                    16 => x86_packed_tail::<16, OUT, 16>(kernel, input, key, root_flags, outputs),
                    32 => x86_packed_tail::<32, OUT, 16>(kernel, input, key, root_flags, outputs),
                    48 => x86_packed_tail::<48, OUT, 16>(kernel, input, key, root_flags, outputs),
                    64 => x86_packed_tail::<64, OUT, 16>(kernel, input, key, root_flags, outputs),
                    _ => unreachable!("asserted len in {{16, 32, 48, 64}}"),
                }
            }
            done += rem;
        }
    }

    // For 64-byte messages, AVX2's `output8` beats an 8-lane packed64 kernel
    // (13.02 vs 13.50 ns/comp on Zen 3; 250 vs 284 ns at n=3 on Ice Lake), so
    // only 16/32/48-byte messages use the AVX2 packed path (#639).
    if matches!(platform, Platform::AVX2 { .. } | Platform::AVX512 { .. }) && len != crate::BLOCK_LEN {
        let rem = outputs.len() - done;
        let groups = rem / 8;
        if groups > 0 {
            let kernel = avx2_packed_kernel(len);
            crate::ran_kernel(kernel as *const ());
            // Sound: `Platform::AVX2` and `Platform::AVX512` guarantee AVX2;
            // `input[done * len..]` holds at least `8 * groups * len` readable
            // bytes and `outputs[done..]` holds at least `8 * groups` writable
            // `OUT`-byte slots.
            unsafe {
                kernel(input[done * len..].as_ptr(), groups as u64, key.as_ptr(), root_flags, outputs[done..].as_mut_ptr().cast());
            }
            done += groups * 8;
        }
        let rem = outputs.len() - done;
        let min_pad = if done > 0 { X86_PACKED_OVERLAP_MIN } else { X86_PACKED_PAD_MIN };
        if rem >= min_pad {
            let kernel = avx2_packed_kernel(len);
            if done > 0 {
                let tail_start = outputs.len() - 8;
                crate::ran_kernel(kernel as *const ());
                // Sound: `done > 0` guarantees `outputs.len() >= 8`; recomputing
                // overlapping trailing lanes writes identical bytes in place.
                unsafe {
                    kernel(input[tail_start * len..].as_ptr(), 1, key.as_ptr(), root_flags, outputs[tail_start..].as_mut_ptr().cast());
                }
            } else {
                match len {
                    16 => x86_packed_tail::<16, OUT, 8>(kernel, input, key, root_flags, outputs),
                    32 => x86_packed_tail::<32, OUT, 8>(kernel, input, key, root_flags, outputs),
                    48 => x86_packed_tail::<48, OUT, 8>(kernel, input, key, root_flags, outputs),
                    _ => unreachable!("asserted len in {{16, 32, 48}}"),
                }
            }
            done += rem;
        }
    }

    done
}

#[cfg(all(test, target_arch = "x86_64"))]
pub(crate) fn entries_avx2() -> [(&'static str, *const ()); 3] {
    [
        ("avx2_packed16", ffi_x86::blake3_servil_avx2_packed16 as *const ()),
        ("avx2_packed32", ffi_x86::blake3_servil_avx2_packed32 as *const ()),
        ("avx2_packed48", ffi_x86::blake3_servil_avx2_packed48 as *const ()),
    ]
}

#[cfg(all(test, target_arch = "x86_64"))]
pub(crate) fn entries_avx512() -> [(&'static str, *const ()); 8] {
    [
        ("avx512_packed16", ffi_x86::blake3_servil_avx512_packed16 as *const ()),
        ("avx512_packed32", ffi_x86::blake3_servil_avx512_packed32 as *const ()),
        ("avx512_packed48", ffi_x86::blake3_servil_avx512_packed48 as *const ()),
        ("avx512_packed64", ffi_x86::blake3_servil_avx512_packed64 as *const ()),
        ("avx512_packed16_x32", ffi_x86::blake3_servil_avx512_packed16_x32 as *const ()),
        ("avx512_packed32_x32", ffi_x86::blake3_servil_avx512_packed32_x32 as *const ()),
        ("avx512_packed48_x32", ffi_x86::blake3_servil_avx512_packed48_x32 as *const ()),
        ("avx512_packed64_x32", ffi_x86::blake3_servil_avx512_packed64_x32 as *const ()),
    ]
}

#[cfg(target_arch = "x86_64")]
mod ffi_x86 {
    unsafe extern "C" {
        pub fn blake3_servil_avx512_packed16_x32(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx512_packed32_x32(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx512_packed48_x32(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx512_packed64_x32(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);

        pub fn blake3_servil_avx512_packed16(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx512_packed32(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx512_packed48(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx512_packed64(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);

        pub fn blake3_servil_avx2_packed16(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx2_packed32(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_avx2_packed48(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);

    }
}

#[cfg(all(test, target_arch = "aarch64"))]
pub(crate) unsafe fn call_sme2_packed(len: usize, input: *const u8, key: *const u32, flags: u32, out: *mut u8, groups: u64) -> u64 {
    // Sound: caller verified SME2 support and provided buffers covering `16 * groups` packed messages and outputs.
    unsafe {
        match len {
            16 => ffi_sme2::blake3_servil_sme2_packed16(input, key, flags, out, groups),
            32 => ffi_sme2::blake3_servil_sme2_packed32(input, key, flags, out, groups),
            48 => ffi_sme2::blake3_servil_sme2_packed48(input, key, flags, out, groups),
            64 => ffi_sme2::blake3_servil_sme2_packed64(input, key, flags, out, groups),
            _ => unreachable!("packed width {len}"),
        }
    }
}

#[cfg(target_arch = "aarch64")]
mod ffi_sme2 {
    unsafe extern "C" {
        pub fn blake3_servil_sme2_packed16(input: *const u8, key: *const u32, flags: u32, out: *mut u8, groups: u64) -> u64;
        pub fn blake3_servil_sme2_packed32(input: *const u8, key: *const u32, flags: u32, out: *mut u8, groups: u64) -> u64;
        pub fn blake3_servil_sme2_packed48(input: *const u8, key: *const u32, flags: u32, out: *mut u8, groups: u64) -> u64;
        pub fn blake3_servil_sme2_packed64(input: *const u8, key: *const u32, flags: u32, out: *mut u8, groups: u64) -> u64;

    }
}

#[cfg(target_arch = "aarch64")]
mod ffi_neon {
    unsafe extern "C" {
        pub fn blake3_servil_neon_p11_packed16(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_neon_p11_packed32(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_neon_p11_packed48(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);
        pub fn blake3_servil_neon_p11_packed64(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8);

    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Mode;
    use crate::OUT_LEN;
    use crate::throughput::hash_many;

    fn check_width<const N: usize>()
    where
        [[u8; N]]: crate::block::Prepared,
    {
        crate::initialize();
        let key = [0x42u8; 32];
        let ctx = "blake3-servil packed direct-load test";
        for (m_idx, mode) in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(ctx)].into_iter().enumerate() {
            for count in [0usize, 1, 7, 8, 9, 10, 11, 12, 15, 16, 17, 22, 24, 27, 32, 33, 43] {
                let mut packed = std::vec![[0u8; N]; count];
                for (i, slot) in packed.iter_mut().enumerate() {
                    for (j, b) in slot.iter_mut().enumerate() {
                        *b = ((i.wrapping_mul(257).wrapping_add(j.wrapping_mul(31))) ^ 0x5c).to_le_bytes()[0];
                    }
                }
                let mut out = std::vec![[0u8; OUT_LEN]; count];
                hash_many(mode, packed.as_slice(), &mut out);
                for (i, (slot, got)) in packed.iter().zip(&out).enumerate() {
                    let want = crate::test::official::hash(mode, slot);
                    assert_eq!(*got, want, "Packed<{N}> count={count} i={i} mode={m_idx}");
                }
            }
        }
    }

    #[test]
    fn packed_16_32_48_64_match_official_across_counts_and_modes() {
        check_width::<16>();
        check_width::<32>();
        check_width::<48>();
        check_width::<64>();
    }

    #[test]
    fn packed_whole_groups_take_direct_load_kernels() {
        crate::initialize();
        let platform = Platform::detect();
        let (group_len, entries): (usize, [usize; 3]) = match platform {
            #[cfg(target_arch = "aarch64")]
            Platform::SME2 { .. } => (
                16,
                [
                    ffi_sme2::blake3_servil_sme2_packed16 as *const () as usize,
                    ffi_sme2::blake3_servil_sme2_packed32 as *const () as usize,
                    ffi_sme2::blake3_servil_sme2_packed48 as *const () as usize,
                ],
            ),
            #[cfg(target_arch = "aarch64")]
            Platform::NEON { .. } => (
                11,
                [
                    ffi_neon::blake3_servil_neon_p11_packed16 as *const () as usize,
                    ffi_neon::blake3_servil_neon_p11_packed32 as *const () as usize,
                    ffi_neon::blake3_servil_neon_p11_packed48 as *const () as usize,
                ],
            ),
            #[cfg(target_arch = "x86_64")]
            Platform::AVX512 { .. } => (
                16,
                [
                    ffi_x86::blake3_servil_avx512_packed16 as *const () as usize,
                    ffi_x86::blake3_servil_avx512_packed32 as *const () as usize,
                    ffi_x86::blake3_servil_avx512_packed48 as *const () as usize,
                ],
            ),
            #[cfg(target_arch = "x86_64")]
            Platform::AVX2 { .. } => (
                8,
                [
                    ffi_x86::blake3_servil_avx2_packed16 as *const () as usize,
                    ffi_x86::blake3_servil_avx2_packed32 as *const () as usize,
                    ffi_x86::blake3_servil_avx2_packed48 as *const () as usize,
                ],
            ),
            #[cfg(target_arch = "x86_64")]
            Platform::SSE41 { .. } => return, // (riscv64 arm follows; kept adjacent so the diff hunk stays anchored)
            #[cfg(target_arch = "riscv64")]
            Platform::RISCV { .. } => return, // Tier 2 scalar: no packed kernel dispatch
            #[cfg(target_arch = "arm")]
            Platform::CortexM { .. } => return, // Tier 2 scalar: no packed kernel dispatch
        };

        for (idx, len) in [16usize, 32, 48].into_iter().enumerate() {
            #[cfg(target_arch = "aarch64")]
            let below_group = if matches!(platform, Platform::NEON { .. }) { NEON_PACKED_PAD_MIN - 1 } else { group_len - 1 };
            #[cfg(target_arch = "x86_64")]
            let below_group = X86_PACKED_PAD_MIN - 1;
            #[cfg(not(any(target_arch = "aarch64", target_arch = "x86_64")))]
            let below_group = group_len - 1;
            #[cfg(target_arch = "x86_64")]
            let x32_entry = [
                ffi_x86::blake3_servil_avx512_packed16_x32 as *const () as usize,
                ffi_x86::blake3_servil_avx512_packed32_x32 as *const () as usize,
                ffi_x86::blake3_servil_avx512_packed48_x32 as *const () as usize,
            ][idx];
            for (count, reached) in [(group_len, true), (2 * group_len, true), (below_group, false)] {
                let mut input = std::vec![0u8; count * len];
                for (i, b) in input.iter_mut().enumerate() {
                    *b = (i.wrapping_mul(17) ^ 0x33).to_le_bytes()[0];
                }
                let mut out = std::vec![[0u8; OUT_LEN]; count];
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                crate::many::hash_many_on(&input, len, len, &crate::IV, 0, &mut out, platform);
                let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                #[cfg(target_arch = "x86_64")]
                let expected = if matches!(platform, Platform::AVX512 { .. }) && count == 32 { x32_entry } else { entries[idx] };
                #[cfg(not(target_arch = "x86_64"))]
                let expected = entries[idx];
                assert_eq!(ran.contains(&expected), reached, "packed<{len}> count={count}");
                if reached {
                    assert_eq!(ran.len(), 1, "packed<{len}> exact groups run direct kernel alone: {ran:?}");
                }
            }
        }

        // Verify direct packed64 dispatch for `hash_many_trunc16` (AVX-512,
        // SME2, NEON) and 32-byte `hash_many` (AVX-512, non-Apple NEON; #639).
        #[cfg(target_arch = "x86_64")]
        if matches!(platform, Platform::AVX512 { .. }) {
            for (count, expected) in [
                (16usize, ffi_x86::blake3_servil_avx512_packed64 as *const () as usize),
                (32usize, ffi_x86::blake3_servil_avx512_packed64_x32 as *const () as usize),
            ] {
                let input = std::vec![0x5Au8; count * 64];
                let mut out32 = std::vec![[0u8; OUT_LEN]; count];
                let mut out16 = std::vec![[0u8; 16]; count];
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                crate::many::hash_many_on(&input, 64, 64, &crate::IV, 0, &mut out32, platform);
                let ran32 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                assert!(ran32.contains(&expected) && ran32.len() == 1, "avx512 packed64 full32 count={count}: {ran32:?}");
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                crate::many::hash_many_trunc16_on(&input, 64, 64, &crate::IV, 0, &mut out16, platform);
                let ran16 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                assert!(ran16.contains(&expected) && ran16.len() == 1, "avx512 packed64 trunc16 count={count}: {ran16:?}");
            }
        }
        #[cfg(target_arch = "aarch64")]
        {
            let expected64 = match platform {
                Platform::SME2 { .. } => ffi_sme2::blake3_servil_sme2_packed64 as *const () as usize,
                Platform::NEON { .. } => ffi_neon::blake3_servil_neon_p11_packed64 as *const () as usize,
            };
            for count in [group_len, 2 * group_len] {
                let input = std::vec![0x5Au8; count * 64];
                let mut out16 = std::vec![[0u8; 16]; count];
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                crate::many::hash_many_trunc16_on(&input, 64, 64, &crate::IV, 0, &mut out16, platform);
                let ran16 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                assert!(ran16.contains(&expected64) && ran16.len() == 1, "aarch64 packed64 trunc16 count={count}: {ran16:?}");
                if matches!(platform, Platform::NEON { .. }) && !crate::neon_hybrid::apple_cores() {
                    let mut out32 = std::vec![[0u8; OUT_LEN]; count];
                    crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                    crate::many::hash_many_on(&input, 64, 64, &crate::IV, 0, &mut out32, platform);
                    let ran32 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                    assert!(ran32.contains(&expected64) && ran32.len() == 1, "non-Apple NEON packed64 full32 count={count}: {ran32:?}");
                }
            }
        }
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn packed_x86_both_wide_and_narrow_avx512_branches_dispatch_and_match() {
        crate::initialize();
        let Some(avx512) = Platform::avx512() else {
            return;
        };
        let avx2_entries = entries_avx2();
        let avx512_entries = entries_avx512();
        let rflags = u32::from(crate::CHUNK_START | crate::CHUNK_END | crate::ROOT) | PACKED_TRUNC16_BIT;
        for wide in [false, true] {
            for (idx, len) in [16usize, 32, 48, 64].into_iter().enumerate() {
                let p2 = if len == crate::BLOCK_LEN { 0 } else { avx2_entries[idx].1 as usize };
                let p512 = avx512_entries[idx].1 as usize;
                let p512_x32 = avx512_entries[idx + 4].1 as usize;
                for count in 1usize..=64 {
                    let mut input = std::vec![0u8; count * len];
                    for (i, b) in input.iter_mut().enumerate() {
                        *b = ((i.wrapping_mul(37) ^ len.wrapping_mul(11) ^ 0x5c) & 0xff) as u8;
                    }
                    let mut out = std::vec![[0u8; 16]; count];
                    crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                    let done = hash_packed_groups_x86::<16>(&input, len, crate::IV, rflags, &mut out, avx512, wide);
                    let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                    let rem32 = count % 32;
                    let wide_x32_tail = wide && count >= 32 && rem32 >= 17;
                    let rem16 = if wide_x32_tail { 0 } else { count % 16 };
                    let avx512_tail = !wide_x32_tail && ((wide && rem16 >= 3) || (!wide && rem16 >= 9));
                    let avx2_tail = len != crate::BLOCK_LEN && !wide_x32_tail && ((!wide && (3..=8).contains(&rem16)) || (count >= 16 && rem16 == 2));
                    let want_done = if wide_x32_tail || avx512_tail || avx2_tail { count } else { count - rem16 };
                    assert_eq!(done, want_done, "wide={wide} len={len} count={count}");
                    let want_x32 = count >= 32;
                    let want_p512 = !wide_x32_tail && ((rem32 >= 16) || avx512_tail);
                    let want_p2 = avx2_tail;
                    assert_eq!(ran.contains(&p512_x32), want_x32, "wide={wide} len={len} count={count} x32");
                    assert_eq!(ran.contains(&p512), want_p512, "wide={wide} len={len} count={count} p512");
                    if p2 != 0 {
                        assert_eq!(ran.contains(&p2), want_p2, "wide={wide} len={len} count={count} p2");
                    }
                    for i in 0..done {
                        let want = crate::test::official::hash(Mode::Plain, &input[i * len..(i + 1) * len]);
                        assert_eq!(out[i], want[..16], "wide={wide} len={len} count={count} lane={i}");
                    }
                }
            }
        }
    }

    #[cfg(target_arch = "aarch64")]
    fn fill_distinct_packed(buf: &mut [u8], len: usize) {
        for (msg_idx, msg) in buf.chunks_exact_mut(len).enumerate() {
            let tag = (msg_idx as u32).to_le_bytes();
            msg[..4].copy_from_slice(&tag);
            for (j, b) in msg[4..].iter_mut().enumerate() {
                *b = ((msg_idx.wrapping_mul(37) ^ j.wrapping_mul(17) ^ 0xa5) & 0xff) as u8;
            }
        }
    }

    #[cfg(target_arch = "aarch64")]
    #[test]
    fn packed_neon_padded_tail_threshold_and_digests() {
        crate::initialize();
        let neon = Platform::own_core();
        let neon_entries = [
            ffi_neon::blake3_servil_neon_p11_packed16 as *const () as usize,
            ffi_neon::blake3_servil_neon_p11_packed32 as *const () as usize,
            ffi_neon::blake3_servil_neon_p11_packed48 as *const () as usize,
            ffi_neon::blake3_servil_neon_p11_packed64 as *const () as usize,
        ];
        let key_bytes = [0x42u8; 32];
        let ctx = "blake3-servil neon packed tail test";
        for mode in [Mode::Plain, Mode::Keyed(&key_bytes), Mode::DeriveKey(ctx)] {
            let (key, flags) = mode.key_and_flags();
            for (idx, len) in [16usize, 32, 48, 64].into_iter().enumerate() {
                for (count, want_done, want_ran) in [
                    (NEON_PACKED_PAD_MIN - 1, 0, false),
                    (NEON_PACKED_PAD_MIN, NEON_PACKED_PAD_MIN, true),
                    (9, 9, true),
                    (10, 10, true),
                    (18, 11, true),
                    (19, 19, true),
                    (20, 20, true),
                    (21, 21, true),
                ] {
                    let mut input = std::vec![0u8; count * len];
                    fill_distinct_packed(&mut input, len);
                    let mut out = std::vec![[0u8; OUT_LEN]; count];
                    crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                    NEON_PACKED_CALLS.with(|c| *c.borrow_mut() = Some(std::vec::Vec::new()));
                    let done = hash_packed_groups(&input, len, &key, flags, &mut out, neon);
                    let calls = NEON_PACKED_CALLS.with(|c| c.borrow_mut().take()).unwrap();
                    let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                    let in_base = input.as_ptr() as usize;
                    let out_base = out.as_ptr() as usize;
                    assert_eq!(done, want_done, "NEON packed<{len}> count={count}");
                    assert_eq!(ran.contains(&neon_entries[idx]), want_ran, "NEON packed<{len}> count={count} ran={ran:?}");
                    if !want_ran {
                        assert!(calls.is_empty(), "NEON packed<{len}> count={count} unexpected calls={calls:?}");
                    } else if count < 11 {
                        // Lone 8..=10-message batch runs through stack scratch.
                        assert_eq!(calls.len(), 1, "NEON lone tail packed<{len}> count={count}");
                        assert_eq!(calls[0].2, 1);
                        assert_ne!(calls[0].0, in_base, "NEON lone tail must use input scratch");
                        assert_ne!(calls[0].1, out_base, "NEON lone tail must use output scratch");
                    } else if count == 18 {
                        assert_eq!(calls, std::vec![(in_base, out_base, 1)], "NEON packed<{len}> count={count}");
                    } else {
                        // 19..=21: 1 full group at 0 + 1 in-place overlapping tail at count - 11.
                        let tail = count - 11;
                        assert_eq!(
                            calls,
                            std::vec![(in_base, out_base, 1), (in_base + tail * len, out_base + tail * OUT_LEN, 1)],
                            "NEON overlapping tail packed<{len}> count={count}"
                        );
                    }
                    for i in 0..done {
                        let want = crate::test::official::hash(mode, &input[i * len..][..len]);
                        assert_eq!(out[i], want, "NEON packed<{len}> count={count} i={i}");
                    }
                }
            }
        }
        // When running on a 512-bit SME2 thread, also verify post-SME2 NEON
        // in-place overlapping tails (16 + 7..=11 and 32 + 8..=10) check both
        // kernels, exact in-place pointer offsets, and distinct per-lane digests.
        if let Some(sme2) = Platform::sme2() {
            let sme2_entries = [
                ffi_sme2::blake3_servil_sme2_packed16 as *const () as usize,
                ffi_sme2::blake3_servil_sme2_packed32 as *const () as usize,
                ffi_sme2::blake3_servil_sme2_packed48 as *const () as usize,
                ffi_sme2::blake3_servil_sme2_packed64 as *const () as usize,
            ];
            let (key, flags) = Mode::Keyed(&key_bytes).key_and_flags();
            for (idx, len) in [16usize, 32, 48, 64].into_iter().enumerate() {
                for (count, want_done, want_neon) in
                    [(23, 16, false), (24, 24, true), (25, 25, true), (26, 26, true), (27, 27, true), (40, 40, true), (41, 41, true), (42, 42, true)]
                {
                    let mut input = std::vec![0u8; count * len];
                    fill_distinct_packed(&mut input, len);
                    let mut out = std::vec![[0u8; OUT_LEN]; count];
                    crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                    NEON_PACKED_CALLS.with(|c| *c.borrow_mut() = Some(std::vec::Vec::new()));
                    let done = hash_packed_groups(&input, len, &key, flags, &mut out, sme2);
                    let calls = NEON_PACKED_CALLS.with(|c| c.borrow_mut().take()).unwrap();
                    let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                    let in_base = input.as_ptr() as usize;
                    let out_base = out.as_ptr() as usize;
                    assert_eq!(done, want_done, "SME2+NEON packed<{len}> count={count}");
                    assert!(ran.contains(&sme2_entries[idx]), "SME2 packed<{len}> count={count} ran={ran:?}");
                    assert_eq!(ran.contains(&neon_entries[idx]), want_neon, "post-SME2 NEON packed<{len}> count={count} ran={ran:?}");
                    if !want_neon {
                        assert!(calls.is_empty(), "post-SME2 packed<{len}> count={count} unexpected NEON calls={calls:?}");
                    } else {
                        let tail = count - 11;
                        assert_eq!(
                            calls,
                            std::vec![(in_base + tail * len, out_base + tail * OUT_LEN, 1)],
                            "post-SME2 in-place NEON tail packed<{len}> count={count}"
                        );
                    }
                    for i in 0..done {
                        let want = crate::test::official::hash(Mode::Keyed(&key_bytes), &input[i * len..][..len]);
                        assert_eq!(out[i], want, "SME2+NEON packed<{len}> count={count} i={i}");
                    }
                }
            }
        }
    }

    #[test]
    fn packed_direct_load_kernels_respect_guard_pages() {
        use crate::test::guard::Guarded;
        crate::initialize();
        let detected = Platform::detect();
        let own = Platform::own_core();
        let platforms: &[Platform] = if own == detected { &[detected] } else { &[detected, own] };
        for &platform in platforms {
            for len in [16usize, 32, 48, 64] {
                for count in [8usize, 10, 11, 16, 19, 21, 22, 24, 26, 27, 32, 43] {
                    for at_end in [false, true] {
                        let mut input = Guarded::new(count * len, at_end);
                        for (msg_idx, msg) in input.bytes().chunks_exact_mut(len).enumerate() {
                            msg[..4].copy_from_slice(&(msg_idx as u32).to_le_bytes());
                            for (j, b) in msg[4..].iter_mut().enumerate() {
                                *b = ((msg_idx.wrapping_mul(29) ^ j.wrapping_mul(13) ^ 0x71) & 0xff) as u8;
                            }
                        }
                        let mut out = Guarded::new(count * OUT_LEN, at_end);
                        let out_slice = out.bytes().as_chunks_mut::<OUT_LEN>().0;
                        crate::many::hash_many_on(input.bytes(), len, len, &crate::IV, 0, out_slice, platform);
                        for (i, (msg, got)) in input.bytes().chunks_exact(len).zip(out_slice.iter()).enumerate() {
                            assert_eq!(*got, crate::test::official::hash(Mode::Plain, msg), "len={len} count={count} at_end={at_end} i={i}");
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn packed_trunc16_respects_guard_pages_and_dispatches_direct_load_kernels() {
        use crate::test::guard::Guarded;
        crate::initialize();
        let detected = Platform::detect();
        let mut platforms = std::vec![detected];
        let own = Platform::own_core();
        if own != detected {
            platforms.push(own);
        }
        #[cfg(target_arch = "x86_64")]
        {
            if let Some(p) = Platform::avx2()
                && !platforms.contains(&p)
            {
                platforms.push(p);
            }
            if let Some(p) = Platform::sse41()
                && !platforms.contains(&p)
            {
                platforms.push(p);
            }
        }
        for &platform in &platforms {
            for len in [16usize, 32, 48, 64] {
                for count in [1usize, 2, 3, 7, 8, 9, 10, 11, 15, 16, 17, 18, 19, 22, 32, 33, 43, 64] {
                    for at_end in [false, true] {
                        let mut input = Guarded::new(count * len, at_end);
                        for (msg_idx, msg) in input.bytes().chunks_exact_mut(len).enumerate() {
                            msg[..4].copy_from_slice(&(msg_idx as u32).to_le_bytes());
                            for (j, b) in msg[4..].iter_mut().enumerate() {
                                *b = ((msg_idx.wrapping_mul(37) ^ j.wrapping_mul(17) ^ 0x43) & 0xff) as u8;
                            }
                        }
                        let mut out = Guarded::new(count * 16, at_end);
                        let out_slice = out.bytes().as_chunks_mut::<16>().0;
                        crate::many::hash_many_trunc16_on(input.bytes(), len, len, &crate::IV, 0, out_slice, platform);
                        for (i, (msg, got)) in input.bytes().chunks_exact(len).zip(out_slice.iter()).enumerate() {
                            assert_eq!(*got, crate::test::official::hash(Mode::Plain, msg)[..16], "trunc16 len={len} count={count} at_end={at_end} i={i}");
                        }
                    }
                }
            }
        }
    }

    #[test]
    #[should_panic(expected = "packed messages are 16, 32, 48, or 64 bytes")]
    fn hash_packed_groups_rejects_invalid_len() {
        crate::initialize();
        // Use 1 output (below every packed SIMD group width of 4/8/16) so even
        // if validation were stripped, no SIMD kernel would run on this fixture.
        let input = [0u8; 24];
        let mut out = [[0u8; OUT_LEN]; 1];
        let _ = hash_packed_groups(&input, 24, &crate::IV, 0, &mut out, Platform::detect());
    }

    #[test]
    #[should_panic(expected = "packed input length must equal len * outputs.len()")]
    fn hash_packed_groups_rejects_short_input() {
        crate::initialize();
        let input = [0u8; 15];
        let mut out = [[0u8; OUT_LEN]; 1];
        let _ = hash_packed_groups(&input, 16, &crate::IV, 0, &mut out, Platform::detect());
    }

    #[test]
    #[should_panic(expected = "packed input length must equal len * outputs.len()")]
    fn hash_packed_groups_rejects_excess_input() {
        crate::initialize();
        let input = [0u8; 17];
        let mut out = [[0u8; OUT_LEN]; 1];
        let _ = hash_packed_groups(&input, 16, &crate::IV, 0, &mut out, Platform::detect());
    }
}
