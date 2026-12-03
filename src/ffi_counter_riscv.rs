//! RISC-V Tier 2 counter backend (#598): no wide groups yet — every counter
//! is handled by the caller's serial tail over the scalar compression kernel.

use super::FindHitCtx;
use crate::{BLOCK_LEN, CVWords, OUT_LEN, platform::Platform};

pub(super) fn hash_counter_groups<const OUT: usize>(
    _tmpl_words: &[u32; 16],
    _blen_u8: u8,
    _counter_word: usize,
    _start: u32,
    _key: &CVWords,
    _root_flags: u8,
    _out: &mut [[u8; OUT]],
    _platform: Platform,
) -> usize {
    0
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
