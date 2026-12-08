//! Zero-copy, zero-word-pruned Merkle authentication-path climb
//! for [`crate::throughput::hash_merkle_path_16`] and its
//! [`crate::throughput::TreeHasher`] counterpart.
//!
//! Starting from `cur = *leaf`, each level `h in 0..siblings.len()` hashes the
//! 48-byte single-block message:
//!
//! ```text
//! [prefix[0..3] || start_h.wrapping_add(h) || prefix[4..12] || LE32(u_h) || left(16) || right(16)]
//! ```
//!
//! where `u_h` is the low 32 bits of `leaf_index >> (h + 1)` (`0` once
//! `h + 1 >= 64`), and `(left, right)` is `(cur, siblings[h])` if bit `h` of
//! `leaf_index` is `0` (`(siblings[h], cur)` otherwise), keeping the key words,
//! prefix words, and running 16-byte node in registers across all levels and
//! omitting constant-zero message words (`m[12..16]`) at compile time.

use core::hint::select_unpredictable;

#[cfg(not(all(target_arch = "x86_64", target_feature = "sse2")))]
use crate::BLOCK_LEN;
use crate::{CHUNK_END, CHUNK_START, CVWords, IV, Platform, ROOT};

const ROOT_BLOCK_FLAGS: u8 = CHUNK_START + CHUNK_END + ROOT;

const SCHED: [[usize; 16]; 7] = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
    [2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8],
    [3, 4, 10, 12, 13, 2, 7, 14, 6, 5, 9, 0, 11, 15, 8, 1],
    [10, 7, 12, 9, 14, 3, 13, 15, 4, 0, 11, 2, 5, 8, 1, 6],
    [12, 13, 9, 11, 15, 10, 14, 8, 7, 2, 5, 3, 0, 1, 6, 4],
    [9, 14, 11, 5, 8, 12, 15, 1, 13, 3, 0, 10, 2, 6, 4, 7],
    [11, 15, 5, 0, 1, 9, 8, 6, 14, 10, 2, 12, 3, 4, 7, 13],
];

macro_rules! g_round_step {
    ($s:expr, $a:expr, $b:expr, $c:expr, $d:expr, $mx:expr, $my:expr) => {{
        $s[$a] = $s[$a].wrapping_add($s[$b]).wrapping_add($mx);
        $s[$d] = ($s[$d] ^ $s[$a]).rotate_right(16);
        $s[$c] = $s[$c].wrapping_add($s[$d]);
        $s[$b] = ($s[$b] ^ $s[$c]).rotate_right(12);
        $s[$a] = $s[$a].wrapping_add($s[$b]).wrapping_add($my);
        $s[$d] = ($s[$d] ^ $s[$a]).rotate_right(8);
        $s[$c] = $s[$c].wrapping_add($s[$d]);
        $s[$b] = ($s[$b] ^ $s[$c]).rotate_right(7);
    }};
}

#[inline(always)]
fn low_u32(v: u64) -> u32 {
    let b = v.to_le_bytes();
    u32::from_le_bytes([b[0], b[1], b[2], b[3]])
}

#[inline(always)]
fn mw(m: &[u32; 12], idx: usize) -> u32 {
    if idx < 12 { m[idx] } else { 0 }
}

#[inline(always)]
#[allow(clippy::too_many_arguments)]
fn compress_block_trunc16(key: &CVWords, r0_a1: u32, r0_b1: u32, r0_c1: u32, r0_d1: u32, k04: u32, k26: u32, k37: u32, flags: u32, m: &[u32; 12]) -> [u32; 4] {
    let block_len: u32 = 48;
    let mut s = [k04, r0_a1, k26, k37, key[4], r0_b1, key[6], key[7], IV[0], r0_c1, IV[2], IV[3], 0, r0_d1, block_len, flags];
    macro_rules! round {
        ($r:expr) => {{
            g_round_step!(s, 0, 4, 8, 12, mw(m, SCHED[$r][0]), mw(m, SCHED[$r][1]));
            g_round_step!(s, 1, 5, 9, 13, mw(m, SCHED[$r][2]), mw(m, SCHED[$r][3]));
            g_round_step!(s, 2, 6, 10, 14, mw(m, SCHED[$r][4]), mw(m, SCHED[$r][5]));
            g_round_step!(s, 3, 7, 11, 15, mw(m, SCHED[$r][6]), mw(m, SCHED[$r][7]));
            g_round_step!(s, 0, 5, 10, 15, mw(m, SCHED[$r][8]), mw(m, SCHED[$r][9]));
            g_round_step!(s, 1, 6, 11, 12, mw(m, SCHED[$r][10]), mw(m, SCHED[$r][11]));
            g_round_step!(s, 2, 7, 8, 13, mw(m, SCHED[$r][12]), mw(m, SCHED[$r][13]));
            g_round_step!(s, 3, 4, 9, 14, mw(m, SCHED[$r][14]), mw(m, SCHED[$r][15]));
        }};
    }
    // Round 0 Columns: k04, k26, k37 and Column 1 half-1 (m[2] = pfx2) hoisted across levels.
    // Col 0 (s[0] already holds k0+k4, s[12] == 0):
    s[0] = s[0].wrapping_add(m[0]);
    s[12] = s[0].rotate_right(16);
    s[8] = s[8].wrapping_add(s[12]);
    s[4] = (s[4] ^ s[8]).rotate_right(12);
    s[0] = s[0].wrapping_add(s[4]).wrapping_add(m[1]);
    s[12] = (s[12] ^ s[0]).rotate_right(8);
    s[8] = s[8].wrapping_add(s[12]);
    s[4] = (s[4] ^ s[8]).rotate_right(7);
    // Col 1 half-2 (half-1 hoisted with constant m[2] = pfx2):
    s[1] = s[1].wrapping_add(s[5]).wrapping_add(m[3]);
    s[13] = (s[13] ^ s[1]).rotate_right(8);
    s[9] = s[9].wrapping_add(s[13]);
    s[5] = (s[5] ^ s[9]).rotate_right(7);
    // Col 2 (s[2] already holds k2+k6):
    s[2] = s[2].wrapping_add(m[4]);
    s[14] = (s[14] ^ s[2]).rotate_right(16);
    s[10] = s[10].wrapping_add(s[14]);
    s[6] = (s[6] ^ s[10]).rotate_right(12);
    s[2] = s[2].wrapping_add(s[6]).wrapping_add(m[5]);
    s[14] = (s[14] ^ s[2]).rotate_right(8);
    s[10] = s[10].wrapping_add(s[14]);
    s[6] = (s[6] ^ s[10]).rotate_right(7);
    // Col 3 (s[3] already holds k3+k7):
    s[3] = s[3].wrapping_add(m[6]);
    s[15] = (s[15] ^ s[3]).rotate_right(16);
    s[11] = s[11].wrapping_add(s[15]);
    s[7] = (s[7] ^ s[11]).rotate_right(12);
    s[3] = s[3].wrapping_add(s[7]).wrapping_add(m[7]);
    s[15] = (s[15] ^ s[3]).rotate_right(8);
    s[11] = s[11].wrapping_add(s[15]);
    s[7] = (s[7] ^ s[11]).rotate_right(7);
    // Round 0 Diagonals:
    g_round_step!(s, 0, 5, 10, 15, m[8], m[9]);
    g_round_step!(s, 1, 6, 11, 12, m[10], m[11]);
    g_round_step!(s, 2, 7, 8, 13, 0, 0);
    g_round_step!(s, 3, 4, 9, 14, 0, 0);
    round!(1);
    round!(2);
    round!(3);
    round!(4);
    round!(5);
    round!(6);

    [s[0] ^ s[8], s[1] ^ s[9], s[2] ^ s[10], s[3] ^ s[11]]
}

#[inline(always)]
fn use_inplace_climb() -> bool {
    #[cfg(target_arch = "arm")]
    {
        true
    }
    #[cfg(target_arch = "x86_64")]
    {
        !crate::platform::amd_x86()
    }
    #[cfg(not(any(target_arch = "x86_64", target_arch = "arm")))]
    {
        false
    }
}

#[cfg(all(target_arch = "x86_64", target_feature = "sse2"))]
#[inline(always)]
#[allow(clippy::too_many_arguments)]
fn climb_path_inplace(
    prefix: &[u8; 12],
    start_h: u8,
    leaf_index: u64,
    leaf: &[u8; 16],
    siblings: &[[u8; 16]],
    key: &CVWords,
    flags: u8,
    platform: Platform,
) -> [u8; 16] {
    match platform {
        // Sound: `Platform::AVX512` is constructed only after CPUID + XCR0 verify AVX-512F and AVX-512VL.
        Platform::AVX512 => unsafe { x86_simd::climb_path_avx512vl(prefix, start_h, leaf_index, leaf, siblings, key, flags) },
        // Sound: `Platform::SSE41` and `Platform::AVX2` are constructed only after CPUID verifies SSSE3 + SSE4.1.
        Platform::AVX2 | Platform::SSE41 => unsafe { x86_simd::climb_path_sse41(prefix, start_h, leaf_index, leaf, siblings, key, flags) },
    }
}

#[cfg(not(all(target_arch = "x86_64", target_feature = "sse2")))]
#[inline(never)]
#[allow(clippy::too_many_arguments)]
fn climb_path_inplace(
    prefix: &[u8; 12],
    start_h: u8,
    leaf_index: u64,
    leaf: &[u8; 16],
    siblings: &[[u8; 16]],
    key: &CVWords,
    flags: u8,
    platform: Platform,
) -> [u8; 16] {
    if siblings.is_empty() {
        return *leaf;
    }
    let root_flags = flags | ROOT_BLOCK_FLAGS;
    let block_len: u8 = 48;
    let mut block = [0u8; BLOCK_LEN];
    block[..12].copy_from_slice(prefix);
    let mut cur = [
        u32::from_le_bytes([leaf[0], leaf[1], leaf[2], leaf[3]]),
        u32::from_le_bytes([leaf[4], leaf[5], leaf[6], leaf[7]]),
        u32::from_le_bytes([leaf[8], leaf[9], leaf[10], leaf[11]]),
        u32::from_le_bytes([leaf[12], leaf[13], leaf[14], leaf[15]]),
    ];
    let mut node_idx = leaf_index;
    let mut cur_h = start_h;
    for sib in siblings {
        let swap = (node_idx & 1) != 0;
        node_idx >>= 1;
        block[3] = cur_h;
        block[12..16].copy_from_slice(&low_u32(node_idx).to_le_bytes());
        // Branchless word selection (`cmov`/`csel`) keeping `cur` in 32-bit
        // words directly from `cv[0..4]` (no 32->64 store-forwarding stall,
        // and no data-dependent branch on random authentication paths; #641).
        for i in 0..4 {
            let s = u32::from_le_bytes([sib[4 * i], sib[4 * i + 1], sib[4 * i + 2], sib[4 * i + 3]]);
            let c = cur[i];
            block[16 + 4 * i..20 + 4 * i].copy_from_slice(&select_unpredictable(swap, s, c).to_le_bytes());
            block[32 + 4 * i..36 + 4 * i].copy_from_slice(&select_unpredictable(swap, c, s).to_le_bytes());
        }
        let mut cv = *key;
        platform.compress_in_place(&mut cv, &block, block_len, 0, root_flags);
        cur = [cv[0], cv[1], cv[2], cv[3]];
        cur_h = cur_h.wrapping_add(1);
    }
    let mut out = [0u8; 16];
    for (i, &w) in cur.iter().enumerate() {
        out[4 * i..4 * i + 4].copy_from_slice(&w.to_le_bytes());
    }
    out
}

#[inline(never)]
fn climb_path_scalar<const N: usize, const NWORDS: usize, const OUT_WORDS: usize>(
    prefix: &[u8; 12],
    start_h: u8,
    leaf_index: u64,
    leaf: &[u8; N],
    siblings: &[[u8; N]],
    key: &CVWords,
    flags: u8,
) -> [u8; N] {
    const { assert!(N == 16 && NWORDS == 12 && OUT_WORDS == 4) };
    if siblings.is_empty() {
        return *leaf;
    }
    let root_flags = u32::from(flags | ROOT_BLOCK_FLAGS);
    let pfx0_base = u32::from_le_bytes([prefix[0], prefix[1], prefix[2], 0]);
    let pfx1 = u32::from_le_bytes([prefix[4], prefix[5], prefix[6], prefix[7]]);
    let pfx2 = u32::from_le_bytes([prefix[8], prefix[9], prefix[10], prefix[11]]);

    // Hoist level-invariant Round-0 prefix sums and Column 1 half-1 (m[2] = pfx2).
    let k04 = key[0].wrapping_add(key[4]);
    let k26 = key[2].wrapping_add(key[6]);
    let k37 = key[3].wrapping_add(key[7]);
    let r0_a1 = key[1].wrapping_add(key[5]).wrapping_add(pfx2);
    let r0_d1 = r0_a1.rotate_right(16);
    let r0_c1 = IV[1].wrapping_add(r0_d1);
    let r0_b1 = (key[5] ^ r0_c1).rotate_right(12);

    let mut cur = [
        u32::from_le_bytes([leaf[0], leaf[1], leaf[2], leaf[3]]),
        u32::from_le_bytes([leaf[4], leaf[5], leaf[6], leaf[7]]),
        u32::from_le_bytes([leaf[8], leaf[9], leaf[10], leaf[11]]),
        u32::from_le_bytes([leaf[12], leaf[13], leaf[14], leaf[15]]),
    ];

    let mut node_idx = leaf_index;
    let mut cur_h = start_h;
    for sib in siblings {
        let swap = (node_idx & 1) != 0;
        node_idx >>= 1;
        let u = low_u32(node_idx);

        // Pack each 16-byte child into two 64-bit halves so 4 `select_unpredictable`
        // calls lower to branchless `csel`/`cmov` (8 separate 32-bit selects tripped
        // LLVM's select-to-branch threshold and emitted a 50/50 mispredicting `tbz`/`jne`).
        let c0 = u64::from(cur[0]) | (u64::from(cur[1]) << 32);
        let c1 = u64::from(cur[2]) | (u64::from(cur[3]) << 32);
        let s0 = u64::from_le_bytes([sib[0], sib[1], sib[2], sib[3], sib[4], sib[5], sib[6], sib[7]]);
        let s1 = u64::from_le_bytes([sib[8], sib[9], sib[10], sib[11], sib[12], sib[13], sib[14], sib[15]]);
        let l0 = select_unpredictable(swap, s0, c0);
        let l1 = select_unpredictable(swap, s1, c1);
        let r0 = select_unpredictable(swap, c0, s0);
        let r1 = select_unpredictable(swap, c1, s1);

        let m = [
            pfx0_base | (u32::from(cur_h) << 24),
            pfx1,
            pfx2,
            u,
            low_u32(l0),
            low_u32(l0 >> 32),
            low_u32(l1),
            low_u32(l1 >> 32),
            low_u32(r0),
            low_u32(r0 >> 32),
            low_u32(r1),
            low_u32(r1 >> 32),
        ];
        cur = compress_block_trunc16(key, r0_a1, r0_b1, r0_c1, r0_d1, k04, k26, k37, root_flags, &m);
        cur_h = cur_h.wrapping_add(1);
    }

    let mut out = [0u8; N];
    for (i, &w) in cur.iter().enumerate() {
        out[4 * i..4 * i + 4].copy_from_slice(&w.to_le_bytes());
    }
    out
}

#[cfg(all(target_arch = "x86_64", target_feature = "sse2"))]
mod x86_simd {
    use core::arch::x86_64::*;

    use super::{ROOT_BLOCK_FLAGS, SCHED, low_u32};
    use crate::{CVWords, IV};

    const fn mask_for_reg(idx: [usize; 4], reg: usize) -> u8 {
        let mut m = 0u8;
        let mut i = 0;
        while i < 4 {
            if idx[i] < 12 && idx[i] / 4 == reg {
                m |= 1 << i;
            }
            i += 1;
        }
        m
    }

    const fn active_mask(idx: [usize; 4]) -> u8 {
        let mut m = 0u8;
        let mut i = 0;
        while i < 4 {
            if idx[i] < 12 {
                m |= 1 << i;
            }
            i += 1;
        }
        m
    }

    const fn shuf_imm_for_reg(idx: [usize; 4], reg: usize) -> i32 {
        let mut imm = 0i32;
        let mut i = 0;
        while i < 4 {
            let lane = if idx[i] < 12 && idx[i] / 4 == reg {
                match idx[i] % 4 {
                    0 => 0,
                    1 => 1,
                    2 => 2,
                    _ => 3,
                }
            } else {
                0
            };
            imm |= lane << (2 * i);
            i += 1;
        }
        imm
    }

    macro_rules! add_msg_avx512vl {
        ($v0:expr, $m0:expr, $m1:expr, $m2:expr, $idx:expr) => {{
            const IDX: [usize; 4] = $idx;
            const M0: u8 = mask_for_reg(IDX, 0);
            const M1: u8 = mask_for_reg(IDX, 1);
            const M2: u8 = mask_for_reg(IDX, 2);
            const ACTIVE: u8 = active_mask(IDX);
            const IMM0: i32 = shuf_imm_for_reg(IDX, 0);
            const IMM1: i32 = shuf_imm_for_reg(IDX, 1);
            const IMM2: i32 = shuf_imm_for_reg(IDX, 2);

            let mut msg = _mm_undefined_si128();
            let mut started = false;
            if M0 != 0 {
                msg = if !started {
                    started = true;
                    if IMM0 == 0xE4 { $m0 } else { _mm_shuffle_epi32::<IMM0>($m0) }
                } else {
                    _mm_mask_shuffle_epi32::<IMM0>(msg, M0, $m0)
                };
            }
            if M1 != 0 {
                msg = if !started {
                    started = true;
                    if IMM1 == 0xE4 { $m1 } else { _mm_shuffle_epi32::<IMM1>($m1) }
                } else {
                    _mm_mask_shuffle_epi32::<IMM1>(msg, M1, $m1)
                };
            }
            if M2 != 0 {
                msg = if !started { if IMM2 == 0xE4 { $m2 } else { _mm_shuffle_epi32::<IMM2>($m2) } } else { _mm_mask_shuffle_epi32::<IMM2>(msg, M2, $m2) };
            }
            if ACTIVE == 0xF { _mm_add_epi32($v0, msg) } else { _mm_mask_add_epi32($v0, ACTIVE, $v0, msg) }
        }};
    }

    macro_rules! half_round_avx512vl {
        ($v0:expr, $v1:expr, $v2:expr, $v3:expr, $m0:expr, $m1:expr, $m2:expr, $x:expr, $y:expr) => {{
            $v0 = add_msg_avx512vl!($v0, $m0, $m1, $m2, $x);
            $v0 = _mm_add_epi32($v0, $v1);
            $v3 = _mm_ror_epi32::<16>(_mm_xor_si128($v3, $v0));
            $v2 = _mm_add_epi32($v2, $v3);
            $v1 = _mm_ror_epi32::<12>(_mm_xor_si128($v1, $v2));
            $v0 = add_msg_avx512vl!($v0, $m0, $m1, $m2, $y);
            $v0 = _mm_add_epi32($v0, $v1);
            $v3 = _mm_ror_epi32::<8>(_mm_xor_si128($v3, $v0));
            $v2 = _mm_add_epi32($v2, $v3);
            $v1 = _mm_ror_epi32::<7>(_mm_xor_si128($v1, $v2));
        }};
    }

    macro_rules! round_avx512vl {
        ($r:expr, $v0:expr, $v1:expr, $v2:expr, $v3:expr, $m0:expr, $m1:expr, $m2:expr) => {{
            const S: [usize; 16] = SCHED[$r];
            half_round_avx512vl!($v0, $v1, $v2, $v3, $m0, $m1, $m2, [S[0], S[2], S[4], S[6]], [S[1], S[3], S[5], S[7]]);
            $v0 = _mm_shuffle_epi32::<0x93>($v0);
            $v2 = _mm_shuffle_epi32::<0x39>($v2);
            $v3 = _mm_shuffle_epi32::<0x4E>($v3);
            half_round_avx512vl!($v0, $v1, $v2, $v3, $m0, $m1, $m2, [S[14], S[8], S[10], S[12]], [S[15], S[9], S[11], S[13]]);
            $v0 = _mm_shuffle_epi32::<0x39>($v0);
            $v2 = _mm_shuffle_epi32::<0x93>($v2);
            $v3 = _mm_shuffle_epi32::<0x4E>($v3);
        }};
    }

    #[inline(never)]
    #[target_feature(enable = "avx512f,avx512vl")]
    pub(super) fn climb_path_avx512vl(
        prefix: &[u8; 12],
        start_h: u8,
        leaf_index: u64,
        leaf: &[u8; 16],
        siblings: &[[u8; 16]],
        key: &CVWords,
        flags: u8,
    ) -> [u8; 16] {
        if siblings.is_empty() {
            return *leaf;
        }
        let root_flags = u32::from(flags | ROOT_BLOCK_FLAGS);
        let pfx0_base = u32::from_le_bytes([prefix[0], prefix[1], prefix[2], 0]);
        let pfx1 = u32::from_le_bytes([prefix[4], prefix[5], prefix[6], prefix[7]]);
        let pfx2 = u32::from_le_bytes([prefix[8], prefix[9], prefix[10], prefix[11]]);

        let k0 = _mm_set_epi32(key[3].cast_signed(), key[2].cast_signed(), key[1].cast_signed(), key[0].cast_signed());
        let k1 = _mm_set_epi32(key[7].cast_signed(), key[6].cast_signed(), key[5].cast_signed(), key[4].cast_signed());
        let k01 = _mm_add_epi32(k0, k1);
        let iv = _mm_set_epi32(IV[3].cast_signed(), IV[2].cast_signed(), IV[1].cast_signed(), IV[0].cast_signed());
        let r3_init = _mm_set_epi32(root_flags.cast_signed(), 48, 0, 0);
        let m0_base = _mm_set_epi32(0, pfx2.cast_signed(), pfx1.cast_signed(), 0);

        let mut cur = _mm_set_epi32(
            u32::from_le_bytes([leaf[12], leaf[13], leaf[14], leaf[15]]).cast_signed(),
            u32::from_le_bytes([leaf[8], leaf[9], leaf[10], leaf[11]]).cast_signed(),
            u32::from_le_bytes([leaf[4], leaf[5], leaf[6], leaf[7]]).cast_signed(),
            u32::from_le_bytes([leaf[0], leaf[1], leaf[2], leaf[3]]).cast_signed(),
        );
        let mut cur_even = _mm_shuffle_epi32::<0x80>(cur);

        let mut node_idx = leaf_index;
        let mut cur_h = start_h;
        for sib in siblings {
            let swap_mask: __mmask8 = 0u8.wrapping_sub(u8::from((node_idx & 1) != 0));
            node_idx >>= 1;
            let u = low_u32(node_idx);

            let sib_v = _mm_set_epi32(
                u32::from_le_bytes([sib[12], sib[13], sib[14], sib[15]]).cast_signed(),
                u32::from_le_bytes([sib[8], sib[9], sib[10], sib[11]]).cast_signed(),
                u32::from_le_bytes([sib[4], sib[5], sib[6], sib[7]]).cast_signed(),
                u32::from_le_bytes([sib[0], sib[1], sib[2], sib[3]]).cast_signed(),
            );
            let sib_even = _mm_shuffle_epi32::<0x80>(sib_v);
            let m0 = _mm_insert_epi32::<3>(_mm_insert_epi32::<0>(m0_base, (pfx0_base | (u32::from(cur_h) << 24)).cast_signed()), u.cast_signed());
            let m1 = _mm_mask_blend_epi32(swap_mask, cur, sib_v);
            let m2 = _mm_mask_blend_epi32(swap_mask, sib_v, cur);

            // Round 0: k01 = k0 + k1 hoisted across levels; pre-add m0's even words [m0, m2] while cur_even blends with sib_even.
            let k01_lo = _mm_mask_add_epi32(k01, 0b0011, k01, _mm_shuffle_epi32::<0x08>(m0));
            let col_mx_hi = _mm_mask_blend_epi32(swap_mask, cur_even, sib_even);
            let mut v0 = _mm_mask_add_epi32(k01_lo, 0b1100, k01_lo, col_mx_hi);
            let mut v3 = _mm_ror_epi32::<16>(_mm_xor_si128(r3_init, v0));
            let mut v2 = _mm_add_epi32(iv, v3);
            let mut v1 = _mm_ror_epi32::<12>(_mm_xor_si128(k1, v2));
            v0 = add_msg_avx512vl!(v0, m0, m1, m2, [1, 3, 5, 7]);
            v0 = _mm_add_epi32(v0, v1);
            v3 = _mm_ror_epi32::<8>(_mm_xor_si128(v3, v0));
            v2 = _mm_add_epi32(v2, v3);
            v1 = _mm_ror_epi32::<7>(_mm_xor_si128(v1, v2));
            // Round 0 diagonals: diag_mx = [14(0), 8, 10, 12(0)], diag_my = [15(0), 9, 11, 13(0)].
            v0 = _mm_shuffle_epi32::<0x93>(v0);
            v2 = _mm_shuffle_epi32::<0x39>(v2);
            v3 = _mm_shuffle_epi32::<0x4E>(v3);
            half_round_avx512vl!(v0, v1, v2, v3, m0, m1, m2, [14, 8, 10, 12], [15, 9, 11, 13]);
            v0 = _mm_shuffle_epi32::<0x39>(v0);
            v2 = _mm_shuffle_epi32::<0x93>(v2);
            v3 = _mm_shuffle_epi32::<0x4E>(v3);

            round_avx512vl!(1, v0, v1, v2, v3, m0, m1, m2);
            round_avx512vl!(2, v0, v1, v2, v3, m0, m1, m2);
            round_avx512vl!(3, v0, v1, v2, v3, m0, m1, m2);
            round_avx512vl!(4, v0, v1, v2, v3, m0, m1, m2);
            round_avx512vl!(5, v0, v1, v2, v3, m0, m1, m2);

            // Round 6: only `v0 ^ v2` (first 16 bytes) is needed, so skip the final `v1` update and `v3` un-rotate.
            const S6: [usize; 16] = SCHED[6];
            half_round_avx512vl!(v0, v1, v2, v3, m0, m1, m2, [S6[0], S6[2], S6[4], S6[6]], [S6[1], S6[3], S6[5], S6[7]]);
            v0 = _mm_shuffle_epi32::<0x93>(v0);
            v2 = _mm_shuffle_epi32::<0x39>(v2);
            v3 = _mm_shuffle_epi32::<0x4E>(v3);
            v0 = add_msg_avx512vl!(v0, m0, m1, m2, [S6[14], S6[8], S6[10], S6[12]]);
            v0 = _mm_add_epi32(v0, v1);
            v3 = _mm_ror_epi32::<16>(_mm_xor_si128(v3, v0));
            v2 = _mm_add_epi32(v2, v3);
            v1 = _mm_ror_epi32::<12>(_mm_xor_si128(v1, v2));
            v0 = add_msg_avx512vl!(v0, m0, m1, m2, [S6[15], S6[9], S6[11], S6[13]]);
            v0 = _mm_add_epi32(v0, v1);
            v3 = _mm_ror_epi32::<8>(_mm_xor_si128(v3, v0));
            v2 = _mm_add_epi32(v2, v3);

            // v0 (rotated 0x93) has [s3, s0, s1, s2]; v2 (rotated 0x39) has [s9, s10, s11, s8].
            // Produce both `cur = [c0, c1, c2, c3]` and `cur_even = [_, _, c0, c2]` directly in parallel.
            let v0_unrot = _mm_shuffle_epi32::<0x39>(v0);
            let v0_even = _mm_shuffle_epi32::<0xD0>(v0); // lanes [0, 0, 1(s0), 3(s2)]
            let v2_unrot = _mm_shuffle_epi32::<0x93>(v2);
            let v2_even = _mm_shuffle_epi32::<0x70>(v2); // lanes [0, 0, 3(s8), 1(s10)]
            cur = _mm_xor_si128(v0_unrot, v2_unrot);
            cur_even = _mm_xor_si128(v0_even, v2_even);
            cur_h = cur_h.wrapping_add(1);
        }

        let mut out = [0u8; 16];
        out[0..4].copy_from_slice(&_mm_extract_epi32::<0>(cur).cast_unsigned().to_le_bytes());
        out[4..8].copy_from_slice(&_mm_extract_epi32::<1>(cur).cast_unsigned().to_le_bytes());
        out[8..12].copy_from_slice(&_mm_extract_epi32::<2>(cur).cast_unsigned().to_le_bytes());
        out[12..16].copy_from_slice(&_mm_extract_epi32::<3>(cur).cast_unsigned().to_le_bytes());
        out
    }

    const fn blend16_mask(lane_mask: u8) -> i32 {
        let mut m = 0i32;
        if (lane_mask & 1) != 0 {
            m |= 0b0000_0011;
        }
        if (lane_mask & 2) != 0 {
            m |= 0b0000_1100;
        }
        if (lane_mask & 4) != 0 {
            m |= 0b0011_0000;
        }
        if (lane_mask & 8) != 0 {
            m |= 0b1100_0000;
        }
        m
    }

    macro_rules! add_msg_sse41 {
        ($v0:expr, $m0:expr, $m1:expr, $m2:expr, $zero:expr, $idx:expr) => {{
            const IDX: [usize; 4] = $idx;
            const M0: u8 = mask_for_reg(IDX, 0);
            const M1: u8 = mask_for_reg(IDX, 1);
            const M2: u8 = mask_for_reg(IDX, 2);
            const ACTIVE: u8 = active_mask(IDX);
            const IMM0: i32 = shuf_imm_for_reg(IDX, 0);
            const IMM1: i32 = shuf_imm_for_reg(IDX, 1);
            const IMM2: i32 = shuf_imm_for_reg(IDX, 2);
            const B0: i32 = blend16_mask(M0);
            const B1: i32 = blend16_mask(M1);
            const B2: i32 = blend16_mask(M2);

            let mut msg = $zero;
            let mut started = false;
            if M0 != 0 {
                let s0 = if IMM0 == 0xE4 { $m0 } else { _mm_shuffle_epi32::<IMM0>($m0) };
                msg = if !started {
                    started = true;
                    if ACTIVE == M0 && ACTIVE == 0xF { s0 } else { _mm_blend_epi16::<B0>($zero, s0) }
                } else {
                    _mm_blend_epi16::<B0>(msg, s0)
                };
            }
            if M1 != 0 {
                let s1 = if IMM1 == 0xE4 { $m1 } else { _mm_shuffle_epi32::<IMM1>($m1) };
                msg = if !started {
                    started = true;
                    if ACTIVE == M1 && ACTIVE == 0xF { s1 } else { _mm_blend_epi16::<B1>($zero, s1) }
                } else {
                    _mm_blend_epi16::<B1>(msg, s1)
                };
            }
            if M2 != 0 {
                let s2 = if IMM2 == 0xE4 { $m2 } else { _mm_shuffle_epi32::<IMM2>($m2) };
                msg = if !started { if ACTIVE == M2 && ACTIVE == 0xF { s2 } else { _mm_blend_epi16::<B2>($zero, s2) } } else { _mm_blend_epi16::<B2>(msg, s2) };
            }
            _mm_add_epi32($v0, msg)
        }};
    }

    macro_rules! half_round_sse41 {
        ($v0:expr, $v1:expr, $v2:expr, $v3:expr, $m0:expr, $m1:expr, $m2:expr, $zero:expr, $rot16:expr, $rot8:expr, $x:expr, $y:expr) => {{
            $v0 = add_msg_sse41!($v0, $m0, $m1, $m2, $zero, $x);
            $v0 = _mm_add_epi32($v0, $v1);
            $v3 = _mm_shuffle_epi8(_mm_xor_si128($v3, $v0), $rot16);
            $v2 = _mm_add_epi32($v2, $v3);
            let t = _mm_xor_si128($v1, $v2);
            $v1 = _mm_or_si128(_mm_srli_epi32::<12>(t), _mm_slli_epi32::<20>(t));
            $v0 = add_msg_sse41!($v0, $m0, $m1, $m2, $zero, $y);
            $v0 = _mm_add_epi32($v0, $v1);
            $v3 = _mm_shuffle_epi8(_mm_xor_si128($v3, $v0), $rot8);
            $v2 = _mm_add_epi32($v2, $v3);
            let t = _mm_xor_si128($v1, $v2);
            $v1 = _mm_or_si128(_mm_srli_epi32::<7>(t), _mm_slli_epi32::<25>(t));
        }};
    }

    macro_rules! round_sse41 {
        ($r:expr, $v0:expr, $v1:expr, $v2:expr, $v3:expr, $m0:expr, $m1:expr, $m2:expr, $zero:expr, $rot16:expr, $rot8:expr) => {{
            const S: [usize; 16] = SCHED[$r];
            half_round_sse41!($v0, $v1, $v2, $v3, $m0, $m1, $m2, $zero, $rot16, $rot8, [S[0], S[2], S[4], S[6]], [S[1], S[3], S[5], S[7]]);
            $v0 = _mm_shuffle_epi32::<0x93>($v0);
            $v2 = _mm_shuffle_epi32::<0x39>($v2);
            $v3 = _mm_shuffle_epi32::<0x4E>($v3);
            half_round_sse41!($v0, $v1, $v2, $v3, $m0, $m1, $m2, $zero, $rot16, $rot8, [S[14], S[8], S[10], S[12]], [S[15], S[9], S[11], S[13]]);
            $v0 = _mm_shuffle_epi32::<0x39>($v0);
            $v2 = _mm_shuffle_epi32::<0x93>($v2);
            $v3 = _mm_shuffle_epi32::<0x4E>($v3);
        }};
    }

    #[inline(never)]
    #[target_feature(enable = "ssse3,sse4.1")]
    pub(super) fn climb_path_sse41(
        prefix: &[u8; 12],
        start_h: u8,
        leaf_index: u64,
        leaf: &[u8; 16],
        siblings: &[[u8; 16]],
        key: &CVWords,
        flags: u8,
    ) -> [u8; 16] {
        if siblings.is_empty() {
            return *leaf;
        }
        let root_flags = u32::from(flags | ROOT_BLOCK_FLAGS);
        let pfx0_base = u32::from_le_bytes([prefix[0], prefix[1], prefix[2], 0]);
        let pfx1 = u32::from_le_bytes([prefix[4], prefix[5], prefix[6], prefix[7]]);
        let pfx2 = u32::from_le_bytes([prefix[8], prefix[9], prefix[10], prefix[11]]);

        let zero = _mm_setzero_si128();
        let rot16 = _mm_setr_epi8(2, 3, 0, 1, 6, 7, 4, 5, 10, 11, 8, 9, 14, 15, 12, 13);
        let rot8 = _mm_setr_epi8(1, 2, 3, 0, 5, 6, 7, 4, 9, 10, 11, 8, 13, 14, 15, 12);
        let k0 = _mm_set_epi32(key[3].cast_signed(), key[2].cast_signed(), key[1].cast_signed(), key[0].cast_signed());
        let k1 = _mm_set_epi32(key[7].cast_signed(), key[6].cast_signed(), key[5].cast_signed(), key[4].cast_signed());
        let k01 = _mm_add_epi32(k0, k1);
        let iv = _mm_set_epi32(IV[3].cast_signed(), IV[2].cast_signed(), IV[1].cast_signed(), IV[0].cast_signed());
        let r3_init = _mm_set_epi32(root_flags.cast_signed(), 48, 0, 0);
        let m0_base = _mm_set_epi32(0, pfx2.cast_signed(), pfx1.cast_signed(), 0);

        let mut cur = _mm_set_epi32(
            u32::from_le_bytes([leaf[12], leaf[13], leaf[14], leaf[15]]).cast_signed(),
            u32::from_le_bytes([leaf[8], leaf[9], leaf[10], leaf[11]]).cast_signed(),
            u32::from_le_bytes([leaf[4], leaf[5], leaf[6], leaf[7]]).cast_signed(),
            u32::from_le_bytes([leaf[0], leaf[1], leaf[2], leaf[3]]).cast_signed(),
        );

        let mut node_idx = leaf_index;
        let mut cur_h = start_h;
        for sib in siblings {
            let swap = (node_idx & 1) != 0;
            node_idx >>= 1;
            let u = low_u32(node_idx);
            let swap_v = _mm_set1_epi32(if swap { -1 } else { 0 });

            let sib_v = _mm_set_epi32(
                u32::from_le_bytes([sib[12], sib[13], sib[14], sib[15]]).cast_signed(),
                u32::from_le_bytes([sib[8], sib[9], sib[10], sib[11]]).cast_signed(),
                u32::from_le_bytes([sib[4], sib[5], sib[6], sib[7]]).cast_signed(),
                u32::from_le_bytes([sib[0], sib[1], sib[2], sib[3]]).cast_signed(),
            );
            let m0 = _mm_insert_epi32::<3>(_mm_insert_epi32::<0>(m0_base, (pfx0_base | (u32::from(cur_h) << 24)).cast_signed()), u.cast_signed());
            let m1 = _mm_blendv_epi8(cur, sib_v, swap_v);
            let m2 = _mm_blendv_epi8(sib_v, cur, swap_v);

            // Round 0: k01 = k0 + k1 hoisted.
            let mut v0 = add_msg_sse41!(k01, m0, m1, m2, zero, [0, 2, 4, 6]);
            let mut v3 = _mm_shuffle_epi8(_mm_xor_si128(r3_init, v0), rot16);
            let mut v2 = _mm_add_epi32(iv, v3);
            let t = _mm_xor_si128(k1, v2);
            let mut v1 = _mm_or_si128(_mm_srli_epi32::<12>(t), _mm_slli_epi32::<20>(t));
            v0 = add_msg_sse41!(v0, m0, m1, m2, zero, [1, 3, 5, 7]);
            v0 = _mm_add_epi32(v0, v1);
            v3 = _mm_shuffle_epi8(_mm_xor_si128(v3, v0), rot8);
            v2 = _mm_add_epi32(v2, v3);
            let t = _mm_xor_si128(v1, v2);
            v1 = _mm_or_si128(_mm_srli_epi32::<7>(t), _mm_slli_epi32::<25>(t));
            v0 = _mm_shuffle_epi32::<0x93>(v0);
            v2 = _mm_shuffle_epi32::<0x39>(v2);
            v3 = _mm_shuffle_epi32::<0x4E>(v3);
            half_round_sse41!(v0, v1, v2, v3, m0, m1, m2, zero, rot16, rot8, [14, 8, 10, 12], [15, 9, 11, 13]);
            v0 = _mm_shuffle_epi32::<0x39>(v0);
            v2 = _mm_shuffle_epi32::<0x93>(v2);
            v3 = _mm_shuffle_epi32::<0x4E>(v3);

            round_sse41!(1, v0, v1, v2, v3, m0, m1, m2, zero, rot16, rot8);
            round_sse41!(2, v0, v1, v2, v3, m0, m1, m2, zero, rot16, rot8);
            round_sse41!(3, v0, v1, v2, v3, m0, m1, m2, zero, rot16, rot8);
            round_sse41!(4, v0, v1, v2, v3, m0, m1, m2, zero, rot16, rot8);
            round_sse41!(5, v0, v1, v2, v3, m0, m1, m2, zero, rot16, rot8);

            // Round 6: only `v0 ^ v2` is needed.
            const S6: [usize; 16] = SCHED[6];
            half_round_sse41!(v0, v1, v2, v3, m0, m1, m2, zero, rot16, rot8, [S6[0], S6[2], S6[4], S6[6]], [S6[1], S6[3], S6[5], S6[7]]);
            v0 = _mm_shuffle_epi32::<0x93>(v0);
            v2 = _mm_shuffle_epi32::<0x39>(v2);
            v3 = _mm_shuffle_epi32::<0x4E>(v3);
            v0 = add_msg_sse41!(v0, m0, m1, m2, zero, [S6[14], S6[8], S6[10], S6[12]]);
            v0 = _mm_add_epi32(v0, v1);
            v3 = _mm_shuffle_epi8(_mm_xor_si128(v3, v0), rot16);
            v2 = _mm_add_epi32(v2, v3);
            let t = _mm_xor_si128(v1, v2);
            v1 = _mm_or_si128(_mm_srli_epi32::<12>(t), _mm_slli_epi32::<20>(t));
            v0 = add_msg_sse41!(v0, m0, m1, m2, zero, [S6[15], S6[9], S6[11], S6[13]]);
            v0 = _mm_add_epi32(v0, v1);
            v3 = _mm_shuffle_epi8(_mm_xor_si128(v3, v0), rot8);
            v2 = _mm_add_epi32(v2, v3);

            cur = _mm_xor_si128(_mm_shuffle_epi32::<0x39>(v0), _mm_shuffle_epi32::<0x93>(v2));
            cur_h = cur_h.wrapping_add(1);
        }

        let mut out = [0u8; 16];
        out[0..4].copy_from_slice(&_mm_extract_epi32::<0>(cur).cast_unsigned().to_le_bytes());
        out[4..8].copy_from_slice(&_mm_extract_epi32::<1>(cur).cast_unsigned().to_le_bytes());
        out[8..12].copy_from_slice(&_mm_extract_epi32::<2>(cur).cast_unsigned().to_le_bytes());
        out[12..16].copy_from_slice(&_mm_extract_epi32::<3>(cur).cast_unsigned().to_le_bytes());
        out
    }
}

/// Climb `siblings.len()` Merkle levels of 16-byte nodes (`48 B -> 16 B` per level).
#[allow(clippy::too_many_arguments)]
pub(crate) fn hash_merkle_path_16_on(
    prefix: &[u8; 12],
    start_h: u8,
    leaf_index: u64,
    leaf: &[u8; 16],
    siblings: &[[u8; 16]],
    key: &CVWords,
    flags: u8,
    platform: Platform,
) -> [u8; 16] {
    if use_inplace_climb() {
        climb_path_inplace(prefix, start_h, leaf_index, leaf, siblings, key, flags, platform)
    } else {
        climb_path_scalar::<16, 12, 4>(prefix, start_h, leaf_index, leaf, siblings, key, flags)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{DERIVE_KEY_MATERIAL, KEYED_HASH};

    fn test_platforms(detected: Platform) -> ([Platform; 3], usize) {
        #[cfg(target_arch = "x86_64")]
        {
            match detected {
                Platform::AVX512 => ([Platform::SSE41, Platform::AVX2, Platform::AVX512], 3),
                Platform::AVX2 => ([Platform::SSE41, Platform::AVX2, Platform::AVX2], 2),
                Platform::SSE41 => ([Platform::SSE41, Platform::SSE41, Platform::SSE41], 1),
            }
        }
        #[cfg(not(target_arch = "x86_64"))]
        {
            ([detected, detected, detected], 1)
        }
    }

    #[test]
    fn scalar_and_inplace_climbs_agree_across_modes_and_boundaries() {
        crate::initialize();
        let platform = Platform::detect();
        let (plat_buf, plat_n) = test_platforms(platform);
        let platforms = &plat_buf[..plat_n];
        let key: CVWords = [0x1111_2222, 0x3333_4444, 0x5555_6666, 0x7777_8888, 0x9999_aaaa, 0xbbbb_cccc, 0xdddd_eeee, 0xffff_0001];
        let prefix = *b"merkle-node0";
        let l16 = [0x13u8; 16];
        let s16: [[u8; 16]; 14] = core::array::from_fn(|i| [u8::try_from(0x20 + i).unwrap(); 16]);

        for flags in [0u8, KEYED_HASH, DERIVE_KEY_MATERIAL] {
            for start_h in [0u8, 7, 254, 255] {
                for leaf_index in [0u64, 1, 0x1_0000_0001, 0xAAAA_AAAA_5555_5555, u64::MAX] {
                    for h in [0usize, 1, 7, 14] {
                        let want = climb_path_scalar::<16, 12, 4>(&prefix, start_h, leaf_index, &l16, &s16[..h], &key, flags);
                        for &p in platforms {
                            assert_eq!(climb_path_inplace(&prefix, start_h, leaf_index, &l16, &s16[..h], &key, flags, p), want);
                        }
                    }
                }
            }
        }

        // Verify 35- and 42-level climbs with unpredictable mixed bit patterns
        // against direct serial 48-byte block hashing (#641).
        let sibs42: [[u8; 16]; 42] = core::array::from_fn(|i| [u8::try_from((i * 37) & 0xff).unwrap(); 16]);
        for &(h, leaf_index) in &[(35usize, 0x9e37_79b9_7f4a_7c15u64), (42, 0xd1b5_4a32_d192_ed03u64)] {
            let mut want = l16;
            let mut idx = leaf_index;
            for (level, sib) in sibs42[..h].iter().enumerate() {
                let swap = (idx & 1) != 0;
                idx >>= 1;
                let mut msg = [0u8; 48];
                msg[..12].copy_from_slice(&prefix);
                msg[3] = u8::try_from(level).unwrap();
                msg[12..16].copy_from_slice(&low_u32(idx).to_le_bytes());
                if swap {
                    msg[16..32].copy_from_slice(sib);
                    msg[32..48].copy_from_slice(&want);
                } else {
                    msg[16..32].copy_from_slice(&want);
                    msg[32..48].copy_from_slice(sib);
                }
                let digest = crate::hash_serial_on(&msg, &key, 0, platform);
                want.copy_from_slice(&digest.as_bytes()[..16]);
            }
            assert_eq!(climb_path_scalar::<16, 12, 4>(&prefix, 0, leaf_index, &l16, &sibs42[..h], &key, 0), want);
            for &p in platforms {
                assert_eq!(climb_path_inplace(&prefix, 0, leaf_index, &l16, &sibs42[..h], &key, 0, p), want);
            }
        }
    }
}
