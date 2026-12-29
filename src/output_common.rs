//! Shared 24-byte descriptor, eligibility check, and startup fixture for the
//! independent counter-zero compression kernels (`ffi_output` on x86-64 and
//! `ffi_output_aarch64` on AArch64).

use crate::OUT_LEN;
use crate::{BLOCK_LEN, CHUNK_END, CHUNK_START, Hasher, ROOT};

pub(crate) const FINALIZE_BATCH: usize = 128;

/// Minimum remaining messages to pad a 16-lane AVX-512 `output16` call instead
/// of `output8` + scalar.
pub(crate) const PAD16_MIN: usize = 9;
/// Minimum remaining one-block or short-last-block messages to pad an 8-lane
/// independent-output call (`output8` on x86-64, `neon_output8` on AArch64)
/// instead of running serial compression.
pub(crate) const PAD8_MIN: usize = 4;

const _: () = assert!(FINALIZE_BATCH <= u8::MAX as usize);

/// Partition `count` items across `width`-lane (`16` on AVX-512, `8` on AVX2 /
/// AArch64 NEON) full and padded output groups, calling `run(start, len, lane_width)`
/// for each group (`lane_width` in `{8, 16}`, `1 <= len <= lane_width`) and
/// returning the total number of items dispatched (leaving `0..4` trailing
/// items for serial fallback when `width > 0`, or `count` when `width == 0`).
#[inline]
pub(crate) fn for_each_output_group(count: usize, width: usize, mut run: impl FnMut(usize, usize, usize)) -> usize {
    if width == 0 {
        return 0;
    }
    let groups = count / width;
    for g in 0..groups {
        run(g * width, width, width);
    }
    let done = groups * width;
    let rem = count - done;
    if rem < PAD8_MIN {
        return done;
    }
    // `rem >= 9` is reachable only when `width == 16` (`rem < width`).
    run(done, rem, if rem >= PAD16_MIN { 16 } else { 8 });
    count
}

#[derive(Clone, Copy)]
#[repr(C)]
pub(crate) struct Input<'a> {
    pub(crate) block: &'a [u8; BLOCK_LEN],
    pub(crate) cv: &'a [u32; 8],
    pub(crate) len: u8,
    pub(crate) flags: u8,
    pub(crate) _pad: [u8; 6],
}

impl<'a> Input<'a> {
    #[inline(always)]
    pub(crate) const fn new(block: &'a [u8; BLOCK_LEN], cv: &'a [u32; 8], len: u8, flags: u8) -> Self {
        Self { block, cv, len, flags, _pad: [0; 6] }
    }
}

const _: () = {
    assert!(core::mem::size_of::<Input<'static>>() == 24);
    assert!(core::mem::offset_of!(Input<'static>, block) == 0);
    assert!(core::mem::offset_of!(Input<'static>, cv) == 8);
    assert!(core::mem::offset_of!(Input<'static>, len) == 16);
    assert!(core::mem::offset_of!(Input<'static>, flags) == 17);
    assert!(core::mem::offset_of!(Input<'static>, _pad) == 18);
};

/// A whole message whose root is one compression away: still in its first
/// chunk, with no staged suffix or stacked subtree, its final block already
/// padded by `ChunkState` (a turn's messages, `update_each`); or a block or
/// less waiting in the stage, padded there (`Stage::first_block`). Other
/// states keep `Hasher`'s existing finalization path.
pub(crate) fn input(hasher: &Hasher) -> Option<Input<'_>> {
    let c = hasher.chunk_state();
    // Its first chunk, from the message's start: the counter counts every
    // chunk finished since chunk zero.
    if c.chunk_counter() != 0 {
        return None;
    }
    let staged = hasher.staged_len();
    if staged == 0 {
        let (block, cv, len, flags) = c.output_parts();
        return Some(Input::new(block, cv, len, flags + ROOT));
    }
    const WHOLE_ROOT_FLAGS: u8 = CHUNK_START + CHUNK_END + ROOT;
    // Staged bytes behind a chunk state that holds none: the whole message.
    (staged <= BLOCK_LEN && c.count() == 0)
        .then(|| Input::new(hasher.stage_first_block(), c.cv(), u8::try_from(staged).expect("staged length <= 64"), hasher.domain().flags() + WHOLE_ROOT_FLAGS))
}

/// Zero-cost descriptor over one level of `held_groups` parent inputs (`16 >> (depth + 1)`
/// parents per staged message), eliminating indirect `dyn Fn` dispatch in hot SIMD loops.
#[derive(Clone, Copy)]
pub(crate) struct HeldParents<'a> {
    hashers: &'a [Hasher],
    held: &'a [usize],
    level: &'a [[u8; OUT_LEN]],
    per_message: usize,
    count: usize,
}

impl<'a> HeldParents<'a> {
    #[inline(always)]
    pub(crate) fn len(&self) -> usize {
        self.count
    }

    #[inline(always)]
    pub(crate) fn get(&self, j: usize) -> Input<'a> {
        let h = &self.hashers[self.held[j / self.per_message]];
        let domain = h.domain();
        Input::new(
            self.level.as_flattened()[j * BLOCK_LEN..(j + 1) * BLOCK_LEN].try_into().unwrap(),
            domain.key(),
            u8::try_from(BLOCK_LEN).unwrap(),
            domain.flags() | crate::PARENT,
        )
    }
}

/// Shared 3-or-4-level parent-node reduction and commit driver for `held_groups` on
/// x86-64 and AArch64. `level` holds the `16 * held.len()` leaf CVs; `simd_level`
/// hashes a prefix `0..done` of each level's parent inputs into `next` and returns
/// `done`, while any trailing `done..count` parents fall back to
/// `scalar_platform.compress_in_place`. Delegates to `each::reduce_held_parents_with`
/// so all-first-group tiles skip the final parent layer.
#[inline(always)]
pub(crate) fn reduce_held_parents<'a>(
    hashers: &mut [Hasher],
    held: &[usize],
    level: &'a mut [[u8; OUT_LEN]],
    next: &'a mut [[u8; OUT_LEN]],
    scalar_platform: crate::platform::Platform,
    mut simd_level: impl FnMut(HeldParents<'_>, &mut [[u8; OUT_LEN]]) -> usize,
) {
    crate::each::reduce_held_parents_with(hashers, held, level, next, |hashers, per_message, src, dst| {
        let count = dst.len();
        let parents = HeldParents { hashers, held, level: src, per_message, count };
        let done = simd_level(parents, dst);
        for (j, out) in dst.iter_mut().enumerate().skip(done) {
            let inp = parents.get(j);
            let mut cv = *inp.cv;
            scalar_platform.compress_in_place(&mut cv, inp.block, inp.len, 0, inp.flags);
            *out = crate::hasher::le_bytes(&cv);
        }
    });
}

/// Shared `hash_by_blocks` batch finalizer for staged single-chunk plain messages
/// in a `FINALIZE_BATCH` window (used by both x86-64 and AArch64 `finalize_each`).
#[inline(always)]
pub(crate) fn finalize_staged_plain_by_blocks(hashers: &[&mut Hasher], indices: &[u8], o_chunk: &mut [[u8; OUT_LEN]], platform: crate::platform::Platform) {
    for part in indices.chunks(crate::each::BY_BLOCKS_AT_ONCE) {
        let bytes: crate::stack_vec::StackVec<&[u8], { crate::each::BY_BLOCKS_AT_ONCE }> =
            part.iter().map(|&k| hashers[usize::from(k)].staged_bytes()).collect();
        let mut digests = [[0u8; OUT_LEN]; crate::each::BY_BLOCKS_AT_ONCE];
        crate::each::hash_by_blocks(&bytes, crate::IV, 0, &mut digests[..part.len()], platform);
        for (&k, digest) in part.iter().zip(&digests) {
            o_chunk[usize::from(k)] = *digest;
        }
    }
}

/// Hash `count` independent single-block (`0..=64` B) messages, each under its
/// own prepared [`crate::throughput::TreeHasher`] (`key` and `flags` may differ
/// per lane without ever comparing keys), using the target's independent-CV
/// output kernels (`output16`/`output8` on x86-64, `neon_output8` on AArch64).
/// Returns how many digests were written (leaving `0..4` trailing items for
/// serial fallback).
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub(crate) fn hash_independent_one_block<'a>(
    count: usize,
    tree: impl Fn(usize) -> &'a crate::throughput::TreeHasher,
    input: impl Fn(usize) -> &'a [u8],
    mut output: impl FnMut(usize, [u8; OUT_LEN]),
    platform: crate::platform::Platform,
) -> usize {
    fn run_tile<'b>(
        platform: crate::platform::Platform,
        lane_width: usize,
        start: usize,
        n: usize,
        make: impl Fn(usize) -> Input<'b>,
        output: &mut impl FnMut(usize, [u8; OUT_LEN]),
    ) {
        if lane_width == 16 {
            let mut buf = [[0u8; OUT_LEN]; 16];
            crate::ffi_output::hash_padded_group_into::<16>(platform, n, make, &mut buf);
            for (j, digest) in buf[..n].iter().enumerate() {
                output(start + j, *digest);
            }
        } else {
            let mut buf = [[0u8; OUT_LEN]; 8];
            crate::ffi_output::hash_padded_group_into::<8>(platform, n, make, &mut buf);
            for (j, digest) in buf[..n].iter().enumerate() {
                output(start + j, *digest);
            }
        }
    }
    const ROOT_FLAGS: u8 = CHUNK_START | CHUNK_END | ROOT;
    let width = crate::ffi_output::lanes(platform);
    for_each_output_group(count, width, |start, n, lane_width| {
        let all_full = (0..n).all(|j| input(start + j).len() == BLOCK_LEN);
        if all_full {
            run_tile(
                platform,
                lane_width,
                start,
                n,
                |j| {
                    let d = tree(start + j).domain();
                    let block: &[u8; BLOCK_LEN] = input(start + j).try_into().unwrap();
                    Input::new(block, d.key(), BLOCK_LEN as u8, d.flags() | ROOT_FLAGS)
                },
                &mut output,
            );
        } else {
            let mut pad = [[0u8; BLOCK_LEN]; 16];
            let mut lens = [0u8; 16];
            for j in 0..n {
                let msg = input(start + j);
                assert!(msg.len() <= BLOCK_LEN, "an independent short message fits in one block");
                pad[j][..msg.len()].copy_from_slice(msg);
                lens[j] = msg.len() as u8;
            }
            run_tile(
                platform,
                lane_width,
                start,
                n,
                |j| {
                    let d = tree(start + j).domain();
                    Input::new(&pad[j], d.key(), lens[j], d.flags() | ROOT_FLAGS)
                },
                &mut output,
            );
        }
    })
}

/// Hash one single-block (`0..=64` B) message under `keys.len()` independent
/// 32-byte keys (`KEYED_HASH | CHUNK_START | CHUNK_END | ROOT`, counter `0`)
/// using the target's independent-CV output kernels, returning how many digests
/// were written (leaving `0..4` trailing keys for serial fallback).
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub(crate) fn hash_many_keyed_one_block(
    keys: &[[u8; crate::KEY_LEN]],
    block: &[u8; BLOCK_LEN],
    len: u8,
    out: &mut [[u8; OUT_LEN]],
    platform: crate::platform::Platform,
) -> usize {
    assert_eq!(keys.len(), out.len(), "one digest per key");
    let flags = crate::KEYED_HASH | CHUNK_START | CHUNK_END | ROOT;
    let width = crate::ffi_output::lanes(platform);
    for_each_output_group(out.len(), width, |start, count, lane_width| {
        let mut cvs = [[0u32; 8]; 16];
        for (j, key) in keys[start..start + count].iter().enumerate() {
            cvs[j] = crate::platform::words_from_le_bytes_32(key);
        }
        let make = |j: usize| Input::new(block, &cvs[j], len, flags);
        if lane_width == 16 {
            crate::ffi_output::hash_padded_group::<16>(platform, count, make, &mut out[start..start + count]);
        } else {
            crate::ffi_output::hash_padded_group::<8>(platform, count, make, &mut out[start..start + count]);
        }
    })
}

#[cfg(test)]
pub(crate) const SELF_TEST_EXPECTED: u64 = 0x153e0dfbeac2bb44;

#[cfg(test)]
pub(crate) fn self_test_shape(mut hash: impl FnMut(&[Input<'_>; 16], &mut [[u8; OUT_LEN]])) -> u64 {
    let mut lens: [u8; 16] = [0, 1, 31, 63, 64, 7, 32, 55, 3, 15, 48, 60, 2, 33, 62, 64];
    let flags: [u8; 16] = core::array::from_fn(|i| {
        let shape = [3u8, 2, 4][i % 3];
        if shape == 4 {
            lens[i] = 64;
        }
        shape + [0u8, 16, 32, 64][i % 4]
    });
    let cvs: [[u32; 8]; 16] = core::array::from_fn(|i| {
        let i = u32::try_from(i).unwrap();
        core::array::from_fn(|w| {
            let w = u32::try_from(w).unwrap();
            (0x1234abcdu32.wrapping_add(i * 0x9e37).wrapping_add(w * 0x1020304)).wrapping_mul(0x85ebca6b)
        })
    });
    let blocks: [[u8; 64]; 16] = core::array::from_fn(|i| core::array::from_fn(|j| if j < lens[i] as usize { ((i * 37 + j * 17) ^ 0x5a) as u8 } else { 0 }));
    let inputs = core::array::from_fn(|i| Input::new(&blocks[i], &cvs[i], lens[i], flags[i] + if (i / 4) % 2 == 0 { ROOT } else { 0 }));
    let mut out = [[0u8; OUT_LEN]; 16];
    hash(&inputs, &mut out);
    crate::self_test::fold(out.as_flattened())
}

#[cfg(test)]
mod pad_tests {
    use super::*;

    #[test]
    fn input_descriptor_initializes_trailing_padding_bytes_to_zero() {
        let block = [0xAAu8; BLOCK_LEN];
        let cv = [0x1122_3344u32; 8];
        let inp = Input::new(&block, &cv, 64, ROOT);
        assert_eq!(inp._pad, [0u8; 6]);
    }
}
