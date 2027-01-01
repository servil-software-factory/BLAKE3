"""Planted semantic Rust fault controls for tools/verify/api/core_complete_check.py (Rule #6).

Each control mutates one target site of blake3-servil-core in a fresh disjoint
staging directory and verifies:
  1. Charon + Aeneas translate cleanly and `core_complete_check.prepare_generated` binds cleanly.
  2. The positive Lean proof fails in the exact canonical target module file with
     strict schema-validated `lean --json` proof-error diagnostics containing
     case-specific evidence (with zero unrelated elaboration/syntax/build errors,
     and all 3 concrete widths verified separately for the slice macro control).
  3. A concrete, zero-axiom Lean 4 refutation witness (`CoreCompleteWitness.refutes`
     from `core_complete_witnesses.py`) compiles under `lean -DwarningAsError=true`
     against the mutated extraction and proves an explicit divergence from the
     documented API specification (preventing false acceptance of semantically
     neutral mutations such as `self.len.wrapping_add(0)`).
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time

if not __debug__:
    raise SystemExit('Proof controls require Python assertions; do not use -O')

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / 'tools' / 'verify' / 'api'
CORE_DIR = API / 'core_complete'
sys.path.insert(0, str(API))
import certificate
import control_result
import core_complete_check as cc
import core_complete_witnesses as cw
import output_check as oc

# (name, rel_path, old_text, new_text, expected_module, profile)
CASES: tuple[tuple[str, str, str, str, str, str], ...] = (
    (
        'hasher_new_nonzero_counter',
        'src/incremental.rs',
        '        let chunk_state = ChunkState::new(domain.key(), 0, domain.flags(), platform);',
        '        let chunk_state = ChunkState::new(domain.key(), 1, domain.flags(), platform);',
        'XofAndHasher',
        'dev',
    ),
    (
        'output_reader_position_wrong_stride',
        'src/lib.rs',
        '        self.inner.counter * BLOCK_LEN as u64 + self.position_within_block as u64',
        '        self.inner.counter * (BLOCK_LEN as u64 + 1) + self.position_within_block as u64',
        'XofAndHasher',
        'dev',
    ),
    (
        'output_reader_set_position_keep_cache',
        'src/lib.rs',
        '        self.inner.counter = position / BLOCK_LEN as u64;\n        self.cache_valid = false;',
        '        self.inner.counter = position / BLOCK_LEN as u64;\n        self.cache_valid = true;',
        'XofAndHasher',
        'release',
    ),
    (
        'output_reader_fill_drop_423_guard',
        'src/lib.rs',
        '        assert!(buf.len() as u64 <= self.remaining(), "BLAKE3\'s output ends at 2^64 - 1 bytes");',
        '        assert!(buf.len() as u64 <= self.remaining() || self.inner.counter > 0, "BLAKE3\'s output ends at 2^64 - 1 bytes");',
        'XofAndHasher',
        'dev',
    ),
    (
        'output_reader_fill_drop_root_flag',
        'src/lib.rs',
        '            self.inner.flags | ROOT,\n            full,',
        '            self.inner.flags | (ROOT & 0),\n            full,',
        'XofAndHasher',
        'release',
    ),
    (
        'block_bytes_wrong_len',
        'src/block.rs',
        '    pub fn bytes(blocks: &[Block]) -> &[u8] {\n        Self::blocks_as_bytes_raw(blocks)\n    }',
        '    pub fn bytes(blocks: &[Block]) -> &[u8] {\n        Self::blocks_as_bytes_raw(&blocks[..0])\n    }',
        'BlockAndBatch',
        'dev',
    ),
    (
        'block_bytes_mut_wrong_len',
        'src/block.rs',
        '    pub fn bytes_mut(blocks: &mut [Block]) -> &mut [u8] {\n        Self::blocks_as_bytes_mut_raw(blocks)\n    }',
        '    pub fn bytes_mut(blocks: &mut [Block]) -> &mut [u8] {\n        Self::blocks_as_bytes_mut_raw(&mut blocks[..0])\n    }',
        'BlockAndBatch',
        'release',
    ),
    (
        'block_from_bytes_skip_align',
        'src/block.rs',
        '        if Self::bytes_align_offset(bytes) != 0 || bytes.len() % BLOCK_LEN != 0 {',
        '        if bytes.len() % BLOCK_LEN != 0 {',
        'BlockAndBatch',
        'dev',
    ),
    (
        'blocks_from_bytes_zero_padded_skip_empty',
        'src/block.rs',
        '        if len == 0 {\n            return Some(Self::from_parts(&[], 0));\n        }',
        '        if len == 0 {\n            return None;\n        }',
        'BlockAndBatch',
        'dev',
    ),
    (
        'blocks_copy_from_slice_return_empty_oversized',
        'src/block.rs',
        '        assert!(len <= cap, "message length {len} exceeds {} block bytes", cap);\n        let full = len / BLOCK_LEN;',
        '        if len > cap {\n            return Self::from_parts(&[], 0);\n        }\n        let full = len / BLOCK_LEN;',
        'BlockAndBatch',
        'dev',
    ),
    (
        'blocks_blocks_floor_div',
        'src/block.rs',
        '        let count = self.len.div_ceil(BLOCK_LEN);',
        '        let count = self.len / BLOCK_LEN;',
        'BlockAndBatch',
        'release',
    ),
    (
        'blocks_len_plus_one',
        'src/block.rs',
        '    /// The message length in bytes.\n    #[inline(always)]\n    pub fn len(&self) -> usize {\n        self.len\n    }',
        '    /// The message length in bytes.\n    #[inline(always)]\n    pub fn len(&self) -> usize {\n        self.len.wrapping_add(1)\n    }',
        'BlockAndBatch',
        'dev',
    ),
    (
        'blocks_is_empty_invert',
        'src/block.rs',
        '    /// Whether the message is empty (`len() == 0`).\n    #[inline(always)]\n    pub fn is_empty(&self) -> bool {\n        self.len == 0\n    }',
        '    /// Whether the message is empty (`len() == 0`).\n    #[inline(always)]\n    pub fn is_empty(&self) -> bool {\n        self.len != 0\n    }',
        'BlockAndBatch',
        'release',
    ),
    (
        'blocks_as_bytes_full_blocks',
        'src/block.rs',
        '        &Block::bytes(self.blocks())[..self.len]',
        '        Block::bytes(self.blocks())',
        'BlockAndBatch',
        'dev',
    ),
    (
        'part_bytes_empty',
        'src/block.rs',
        '    #[inline]\n    pub fn bytes(&self) -> &\'a [u8] {\n        self.bytes\n    }',
        '    #[inline]\n    pub fn bytes(&self) -> &\'a [u8] {\n        &[]\n    }',
        'BlockAndBatch',
        'dev',
    ),
    (
        'part_message_len_slot',
        'src/block.rs',
        '    /// Each message\'s length in bytes.\n    #[inline]\n    pub fn message_len(&self) -> usize {\n        self.message_len\n    }',
        '    /// Each message\'s length in bytes.\n    #[inline]\n    pub fn message_len(&self) -> usize {\n        self.slot\n    }',
        'BlockAndBatch',
        'release',
    ),
    (
        'part_slot_msg_len',
        'src/block.rs',
        '    /// The byte stride from one message slot to the next.\n    #[inline]\n    pub fn slot(&self) -> usize {\n        self.slot\n    }',
        '    /// The byte stride from one message slot to the next.\n    #[inline]\n    pub fn slot(&self) -> usize {\n        self.message_len\n    }',
        'BlockAndBatch',
        'dev',
    ),
    (
        'part_len_bytes',
        'src/block.rs',
        '    /// Number of messages in this batch.\n    #[inline]\n    pub fn len(&self) -> usize {\n        self.bytes.len() / self.slot\n    }',
        '    /// Number of messages in this batch.\n    #[inline]\n    pub fn len(&self) -> usize {\n        self.bytes.len()\n    }',
        'BlockAndBatch',
        'release',
    ),
    (
        'part_is_empty_invert',
        'src/block.rs',
        '    /// Whether this batch holds zero messages.\n    #[inline]\n    pub fn is_empty(&self) -> bool {\n        self.bytes.is_empty()\n    }',
        '    /// Whether this batch holds zero messages.\n    #[inline]\n    pub fn is_empty(&self) -> bool {\n        !self.bytes.is_empty()\n    }',
        'BlockAndBatch',
        'dev',
    ),
    (
        'prepared_part_empty_range',
        'src/block.rs',
        '        self.as_batch().part(messages)',
        '        self.as_batch().part(0..0)',
        'BlockAndBatch',
        'release',
    ),
    (
        'prepared_batch_as_batch_zero_slot',
        'src/block.rs',
        'impl Prepared for Batch<\'_> {\n    #[inline]\n    fn as_batch(&self) -> Batch<\'_> {\n        *self\n    }\n}',
        'impl Prepared for Batch<\'_> {\n    #[inline]\n    fn as_batch(&self) -> Batch<\'_> {\n        Batch { bytes: self.bytes, message_len: self.message_len, slot: 0 }\n    }\n}',
        'BlockAndBatch',
        'dev',
    ),
    (
        'prepared_slice_as_batch_wrong_slot',
        'src/block.rs',
        '                    Batch { bytes: self.as_flattened(), message_len: $n, slot: $n }',
        '                    Batch { bytes: self.as_flattened(), message_len: $n, slot: $n + 1 }',
        'BlockAndBatch',
        'dev',
    ),
    (
        'batch_from_blocks_with_nonzero_pad',
        'src/block.rs',
        '            if message_len > 0 {\n                pad.fill(0);\n            }',
        '            if message_len > 0 {\n                pad.fill(1);\n            }',
        'BlockAndBatch',
        'release',
    ),
    (
        'tree_hasher_hash_slices_drop_tail',
        'src/throughput.rs',
        '                return self.hash(&buf[..total]);',
        '                return self.hash(&buf[..0]);',
        'TreeAndEach',
        'dev',
    ),
    (
        'tree_hasher_hash_many_zero_flags',
        'src/throughput.rs',
        '        crate::many::hash_many_on(batch, self.domain.key(), self.domain.flags(), out, turn.platform());',
        '        crate::many::hash_many_on(batch, self.domain.key(), 0, out, turn.platform());',
        'TreeAndEach',
        'release',
    ),
    (
        'tree_hasher_hash_many_skip_mismatch',
        'src/many.rs',
        '    assert_eq!(Some(input.len()), slot.checked_mul(count), "input holds one slot per output");',
        '    let _ = (input.len(), slot.checked_mul(count));',
        'TreeAndEach',
        'dev',
    ),
    (
        'tree_hasher_hash_each_zero_flags',
        'src/throughput.rs',
        '        crate::each::hash_each_on(self.domain.key(), self.domain.flags(), items, out, self.platform, |item| self.hash_blocks(item));',
        '        crate::each::hash_each_on(self.domain.key(), 0, items, out, self.platform, |item| self.hash_blocks(item));',
        'TreeAndEach',
        'dev',
    ),
    (
        'tree_hasher_hash_each_slices_zero_flags',
        'src/throughput.rs',
        '        crate::each::hash_each_on(self.domain.key(), self.domain.flags(), items, out, self.platform, |item| self.hash(item));',
        '        crate::each::hash_each_on(self.domain.key(), 0, items, out, self.platform, |item| self.hash(item));',
        'TreeAndEach',
        'dev',
    ),
    (
        'tree_hasher_parent_cvs_invert_odd_first',
        'src/throughput.rs',
        '            assert!(base & 1 == 0, "the first child is at an odd index: {first:?}");',
        '            assert!(base & 1 == 1, "the first child is at an odd index: {first:?}");',
        'TreeAndEach',
        'dev',
    ),
    (
        'tree_hasher_parent_cvs_wrong_sme2_threshold',
        'src/throughput.rs',
        '            let turn = self.turn_if(children.len() >= 32);',
        '            let turn = self.turn_if(children.len() > 32);',
        'TreeAndEach',
        'release',
    ),
    (
        'throughput_hash_many_zero_flags',
        'src/throughput.rs',
        '    crate::hash_many_serial(batch.as_batch(), key, flags, out);',
        '    crate::hash_many_serial(batch.as_batch(), key, 0, out);',
        'TreeAndEach',
        'dev',
    ),
    (
        'throughput_hash_each_zero_flags',
        'src/each.rs',
        '    hash_each_on(key, flags, items, out, platform, |item| crate::hash_serial_blocks_on(platform, item, key, flags));',
        '    hash_each_on(key, 0, items, out, platform, |item| crate::hash_serial_blocks_on(platform, item, key, flags));',
        'TreeAndEach',
        'release',
    ),
    (
        'throughput_hash_each_slices_zero_flags',
        'src/each.rs',
        '    hash_each_on(key, flags, items, out, platform, |item| crate::hash_serial_on(item, key, flags, platform));',
        '    hash_each_on(key, 0, items, out, platform, |item| crate::hash_serial_on(item, key, flags, platform));',
        'TreeAndEach',
        'release',
    ),
    (
        'throughput_update_each_drop_pieces',
        'src/each.rs',
        '    update_turn(hashers, pieces);',
        '    update_turn(hashers, &[]);',
        'TreeAndEach',
        'dev',
    ),
    (
        'throughput_update_each_skip_oob_check',
        'src/each.rs',
        '    assert!(i < hashers_len, "update_each piece index {i} out of bounds for {hashers_len} hashers");',
        '    assert!(i <= hashers_len, "update_each piece index {i} out of bounds for {hashers_len} hashers");',
        'TreeAndEach',
        'release',
    ),
    (
        'throughput_finalize_each_skip_reset',
        'src/each.rs',
        '        out[0] = *h.take_root_hash().as_bytes();\n        h.reset();',
        '        out[0] = *h.take_root_hash().as_bytes();',
        'TreeAndEach',
        'release',
    ),
    (
        'throughput_finalize_each_windows_drop_tail',
        'src/each.rs',
        '    while off < hashers.len() {',
        '    while off + FINALIZE_BATCH <= hashers.len() {',
        'TreeAndEach',
        'dev',
    ),
    (
        'compressor_new_force_neon',
        'src/throughput.rs',
        'impl Compressor {\n    /// Prepare a single-block counter-tweak compressor in `mode`.\n    ///\n    /// Call [`initialize`](crate::initialize) once, before constructing a\n    /// `Compressor` or hashing in a process (a call before initialization panics).\n    #[inline]\n    pub fn new(mode: Mode) -> Self {\n        let platform = crate::platform::Platform::detect();\n        Self { domain: crate::Domain::from_mode(mode), platform }\n    }',
        'impl Compressor {\n    /// Prepare a single-block counter-tweak compressor in `mode`.\n    ///\n    /// Call [`initialize`](crate::initialize) once, before constructing a\n    /// `Compressor` or hashing in a process (a call before initialization panics).\n    #[inline]\n    pub fn new(mode: Mode) -> Self {\n        let _platform = crate::platform::Platform::detect();\n        Self { domain: crate::Domain::from_mode(mode), platform: crate::platform::Platform::NEON }\n    }',
        'TreeAndEach',
        'dev',
    ),
    (
        'compressor_on_this_core_noop',
        'src/throughput.rs',
        '    /// Keep this `Compressor`\'s calls on the calling core\'s own SIMD kernels\n    /// (avoiding shared SME2 matrix contention on Apple M4/M6 or AArch64 SME2\n    /// hosts, matching [`TreeHasher::on_this_core`]).\n    #[inline]\n    pub fn on_this_core(mut self) -> Self {\n        self.platform = self.platform.to_own_core();\n        self\n    }',
        '    /// Keep this `Compressor`\'s calls on the calling core\'s own SIMD kernels\n    /// (avoiding shared SME2 matrix contention on Apple M4/M6 or AArch64 SME2\n    /// hosts, matching [`TreeHasher::on_this_core`]).\n    #[inline]\n    pub fn on_this_core(self) -> Self {\n        self\n    }',
        'TreeAndEach',
        'release',
    ),
    (
        'to_own_core_keeps_sme2',
        'src/platform.rs',
        '        #[cfg(target_arch = "aarch64")]\n        if matches!(self, Platform::SME2) {\n            return Platform::NEON;\n        }',
        '        #[cfg(target_arch = "aarch64")]\n        if matches!(self, Platform::SME2) {\n            return Platform::SME2;\n        }',
        'TreeAndEach',
        'dev',
    ),
)


CASE_ROOTS: dict[str, str] = {
    'hasher_new_nonzero_counter': 'crate::incremental::Hasher::new',
    'output_reader_position_wrong_stride': 'crate::OutputReader::position',
    'output_reader_set_position_keep_cache': 'crate::OutputReader::set_position',
    'output_reader_fill_drop_423_guard': 'crate::OutputReader::fill',
    'output_reader_fill_drop_root_flag': 'crate::OutputReader::fill',
    'block_bytes_wrong_len': 'crate::block::Block::bytes',
    'block_bytes_mut_wrong_len': 'crate::block::Block::bytes_mut',
    'block_from_bytes_skip_align': 'crate::block::Block::from_bytes',
    'blocks_from_bytes_zero_padded_skip_empty': 'crate::block::Blocks::from_bytes_zero_padded',
    'blocks_copy_from_slice_return_empty_oversized': 'crate::block::Blocks::copy_from_slice',
    'blocks_blocks_floor_div': 'crate::block::Blocks::blocks',
    'blocks_len_plus_one': 'crate::block::Blocks::len',
    'blocks_is_empty_invert': 'crate::block::Blocks::is_empty',
    'blocks_as_bytes_full_blocks': 'crate::block::Blocks::as_bytes',
    'part_bytes_empty': 'crate::block::Batch::bytes',
    'part_message_len_slot': 'crate::block::Batch::message_len',
    'part_slot_msg_len': 'crate::block::Batch::slot',
    'part_len_bytes': 'crate::block::Batch::len',
    'part_is_empty_invert': 'crate::block::Batch::is_empty',
    'prepared_part_empty_range': 'crate::block::Prepared::part',
    'prepared_batch_as_batch_zero_slot': '{impl crate::block::Prepared for _}',
    'prepared_slice_as_batch_wrong_slot': '{impl crate::block::Prepared for _}',
    'batch_from_blocks_with_nonzero_pad': 'crate::block::Batch::from_blocks_with',
    'tree_hasher_hash_slices_drop_tail': 'crate::throughput::TreeHasher::hash_slices',
    'tree_hasher_hash_many_zero_flags': 'crate::throughput::TreeHasher::hash_many',
    'tree_hasher_hash_many_skip_mismatch': 'crate::throughput::TreeHasher::hash_many',
    'tree_hasher_hash_each_zero_flags': 'crate::throughput::TreeHasher::hash_each',
    'tree_hasher_hash_each_slices_zero_flags': 'crate::throughput::TreeHasher::hash_each_slices',
    'tree_hasher_parent_cvs_invert_odd_first': 'crate::throughput::TreeHasher::parent_cvs',
    'tree_hasher_parent_cvs_wrong_sme2_threshold': 'crate::throughput::TreeHasher::parent_cvs',
    'throughput_hash_many_zero_flags': 'crate::throughput::hash_many',
    'throughput_hash_each_zero_flags': 'crate::each::hash_each',
    'throughput_hash_each_slices_zero_flags': 'crate::each::hash_each_slices',
    'throughput_update_each_drop_pieces': 'crate::each::update_each',
    'throughput_update_each_skip_oob_check': 'crate::each::update_each',
    'throughput_finalize_each_skip_reset': 'crate::each::finalize_each',
    'throughput_finalize_each_windows_drop_tail': 'crate::each::finalize_each',
    'compressor_new_force_neon': 'crate::throughput::Compressor::new',
    'compressor_on_this_core_noop': 'crate::throughput::Compressor::on_this_core',
    'to_own_core_keeps_sme2': 'crate::platform::Platform::to_own_core',
}

# Pairwise-distinct case-specific evidence requirements.
# Each entry maps case name -> tuple of required single-record token tuples.
# Every required tuple must match a distinct structured `lean --json` proof-error
# record in the canonical target module file, and NO unrelated error record may
# appear anywhere in the module's diagnostics.
CASE_EVIDENCE: dict[str, tuple[tuple[str, ...], ...]] = {
    'hasher_new_nonzero_counter': ((
        'chunk_counter := 1#u64',
        'chunk_counter := 0#u64',
    ),),
    'output_reader_position_wrong_stride': ((
        'let i1 ← 64#u64 + 1#u64',
        '↑r.inner.counter * 64 + ↑r.position_within_block',
    ),),
    'output_reader_set_position_keep_cache': ((
        'cache_valid := true',
        'cache_valid := false',
    ),),
    'output_reader_fill_drop_423_guard': ((
        'decide False || decide (r.inner.counter > 0#u64)',
        'fail assertionFailure',
    ),),
    'output_reader_fill_drop_root_flag': ((
        '(r.inner.flags ||| 8#u8 &&& 0#u8)',
        'CoreHost.xof_many',
    ),),
    'block_bytes_wrong_len': ((
        'SliceIndexRangeToUsizeSlice block.Block',
        '0#usize',
    ),),
    'block_bytes_mut_wrong_len': ((
        'SliceIndexRangeToUsizeSlice block.Block',
        'index_mut',
    ),),
    'block_from_bytes_skip_align': ((
        'CoreHost.bytes_align_offset bytes = ok off',
        'let i1 ← bytes.len % BLOCK_LEN',
    ),),
    'blocks_from_bytes_zero_padded_skip_empty': ((
        'if 0#usize = 0#usize then ok none',
        'block.Blocks.from_parts',
    ),),
    'blocks_copy_from_slice_return_empty_oversized': ((
        'block.Blocks.from_parts',
        'fail Error.panic',
    ),),
    'blocks_blocks_floor_div': ((
        'let count ← 0#usize / BLOCK_LEN',
        'core.num.Usize.div_ceil ?n BLOCK_LEN',
    ),),
    'blocks_len_plus_one': ((
        'block.Blocks.impl.len b',
        'ok b.len',
    ),),
    'blocks_is_empty_invert': ((
        'b.is_empty',
        'ok (decide (b.len = 0#usize))',
    ),),
    'blocks_as_bytes_full_blocks': ((
        'Tactic `unfold` failed to unfold `core.slice.index.Slice.index`',
        'ok raw = ok out',
    ),),
    'part_bytes_empty': ((
        'block.Batch.impl.bytes p',
        'ok p.bytes',
    ),),
    'part_message_len_slot': ((
        'block.Batch.impl.message_len p',
        'ok p.message_len',
    ),),
    'part_slot_msg_len': ((
        'block.Batch.impl.slot p',
        'ok p.slot',
    ),),
    'part_len_bytes': ((
        'ok p.bytes.len = ok (UScalar.ofNatCore ((↑p.bytes).length / ↑p.slot)',
        'p.bytes.len / p.slot',
    ),),
    'part_is_empty_invert': ((
        'ok (decide ¬b = true)',
        'ok (decide ((↑p.bytes).length = 0))',
    ),),
    'prepared_part_empty_range': ((
        'if 0#usize ≤ 0#usize then if 0#usize ≤ UScalar.ofNatCore (↑p.bytes.len / ↑p.slot)',
        'Usize.wrapping_mul 0#usize p.slot',
    ),),
    'prepared_batch_as_batch_zero_slot': ((
        'block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch b',
        'ok b',
    ),),
    'prepared_slice_as_batch_wrong_slot': (
        ('let i ← 16#usize + 1#usize', 'message_len := 16#usize, slot := i'),
        ('let i ← 32#usize + 1#usize', 'message_len := 32#usize, slot := i'),
        ('let i ← 64#usize + 1#usize', 'message_len := 64#usize, slot := i'),
    ),
    'batch_from_blocks_with_nonzero_pad': ((
        'core.slice.Slice.fill core.clone.CloneU8 padSl 1#u8',
        'core.slice.Slice.fill core.clone.CloneU8 padSl 0#u8',
    ),),
    'tree_hasher_hash_slices_drop_tail': ((
        '{ «end» := 0#usize }',
        '{ «end» := UScalar.ofNatCore (concatSlices ↑slices).length',
    ),),
    'tree_hasher_hash_many_zero_flags': ((
        'many.hash_many_on batch1 a 0#u8 out p',
        'domain.Domain.impl.flags',
    ),),
    'tree_hasher_hash_many_skip_mismatch': ((
        'CoreCmpPartialEqOption.eq',
        'p.slot.checked_mul count',
        'fail Error.panic',
    ),),
    'tree_hasher_hash_each_zero_flags': ((
        'throughput.TreeHasher.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash a 0#u8 items out th.platform th',
        'domain.Domain.impl.flags',
    ),),
    'tree_hasher_hash_each_slices_zero_flags': ((
        'throughput.TreeHasher.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash a 0#u8 items out th.platform th',
        'domain.Domain.impl.flags',
    ),),
    'tree_hasher_parent_cvs_invert_odd_first': ((
        'if first.place &&& 1#u64 = 1#u64 then',
        'hodd_base : first.place &&& 1#u64 ≠ 0#u64',
    ),),
    'tree_hasher_parent_cvs_wrong_sme2_threshold': ((
        'CoreHost.tree_turn_if th (decide (children.len > 32#usize))',
        'CoreHost.tree_turn_if th (decide (children.len ≥ 32#usize))',
    ),),
    'throughput_hash_many_zero_flags': ((
        'hash_many_serial b key 0#u8 out',
        'hash_many_serial p1 key flags out',
    ),),
    'throughput_hash_each_zero_flags': ((
        'each.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash key 0#u8 items out',
        'each.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash key flags items out',
    ),),
    'throughput_hash_each_slices_zero_flags': ((
        'each.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash key 0#u8 items out',
        'each.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash key flags items out',
    ),),
    'throughput_update_each_drop_pieces': ((
        'Std.Array.empty (Usize × Slice U8)',
        'each.check_piece_indices pieces hashers.len',
    ),),
    'throughput_update_each_skip_oob_check': ((
        'if i ≤ hashers_len',
        'if hd.1 < hashers_len',
    ),),
    'throughput_finalize_each_skip_reset': ((
        'incremental.Hasher.reset',
        'CoreHost.hasher_take_root_hash hr',
    ),),
    'throughput_finalize_each_windows_drop_tail': ((
        'let i ← off + output_common.FINALIZE_BATCH',
        'if i ≤ hashers.len',
    ),),
    'compressor_new_force_neon': ((
        'platform := platform.Platform.NEON',
        'platform := plat',
    ),),
    'compressor_on_this_core_noop': ((
        'platform := platform.Platform.SME2',
        'platform := platform.Platform.NEON',
    ),),
    'to_own_core_keeps_sme2': ((
        'platform := platform.Platform.SME2',
        'platform := platform.Platform.NEON',
    ),),
}

# Exact minimal set of affected Lean declarations per control case.
# Every structured `lean --json` error record emitted when testing a mutant MUST
# belong to one of these named declarations in the target proof module; any error
# in an unrelated declaration (or outside all declarations) is rejected.
CASE_DECLS: dict[str, frozenset[str]] = {
    'hasher_new_nonzero_counter': frozenset({'hasher_new_exact'}),
    'output_reader_position_wrong_stride': frozenset({'output_reader_position_exact', 'output_reader_remaining_exact', 'output_reader_set_then_position'}),
    'output_reader_set_position_keep_cache': frozenset({'output_reader_set_position_exact', 'output_reader_set_then_position'}),
    'output_reader_fill_drop_423_guard': frozenset({'output_reader_fill_refuses_past_end', 'output_reader_fill_exact', 'output_reader_fill_empty'}),
    'output_reader_fill_drop_root_flag': frozenset({'output_reader_fill_exact', 'fill_one_block_exact', 'output_reader_fill_compose'}),
    'block_bytes_wrong_len': frozenset({'block_bytes_exact', 'blocks_as_bytes_exact'}),
    'block_bytes_mut_wrong_len': frozenset({'block_bytes_mut_exact'}),
    'block_from_bytes_skip_align': frozenset({'block_from_bytes_misaligned', 'block_from_bytes_aligned_multiple', 'block_from_bytes_partial', 'block_from_bytes_empty', 'blocks_from_bytes_zero_padded_misaligned'}),
    'blocks_from_bytes_zero_padded_skip_empty': frozenset({'blocks_from_bytes_zero_padded_empty'}),
    'blocks_copy_from_slice_return_empty_oversized': frozenset({'blocks_copy_from_slice_refuses_oversized', 'blocks_copy_from_slice_exact'}),
    'blocks_blocks_floor_div': frozenset({'blocks_blocks_empty', 'blocks_blocks_nonempty', 'blocks_as_bytes_exact'}),
    'blocks_len_plus_one': frozenset({'blocks_len_exact'}),
    'blocks_is_empty_invert': frozenset({'blocks_is_empty_exact'}),
    'blocks_as_bytes_full_blocks': frozenset({'blocks_as_bytes_exact'}),
    'part_bytes_empty': frozenset({'part_bytes_exact'}),
    'part_message_len_slot': frozenset({'part_message_len_exact'}),
    'part_slot_msg_len': frozenset({'part_slot_exact'}),
    'part_len_bytes': frozenset({'part_len_exact'}),
    'part_is_empty_invert': frozenset({'part_is_empty_exact'}),
    'prepared_part_empty_range': frozenset({'prepared_part_exact', 'prepared_part_refuses_bad_range'}),
    'prepared_batch_as_batch_zero_slot': frozenset({'prepared_batch_as_batch_exact'}),
    'prepared_slice_as_batch_wrong_slot': frozenset({'prepared_slice16_as_batch_exact', 'prepared_slice32_as_batch_exact', 'prepared_slice64_as_batch_exact'}),
    'batch_from_blocks_with_nonzero_pad': frozenset({'batch_from_blocks_with_loop_exact', 'batch_from_blocks_with_exact', 'batch_from_blocks_with_loop_fails_at', 'batch_from_blocks_with_invokes_all_indices'}),
    'tree_hasher_hash_slices_drop_tail': frozenset({'tree_hasher_hash_slices_exact'}),
    'tree_hasher_hash_many_zero_flags': frozenset({'tree_hasher_hash_many_refuses_mismatch', 'tree_hasher_hash_many_exact', 'hash_many_nonzero_empty_batch_exact'}),
    'tree_hasher_hash_many_skip_mismatch': frozenset({'many_assert_slots_valid', 'many_assert_slots_refuses_mismatch', 'many_hash_many_on_refuses_mismatch', 'many_hash_many_on_exact'}),
    'tree_hasher_hash_each_zero_flags': frozenset({'tree_hasher_hash_each_refuses_mismatch', 'tree_hasher_hash_each_exact'}),
    'tree_hasher_hash_each_slices_zero_flags': frozenset({'tree_hasher_hash_each_slices_refuses_mismatch', 'tree_hasher_hash_each_slices_exact'}),
    'tree_hasher_parent_cvs_invert_odd_first': frozenset({'tree_hasher_parent_cvs_refuses_odd_first', 'tree_hasher_parent_cvs_refuses_nonconsecutive', 'tree_hasher_parent_cvs_exact'}),
    'tree_hasher_parent_cvs_wrong_sme2_threshold': frozenset({'tree_hasher_parent_cvs_exact'}),
    'throughput_hash_many_zero_flags': frozenset({'throughput_hash_many_refuses_mismatch', 'throughput_hash_many_exact', 'hash_many_nonzero_empty_batch_exact'}),
    'throughput_hash_each_zero_flags': frozenset({'throughput_hash_each_refuses_mismatch', 'throughput_hash_each_exact'}),
    'throughput_hash_each_slices_zero_flags': frozenset({'throughput_hash_each_slices_refuses_mismatch', 'throughput_hash_each_slices_exact'}),
    'throughput_update_each_drop_pieces': frozenset({'throughput_update_each_refuses_oob', 'throughput_update_each_exact'}),
    'throughput_update_each_skip_oob_check': frozenset({'check_piece_indices_tco_exact', 'check_piece_indices_exact', 'throughput_update_each_refuses_oob', 'throughput_update_each_exact'}),
    'throughput_finalize_each_skip_reset': frozenset({'throughput_finalize_each_one'}),
    'throughput_finalize_each_windows_drop_tail': frozenset({'finalize_each_windows_loop_exact', 'throughput_finalize_each_many'}),
    'compressor_new_force_neon': frozenset({'compressor_new_exact'}),
    'compressor_on_this_core_noop': frozenset({'compressor_on_this_core_exact'}),
    'to_own_core_keeps_sme2': frozenset({'compressor_on_this_core_exact'}),
}

_VALID_SEVERITIES = frozenset(('error', 'warning', 'information'))
# Exact tactic/proof-failure prefixes (strictly excluding broad elaboration
# errors like `Type mismatch`, `Application type mismatch`, and `failed to synthesize`).
_STRICT_TACTIC_PREFIXES = (
    'Tactic `',
    'unsolved goals',
    'Not a definitional equality',
    '`simp` made no progress',
    'No goals to be solved',
    "'change' tactic failed",
    'rfl',
)
_DECL_MODIFIERS = frozenset(('private', 'protected', 'noncomputable', 'partial', 'unsafe', 'local', 'scoped'))
_NAMED_DECL_KEYWORDS = frozenset((
    'theorem', 'lemma', 'def', 'impl_def', 'abbrev', 'structure', 'inductive',
    'coinductive', 'gen_inductive', 'class', 'opaque', 'axiom', 'alias',
))
_ANON_CMD_KEYWORDS = frozenset((
    'example', 'instance', 'open', 'namespace', 'section', 'end', 'variable',
    'universe', 'set_option', 'import', 'export', 'attribute', 'macro',
    'macro_rules', 'syntax', 'declare_syntax_cat', 'elab', 'elab_rules',
    'notation', 'prefix', 'infix', 'infixl', 'infixr', 'postfix',
    'run_cmd', 'run_elab', 'run_meta', 'initialize', 'builtin_initialize',
    'mutual', 'register_simp_attr', 'deriving', 'recall', 'show_term',
    'add_decl_doc', 'assert_not_exists', 'assert_not_imported',
    'irreducible_def', 'seal', 'unseal', 'initialize_simps_projections',
))
# Complete inventory of non-`#` leading command tokens registered in Lean 4.36.0 +
# Mathlib + Aeneas (`Parser.command` `leadingTable`) that never legitimately appear in
# `XofAndHasher.lean`, `BlockAndBatch.lean`, or `TreeAndEach.lean`. Any occurrence
# (along with any `#...` hash command) causes `_declaration_spans` to fail closed.
_FORBIDDEN_PROOF_MOD_CMDS = frozenset((
    'add_aesop_rules', 'add_decl_doc', 'alias', 'allow_unused_tactic',
    'assert_not_exists', 'assert_not_imported', 'axiom', 'binder_predicate',
    'builtin_cbv_simproc', 'builtin_cbv_simproc_decl', 'builtin_cbv_simproc_pattern',
    'builtin_dsimproc', 'builtin_dsimproc_decl', 'builtin_grind_propagator',
    'builtin_initialize', 'builtin_simproc', 'builtin_simproc_decl',
    'builtin_simproc_pattern', 'cbv_simproc', 'cbv_simproc_decl',
    'cbv_simproc_pattern', 'coinductive', 'compile_def', 'compile_inductive',
    'declare_aesop_rule_sets', 'declare_bitwise_int_theorems',
    'declare_bitwise_uint_theorems', 'declare_command_config_elab',
    'declare_command_config_elab_legacy', 'declare_config_elab',
    'declare_config_elab_legacy', 'declare_core_config_elab',
    'declare_decidable_int_quantifiers', 'declare_decidable_uint_quantifiers',
    'declare_eval_bin', 'declare_eval_bin_bitwise', 'declare_eval_bin_bool_pred',
    'declare_int_theorems', 'declare_option_config_elab', 'declare_simp_like_tactic',
    'declare_sint_simprocs', 'declare_syntax_cat', 'declare_term_config_elab',
    'declare_uint_simprocs', 'declare_uint_theorems', 'def_eval_config_item',
    'def_wanted', 'deprecate', 'deprecated_module', 'deprecated_syntax', 'deriving',
    'docs_to_verso', 'dsimproc', 'dsimproc_decl', 'elab', 'elab_rules',
    'elab_stx_quot', 'erase_aesop_rules', 'export', 'extend_docs',
    'gen_inductive', 'gen_injective_theorems', 'grind_annotated', 'grind_pattern',
    'grind_propagator', 'guard_min_heartbeats', 'impl_def', 'include', 'infix',
    'infixl', 'infixr', 'init_grind_norm', 'init_quot', 'initialize',
    'initialize_simps_projections', 'initialize_simps_projections?',
    'insert_to_additive_translation', 'insert_to_dual_translation',
    'instance_wanted', 'irreducible_def', 'library_note', 'local', 'macro',
    'macro_rules', 'meta', 'mk_iff_of_inductive_prop', 'mutual', 'nonrec',
    'norm_cast_add_elim', 'notation', 'notation3', 'omit', 'opaque', 'partial',
    'postfix', 'prefix', 'print_decl', 'progress_array_spec', 'proof_wanted',
    'public', 'recall', 'recall?', 'recommended_spelling',
    'register_builtin_option', 'register_error_explanation', 'register_grind_attr',
    "register_grind_attr'", 'register_hint', 'register_label_attr',
    'register_linter_set', 'register_option', 'register_simp_attr',
    "register_simp_attr'", 'register_sym_dsimp', 'register_sym_simp',
    'register_sym_simp_attr', 'register_tactic_tag', 'register_try?_tactic',
    'reprove', 'reset_grind_attrs', 'run_cmd', 'run_elab', 'run_meta', 'scoped',
    'seal', 'set_library_suggestions', 'show_panel_widgets', 'show_term',
    'simproc', 'simproc_decl', 'simproc_pattern', 'step_array_spec', 'sudo',
    'syntax', 'tactic_extension', 'test_extern', 'theorem_wanted',
    'to_additive_name_hint', 'to_dual_for', 'to_dual_insert_cast',
    'to_dual_insert_cast_fun', 'to_dual_name_hint', 'unif_hint', 'universe',
    'unlock_limits', 'unsafe', 'unseal', 'unset_option', 'variable?', 'variables',
    'whatsnew', 'with_weak_namespace',
))
_ALL_CMD_KEYWORDS = _DECL_MODIFIERS | _NAMED_DECL_KEYWORDS | _ANON_CMD_KEYWORDS | _FORBIDDEN_PROOF_MOD_CMDS


def _is_rfl_companion_error(first_line: str, body: str) -> bool:
    """Lean 4 emits a companion `Type mismatch rfl has type ?m.k = ?m.k ...`
    record alongside `Not a definitional equality` on a failing `:= rfl` proof."""
    return first_line == 'Type mismatch' and body.startswith('Type mismatch rfl has type ?m.')


def _is_allowed_slices_tm(name: str, decl_name: str | None, first_line: str, body: str) -> bool:
    """Only `tree_hasher_hash_slices_drop_tail` legitimately fails on `exact hbuf_tier ...`
    with a `Type mismatch` inside `tree_hasher_hash_slices_exact`."""
    return (
        name == 'tree_hasher_hash_slices_drop_tail'
        and decl_name == 'tree_hasher_hash_slices_exact'
        and first_line == 'Type mismatch'
        and body.startswith('Type mismatch hbuf_tier ')
        and 'has type' in body
        and 'but is expected to have type' in body
        and '{ «end» := 0#usize }' in body
        and '{ «end» := UScalar.ofNatCore (concatSlices ↑slices).length' in body
    )


def _is_strict_int(val: object) -> bool:
    return type(val) is int


def _declaration_spans(source_path: Path) -> tuple[list[str], list[tuple[str | None, tuple[int, int], tuple[int, int]]]]:
    """Compute `(lines, named_spans)` at exact `(line, col)` source coordinates for all
    Lean declarations/commands in `source_path`.

    Uses Lean-4-aware lexical masking and full-stream tokenization so:
    - Same-line commands (e.g. `:= rfl example ...`) start distinct anonymous spans
      at their exact column coordinate,
    - Inline or indented attributes (e.g. `  @[simp] theorem ...`) and indented
      declarations terminate preceding spans as anonymous (`decl_name = None`),
    - Unicode-suffixed names (e.g. `blocks_len_exact₁`) are captured in full, and
    - Doc-comment backtracking never crosses any line containing live code or any
      preceding declaration/command entry.

    Each span is `(decl_name, start_pos, end_pos)` covering half-open `[start_pos, end_pos)`.
    """
    raw_text = source_path.read_text(encoding='utf-8')
    lines = raw_text.splitlines()
    code = cc.mask_lean_code_strict(raw_text)
    code_lines = code.splitlines()
    if len(lines) != len(code_lines):
        raise RuntimeError(f'_declaration_spans: line count mismatch in {source_path}')
    total = len(lines)
    tokens = cc._scan_lean_tokens(code, label='core_complete_controls')
    for tk_k, tk_t, tk_ln, tk_col in tokens:
        if tk_k == 'hash' or (tk_k == 'ident' and tk_t in _FORBIDDEN_PROOF_MOD_CMDS):
            raise RuntimeError(
                f'_declaration_spans: forbidden metaprogramming/scope command `{tk_t}` at {source_path}:{tk_ln}:{tk_col}'
            )
    entries: list[tuple[str | None, tuple[int, int]]] = []
    scope_stack: list[tuple[str, str | None]] = []
    scope_corrupt = False
    seen_coreverify_decls: set[str] = set()
    idx, ntok = 0, len(tokens)
    while idx < ntok:
        kind, text, ln, col = tokens[idx]
        start_pos = (ln, col)
        attr_end = idx
        has_attr = False
        if kind == 'punct' and text == '@' and idx + 1 < ntok and tokens[idx + 1][:2] == ('punct', '['):
            # Scan balanced `@[...]` attribute block; multiple consecutive `@[...]` blocks supported.
            k = idx
            while k + 1 < ntok and tokens[k][:2] == ('punct', '@') and tokens[k + 1][:2] == ('punct', '['):
                depth = 0
                j = k + 1
                while j < ntok:
                    if tokens[j][:2] == ('punct', '['):
                        depth += 1
                    elif tokens[j][:2] == ('punct', ']'):
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                if j >= ntok or depth != 0:
                    raise RuntimeError(f'_declaration_spans: unterminated `@[...]` at {source_path}:{ln}:{col}')
                k = j + 1
            attr_end = k
            has_attr = True
        k = attr_end
        while k < ntok and tokens[k][0] == 'ident' and tokens[k][1] in _DECL_MODIFIERS:
            k += 1
        if k >= ntok:
            idx += 1
            continue
        head_kind, head_text, _, _ = tokens[k]
        is_named_kw = head_kind == 'ident' and head_text in _NAMED_DECL_KEYWORDS
        is_anon_kw = head_kind == 'hash' or (head_kind == 'ident' and head_text in _ANON_CMD_KEYWORDS)
        if not (is_named_kw or is_anon_kw):
            # Fail closed on any unrecognized column-0 token (e.g., an unknown Lean/Mathlib command
            # starting a new top-level item) so it can never be attributed to the preceding theorem.
            if col == 0 and not (kind == 'punct' and text in ('|', '·', '}', ')', ']')):
                entries.append((None, start_pos))
            idx += 1
            continue
        # Maintain exact Lean `namespace` / `section` / `mutual` / `end` scope stack so a
        # declaration inside a nested or alternate namespace (`namespace Foo`, `mutual ... end`,
        # `section namespace Foo`) can NEVER collide with `CoreVerify.<decl>`.
        if head_kind == 'ident' and head_text == 'namespace':
            if (
                k + 1 < ntok
                and tokens[k + 1][0] == 'ident'
                and tokens[k + 1][1] not in _ALL_CMD_KEYWORDS
            ):
                for seg in tokens[k + 1][1].split('.'):
                    scope_stack.append(('namespace', seg))
                next_idx = k + 2
            else:
                scope_corrupt = True
                next_idx = k + 1
            entries.append((None, start_pos))
            idx = next_idx
            continue
        if head_kind == 'ident' and head_text == 'mutual':
            scope_stack.append(('mutual', None))
            entries.append((None, start_pos))
            idx = k + 1
            continue
        if head_kind == 'ident' and head_text == 'section':
            if (
                k + 1 < ntok
                and tokens[k + 1][0] == 'ident'
                and tokens[k + 1][2] == tokens[k][2]
                and tokens[k + 1][1] not in _ALL_CMD_KEYWORDS
            ):
                scope_stack.append(('section', tokens[k + 1][1]))
                next_idx = k + 2
            else:
                scope_stack.append(('section', None))
                next_idx = k + 1
            entries.append((None, start_pos))
            idx = next_idx
            continue
        if head_kind == 'ident' and head_text == 'end':
            if (
                k + 1 < ntok
                and tokens[k + 1][0] == 'ident'
                and (tokens[k + 1][2] == tokens[k][2] or tokens[k + 1][3] > tokens[k][3])
                and tokens[k + 1][1] not in _ALL_CMD_KEYWORDS
            ):
                segs = tokens[k + 1][1].split('.')
                for seg in reversed(segs):
                    if scope_stack and scope_stack[-1][1] == seg:
                        scope_stack.pop()
                    else:
                        scope_corrupt = True
                next_idx = k + 2
            else:
                if scope_stack:
                    scope_stack.pop()
                else:
                    scope_corrupt = True
                next_idx = k + 1
            entries.append((None, start_pos))
            idx = next_idx
            continue
        active_ns = [n for sk, n in scope_stack if sk == 'namespace' and n is not None]
        in_mutual = any(sk == 'mutual' for sk, _ in scope_stack)
        # Only column-0 unqualified named declarations directly inside `namespace CoreVerify`
        # (not inside `mutual`, not `impl_def`, and not duplicate names) receive a bare
        # `CASE_DECLS`-eligible name.
        if (
            is_named_kw
            and head_text != 'impl_def'
            and not scope_corrupt
            and not in_mutual
            and active_ns == ['CoreVerify']
            and col == 0
            and k + 1 < ntok
            and tokens[k + 1][0] == 'ident'
            and '.' not in tokens[k + 1][1]
        ):
            raw_name = tokens[k + 1][1]
            if raw_name in seen_coreverify_decls:
                raise RuntimeError(f'_declaration_spans: duplicate CoreVerify declaration `{raw_name}` at {source_path}:{ln}')
            seen_coreverify_decls.add(raw_name)
            decl_name: str | None = raw_name
            next_idx = k + 2
        else:
            decl_name = None
            next_idx = k + 2 if (is_named_kw and k + 1 < ntok and tokens[k + 1][0] == 'ident') else k + 1
        # Walk back strictly over pure comment-only `/-- ... -/` doc-comment lines
        # immediately above column-0 declarations (never crossing live code or an earlier entry).
        if col == 0 and (decl_name is not None or head_text in ('example', 'instance') or has_attr):
            min_ln = (entries[-1][1][0] + 1) if entries else 1
            s_ln = ln
            prev = ln - 1
            in_doc = False
            while prev >= min_ln:
                if code_lines[prev - 1].strip():
                    break
                pln = lines[prev - 1].strip()
                if not pln:
                    break
                if in_doc:
                    s_ln = prev
                    if pln.startswith('/--'):
                        in_doc = False
                    prev -= 1
                    continue
                if pln.endswith('-/'):
                    s_ln = prev
                    if not pln.startswith('/--'):
                        in_doc = True
                    prev -= 1
                    continue
                break
            if not in_doc and s_ln < ln:
                start_pos = (s_ln, 0)
        entries.append((decl_name, start_pos))
        # For a term-mode `:= rfl` theorem, terminate its span right after `rfl` (strictly
        # at bracket depth 0, never matching `:= rfl` inside `(by have ... := rfl; ...)`
        # type-signature subterms) so any subsequent token on the same or indented next line
        # can never be attributed to the `:= rfl` theorem.
        if decl_name is not None and head_text in ('theorem', 'lemma'):
            scan = next_idx
            bdepth = 0
            in_let_have = False
            while scan + 2 < ntok:
                tk_k, tk_t, tk_ln, tk_col = tokens[scan]
                if tk_col == 0 and (tk_k == 'hash' or (tk_k == 'ident' and tk_t in _ALL_CMD_KEYWORDS)):
                    break
                if tk_k == 'punct' and tk_t in '([{':
                    bdepth += 1
                    scan += 1
                    continue
                if tk_k == 'punct' and tk_t in ')]}':
                    bdepth = max(0, bdepth - 1)
                    scan += 1
                    continue
                if bdepth == 0 and tk_k == 'ident' and tk_t in ('let', 'have', 'letI', 'haveI'):
                    in_let_have = True
                    scan += 1
                    continue
                if bdepth == 0 and tokens[scan][:2] == ('punct', ':') and tokens[scan + 1][:2] == ('punct', '='):
                    rhs = tokens[scan + 2]
                    if in_let_have:
                        in_let_have = False
                        scan += 2
                        continue
                    if rhs[:2] == ('ident', 'rfl'):
                        if scan + 3 < ntok:
                            _, _, after_ln, after_col = tokens[scan + 3]
                            if not (after_col == 0 and (tokens[scan + 3][0] == 'hash' or tokens[scan + 3][1] in _ALL_CMD_KEYWORDS)):
                                entries.append((None, (after_ln, after_col)))
                                next_idx = scan + 3
                        break
                    if rhs[:2] == ('ident', 'by'):
                        break
                scan += 1
        idx = next_idx
    spans: list[tuple[str | None, tuple[int, int], tuple[int, int]]] = []
    for i, (decl_name, s_pos) in enumerate(entries):
        e_pos = entries[i + 1][1] if i + 1 < len(entries) else (total + 1, 0)
        if e_pos > s_pos:
            spans.append((decl_name, s_pos, e_pos))
    return lines, spans


def _decl_for_pos(pos: tuple[int, int], spans: list[tuple[str | None, tuple[int, int], tuple[int, int]]]) -> str | None:
    for decl_name, s_pos, e_pos in spans:
        if s_pos <= pos < e_pos:
            return decl_name
    return None


def _check_compat_axioms(text: str) -> dict[str, list[str]]:
    expected = (
        'CoreCompleteWitness.xofCompat',
        'CoreCompleteWitness.sliceCompat',
        'CoreCompleteWitness.bareCompat',
        'CoreCompleteWitness.thresholdCompat',
        'CoreCompleteWitness.resetCompat',
        'CoreCompleteWitness.windowCompat',
    )
    seen: dict[str, set[str]] = {}
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        m_dep = oc._AXIOM_DEP_RE.match(ln)
        m_none = oc._AXIOM_NONE_RE.match(ln)
        if m_dep:
            target = m_dep.group(1)
            if target not in expected or target in seen:
                raise RuntimeError(f'witness host compat: unexpected/duplicate axiom target: {ln!r}')
            seen[target] = set(m_dep.group(2).split(', '))
        elif m_none:
            target = m_none.group(1)
            if target not in expected or target in seen:
                raise RuntimeError(f'witness host compat: unexpected/duplicate axiom target: {ln!r}')
            seen[target] = set()
        elif 'axiom' in ln.lower() or any(t in ln for t in expected):
            raise RuntimeError(f'witness host compat: malformed #print axioms line: {ln!r}')
    if set(seen) != set(expected):
        raise RuntimeError(f'witness host compat: missing #print axioms for {sorted(set(expected) - set(seen))}')
    for t in expected:
        bad = seen[t] - certificate.AXIOMS
        if bad:
            raise RuntimeError(f'witness host compat: {t} uses non-standard axioms: {sorted(bad)}')
    return {t: sorted(seen[t]) for t in expected}


def _check_witness_axioms(name: str, text: str) -> list[str]:
    seen: list[set[str]] = []
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        m_dep = oc._AXIOM_DEP_RE.match(ln)
        m_none = oc._AXIOM_NONE_RE.match(ln)
        if m_dep:
            if m_dep.group(1) != 'CoreCompleteWitness.refutes':
                raise RuntimeError(f'{name}: unexpected witness axiom target: {ln!r}')
            seen.append(set(m_dep.group(2).split(', ')))
        elif m_none:
            if m_none.group(1) != 'CoreCompleteWitness.refutes':
                raise RuntimeError(f'{name}: unexpected witness axiom target: {ln!r}')
            seen.append(set())
        elif 'axiom' in ln.lower() or 'CoreCompleteWitness.refutes' in ln:
            raise RuntimeError(f'{name}: malformed witness #print axioms line: {ln!r}')
    if len(seen) != 1:
        raise RuntimeError(f'{name}: expected 1 #print axioms line for CoreCompleteWitness.refutes, got {len(seen)}')
    bad = seen[0] - certificate.AXIOMS
    if bad:
        raise RuntimeError(f'{name}: CoreCompleteWitness.refutes depends on non-standard axioms: {sorted(bad)}')
    return sorted(seen[0])


def _extract_json_proof_errors(
    name: str,
    expected_mod: str,
    rc: int,
    output: str,
    *,
    expected_file: Path | None = None,
) -> list[tuple[tuple[int, int], tuple[int, int] | None, str | None, str | None, bool, str, str, str]]:
    """Parse Lean `--json` output strictly record-by-record with schema, column/range,
    `(line, col)` declaration-span, and canonical-path checks.

    Returns a list of `(pos, end_pos, decl_name, end_decl_name, is_secondary, location,
    first_line, normalized_body)` for every severity-`error` record (including secondary
    errors, which are attributed before evidence matching) in the canonical target module file.
    """
    def refusal(detail: str) -> RuntimeError:
        return RuntimeError(
            f'{name}: expected structured Lean proof error in {expected_mod}, rc={rc}:\n{detail[:1200]}'
        )

    if rc != 1:
        raise refusal(output)
    target_path = expected_file or (CORE_DIR / f'{expected_mod}.lean')
    canon_expected = target_path.resolve()
    if not canon_expected.is_file():
        raise refusal(f'expected Lean proof file does not exist: {canon_expected}')
    lines, decl_spans = _declaration_spans(canon_expected)
    max_line = len(lines)
    records: list[tuple[tuple[int, int], tuple[int, int] | None, str | None, str | None, bool, str, str, str]] = []
    for raw_ln in output.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError as exc:
            raise refusal(f'non-JSON line in Lean --json output ({exc}): {ln}') from exc
        if not isinstance(rec, dict):
            raise refusal(f'unexpected JSON diagnostic record: {ln}')
        sev = rec.get('severity')
        data = rec.get('data')
        file_name = rec.get('fileName')
        pos = rec.get('pos')
        end_pos = rec.get('endPos')
        if not isinstance(data, str) or not isinstance(sev, str) or sev not in _VALID_SEVERITIES:
            raise refusal(f'malformed or unrecognized JSON diagnostic severity/fields: {ln}')
        if (
            not isinstance(pos, dict)
            or not _is_strict_int(pos.get('line'))
            or not _is_strict_int(pos.get('column'))
            or pos['line'] < 1
            or pos['line'] > max_line
            or pos['column'] < 0
            or pos['column'] > len(lines[pos['line'] - 1])
        ):
            raise refusal(f'malformed or out-of-range JSON diagnostic pos: {ln}')
        pos_tuple = (pos['line'], pos['column'])
        end_tuple: tuple[int, int] | None = None
        if end_pos is not None:
            if (
                not isinstance(end_pos, dict)
                or not _is_strict_int(end_pos.get('line'))
                or not _is_strict_int(end_pos.get('column'))
                or end_pos['line'] < 1
                or end_pos['line'] > max_line
                or end_pos['column'] < 0
                or end_pos['column'] > len(lines[end_pos['line'] - 1])
                or (end_pos['line'], end_pos['column']) < pos_tuple
            ):
                raise refusal(f'malformed or out-of-range JSON diagnostic endPos: {ln}')
            end_tuple = (end_pos['line'], end_pos['column'])
        if sev != 'error':
            continue
        lower = data.lower()
        if any(word in lower for word in control_result._INVALID):
            raise refusal(data)
        if not isinstance(file_name, str) or not file_name:
            raise refusal(f'missing fileName in error record: {ln}')
        raw_path = Path(file_name)
        if '..' in raw_path.parts:
            raise refusal(f'non-canonical parent traversal in fileName {file_name!r}: {data}')
        if not raw_path.is_file():
            raise refusal(f'non-existent fileName {file_name!r}: {data}')
        try:
            resolved = raw_path.resolve()
        except OSError as exc:
            raise refusal(f'unresolvable fileName {file_name!r}: {exc}') from exc
        if resolved != canon_expected:
            raise refusal(f'error in unexpected file {file_name!r} (expected canonical {canon_expected}): {data}')
        first_line = data.splitlines()[0].strip() if data.splitlines() else ''
        is_secondary = first_line in control_result._SECONDARY
        if first_line.startswith('failed to synthesize'):
            raise refusal(data)
        if not (is_secondary or first_line.startswith(control_result._PROOF_ERRORS) or first_line.startswith(_STRICT_TACTIC_PREFIXES)):
            raise refusal(data)
        decl_name = _decl_for_pos(pos_tuple, decl_spans)
        end_decl_name = _decl_for_pos(end_tuple, decl_spans) if end_tuple is not None else decl_name
        loc = f'{expected_mod}.lean:{pos_tuple[0]}:{pos_tuple[1]}: error: {first_line}'
        records.append((pos_tuple, end_tuple, decl_name, end_decl_name, is_secondary, loc, first_line, ' '.join(data.split())))
    if not records:
        raise refusal(output)
    return records


def verify_rejection(
    name: str,
    expected_mod: str,
    rc: int,
    output: str,
    *,
    expected_file: Path | None = None,
) -> tuple[str, list[str]]:
    records = _extract_json_proof_errors(name, expected_mod, rc, output, expected_file=expected_file)
    required_groups = CASE_EVIDENCE.get(name)
    if not required_groups:
        raise RuntimeError(f'{name}: missing CASE_EVIDENCE entry (sample body: {records[0][7][:300]!r})')
    allowed_decls = CASE_DECLS.get(name)
    if not allowed_decls:
        raise RuntimeError(f'{name}: missing CASE_DECLS entry')

    # EVERY severity-`error` record (including secondary diagnostics such as
    # `` `simp` made no progress ``) MUST start and end inside the same affected
    # declaration for this case.
    for _, _, decl_name, end_decl_name, _, loc, _, body in records:
        if decl_name is None or decl_name not in allowed_decls or end_decl_name != decl_name:
            raise RuntimeError(
                f'{name}: error in unrelated or cross-declaration span ({decl_name!r} -> {end_decl_name!r}) at {loc} '
                f'(allowed={sorted(allowed_decls)}):\n{body[:600]}'
            )

    # Identify exact `[pos, endPos]` source ranges of primary `Not a definitional equality`
    # failures so companion `Type mismatch rfl has type ?m.k = ?m.k` records are accepted
    # ONLY when their complete `[pos, endPos]` range is contained inside a primary
    # definitional-equality diagnostic's `[pos, endPos]` range in the exact same declaration.
    defeq_ranges: list[tuple[str, tuple[int, int], tuple[int, int]]] = []
    for pos_tuple, end_tuple, decl_name, _, is_secondary, _, first_line, _ in records:
        if (
            not is_secondary
            and first_line.startswith('Not a definitional equality')
            and end_tuple is not None
            and decl_name is not None
        ):
            defeq_ranges.append((decl_name, pos_tuple, end_tuple))

    is_correlated_companion: list[bool] = []
    for pos_tuple, end_tuple, decl_name, _, _, _, first_line, body in records:
        correlated = (
            _is_rfl_companion_error(first_line, body)
            and decl_name is not None
            and end_tuple is not None
            and any(
                d == decl_name and p_start <= pos_tuple and end_tuple <= p_end
                for d, p_start, p_end in defeq_ranges
            )
        )
        is_correlated_companion.append(correlated)

    # Every error record MUST be a strict proof-failure error, an in-scope secondary
    # error, a completely range-contained `rfl` companion, or the explicitly scoped
    # `tree_hasher_hash_slices_exact` `hbuf_tier` mismatch.
    for idx, (_, _, decl_name, _, is_secondary, loc, first_line, body) in enumerate(records):
        if (
            is_secondary
            or first_line.startswith(_STRICT_TACTIC_PREFIXES)
            or is_correlated_companion[idx]
            or _is_allowed_slices_tm(name, decl_name, first_line, body)
        ):
            continue
        raise RuntimeError(
            f'{name}: unexpected elaboration error in {decl_name!r} at {loc}:\n{body[:600]}'
        )

    matched_indices: list[int] = []
    used: set[int] = set()
    for req_tokens in required_groups:
        found_idx: int | None = None
        for idx, (_, _, _, _, is_secondary, _, _, body) in enumerate(records):
            if idx in used or is_correlated_companion[idx] or is_secondary:
                continue
            if all(tok in body for tok in req_tokens):
                found_idx = idx
                break
        if found_idx is None:
            raise RuntimeError(
                f'{name}: no distinct primary Lean JSON error record in {expected_mod}.lean matched evidence {req_tokens!r}:\n'
                + '\n---\n'.join(b[:600] for _, _, _, _, _, _, _, b in records[:4])
            )
        used.add(found_idx)
        matched_indices.append(found_idx)

    if name == 'prepared_slice_as_batch_wrong_slot':
        expected_slice_order = (
            'prepared_slice16_as_batch_exact',
            'prepared_slice32_as_batch_exact',
            'prepared_slice64_as_batch_exact',
        )
        matched_order = tuple(records[i][2] for i in matched_indices)
        if matched_order != expected_slice_order:
            raise RuntimeError(
                f'{name}: expected slice macro evidence paired 16/32/64 -> {expected_slice_order!r}, '
                f'got {matched_order!r}'
            )

    matched_loc = records[matched_indices[0]][5]
    return matched_loc, [b for _, _, _, _, _, _, _, b in records]


def reject(
    folder: Path,
    name: str,
    rel_path: str,
    old_text: str,
    new_text: str,
    expected_mod: str,
    prof: str,
    target: str = 'aarch64-apple-darwin',
) -> dict:
    cc.validate_target(target)
    t0 = time.monotonic()
    folder = oc.ensure_disjoint_from_root(folder)
    folder.mkdir(parents=True, exist_ok=False)
    src = oc.stage_workspace(ROOT, folder / 'src')
    f = src / rel_path
    text = f.read_text(encoding='utf-8')
    if text.count(old_text) != 1:
        raise RuntimeError(f'{name}: expected 1 match in {rel_path}, found {text.count(old_text)}')
    f.write_text(text.replace(old_text, new_text, 1), encoding='utf-8')

    aeb = Path(os.environ['AEB']).resolve()
    leanbin = Path(os.environ['LEANBIN']).resolve()
    env = dict(os.environ)
    w = folder / prof
    for d in ('raw', 'gen/Api', 'obj/Api'):
        (w / d).mkdir(parents=True, exist_ok=True)
    c_env = dict(env, CARGO_TARGET_DIR=str(folder / 'cargo-target'), CARGO_NET_OFFLINE='true')
    charon_cmd = [
        'charon', 'cargo', '--sysroot', 'default', '--preset=aeneas',
        '--dest-file', str(w / 'api.llbc'),
    ]
    for s in cc.START_FROM:
        charon_cmd += ['--start-from', s]
    for o in cc.OPAQUE:
        charon_cmd += ['--opaque', o]
    charon_cmd += ['--', '--lib', '--locked', '--target', target]
    if prof == 'release':
        charon_cmd.append('--release')
    p = subprocess.run(
        ['timeout', '-k', '2s', '180s', *charon_cmd],
        cwd=src, env=c_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if p.returncode != 0:
        raise RuntimeError(f'{name}: Charon failed unexpectedly:\n{p.stdout}')
    p = subprocess.run(
        [
            'timeout', '-k', '2s', '120s', 'aeneas', '-backend', 'lean', '-namespace', cc.NS,
            '-split-files', '-no-progress-bar', '-emit-json', '-max-heartbeats', '8000000',
            '-max-recdepth', '16000', '-print-error-emitters', '-filter-trait-methods',
            '-dest', str(w / 'raw'), str(w / 'api.llbc'),
        ],
        cwd=src, env=c_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if p.returncode != 0:
        raise RuntimeError(f'{name}: Aeneas failed unexpectedly:\n{p.stdout}')

    cc.prepare_generated(w / 'raw', w / 'gen' / 'Api', prof)

    libs = [str(w / 'obj'), str(aeb / '.lake/build/lib/lean')]
    for pkg in sorted((aeb / '.lake/packages').iterdir()):
        lib = pkg / '.lake/build/lib/lean'
        if lib.is_dir():
            libs.append(str(lib))
    l_env = dict(env, LEAN_PATH=':'.join(libs))

    def lean_try(lean_src: Path, obj: Path, root: Path, *, json_diag: bool = False):
        cmd = [
            'timeout', '-k', '2s', '120s', str(leanbin / 'lean'), '-s', '192000', '-R', str(root),
            '-Dweak.linter.concreteInstances=false', '-Dweak.linter.style.nameCheck=false',
            '-DwarningAsError=true',
        ]
        if json_diag:
            cmd.append('--json')
        cmd += ['-o', str(obj), str(lean_src)]
        return subprocess.run(cmd, env=l_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    for src_p, obj_p, root_p in (
        (API / 'Checked.lean', w / 'obj' / 'Checked.olean', API),
        (w / 'gen' / 'Api' / 'TypesExternal.lean', w / 'obj' / 'Api' / 'TypesExternal.olean', w / 'gen'),
        (w / 'gen' / 'Api' / 'Types.lean', w / 'obj' / 'Api' / 'Types.olean', w / 'gen'),
        (w / 'gen' / 'Api' / 'FunsExternal.lean', w / 'obj' / 'Api' / 'FunsExternal.olean', w / 'gen'),
        (w / 'gen' / 'Api' / 'Funs.lean', w / 'obj' / 'Api' / 'Funs.olean', w / 'gen'),
    ):
        r = lean_try(src_p, obj_p, root_p)
        if r.returncode != 0:
            raise RuntimeError(f'{name}: prerequisite {src_p.name} failed unexpectedly:\n{r.stdout}')

    for mod in cc.MODULES:
        r = lean_try(CORE_DIR / f'{mod}.lean', w / 'obj' / f'{mod}.olean', CORE_DIR, json_diag=(mod == expected_mod))
        if mod == expected_mod:
            diag, _ = verify_rejection(
                name, expected_mod, r.returncode, r.stdout, expected_file=CORE_DIR / f'{expected_mod}.lean'
            )
            # Compile concrete zero-axiom Lean 4 refutation witness against the mutated
            # extraction so semantically neutral mutations cannot pass as false positives.
            wit_src = w / 'gen' / 'CoreCompleteWitness.lean'
            wit_obj = w / 'obj' / 'CoreCompleteWitness.olean'
            wit_src.write_text(cw.render_witness(name), encoding='utf-8')
            rw = lean_try(wit_src, wit_obj, w / 'gen', json_diag=False)
            if rw.returncode != 0:
                raise RuntimeError(
                    f'{name}: refutation witness CoreCompleteWitness.refutes failed against mutated code:\n'
                    f'{rw.stdout[:1800]}'
                )
            witness_axioms = _check_witness_axioms(name, rw.stdout)
            if name == 'output_reader_fill_drop_root_flag':
                compat_src = w / 'gen' / 'CoreCompleteWitnessCompat.lean'
                compat_obj = w / 'obj' / 'CoreCompleteWitnessCompat.olean'
                compat_src.write_text(cw.render_witness_host_compat_proof(), encoding='utf-8')
                rcmp = lean_try(compat_src, compat_obj, w / 'gen', json_diag=False)
                if rcmp.returncode != 0:
                    raise RuntimeError(
                        f'witness host compatibility theorems failed:\n{rcmp.stdout[:1800]}'
                    )
                _check_compat_axioms(rcmp.stdout)
            return {
                'name': name,
                'root': CASE_ROOTS[name],
                'profile': prof,
                'module': expected_mod,
                'diagnostic': diag,
                'witness_axioms': witness_axioms,
                'seconds': round(time.monotonic() - t0, 2),
            }
        if r.returncode != 0:
            raise RuntimeError(f'{name}: failed earlier in {mod} instead of {expected_mod}:\n{r.stdout[:1200]}')
    raise RuntimeError(f'{name}: expected_mod {expected_mod!r} not in MODULES')


def validate_case_inventory() -> None:
    """Verify exact 1-to-1 consistency across CASES, CASE_ROOTS, CASE_EVIDENCE, CASE_DECLS, and WITNESSES,
    and verify every declaration name in CASE_DECLS exists in its target proof module."""
    names = [c[0] for c in CASES]
    if len(names) != len(set(names)):
        raise RuntimeError('core_complete_controls: duplicate case name in CASES')
    name_set = set(names)
    for label, mapping in (
        ('CASE_ROOTS', CASE_ROOTS),
        ('CASE_EVIDENCE', CASE_EVIDENCE),
        ('CASE_DECLS', CASE_DECLS),
        ('WITNESSES', cw.WITNESSES),
    ):
        if set(mapping) != name_set:
            raise RuntimeError(
                f'core_complete_controls: {label} key mismatch: '
                f'missing={sorted(name_set - set(mapping))}, extra={sorted(set(mapping) - name_set)}'
            )
    mod_decls: dict[str, set[str]] = {}
    for mod in ('XofAndHasher', 'BlockAndBatch', 'TreeAndEach'):
        _, spans = _declaration_spans(CORE_DIR / f'{mod}.lean')
        mod_decls[mod] = {d for d, _, _ in spans if d is not None}
    for name, _, _, _, mod, _ in CASES:
        if mod not in mod_decls:
            raise RuntimeError(f'core_complete_controls: {name} targets unknown module {mod!r}')
        missing = CASE_DECLS[name] - mod_decls[mod]
        if missing:
            raise RuntimeError(
                f'core_complete_controls: {name} CASE_DECLS references missing decl(s) in {mod}.lean: {sorted(missing)}'
            )


def main():
    validate_case_inventory()
    target = cc.validate_target(sys.argv[2] if len(sys.argv) > 2 else 'aarch64-apple-darwin')
    if len(sys.argv) > 1:
        out_dir = oc.ensure_disjoint_from_root(Path(sys.argv[1]))
        out_dir.mkdir(parents=True, exist_ok=False)
    else:
        tmp = Path(tempfile.mkdtemp(prefix='blake3-core-complete-controls-'))
        try:
            out_dir = oc.ensure_disjoint_from_root(tmp)
        except SystemExit:
            tmp.rmdir()
            raise
    aeb = Path(os.environ['AEB']).resolve()
    leanbin = Path(os.environ['LEANBIN']).resolve()
    oc.pinned(dict(os.environ), aeb, leanbin)

    t0 = time.monotonic()
    jobs = max(1, min(int(os.environ.get('JOBS', '6')), len(CASES)))
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futs = {
            pool.submit(reject, out_dir / name, name, rel, old, new, mod, prof, target): name
            for name, rel, old, new, mod, prof in CASES
        }
        for fut in as_completed(futs):
            rec = fut.result()
            results[rec['name']] = rec
            print(
                f'[core-complete-control] PASS {rec["name"]} ({rec["profile"]}, {rec["module"]}, {rec["seconds"]}s): {rec["diagnostic"]}',
                flush=True,
            )

    ordered = [results[c[0]] for c in CASES]
    summary = {
        'target': target,
        'controls': len(ordered),
        'seconds': round(time.monotonic() - t0, 2),
        'cases': ordered,
    }
    (out_dir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print(f'[core-complete-controls] PASS: {len(ordered)}/{len(ordered)} controls rejected in {summary["seconds"]}s')


if __name__ == '__main__':
    main()
