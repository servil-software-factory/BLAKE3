"""Extract all 34 remaining blake3-servil-core public APIs (27 inherent/free
functions + Compressor::{new, on_this_core} + all 5 concrete `Prepared::as_part`
trait impls, bringing total verified blake3-servil-core public API coverage to
91/91 = 100.0% across run.py suites) with Charon + Aeneas, prove 72
zero-runtime-axiom Lean claims parameterized by `CoreHost`, and replay the
exported proof certificate with leanchecker + leanchecker-paranoid in both dev
and release profiles.

Run from the repository root:
    python3 tools/verify/api/core_complete_check.py [OUTPUT_DIR] [TARGET]
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata

if not __debug__:
    raise SystemExit('Proof checks require Python assertions; do not use -O')

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / 'tools' / 'verify' / 'api'
CORE_DIR = API / 'core_complete'
sys.path.insert(0, str(API))
import block
import certificate
import output_check as oc

RUST = '739adecd444342128b4ef32cbbd8352856cb1651'
CHARON = '0.1.341'
AENEAS = 'nightly-2026.12.12-b89ab1e'
LEAN = '611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9'
SPEC_SHA256 = 'ef233d0586e1ba85ea3634be9fefb6721937504579ec50d73b47f300d092fd65'
NS = 'core_api'

START_FROM = (
    'crate::incremental::Hasher::new',
    'crate::OutputReader::position',
    'crate::OutputReader::set_position',
    'crate::OutputReader::fill',
    'crate::block::Block::bytes',
    'crate::block::Block::bytes_mut',
    'crate::block::Block::from_bytes',
    'crate::block::Blocks::from_bytes_zero_padded',
    'crate::block::Blocks::copy_from_slice',
    'crate::block::Blocks::blocks',
    'crate::block::Blocks::len',
    'crate::block::Blocks::is_empty',
    'crate::block::Blocks::as_bytes',
    'crate::block::Batch::bytes',
    'crate::block::Batch::message_len',
    'crate::block::Batch::slot',
    'crate::block::Batch::len',
    'crate::block::Batch::is_empty',
    'crate::block::Prepared::part',
    '{impl crate::block::Prepared for _}',
    'crate::block::Batch::from_blocks_with',
    'crate::throughput::TreeHasher::hash_slices',
    'crate::throughput::TreeHasher::hash_many',
    'crate::throughput::TreeHasher::hash_each',
    'crate::throughput::TreeHasher::hash_each_slices',
    'crate::throughput::TreeHasher::parent_cvs',
    'crate::throughput::hash_many',
    'crate::each::hash_each',
    'crate::each::hash_each_slices',
    'crate::each::update_each',
    'crate::each::finalize_each',
    'crate::throughput::Compressor::new',
    'crate::platform::Platform::to_own_core',
    'crate::throughput::Compressor::on_this_core',
)

OPAQUE = (
    'crate::platform::_::detect',
    'crate::platform::_::xof_many',
    'crate::platform::_::take',
    'crate::platform::_::platform',
    'crate::platform::{impl core::ops::drop::Drop for crate::platform::Sme2Turn}::drop',
    'crate::self_test::fail_stop',
    'crate::self_test::{impl core::ops::drop::Drop for crate::self_test::Failed}::drop',
    'crate::domain::_::from_mode',
    'crate::hasher::_::root_output_block',
    'crate::incremental::_::update',
    'crate::incremental::_::finalize',
    'crate::incremental::_::take_root_hash',
    'crate::incremental::_::reset',
    'crate::block::_::blocks_as_bytes_raw',
    'crate::block::_::blocks_as_bytes_mut_raw',
    'crate::block::_::bytes_align_offset',
    'crate::block::_::bytes_as_blocks_raw',
    'crate::block::_::nonnull_as_blocks_raw',
    'crate::throughput::_::turn_if',
    'crate::throughput::_::hash',
    'crate::throughput::_::hasher',
    'crate::throughput::_::hash_blocks',
    'crate::throughput::_::bare_parent_cvs_on',
    'crate::throughput::_::assume_init_cvs_mut',
    'crate::hash_serial_on',
    'crate::hash_serial_blocks_on',
    'crate::ran',
    'crate::many::hash_many_block_run_checked',
    'crate::many::hash_many_multi_checked',
    'crate::many::sme2_sized',
    'crate::each::hash_each_on',
    'crate::each::update_turn_checked',
    'crate::each::finalize_each_one_window',
)

MODULES = ('XofAndHasher', 'BlockAndBatch', 'TreeAndEach', 'Claims')

CLAIMS = (
    'CoreVerify.hasher_new_exact',
    'CoreVerify.output_reader_position_exact',
    'CoreVerify.output_reader_set_position_exact',
    'CoreVerify.output_reader_set_then_position',
    'CoreVerify.output_reader_fill_empty',
    'CoreVerify.output_reader_fill_refuses_past_end',
    'CoreVerify.output_reader_fill_exact',
    'CoreVerify.output_reader_fill_compose',
    'CoreVerify.block_bytes_exact',
    'CoreVerify.block_bytes_mut_exact',
    'CoreVerify.block_from_bytes_empty',
    'CoreVerify.block_from_bytes_misaligned',
    'CoreVerify.block_from_bytes_partial',
    'CoreVerify.block_from_bytes_aligned_multiple',
    'CoreVerify.blocks_from_bytes_zero_padded_empty',
    'CoreVerify.blocks_from_bytes_zero_padded_overflow',
    'CoreVerify.blocks_from_bytes_zero_padded_short',
    'CoreVerify.blocks_from_bytes_zero_padded_misaligned',
    'CoreVerify.blocks_from_bytes_zero_padded_aligned',
    'CoreVerify.blocks_copy_from_slice_refuses_oversized',
    'CoreVerify.blocks_copy_from_slice_exact',
    'CoreVerify.blocks_blocks_empty',
    'CoreVerify.blocks_blocks_nonempty',
    'CoreVerify.blocks_len_exact',
    'CoreVerify.blocks_is_empty_exact',
    'CoreVerify.blocks_as_bytes_exact',
    'CoreVerify.part_bytes_exact',
    'CoreVerify.part_message_len_exact',
    'CoreVerify.part_slot_exact',
    'CoreVerify.part_len_exact',
    'CoreVerify.part_is_empty_exact',
    'CoreVerify.prepared_part_exact',
    'CoreVerify.prepared_part_refuses_bad_range',
    'CoreVerify.batch_slot_bytes_exact',
    'CoreVerify.batch_from_blocks_with_refuses_overflow',
    'CoreVerify.batch_from_blocks_with_refuses_bad_block_count',
    'CoreVerify.batch_from_blocks_with_exact',
    'CoreVerify.batch_from_blocks_with_invokes_all_indices',
    'CoreVerify.prepared_batch_as_batch_exact',
    'CoreVerify.prepared_slice16_as_batch_exact',
    'CoreVerify.prepared_slice32_as_batch_exact',
    'CoreVerify.prepared_slice64_as_batch_exact',
    'CoreVerify.slices_total_len_exact',
    'CoreVerify.copy_slices_into_exact',
    'CoreVerify.feed_slices_into_exact',
    'CoreVerify.tree_hasher_hash_slices_exact',
    'CoreVerify.tree_hasher_hash_slices_refuses_overflow',
    'CoreVerify.tree_hasher_hash_many_refuses_mismatch',
    'CoreVerify.tree_hasher_hash_many_exact',
    'CoreVerify.tree_hasher_hash_each_refuses_mismatch',
    'CoreVerify.tree_hasher_hash_each_exact',
    'CoreVerify.tree_hasher_hash_each_slices_refuses_mismatch',
    'CoreVerify.tree_hasher_hash_each_slices_exact',
    'CoreVerify.throughput_hash_many_refuses_mismatch',
    'CoreVerify.throughput_hash_many_exact',
    'CoreVerify.throughput_hash_each_refuses_mismatch',
    'CoreVerify.throughput_hash_each_exact',
    'CoreVerify.throughput_hash_each_slices_refuses_mismatch',
    'CoreVerify.throughput_hash_each_slices_exact',
    'CoreVerify.throughput_update_each_refuses_oob',
    'CoreVerify.throughput_update_each_exact',
    'CoreVerify.throughput_finalize_each_refuses_mismatch',
    'CoreVerify.throughput_finalize_each_empty',
    'CoreVerify.throughput_finalize_each_one',
    'CoreVerify.throughput_finalize_each_many',
    'CoreVerify.parent_place_exact',
    'CoreVerify.tree_hasher_parent_cvs_refuses_odd_children',
    'CoreVerify.tree_hasher_parent_cvs_refuses_out_len_mismatch',
    'CoreVerify.tree_hasher_parent_cvs_empty',
    'CoreVerify.tree_hasher_parent_cvs_refuses_odd_first',
    'CoreVerify.tree_hasher_parent_cvs_refuses_nonconsecutive',
    'CoreVerify.tree_hasher_parent_cvs_exact',
    'CoreVerify.compressor_new_exact',
    'CoreVerify.compressor_on_this_core_exact',
    'CoreVerify.hash_many_nonzero_empty_batch_exact',
    'CoreVerify.nonzero_u64_new_spec',
)

DEFINITIONS = (
    'core_api.hasher.CvStack.new',
    'core_api.hasher.ChunkState.new',
    'core_api.incremental.stage.Stage.new',
    'core_api.incremental.Hasher.new',
    'core_api.domain.Domain.impl.key',
    'core_api.domain.Domain.impl.flags',
    'core_api.Mode.key_and_flags',
    'core_api.Mode.key',
    'core_api.OutputReader.position',
    'core_api.OutputReader.remaining',
    'core_api.OutputReader.set_position',
    'core_api.OutputReader.fill_one_block',
    'core_api.OutputReader.fill',
    'core_api.block.Block.bytes',
    'core_api.block.Block.bytes_mut',
    'core_api.block.Block.from_bytes',
    'core_api.block.Blocks.from_parts',
    'core_api.block.Blocks.from_bytes_zero_padded',
    'core_api.block.Blocks.copy_from_slice',
    'core_api.block.Blocks.blocks',
    'core_api.block.Blocks.impl.len',
    'core_api.block.Blocks.is_empty',
    'core_api.block.Blocks.as_bytes',
    'core_api.block.Batch.impl.bytes',
    'core_api.block.Batch.impl.message_len',
    'core_api.block.Batch.impl.slot',
    'core_api.block.Batch.len',
    'core_api.block.Batch.is_empty',
    'core_api.block.Batch.part',
    'core_api.block.Prepared.part.default',
    'core_api.block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch',
    'core_api.SliceArrayU816.Insts.Blake3_servil_coreBlockPrepared.as_batch',
    'core_api.SliceArrayU832.Insts.Blake3_servil_coreBlockPrepared.as_batch',
    'core_api.SliceArrayU864.Insts.Blake3_servil_coreBlockPrepared.as_batch',
    'core_api.block.batch_slot_bytes',
    'core_api.block.Batch.from_blocks_with_loop',
    'core_api.block.Batch.from_blocks_with',
    'core_api.many.packed',
    'core_api.many.slot_len',
    'core_api.many.assert_slots',
    'core_api.many.hash_many_on',
    'core_api.hash_many_serial_from',
    'core_api.hash_many_serial',
    'core_api.throughput.TreeHasher.slices_total_len_tco',
    'core_api.throughput.TreeHasher.slices_total_len',
    'core_api.throughput.TreeHasher.copy_slices_tco',
    'core_api.throughput.TreeHasher.copy_slices_into',
    'core_api.throughput.TreeHasher.feed_slices_tco',
    'core_api.throughput.TreeHasher.feed_slices_into',
    'core_api.throughput.TreeHasher.hash_slices_chunk',
    'core_api.throughput.TreeHasher.hash_slices_long',
    'core_api.throughput.TreeHasher.hash_slices',
    'core_api.throughput.TreeHasher.hash_many',
    'core_api.throughput.TreeHasher.hash_each',
    'core_api.throughput.TreeHasher.hash_each_slices',
    'core_api.throughput.parent_place',
    'core_api.throughput.TreeHasher.parent_cvs_loop0',
    'core_api.throughput.TreeHasher.parent_cvs_loop1_loop0',
    'core_api.throughput.TreeHasher.parent_cvs_loop1_loop1',
    'core_api.throughput.TreeHasher.parent_cvs_loop1',
    'core_api.throughput.TreeHasher.parent_cvs',
    'core_api.throughput.hash_many',
    'core_api.each.hash_each',
    'core_api.each.hash_each_slices',
    'core_api.each.check_piece_indices_tco',
    'core_api.each.check_piece_indices',
    'core_api.each.update_turn',
    'core_api.each.update_each',
    'core_api.each.finalize_each_windows_loop',
    'core_api.each.finalize_each_windows',
    'core_api.each.finalize_each',
    'core_api.throughput.Compressor.new',
    'core_api.platform.Platform.to_own_core',
    'core_api.throughput.Compressor.on_this_core',
)

SIGNATURES_FILE = CORE_DIR / 'Signatures.lean'
SIGNATURES = SIGNATURES_FILE.read_text(encoding='utf-8')

SUPPORTED_TARGETS = ('aarch64-apple-darwin',)

_EXPECTED_TYPES_IMPORTS = ['Aeneas', 'Api.TypesExternal']
_EXPECTED_FUNS_IMPORTS = ['Aeneas', 'Api.Types', 'Api.FunsExternal']
_ALLOWED_TYPES_PREFIXES = (
    'module',
    'public import ',
    '@[',
    'open ',
    'set_option ',
    f'namespace {NS}',
    f'end {NS}',
    'structure ',
    'inductive ',
    '| ',
    'def ',
    '}',
)
_ALLOWED_TOP_PREFIXES = (
    'module',
    'public import ',
    '@[',
    'open ',
    'set_option ',
    'noncomputable section',
    f'namespace {NS}',
    f'end {NS}',
    'variable [CoreHost]',
    'def',
    'impl_def',
    'partial_fixpoint',
    '}',
)

# Exact directional dev -> release lowering rules per permitted changed definition.
# Every changed definition in Funs.lean MUST normalize byte-for-byte from dev to release
# strictly via these exact live-code rules (zero residual diff permitted).
EXPECTED_DELTA_RULES: dict[str, tuple[tuple[str, str | None], ...]] = {
    'block.Blocks.from_zero_padded': (
        ('      let i2 ← used - 1#usize', '      let i2 ← lift (Std.Usize.wrapping_sub used 1#usize)'),
    ),
    'block.Blocks.chunk_tail': (
        ('  let chunk_blocks ← chunk_index * i', '  let chunk_blocks ← lift (Std.Usize.wrapping_mul chunk_index i)'),
        ('  let chunk_bytes ← chunk_index * CHUNK_LEN', '  let chunk_bytes ← lift (Std.Usize.wrapping_mul chunk_index CHUNK_LEN)'),
        ('  let i1 ← self.len - chunk_bytes', '  let i1 ← lift (Std.Usize.wrapping_sub self.len chunk_bytes)'),
    ),
    'block.Batch.part': (
        ('      let i2 ← messages.start * self.slot', '      let i2 ← lift (Std.Usize.wrapping_mul messages.start self.slot)'),
        ('      let i3 ← messages.end * self.slot', '      let i3 ← lift (Std.Usize.wrapping_mul messages.end self.slot)'),
    ),
    'each.finalize_each_windows_loop.body': (
        ('    let i2 ← i1 - off', '    let i2 ← lift (Std.Usize.wrapping_sub i1 off)'),
        ('    let «end» ← off + n', '    let «end» ← lift (Std.Usize.wrapping_add off n)'),
    ),
    'many.assert_slots': (
        (
            '  if b\n'
            '  then\n'
            '    let i2 ← len % BLOCK_LEN\n'
            '    if i2 = 0#usize\n'
            '    then ok ()\n'
            '    else\n'
            '      if slot = len\n'
            '      then ok ()\n'
            '      else\n'
            '        let ce ← core.slice.Slice.chunks_exact input slot\n'
            '        let (b1, _) ←\n'
            '          core.iter.traits.iterator.Iterator.all.default\n'
            '            (core.iter.traits.iterator.IteratorChunksExact Std.U8)\n'
            '            many.assert_slots.closure.Insts.CoreOpsFunctionFnMutTupleShared1SliceU8Bool\n'
            '            ce len\n'
            '        massert b1\n'
            '        ok ()',
            '  if b\n'
            '  then ok ()',
        ),
    ),
    'OutputReader.fill_one_block': (
        ('  let i4 ← self.position_within_block + i3', '  let i4 ← lift (Std.U8.wrapping_add self.position_within_block i3)'),
        ('    let i6 ← self.inner.counter + 1#u64', '    let i6 ← lift (Std.U64.wrapping_add self.inner.counter 1#u64)'),
    ),
    'OutputReader.position': (
        ('  let i1 ← self.inner.counter * i', '  let i1 ← lift (Std.U64.wrapping_mul self.inner.counter i)'),
        ('  i1 + i2', '  ok (Std.U64.wrapping_add i1 i2)'),
    ),
    'OutputReader.remaining': (
        ('  core.num.U64.MAX - i', '  ok (Std.U64.wrapping_sub core.num.U64.MAX i)'),
    ),
    'OutputReader.fill': (
        (
            '        let full_blocks_len ← full_blocks * BLOCK_LEN\n'
            '        let self2 ←\n'
            '          do\n'
            '          massert ((full_blocks = 0#usize) || (self1.position_within_block =\n'
            '            0#u8))\n'
            '          if full_blocks = 0#usize\n'
            '          then ok self1\n'
            '          else ok self1\n'
            '        let ((full, rest), split_at_mut_back) ←\n'
            '          core.slice.Slice.split_at_mut buf1 full_blocks_len\n'
            '        let i4 ← ROOT\n'
            '        let i5 ← lift (self2.inner.flags ||| i4)\n'
            '        let full1 ←\n'
            '          platform.Platform.xof_many self2.inner.platform\n'
            '            self2.inner.input_chaining_value self2.inner.block\n'
            '            self2.inner.block_len self2.inner.counter i5 full\n'
            '        let i6 ← lift (UScalar.cast .U64 full_blocks)\n'
            '        let i7 ← self2.inner.counter + i6\n'
            '        let b2 ← core.slice.Slice.is_empty rest\n'
            '        let i8 := Slice.len rest\n'
            '        massert (b2 || (i8 < BLOCK_LEN))\n'
            '        if b2\n'
            '        then\n'
            '          let buf2 := split_at_mut_back (full1, rest)\n'
            '          let buf3 := fill_one_block_back buf2\n'
            '          ok ({ self2 with inner := { self2.inner with counter := i7 } }, buf3)\n'
            '        else\n'
            '          let (tail, fill_one_block_back1, self3) ←\n'
            '            OutputReader.fill_one_block\n'
            '              { self2 with inner := { self2.inner with counter := i7 } } rest\n'
            '          let b3 ← core.slice.Slice.is_empty tail\n'
            '          massert b3\n'
            '          let rest1 := fill_one_block_back1 tail\n'
            '          let buf2 := split_at_mut_back (full1, rest1)\n'
            '          let buf3 := fill_one_block_back buf2\n'
            '          ok (self3, buf3)',
            '        let full_blocks_len ←\n'
            '          lift (Std.Usize.wrapping_mul full_blocks BLOCK_LEN)\n'
            '        let ((full, rest), split_at_mut_back) ←\n'
            '          core.slice.Slice.split_at_mut buf1 full_blocks_len\n'
            '        let i4 ← ROOT\n'
            '        let i5 ← lift (self1.inner.flags ||| i4)\n'
            '        let full1 ←\n'
            '          platform.Platform.xof_many self1.inner.platform\n'
            '            self1.inner.input_chaining_value self1.inner.block\n'
            '            self1.inner.block_len self1.inner.counter i5 full\n'
            '        let i6 ← lift (UScalar.cast .U64 full_blocks)\n'
            '        let i7 ← lift (Std.U64.wrapping_add self1.inner.counter i6)\n'
            '        let b2 ← core.slice.Slice.is_empty rest\n'
            '        if b2\n'
            '        then\n'
            '          let buf2 := split_at_mut_back (full1, rest)\n'
            '          let buf3 := fill_one_block_back buf2\n'
            '          ok ({ self1 with inner := { self1.inner with counter := i7 } }, buf3)\n'
            '        else\n'
            '          let (tail, fill_one_block_back1, self2) ←\n'
            '            OutputReader.fill_one_block\n'
            '              { self1 with inner := { self1.inner with counter := i7 } } rest\n'
            '          let rest1 := fill_one_block_back1 tail\n'
            '          let buf2 := split_at_mut_back (full1, rest1)\n'
            '          let buf3 := fill_one_block_back buf2\n'
            '          ok (self2, buf3)',
        ),
        (
            '      let full_blocks_len ← full_blocks * BLOCK_LEN\n'
            '      massert ((full_blocks = 0#usize) || (self.position_within_block = 0#u8))',
            '      let full_blocks_len ←\n'
            '        lift (Std.Usize.wrapping_mul full_blocks BLOCK_LEN)',
        ),
        (
            '      let i7 ← self.inner.counter + i6',
            '      let i7 ← lift (Std.U64.wrapping_add self.inner.counter i6)',
        ),
        (
            '      let i8 := Slice.len rest\n'
            '      massert (b1 || (i8 < BLOCK_LEN))',
            None,
        ),
        (
            '        let b2 ← core.slice.Slice.is_empty tail\n'
            '        massert b2',
            None,
        ),
    ),
    'throughput.parent_place': (
        ('  let i3 ← 1#u64 <<< throughput.LEVEL_SHIFT', '  let i3 ← lift (Std.U64.wrapping_shl 1#u64 throughput.LEVEL_SHIFT)'),
        ('  let i4 ← i2 + i3', '  let i4 ← lift (Std.U64.wrapping_add i2 i3)'),
        ('  let i6 ← i5 >>> 1#i32', '  let i6 ← lift (Std.U64.wrapping_shr i5 (IScalar.hcast .U32 1#i32))'),
        ('  let i7 ← i4 + i6', '  let i7 ← lift (Std.U64.wrapping_add i4 i6)'),
    ),
    'throughput.Cv.level': (
        ('  let i1 ← i >>> throughput.LEVEL_SHIFT', '  let i1 ← lift (Std.U64.wrapping_shr i throughput.LEVEL_SHIFT)'),
        ('  i2 - 1#u32', '  ok (Std.U32.wrapping_sub i2 1#u32)'),
    ),
    'throughput.TreeHasher.copy_slices_tco': (
        ('    let «end» ← off + i', '    let «end» ← lift (Std.Usize.wrapping_add off i)'),
    ),
    'throughput.TreeHasher.parent_cvs_loop0.body': (
        ('    let i2 ← base + i1', '    let i2 ← lift (Std.U64.wrapping_add base i1)'),
    ),
    'throughput.TreeHasher.parent_cvs_loop1_loop0.body': (
        ('    let i1 ← c_off + i', '    let i1 ← lift (Std.Usize.wrapping_add c_off i)'),
        ('    let i2 ← i + 1#usize', '    let i2 ← lift (Std.Usize.wrapping_add i 1#usize)'),
    ),
    'throughput.TreeHasher.parent_cvs_loop1_loop1.body': (
        ('    let i ← p_off + j', '    let i ← lift (Std.Usize.wrapping_add p_off j)'),
        ('    let i1 ← 2#usize * j', '    let i1 ← lift (Std.Usize.wrapping_mul 2#usize j)'),
        ('    let i2 ← c_off + i1', '    let i2 ← lift (Std.Usize.wrapping_add c_off i1)'),
        ('    let j1 ← j + 1#usize', '    let j1 ← lift (Std.Usize.wrapping_add j 1#usize)'),
    ),
    'throughput.TreeHasher.parent_cvs_loop1.body': (
        (
            '    let i1 ← 2#usize * throughput.TreeHasher.parent_cvs.PAIRS',
            '    let i1 ←\n'
            '      lift (Std.Usize.wrapping_mul 2#usize\n'
            '        throughput.TreeHasher.parent_cvs.PAIRS)',
        ),
        ('    let i2 ← c_off + i1', '    let i2 ← lift (Std.Usize.wrapping_add c_off i1)'),
        ('    let c_len ← c_end - c_off', '    let c_len ← lift (Std.Usize.wrapping_sub c_end c_off)'),
    ),
}

EXPECTED_PROFILE_DELTA_DEFS = frozenset(EXPECTED_DELTA_RULES.keys())
EXPECTED_RELEASE_WRAPPING_OPS = 34
EXPECTED_DEV_MASSERT = 11
EXPECTED_RELEASE_MASSERT = 4

_IDENT_CONT_RE = re.compile(r"[A-Za-z0-9_»']")
_ALLOWED_FRENCH_IDENTS = frozenset({'end'})
_ALLOWED_GEN_NON_ASCII = frozenset({'«', '»', '×', '←', '→', '¬'})
_ALLOWED_SIG_NON_ASCII = frozenset({'«', '»', '×', '←', '→', '∀', '∃', '∈', '∧', '∨', '≠', '≤', '≥', '¬', '↑', '↔', '⟨', '⟩', '·'})
_ALLOWED_SIG_COREVERIFY_HELPERS = frozenset({
    'Block64', 'Bytes32', 'CV', 'xofByte', 'ReaderInv', 'blocksPerNat',
    'expectedSlotBytes', 'batchFoldSlots', 'concatSlices', 'PartZeroPadded',
    'PartGeometry', 'PartValid', 'partMessage', 'ModeKeySpec',
    'parentPlaceNat', 'parentPlaceNat_lt', 'lt_pow_of_le_max',
})
_AENEAS_SCALAR_SUFFIXES = frozenset({
    'usize', 'isize', 'u8', 'u16', 'u32', 'u64', 'u128', 'i8', 'i16', 'i32', 'i64', 'i128',
})
_WRAPPING_OP_NAMES = frozenset({
    'wrapping_add', 'wrapping_sub', 'wrapping_mul', 'wrapping_neg', 'wrapping_shl', 'wrapping_shr',
})
_FORBIDDEN_ANYWHERE_TOKENS = frozenset({
    'run_cmd', 'run_meta', 'run_elab', 'macro', 'macro_rules', 'syntax',
    'declare_syntax_cat', 'elab', 'elab_rules', 'axiom', 'opaque', 'attribute',
    'local', 'scoped', 'export', 'notation', 'infix', 'infixl', 'infixr',
    'prefix', 'postfix', 'initialize', 'builtin_initialize', 'register_simp_attr',
    'theorem', 'lemma', 'abbrev', 'example', 'mutual', 'universe', 'class', 'instance',
})
_TOP_ONLY_FUNS_TOKENS = frozenset({
    'def', 'impl_def', 'partial_fixpoint', 'import', 'set_option', 'open',
    'module', 'namespace', 'section', 'variable', 'noncomputable', 'end',
    'structure', 'inductive',
})
_TOP_ONLY_TYPES_TOKENS = frozenset({
    'structure', 'inductive', 'def', 'impl_def', 'partial_fixpoint', 'import',
    'set_option', 'open', 'module', 'namespace', 'section', 'variable',
    'noncomputable', 'end',
})


def _is_lean_letter_like(ch: str) -> bool:
    """Exact mirror of Lean 4.36.0 `Init/Meta/Defs.lean` `isLetterLike`."""
    cp = ord(ch)
    return (
        (0x03B1 <= cp <= 0x03C9 and cp != 0x03BB)
        or (0x0391 <= cp <= 0x03A9 and cp != 0x03A0 and cp != 0x03A3)
        or (0x03CA <= cp <= 0x03FB)
        or (0x1F00 <= cp <= 0x1FFE)
        or (0x2100 <= cp <= 0x214F)
        or (0x1D49C <= cp <= 0x1D59F)
        or (0x00C0 <= cp <= 0x00FF and cp != 0x00D7 and cp != 0x00F7)
        or (0x0100 <= cp <= 0x017F)
    )


def _is_lean_subscript_alnum(ch: str) -> bool:
    """Exact mirror of Lean 4.36.0 `Init/Meta/Defs.lean` `isSubScriptAlnum`."""
    cp = ord(ch)
    return (
        (0x2080 <= cp <= 0x2089)
        or (0x2090 <= cp <= 0x209C)
        or (0x1D62 <= cp <= 0x1D6A)
        or cp == 0x2C7C
    )


def _is_lean_id_start(ch: str) -> bool:
    """Exact mirror of Lean 4.36.0 `isIdFirst` (plus French-quote open `«`)."""
    cp = ord(ch)
    ascii_alpha = (0x41 <= cp <= 0x5A) or (0x61 <= cp <= 0x7A)
    return ascii_alpha or ch == '_' or ch == '«' or _is_lean_letter_like(ch)


def _is_lean_id_part(ch: str) -> bool:
    """Exact mirror of Lean 4.36.0 `isIdRest`."""
    cp = ord(ch)
    ascii_alnum = (0x30 <= cp <= 0x39) or (0x41 <= cp <= 0x5A) or (0x61 <= cp <= 0x7A)
    return (
        ascii_alnum
        or ch in "_!?'"
        or _is_lean_letter_like(ch)
        or _is_lean_subscript_alnum(ch)
    )


def _scan_lean_tokens(code: str, *, label: str = 'core_complete_check') -> list[tuple[str, str, int, int]]:
    """Lean-4-aware token scanner over strictly masked Lean code.

    Emits `(kind, text, line_no, col_no)` (1-based line, 0-based column) with
    `kind` in `{'ident', 'num', 'hash', 'str', 'punct'}`. Rejects numeral-,
    projection-, and French-quoted-identifier-adjacent tokens (`0def`, `0run_cmd`,
    `0#eval`, `x.1def`, `«end»run_cmd`) that Lean splits into distinct tokens.
    """
    tokens: list[tuple[str, str, int, int]] = []
    i, n = 0, len(code)
    line_no = 1
    line_start = 0
    while i < n:
        ch = code[i]
        if ch == '\n':
            line_no += 1
            i += 1
            line_start = i
            continue
        if ch == ' ':
            i += 1
            continue
        col = i - line_start
        if ch == '"':
            j = i + 1
            while j < n and code[j] != '"':
                j += 1
            if j >= n:
                raise RuntimeError(f'{label}: unterminated masked string literal at line {line_no}:{col}')
            tokens.append(('str', code[i:j + 1], line_no, col))
            i = j + 1
            continue
        if ch.isdigit():
            j = i
            if ch == '0' and j + 1 < n and code[j + 1] in 'xXbBoO':
                radix = code[j + 1].lower()
                allowed = (
                    '0123456789abcdefABCDEF_' if radix == 'x'
                    else '01_' if radix == 'b'
                    else '01234567_'
                )
                k = j + 2
                while k < n and code[k] in allowed:
                    k += 1
                if k == j + 2:
                    raise RuntimeError(f'{label}: malformed radix numeral at line {line_no}:{col}')
                j = k
            else:
                while j < n and (code[j].isdigit() or code[j] == '_'):
                    j += 1
            if j < n and code[j] == '#':
                k = j + 1
                while k < n and _is_lean_id_part(code[k]):
                    k += 1
                suf = code[j + 1:k]
                if suf not in _AENEAS_SCALAR_SUFFIXES:
                    raise RuntimeError(
                        f'{label}: forbidden numeral-adjacent hash token `{code[i:k]}` at line {line_no}:{col}'
                    )
                j = k
            if j < n and (_is_lean_id_start(code[j]) or code[j] == '#' or _is_lean_id_part(code[j])):
                raise RuntimeError(
                    f'{label}: forbidden numeral-adjacent identifier/command at line {line_no}:{col}: '
                    f'{code[i:min(n, j + 20)]!r}'
                )
            tokens.append(('num', code[i:j], line_no, col))
            i = j
            continue
        if ch == '#':
            j = i + 1
            while j < n and _is_lean_id_part(code[j]):
                j += 1
            tokens.append(('hash', code[i:j], line_no, col))
            i = j
            continue
        if _is_lean_id_start(ch):
            j = i
            while j < n:
                if code[j] == '«':
                    end_f = code.find('»', j + 1)
                    if end_f == -1:
                        raise RuntimeError(f'{label}: unterminated French identifier at line {line_no}:{col}')
                    j = end_f + 1
                    # A French-quoted component (`«end»`) ends its identifier segment;
                    # immediately adjoining identifier/command text (`«end»run_cmd`) is split by Lean.
                    if j < n and (_is_lean_id_start(code[j]) or _is_lean_id_part(code[j]) or code[j] == '#'):
                        raise RuntimeError(
                            f'{label}: forbidden French-identifier-adjacent token at line {line_no}:{col}: '
                            f'{code[i:min(n, j + 20)]!r}'
                        )
                    if j < n and code[j] == '.' and j + 1 < n and (_is_lean_id_start(code[j + 1]) or code[j + 1].isdigit()):
                        continue
                    break
                elif _is_lean_id_part(code[j]):
                    j += 1
                elif code[j] == '.' and j + 1 < n and (_is_lean_id_start(code[j + 1]) or code[j + 1].isdigit()):
                    if code[j + 1].isdigit():
                        k = j + 1
                        while k < n and code[k].isdigit():
                            k += 1
                        if k < n and (_is_lean_id_start(code[k]) or code[k] == '#' or _is_lean_id_part(code[k])):
                            raise RuntimeError(
                                f'{label}: forbidden projection-adjacent identifier/command at line {line_no}:{col}: '
                                f'{code[i:min(n, k + 20)]!r}'
                            )
                        j = k
                    else:
                        j += 1
                else:
                    break
            tokens.append(('ident', code[i:j], line_no, col))
            i = j
            continue
        tokens.append(('punct', ch, line_no, col))
        i += 1
    return tokens


def _validate_tokens_for_file(
    code: str,
    *,
    is_types: bool,
    allow_host_var: bool,
    attr_tail_lines: dict[int, tuple[int, str]],
    label: str,
) -> None:
    """Enforce strict character, bang-operator, and token-level command/declaration isolation
    on every line of generated Funs.lean / Types.lean."""
    for idx, ch in enumerate(code):
        if ord(ch) >= 128 and ch not in _ALLOWED_GEN_NON_ASCII:
            ln = code.count('\n', 0, idx) + 1
            raise RuntimeError(
                f'{label}: unsupported non-ASCII character {ch!r} (U+{ord(ch):04X}) in live code at line {ln}'
            )
        if ch == '!' and (idx + 1 >= len(code) or code[idx + 1] != '='):
            ln = code.count('\n', 0, idx) + 1
            raise RuntimeError(f'{label}: forbidden `!` operator/interpolation token in live code at line {ln}')
    tokens = _scan_lean_tokens(code, label=label)
    by_line: dict[int, list[tuple[str, str, int]]] = {}
    for kind, text, ln, col in tokens:
        by_line.setdefault(ln, []).append((kind, text, col))
    top_only = _TOP_ONLY_TYPES_TOKENS if is_types else _TOP_ONLY_FUNS_TOKENS
    for ln, line_toks in by_line.items():
        first_kind, first_text, first_col = line_toks[0]
        for idx, (kind, text, col) in enumerate(line_toks):
            if kind == 'hash':
                raise RuntimeError(f'{label}: forbidden `#` command `{text}` at line {ln}:{col}')
            if kind != 'ident':
                continue
            if text in _FORBIDDEN_ANYWHERE_TOKENS:
                raise RuntimeError(f'{label}: forbidden Lean command/declaration token `{text}` at line {ln}:{col}')
            if text not in top_only:
                continue
            # Top-only keywords are forbidden on all indented lines.
            if first_col > 0:
                raise RuntimeError(f'{label}: forbidden indented keyword `{text}` at line {ln}:{col}')
            # Column-0 line: allow only exact canonical positions.
            if col == 0:
                if is_types and text in ('impl_def', 'partial_fixpoint', 'section', 'variable', 'noncomputable'):
                    raise RuntimeError(f'{label}: forbidden keyword `{text}` in Types.lean at line {ln}:{col}')
                if not is_types and text in ('structure', 'inductive'):
                    raise RuntimeError(f'{label}: forbidden keyword `{text}` in Funs.lean at line {ln}:{col}')
                if text == 'variable' and not allow_host_var:
                    raise RuntimeError(f'{label}: unexpected `variable` in raw file at line {ln}:{col}')
                continue
            # Non-zero column on a column-0 line: only exact canonical headers permitted.
            if idx == 1 and first_text == 'public' and text == 'import':
                continue
            if not is_types and idx == 1 and first_text == 'noncomputable' and text == 'section' and len(line_toks) == 2:
                continue
            if ln in attr_tail_lines:
                tail_start_col, tail_text = attr_tail_lines[ln]
                if not is_types and col == tail_start_col and text in ('def', 'impl_def'):
                    continue
                if tail_text == 'public section' and text == 'section' and col > tail_start_col:
                    continue
            raise RuntimeError(
                f'{label}: forbidden mid-line declaration/command keyword `{text}` at line {ln}:{col}'
            )


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise RuntimeError(msg)


def mask_lean_code_strict(text: str) -> str:
    """Strict Lean lexical masker preserving line/column coordinates.

    Rejects CR/CRLF line endings, Lean character literals (single quotes not
    attached as identifier primes), raw/interpolated/multiline strings, and
    unterminated block comments or French-quoted identifiers.
    """
    if '\r' in text:
        raise RuntimeError('core_complete_check: CR/CRLF line endings are forbidden in Lean files')
    out: list[str] = []
    i, n = 0, len(text)
    block_depth = 0
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ''
        if block_depth > 0:
            if ch == '/' and nxt == '-':
                block_depth += 1
                out.append('  ')
                i += 2
            elif ch == '-' and nxt == '/':
                block_depth -= 1
                out.append('  ')
                i += 2
            else:
                out.append('\n' if ch == '\n' else ' ')
                i += 1
            continue
        if ch == '/' and nxt == '-':
            block_depth = 1
            out.append('  ')
            i += 2
            continue
        if ch == '-' and nxt == '-':
            while i < n and text[i] != '\n':
                out.append(' ')
                i += 1
            continue
        if ch == '«':
            start_f = i + 1
            out.append('«')
            i += 1
            while i < n and text[i] != '»':
                if text[i] == '\n':
                    raise RuntimeError('core_complete_check: multiline French-quoted identifier is forbidden')
                out.append(text[i])
                i += 1
            if i >= n:
                raise RuntimeError('core_complete_check: unterminated French-quoted identifier')
            inner_ident = text[start_f:i]
            if inner_ident not in _ALLOWED_FRENCH_IDENTS:
                raise RuntimeError(f'core_complete_check: unsupported French-quoted identifier `«{inner_ident}»`')
            out.append('»')
            i += 1
            continue
        if ch == "'":
            # Allow identifier primes (`back'a`, `x'`) and `xs[i]'h` proof-term
            # indexing, while forbidding all Lean character literals (`'"'`, `'a'`, `'\n'`).
            prev = text[i - 1] if i > 0 else ''
            if prev == ']':
                if nxt == '\\' or nxt == '"' or (i + 2 < n and text[i + 2] == "'"):
                    raise RuntimeError('core_complete_check: Lean character literal is forbidden in generated grammar')
            elif not (prev and _IDENT_CONT_RE.match(prev)):
                raise RuntimeError('core_complete_check: Lean character literal is forbidden in generated grammar')
            out.append("'")
            i += 1
            continue
        if ch == '»':
            raise RuntimeError('core_complete_check: unmatched French-quote closer `»`')
        if ch == '"':
            # Reject all raw string prefixes (`r"`, `r#"`, `r##"`, ...) and interpolated strings
            # (both adjacent `s!"..."` and whitespace/comment-separated `s! "..."` / `m! "..."` / `f! "..."`).
            k = i - 1
            while k >= 0 and text[k] == '#':
                k -= 1
            if k >= 0 and text[k] == 'r' and (k == 0 or not _IDENT_CONT_RE.match(text[k - 1])):
                raise RuntimeError('core_complete_check: raw string literal is forbidden')
            prev_live = ''.join(out).rstrip(' \n')
            if prev_live.endswith('!'):
                raise RuntimeError('core_complete_check: interpolated string literal is forbidden')
            out.append('"')
            i += 1
            while i < n:
                sc = text[i]
                if sc == '\\':
                    if i + 1 >= n or text[i + 1] == '\n':
                        raise RuntimeError('core_complete_check: invalid string escape')
                    out.append('  ')
                    i += 2
                elif sc == '\n':
                    raise RuntimeError('core_complete_check: multiline string literal is forbidden')
                elif sc == '"':
                    out.append('"')
                    i += 1
                    break
                else:
                    out.append(' ')
                    i += 1
            else:
                raise RuntimeError('core_complete_check: unterminated string literal')
            continue
        out.append(ch)
        i += 1
    if block_depth != 0:
        raise RuntimeError('core_complete_check: unterminated block comment')
    return ''.join(out)


def _consume_attr_block(code_lines: list[str], start: int, *, allow_def: bool, label: str) -> tuple[int, str]:
    """Shared balanced `@[...]` attribute block parser for both validator and partitioner.

    Returns `(end_idx_inclusive, tail_after_closing_bracket)`.
    """
    n = len(code_lines)
    j = start
    s0 = code_lines[j].strip()
    if not s0.startswith('@['):
        raise RuntimeError(f'{label}: expected `@[` at line {j + 1}')
    depth, close_pos = oc._consume_attr_bracket(s0, 1, 0)
    inside = s0[:close_pos + 1] if close_pos is not None else s0
    if oc._DECL_HEAD_RE.search(inside):
        raise RuntimeError(f'{label}: unexpected declaration keyword inside attribute at line {j + 1}: {s0!r}')
    while depth > 0:
        j += 1
        if j >= n:
            raise RuntimeError(f'{label}: unterminated `@[...]` attribute starting at line {start + 1}')
        cln = code_lines[j]
        s = cln.strip()
        if not s:
            continue
        leading_ws = len(cln) - len(cln.lstrip(' '))
        if leading_ws == 0 and not s.startswith(']'):
            raise RuntimeError(f'{label}: malformed multiline attribute at line {j + 1}: {s!r}')
        depth, close_pos = oc._consume_attr_bracket(s, 0, depth)
        inside = s[:close_pos + 1] if close_pos is not None else s
        if oc._DECL_HEAD_RE.search(inside):
            raise RuntimeError(f'{label}: unexpected declaration keyword inside attribute at line {j + 1}: {s!r}')
    assert_pos = close_pos
    _require(assert_pos is not None, f'{label}: internal attribute bracket tracking error at line {j + 1}')
    tail = code_lines[j].strip()[assert_pos + 1:].strip()
    oc._validate_attr_tail(tail, allow_def=allow_def, label=label, line_no=j + 1)
    return j, tail


def validate_target(target: str) -> str:
    if target not in SUPPORTED_TARGETS:
        raise SystemExit(
            f'unsupported target {target!r} (supported targets: {", ".join(SUPPORTED_TARGETS)})'
        )
    return target


def _validate_funs_lexical_structure(raw_text: str, code: str, *, allow_host_var: bool) -> list[str]:
    if '\r' in raw_text or '\r' in code:
        raise RuntimeError('core_complete_check: CR/CRLF line endings are forbidden')
    if '\t' in code:
        raise RuntimeError('core_complete_check: tab character in live Lean code is forbidden')
    imports = oc._validate_canonical_imports(raw_text, code, label='core_complete_check')
    raw_lines = raw_text.splitlines()
    code_lines = code.splitlines()
    _require(len(raw_lines) == len(code_lines), 'core_complete_check: masked line count mismatch')
    attr_tail_lines: dict[int, tuple[int, str]] = {}
    i, n = 0, len(code_lines)
    in_def = False
    while i < n:
        rln = raw_lines[i]
        cln = code_lines[i]
        s = cln.strip()
        if not s:
            i += 1
            continue
        oc._forbid_non_scalar_hash(cln, label='core_complete_check', line_no=i + 1)
        leading_ws = len(cln) - len(cln.lstrip(' '))
        if leading_ws > 0:
            if oc._is_decl_start(s):
                raise RuntimeError(f'core_complete_check: unexpected indented declaration/command at line {i + 1}: {s!r}')
            i += 1
            continue
        if not any(
            s == p if p in ('module', 'noncomputable section', f'namespace {NS}', f'end {NS}', 'variable [CoreHost]', 'partial_fixpoint', '}')
            else (s == p or s.startswith(p + ' ')) if p in ('def', 'impl_def')
            else s.startswith(p)
            for p in _ALLOWED_TOP_PREFIXES
        ):
            raise RuntimeError(f'core_complete_check: unrecognized top-level Lean syntax at line {i + 1}: {s!r}')
        if s == 'variable [CoreHost]' and not allow_host_var:
            raise RuntimeError(f'core_complete_check: unexpected `variable [CoreHost]` in raw Funs.lean at line {i + 1}')
        if s in (f'namespace {NS}', f'end {NS}') and rln != s:
            raise RuntimeError(f'core_complete_check: non-canonical `{s}` line at line {i + 1}: {rln!r}')
        if s == 'partial_fixpoint':
            if not in_def:
                raise RuntimeError(f'core_complete_check: standalone `partial_fixpoint` outside def at line {i + 1}')
            in_def = False
            i += 1
            continue
        if s == '}':
            in_def = False
            i += 1
            continue
        if s.startswith('@['):
            end_i, tail = _consume_attr_block(code_lines, i, allow_def=True, label='core_complete_check')
            for k in range(i + 1, end_i + 1):
                oc._forbid_non_scalar_hash(code_lines[k], label='core_complete_check', line_no=k + 1)
            if tail:
                end_cln = code_lines[end_i]
                tail_col = end_cln.find(tail, end_cln.rfind(']') + 1)
                _require(tail_col >= 0, f'core_complete_check: unable to locate attribute tail at line {end_i + 1}')
                attr_tail_lines[end_i + 1] = (tail_col, tail)
            if tail == 'public section':
                in_def = False
            elif tail.startswith(('def', 'impl_def')):
                in_def = True
            i = end_i + 1
            continue
        heads = oc._DECL_HEAD_RE.findall(s)
        if s == 'module' and heads:
            raise RuntimeError(f'core_complete_check: unexpected declaration token on `module` line at line {i + 1}: {s!r}')
        if len(heads) > 1:
            raise RuntimeError(f'core_complete_check: multiple declarations on one line at line {i + 1}: {s!r}')
        if heads and heads[0] in ('def', 'impl_def'):
            kw = heads[0]
            m = re.search(rf"\b{kw}\s+([A-Za-z0-9_.'«»]+)(?=$|[\s:({{\[])", s)
            if m and not re.search(rf"\b{kw} {re.escape(m.group(1))}(?:$|[^A-Za-z0-9_.'«»])", rln):
                raise RuntimeError(f'core_complete_check: non-canonical `{kw}` header spacing/comment at line {i + 1}: {rln!r}')
            in_def = True
        else:
            in_def = False
        i += 1
    _validate_tokens_for_file(
        code,
        is_types=False,
        allow_host_var=allow_host_var,
        attr_tail_lines=attr_tail_lines,
        label='core_complete_check',
    )
    return imports


def _partition_funs_ordered(raw_text: str, *, allow_host_var: bool) -> list[tuple[str, str | None, str]]:
    code = mask_lean_code_strict(raw_text)
    _validate_funs_lexical_structure(raw_text, code, allow_host_var=allow_host_var)
    raw_lines = raw_text.splitlines(keepends=True)
    code_lines = code.splitlines(keepends=True)
    _require(len(raw_lines) == len(code_lines), 'core_complete_check: line count mismatch')
    chunks: list[tuple[str, str | None, str]] = []
    seen_defs: set[str] = set()
    other_buf: list[str] = []

    def flush_other() -> None:
        if other_buf:
            chunks.append(('other', None, ''.join(other_buf)))
            other_buf.clear()

    i, n = 0, len(raw_lines)
    while i < n:
        cln = code_lines[i]
        cs = cln.strip()
        is_attr = bool(cs) and not cln.startswith(' ') and cs.startswith('@[')
        is_def_line = bool(cs) and not cln.startswith(' ') and (cs in ('def', 'impl_def') or cs.startswith(('def ', 'impl_def ')))
        if is_attr:
            end_attr, tail = _consume_attr_block(code_lines, i, allow_def=True, label='core_complete_check')
            if tail == 'public section':
                for k in range(i, end_attr + 1):
                    other_buf.append(raw_lines[k])
                i = end_attr + 1
                continue
            j = end_attr
            if not tail.startswith(('def', 'impl_def')):
                j += 1
                while j < n and not code_lines[j].strip():
                    j += 1
                _require(
                    j < n and not code_lines[j].startswith(' ') and (
                        code_lines[j].strip() in ('def', 'impl_def')
                        or code_lines[j].strip().startswith(('def ', 'impl_def '))
                    ),
                    f'core_complete_check: attribute at line {i + 1} does not introduce a def',
                )
        elif is_def_line:
            j = i
        else:
            other_buf.append(raw_lines[i])
            i += 1
            continue
        j += 1
        while j < n:
            nxt_c = code_lines[j]
            nxt_s = nxt_c.strip()
            if not nxt_s or nxt_c.startswith(' '):
                j += 1
                continue
            if nxt_s in ('}', 'partial_fixpoint'):
                j += 1
                break
            break
        end_j = j
        while end_j > i and not code_lines[end_j - 1].strip():
            end_j -= 1
        def_code = ''.join(code_lines[i:end_j])
        m = oc._DEF_NAME_RE.search(def_code)
        _require(m is not None, f'core_complete_check: unable to parse def name at line {i + 1}')
        name = m.group(1)
        _require(name not in seen_defs, f'core_complete_check: duplicate def `{name}` at line {i + 1}')
        seen_defs.add(name)
        flush_other()
        chunks.append(('def', name, ''.join(raw_lines[i:end_j])))
        for k in range(end_j, j):
            other_buf.append(raw_lines[k])
        i = j
    flush_other()
    _require(''.join(c for _, _, c in chunks) == raw_text, 'core_complete_check: non-lossless partition')
    return chunks


def validate_types(raw_types: str) -> str:
    code = mask_lean_code_strict(raw_types)
    if '\t' in code:
        raise RuntimeError('validate_types: tab character in live Types.lean is forbidden')
    imports = oc._validate_canonical_imports(raw_types, code, label='validate_types')
    if imports != _EXPECTED_TYPES_IMPORTS:
        raise RuntimeError(f'validate_types: expected imports {_EXPECTED_TYPES_IMPORTS!r}, got {imports!r}')
    raw_lines = raw_types.splitlines()
    code_lines = code.splitlines()
    _require(len(raw_lines) == len(code_lines), 'validate_types: line count mismatch')
    attr_tail_lines: dict[int, tuple[int, str]] = {}
    i, n = 0, len(code_lines)
    while i < n:
        rln = raw_lines[i]
        cln = code_lines[i]
        s = cln.strip()
        if not s:
            i += 1
            continue
        oc._forbid_non_scalar_hash(cln, label='validate_types', line_no=i + 1)
        leading_ws = len(cln) - len(cln.lstrip(' '))
        if leading_ws > 0:
            if oc._is_decl_start(s):
                raise RuntimeError(f'validate_types: unexpected indented declaration/command at line {i + 1}: {s!r}')
            i += 1
            continue
        if not any(
            s == p if p in ('module', f'namespace {NS}', f'end {NS}', '}')
            else s.startswith(p)
            for p in _ALLOWED_TYPES_PREFIXES
        ):
            raise RuntimeError(f'validate_types: unrecognized top-level Lean syntax at line {i + 1}: {s!r}')
        if s in (f'namespace {NS}', f'end {NS}') and rln != s:
            raise RuntimeError(f'validate_types: non-canonical `{s}` line at line {i + 1}: {rln!r}')
        if s.startswith('@['):
            end_i, tail = _consume_attr_block(code_lines, i, allow_def=False, label='validate_types')
            for k in range(i + 1, end_i + 1):
                oc._forbid_non_scalar_hash(code_lines[k], label='validate_types', line_no=k + 1)
            if tail:
                end_cln = code_lines[end_i]
                tail_col = end_cln.find(tail, end_cln.rfind(']') + 1)
                _require(tail_col >= 0, f'validate_types: unable to locate attribute tail at line {end_i + 1}')
                attr_tail_lines[end_i + 1] = (tail_col, tail)
            i = end_i + 1
            continue
        heads = oc._DECL_HEAD_RE.findall(s)
        if s.startswith('| ') or s in ('module', '}'):
            if heads:
                raise RuntimeError(f'validate_types: unexpected declaration token on line {i + 1}: {s!r}')
        elif len(heads) != 1:
            raise RuntimeError(f'validate_types: expected 1 declaration head on line {i + 1}, got {heads!r}: {s!r}')
        i += 1
    _validate_tokens_for_file(
        code,
        is_types=True,
        allow_host_var=False,
        attr_tail_lines=attr_tail_lines,
        label='validate_types',
    )
    return raw_types


_BIND_EDITS_COMMON: tuple[tuple[str, str, str, str], ...] = (
    (
        'Mode.key_and_flags',
        '  let a ← domain.Domain.impl.key domain\n  let i ← domain.Domain.impl.flags domain\n',
        '  let a ← core_api.domain.Domain.impl.key domain\n  let i ← core_api.domain.Domain.impl.flags domain\n',
        'qualify Domain.impl.{key,flags} in Mode.key_and_flags',
    ),
    (
        'incremental.Hasher.new',
        '  let a ← domain.Domain.impl.key domain\n  let i ← domain.Domain.impl.flags domain\n',
        '  let a ← core_api.domain.Domain.impl.key domain\n  let i ← core_api.domain.Domain.impl.flags domain\n',
        'qualify Domain.impl.{key,flags} in Hasher.new',
    ),
    (
        'hash_many_serial_from',
        '  let turn ← platform.Sme2Turn.take platform b\n  let p ← platform.Sme2Turn.impl.platform turn\n',
        '  let turn ← core_api.platform.Sme2Turn.take platform b\n  let p ← core_api.platform.Sme2Turn.impl.platform turn\n',
        'qualify Sme2Turn.{take,platform} in hash_many_serial_from',
    ),
    (
        'block.Batch.from_blocks_with',
        '  {T1 : Type _} (coreopsfunctionFnMutT1PairUsizeMutASliceU8TupleInst :\n',
        '  {T1 : Type _} [core_api.DropModel T1] (coreopsfunctionFnMutT1PairUsizeMutASliceU8TupleInst :\n',
        'require explicit DropModel T1 on Batch.from_blocks_with',
    ),
)

_BIND_EDITS_RELEASE: tuple[tuple[str, str, str, str], ...] = (
    (
        'throughput.parent_place',
        '  let i6 ← lift (Std.U64.wrapping_shr i5 1#i32)\n',
        '  let i6 ← lift (Std.U64.wrapping_shr i5 (IScalar.hcast .U32 1#i32))\n',
        'cast i32 shift amount to u32',
    ),
)

_NONZERO_TYPES_OLD = (
    '  markerCopyInst : core.marker.Copy Self\n'
    '  markerCopyInst : core.marker.Copy Self_NonZeroInner\n'
)
_NONZERO_TYPES_NEW = (
    '  markerCopyInst : core.marker.Copy Self\n'
    '  markerCopyInstInner : core.marker.Copy Self_NonZeroInner\n'
)
_NONZERO_FUNS_OLD = (
    '  markerCopyInst := core.marker.CopyU64\n'
    '  markerCopyInst := core.num.niche_types.NonZeroU64Inner.Insts.CoreMarkerCopy\n'
)
_NONZERO_FUNS_NEW = (
    '  markerCopyInst := core.marker.CopyU64\n'
    '  markerCopyInstInner := core.num.niche_types.NonZeroU64Inner.Insts.CoreMarkerCopy\n'
)


def _partition_types_structures(raw_types: str) -> list[tuple[str, str | None, str]]:
    code = mask_lean_code_strict(raw_types)
    raw_lines = raw_types.splitlines(keepends=True)
    code_lines = code.splitlines(keepends=True)
    _require(len(raw_lines) == len(code_lines), 'core_complete_check: Types line count mismatch')
    chunks: list[tuple[str, str | None, str]] = []
    other: list[str] = []

    def flush() -> None:
        if other:
            chunks.append(('other', None, ''.join(other)))
            other.clear()

    i, n = 0, len(raw_lines)
    while i < n:
        cln = code_lines[i]
        cs = cln.strip()
        if cs.startswith('structure ') and not cln.startswith(' '):
            hdr_toks = _scan_lean_tokens(cs, label='core_complete_check')
            _require(
                len(hdr_toks) >= 2 and hdr_toks[0][:2] == ('ident', 'structure') and hdr_toks[1][0] == 'ident',
                f'core_complete_check: malformed structure header at line {i + 1}: {cs!r}',
            )
            name = hdr_toks[1][1]
            j = i + 1
            while j < n and (not code_lines[j].strip() or code_lines[j].startswith(' ')):
                j += 1
            end_j = j
            while end_j > i and not code_lines[end_j - 1].strip():
                end_j -= 1
            flush()
            chunks.append(('structure', name, ''.join(raw_lines[i:end_j])))
            for k in range(end_j, j):
                other.append(raw_lines[k])
            i = j
        else:
            other.append(raw_lines[i])
            i += 1
    flush()
    _require(''.join(c for _, _, c in chunks) == raw_types, 'core_complete_check: non-lossless Types partition')
    return chunks


def _edit_chunk_live_exact(
    chunks: list[tuple[str, str | None, str]],
    kind: str,
    target_name: str,
    old: str,
    new: str,
    label: str,
) -> list[tuple[str, str | None, str]]:
    matches = [idx for idx, (k, n, _) in enumerate(chunks) if k == kind and n == target_name]
    _require(len(matches) == 1, f'{label}: expected 1 {kind} `{target_name}`, found {len(matches)}')
    target_idx = matches[0]
    for idx, (_, _, raw) in enumerate(chunks):
        if idx == target_idx:
            continue
        masked = mask_lean_code_strict(raw)
        _require(old not in masked, f'{label}: unexpected live occurrence outside {kind} `{target_name}`')
    raw_target = chunks[target_idx][2]
    masked_target = mask_lean_code_strict(raw_target)
    _require(raw_target.count(old) == 1 and masked_target.count(old) == 1, (
        f'{label}: expected 1 exact live occurrence in {kind} `{target_name}`'
    ))
    _require(raw_target.index(old) == masked_target.index(old), (
        f'{label}: raw and live-masked match offset mismatch in {kind} `{target_name}`'
    ))
    out = list(chunks)
    out[target_idx] = (kind, target_name, raw_target.replace(old, new, 1))
    return out


_TOP_DECL_BOUNDARY_RE = re.compile(
    r'^(?:def|theorem|lemma|instance|class|structure|inductive|axiom|opaque|end|namespace|section|private|protected|partial|noncomputable|@\[)\b'
)


def _verify_nonzero_new_guard(funs_external_text: str) -> None:
    code = mask_lean_code_strict(funs_external_text)
    lines = code.splitlines()
    matches: list[list[str]] = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        if not ln.startswith(' ') and re.match(r'^def core\.num\.nonzero\.NonZero\.new(?=$|[\s:({\[])', ln):
            decl = [ln]
            j = i + 1
            while j < n:
                nxt = lines[j]
                if nxt.strip() and not nxt.startswith(' ') and _TOP_DECL_BOUNDARY_RE.match(nxt):
                    break
                decl.append(nxt)
                j += 1
            matches.append(decl)
            i = j
            continue
        i += 1
    _require(len(matches) == 1, f'core_complete_check: expected 1 live `core.num.nonzero.NonZero.new`, found {len(matches)}')
    full_decl = '\n'.join(matches[0])
    _require(':=' in full_decl, 'core_complete_check: `NonZero.new` missing `:=` body')
    body = ' '.join(full_decl.split(':=', 1)[1].split())
    _require(body == 'if iz.isZero x then ok none else ok (some x)', (
        f'core_complete_check: `NonZero.new` body must be exact `if iz.isZero x then ok none else ok (some x)`, got {body!r}'
    ))


def _fix_nonzero_live(raw_types: str, raw_funs: str) -> tuple[str, str]:
    t_chunks = _partition_types_structures(raw_types)
    f_chunks = _partition_funs_ordered(raw_funs, allow_host_var=False)
    t_chunks = _edit_chunk_live_exact(
        t_chunks, 'structure', 'core.num.nonzero.ZeroablePrimitive',
        _NONZERO_TYPES_OLD, _NONZERO_TYPES_NEW, 'fix_nonzero_live(Types)',
    )
    f_chunks = _edit_chunk_live_exact(
        f_chunks, 'def', 'U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner',
        _NONZERO_FUNS_OLD, _NONZERO_FUNS_NEW, 'fix_nonzero_live(Funs)',
    )
    return ''.join(c for _, _, c in t_chunks), ''.join(c for _, _, c in f_chunks)


def bind_core(raw_types: str, raw_funs: str, prof: str) -> tuple[str, str]:
    """Reversible fail-closed live-span binding against raw Aeneas `Types.lean` and `Funs.lean`."""
    if prof not in ('dev', 'release'):
        raise RuntimeError(f'bind_core: unexpected profile {prof!r}')
    validate_types(raw_types)
    code_raw = mask_lean_code_strict(raw_funs)
    imports = _validate_funs_lexical_structure(raw_funs, code_raw, allow_host_var=False)
    if imports != _EXPECTED_FUNS_IMPORTS:
        raise RuntimeError(f'bind_core: expected imports {_EXPECTED_FUNS_IMPORTS!r}, got {imports!r}')

    # 1. Scoped live-span NonZero duplicate-field disambiguation on both Types and Funs.
    fixed_types, fixed_funs = _fix_nonzero_live(raw_types, raw_funs)
    validate_types(fixed_types)
    code = mask_lean_code_strict(fixed_funs)
    _validate_funs_lexical_structure(fixed_funs, code, allow_host_var=False)

    raw_lines = fixed_funs.splitlines(keepends=True)
    code_lines = code.splitlines(keepends=True)
    _require(len(raw_lines) == len(code_lines), 'bind_core: line count mismatch')

    ns_idxs = [i for i, ln in enumerate(code_lines) if ln.strip() == f'namespace {NS}']
    if len(ns_idxs) != 1 or raw_lines[ns_idxs[0]] != f'namespace {NS}\n':
        raise RuntimeError(f'bind_core: expected 1 canonical live `namespace {NS}` anchor, got {len(ns_idxs)}')
    ns_idx = ns_idxs[0]

    if 'variable [CoreHost]' in code:
        raise RuntimeError('bind_core: CoreHost binding already present in live code')

    injected_lines = [
        'set_option linter.concreteInstances false\n',
        f'namespace {NS}\n',
        '\n',
        'variable [CoreHost]\n',
    ]
    bound = ''.join(raw_lines[:ns_idx] + injected_lines + raw_lines[ns_idx + 1:])

    # 2. Scoped live-span edits strictly inside their target `def` chunks.
    edits = list(_BIND_EDITS_COMMON)
    if prof == 'release':
        edits.extend(_BIND_EDITS_RELEASE)
    chunks = _partition_funs_ordered(bound, allow_host_var=True)
    targets_by_old: dict[str, set[str]] = {}
    for target_name, old, _, _ in edits:
        targets_by_old.setdefault(old, set()).add(target_name)
    for target_name, old, new, label in edits:
        allowed_targets = targets_by_old[old]
        for k, n, raw in chunks:
            if k == 'def' and n in allowed_targets:
                continue
            masked = mask_lean_code_strict(raw)
            _require(old.strip() not in masked, f'{label}: unexpected live occurrence outside {sorted(allowed_targets)}')
        matches = [idx for idx, (k, n, _) in enumerate(chunks) if k == 'def' and n == target_name]
        _require(len(matches) == 1, f'{label}: expected 1 def `{target_name}`, found {len(matches)}')
        tidx = matches[0]
        raw_t = chunks[tidx][2]
        masked_t = mask_lean_code_strict(raw_t)
        _require(raw_t.count(old) == 1 and masked_t.count(old) == 1 and raw_t.index(old) == masked_t.index(old), (
            f'{label}: expected 1 aligned live occurrence in `{target_name}`'
        ))
        chunks[tidx] = ('def', target_name, raw_t.replace(old, new, 1))
    bound = ''.join(c for _, _, c in chunks)

    # 3. Verify explicit postconditions on live masked code.
    post_code = mask_lean_code_strict(bound)
    _validate_funs_lexical_structure(bound, post_code, allow_host_var=True)
    post_lines = [ln.strip() for ln in post_code.splitlines()]
    _require(post_lines.count('variable [CoreHost]') == 1, 'bind_core: postcondition failed (CoreHost count != 1)')
    for _, old, _, label in edits:
        _require(old.strip() not in post_code, f'bind_core: postcondition failed ({label} old text still present)')

    # 4. Verify complete byte-for-byte reversibility back to ORIGINAL raw Types.lean and Funs.lean.
    rev_t_chunks = _partition_types_structures(fixed_types)
    rev_t_chunks = _edit_chunk_live_exact(
        rev_t_chunks, 'structure', 'core.num.nonzero.ZeroablePrimitive',
        _NONZERO_TYPES_NEW, _NONZERO_TYPES_OLD, 'reverse fix_nonzero_live(Types)',
    )
    _require(''.join(c for _, _, c in rev_t_chunks) == raw_types, 'bind_core: Types transformation is not reversible')

    rev_chunks = _partition_funs_ordered(bound, allow_host_var=True)
    for target_name, old, new, label in reversed(edits):
        matches = [idx for idx, (k, n, _) in enumerate(rev_chunks) if k == 'def' and n == target_name]
        _require(len(matches) == 1, f'reverse {label}: missing `{target_name}`')
        tidx = matches[0]
        raw_t = rev_chunks[tidx][2]
        masked_t = mask_lean_code_strict(raw_t)
        _require(raw_t.count(new) == 1 and masked_t.count(new) == 1 and raw_t.index(new) == masked_t.index(new), (
            f'reverse {label}: expected 1 aligned live occurrence in `{target_name}`'
        ))
        rev_chunks[tidx] = ('def', target_name, raw_t.replace(new, old, 1))
    restored = ''.join(c for _, _, c in rev_chunks)
    rest_lines = restored.splitlines(keepends=True)
    _require(rest_lines[ns_idx:ns_idx + len(injected_lines)] == injected_lines, 'bind_core: reverse anchor mismatch')
    restored = ''.join(rest_lines[:ns_idx] + [f'namespace {NS}\n'] + rest_lines[ns_idx + len(injected_lines):])
    rev_nz_chunks = _partition_funs_ordered(restored, allow_host_var=False)
    rev_nz_chunks = _edit_chunk_live_exact(
        rev_nz_chunks, 'def', 'U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner',
        _NONZERO_FUNS_NEW, _NONZERO_FUNS_OLD, 'reverse fix_nonzero_live(Funs)',
    )
    _require(''.join(c for _, _, c in rev_nz_chunks) == raw_funs, (
        'bind_core: complete transformation is not byte-for-byte reversible against raw Funs.lean'
    ))
    return fixed_types, bound


def _read_lf_utf8(path: Path) -> str:
    raw_bytes = path.read_bytes()
    if b'\r' in raw_bytes:
        raise RuntimeError(f'core_complete_check: CR/CRLF bytes forbidden in {path.name}')
    return raw_bytes.decode('utf-8')


def prepare_generated(raw_dir: Path, gen_api: Path, prof: str) -> None:
    shutil.copy2(CORE_DIR / 'Api' / 'TypesExternal.lean', gen_api / 'TypesExternal.lean')
    funs_ext_text = _read_lf_utf8(CORE_DIR / 'Api' / 'FunsExternal.lean')
    _verify_nonzero_new_guard(funs_ext_text)
    (gen_api / 'FunsExternal.lean').write_bytes(funs_ext_text.encode('utf-8'))
    raw_types = _read_lf_utf8(raw_dir / 'Types.lean')
    raw_funs = _read_lf_utf8(raw_dir / 'Funs.lean')
    fixed_types, bound_funs = bind_core(raw_types, raw_funs, prof)
    (gen_api / 'Types.lean').write_bytes(fixed_types.encode('utf-8'))
    (gen_api / 'Funs.lean').write_bytes(bound_funs.encode('utf-8'))


def check_axioms(text: str) -> dict[str, list[str]]:
    seen: dict[str, set[str]] = {}
    claim_set = set(CLAIMS)
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        m_dep = oc._AXIOM_DEP_RE.match(ln)
        m_none = oc._AXIOM_NONE_RE.match(ln)
        if m_dep:
            name = m_dep.group(1)
            _require(name in claim_set, f'unexpected #print axioms target: {name}')
            _require(name not in seen, f'duplicate #print axioms for: {name}')
            ax_list = m_dep.group(2).split(', ')
            _require(len(ax_list) == len(set(ax_list)), f'duplicate axiom in #print axioms list for {name}: {ln!r}')
            seen[name] = set(ax_list)
        elif m_none:
            name = m_none.group(1)
            _require(name in claim_set, f'unexpected #print axioms target: {name}')
            _require(name not in seen, f'duplicate #print axioms for: {name}')
            seen[name] = set()
        elif 'axiom' in ln.lower() or any(c in ln for c in claim_set):
            raise RuntimeError(f'malformed #print axioms line: {ln!r}')
    missing = [c for c in CLAIMS if c not in seen]
    _require(not missing, f'missing #print axioms for: {missing}')
    for c in CLAIMS:
        bad = seen[c] - certificate.AXIOMS
        _require(not bad, f'{c} depends on non-standard axioms: {sorted(bad)}')
    return {c: sorted(seen[c]) for c in CLAIMS}


_CANONICAL_SIG_CHECK_RE = re.compile(r'^#check\s+\(@CoreVerify\.([A-Za-z0-9_]+)\s*:\s*([\s\S]+)\)$')
_ALLOWED_SIG_PREAMBLE = frozenset({
    'import Claims',
    'open Aeneas Aeneas.Std Result Error core_api CoreVerify',
    'set_option linter.unusedVariables false',
    'set_option linter.concreteInstances false',
})


def _unwrap_outer_parens(expr: str) -> str:
    s = expr.strip()
    while len(s) >= 2 and s[0] == '(' and s[-1] == ')':
        depth = 0
        closes_at_end = False
        for k, ch in enumerate(s):
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    closes_at_end = (k == len(s) - 1)
                    break
        if not closes_at_end:
            break
        s = s[1:-1].strip()
    return s


def check_signatures_inventory(sig_text: str) -> list[tuple[str, str, bool]]:
    code = mask_lean_code_strict(sig_text)
    if '\t' in code:
        raise RuntimeError('tab character in live Signatures.lean is forbidden')
    for idx, ch in enumerate(code):
        if ord(ch) >= 128 and ch not in _ALLOWED_SIG_NON_ASCII:
            ln = code.count('\n', 0, idx) + 1
            raise RuntimeError(
                f'unsupported non-ASCII character {ch!r} (U+{ord(ch):04X}) in live Signatures.lean at line {ln}'
            )
    claim_short_names = {c.split('.', 1)[1] for c in CLAIMS}
    proof_decl_names = _collect_proof_module_decls() - _ALLOWED_SIG_COREVERIFY_HELPERS
    lines = code.splitlines()
    checked: list[str] = []
    parsed: list[tuple[str, str, bool]] = []
    i, n = 0, len(lines)
    pending_open_classical = False
    while i < n:
        ln = lines[i]
        s = ln.strip()
        if not s:
            i += 1
            continue
        if ln.startswith(' '):
            raise RuntimeError(f'unexpected indented top-level line {i + 1} in Signatures.lean: {s!r}')
        if s == 'open Classical in':
            _require(not pending_open_classical, f'duplicate `open Classical in` at line {i + 1} in Signatures.lean')
            pending_open_classical = True
            i += 1
            continue
        if s in _ALLOWED_SIG_PREAMBLE:
            _require(not pending_open_classical, f'`open Classical in` must precede a #check at line {i + 1} in Signatures.lean')
            i += 1
            continue
        if s.startswith('#check '):
            use_classical = pending_open_classical
            pending_open_classical = False
            raw_block_lines = [ln]
            block_lines = [s]
            j = i + 1
            while j < n:
                nxt = lines[j]
                ns = nxt.strip()
                if not ns:
                    j += 1
                    continue
                if not nxt.startswith(' '):
                    break
                raw_block_lines.append(nxt)
                block_lines.append(ns)
                j += 1
            block = ' '.join(block_lines)
            raw_block = '\n'.join(raw_block_lines)
            block_toks = _scan_lean_tokens(block, label='check_signatures_inventory')
            hash_toks = [t for k, t, _, _ in block_toks if k == 'hash']
            _require(
                len(hash_toks) == 1 and block_toks[0][:2] == ('hash', '#check'),
                f'unexpected or multiple `#` commands in #check block at line {i + 1} in Signatures.lean: {block!r}',
            )
            bad_cmds = [t for k, t, _, _ in block_toks if k == 'ident' and t in _FORBIDDEN_ANYWHERE_TOKENS]
            _require(
                not bad_cmds,
                f'forbidden command token(s) {bad_cmds!r} in #check block at line {i + 1} in Signatures.lean',
            )
            m = _CANONICAL_SIG_CHECK_RE.match(block)
            _require(m is not None, f'non-canonical #check block at line {i + 1} in Signatures.lean: {block!r}')
            # Verify the outer `(...)` balances exactly at the final character (no trailing tokens).
            open_idx = block.index('(')
            depth = 0
            close_idx = -1
            for idx in range(open_idx, len(block)):
                ch = block[idx]
                if ch == '(':
                    depth += 1
                elif ch == ')':
                    depth -= 1
                    if depth == 0:
                        close_idx = idx
                        break
            _require(close_idx == len(block) - 1, (
                f'trailing tokens after #check tuple at line {i + 1} in Signatures.lean: {block!r}'
            ))
            claim_name = m.group(1)
            unwrapped = _unwrap_outer_parens(m.group(2))
            sig_toks = _scan_lean_tokens(unwrapped, label='check_signatures_inventory')
            _require(bool(sig_toks), f'empty #check type for {claim_name} at line {i + 1} in Signatures.lean')
            _require(
                sig_toks[0][1] in ('∀', 'core.num.nonzero.NonZero.new'),
                f'non-canonical #check proposition head `{sig_toks[0][1]}` for {claim_name} at line {i + 1} in Signatures.lean',
            )
            _require('?' not in unwrapped, f'metavariable `?` forbidden in #check type for {claim_name} at line {i + 1}')
            _require('..' not in unwrapped, f'implicit ellipsis `..` forbidden in #check type for {claim_name} at line {i + 1}')
            _require('@' not in unwrapped, f'explicit `@` forbidden in #check type for {claim_name} at line {i + 1}')
            for k_s, t_s, _, _ in sig_toks:
                if k_s != 'ident':
                    continue
                segs = t_s.split('.')
                _require(
                    not any(seg in ('CoreVerify', 'Claims') for seg in segs),
                    f'self-referential `CoreVerify`/`Claims` identifier `{t_s}` forbidden in #check type for {claim_name} at line {i + 1}',
                )
                _require(
                    not any(seg in claim_short_names or seg in proof_decl_names for seg in segs)
                    and t_s not in proof_decl_names
                    and not any(
                        '.'.join(segs[:p_len]) in proof_decl_names
                        for p_len in range(1, len(segs) + 1)
                    ),
                    f'self-referential declaration/projection `{t_s}` forbidden in #check type for {claim_name} at line {i + 1}',
                )
                _require(
                    not any(
                        seg in ('typeof', 'typeOf', 'type_of', 'inferInstance', 'autoParam', 'optParam')
                        or seg.startswith('_sig_')
                        for seg in segs
                    ),
                    f'inference helper `{t_s}` forbidden in #check type for {claim_name} at line {i + 1}',
                )
            # Genuine equality `=` (excluding `:=`, `=>`, `!=`, `<=`, `>=`, `==`).
            has_eq = any(
                ch == '='
                and (idx == 0 or unwrapped[idx - 1] not in ':!<>=')
                and (idx + 1 >= len(unwrapped) or unwrapped[idx + 1] not in '=>')
                for idx, ch in enumerate(unwrapped)
            )
            # Reject any local shadowing of `parentPlaceNat_lt` and restrict bare `_` strictly
            # to nested `(by ...)` proof terms (without placeholder tactics) or the exact
            # `parentPlaceNat_lt _ (hlvl ...)` proof argument inside `tree_hasher_parent_cvs_exact`.
            by_depths: list[int] = []
            bdepth = 0
            for tidx, (k, t, _, _) in enumerate(sig_toks):
                if k == 'ident' and t == 'parentPlaceNat_lt':
                    prev_t = sig_toks[tidx - 1][1] if tidx > 0 else ''
                    _require(
                        prev_t not in ('let', 'fun', 'λ', '∀', '∃'),
                        f'shadowed `parentPlaceNat_lt` forbidden in #check type for {claim_name} at line {i + 1}',
                    )
                if k == 'punct' and t in '([{':
                    bdepth += 1
                    if t == '(' and tidx + 1 < len(sig_toks) and sig_toks[tidx + 1][:2] == ('ident', 'by'):
                        prev_t = sig_toks[tidx - 1][1] if tidx > 0 else ''
                        _require(
                            bdepth >= 1 and prev_t not in ('', ',', '→', '↔', '∧', '∨', ':', ';', '=', '>'),
                            f'disallowed `(by ...)` proof block in #check type for {claim_name} at line {i + 1}',
                        )
                        by_depths.append(bdepth)
                elif k == 'punct' and t in ')]}':
                    if t == ')' and by_depths and by_depths[-1] == bdepth:
                        by_depths.pop()
                    bdepth -= 1
                elif k == 'ident' and t == 'by' and not by_depths:
                    prev_t = sig_toks[tidx - 1][1] if tidx > 0 else ''
                    next_t = sig_toks[tidx + 1][1] if tidx + 1 < len(sig_toks) else ''
                    _require(
                        prev_t == '=' and next_t not in ('_', 'exact', 'apply', 'refine', 'sorry', 'admit'),
                        f'unexpected bare `by` in #check type for {claim_name} at line {i + 1}',
                    )
                elif k == 'ident' and t == '_':
                    prev_t = sig_toks[tidx - 1][1] if tidx > 0 else ''
                    next_t = sig_toks[tidx + 1][1] if tidx + 1 < len(sig_toks) else ''
                    if by_depths:
                        _require(
                            prev_t not in ('exact', 'apply', 'refine', 'by'),
                            f'placeholder tactic `_` in #check type for {claim_name} at line {i + 1}',
                        )
                    else:
                        _require(
                            claim_name == 'tree_hasher_parent_cvs_exact'
                            and prev_t == 'parentPlaceNat_lt'
                            and next_t == '(',
                            f'bare placeholder `_` forbidden in #check type for {claim_name} at line {i + 1}',
                        )
                elif by_depths and k == 'ident' and t in ('sorry', 'admit'):
                    raise RuntimeError(f'forbidden `{t}` in #check type for {claim_name} at line {i + 1}')
            _require(has_eq, f'missing equality relation in #check type for {claim_name} at line {i + 1}')
            m_raw = _CANONICAL_SIG_CHECK_RE.match(raw_block.strip())
            _require(m_raw is not None, f'non-canonical multiline #check block for {claim_name} at line {i + 1}')
            checked.append(claim_name)
            parsed.append((claim_name, _unwrap_outer_parens(m_raw.group(2)), use_classical))
            i = j
            continue
        raise RuntimeError(f'unexpected non-#check declaration at line {i + 1} in Signatures.lean: {s!r}')
    _require(not pending_open_classical, 'dangling `open Classical in` at end of Signatures.lean')
    expected = [c.split('.', 1)[1] for c in CLAIMS]
    _require(len(checked) == len(set(checked)), 'duplicate #check entry in Signatures.lean')
    _require(set(checked) == set(expected), (
        f'Signatures.lean claim set mismatch: missing={sorted(set(expected) - set(checked))}, '
        f'extra={sorted(set(checked) - set(expected))}'
    ))
    return parsed


_PROOF_DECLS_CACHE: tuple[tuple, frozenset[str]] | None = None
_PROOF_DECL_HEADS = frozenset({
    'theorem', 'lemma', 'def', 'abbrev', 'structure', 'inductive',
    'class', 'opaque', 'axiom', 'alias', 'impl_def',
})
_PROOF_DECL_MODS = frozenset({'private', 'protected', 'noncomputable', 'partial', 'unsafe', 'local', 'scoped'})


def _collect_proof_module_decls() -> frozenset[str]:
    """Collect full Lean-tokenized declaration names across all core_complete proof modules.

    Scans declarations at any indentation (including after inline `@[...]` attributes)
    and records both full qualified names (`Alt.nzQualified`) and bare final names
    (`nzQualified`) so aliases and projections cannot evade statement-independence checks.
    Keyed by content SHA-256 so same-size timestamp-preserving edits always invalidate.
    """
    global _PROOF_DECLS_CACHE
    key_parts: list[tuple] = [str(CORE_DIR.resolve())]
    sources: list[str] = []
    for mod in ('XofAndHasher', 'BlockAndBatch', 'TreeAndEach', 'Claims'):
        p = CORE_DIR / f'{mod}.lean'
        if p.is_file():
            raw = p.read_bytes()
            key_parts.append((mod, sha256(raw).hexdigest()))
            sources.append(raw.decode('utf-8'))
    cache_key = tuple(key_parts)
    if _PROOF_DECLS_CACHE is not None and _PROOF_DECLS_CACHE[0] == cache_key:
        return _PROOF_DECLS_CACHE[1]
    names: set[str] = set()
    for text in sources:
        code = mask_lean_code_strict(text)
        toks = _scan_lean_tokens(code, label='check_signatures_inventory')
        i, n = 0, len(toks)
        while i < n:
            if toks[i][0] == 'ident' and toks[i][1] in _PROOF_DECL_HEADS:
                if i + 1 < n and toks[i + 1][0] == 'ident':
                    full_name = toks[i + 1][1]
                    names.add(full_name)
                    # Record every dotted suffix/component (e.g. `Alt.nzQualified` -> `Alt.nzQualified`, `nzQualified`).
                    segs = full_name.split('.')
                    for start_s in range(len(segs)):
                        names.add('.'.join(segs[start_s:]))
                    i += 2
                    continue
            i += 1
    result = frozenset(names)
    _PROOF_DECLS_CACHE = (cache_key, result)
    return result


def render_standalone_signatures(sig_text: str) -> str:
    """Render a Lean 4 module that independently elaborates every signature
    proposition as a closed `Prop` (`set_option autoImplicit false`, with no
    expected theorem type available for inference), audits every elaborated
    `Lean.Expr` in the Lean 4 kernel environment so zero unapproved constants
    from `XofAndHasher`/`BlockAndBatch`/`TreeAndEach`/`Claims` can appear, and
    then checks that each exported `@CoreVerify.<name>` inhabits its closed `Prop`."""
    entries = check_signatures_inventory(sig_text)
    out = [
        'import Lean',
        'import Claims',
        'open Aeneas Aeneas.Std Result Error core_api CoreVerify',
        'set_option autoImplicit false',
        'set_option linter.unusedVariables false',
        'set_option linter.concreteInstances false',
        '',
    ]
    for name, sig_type, use_classical in entries:
        prefix = 'open Classical in\n' if use_classical else ''
        indented = '\n'.join(('  ' + ln) if ln.strip() else '' for ln in sig_type.splitlines())
        out.append(f'{prefix}def _sig_{name} : Prop :=\n{indented}\n')
    allowed_list = ', '.join(f'`CoreVerify.{h}' for h in sorted(_ALLOWED_SIG_COREVERIFY_HELPERS))
    sig_names_list = ', '.join(f'`_sig_{name}' for name, _, _ in entries)
    out.append(
        'open Lean in\n'
        '#eval show MetaM Unit from do\n'
        '  let env ← getEnv\n'
        f'  let allowed : Std.HashSet Name := Std.HashSet.ofList [{allowed_list}]\n'
        '  let proofMods : Std.HashSet Name := Std.HashSet.ofList [`XofAndHasher, `BlockAndBatch, `TreeAndEach, `Claims]\n'
        f'  for sigName in [{sig_names_list}] do\n'
        '    let mut seen : Std.HashSet Name := {}\n'
        '    let mut queue : List Name := [sigName]\n'
        '    while !queue.isEmpty do\n'
        '      let cur :: rest := queue | break\n'
        '      queue := rest\n'
        '      if seen.contains cur then continue\n'
        '      seen := seen.insert cur\n'
        '      let some ci := env.find? cur | throwError "missing {cur}"\n'
        '      let used := ci.type.getUsedConstants ++ ((ci.value? (allowOpaque := true)).map Expr.getUsedConstants |>.getD #[])\n'
        '      for c in used do\n'
        '        match env.getModuleIdxFor? c with\n'
        '        | some modIdx =>\n'
        '          let modName := env.header.moduleNames[modIdx.toNat]!\n'
        '          if proofMods.contains modName && !allowed.contains c then\n'
        '            throwError "signature {sigName} transitively references disallowed proof-module constant {c} (from {modName})"\n'
        '        | none =>\n'
        '          if !seen.contains c then queue := c :: queue\n'
    )
    for name, _, _ in entries:
        out.append(f'theorem _sig_match_{name} : _sig_{name} :=\n  @CoreVerify.{name}\n')
    return '\n'.join(out)


def _find_exact_line_seq(lines: list[str], seq: list[str]) -> list[int]:
    m = len(seq)
    if m == 0 or m > len(lines):
        return []
    return [i for i in range(len(lines) - m + 1) if lines[i:i + m] == seq]


def _verify_exact_def_delta(
    name: str,
    dev_clean: list[str],
    dev_code: list[str],
    rel_clean: list[str],
    rel_code: list[str],
) -> None:
    rules = EXPECTED_DELTA_RULES[name]
    norm_clean = list(dev_clean)
    norm_code = list(dev_code)
    for dev_blk, rel_blk in rules:
        dev_seq = dev_blk.split('\n')
        rel_seq = [] if rel_blk is None else rel_blk.split('\n')
        d_clean_pos = _find_exact_line_seq(norm_clean, dev_seq)
        d_code_pos = _find_exact_line_seq(norm_code, dev_seq)
        _require(len(d_clean_pos) == 1 and d_code_pos == d_clean_pos, (
            f'delta normalization for {name}: expected 1 exact aligned complete-line dev block {dev_blk!r} '
            f'(clean={d_clean_pos}, code={d_code_pos})'
        ))
        _require(not _find_exact_line_seq(rel_clean, dev_seq) and not _find_exact_line_seq(rel_code, dev_seq), (
            f'delta normalization for {name}: complete-line dev block {dev_blk!r} still present in release'
        ))
        idx = d_clean_pos[0]
        if rel_blk is not None:
            _require(not _find_exact_line_seq(norm_clean, rel_seq) and not _find_exact_line_seq(norm_code, rel_seq), (
                f'delta normalization for {name}: complete-line release block {rel_blk!r} unexpectedly in dev'
            ))
            r_clean_pos = _find_exact_line_seq(rel_clean, rel_seq)
            r_code_pos = _find_exact_line_seq(rel_code, rel_seq)
            _require(len(r_clean_pos) == 1 and r_code_pos == r_clean_pos, (
                f'delta normalization for {name}: expected 1 exact aligned complete-line release block {rel_blk!r}'
            ))
        norm_clean[idx:idx + len(dev_seq)] = rel_seq
        norm_code[idx:idx + len(dev_seq)] = rel_seq
    _require(norm_clean == rel_clean and norm_code == rel_code, (
        f'unexpected residual dev/release diff in {name} after normalizing allowed lowerings'
    ))


def _chunk_clean_and_code_lines_strict(chunk_raw: str) -> tuple[list[str], list[str]]:
    code = mask_lean_code_strict(chunk_raw)
    raw_lines = chunk_raw.splitlines()
    code_lines = code.splitlines()
    _require(len(raw_lines) == len(code_lines), 'core_complete_check: chunk line count mismatch')
    clean = [rln for rln, cln in zip(raw_lines, code_lines) if cln.strip()]
    masked = [cln for cln in code_lines if cln.strip()]
    return clean, masked


def _count_ops_tokens(bodies: list[str]) -> tuple[int, int]:
    wrapping = 0
    masserts = 0
    for body in bodies:
        for kind, text, _, _ in _scan_lean_tokens(body, label='check_profile_delta'):
            if kind != 'ident':
                continue
            tail = text.rsplit('.', 1)[-1]
            if tail == 'massert':
                masserts += 1
            elif tail in _WRAPPING_OP_NAMES:
                wrapping += 1
    return wrapping, masserts


def check_profile_delta_texts(dev_types: str, rel_types: str, dev_funs: str, rel_funs: str) -> dict:
    validate_types(dev_types)
    validate_types(rel_types)
    _require(dev_types == rel_types, 'Types.lean must be identical across dev and release')
    d_chunks = _partition_funs_ordered(dev_funs, allow_host_var=True)
    r_chunks = _partition_funs_ordered(rel_funs, allow_host_var=True)
    d_sig = [(k, n) for k, n, _ in d_chunks]
    r_sig = [(k, n) for k, n, _ in r_chunks]
    _require(d_sig == r_sig, f'dev/release declaration order or scope differs: {d_sig!r} != {r_sig!r}')
    changed: set[str] = set()
    d_code_bodies: list[str] = []
    r_code_bodies: list[str] = []
    total_defs = 0
    for (dk, dn, draw), (_, _, rraw) in zip(d_chunks, r_chunks):
        d_clean, d_code = _chunk_clean_and_code_lines_strict(draw)
        r_clean, r_code = _chunk_clean_and_code_lines_strict(rraw)
        if dk != 'def':
            _require(
                d_clean == r_clean and d_code == r_code,
                f'unexpected non-def diff between dev and release: clean=({d_clean!r} != {r_clean!r}) code=({d_code!r} != {r_code!r})',
            )
            continue
        _require(dn is not None, 'def chunk missing name')
        total_defs += 1
        d_code_bodies.append('\n'.join(d_code))
        r_code_bodies.append('\n'.join(r_code))
        if d_clean != r_clean or d_code != r_code:
            changed.add(dn)
            _require(dn in EXPECTED_PROFILE_DELTA_DEFS, f'unexpected dev/release delta def: {dn}')
            _verify_exact_def_delta(dn, d_clean, d_code, r_clean, r_code)
    _require(changed == EXPECTED_PROFILE_DELTA_DEFS, f'unexpected dev/release delta defs: {sorted(changed)}')
    dw, dm = _count_ops_tokens(d_code_bodies)
    rw, rm = _count_ops_tokens(r_code_bodies)
    _require(dw == 0 and rw == EXPECTED_RELEASE_WRAPPING_OPS, f'unexpected wrapping op counts: dev={dw}, release={rw}')
    _require(dm == EXPECTED_DEV_MASSERT and rm == EXPECTED_RELEASE_MASSERT, f'unexpected massert counts: dev={dm}, release={rm}')
    return {
        'types_identical': True,
        'total_defs': total_defs,
        'changed_defs': sorted(changed),
        'dev_massert': dm,
        'release_massert': rm,
        'dev_wrapping_ops': dw,
        'release_wrapping_ops': rw,
    }


def check_profile_delta(dev_dir: Path, rel_dir: Path) -> dict:
    return check_profile_delta_texts(
        _read_lf_utf8(dev_dir / 'gen' / 'Api' / 'Types.lean'),
        _read_lf_utf8(rel_dir / 'gen' / 'Api' / 'Types.lean'),
        _read_lf_utf8(dev_dir / 'gen' / 'Api' / 'Funs.lean'),
        _read_lf_utf8(rel_dir / 'gen' / 'Api' / 'Funs.lean'),
    )


def verify_profile(prof: str, target: str, out_dir: Path, staged_src: Path, env: dict, aeb: Path, leanbin: Path, *, replay: bool = True):
    validate_target(target)
    if prof not in ('dev', 'release'):
        raise ValueError(f'unexpected profile: {prof!r}')
    t0 = time.monotonic()
    w = oc.ensure_disjoint_from_root(out_dir / prof)
    w.mkdir(parents=True, exist_ok=False)
    for d in ('raw', 'gen/Api', 'obj/Api'):
        (w / d).mkdir(parents=True, exist_ok=True)
    c_env = dict(env, CARGO_TARGET_DIR=str(out_dir / 'cargo-target'), CARGO_NET_OFFLINE='true')
    charon_cmd = [
        'charon', 'cargo', '--sysroot', 'default', '--preset=aeneas',
        '--dest-file', str(w / 'api.llbc'),
    ]
    for s in START_FROM:
        charon_cmd += ['--start-from', s]
    for o in OPAQUE:
        charon_cmd += ['--opaque', o]
    charon_cmd += ['--', '--lib', '--locked', '--target', target]
    if prof == 'release':
        charon_cmd.append('--release')
    oc.run(charon_cmd, cwd=staged_src, env=c_env, out=w / 'charon.log', timeout=180)
    oc.run([
        'aeneas', '-backend', 'lean', '-namespace', NS, '-split-files',
        '-no-progress-bar', '-emit-json', '-max-heartbeats', '8000000',
        '-max-recdepth', '16000', '-print-error-emitters', '-filter-trait-methods',
        '-dest', str(w / 'raw'), str(w / 'api.llbc'),
    ], cwd=staged_src, env=c_env, out=w / 'aeneas.log', timeout=120)

    prepare_generated(w / 'raw', w / 'gen' / 'Api', prof)

    libs = [str(w / 'obj'), str(aeb / '.lake/build/lib/lean')]
    for pkg in sorted((aeb / '.lake/packages').iterdir()):
        lib = pkg / '.lake/build/lib/lean'
        if lib.is_dir():
            libs.append(str(lib))
    l_env = dict(env, LEAN_PATH=':'.join(libs))

    def compile_lean(src: Path, obj: Path, log: Path, *, root: Path) -> str:
        return oc.run([
            str(leanbin / 'lean'), '-s', '192000', '-R', str(root),
            '-Dweak.linter.concreteInstances=false', '-Dweak.linter.style.nameCheck=false',
            '-DwarningAsError=true',
            '-o', str(obj), str(src),
        ], env=l_env, out=log, timeout=180)

    compile_lean(API / 'Checked.lean', w / 'obj' / 'Checked.olean', w / 'Checked.log', root=API)
    compile_lean(w / 'gen' / 'Api' / 'TypesExternal.lean', w / 'obj' / 'Api' / 'TypesExternal.olean', w / 'TypesExternal.log', root=w / 'gen')
    compile_lean(w / 'gen' / 'Api' / 'Types.lean', w / 'obj' / 'Api' / 'Types.olean', w / 'Types.log', root=w / 'gen')
    compile_lean(w / 'gen' / 'Api' / 'FunsExternal.lean', w / 'obj' / 'Api' / 'FunsExternal.olean', w / 'FunsExternal.log', root=w / 'gen')
    compile_lean(w / 'gen' / 'Api' / 'Funs.lean', w / 'obj' / 'Api' / 'Funs.olean', w / 'Funs.log', root=w / 'gen')

    claims_out = ''
    for m in MODULES:
        out = compile_lean(CORE_DIR / f'{m}.lean', w / 'obj' / f'{m}.olean', w / f'{m}.log', root=CORE_DIR)
        if m == 'Claims':
            claims_out = out

    check_signatures_inventory(SIGNATURES)
    sig = w / 'Signatures.lean'
    sig.write_text(SIGNATURES, encoding='utf-8')
    compile_lean(sig, w / 'obj' / 'Signatures.olean', w / 'Signatures.log', root=w)
    sig_sa = w / 'SignaturesStandalone.lean'
    sig_sa.write_text(render_standalone_signatures(SIGNATURES), encoding='utf-8')
    compile_lean(sig_sa, w / 'obj' / 'SignaturesStandalone.olean', w / 'SignaturesStandalone.log', root=w)
    axioms = check_axioms(claims_out)

    rec = {'profile': prof, 'target': target, 'claims': len(CLAIMS), 'axioms': axioms, 'seconds': round(time.monotonic() - t0, 2)}
    if replay:
        ndjson = w / 'proof.ndjson'
        with ndjson.open('wb') as fh:
            p = subprocess.run(
                ['timeout', '-k', '2s', '180s', str(leanbin / 'leanexport'), 'Claims', '--', *CLAIMS],
                env=l_env, stdout=fh, stderr=subprocess.PIPE,
            )
        if p.returncode != 0:
            sys.stderr.write(p.stderr.decode(errors='replace'))
            raise SystemExit(p.returncode)
        digest = sha256(ndjson.read_bytes()).hexdigest()
        rec['certificate'] = certificate.replay(ndjson, digest, CLAIMS, DEFINITIONS)
    print(f'[{target}][core_complete] {prof} passed in {rec["seconds"]}s ({rec.get("certificate", {}).get("sha256", "")[:16]})', flush=True)
    return rec


def main():
    target = validate_target(sys.argv[2] if len(sys.argv) > 2 else 'aarch64-apple-darwin')
    if len(sys.argv) > 1:
        out_dir = oc.ensure_disjoint_from_root(Path(sys.argv[1]))
        out_dir.mkdir(parents=True, exist_ok=False)
    else:
        tmp = Path(tempfile.mkdtemp(prefix='blake3-core-complete-verify-'))
        try:
            out_dir = oc.ensure_disjoint_from_root(tmp)
        except SystemExit:
            tmp.rmdir()
            raise
    aeb = Path(os.environ['AEB']).resolve()
    leanbin = Path(os.environ['LEANBIN']).resolve()
    env = dict(os.environ)
    oc.pinned(env, aeb, leanbin)
    staged = oc.stage_workspace(ROOT, out_dir / 'src')
    startup = (staged / 'src' / 'self_test.rs').read_text(encoding='utf-8')
    block.boundary(startup, 'impl Drop for Failed {', '9c0ba2d56ff5b79be2fb3a3deefdef94846e44b42700d3d076b4ee14243547ed')
    res = {p: verify_profile(p, target, out_dir, staged, env, aeb, leanbin, replay=True) for p in ('dev', 'release')}
    delta = check_profile_delta(out_dir / 'dev', out_dir / 'release')
    summary = {'target': target, 'claims': len(CLAIMS), 'definitions': len(DEFINITIONS), 'profile_delta': delta, 'profiles': res}
    (out_dir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print(f'[{target}][core_complete] ALL {len(CLAIMS)} claims + {len(DEFINITIONS)} definitions verified (dev + release + leanchecker + leanchecker-paranoid).')


if __name__ == '__main__':
    main()
