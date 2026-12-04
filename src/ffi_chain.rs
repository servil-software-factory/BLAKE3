//! Fused multi-step 32-byte hash-chain SIMD kernels for
//! [`crate::throughput::TreeHasher::hash_chains_32_trunc16`] and
//! [`crate::throughput::TreeHasher::hash_chains_varlen_32_trunc16`] across
//! AArch64 18-lane (16 SME2 + 2 integer) hybrid, AArch64 NEON 8+3 (11 lanes),
//! x86-64 AVX-512 (16 lanes), and x86-64 AVX2 (8 lanes) (#584).
//!
//! Each 32-byte input slot holds `[prefix12 || start_step_u32_le || state16]`.
//! Each step `s in 0..steps` advances `state` inside one kernel call (kept in
//! registers on AVX-512 and SME2 vector lanes, or L1 stack slots on AVX2, NEON,
//! and scalar lanes) without returning to caller buffers or repeating
//! `smstart`/`smstop` or zero-word (`8..15`) message additions:
//!
//! ```text
//! state_{s+1} = H_mode(prefix12 || (start_step.wrapping_add(s)) || state_s)[..16]
//! ```
//!
//! All dispatch, padding, and longest-processing-time (LPT) lane-refilling
//! decisions depend solely on `init.len()`, `steps`, `Mode` discriminant, and
//! `Platform` — never on key bytes or chain values.
//!
//! Stack hygiene boundary: like the other low-level hashing helpers in this
//! crate, these kernels do not zeroize caller or callee stack frames after
//! return. Callers handling secret chain material on shared-stack systems must
//! scrub or isolate stack memory at the boundary they control.

use crate::{BLOCK_LEN, CHUNK_END, CHUNK_START, CVWords, ROOT, platform::Platform};

#[cfg(target_arch = "aarch64")]
#[path = "ffi_chain_aarch64.rs"]
mod arch;
#[cfg(target_arch = "x86_64")]
#[path = "ffi_chain_x86.rs"]
mod arch;

#[cfg(all(test, target_arch = "aarch64"))]
pub(crate) use arch::{call_sme2_chain, call_sme2_chain_varlen, call_sme2_chain36, call_sme2_chain36_varlen, entries_neon, entries_sme2};
#[cfg(all(test, target_arch = "x86_64"))]
pub(crate) use arch::{entries_avx2, entries_avx512};

/// Width of each 32-byte chain input `[prefix12 || step_u32_le || state16]`.
#[cfg(test)]
const CHAIN_IN_LEN: usize = 32;
/// Width of each 16-byte truncated chain state / digest.
#[cfg(test)]
const CHAIN_OUT_LEN: usize = 16;
/// Maximum nonzero chains scheduled in one fixed-stack variable-length wave.
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub(super) const STACK_QUEUE_CAP: usize = 128;

const ROOT_BLOCK_FLAGS: u8 = CHUNK_START + CHUNK_END + ROOT;

#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
#[inline]
fn root_flags_u32(flags: u8) -> u32 {
    u32::from(flags + ROOT_BLOCK_FLAGS)
}

/// Pad `1..N` remaining `IN`-byte chain inputs into a stack-allocated `N`-lane
/// slot array, invoke a single-group `N`-lane SIMD kernel via `call_one`, and
/// copy out `out.len()` `OUT`-byte digests.
#[inline(never)]
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub(super) fn hash_chain_padded<const N: usize, const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    out: &mut [[u8; OUT]],
    call_one: impl FnOnce(*const u8, *mut u8),
) {
    assert!((1..N).contains(&init.len()), "padded chain count must be in 1..{N}");
    assert_eq!(init.len(), out.len());
    let mut pad_in = [[0u8; IN]; N];
    pad_in[..init.len()].copy_from_slice(init);
    let mut pad_out = [[0u8; OUT]; N];
    call_one(pad_in.as_ptr().cast(), pad_out.as_mut_ptr().cast());
    out.copy_from_slice(&pad_out[..out.len()]);
}

#[inline]
fn hash_chain_serial_one<const IN: usize, const OUT: usize>(init: &[u8; IN], steps: u32, key: &CVWords, flags: u8, platform: Platform) -> [u8; OUT] {
    const {
        assert!((IN == 32 && OUT == 16) || (IN == 36 && OUT == 20));
    }
    let Some(nz_steps) = core::num::NonZeroU32::new(steps) else {
        let mut out = [0u8; OUT];
        out.copy_from_slice(&init[16..IN]);
        return out;
    };
    let root_flags = flags + ROOT_BLOCK_FLAGS;
    #[cfg(target_arch = "arm")]
    if matches!(platform, Platform::CortexM) {
        return crate::cortex_m::hash_chain_one::<IN, OUT>(init, nz_steps, key, root_flags);
    }
    let mut block = [0u8; BLOCK_LEN];
    block[..IN].copy_from_slice(init);
    let mut step = u32::from_le_bytes([init[12], init[13], init[14], init[15]]);
    let block_len = u8::try_from(IN).expect("chain input length fits in u8");
    for _ in 0..nz_steps.get() {
        block[12..16].copy_from_slice(&step.to_le_bytes());
        let mut cv = *key;
        platform.compress_in_place(&mut cv, &block, block_len, 0, root_flags);
        let bytes = crate::hasher::le_bytes(&cv);
        block[16..IN].copy_from_slice(&bytes[..OUT]);
        step = step.wrapping_add(1);
    }
    let mut out = [0u8; OUT];
    out.copy_from_slice(&block[16..IN]);
    out
}

#[cfg(not(target_arch = "aarch64"))]
#[inline(always)]
fn hash_chains_varlen_serial<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    key: &CVWords,
    flags: u8,
    out: &mut [[u8; OUT]],
    platform: Platform,
) {
    for ((src, &st), dst) in init.iter().zip(steps.iter()).zip(out.iter_mut()) {
        *dst = hash_chain_serial_one(src, st, key, flags, platform);
    }
}

fn hash_chains_on<const IN: usize, const OUT: usize>(init: &[[u8; IN]], steps: u32, key: &CVWords, flags: u8, out: &mut [[u8; OUT]], platform: Platform) {
    const {
        assert!((IN == 32 && OUT == 16) || (IN == 36 && OUT == 20));
    }
    assert_eq!(init.len(), out.len(), "one {OUT}-byte output per chain");
    if init.is_empty() {
        return;
    }
    if steps == 0 {
        for (src, dst) in init.iter().zip(out.iter_mut()) {
            dst.copy_from_slice(&src[16..IN]);
        }
        return;
    }

    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    let done = arch::hash_chain_groups::<IN, OUT>(init, steps, key, root_flags_u32(flags), out, platform);
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    let done = 0;

    for (src, dst) in init[done..].iter().zip(out[done..].iter_mut()) {
        *dst = hash_chain_serial_one(src, steps, key, flags, platform);
    }
}

/// Evaluate `init.len()` fixed-step 32-byte hash chains on `platform`, writing
/// each chain's final 16-byte state to `out`.
pub(crate) fn hash_chains_32_trunc16_on(init: &[[u8; 32]], steps: u32, key: &CVWords, flags: u8, out: &mut [[u8; 16]], platform: Platform) {
    hash_chains_on::<32, 16>(init, steps, key, flags, out, platform);
}

/// Evaluate `init.len()` fixed-step 36-byte hash chains on `platform`, writing
/// each chain's final 20-byte state to `out`.
pub(crate) fn hash_chains_36_trunc20_on(init: &[[u8; 36]], steps: u32, key: &CVWords, flags: u8, out: &mut [[u8; 20]], platform: Platform) {
    hash_chains_on::<36, 20>(init, steps, key, flags, out, platform);
}

fn hash_chains_varlen_on<const IN: usize, const OUT: usize>(
    init: &[[u8; IN]],
    steps: &[u32],
    key: &CVWords,
    flags: u8,
    out: &mut [[u8; OUT]],
    platform: Platform,
) {
    const {
        assert!((IN == 32 && OUT == 16) || (IN == 36 && OUT == 20));
    }
    assert_eq!(init.len(), steps.len(), "one step count per chain");
    assert_eq!(init.len(), out.len(), "one {OUT}-byte output per chain");
    if init.is_empty() {
        return;
    }

    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    {
        hash_chains_varlen_serial(init, steps, key, flags, out, platform);
    }

    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    {
        #[cfg(target_arch = "x86_64")]
        if matches!(platform, Platform::SSE41 { .. }) {
            hash_chains_varlen_serial(init, steps, key, flags, out, platform);
            return;
        }

        let rflags = root_flags_u32(flags);
        // Sound: the assertions at entry guarantee `init.len() == steps.len() == out.len()`.
        if unsafe { arch::try_hash_chains_varlen_slice::<IN, OUT>(init, steps, key, rflags, out, platform) } {
            return;
        }

        const COUNT_MAX: usize = 64;
        let mut stack_order = [0usize; STACK_QUEUE_CAP];
        let mut wave_start = 0usize;
        let mut wave_len = 0usize;
        let mut wave_work = 0u64;
        let mut wave_max = 0u32;
        let mut counts = [0u8; COUNT_MAX + 1];

        let run_wave = |order: &[usize], total_work: u64, out: &mut [[u8; OUT]]| {
            // Sound: `init.len() == steps.len() == out.len()` was asserted at entry,
            // and `flush_wave` populates `order` with distinct indices `< init.len()`
            // whose `steps[idx] > 0`.
            if unsafe { arch::try_hash_chains_varlen_wave::<IN, OUT>(init, steps, order, total_work, key, rflags, out, platform) } {
                return;
            }
            for &idx in order {
                out[idx] = hash_chain_serial_one(&init[idx], steps[idx], key, flags, platform);
            }
        };

        let flush_wave = |wave_end: usize,
                          wave_start: &mut usize,
                          wave_len: &mut usize,
                          wave_work: &mut u64,
                          wave_max: &mut u32,
                          counts: &mut [u8; COUNT_MAX + 1],
                          stack_order: &mut [usize; STACK_QUEUE_CAP],
                          out: &mut [[u8; OUT]]| {
            let n = *wave_len;
            if *wave_max as usize <= COUNT_MAX {
                let mut pos = 0u8;
                let mut s = *wave_max as usize;
                while s >= 1 {
                    let c = counts[s];
                    counts[s] = pos;
                    pos += c;
                    s -= 1;
                }
                for (idx, &st) in steps[*wave_start..wave_end].iter().enumerate() {
                    if st != 0 {
                        let b = st as usize;
                        let dst = usize::from(counts[b]);
                        counts[b] += 1;
                        stack_order[dst] = *wave_start + idx;
                    }
                }
            } else {
                let mut pos = 0usize;
                for (idx, &st) in steps[*wave_start..wave_end].iter().enumerate() {
                    if st != 0 {
                        stack_order[pos] = *wave_start + idx;
                        pos += 1;
                    }
                }
                stack_order[..n].sort_unstable_by(|&a, &b| steps[b].cmp(&steps[a]));
            }
            run_wave(&stack_order[..n], *wave_work, out);
            counts[..=(*wave_max as usize).min(COUNT_MAX)].fill(0);
            *wave_start = wave_end;
            *wave_len = 0;
            *wave_work = 0;
            *wave_max = 0;
        };

        for (i, &st) in steps.iter().enumerate() {
            if st == 0 {
                out[i].copy_from_slice(&init[i][16..IN]);
            } else {
                if wave_len == 0 {
                    wave_start = i;
                }
                wave_len += 1;
                wave_work = wave_work.saturating_add(u64::from(st));
                if st > wave_max {
                    wave_max = st;
                }
                if (st as usize) <= COUNT_MAX {
                    counts[st as usize] += 1;
                }
                if wave_len == STACK_QUEUE_CAP {
                    flush_wave(i + 1, &mut wave_start, &mut wave_len, &mut wave_work, &mut wave_max, &mut counts, &mut stack_order, out);
                }
            }
        }
        if wave_len > 0 {
            flush_wave(steps.len(), &mut wave_start, &mut wave_len, &mut wave_work, &mut wave_max, &mut counts, &mut stack_order, out);
        }
    }
}

/// Evaluate `init.len()` variable-step 32-byte hash chains on `platform`.
pub(crate) fn hash_chains_varlen_32_trunc16_on(init: &[[u8; 32]], steps: &[u32], key: &CVWords, flags: u8, out: &mut [[u8; 16]], platform: Platform) {
    hash_chains_varlen_on::<32, 16>(init, steps, key, flags, out, platform);
}

/// Evaluate `init.len()` variable-step 36-byte hash chains on `platform`.
pub(crate) fn hash_chains_varlen_36_trunc20_on(init: &[[u8; 36]], steps: &[u32], key: &CVWords, flags: u8, out: &mut [[u8; 20]], platform: Platform) {
    hash_chains_varlen_on::<36, 20>(init, steps, key, flags, out, platform);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Mode;
    use crate::throughput::{TreeHasher, hash_chains_32_trunc16, hash_chains_36_trunc20, hash_chains_varlen_32_trunc16, hash_chains_varlen_36_trunc20};

    fn official_chain_n<const IN: usize, const OUT: usize>(mode: Mode, init: &[u8; IN], steps: u32) -> [u8; OUT] {
        let mut buf = *init;
        let mut step = u32::from_le_bytes([buf[12], buf[13], buf[14], buf[15]]);
        for _ in 0..steps {
            buf[12..16].copy_from_slice(&step.to_le_bytes());
            let h = crate::test::official::hash(mode, &buf);
            buf[16..IN].copy_from_slice(&h[..OUT]);
            step = step.wrapping_add(1);
        }
        buf[16..IN].try_into().unwrap()
    }

    fn make_init_n<const IN: usize>(count: usize) -> std::vec::Vec<[u8; IN]> {
        (0..count)
            .map(|i| {
                let mut slot = [0u8; IN];
                slot[..4].copy_from_slice(&(i as u32).to_le_bytes());
                for (j, b) in slot[4..].iter_mut().enumerate() {
                    *b = ((i.wrapping_mul(43) ^ j.wrapping_mul(19) ^ 0x5d) & 0xff) as u8;
                }
                if i % 7 == 0 {
                    slot[12..16].copy_from_slice(&(u32::MAX - 2).to_le_bytes());
                }
                slot
            })
            .collect()
    }

    fn official_chain(mode: Mode, init: &[u8; CHAIN_IN_LEN], steps: u32) -> [u8; CHAIN_OUT_LEN] {
        official_chain_n::<32, 16>(mode, init, steps)
    }

    fn make_init(count: usize) -> std::vec::Vec<[u8; CHAIN_IN_LEN]> {
        make_init_n::<32>(count)
    }

    fn supported_platforms() -> std::vec::Vec<Platform> {
        let mut platforms = std::vec::Vec::new();
        #[cfg(target_arch = "x86_64")]
        {
            if let Some(p) = Platform::avx512() {
                platforms.push(p);
            }
            if let Some(p) = Platform::avx2() {
                platforms.push(p);
            }
            if let Some(p) = Platform::sse41() {
                platforms.push(p);
            }
        }
        #[cfg(target_arch = "aarch64")]
        {
            if let Some(p) = Platform::sme2() {
                platforms.push(p);
            }
            if let Some(p) = Platform::neon() {
                platforms.push(p);
            }
        }
        platforms
    }

    #[test]
    fn fixed_chains_match_official_across_counts_steps_and_modes() {
        crate::initialize();
        let key = [0x51u8; 32];
        let ctx = "blake3-servil fused hash chain test";
        let platforms = supported_platforms();
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(ctx)] {
            let tree = TreeHasher::new(mode);
            let local = TreeHasher::new(mode).on_this_core();
            for count in [0usize, 1, 3, 4, 7, 8, 10, 11, 15, 16, 17, 18, 19, 22, 24, 29, 36, 47, 65] {
                let init = make_init(count);
                for steps in [0u32, 1, 2, 5, 13, 59] {
                    let want: std::vec::Vec<[u8; CHAIN_OUT_LEN]> = init.iter().map(|s| official_chain(mode, s, steps)).collect();
                    let mut out = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                    tree.hash_chains_32_trunc16(&init, steps, &mut out);
                    assert_eq!(out, want, "TreeHasher count={count} steps={steps}");
                    let mut out_local = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                    local.hash_chains_32_trunc16(&init, steps, &mut out_local);
                    assert_eq!(out_local, want, "on_this_core count={count} steps={steps}");
                    if steps <= 5 {
                        let mut out_free = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                        hash_chains_32_trunc16(mode, &init, steps, &mut out_free);
                        assert_eq!(out_free, want, "free fn count={count} steps={steps}");
                    }
                    let (kw, fl) = mode.key_and_flags();
                    for &p in &platforms {
                        let mut out_p = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                        hash_chains_32_trunc16_on(&init, steps, &kw, fl, &mut out_p, p);
                        assert_eq!(out_p, want, "platform={} count={count} steps={steps}", p.name());
                    }
                }
            }
        }
    }

    #[test]
    fn fixed_chains_cross_u8_and_u16_step_boundaries() {
        crate::initialize();
        let seed = make_init(1)[0];
        let init = [seed; 18];
        let platforms = supported_platforms();
        // Verify 32-bit trip counts crossing u8::MAX (257) and u16::MAX (65_537)
        // on every supported platform and dispatch width (1 replicated lane -> O(1) oracle).
        for steps in [257u32, 65_537] {
            let want = official_chain(Mode::Plain, &seed, steps);
            for &p in &platforms {
                for count in [8usize, 11, 16, 18] {
                    let mut out = [[0u8; CHAIN_OUT_LEN]; 18];
                    hash_chains_32_trunc16_on(&init[..count], steps, &crate::IV, 0, &mut out[..count], p);
                    assert!(out[..count].iter().all(|d| *d == want), "platform={} steps={steps} count={count}", p.name());
                }
            }
        }
    }

    #[test]
    fn varlen_chains_match_official_across_shapes_and_modes() {
        crate::initialize();
        let key = [0x93u8; 32];
        let ctx = "blake3-servil varlen hash chain test";
        let platforms = supported_platforms();
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(ctx)] {
            let tree = TreeHasher::new(mode);
            let local = TreeHasher::new(mode).on_this_core();
            let (kw, fl) = mode.key_and_flags();
            // Cover empty, all-zero, single, small, BLINCS 21-WOTS+C / 27-U-PORS /
            // 126-batched shapes, and >128 heap-queue spillover (160 chains).
            for count in [0usize, 1, 3, 4, 8, 11, 16, 18, 21, 27, 47, 126, 160] {
                let init = make_init(count);
                let steps: std::vec::Vec<u32> = (0..count)
                    .map(|i| match i % 9 {
                        0 => 0,
                        1 => 1,
                        2 => 2,
                        3 => 5,
                        4 => 11,
                        5 => 23,
                        6 => 37,
                        7 => 59,
                        _ => (i as u32) % 60,
                    })
                    .collect();
                let want: std::vec::Vec<[u8; CHAIN_OUT_LEN]> = init.iter().zip(steps.iter()).map(|(s, &n)| official_chain(mode, s, n)).collect();
                let mut out = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                tree.hash_chains_varlen_32_trunc16(&init, &steps, &mut out);
                assert_eq!(out, want, "varlen TreeHasher count={count}");
                let mut out_local = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                local.hash_chains_varlen_32_trunc16(&init, &steps, &mut out_local);
                assert_eq!(out_local, want, "varlen on_this_core count={count}");
                let mut out_free = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                hash_chains_varlen_32_trunc16(mode, &init, &steps, &mut out_free);
                assert_eq!(out_free, want, "varlen free fn count={count}");
                for &p in &platforms {
                    let mut out_p = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                    hash_chains_varlen_32_trunc16_on(&init, &steps, &kw, fl, &mut out_p, p);
                    assert_eq!(out_p, want, "varlen platform={} count={count}", p.name());
                }
            }
            // Irregular pseudo-random step schedules with simultaneous tail
            // completions (pins the reverse-scan swap-remove refill order).
            let mut rng = 0x9e37_79b9_7f4a_7c15u64;
            for count in [17usize, 23, 31, 45, 79] {
                let init = make_init(count);
                let mut steps = std::vec::Vec::with_capacity(count);
                for _ in 0..count {
                    rng = rng.wrapping_mul(6364136223846793005).wrapping_add(1);
                    steps.push(((rng >> 33) as u32) % 30);
                }
                let want: std::vec::Vec<[u8; CHAIN_OUT_LEN]> = init.iter().zip(steps.iter()).map(|(s, &n)| official_chain(mode, s, n)).collect();
                for &p in &platforms {
                    let mut out_p = std::vec![[0u8; CHAIN_OUT_LEN]; count];
                    hash_chains_varlen_32_trunc16_on(&init, &steps, &kw, fl, &mut out_p, p);
                    assert_eq!(out_p, want, "varlen irregular platform={} count={count}", p.name());
                }
            }
            // All-zero steps fast path.
            let init = make_init(21);
            let zeros = std::vec![0u32; 21];
            let want: std::vec::Vec<[u8; CHAIN_OUT_LEN]> = init.iter().map(|s| s[16..32].try_into().unwrap()).collect();
            let mut out = std::vec![[0u8; CHAIN_OUT_LEN]; 21];
            tree.hash_chains_varlen_32_trunc16(&init, &zeros, &mut out);
            assert_eq!(out, want);
            // Exact STACK_QUEUE_CAP (128) and +1 (129) all-nonzero boundary.
            for exact in [128usize, 129] {
                let init_b = make_init(exact);
                let steps_b: std::vec::Vec<u32> = (0..exact).map(|i| 1 + (i as u32 % 5)).collect();
                let want_b: std::vec::Vec<[u8; CHAIN_OUT_LEN]> = init_b.iter().zip(steps_b.iter()).map(|(s, &n)| official_chain(mode, s, n)).collect();
                let mut out_b = std::vec![[0u8; CHAIN_OUT_LEN]; exact];
                tree.hash_chains_varlen_32_trunc16(&init_b, &steps_b, &mut out_b);
                assert_eq!(out_b, want_b, "varlen exact stack boundary={exact}");
            }
        }
    }

    #[test]
    fn chain_kernels_dispatch_and_respect_guard_pages() {
        use crate::test::guard::Guarded;
        crate::initialize();
        let platform = Platform::detect();
        for count in [1usize, 4, 8, 11, 16, 18, 22, 36, 47] {
            for at_end in [false, true] {
                let mut init = Guarded::new(count * CHAIN_IN_LEN, at_end);
                for (i, slot) in init.bytes().chunks_exact_mut(CHAIN_IN_LEN).enumerate() {
                    slot[..4].copy_from_slice(&(i as u32).to_le_bytes());
                    for (j, b) in slot[4..].iter_mut().enumerate() {
                        *b = ((i.wrapping_mul(31) ^ j.wrapping_mul(13) ^ 0x42) & 0xff) as u8;
                    }
                }
                let init_slice = init.bytes().as_chunks::<CHAIN_IN_LEN>().0;
                let mut out = Guarded::new(count * CHAIN_OUT_LEN, at_end);
                let out_slice = out.bytes().as_chunks_mut::<CHAIN_OUT_LEN>().0;
                hash_chains_32_trunc16_on(init_slice, 5, &crate::IV, 0, out_slice, platform);
                for (i, (src, got)) in init_slice.iter().zip(out_slice.iter()).enumerate() {
                    assert_eq!(*got, official_chain(Mode::Plain, src, 5), "count={count} at_end={at_end} i={i}");
                }
            }
        }
    }

    #[test]
    #[should_panic(expected = "one 16-byte output per chain")]
    fn fixed_chains_reject_mismatched_out_len() {
        crate::initialize();
        let init = make_init(3);
        let mut out = [[0u8; CHAIN_OUT_LEN]; 2];
        TreeHasher::new(Mode::Plain).hash_chains_32_trunc16(&init, 1, &mut out);
    }

    #[test]
    #[should_panic(expected = "one step count per chain")]
    fn varlen_chains_reject_mismatched_steps_len() {
        crate::initialize();
        let init = make_init(3);
        let mut out = [[0u8; CHAIN_OUT_LEN]; 3];
        TreeHasher::new(Mode::Plain).hash_chains_varlen_32_trunc16(&init, &[1, 2], &mut out);
    }

    #[test]
    #[should_panic(expected = "one 16-byte output per chain")]
    fn varlen_chains_reject_mismatched_out_len() {
        crate::initialize();
        let init = make_init(3);
        let mut out = [[0u8; CHAIN_OUT_LEN]; 2];
        TreeHasher::new(Mode::Plain).hash_chains_varlen_32_trunc16(&init, &[1, 2, 3], &mut out);
    }

    #[test]
    fn varlen_sme2_threshold_and_sse41_serial_boundaries() {
        #[cfg(target_arch = "x86_64")]
        {
            let sse = Platform::sse41().expect("SSE4.1 platform");
            // Verify SSE4.1 serial fallback produces exact digests for fixed & varlen.
            crate::initialize();
            let init = make_init(5);
            let mut out = [[0u8; CHAIN_OUT_LEN]; 5];
            hash_chains_32_trunc16_on(&init, 3, &crate::IV, 0, &mut out, sse);
            let want: std::vec::Vec<_> = init.iter().map(|s| official_chain(Mode::Plain, s, 3)).collect();
            assert_eq!(out.as_slice(), want.as_slice());
            let mut vout = [[0u8; CHAIN_OUT_LEN]; 5];
            hash_chains_varlen_32_trunc16_on(&init, &[0, 1, 2, 3, 4], &crate::IV, 0, &mut vout, sse);
            let vwant: std::vec::Vec<_> = init.iter().enumerate().map(|(i, s)| official_chain(Mode::Plain, s, i as u32)).collect();
            assert_eq!(vout.as_slice(), vwant.as_slice());
        }
        #[cfg(target_arch = "aarch64")]
        {
            if let Some(sme2) = Platform::sme2() {
                assert!(!arch::fixed_use_sme2(sme2, 11, 63));
                assert!(!arch::fixed_use_sme2(sme2, 12, 1));
                assert!(!arch::fixed_use_sme2(sme2, 24, 1));
                assert!(!arch::fixed_use_sme2(sme2, 71, 1));
                assert!(arch::fixed_use_sme2(sme2, 72, 1));
                assert!(arch::fixed_use_sme2(sme2, 19, 1));
                assert!(arch::fixed_use_sme2(sme2, 38, 1));
                assert!(!arch::fixed_use_sme2(sme2, 18, 1));
                assert!(!arch::fixed_use_sme2(sme2, 12, 2));
                assert!(!arch::fixed_use_sme2(sme2, 24, 2));
                assert!(arch::fixed_use_sme2(sme2, 12, 3));
                assert!(arch::fixed_use_sme2(sme2, 24, 3));
                assert!(arch::fixed_use_sme2(sme2, 48, 2));
            }
        }
    }

    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[test]
    fn chain_simd_dispatch_thresholds_hit_expected_kernels() {
        crate::initialize();
        let platform = Platform::detect();
        let init = make_init(36);
        let mut out = [[0u8; CHAIN_OUT_LEN]; 36];

        // `arch::PAD_SIMD_MIN - 1` chains stay on serial (do not enter padded SIMD).
        let below_pad = arch::PAD_SIMD_MIN - 1;
        let at_pad = arch::PAD_SIMD_MIN;
        let below_steps = std::vec![2u32; below_pad];
        let at_steps = std::vec![2u32; at_pad];
        crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
        hash_chains_32_trunc16_on(&init[..below_pad], 2, &crate::IV, 0, &mut out[..below_pad], platform);
        #[cfg(target_arch = "x86_64")]
        {
            let avx2 = entries_avx2()[0].1 as usize;
            let avx2_varlen = entries_avx2()[1].1 as usize;
            let avx512_x32 = entries_avx512()[0].1 as usize;
            let avx512 = entries_avx512()[1].1 as usize;
            let avx512_varlen = entries_avx512()[2].1 as usize;
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx2)));
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512)));
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512_x32)));
            if matches!(platform, Platform::AVX2 { .. } | Platform::AVX512 { .. }) {
                let want_varlen = if matches!(platform, Platform::AVX512 { .. }) { avx512_varlen } else { avx2_varlen };
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..at_pad], 2, &crate::IV, 0, &mut out[..at_pad], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx2)), "PAD_SIMD_MIN chains must pad into AVX2");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512)));
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init[..at_pad], &at_steps, &crate::IV, 0, &mut out[..at_pad], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&want_varlen)), "PAD_SIMD_MIN varlen chains must run single-entry varlen");
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init[..below_pad], &below_steps, &crate::IV, 0, &mut out[..below_pad], platform);
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx2)), "below-PAD_SIMD_MIN varlen chains stay serial");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&want_varlen)), "below-PAD_SIMD_MIN varlen chains stay serial");
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..8], 2, &crate::IV, 0, &mut out[..8], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx2)), "8 chains must run AVX2");
                // External-order varlen wave (max_step > 64) on AVX2 / AVX-512 varlen.
                let mut hi_steps = [2u32; 12];
                hi_steps[5] = 80;
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init[..12], &hi_steps, &crate::IV, 0, &mut out[..12], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&want_varlen)), "external-order wave must run single-entry varlen");
                assert_eq!(out[5], official_chain(Mode::Plain, &init[5], 80));
                assert_eq!(out[0], official_chain(Mode::Plain, &init[0], 2));
            }
            if matches!(platform, Platform::AVX512 { .. }) {
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..9], 2, &crate::IV, 0, &mut out[..9], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512)), "9 chains must pad into AVX-512");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx2)));
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..16], 2, &crate::IV, 0, &mut out[..16], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512)), "16 chains must run AVX-512");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512_x32)));
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..32], 2, &crate::IV, 0, &mut out[..32], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512_x32)), "32 chains must run 32-lane AVX-512");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512)));
            }
        }
        #[cfg(target_arch = "aarch64")]
        {
            let neon = entries_neon()[0].1 as usize;
            let neon_varlen = entries_neon()[1].1 as usize;
            let sme2 = entries_sme2()[0].1 as usize;
            let sme2_varlen = entries_sme2()[1].1 as usize;
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)));
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon_varlen)));
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)));
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2_varlen)));
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_32_trunc16_on(&init[..at_pad], 2, &crate::IV, 0, &mut out[..at_pad], platform);
            assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)), "PAD_SIMD_MIN chains must pad into NEON p11");
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)));
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_varlen_32_trunc16_on(&init[..at_pad], &at_steps, &crate::IV, 0, &mut out[..at_pad], platform);
            assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon_varlen)), "PAD_SIMD_MIN varlen chains must run single-entry NEON varlen");
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2_varlen)));
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_varlen_32_trunc16_on(&init[..below_pad], &below_steps, &crate::IV, 0, &mut out[..below_pad], platform);
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)), "below-PAD_SIMD_MIN varlen chains stay serial");
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon_varlen)), "below-PAD_SIMD_MIN varlen chains stay serial");
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_32_trunc16_on(&init[..11], 2, &crate::IV, 0, &mut out[..11], platform);
            assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)), "11 chains must run NEON p11");
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)));
            // Typical BLINCS-q40 Verify layer (N=24, ~705 comps < SME2_VARLEN_MIN_WORK)
            // stays on single-entry NEON varlen (zero SME2<->NEON transition stall).
            let mut blincs_steps = [32u32; 24];
            blincs_steps[0] = 0;
            blincs_steps[13] = 0;
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_varlen_32_trunc16_on(&init[..24], &blincs_steps, &crate::IV, 0, &mut out[..24], platform);
            assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon_varlen)), "BLINCS N=24 (~704 comps) must run single-entry NEON varlen");
            assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2_varlen)), "BLINCS N=24 (< SME2_VARLEN_MIN_WORK) must not enter SME2");
            assert_eq!(out[0], init[0][16..32]);
            assert_eq!(out[13], init[13][16..32]);
            assert_eq!(out[1], official_chain(Mode::Plain, &init[1], 32));
            // General external-order wave (max_step > 64) on NEON varlen!
            let mut neon_hi = [2u32; 12];
            neon_hi[5] = 80;
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_varlen_32_trunc16_on(&init[..12], &neon_hi, &crate::IV, 0, &mut out[..12], platform);
            assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon_varlen)), "external-order subthreshold wave must run NEON varlen");
            assert_eq!(out[5], official_chain(Mode::Plain, &init[5], 80));
            assert_eq!(out[0], official_chain(Mode::Plain, &init[0], 2));
            if matches!(platform, Platform::SME2 { .. }) {
                // 24 x 1-step (BLINCS active-24 capture) stays on pure NEON (avoids SME2->NEON stall).
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..24], 1, &crate::IV, 0, &mut out[..24], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)), "24 x 1-step must stay on NEON");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)), "24 x 1-step must not enter SME2");
                // 12 x 3-step pads directly into one SME2 group with no NEON transition.
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..12], 3, &crate::IV, 0, &mut out[..12], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)), "12 x 3-step must pad into SME2");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)));
                // 24 x 3-step runs 1 full + 1 padded SME2 group with NO NEON fallback.
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..24], 3, &crate::IV, 0, &mut out[..24], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)), "24 x 3-step must run SME2");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)), "24 x 3-step must not transition to NEON");
                // 19 x 1-step exact multiple enters SME2 cleanly.
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_32_trunc16_on(&init[..19], 1, &crate::IV, 0, &mut out[..19], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)), "19 x 1-step must run SME2");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)));
                // Large varlen N=24 with st == 0 gaps (22 x 56 = 1,232 >= SME2_VARLEN_MIN_WORK) enters SME2 varlen.
                let mut vsteps = [56u32; 24];
                vsteps[0] = 0;
                vsteps[13] = 0;
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init[..24], &vsteps, &crate::IV, 0, &mut out[..24], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2_varlen)), "large varlen N=24 must run streaming SME2 varlen");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon_varlen)), "large varlen N=24 must not transition to NEON");
                assert_eq!(out[0], init[0][16..32]);
                assert_eq!(out[13], init[13][16..32]);
                // Varlen with max_step > 64 above SME2_VARLEN_MIN_WORK (lone >20-step outlier + external order) enters SME2 varlen cleanly.
                let mut outlier_steps = [60u32; 19];
                outlier_steps[5] = 95;
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init[..19], &outlier_steps, &crate::IV, 0, &mut out[..19], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2_varlen)), "large varlen outlier >64 must run streaming SME2 varlen");
                assert_eq!(out[5], official_chain(Mode::Plain, &init[5], 95));
                assert_eq!(out[0], official_chain(Mode::Plain, &init[0], 60));
                // Phase-1 refill producing a lone integer-lane-17 outlier (17x64, 50, 50 -> work=1,188 >= 960).
                let mut l17_steps = [64u32; 19];
                l17_steps[17] = 50;
                l17_steps[18] = 50;
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init[..19], &l17_steps, &crate::IV, 0, &mut out[..19], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2_varlen)), "lane-17 refill outlier must run SME2 varlen");
                for (i, &st) in l17_steps.iter().enumerate() {
                    assert_eq!(out[i], official_chain(Mode::Plain, &init[i], st), "lane-17 refill outlier mismatch at {i}");
                }
                // Multi-wave (>128 chains) crosses STACK_QUEUE_CAP cleanly on SME2 varlen.
                let init150 = make_init(150);
                let steps150: std::vec::Vec<u32> = (0..150u32).map(|i| (i * 17) % 64).collect();
                let mut out150 = std::vec![[0u8; CHAIN_OUT_LEN]; 150];
                hash_chains_varlen_32_trunc16_on(&init150, &steps150, &crate::IV, 0, &mut out150, platform);
                for (i, &st) in steps150.iter().enumerate() {
                    assert_eq!(out150[i], official_chain(Mode::Plain, &init150[i], st), "multi-wave mismatch at {i}");
                }
            }
        }
    }

    #[test]
    fn chain36_trunc20_fixed_varlen_guard_pages_and_dispatch() {
        use crate::test::guard::Guarded;
        crate::initialize();
        let key = [0x67u8; 32];
        let ctx = "blake3-servil fused 36-byte hash chain test";
        let platforms = supported_platforms();
        for mode in [Mode::Plain, Mode::Keyed(&key), Mode::DeriveKey(ctx)] {
            let tree = TreeHasher::new(mode);
            let local = TreeHasher::new(mode).on_this_core();
            let (kw, fl) = mode.key_and_flags();
            for count in [0usize, 1, 2, 3, 7, 8, 9, 11, 16, 18, 19, 24, 32, 33, 65] {
                let init = make_init_n::<36>(count);
                for steps in [0u32, 1, 2, 5, 31] {
                    let want: std::vec::Vec<[u8; 20]> = init.iter().map(|s| official_chain_n::<36, 20>(mode, s, steps)).collect();
                    let mut out = std::vec![[0u8; 20]; count];
                    tree.hash_chains_36_trunc20(&init, steps, &mut out);
                    assert_eq!(out, want, "chain36 fixed TreeHasher count={count} steps={steps}");
                    let mut out_local = std::vec![[0u8; 20]; count];
                    local.hash_chains_36_trunc20(&init, steps, &mut out_local);
                    assert_eq!(out_local, want, "chain36 fixed on_this_core count={count} steps={steps}");
                    if steps <= 2 {
                        let mut out_free = std::vec![[0u8; 20]; count];
                        hash_chains_36_trunc20(mode, &init, steps, &mut out_free);
                        assert_eq!(out_free, want, "chain36 fixed free count={count} steps={steps}");
                    }
                    for &p in &platforms {
                        let mut out_p = std::vec![[0u8; 20]; count];
                        hash_chains_36_trunc20_on(&init, steps, &kw, fl, &mut out_p, p);
                        assert_eq!(out_p, want, "chain36 fixed platform={} count={count} steps={steps}", p.name());
                    }
                }
                let vsteps: std::vec::Vec<u32> = (0..count)
                    .map(|i| match i % 7 {
                        0 => 0,
                        1 => 1,
                        2 => 3,
                        3 => 15,
                        4 => 31,
                        5 => 64,
                        _ => 75,
                    })
                    .collect();
                let vwant: std::vec::Vec<[u8; 20]> = init.iter().zip(vsteps.iter()).map(|(s, &n)| official_chain_n::<36, 20>(mode, s, n)).collect();
                let mut vout = std::vec![[0u8; 20]; count];
                tree.hash_chains_varlen_36_trunc20(&init, &vsteps, &mut vout);
                assert_eq!(vout, vwant, "chain36 varlen TreeHasher count={count}");
                let mut vout_free = std::vec![[0u8; 20]; count];
                hash_chains_varlen_36_trunc20(mode, &init, &vsteps, &mut vout_free);
                assert_eq!(vout_free, vwant, "chain36 varlen free count={count}");
                for &p in &platforms {
                    let mut vout_p = std::vec![[0u8; 20]; count];
                    hash_chains_varlen_36_trunc20_on(&init, &vsteps, &kw, fl, &mut vout_p, p);
                    assert_eq!(vout_p, vwant, "chain36 varlen platform={} count={count}", p.name());
                }
            }
            // Exact >128 multi-wave spillover (all nonzero so 128 fills one wave and 130 spills to wave 2).
            for exact in [128usize, 130] {
                let init_b = make_init_n::<36>(exact);
                let steps_b: std::vec::Vec<u32> = (0..exact).map(|i| 1 + ((i as u32) % 32)).collect();
                let want_b: std::vec::Vec<[u8; 20]> = init_b.iter().zip(steps_b.iter()).map(|(s, &n)| official_chain_n::<36, 20>(mode, s, n)).collect();
                let mut out_b = std::vec![[0u8; 20]; exact];
                tree.hash_chains_varlen_36_trunc20(&init_b, &steps_b, &mut out_b);
                assert_eq!(out_b, want_b, "chain36 varlen multi-wave exact={exact}");
            }
        }
        // Guard-page exact-bounds check for both fixed and varlen 36->20.
        let platform = Platform::detect();
        for count in [1usize, 8, 11, 16, 19, 32, 35] {
            for at_end in [false, true] {
                let mut init = Guarded::new(count * 36, at_end);
                for (i, slot) in init.bytes().chunks_exact_mut(36).enumerate() {
                    slot[..4].copy_from_slice(&(i as u32).to_le_bytes());
                    for (j, b) in slot[4..].iter_mut().enumerate() {
                        *b = ((i.wrapping_mul(37) ^ j.wrapping_mul(17) ^ 0x63) & 0xff) as u8;
                    }
                }
                let init_slice = init.bytes().as_chunks::<36>().0;
                let mut out = Guarded::new(count * 20, at_end);
                let out_slice = out.bytes().as_chunks_mut::<20>().0;
                hash_chains_36_trunc20_on(init_slice, 4, &crate::IV, 0, out_slice, platform);
                for (i, (src, got)) in init_slice.iter().zip(out_slice.iter()).enumerate() {
                    assert_eq!(*got, official_chain_n::<36, 20>(Mode::Plain, src, 4), "chain36 fixed guard count={count} at_end={at_end} i={i}");
                }
                let steps: std::vec::Vec<u32> = (0..count).map(|i| (i as u32 % 5) + if i % 4 == 0 { 0 } else { 1 }).collect();
                hash_chains_varlen_36_trunc20_on(init_slice, &steps, &crate::IV, 0, out_slice, platform);
                for (i, ((src, &st), got)) in init_slice.iter().zip(steps.iter()).zip(out_slice.iter()).enumerate() {
                    assert_eq!(*got, official_chain_n::<36, 20>(Mode::Plain, src, st), "chain36 varlen guard count={count} at_end={at_end} i={i}");
                }
            }
        }
        // Dispatch verification for chain36 SIMD kernels.
        #[cfg(target_arch = "x86_64")]
        {
            let init = make_init_n::<36>(32);
            let mut out = [[0u8; 20]; 32];
            let avx2 = entries_avx2()[2].1 as usize;
            let avx2_varlen = entries_avx2()[3].1 as usize;
            let avx512_x32 = entries_avx512()[3].1 as usize;
            let avx512 = entries_avx512()[4].1 as usize;
            let avx512_varlen = entries_avx512()[5].1 as usize;
            if matches!(platform, Platform::AVX2 { .. } | Platform::AVX512 { .. }) {
                let want_varlen = if matches!(platform, Platform::AVX512 { .. }) { avx512_varlen } else { avx2_varlen };
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_36_trunc20_on(&init[..8], 2, &crate::IV, 0, &mut out[..8], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx2)), "8 chain36 must run AVX2");
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_36_trunc20_on(&init[..8], &[3u32; 8], &crate::IV, 0, &mut out[..8], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&want_varlen)), "varlen chain36 must run varlen SIMD");
            }
            if matches!(platform, Platform::AVX512 { .. }) {
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_36_trunc20_on(&init[..16], 2, &crate::IV, 0, &mut out[..16], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512)), "16 chain36 must run AVX-512");
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_36_trunc20_on(&init[..32], 2, &crate::IV, 0, &mut out[..32], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512_x32)), "32 chain36 must run AVX-512 x32");
            }
        }
        #[cfg(target_arch = "aarch64")]
        {
            let init = make_init_n::<36>(24);
            let mut out = [[0u8; 20]; 24];
            let neon = entries_neon()[2].1 as usize;
            let neon_varlen = entries_neon()[3].1 as usize;
            let sme2 = entries_sme2()[2].1 as usize;
            let sme2_varlen = entries_sme2()[3].1 as usize;
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_36_trunc20_on(&init[..11], 2, &crate::IV, 0, &mut out[..11], platform);
            assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon)), "11 chain36 must run NEON p11");
            crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
            hash_chains_varlen_36_trunc20_on(&init[..11], &[4u32; 11], &crate::IV, 0, &mut out[..11], platform);
            assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&neon_varlen)), "11 varlen chain36 must run NEON varlen");
            if matches!(platform, Platform::SME2 { .. }) {
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_36_trunc20_on(&init[..19], 2, &crate::IV, 0, &mut out[..19], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2)), "19 chain36 must run SME2");
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_36_trunc20_on(&init[..24], &[56u32; 24], &crate::IV, 0, &mut out[..24], platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&sme2_varlen)), "large varlen chain36 must run SME2 varlen");
            }
        }
    }

    #[test]
    #[should_panic(expected = "one 20-byte output per chain")]
    fn fixed_chains_36_reject_mismatched_out_len() {
        crate::initialize();
        let init = make_init_n::<36>(3);
        let mut out = [[0u8; 20]; 2];
        TreeHasher::new(Mode::Plain).hash_chains_36_trunc20(&init, 1, &mut out);
    }

    #[test]
    #[should_panic(expected = "one step count per chain")]
    fn varlen_chains_36_reject_mismatched_steps_len() {
        crate::initialize();
        let init = make_init_n::<36>(3);
        let mut out = [[0u8; 20]; 3];
        TreeHasher::new(Mode::Plain).hash_chains_varlen_36_trunc20(&init, &[1, 2], &mut out);
    }

    #[test]
    #[should_panic(expected = "one 20-byte output per chain")]
    fn varlen_chains_36_reject_mismatched_out_len() {
        crate::initialize();
        let init = make_init_n::<36>(3);
        let mut out = [[0u8; 20]; 2];
        TreeHasher::new(Mode::Plain).hash_chains_varlen_36_trunc20(&init, &[1, 2, 3], &mut out);
    }
}
