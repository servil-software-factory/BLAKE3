//! RISC-V Tier 2 chain backend (#598): no wide groups yet — every group is
//! handled by the caller's serial tail over the scalar compression kernel.

use crate::{CVWords, platform::Platform};

pub(super) const PAD_SIMD_MIN: usize = 2;

#[inline]
pub(super) fn varlen_lane_width(_platform: Platform, _active_count: usize, _total_work: u64) -> usize {
    1
}

#[inline]
pub(super) unsafe fn try_hash_chains_varlen_slice(
    _init: &[[u8; 32]],
    _steps: &[u32],
    _key: &CVWords,
    _rflags: u32,
    _out: &mut [[u8; 16]],
    _platform: Platform,
) -> bool {
    false
}

#[inline]
pub(super) unsafe fn try_hash_chains_varlen_wave(
    _init: &[[u8; 32]],
    _steps: &[u32],
    _order: &[usize],
    _total_work: u64,
    _key: &CVWords,
    _rflags: u32,
    _out: &mut [[u8; 16]],
    _platform: Platform,
) -> bool {
    false
}

pub(super) fn hash_chain_groups(_init: &[[u8; 32]], _steps: u32, _key: &CVWords, _rflags: u32, _out: &mut [[u8; 16]], _platform: Platform) -> usize {
    0
}
