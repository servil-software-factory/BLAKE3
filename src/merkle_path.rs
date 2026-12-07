//! Zero-copy, zero-`unsafe`, zero-word-pruned Merkle authentication-path climb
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

use crate::{BLOCK_LEN, CHUNK_END, CHUNK_START, CVWords, IV, Platform, ROOT};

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

#[inline(never)]
#[allow(clippy::too_many_arguments)]
fn climb_path_inplace<const N: usize>(
    prefix: &[u8; 12],
    start_h: u8,
    leaf_index: u64,
    leaf: &[u8; N],
    siblings: &[[u8; N]],
    key: &CVWords,
    flags: u8,
    platform: Platform,
) -> [u8; N] {
    const { assert!(N == 16) };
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
    let mut out = [0u8; N];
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
        climb_path_inplace::<16>(prefix, start_h, leaf_index, leaf, siblings, key, flags, platform)
    } else {
        climb_path_scalar::<16, 12, 4>(prefix, start_h, leaf_index, leaf, siblings, key, flags)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{DERIVE_KEY_MATERIAL, KEYED_HASH};

    #[test]
    fn scalar_and_inplace_climbs_agree_across_modes_and_boundaries() {
        crate::initialize();
        let platform = Platform::detect();
        let key: CVWords = [0x1111_2222, 0x3333_4444, 0x5555_6666, 0x7777_8888, 0x9999_aaaa, 0xbbbb_cccc, 0xdddd_eeee, 0xffff_0001];
        let prefix = *b"merkle-node0";
        let l16 = [0x13u8; 16];
        let s16: [[u8; 16]; 14] = core::array::from_fn(|i| [u8::try_from(0x20 + i).unwrap(); 16]);

        for flags in [0u8, KEYED_HASH, DERIVE_KEY_MATERIAL] {
            for start_h in [0u8, 7, 254, 255] {
                for leaf_index in [0u64, 1, 0x1_0000_0001, 0xAAAA_AAAA_5555_5555, u64::MAX] {
                    for h in [0usize, 1, 7, 14] {
                        assert_eq!(
                            climb_path_scalar::<16, 12, 4>(&prefix, start_h, leaf_index, &l16, &s16[..h], &key, flags),
                            climb_path_inplace::<16>(&prefix, start_h, leaf_index, &l16, &s16[..h], &key, flags, platform)
                        );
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
            assert_eq!(climb_path_inplace::<16>(&prefix, 0, leaf_index, &l16, &sibs42[..h], &key, 0, platform), want);
        }
    }
}
