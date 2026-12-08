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
//! crate, these kernels do not zeroize caller or callee stack frames (including
//! pre-broadcasted key words and hoisted Round-0 state on AVX-512/AVX2) after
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
pub(crate) use arch::{call_sme2_chain, call_sme2_chain_varlen, entries_neon, entries_sme2};
#[cfg(all(test, target_arch = "x86_64"))]
pub(crate) use arch::{entries_avx2, entries_avx512};

/// Width of each 32-byte chain input `[prefix12 || step_u32_le || state16]`.
#[cfg(test)]
const CHAIN_IN_LEN: usize = 32;
/// Width of each 16-byte truncated chain state / digest.
#[cfg(test)]
const CHAIN_OUT_LEN: usize = 16;
const ROOT_BLOCK_FLAGS: u8 = CHUNK_START + CHUNK_END + ROOT;

#[inline(always)]
fn copy_chain_tail_16(init: &[u8; 32]) -> [u8; 16] {
    let mut out = [0u8; 16];
    out.copy_from_slice(&init[16..32]);
    out
}

#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
mod simd_common {
    use super::ROOT_BLOCK_FLAGS;

    /// Maximum nonzero chains scheduled in one fixed-stack variable-length wave.
    pub(super) const STACK_QUEUE_CAP: usize = 128;

    #[inline]
    pub(super) fn root_flags_u32(flags: u8) -> u32 {
        u32::from(flags + ROOT_BLOCK_FLAGS)
    }

    /// Single-pass eligibility check for whole-slice varlen assembly dispatch
    /// (`len <= STACK_QUEUE_CAP`, every `steps[i] <= 64`, at least `min_nz`
    /// nonzero entries), returning `(nz, total_work, max_step)`.
    #[inline]
    pub(super) fn scan_varlen_slice(steps: &[u32], min_nz: usize) -> Option<(usize, u64, u32)> {
        if steps.len() < min_nz || steps.len() > STACK_QUEUE_CAP {
            return None;
        }
        let mut nz = 0usize;
        let mut total_work = 0u64;
        let mut max_step = 0u32;
        for &st in steps {
            if st > 64 {
                return None;
            }
            if st != 0 {
                nz += 1;
                total_work += u64::from(st);
                if st > max_step {
                    max_step = st;
                }
            }
        }
        if nz < min_nz {
            return None;
        }
        Some((nz, total_work, max_step))
    }

    /// Pad `1..N` remaining 32-byte chain inputs into a stack-allocated `N`-lane
    /// slot array, invoke a single-group `N`-lane SIMD kernel via `call_one`, and
    /// copy out `out.len()` 16-byte digests.
    #[inline(never)]
    pub(super) fn hash_chain_padded<const N: usize>(init: &[[u8; 32]], out: &mut [[u8; 16]], call_one: impl FnOnce(*const u8, *mut u8)) {
        assert!((1..N).contains(&init.len()), "padded chain count must be in 1..{N}");
        assert_eq!(init.len(), out.len());
        let mut pad_in = [[0u8; 32]; N];
        pad_in[..init.len()].copy_from_slice(init);
        let mut pad_out = [[0u8; 16]; N];
        call_one(pad_in.as_ptr().cast(), pad_out.as_mut_ptr().cast());
        out.copy_from_slice(&pad_out[..out.len()]);
    }
}

#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
use simd_common::{STACK_QUEUE_CAP, hash_chain_padded, root_flags_u32, scan_varlen_slice};

#[inline]
fn hash_chain_serial_one(init: &[u8; 32], steps: u32, key: &CVWords, flags: u8, platform: Platform) -> [u8; 16] {
    let Some(nz_steps) = core::num::NonZeroU32::new(steps) else {
        return copy_chain_tail_16(init);
    };
    let root_flags = flags + ROOT_BLOCK_FLAGS;
    #[cfg(target_arch = "arm")]
    if matches!(platform, Platform::CortexM) {
        return crate::cortex_m::hash_chain_one(init, nz_steps, key, root_flags);
    }
    let mut block = [0u8; BLOCK_LEN];
    block[..32].copy_from_slice(init);
    let mut step = u32::from_le_bytes([init[12], init[13], init[14], init[15]]);
    for _ in 0..nz_steps.get() {
        block[12..16].copy_from_slice(&step.to_le_bytes());
        let mut cv = *key;
        platform.compress_in_place(&mut cv, &block, 32, 0, root_flags);
        let bytes = crate::hasher::le_bytes(&cv);
        block[16..32].copy_from_slice(&bytes[..16]);
        step = step.wrapping_add(1);
    }
    let mut out = [0u8; 16];
    out.copy_from_slice(&block[16..32]);
    out
}

#[cfg(not(target_arch = "aarch64"))]
#[inline(always)]
fn hash_chains_varlen_serial(init: &[[u8; 32]], steps: &[u32], key: &CVWords, flags: u8, out: &mut [[u8; 16]], platform: Platform) {
    for ((src, &st), dst) in init.iter().zip(steps.iter()).zip(out.iter_mut()) {
        *dst = hash_chain_serial_one(src, st, key, flags, platform);
    }
}

/// Evaluate `init.len()` fixed-step 32-byte hash chains on `platform`, writing
/// each chain's final 16-byte state to `out`.
pub(crate) fn hash_chains_32_trunc16_on(init: &[[u8; 32]], steps: u32, key: &CVWords, flags: u8, out: &mut [[u8; 16]], platform: Platform) {
    assert_eq!(init.len(), out.len(), "one 16-byte output per chain");
    if init.is_empty() {
        return;
    }
    if steps == 0 {
        for (src, dst) in init.iter().zip(out.iter_mut()) {
            *dst = copy_chain_tail_16(src);
        }
        return;
    }

    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    let done = arch::hash_chain_groups(init, steps, key, root_flags_u32(flags), out, platform);
    #[cfg(target_arch = "riscv64")]
    let done = if matches!(platform, Platform::RiscvZve32x | Platform::RiscvZvkb) {
        if let Some(nz_steps) = core::num::NonZeroU32::new(steps) {
            // Sound: `Platform::RiscvZve32x`/`RiscvZvkb` verified RVV (+Zvkb) and VLEN >= 128.
            unsafe { crate::riscv::hash_chains_fixed_rvv(init, nz_steps, key, flags + ROOT_BLOCK_FLAGS, out, matches!(platform, Platform::RiscvZvkb)) }
        } else {
            0
        }
    } else {
        0
    };
    #[cfg(all(target_arch = "arm", blake3_cortex_m_mve))]
    let done = if matches!(platform, Platform::CortexM) {
        if let Some(nz_steps) = core::num::NonZeroU32::new(steps) {
            crate::cortex_m::hash_chains_fixed_mve(init, nz_steps, key, flags + ROOT_BLOCK_FLAGS, out)
        } else {
            0
        }
    } else {
        0
    };
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64", target_arch = "riscv64", all(target_arch = "arm", blake3_cortex_m_mve))))]
    let done = 0;

    for (src, dst) in init[done..].iter().zip(out[done..].iter_mut()) {
        *dst = hash_chain_serial_one(src, steps, key, flags, platform);
    }
}

/// Evaluate `init.len()` variable-step 32-byte hash chains on `platform`.
pub(crate) fn hash_chains_varlen_32_trunc16_on(init: &[[u8; 32]], steps: &[u32], key: &CVWords, flags: u8, out: &mut [[u8; 16]], platform: Platform) {
    assert_eq!(init.len(), steps.len(), "one step count per chain");
    assert_eq!(init.len(), out.len(), "one 16-byte output per chain");
    if init.is_empty() {
        return;
    }

    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
    {
        #[cfg(target_arch = "riscv64")]
        if matches!(platform, Platform::RiscvZve32x | Platform::RiscvZvkb) {
            // Sound: `Platform::RiscvZve32x`/`RiscvZvkb` verified RVV (+Zvkb) and VLEN >= 128.
            unsafe { crate::riscv::hash_chains_varlen_rvv(init, steps, key, flags + ROOT_BLOCK_FLAGS, out, matches!(platform, Platform::RiscvZvkb)) };
            return;
        }
        #[cfg(all(target_arch = "arm", blake3_cortex_m_mve))]
        if matches!(platform, Platform::CortexM) {
            crate::cortex_m::hash_chains_varlen_mve(init, steps, key, flags + ROOT_BLOCK_FLAGS, out);
            return;
        }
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
        if unsafe { arch::try_hash_chains_varlen_slice(init, steps, key, rflags, out, platform) } {
            return;
        }

        const COUNT_MAX: usize = 64;
        let mut stack_order = [0usize; STACK_QUEUE_CAP];
        let mut wave_start = 0usize;
        let mut wave_len = 0usize;
        let mut wave_work = 0u64;
        let mut wave_max = 0u32;
        let mut counts = [0u8; COUNT_MAX + 1];

        let run_wave = |order: &[usize], total_work: u64, max_step: u32, out: &mut [[u8; 16]]| {
            // Sound: `init.len() == steps.len() == out.len()` was asserted at entry,
            // and `flush_wave` populates `order` with distinct indices `< init.len()`
            // whose `steps[idx] > 0`.
            if unsafe { arch::try_hash_chains_varlen_wave(init, steps, order, total_work, max_step, key, rflags, out, platform) } {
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
                          out: &mut [[u8; 16]]| {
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
            run_wave(&stack_order[..n], *wave_work, *wave_max, out);
            counts[..=(*wave_max as usize).min(COUNT_MAX)].fill(0);
            *wave_start = wave_end;
            *wave_len = 0;
            *wave_work = 0;
            *wave_max = 0;
        };

        for (i, &st) in steps.iter().enumerate() {
            if st == 0 {
                out[i] = copy_chain_tail_16(&init[i]);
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Mode;
    use crate::throughput::{TreeHasher, hash_chains_32_trunc16, hash_chains_varlen_32_trunc16};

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
        #[cfg(target_arch = "riscv64")]
        {
            if let Some(p) = Platform::riscv_zvkb() {
                platforms.push(p);
            }
            if let Some(p) = Platform::riscv_zve32x() {
                platforms.push(p);
            }
            if let Some(p) = Platform::riscv() {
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
                // Wide AVX-512 (Zen 5) uses 32-lane double-pumped varlen only when
                // `active_nz >= 24 && total_work > 22 * max_step` (throughput-bound);
                // skewed latency-bound waves stay on 16-lane in-register varlen.
                let avx512_x32_varlen = entries_avx512().iter().find(|(n, _)| *n == "avx512_chain32_x32_varlen_trunc16").unwrap().1 as usize;
                let init36 = make_init(36);
                let steps36_bal: [u32; 36] = [5u32; 36]; // work=180 > 22*5=110
                let mut out36 = [[0u8; 16]; 36];
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init36, &steps36_bal, &crate::IV, 0, &mut out36, platform);
                let want_big_varlen = if crate::platform::wide_avx512() { avx512_x32_varlen } else { avx512_varlen };
                assert!(
                    crate::RAN_ENTRIES.with(|r| r.borrow().contains(&want_big_varlen)),
                    "balanced 36 varlen chains must dispatch to expected AVX-512 varlen kernel"
                );
                for i in 0..36 {
                    assert_eq!(out36[i], official_chain(Mode::Plain, &init36[i], steps36_bal[i]));
                }
                let mut steps36_skew = [2u32; 36];
                steps36_skew[0] = 12; // work=82 <= 22*12=264 -> stays on 16-lane even on wide AVX-512
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init36, &steps36_skew, &crate::IV, 0, &mut out36, platform);
                assert!(crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512_varlen)), "latency-bound skewed 36 varlen chains stay on 16-lane AVX-512");
                assert!(!crate::RAN_ENTRIES.with(|r| r.borrow().contains(&avx512_x32_varlen)));
                for i in 0..36 {
                    assert_eq!(out36[i], official_chain(Mode::Plain, &init36[i], steps36_skew[i]));
                }
                // External-order path (max_step > 64) balanced wave: 36 chains with steps 65..68 -> work=2394 > 22*68=1496
                let steps36_ext: [u32; 36] = core::array::from_fn(|i| 65 + (i as u32 % 4));
                crate::RAN_ENTRIES.with(|r| r.borrow_mut().clear());
                hash_chains_varlen_32_trunc16_on(&init36, &steps36_ext, &crate::IV, 0, &mut out36, platform);
                assert!(
                    crate::RAN_ENTRIES.with(|r| r.borrow().contains(&want_big_varlen)),
                    "balanced external-order 36 varlen wave must dispatch to expected AVX-512 varlen kernel"
                );
                for i in 0..36 {
                    assert_eq!(out36[i], official_chain(Mode::Plain, &init36[i], steps36_ext[i]));
                }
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

    /// Direct differential test of the 32-lane double-pumped AVX-512 varlen kernel
    /// (`chain32_x32_varlen_trunc16`)
    /// gated strictly on `Platform::AVX512` (runs on Intel Ice Lake CI / SDE as well as Zen 5).
    #[cfg(all(target_arch = "x86_64", unix, not(target_os = "macos")))]
    #[test]
    fn avx512_x32_varlen_direct_schedule_matrix_matches_official() {
        crate::initialize();
        let platform = Platform::detect();
        if !matches!(platform, Platform::AVX512 { .. }) {
            return;
        }
        fn run_matrix<const IN: usize, const OUT: usize>(platform: Platform) {
            let key_bytes: [u8; 32] = core::array::from_fn(|i| (i as u8).wrapping_mul(37).wrapping_add(11));
            let key: CVWords = crate::platform::words_from_le_bytes_32(&key_bytes);
            let mode = Mode::Keyed(&key_bytes);
            let rflags = root_flags_u32(crate::KEYED_HASH);
            let schedules: &[(&str, Vec<u32>, bool)] = &[
                ("nz=24 csort", vec![3; 24], true),
                ("nz=31 csort", (0..31).map(|i| (i % 7) as u32 + 1).collect(), true),
                ("nz=32 sim-zero", vec![2; 32], true),
                ("nz=32 sim-lone-scalar", [vec![3], vec![2; 31]].concat(), true),
                ("nz=32 sim-phase2-4", [vec![3; 4], vec![2; 28]].concat(), true),
                ("nz=33 phase1-to-scalar", [vec![5], vec![1; 32]].concat(), true),
                ("nz=47 mixed", (0..47).map(|i| (i % 11) as u32 + 1).collect(), true),
                ("nz=48 mixed", (0..48).map(|i| (i % 9) as u32 + 1).collect(), true),
                ("nz=49 mixed", (0..49).map(|i| (i % 8) as u32 + 1).collect(), true),
                ("b-outlasts-a-with-refill", [vec![1; 16], vec![5; 16], vec![1; 8]].concat(), false),
                ("interleaved-zeros-n128-nz24", (0..128).map(|i| if i % 5 == 0 && i < 120 { (i % 7) as u32 + 1 } else { 0 }).collect(), true),
                ("external-steps-gt-64-n130", (0..130).map(|i| 65 + (i % 17) as u32).collect(), false),
            ];
            for (label, steps, use_csort) in schedules {
                let init = make_init_n::<IN>(steps.len());
                let mut out = vec![[0xAAu8; OUT]; steps.len()];
                if *use_csort {
                    // Sound: `platform` is `AVX512`, `init.len() <= 128`, every `steps[i] <= 64`.
                    unsafe {
                        arch::call_avx512_x32_varlen_direct(&init, steps, None, &key, rflags, &mut out, platform);
                    }
                } else {
                    let mut ord: Vec<usize> = (0..steps.len()).filter(|&i| steps[i] > 0).collect();
                    // Keep explicit ordering for b-outlasts-a-with-refill so Group B genuinely outlasts Group A.
                    if *label != "b-outlasts-a-with-refill" {
                        ord.sort_unstable_by(|&a, &b| steps[b].cmp(&steps[a]));
                    }
                    // Sound: `platform` is `AVX512`, `ord` holds distinct in-bounds indices with `steps > 0`.
                    unsafe {
                        arch::call_avx512_x32_varlen_direct(&init, steps, Some(&ord), &key, rflags, &mut out, platform);
                    }
                }
                for (i, (&st, got)) in steps.iter().zip(out.iter()).enumerate() {
                    if *use_csort || st > 0 {
                        let want = official_chain_n::<IN, OUT>(mode, &init[i], st);
                        assert_eq!(*got, want, "mismatch on {label} IN={IN} OUT={OUT} lane={i} steps={st}");
                    }
                }
            }
        }
        run_matrix::<32, 16>(platform);
    }

    #[test]
    fn chain_round0_hoist_and_init11_boundaries_match_official() {
        crate::initialize();
        let key: [u8; 32] = core::array::from_fn(|i| (i as u8).wrapping_mul(29).wrapping_add(5));
        for mode in [Mode::Plain, Mode::Keyed(&key)] {
            let th = TreeHasher::new(mode);
            for n in [11usize, 16, 22, 32, 48] {
                let init = make_init(n);
                for steps in [1u32, 2, 7, 8] {
                    let mut out = vec![[0x5Au8; CHAIN_OUT_LEN]; n];
                    th.hash_chains_32_trunc16(&init, steps, &mut out);
                    for i in 0..n {
                        assert_eq!(out[i], official_chain(mode, &init[i], steps), "fixed n={n} steps={steps} lane={i}");
                    }
                }
            }
            for n in [10usize, 11, 12, 16, 17, 32, 48] {
                let init = make_init(n);
                let steps: Vec<u32> = (0..n).map(|i| if i % 6 == 0 { 0 } else { (i % 7) as u32 + 1 }).collect();
                let mut out = vec![[0xA5u8; CHAIN_OUT_LEN]; n];
                th.hash_chains_varlen_32_trunc16(&init, &steps, &mut out);
                for i in 0..n {
                    assert_eq!(out[i], official_chain(mode, &init[i], steps[i]), "varlen n={n} lane={i}");
                }
            }
        }
    }
}
