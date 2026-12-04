//! Direct-load SIMD kernels for [`crate::throughput::hash_pairs_16_trunc16`],
//! [`crate::throughput::hash_pairs_20_trunc20`], and their
//! [`crate::throughput::TreeHasher`] counterparts.
//!
//! Each output `out[i]` (`N` bytes, `N in {16, 20}`) is the truncated BLAKE3
//! digest of the `(16 + 2 * N)`-byte message:
//! `[prefix(12) || start_u.wrapping_add(i as u32).to_le_bytes()(4) || children[2*i](N) || children[2*i+1](N)]`,
//! read directly from `children` with zero intermediate packing buffer.

use crate::{CHUNK_END, CHUNK_START, CVWords, ROOT, platform::Platform};

#[cfg(target_arch = "aarch64")]
const NEON_PAIRS_PAD_MIN: usize = 8;
/// Minimum remainder for zero-copy in-place overlapping 11-lane NEON pairs tail
/// when `done > 0` (avoids double-copying and 1.5 KiB stack zeroing on `N = 18`).
#[cfg(target_arch = "aarch64")]
const NEON_PAIRS_OVERLAP_MIN: usize = 7;
/// Minimum pairs remainder padded into 8-lane AVX2 on x86-64 (`N = 1..=2`
/// stay serial for lone batches on AVX2 and `!wide` AVX-512).
#[cfg(target_arch = "x86_64")]
const X86_PAIRS_PAD_MIN: usize = 3;
/// Minimum pairs remainder padded into 16-lane AVX-512 on wide AVX-512 (Zen 5):
/// measured `-41.7%` faster at `N = 2` (`102.6 ns` padded vs `176.0 ns` serial).
#[cfg(target_arch = "x86_64")]
const X86_PAIRS_PAD_MIN_WIDE: usize = 2;
/// Minimum pairs remainder for zero-copy overlapping 8-lane AVX2 tail when
/// `done > 0` (avoids 2 serial calls on Zen 3 / non-wide AVX-512 for `rem = 2`).
#[cfg(target_arch = "x86_64")]
const X86_PAIRS_OVERLAP_MIN: usize = 2;

#[cfg(target_arch = "x86_64")]
type X86PairsKernel = unsafe extern "C" fn(*const u8, u64, *const u32, u64, *const u32, *mut u8);

#[cfg(target_arch = "x86_64")]
#[inline]
fn x86_pairs_kernels<const N: usize>() -> (X86PairsKernel, X86PairsKernel, X86PairsKernel) {
    match N {
        16 => (ffi_x86::blake3_servil_avx512_pairs16_x32_trunc16, ffi_x86::blake3_servil_avx512_pairs16_trunc16, ffi_x86::blake3_servil_avx2_pairs16_trunc16),
        20 => (ffi_x86::blake3_servil_avx512_pairs20_x32_trunc20, ffi_x86::blake3_servil_avx512_pairs20_trunc20, ffi_x86::blake3_servil_avx2_pairs20_trunc20),
        _ => unreachable!("pairs width N must be 16 or 20"),
    }
}

#[cfg(target_arch = "aarch64")]
#[inline]
fn sme2_pairs_kernel<const N: usize>() -> unsafe extern "C" fn(*const u8, *const u32, *const u32, u64, *mut u8, u64) -> u64 {
    match N {
        16 => ffi_sme2::blake3_servil_sme2_pairs16_trunc16,
        20 => ffi_sme2::blake3_servil_sme2_pairs20_trunc20,
        _ => unreachable!("pairs width N must be 16 or 20"),
    }
}

#[cfg(target_arch = "aarch64")]
#[inline]
fn neon_pairs_kernel<const N: usize>() -> unsafe extern "C" fn(*const u8, u64, *const u32, u64, *const u32, *mut u8) {
    match N {
        16 => ffi_neon::blake3_servil_neon_p11_pairs16_trunc16,
        20 => ffi_neon::blake3_servil_neon_p11_pairs20_trunc20,
        _ => unreachable!("pairs width N must be 16 or 20"),
    }
}

#[cfg(target_arch = "x86_64")]
#[inline(never)]
fn x86_pairs_tail<const N: usize, const W: usize>(
    kernel: X86PairsKernel,
    prefix_w: &[u32; 3],
    start_u: u32,
    children: &[[u8; N]],
    key: &CVWords,
    root_flags: u32,
    out: &mut [[u8; N]],
) {
    const { assert!(N == 16 || N == 20, "pairs width must be 16 or 20") };
    const { assert!(W == 8 || W == 16, "x86 pairs tail width is 8 or 16") };
    assert!((X86_PAIRS_PAD_MIN_WIDE..W).contains(&out.len()), "x86 pairs tail count must be in {X86_PAIRS_PAD_MIN_WIDE}..{W}");
    assert_eq!(children.len(), out.len() * 2, "x86 pairs tail children count mismatch");
    let mut pad_in = [[0u8; N]; 32];
    pad_in[..children.len()].copy_from_slice(children);
    let mut pad_out = [[0u8; N]; W];
    crate::ran_kernel(kernel as *const ());
    // Sound: caller verified AVX-512 (W == 16) or AVX2 (W == 8); `pad_in`
    // holds at least `2 * W` initialized `N`-byte items and `pad_out` holds
    // `W` writable `N`-byte slots matching `kernel`.
    unsafe {
        kernel(pad_in.as_ptr().cast(), 1, prefix_w.as_ptr(), start_and_flags_u64(start_u, root_flags), key.as_ptr(), pad_out.as_mut_ptr().cast());
    }
    out.copy_from_slice(&pad_out[..out.len()]);
}

#[inline]
fn wrapping_add_usize(start: u32, delta: usize) -> u32 {
    let bytes = delta.to_le_bytes();
    start.wrapping_add(u32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]))
}

#[inline]
#[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
fn prefix_words(prefix: &[u8; 12]) -> [u32; 3] {
    [
        u32::from_le_bytes([prefix[0], prefix[1], prefix[2], prefix[3]]),
        u32::from_le_bytes([prefix[4], prefix[5], prefix[6], prefix[7]]),
        u32::from_le_bytes([prefix[8], prefix[9], prefix[10], prefix[11]]),
    ]
}

#[inline]
#[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(dead_code))]
fn start_and_flags_u64(start_u: u32, root_flags: u32) -> u64 {
    u64::from(start_u) | (u64::from(root_flags) << 32)
}

#[cfg(target_arch = "aarch64")]
#[inline(never)]
fn neon_pairs_tail<const N: usize>(prefix_w: &[u32; 3], start_u: u32, children: &[[u8; N]], key: &CVWords, root_flags: u32, out: &mut [[u8; N]]) {
    const { assert!(N == 16 || N == 20, "pairs width must be 16 or 20") };
    assert!((NEON_PAIRS_PAD_MIN..11).contains(&out.len()), "NEON pairs tail count must be in {NEON_PAIRS_PAD_MIN}..11");
    assert_eq!(children.len(), out.len() * 2, "NEON pairs tail children count mismatch");
    let kernel = neon_pairs_kernel::<N>();
    let mut pad_in = [[0u8; N]; 22];
    pad_in[..children.len()].copy_from_slice(children);
    let mut pad_out = [[0u8; N]; 11];
    // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`; `pad_in`
    // holds 22 initialized `N`-byte items and `pad_out` holds 11 writable
    // `N`-byte slots matching `kernel`.
    unsafe {
        kernel(pad_in.as_ptr().cast(), 1, prefix_w.as_ptr(), start_and_flags_u64(start_u, root_flags), key.as_ptr(), pad_out.as_mut_ptr().cast());
    }
    crate::ran_kernel(kernel as *const ());
    out.copy_from_slice(&pad_out[..out.len()]);
}

/// Hash `out.len()` adjacent 16-byte child pairs on `platform` with prefix
/// `prefix` and wrapping u32 index `start_u + i`, writing 16-byte digests to
/// `out`. Requires `children.len() == 2 * out.len()`.
pub(crate) fn hash_pairs_16_trunc16_on(
    prefix: &[u8; 12],
    start_u: u32,
    children: &[[u8; 16]],
    key: &CVWords,
    flags: u8,
    out: &mut [[u8; 16]],
    platform: Platform,
) {
    hash_pairs_on::<16, 48>(prefix, start_u, children, key, flags, out, platform);
}

/// Hash `out.len()` adjacent 20-byte child pairs on `platform` with prefix
/// `prefix` and wrapping u32 index `start_u + i`, writing 20-byte digests to
/// `out`. Requires `children.len() == 2 * out.len()`.
pub(crate) fn hash_pairs_20_trunc20_on(
    prefix: &[u8; 12],
    start_u: u32,
    children: &[[u8; 20]],
    key: &CVWords,
    flags: u8,
    out: &mut [[u8; 20]],
    platform: Platform,
) {
    hash_pairs_on::<20, 56>(prefix, start_u, children, key, flags, out, platform);
}

fn hash_pairs_on<const N: usize, const MSG_LEN: usize>(
    prefix: &[u8; 12],
    start_u: u32,
    children: &[[u8; N]],
    key: &CVWords,
    flags: u8,
    out: &mut [[u8; N]],
    platform: Platform,
) {
    const { assert!((N == 16 && MSG_LEN == 48) || (N == 20 && MSG_LEN == 56), "pairs width must be (16, 48) or (20, 56)") };
    assert_eq!(children.len(), out.len().checked_mul(2).expect("pairs children count overflow"), "children.len() must equal 2 * out.len()",);
    if out.is_empty() {
        return;
    }
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(unused_variables))]
    let root_flags = u32::from(flags | CHUNK_START | CHUNK_END | ROOT);
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(unused_variables))]
    let prefix_w = prefix_words(prefix);
    #[cfg_attr(not(any(target_arch = "x86_64", target_arch = "aarch64")), allow(unused_mut))]
    let mut done = 0usize;

    #[cfg(target_arch = "aarch64")]
    let _turn = crate::platform::Sme2Turn::take(platform, out.len() >= 16);
    #[cfg(target_arch = "aarch64")]
    let platform = _turn.platform();

    #[cfg(target_arch = "aarch64")]
    if matches!(platform, Platform::SME2 { .. }) {
        let groups = out.len() / 16;
        if groups > 0 {
            let kernel = sme2_pairs_kernel::<N>();
            // Sound: `Platform::SME2` verified SME2 support and `_turn` holds
            // the SME2 turn; `children` holds at least `32 * groups` `N`-byte
            // items and `out` holds at least `16 * groups` `N`-byte slots. The
            // kernel verifies SVL == 16 via `rdsvl` before touching ZA/streaming
            // state and writes `out` only when returning 16.
            let svl = unsafe {
                kernel(
                    children.as_ptr().cast(),
                    prefix_w.as_ptr(),
                    key.as_ptr(),
                    start_and_flags_u64(start_u, root_flags),
                    out.as_mut_ptr().cast(),
                    groups as u64,
                )
            };
            if svl == 16 {
                crate::ran_kernel(kernel as *const ());
                done += groups * 16;
            }
        }
    }

    #[cfg(target_arch = "aarch64")]
    if matches!(platform, Platform::NEON { .. } | Platform::SME2 { .. }) {
        let kernel = neon_pairs_kernel::<N>();
        let rem = out.len() - done;
        let groups = rem / 11;
        if groups > 0 {
            let u = wrapping_add_usize(start_u, done);
            // Sound: AArch64 NEON is mandatory on `Platform::NEON`/`SME2`;
            // `children[2 * done..]` holds at least `22 * groups` `N`-byte
            // items and `out[done..]` holds at least `11 * groups` `N`-byte slots.
            unsafe {
                kernel(
                    children[2 * done..].as_ptr().cast(),
                    groups as u64,
                    prefix_w.as_ptr(),
                    start_and_flags_u64(u, root_flags),
                    key.as_ptr(),
                    out[done..].as_mut_ptr().cast(),
                );
            }
            crate::ran_kernel(kernel as *const ());
            done += groups * 11;
        }
        let rem = out.len() - done;
        let pad_min = if done > 0 { NEON_PAIRS_OVERLAP_MIN } else { NEON_PAIRS_PAD_MIN };
        if rem >= pad_min {
            if done > 0 {
                let tail_start = out.len() - 11;
                let u = wrapping_add_usize(start_u, tail_start);
                // Sound: `done > 0` and `rem >= 8` guarantee `out.len() >= 11`,
                // so `children[2 * tail_start..]` holds 22 `N`-byte items and
                // `out[tail_start..]` holds 11 writable `N`-byte slots.
                unsafe {
                    kernel(
                        children[2 * tail_start..].as_ptr().cast(),
                        1,
                        prefix_w.as_ptr(),
                        start_and_flags_u64(u, root_flags),
                        key.as_ptr(),
                        out[tail_start..].as_mut_ptr().cast(),
                    );
                }
                crate::ran_kernel(kernel as *const ());
            } else {
                neon_pairs_tail::<N>(&prefix_w, start_u, children, key, root_flags, out);
            }
            done += rem;
        }
    }

    #[cfg(target_arch = "x86_64")]
    {
        done += hash_pairs_x86::<N>(&prefix_w, start_u, children, key, root_flags, out, platform, crate::platform::wide_avx512());
    }

    let rem = out.len() - done;
    if rem == 0 {
        return;
    }
    #[cfg(target_arch = "aarch64")]
    let tail_platform = Platform::own_core();
    #[cfg(not(target_arch = "aarch64"))]
    let tail_platform = platform;
    #[cfg(target_arch = "x86_64")]
    let serial_limit = if matches!(platform, Platform::AVX512 { .. } | Platform::AVX2 { .. }) { 2 } else { 1 };
    #[cfg(not(target_arch = "x86_64"))]
    let serial_limit = 1usize;
    if rem <= serial_limit {
        for idx in done..out.len() {
            let mut msg = [0u8; MSG_LEN];
            msg[..12].copy_from_slice(prefix);
            msg[12..16].copy_from_slice(&wrapping_add_usize(start_u, idx).to_le_bytes());
            msg[16..16 + N].copy_from_slice(&children[2 * idx]);
            msg[16 + N..MSG_LEN].copy_from_slice(&children[2 * idx + 1]);
            #[cfg(target_arch = "x86_64")]
            let h = {
                const {
                    assert!(MSG_LEN <= crate::BLOCK_LEN, "pairs message must fit in one block");
                }
                crate::hash_one_block_root_x86(&msg, key, flags, tail_platform)
            };
            #[cfg(not(target_arch = "x86_64"))]
            let h = crate::hash_serial_on(&msg, key, flags, tail_platform);
            out[idx].copy_from_slice(&h.as_bytes()[..N]);
        }
        return;
    }
    let mut tail_buf = [[0u8; MSG_LEN]; 16];
    let mut off = done;
    while off < out.len() {
        let chunk = (out.len() - off).min(16);
        for j in 0..chunk {
            let idx = off + j;
            let dst = &mut tail_buf[j];
            dst[..12].copy_from_slice(prefix);
            dst[12..16].copy_from_slice(&wrapping_add_usize(start_u, idx).to_le_bytes());
            dst[16..16 + N].copy_from_slice(&children[2 * idx]);
            dst[16 + N..MSG_LEN].copy_from_slice(&children[2 * idx + 1]);
        }
        crate::many::hash_many_trunc_on::<N>(tail_buf[..chunk].as_flattened(), MSG_LEN, MSG_LEN, key, flags, &mut out[off..off + chunk], tail_platform);
        off += chunk;
    }
}

#[cfg(target_arch = "x86_64")]
#[inline]
#[allow(clippy::too_many_arguments)]
fn hash_pairs_x86<const N: usize>(
    prefix_w: &[u32; 3],
    start_u: u32,
    children: &[[u8; N]],
    key: &CVWords,
    root_flags: u32,
    out: &mut [[u8; N]],
    platform: Platform,
    wide: bool,
) -> usize {
    let (k512_x32, k512, k2) = x86_pairs_kernels::<N>();
    let mut done = 0usize;

    if matches!(platform, Platform::AVX512 { .. }) {
        let groups32 = out.len() / 32;
        if groups32 > 0 {
            crate::ran_kernel(k512_x32 as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `children` holds
            // at least `64 * groups32` `N`-byte items and `out` holds at least
            // `32 * groups32` `N`-byte slots matching `k512_x32`.
            unsafe {
                k512_x32(
                    children.as_ptr().cast(),
                    groups32 as u64,
                    prefix_w.as_ptr(),
                    start_and_flags_u64(start_u, root_flags),
                    key.as_ptr(),
                    out.as_mut_ptr().cast(),
                );
            }
            done += groups32 * 32;
        }
        let rem = out.len() - done;
        // When `done > 0` (`out.len() >= 32`), the 32-lane pairs kernel is
        // already hot in L1I, so an overlapping `x32` tail finishes `rem >= 17`
        // with zero extra code footprint. For `17..=31` (`done == 0`), stay on
        // the already-hot 16-lane kernel + fast tail so small verify workloads
        // never evict L1I with a cold 11.5 KiB `x32` kernel.
        if wide && done > 0 && rem >= 17 {
            let tail_start = out.len() - 32;
            let u = wrapping_add_usize(start_u, tail_start);
            crate::ran_kernel(k512_x32 as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; top-of-function
            // asserted `children.len() == out.len() * 2` and `done > 0`
            // guarantees `out.len() >= 32`, so `children[2 * tail_start..]`
            // holds `64` readable `N`-byte items and `out[tail_start..]` holds
            // `32` writable `N`-byte slots. Recomputing overlapping trailing
            // pairs writes identical deterministic digests in place.
            unsafe {
                k512_x32(
                    children[2 * tail_start..].as_ptr().cast(),
                    1,
                    prefix_w.as_ptr(),
                    start_and_flags_u64(u, root_flags),
                    key.as_ptr(),
                    out[tail_start..].as_mut_ptr().cast(),
                );
            }
            done += rem;
        }
        let rem = out.len() - done;
        let groups16 = rem / 16;
        if groups16 > 0 {
            let u = wrapping_add_usize(start_u, done);
            crate::ran_kernel(k512 as *const ());
            // Sound: `Platform::AVX512` verified AVX-512F+VL; `children[2 * done..]`
            // holds at least `32 * groups16` `N`-byte items and `out[done..]` holds
            // at least `16 * groups16` `N`-byte slots matching `k512`.
            unsafe {
                k512(
                    children[2 * done..].as_ptr().cast(),
                    groups16 as u64,
                    prefix_w.as_ptr(),
                    start_and_flags_u64(u, root_flags),
                    key.as_ptr(),
                    out[done..].as_mut_ptr().cast(),
                );
            }
            done += groups16 * 16;
        }
        let rem = out.len() - done;
        if (wide && rem >= X86_PAIRS_PAD_MIN_WIDE) || rem >= 9 {
            if done > 0 {
                let tail_start = out.len() - 16;
                let u = wrapping_add_usize(start_u, tail_start);
                crate::ran_kernel(k512 as *const ());
                // Sound: `done > 0` guarantees `out.len() >= 16`; recomputing
                // overlapping trailing pairs writes identical bytes in place.
                unsafe {
                    k512(
                        children[2 * tail_start..].as_ptr().cast(),
                        1,
                        prefix_w.as_ptr(),
                        start_and_flags_u64(u, root_flags),
                        key.as_ptr(),
                        out[tail_start..].as_mut_ptr().cast(),
                    );
                }
            } else {
                x86_pairs_tail::<N, 16>(k512, prefix_w, start_u, children, key, root_flags, out);
            }
            done += rem;
        }
    }

    if matches!(platform, Platform::AVX2 { .. } | Platform::AVX512 { .. }) {
        let rem = out.len() - done;
        let groups8 = rem / 8;
        if groups8 > 0 {
            let u = wrapping_add_usize(start_u, done);
            crate::ran_kernel(k2 as *const ());
            // Sound: `Platform::AVX2`/`AVX512` guarantees AVX2; `children[2 * done..]`
            // holds at least `16 * groups8` `N`-byte items and `out[done..]` holds
            // at least `8 * groups8` `N`-byte slots matching `k2`.
            unsafe {
                k2(
                    children[2 * done..].as_ptr().cast(),
                    groups8 as u64,
                    prefix_w.as_ptr(),
                    start_and_flags_u64(u, root_flags),
                    key.as_ptr(),
                    out[done..].as_mut_ptr().cast(),
                );
            }
            done += groups8 * 8;
        }
        let rem = out.len() - done;
        let min_pad = if done > 0 { X86_PAIRS_OVERLAP_MIN } else { X86_PAIRS_PAD_MIN };
        if rem >= min_pad {
            if done > 0 {
                let tail_start = out.len() - 8;
                let u = wrapping_add_usize(start_u, tail_start);
                crate::ran_kernel(k2 as *const ());
                // Sound: `done > 0` guarantees `out.len() >= 8`; recomputing
                // overlapping trailing pairs writes identical bytes in place.
                unsafe {
                    k2(
                        children[2 * tail_start..].as_ptr().cast(),
                        1,
                        prefix_w.as_ptr(),
                        start_and_flags_u64(u, root_flags),
                        key.as_ptr(),
                        out[tail_start..].as_mut_ptr().cast(),
                    );
                }
            } else {
                x86_pairs_tail::<N, 8>(k2, prefix_w, start_u, children, key, root_flags, out);
            }
            done += rem;
        }
    }

    done
}

#[cfg(target_arch = "x86_64")]
mod ffi_x86 {
    unsafe extern "C" {
        pub(super) fn blake3_servil_avx512_pairs16_x32_trunc16(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub(super) fn blake3_servil_avx512_pairs16_trunc16(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub(super) fn blake3_servil_avx2_pairs16_trunc16(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub(super) fn blake3_servil_avx512_pairs20_x32_trunc20(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub(super) fn blake3_servil_avx512_pairs20_trunc20(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub(super) fn blake3_servil_avx2_pairs20_trunc20(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
    }
}

#[cfg(all(test, target_arch = "aarch64"))]
pub(crate) unsafe fn call_sme2_pairs(children: *const u8, prefix: *const u32, key: *const u32, start_and_flags: u64, out: *mut u8, groups: u64) -> u64 {
    unsafe { ffi_sme2::blake3_servil_sme2_pairs16_trunc16(children, prefix, key, start_and_flags, out, groups) }
}

#[cfg(all(test, target_arch = "aarch64"))]
pub(crate) unsafe fn call_sme2_pairs20(children: *const u8, prefix: *const u32, key: *const u32, start_and_flags: u64, out: *mut u8, groups: u64) -> u64 {
    unsafe { ffi_sme2::blake3_servil_sme2_pairs20_trunc20(children, prefix, key, start_and_flags, out, groups) }
}

#[cfg(target_arch = "aarch64")]
mod ffi_sme2 {
    unsafe extern "C" {
        pub(super) fn blake3_servil_sme2_pairs16_trunc16(
            children: *const u8,
            prefix: *const u32,
            key: *const u32,
            start_and_flags: u64,
            out: *mut u8,
            groups: u64,
        ) -> u64;
        pub(super) fn blake3_servil_sme2_pairs20_trunc20(
            children: *const u8,
            prefix: *const u32,
            key: *const u32,
            start_and_flags: u64,
            out: *mut u8,
            groups: u64,
        ) -> u64;
    }
}

#[cfg(target_arch = "aarch64")]
mod ffi_neon {
    unsafe extern "C" {
        pub(super) fn blake3_servil_neon_p11_pairs16_trunc16(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
        pub(super) fn blake3_servil_neon_p11_pairs20_trunc20(
            children: *const u8,
            groups: u64,
            prefix: *const u32,
            start_and_flags: u64,
            key: *const u32,
            out: *mut u8,
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Mode;

    fn official_pair<const N: usize, const MSG_LEN: usize>(mode: Mode, prefix: &[u8; 12], u: u32, left: &[u8; N], right: &[u8; N]) -> [u8; N] {
        let mut msg = [0u8; MSG_LEN];
        msg[..12].copy_from_slice(prefix);
        msg[12..16].copy_from_slice(&u.to_le_bytes());
        msg[16..16 + N].copy_from_slice(left);
        msg[16 + N..MSG_LEN].copy_from_slice(right);
        let full = crate::test::official::hash(mode, &msg);
        let mut out = [0u8; N];
        out.copy_from_slice(&full[..N]);
        out
    }

    fn check_guard_pages<const N: usize, const MSG_LEN: usize>() {
        use crate::test::guard::Guarded;
        crate::initialize();
        let prefix = *b"BLINCS-tree!";
        let detected = Platform::detect();
        let mut platforms = std::vec![detected];
        let own = Platform::own_core();
        if own != detected {
            platforms.push(own);
        }
        #[cfg(target_arch = "x86_64")]
        {
            if let Some(p) = Platform::avx2()
                && p != detected
            {
                platforms.push(p);
            }
            if let Some(p) = Platform::sse41()
                && p != detected
            {
                platforms.push(p);
            }
        }

        for &platform in &platforms {
            for start_u in [0u32, u32::MAX - 5] {
                for pairs in [1usize, 2, 7, 8, 9, 10, 11, 15, 16, 17, 18, 22, 24, 29, 31, 32, 33, 43, 64] {
                    for at_end in [false, true] {
                        let mut children = Guarded::new(pairs * 2 * N, at_end);
                        for (idx, item) in children.bytes().chunks_exact_mut(N).enumerate() {
                            for (j, b) in item.iter_mut().enumerate() {
                                *b = ((idx.wrapping_mul(31) ^ j.wrapping_mul(19) ^ 0x6d) & 0xff) as u8;
                            }
                        }
                        let mut out = Guarded::new(pairs * N, at_end);
                        let child_slice = children.bytes().as_chunks::<N>().0;
                        let out_slice = out.bytes().as_chunks_mut::<N>().0;
                        hash_pairs_on::<N, MSG_LEN>(&prefix, start_u, child_slice, &crate::IV, 0, out_slice, platform);
                        for i in 0..pairs {
                            let want =
                                official_pair::<N, MSG_LEN>(Mode::Plain, &prefix, start_u.wrapping_add(i as u32), &child_slice[2 * i], &child_slice[2 * i + 1]);
                            assert_eq!(out_slice[i], want, "N={N} pairs={pairs} start_u={start_u} at_end={at_end} i={i}");
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn pairs_direct_load_kernels_respect_guard_pages_across_tiers() {
        check_guard_pages::<16, 48>();
        check_guard_pages::<20, 56>();
    }

    #[test]
    fn pairs_whole_groups_take_direct_load_kernels() {
        crate::initialize();
        let prefix = *b"dispatch-chk";
        let platform = Platform::detect();
        let (group_len, entry16, entry20): (usize, usize, usize) = match platform {
            #[cfg(target_arch = "aarch64")]
            Platform::SME2 { .. } => {
                (16, ffi_sme2::blake3_servil_sme2_pairs16_trunc16 as *const () as usize, ffi_sme2::blake3_servil_sme2_pairs20_trunc20 as *const () as usize)
            }
            #[cfg(target_arch = "aarch64")]
            Platform::NEON { .. } => (
                11,
                ffi_neon::blake3_servil_neon_p11_pairs16_trunc16 as *const () as usize,
                ffi_neon::blake3_servil_neon_p11_pairs20_trunc20 as *const () as usize,
            ),
            #[cfg(target_arch = "x86_64")]
            Platform::AVX512 { .. } => (
                32,
                ffi_x86::blake3_servil_avx512_pairs16_x32_trunc16 as *const () as usize,
                ffi_x86::blake3_servil_avx512_pairs20_x32_trunc20 as *const () as usize,
            ),
            #[cfg(target_arch = "x86_64")]
            Platform::AVX2 { .. } => {
                (8, ffi_x86::blake3_servil_avx2_pairs16_trunc16 as *const () as usize, ffi_x86::blake3_servil_avx2_pairs20_trunc20 as *const () as usize)
            }
            #[cfg(target_arch = "x86_64")]
            Platform::SSE41 { .. } => return,
            #[cfg(target_arch = "riscv64")]
            Platform::RISCV { .. } => return,
            #[cfg(target_arch = "arm")]
            Platform::CortexM { .. } => return,
        };
        let children16 = std::vec![[0x3cu8; 16]; 2 * group_len];
        let mut out16 = std::vec![[0u8; 16]; group_len];
        crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
        hash_pairs_16_trunc16_on(&prefix, 17, &children16, &crate::IV, 0, &mut out16, platform);
        let ran16 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());

        let children20 = std::vec![[0x5au8; 20]; 2 * group_len];
        let mut out20 = std::vec![[0u8; 20]; group_len];
        crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
        hash_pairs_20_trunc20_on(&prefix, 17, &children20, &crate::IV, 0, &mut out20, platform);
        let ran20 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());

        #[cfg(target_arch = "aarch64")]
        if matches!(platform, Platform::SME2 { .. }) {
            let neon16 = ffi_neon::blake3_servil_neon_p11_pairs16_trunc16 as *const () as usize;
            let neon20 = ffi_neon::blake3_servil_neon_p11_pairs20_trunc20 as *const () as usize;
            assert!(ran16.contains(&entry16) || ran16.contains(&neon16));
            assert!(ran20.contains(&entry20) || ran20.contains(&neon20));
            let tree = crate::throughput::TreeHasher::new(Mode::Plain).on_this_core();
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            tree.hash_pairs_16_trunc16(&prefix, 17, &children16, &mut out16);
            let on_core16 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
            assert!(on_core16.contains(&neon16) && !on_core16.contains(&entry16));
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            tree.hash_pairs_20_trunc20(&prefix, 17, &children20, &mut out20);
            let on_core20 = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
            assert!(on_core20.contains(&neon20) && !on_core20.contains(&entry20));
            return;
        }
        assert!(ran16.contains(&entry16), "pairs16 group={group_len} did not dispatch to expected kernel");
        assert!(ran20.contains(&entry20), "pairs20 group={group_len} did not dispatch to expected kernel");
    }

    #[cfg(target_arch = "x86_64")]
    fn check_x86_small_batch<const N: usize, const MSG_LEN: usize>() {
        crate::initialize();
        let prefix = *b"x86-pairsNN!";
        let prefix_w = prefix_words(&prefix);
        let (k512_x32, k512, k2) = x86_pairs_kernels::<N>();
        let p2 = k2 as *const () as usize;
        let p512 = k512 as *const () as usize;
        let p512_x32 = k512_x32 as *const () as usize;
        let key_bytes = [0x6bu8; 32];
        let counts = 1usize..=64;

        let mut cases: std::vec::Vec<(Platform, bool)> = std::vec::Vec::new();
        if let Some(p) = Platform::avx512() {
            cases.push((p, false));
            cases.push((p, true));
        }
        if let Some(p) = Platform::avx2() {
            cases.push((p, false));
        }
        if let Some(p) = Platform::sse41() {
            cases.push((p, false));
        }

        for &(platform, wide) in &cases {
            for mode in [Mode::Plain, Mode::Keyed(&key_bytes), Mode::DeriveKey("pairs-tail-ctx")] {
                let (key, flags) = mode.key_and_flags();
                let rflags = u32::from(flags) | u32::from(crate::CHUNK_START | crate::CHUNK_END | crate::ROOT);
                for start_u in [0u32, u32::MAX - 5] {
                    for pairs in counts.clone() {
                        let children: std::vec::Vec<[u8; N]> =
                            (0..2 * pairs).map(|idx| core::array::from_fn(|j| ((idx.wrapping_mul(43) ^ j.wrapping_mul(23) ^ 0x51) & 0xff) as u8)).collect();
                        let mut out = std::vec![[0u8; N]; pairs];
                        crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                        let done = hash_pairs_x86::<N>(&prefix_w, start_u, &children, &key, rflags, &mut out, platform, wide);
                        let ran = crate::RAN_ENTRIES.with(|r| r.borrow().clone());
                        match platform {
                            Platform::AVX512 { .. } => {
                                let rem32 = pairs % 32;
                                let wide_x32_tail = wide && pairs >= 32 && rem32 >= 17;
                                let rem16 = if wide_x32_tail { 0 } else { pairs % 16 };
                                let want_done = if wide_x32_tail {
                                    pairs
                                } else if rem16 >= X86_PAIRS_PAD_MIN
                                    || (wide && rem16 >= X86_PAIRS_PAD_MIN_WIDE)
                                    || (!wide && pairs >= 16 && rem16 >= X86_PAIRS_OVERLAP_MIN)
                                {
                                    pairs
                                } else {
                                    pairs - rem16
                                };
                                assert_eq!(done, want_done, "N={N} AVX512 wide={wide} pairs={pairs}");
                                let want_x32 = pairs >= 32;
                                let want_p512 = !wide_x32_tail && ((rem32 >= 16) || (wide && rem16 >= X86_PAIRS_PAD_MIN_WIDE) || (!wide && rem16 >= 9));
                                let want_p2 =
                                    !wide && !wide_x32_tail && ((X86_PAIRS_PAD_MIN..=8).contains(&rem16) || (pairs >= 16 && rem16 == X86_PAIRS_OVERLAP_MIN));
                                assert_eq!(ran.contains(&p512_x32), want_x32, "N={N} AVX512 wide={wide} pairs={pairs} x32");
                                assert_eq!(ran.contains(&p512), want_p512, "N={N} AVX512 wide={wide} pairs={pairs} p512");
                                assert_eq!(ran.contains(&p2), want_p2, "N={N} AVX512 wide={wide} pairs={pairs} p2");
                            }
                            Platform::AVX2 { .. } => {
                                let rem = pairs % 8;
                                let min_pad = if pairs >= 8 { X86_PAIRS_OVERLAP_MIN } else { X86_PAIRS_PAD_MIN };
                                let want_done = if rem < min_pad { pairs - rem } else { pairs };
                                assert_eq!(done, want_done, "N={N} AVX2 pairs={pairs}");
                                assert_eq!(ran.contains(&p2), pairs >= X86_PAIRS_PAD_MIN, "N={N} AVX2 pairs={pairs} p2");
                                assert!(!ran.contains(&p512));
                            }
                            Platform::SSE41 { .. } => {
                                assert_eq!(done, 0);
                                assert!(ran.is_empty());
                            }
                        }
                        for i in 0..done {
                            let want = official_pair::<N, MSG_LEN>(mode, &prefix, start_u.wrapping_add(i as u32), &children[2 * i], &children[2 * i + 1]);
                            assert_eq!(out[i], want, "N={N} wide={wide} pairs={pairs} start_u={start_u} lane={i}");
                        }
                        out.fill([0u8; N]);
                        hash_pairs_on::<N, MSG_LEN>(&prefix, start_u, &children, &key, flags, &mut out, platform);
                        for i in 0..pairs {
                            let want = official_pair::<N, MSG_LEN>(mode, &prefix, start_u.wrapping_add(i as u32), &children[2 * i], &children[2 * i + 1]);
                            assert_eq!(out[i], want, "N={N} e2e pairs={pairs} start_u={start_u} lane={i}");
                        }
                    }
                }
            }
        }
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn pairs_x86_small_batch_and_overlapping_tails_dispatch_and_wrap() {
        check_x86_small_batch::<16, 48>();
        check_x86_small_batch::<20, 56>();
    }
}
