//! Tier 2 counter backend (#598/#616/#631): dispatches to Cortex-M Helium MVE
//! or RISC-V RVV 1.0 (Zve32x/Zvkb) when active, otherwise leaves every counter
//! to the caller's serial tail over the scalar compression kernel.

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
    platform: Platform,
) -> usize {
    #[cfg(target_arch = "riscv64")]
    if matches!(platform, Platform::RiscvZve32x | Platform::RiscvZvkb) {
        // Sound: `Platform::RiscvZve32x`/`RiscvZvkb` verified RVV (+Zvkb) and VLEN >= 128.
        return unsafe {
            crate::riscv::hash_counter_groups_rvv::<OUT>(
                tmpl_words,
                blen_u8,
                counter_word,
                start,
                key,
                root_flags,
                out,
                matches!(platform, Platform::RiscvZvkb),
            )
        };
    }
    #[cfg(all(target_arch = "arm", blake3_cortex_m_mve))]
    {
        let _ = platform;
        return crate::cortex_m::hash_counter_groups_mve::<OUT>(tmpl_words, blen_u8, counter_word, start, key, root_flags, out);
    }
    #[allow(unreachable_code)]
    {
        let _ = (tmpl_words, blen_u8, counter_word, start, key, root_flags, out, platform);
        0
    }
}

pub(super) fn find_counter_groups(
    tmpl_words: &[u32; 16],
    ctx: &FindHitCtx<'_>,
    start: u32,
    count: u64,
    _block: &mut [u8; BLOCK_LEN],
    matches: &mut [(u32, [u8; OUT_LEN])],
    found: &mut usize,
) -> u64 {
    #[cfg(target_arch = "riscv64")]
    if matches!(ctx.platform, Platform::RiscvZve32x | Platform::RiscvZvkb) {
        // Sound: `Platform::RiscvZve32x`/`RiscvZvkb` verified RVV (+Zvkb) and VLEN >= 128.
        return unsafe {
            crate::riscv::find_counter_groups_rvv(
                tmpl_words,
                ctx.blen_u8,
                ctx.counter_word,
                start,
                count,
                ctx.mask,
                ctx.target,
                ctx.key,
                ctx.root_flags,
                matches,
                found,
                matches!(ctx.platform, Platform::RiscvZvkb),
            )
        };
    }
    let _ = (tmpl_words, ctx, start, count, matches, found);
    0
}
