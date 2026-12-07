//! RISC-V Tier 2 counter backend (#598): no wide groups yet — every counter
//! is handled by the caller's serial tail over the scalar compression kernel.

use super::FindHitCtx;
use crate::{BLOCK_LEN, CVWords, OUT_LEN, platform::Platform};

pub(super) fn hash_counter_groups<const OUT: usize>(
    tmpl_words: &[u32; 16],
    blen_u8: u8,
    counter_word: usize,
    start: u32,
    key: &CVWords,
    root_flags: u8,
    out: &mut [[u8; OUT]],
    _platform: Platform,
) -> usize {
    #[cfg(all(target_arch = "arm", blake3_cortex_m_mve))]
    {
        crate::cortex_m::hash_counter_groups_mve::<OUT>(tmpl_words, blen_u8, counter_word, start, key, root_flags, out)
    }
    #[cfg(not(all(target_arch = "arm", blake3_cortex_m_mve)))]
    {
        let _ = (tmpl_words, blen_u8, counter_word, start, key, root_flags, out);
        0
    }
}

pub(super) fn find_counter_groups(
    _tmpl_words: &[u32; 16],
    _ctx: &FindHitCtx<'_>,
    _start: u32,
    _count: u64,
    _block: &mut [u8; BLOCK_LEN],
    _matches: &mut [(u32, [u8; OUT_LEN])],
    _found: &mut usize,
) -> u64 {
    0
}
