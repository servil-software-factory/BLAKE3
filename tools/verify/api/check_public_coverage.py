#!/usr/bin/env python3
"""Fail-closed 100% public API formal verification coverage gate for blake3-servil-core.

Enforces that EVERY public free function, public inherent method, public trait
method, and concrete crate-defined trait implementation method of
`blake3-servil-core` (91 public functions & methods + 5 concrete
`Prepared::as_part` trait impls = 96 public callables) is backed by an active
Lean 4 proof suite scheduled by `tools/verify/api/run.py --suite all`:

1. Live proof-suite & Lean-statement verification (zero external toolchains,
   runs in CI `python_tools` on CPython and PyPy): for every entry in
   `PUBLIC_API_COVERAGE`, verifies:
   - `suite` is scheduled by `run.resolve_suites("all")`,
   - defining-path <-> `charon_root` <-> `lean_def` <-> `lean_symbol` correspondence,
   - `charon_root` is in `START_FROM`/`ROOTS` and never matches `OPAQUE`/`block.CUTS`
     under each driver's actual Charon 0.1.341 pattern transformation,
   - `lean_def` is in `DEFINITIONS` (when declared by the suite),
   - every listed claim is in `CLAIMS` and exists in compiled `MODULES` (never
     reading generated/uncompiled lookalike files), and
   - whole-token Lean qname matching in the claim statement (and exact `unfold`
     target-list matching inside the claim's proof body for delegated entries).
2. Compiler-authoritative rustdoc JSON verification (`--rustdoc-json` or
   `--run-rustdoc`, run offline in CI `api_proofs` via `run.py --coverage`):
   invokes `rustc`/`cargo rustdoc --output-format json --document-hidden-items`
   across every target in `run.RUST_TARGETS` in both `dev` and compiler-expanded
   `release` (`-C panic=abort -Z unpretty=expanded`) profiles, checks generated
   `OUT_DIR/asm_includes.rs` and forbids `dyn` trait objects in expanded `impl`
   headers or `type` declarations, rejects dangling/inconsistent IDs, globs,
   non-`BUILD_VERSION` external exports, and unnameable `crate_id == 0` types
   reachable from public values/fields/signatures, discovers every concrete impl
   of every crate-defined trait (`crate_id == 0`), and asserts exact 1-to-1 key
   and defining-path equality with `PUBLIC_API_COVERAGE`.
3. Structural Lean 4 kernel export verification (`--proof-out`, run in CI
   `api_proofs` via `run.py --coverage` after `leanchecker` + `leanchecker-paranoid`):
   parses `lean4export` 3.1.0 `proof.ndjson` (`dev` and `release`) to confirm
   every covered callable translates to a safe `def` (never `opaque`/`axiom`)
   and its theorem is a `thm` referencing it.
"""
from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / 'tools' / 'verify' / 'api'
if str(API) not in sys.path:
    sys.path.insert(0, str(API))


@dataclass(frozen=True)
class CoverageEntry:
    suite: str
    charon_root: str
    lean_def: str
    lean_symbol: str
    claims: tuple[str, ...]
    unfolds: tuple[str, ...] = ()


# Complete authoritative mapping of all 96 public callables of blake3-servil-core
# (13 free functions + 76 inherent methods + 2 trait methods + 5 concrete
# `Prepared::as_part` impls) to their active `run.py --suite all` proof suites.
PUBLIC_API_COVERAGE: dict[str, CoverageEntry] = {
    # --- Free functions (13) ---
    'fn:convenience::hash': CoverageEntry(
        'aarch64', 'convenience::hash', 'actual_api.convenience.hash',
        'convenience.hash', ('Entry.plain', 'OneBlock.plain', 'HashAll.plain'),
    ),
    'fn:convenience::hash_with': CoverageEntry(
        'aarch64', 'convenience::hash_with', 'actual_api.convenience.hash_with',
        'convenience.hash_with', ('Entry.hash_with', 'Entry.derive'),
    ),
    'fn:convenience::hash_xof': CoverageEntry(
        'tree', 'crate::convenience::hash_xof', 'tree_api.convenience.hash_xof',
        'convenience.hash_xof', ('TreeVerify.hash_xof_c2sp',),
    ),
    'fn:initialize': CoverageEntry(
        'aarch64', 'initialize', 'actual_api.initialize',
        'initialize', ('Launch.first', 'Launch.concurrent', 'Launch.reused'),
    ),
    'fn:throughput::finalize_each': CoverageEntry(
        'core_complete', 'crate::each::finalize_each', 'core_api.each.finalize_each',
        'each.finalize_each',
        ('CoreVerify.throughput_finalize_each_refuses_mismatch', 'CoreVerify.throughput_finalize_each_empty',
         'CoreVerify.throughput_finalize_each_one', 'CoreVerify.throughput_finalize_each_many'),
    ),
    'fn:throughput::hash_blocks': CoverageEntry(
        'output', 'crate::throughput::hash_blocks', 'output_api.throughput.hash_blocks',
        'throughput.hash_blocks', ('OutputVerify.hash_blocks_exact',),
    ),
    'fn:throughput::hash_each': CoverageEntry(
        'core_complete', 'crate::each::hash_each', 'core_api.each.hash_each',
        'each.hash_each',
        ('CoreVerify.throughput_hash_each_refuses_mismatch', 'CoreVerify.throughput_hash_each_exact'),
    ),
    'fn:throughput::hash_each_slices': CoverageEntry(
        'core_complete', 'crate::each::hash_each_slices', 'core_api.each.hash_each_slices',
        'each.hash_each_slices',
        ('CoreVerify.throughput_hash_each_slices_refuses_mismatch', 'CoreVerify.throughput_hash_each_slices_exact'),
    ),
    'fn:throughput::hash_many': CoverageEntry(
        'core_complete', 'crate::throughput::hash_many', 'core_api.throughput.hash_many',
        'throughput.hash_many',
        ('CoreVerify.throughput_hash_many_refuses_mismatch', 'CoreVerify.throughput_hash_many_exact',
         'CoreVerify.hash_many_nonzero_empty_batch_exact'),
    ),
    'fn:throughput::hash_many_keyed_one': CoverageEntry(
        'output', 'crate::throughput::hash_many_keyed_one', 'output_api.throughput.hash_many_keyed_one',
        'throughput.hash_many_keyed_one',
        ('OutputVerify.hash_many_keyed_one_refuses_len_mismatch', 'OutputVerify.hash_many_keyed_one_empty',
         'OutputVerify.hash_many_keyed_one_short_exact', 'OutputVerify.hash_many_keyed_one_long_exact'),
    ),
    'fn:throughput::left_len': CoverageEntry(
        'tree', 'crate::throughput::left_len', 'tree_api.throughput.left_len',
        'throughput.left_len', ('TreeVerify.left_len_c2sp', 'TreeVerify.left_len_bounds', 'TreeVerify.left_len_refuses'),
    ),
    'fn:throughput::level_of': CoverageEntry(
        'extra', 'crate::throughput::level_of', 'extra_api.throughput.level_of',
        'throughput.level_of', ('ExtraVerify.level_of_exact', 'ExtraVerify.level_of_refuses'),
    ),
    'fn:throughput::update_each': CoverageEntry(
        'core_complete', 'crate::each::update_each', 'core_api.each.update_each',
        'each.update_each',
        ('CoreVerify.throughput_update_each_refuses_oob', 'CoreVerify.throughput_update_each_exact'),
    ),

    # --- ContextKey, Hash, OutputReader inherent methods (9) ---
    'method:ContextKey::as_bytes': CoverageEntry(
        'hex', 'crate::ContextKey::as_bytes', 'hex_api.ContextKey.as_bytes',
        'ContextKey.as_bytes', ('HexVerify.context_key_as_bytes_exact',),
    ),
    'method:ContextKey::new': CoverageEntry(
        'extra', 'crate::ContextKey::new', 'extra_api.ContextKey.new',
        'ContextKey.new', ('ExtraVerify.context_key_c2sp',),
    ),
    'method:Hash::as_bytes': CoverageEntry(
        'hex', 'crate::Hash::as_bytes', 'hex_api.Hash.as_bytes',
        'Hash.as_bytes', ('HexVerify.hash_bytes_roundtrip',),
    ),
    'method:Hash::as_slice': CoverageEntry(
        'extra', 'crate::Hash::as_slice', 'extra_api.Hash.as_slice',
        'Hash.as_slice', ('ExtraVerify.hash_as_slice_exact',),
    ),
    'method:Hash::from_bytes': CoverageEntry(
        'hex', 'crate::Hash::from_bytes', 'hex_api.Hash.from_bytes',
        'Hash.from_bytes', ('HexVerify.hash_bytes_roundtrip',),
    ),
    'method:Hash::from_slice': CoverageEntry(
        'hex', 'crate::Hash::from_slice', 'hex_api.Hash.from_slice',
        'Hash.from_slice', ('HexVerify.hash_from_slice_exact', 'HexVerify.hash_from_slice_refuses_bad_len'),
    ),
    'method:OutputReader::fill': CoverageEntry(
        'core_complete', 'crate::OutputReader::fill', 'core_api.OutputReader.fill',
        'OutputReader.fill',
        ('CoreVerify.output_reader_fill_empty', 'CoreVerify.output_reader_fill_refuses_past_end',
         'CoreVerify.output_reader_fill_exact', 'CoreVerify.output_reader_fill_compose'),
    ),
    'method:OutputReader::position': CoverageEntry(
        'core_complete', 'crate::OutputReader::position', 'core_api.OutputReader.position',
        'OutputReader.position', ('CoreVerify.output_reader_position_exact', 'CoreVerify.output_reader_set_then_position'),
    ),
    'method:OutputReader::set_position': CoverageEntry(
        'core_complete', 'crate::OutputReader::set_position', 'core_api.OutputReader.set_position',
        'OutputReader.set_position', ('CoreVerify.output_reader_set_position_exact', 'CoreVerify.output_reader_set_then_position'),
    ),

    # --- convenience::Hasher inherent methods (5) ---
    'method:convenience::Hasher::finalize': CoverageEntry(
        'inc', 'crate::incremental::Hasher::finalize', 'inc_api.incremental.Hasher.finalize',
        'incremental.Hasher.finalize', ('IncVerify.finalize_c2sp',),
    ),
    'method:convenience::Hasher::finalize_xof': CoverageEntry(
        'inc', 'crate::incremental::Hasher::finalize_xof', 'inc_api.incremental.Hasher.finalize_xof',
        'incremental.Hasher.finalize_xof', ('IncVerify.finalize_xof_c2sp',),
    ),
    'method:convenience::Hasher::new': CoverageEntry(
        'core_complete', 'crate::incremental::Hasher::new', 'core_api.incremental.Hasher.new',
        'incremental.Hasher.new', ('CoreVerify.hasher_new_exact',),
    ),
    'method:convenience::Hasher::on_this_core': CoverageEntry(
        'inc', 'crate::incremental::Hasher::on_this_core', 'inc_api.incremental.Hasher.on_this_core',
        'incremental.Hasher.on_this_core', ('IncVerify.on_this_core_exact',),
    ),
    'method:convenience::Hasher::update': CoverageEntry(
        'inc', 'crate::incremental::Hasher::update', 'inc_api.incremental.Hasher.update',
        'incremental.Hasher.update', ('IncVerify.update_c2sp', 'IncVerify.update_split_c2sp'),
    ),

    # --- throughput::{Batch, Block, Blocks} inherent methods (18) ---
    'method:throughput::Batch::bytes': CoverageEntry(
        'core_complete', 'crate::block::Batch::bytes', 'core_api.block.Batch.impl.bytes',
        'block.Batch.impl.bytes', ('CoreVerify.part_bytes_exact',),
    ),
    'method:throughput::Batch::from_blocks': CoverageEntry(
        'batch', 'crate::block::Batch::from_blocks', 'batch_api.block.Batch.from_blocks',
        'block.Batch.from_blocks', ('BatchVerify.batch_from_blocks_valid', 'BatchVerify.batch_from_blocks_refuses_unaligned'),
    ),
    'method:throughput::Batch::from_blocks_with': CoverageEntry(
        'core_complete', 'crate::block::Batch::from_blocks_with', 'core_api.block.Batch.from_blocks_with',
        'block.Batch.from_blocks_with',
        ('CoreVerify.batch_from_blocks_with_refuses_overflow', 'CoreVerify.batch_from_blocks_with_refuses_bad_block_count',
         'CoreVerify.batch_from_blocks_with_exact', 'CoreVerify.batch_from_blocks_with_invokes_all_indices'),
    ),
    'method:throughput::Batch::is_empty': CoverageEntry(
        'hex', 'crate::block::Batch::is_empty', 'hex_api.block.Batch.is_empty',
        'block.Batch.is_empty', ('HexVerify.batch_is_empty_exact',),
    ),
    'method:throughput::Batch::len': CoverageEntry(
        'hex', 'crate::block::Batch::len', 'hex_api.block.Batch.len',
        'block.Batch.len', ('HexVerify.batch_len_exact',),
    ),
    'method:throughput::Batch::message_len': CoverageEntry(
        'hex', 'crate::block::Batch::message_len', 'hex_api.block.Batch.impl.message_len',
        'block.Batch.impl.message_len', ('HexVerify.batch_message_len_exact',),
    ),
    'method:throughput::Batch::part': CoverageEntry(
        'batch', 'crate::block::Batch::part', 'batch_api.block.Batch.part',
        'block.Prepared.part.default',
        ('BatchVerify.prepared_part_exact', 'BatchVerify.prepared_part_refuses_inverted', 'BatchVerify.prepared_part_refuses_oob'),
        unfolds=('block.Batch.part',),
    ),
    'method:throughput::Batch::slot': CoverageEntry(
        'core_complete', 'crate::block::Batch::slot', 'core_api.block.Batch.impl.slot',
        'block.Batch.impl.slot', ('CoreVerify.part_slot_exact',),
    ),
    'method:throughput::Block::bytes': CoverageEntry(
        'core_complete', 'crate::block::Block::bytes', 'core_api.block.Block.bytes',
        'block.Block.bytes', ('CoreVerify.block_bytes_exact',),
    ),
    'method:throughput::Block::bytes_mut': CoverageEntry(
        'core_complete', 'crate::block::Block::bytes_mut', 'core_api.block.Block.bytes_mut',
        'block.Block.bytes_mut', ('CoreVerify.block_bytes_mut_exact',),
    ),
    'method:throughput::Block::from_bytes': CoverageEntry(
        'core_complete', 'crate::block::Block::from_bytes', 'core_api.block.Block.from_bytes',
        'block.Block.from_bytes',
        ('CoreVerify.block_from_bytes_empty', 'CoreVerify.block_from_bytes_misaligned',
         'CoreVerify.block_from_bytes_partial', 'CoreVerify.block_from_bytes_aligned_multiple'),
    ),
    'method:throughput::Blocks::as_bytes': CoverageEntry(
        'core_complete', 'crate::block::Blocks::as_bytes', 'core_api.block.Blocks.as_bytes',
        'block.Blocks.as_bytes', ('CoreVerify.blocks_as_bytes_exact',),
    ),
    'method:throughput::Blocks::blocks': CoverageEntry(
        'core_complete', 'crate::block::Blocks::blocks', 'core_api.block.Blocks.blocks',
        'block.Blocks.blocks', ('CoreVerify.blocks_blocks_empty', 'CoreVerify.blocks_blocks_nonempty'),
    ),
    'method:throughput::Blocks::copy_from_slice': CoverageEntry(
        'core_complete', 'crate::block::Blocks::copy_from_slice', 'core_api.block.Blocks.copy_from_slice',
        'block.Blocks.copy_from_slice',
        ('CoreVerify.blocks_copy_from_slice_refuses_oversized', 'CoreVerify.blocks_copy_from_slice_exact'),
    ),
    'method:throughput::Blocks::from_bytes_zero_padded': CoverageEntry(
        'core_complete', 'crate::block::Blocks::from_bytes_zero_padded', 'core_api.block.Blocks.from_bytes_zero_padded',
        'block.Blocks.from_bytes_zero_padded',
        ('CoreVerify.blocks_from_bytes_zero_padded_empty', 'CoreVerify.blocks_from_bytes_zero_padded_overflow',
         'CoreVerify.blocks_from_bytes_zero_padded_short', 'CoreVerify.blocks_from_bytes_zero_padded_misaligned',
         'CoreVerify.blocks_from_bytes_zero_padded_aligned'),
    ),
    'method:throughput::Blocks::from_mut': CoverageEntry(
        'hex', 'crate::block::Blocks::from_mut', 'hex_api.block.Blocks.from_mut',
        'block.Blocks.from_mut', ('HexVerify.blocks_from_mut_exact', 'HexVerify.blocks_from_mut_refuses_oversized'),
    ),
    'method:throughput::Blocks::from_zero_padded': CoverageEntry(
        'hex', 'crate::block::Blocks::from_zero_padded', 'hex_api.block.Blocks.from_zero_padded',
        'block.Blocks.from_zero_padded', ('HexVerify.blocks_from_zero_padded_iff',),
    ),
    'method:throughput::Blocks::is_empty': CoverageEntry(
        'core_complete', 'crate::block::Blocks::is_empty', 'core_api.block.Blocks.is_empty',
        'block.Blocks.is_empty', ('CoreVerify.blocks_is_empty_exact',),
    ),
    'method:throughput::Blocks::len': CoverageEntry(
        'core_complete', 'crate::block::Blocks::len', 'core_api.block.Blocks.impl.len',
        'block.Blocks.impl.len', ('CoreVerify.blocks_len_exact',),
    ),

    # --- throughput::Compressor inherent methods (11) ---
    'method:throughput::Compressor::compress_at': CoverageEntry(
        'output', 'crate::throughput::Compressor::compress_at', 'output_api.throughput.Compressor.compress_at',
        'throughput.Compressor.compress_at', ('OutputVerify.compressor_compress_at_exact',),
    ),
    'method:throughput::Compressor::compress_at_16': CoverageEntry(
        'output', 'crate::throughput::Compressor::compress_at_16', 'output_api.throughput.Compressor.compress_at_16',
        'throughput.Compressor.compress_at_16', ('OutputVerify.compressor_compress_at_16_exact',),
    ),
    'method:throughput::Compressor::compress_chains_16_strided': CoverageEntry(
        'merkle', 'crate::throughput::Compressor::compress_chains_16_strided',
        'merkle_api.throughput.Compressor.compress_chains_16_strided',
        'throughput.Compressor.compress_chains_16_strided',
        ('MerkleVerify.compressor_compress_chains_16_strided_exact',),
    ),
    'method:throughput::Compressor::compress_chains_16': CoverageEntry(
        'merkle', 'crate::throughput::Compressor::compress_chains_16',
        'merkle_api.throughput.Compressor.compress_chains_16',
        'throughput.Compressor.compress_chains_16',
        ('MerkleVerify.compressor_compress_chains_16_exact',),
    ),
    'method:throughput::Compressor::compress_counter_range': CoverageEntry(
        'range', 'crate::throughput::Compressor::compress_counter_range',
        'range_api.throughput.Compressor.compress_counter_range',
        'throughput.Compressor.compress_counter_range',
        ('RangeVerify.compressor_compress_counter_range_exact',),
    ),
    'method:throughput::Compressor::compress_many_32_sequential': CoverageEntry(
        'merkle', 'crate::throughput::Compressor::compress_many_32_sequential',
        'merkle_api.throughput.Compressor.compress_many_32_sequential',
        'throughput.Compressor.compress_many_32_sequential',
        ('MerkleVerify.compressor_compress_many_32_sequential_exact',),
    ),
    'method:throughput::Compressor::compress_many_at': CoverageEntry(
        'merkle', 'crate::throughput::Compressor::compress_many_at',
        'merkle_api.throughput.Compressor.compress_many_at',
        'throughput.Compressor.compress_many_at',
        ('MerkleVerify.compressor_compress_many_at_exact',),
    ),
    'method:throughput::Compressor::compress_merkle_path_16': CoverageEntry(
        'merkle', 'crate::throughput::Compressor::compress_merkle_path_16',
        'merkle_api.throughput.Compressor.compress_merkle_path_16',
        'throughput.Compressor.compress_merkle_path_16',
        ('MerkleVerify.compressor_compress_merkle_path_16_exact',),
    ),
    'method:throughput::Compressor::compress_merkle_paths_16': CoverageEntry(
        'merkle', 'crate::throughput::Compressor::compress_merkle_paths_16',
        'merkle_api.throughput.Compressor.compress_merkle_paths_16',
        'throughput.Compressor.compress_merkle_paths_16',
        ('MerkleVerify.compressor_compress_merkle_paths_16_exact',),
    ),
    'method:throughput::Compressor::new': CoverageEntry(
        'core_complete', 'crate::throughput::Compressor::new', 'core_api.throughput.Compressor.new',
        'throughput.Compressor.new', ('CoreVerify.compressor_new_exact',),
    ),
    'method:throughput::Compressor::on_this_core': CoverageEntry(
        'core_complete', 'crate::throughput::Compressor::on_this_core', 'core_api.throughput.Compressor.on_this_core',
        'throughput.Compressor.on_this_core', ('CoreVerify.compressor_on_this_core_exact',),
    ),

    # --- throughput::{Cv, LastCv, MerklePaths} inherent methods (13) ---
    'method:throughput::Cv::as_bytes': CoverageEntry(
        'extra', 'crate::throughput::Cv::as_bytes', 'extra_api.throughput.Cv.as_bytes',
        'throughput.Cv.as_bytes', ('ExtraVerify.cv_accessors_exact',),
    ),
    'method:throughput::Cv::at': CoverageEntry(
        'aarch64', 'throughput::Cv::at', 'actual_api.throughput.Cv.at',
        'Cv.at', ('Top.place', 'Top.invalid'),
    ),
    'method:throughput::Cv::index': CoverageEntry(
        'extra', 'crate::throughput::Cv::index', 'extra_api.throughput.Cv.index',
        'throughput.Cv.index', ('ExtraVerify.cv_accessors_exact',),
    ),
    'method:throughput::Cv::level': CoverageEntry(
        'extra', 'crate::throughput::Cv::level', 'extra_api.throughput.Cv.level',
        'throughput.Cv.level', ('ExtraVerify.cv_accessors_exact',),
    ),
    'method:throughput::LastCv::as_bytes': CoverageEntry(
        'extra', 'crate::throughput::LastCv::as_bytes', 'extra_api.throughput.LastCv.as_bytes',
        'throughput.LastCv.as_bytes', ('ExtraVerify.last_cv_accessors_exact',),
    ),
    'method:throughput::LastCv::at': CoverageEntry(
        'aarch64', 'throughput::LastCv::at', 'actual_api.throughput.LastCv.at',
        'LastCv.at', ('Top.last',),
    ),
    'method:throughput::LastCv::first_chunk': CoverageEntry(
        'extra', 'crate::throughput::LastCv::first_chunk', 'extra_api.throughput.LastCv.impl.first_chunk',
        'throughput.LastCv.impl.first_chunk', ('ExtraVerify.last_cv_accessors_exact',),
    ),
    'method:throughput::LastCv::len': CoverageEntry(
        'extra', 'crate::throughput::LastCv::len', 'extra_api.throughput.LastCv.impl.len',
        'throughput.LastCv.impl.len', ('ExtraVerify.last_cv_accessors_exact',),
    ),
    'method:throughput::MerklePaths::from_leaves': CoverageEntry(
        'merkle', 'crate::throughput::MerklePaths::from_leaves', 'merkle_api.throughput.MerklePaths.from_leaves',
        'throughput.MerklePaths.from_leaves', ('MerkleVerify.merkle_paths_from_leaves_exact',),
    ),
    'method:throughput::MerklePaths::from_nodes': CoverageEntry(
        'merkle', 'crate::throughput::MerklePaths::from_nodes', 'merkle_api.throughput.MerklePaths.from_nodes',
        'throughput.MerklePaths.from_nodes', ('MerkleVerify.merkle_paths_from_nodes_exact',),
    ),
    'method:throughput::MerklePaths::height': CoverageEntry(
        'merkle', 'crate::throughput::MerklePaths::height', 'merkle_api.throughput.MerklePaths.impl.height',
        'throughput.MerklePaths.impl.height', ('MerkleVerify.merkle_paths_from_nodes_exact',),
    ),
    'method:throughput::MerklePaths::is_empty': CoverageEntry(
        'merkle', 'crate::throughput::MerklePaths::is_empty', 'merkle_api.throughput.MerklePaths.is_empty',
        'throughput.MerklePaths.is_empty', ('MerkleVerify.merkle_paths_from_nodes_exact',),
    ),
    'method:throughput::MerklePaths::len': CoverageEntry(
        'merkle', 'crate::throughput::MerklePaths::len', 'merkle_api.throughput.MerklePaths.len',
        'throughput.MerklePaths.len', ('MerkleVerify.merkle_paths_from_nodes_exact',),
    ),

    # --- throughput::TreeHasher inherent methods (15) ---
    'method:throughput::TreeHasher::compressor': CoverageEntry(
        'output', 'crate::throughput::TreeHasher::compressor', 'output_api.throughput.TreeHasher.compressor',
        'throughput.TreeHasher.compressor', ('OutputVerify.tree_hasher_compressor_exact',),
    ),
    'method:throughput::TreeHasher::hash': CoverageEntry(
        'tree', 'crate::throughput::TreeHasher::hash', 'tree_api.throughput.TreeHasher.hash',
        'throughput.TreeHasher.hash', ('TreeVerify.tree_hasher_hash_c2sp',),
    ),
    'method:throughput::TreeHasher::hash_blocks': CoverageEntry(
        'output', 'crate::throughput::TreeHasher::hash_blocks', 'output_api.throughput.TreeHasher.hash_blocks',
        'throughput.TreeHasher.hash_blocks', ('OutputVerify.tree_hasher_hash_blocks_exact',),
    ),
    'method:throughput::TreeHasher::hash_each': CoverageEntry(
        'core_complete', 'crate::throughput::TreeHasher::hash_each', 'core_api.throughput.TreeHasher.hash_each',
        'throughput.TreeHasher.hash_each',
        ('CoreVerify.tree_hasher_hash_each_refuses_mismatch', 'CoreVerify.tree_hasher_hash_each_exact'),
    ),
    'method:throughput::TreeHasher::hash_each_slices': CoverageEntry(
        'core_complete', 'crate::throughput::TreeHasher::hash_each_slices', 'core_api.throughput.TreeHasher.hash_each_slices',
        'throughput.TreeHasher.hash_each_slices',
        ('CoreVerify.tree_hasher_hash_each_slices_refuses_mismatch', 'CoreVerify.tree_hasher_hash_each_slices_exact'),
    ),
    'method:throughput::TreeHasher::hash_many': CoverageEntry(
        'core_complete', 'crate::throughput::TreeHasher::hash_many', 'core_api.throughput.TreeHasher.hash_many',
        'throughput.TreeHasher.hash_many',
        ('CoreVerify.tree_hasher_hash_many_refuses_mismatch', 'CoreVerify.tree_hasher_hash_many_exact',
         'CoreVerify.hash_many_nonzero_empty_batch_exact'),
    ),
    'method:throughput::TreeHasher::hash_slices': CoverageEntry(
        'core_complete', 'crate::throughput::TreeHasher::hash_slices', 'core_api.throughput.TreeHasher.hash_slices',
        'throughput.TreeHasher.hash_slices',
        ('CoreVerify.tree_hasher_hash_slices_exact', 'CoreVerify.tree_hasher_hash_slices_refuses_overflow'),
    ),
    'method:throughput::TreeHasher::hasher': CoverageEntry(
        'tree', 'crate::throughput::TreeHasher::hasher', 'tree_api.throughput.TreeHasher.hasher',
        'throughput.TreeHasher.hasher', ('TreeVerify.tree_hasher_hasher_exact',),
    ),
    'method:throughput::TreeHasher::last_cv': CoverageEntry(
        'tree', 'crate::throughput::TreeHasher::last_cv', 'tree_api.throughput.TreeHasher.last_cv',
        'throughput.TreeHasher.last_cv',
        ('TreeVerify.last_cv_c2sp', 'TreeVerify.last_cv_refuses_empty', 'TreeVerify.last_cv_refuses_oversized'),
    ),
    'method:throughput::TreeHasher::last_parent_cv': CoverageEntry(
        'merkle', 'crate::throughput::TreeHasher::last_parent_cv', 'merkle_api.throughput.TreeHasher.last_parent_cv',
        'throughput.TreeHasher.last_parent_cv',
        ('MerkleVerify.tree_hasher_last_parent_cv_exact', 'MerkleVerify.tree_hasher_last_parent_cv_refuses_non_siblings'),
    ),
    'method:throughput::TreeHasher::new': CoverageEntry(
        'tree', 'crate::throughput::TreeHasher::new', 'tree_api.throughput.TreeHasher.new',
        'throughput.TreeHasher.new', ('TreeVerify.tree_hasher_new_c2sp',),
    ),
    'method:throughput::TreeHasher::on_this_core': CoverageEntry(
        'tree', 'crate::throughput::TreeHasher::on_this_core', 'tree_api.throughput.TreeHasher.on_this_core',
        'throughput.TreeHasher.on_this_core', ('TreeVerify.tree_hasher_on_this_core_exact',),
    ),
    'method:throughput::TreeHasher::parent_cv': CoverageEntry(
        'merkle', 'crate::throughput::TreeHasher::parent_cv', 'merkle_api.throughput.TreeHasher.parent_cv',
        'throughput.TreeHasher.parent_cv',
        ('MerkleVerify.tree_hasher_parent_cv_exact', 'MerkleVerify.tree_hasher_parent_cv_refuses_non_siblings'),
    ),
    'method:throughput::TreeHasher::parent_cvs': CoverageEntry(
        'core_complete', 'crate::throughput::TreeHasher::parent_cvs', 'core_api.throughput.TreeHasher.parent_cvs',
        'throughput.TreeHasher.parent_cvs',
        ('CoreVerify.tree_hasher_parent_cvs_refuses_odd_children', 'CoreVerify.tree_hasher_parent_cvs_refuses_out_len_mismatch',
         'CoreVerify.tree_hasher_parent_cvs_empty', 'CoreVerify.tree_hasher_parent_cvs_refuses_odd_first',
         'CoreVerify.tree_hasher_parent_cvs_refuses_nonconsecutive', 'CoreVerify.tree_hasher_parent_cvs_exact'),
    ),
    'method:throughput::TreeHasher::root_hash': CoverageEntry(
        'tree', 'crate::throughput::TreeHasher::root_hash', 'tree_api.throughput.TreeHasher.root_hash',
        'throughput.TreeHasher.root_hash', ('TreeVerify.root_hash_c2sp',),
    ),
    'method:throughput::TreeHasher::subtree_cv': CoverageEntry(
        'tree', 'crate::throughput::TreeHasher::subtree_cv', 'tree_api.throughput.TreeHasher.subtree_cv',
        'throughput.TreeHasher.subtree_cv', ('TreeVerify.subtree_cv_c2sp', 'TreeVerify.subtree_cv_refuses_bad_len'),
    ),

    # --- throughput::Prepared trait methods (2) + all 4 concrete core impls (4) ---
    'trait_method:throughput::Prepared::as_batch': CoverageEntry(
        'core_complete', '{impl crate::block::Prepared for _}',
        'core_api.block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        'Blake3_servil_coreBlockPrepared.as_batch',
        ('CoreVerify.prepared_batch_as_batch_exact',
         'CoreVerify.prepared_slice16_as_batch_exact', 'CoreVerify.prepared_slice32_as_batch_exact',
         'CoreVerify.prepared_slice64_as_batch_exact'),
    ),
    'trait_method:throughput::Prepared::part': CoverageEntry(
        'core_complete', 'crate::block::Prepared::part', 'core_api.block.Prepared.part.default',
        'block.Prepared.part.default',
        ('CoreVerify.prepared_part_exact', 'CoreVerify.prepared_part_refuses_bad_range'),
    ),
    'trait_impl:throughput::Prepared::as_batch for throughput::Batch': CoverageEntry(
        'core_complete', '{impl crate::block::Prepared for _}',
        'core_api.block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        'block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        ('CoreVerify.prepared_batch_as_batch_exact',),
    ),
    'trait_impl:throughput::Prepared::as_batch for [[u8; 16]]': CoverageEntry(
        'core_complete', '{impl crate::block::Prepared for _}',
        'core_api.SliceArrayU816.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        'SliceArrayU816.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        ('CoreVerify.prepared_slice16_as_batch_exact',),
    ),
    'trait_impl:throughput::Prepared::as_batch for [[u8; 32]]': CoverageEntry(
        'core_complete', '{impl crate::block::Prepared for _}',
        'core_api.SliceArrayU832.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        'SliceArrayU832.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        ('CoreVerify.prepared_slice32_as_batch_exact',),
    ),
    'trait_impl:throughput::Prepared::as_batch for [[u8; 64]]': CoverageEntry(
        'core_complete', '{impl crate::block::Prepared for _}',
        'core_api.SliceArrayU864.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        'SliceArrayU864.Insts.Blake3_servil_coreBlockPrepared.as_batch',
        ('CoreVerify.prepared_slice64_as_batch_exact',),
    ),
}


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise RuntimeError(f'check_public_coverage: {msg}')


_DOC_ATTR_RE = re.compile(r'^\s*#\s*\[\s*doc\s*\(([\s\S]*)\)\s*\]\s*$')


def _doc_attr_str_has_hidden(attr_text: str) -> bool:
    """Return True iff `attr_text` is a `#[doc(..., hidden, ...)]` attribute
    (anchored to the whole attribute so `#[deprecated(note = "#[doc(hidden)]")]`
    never matches, and `#[doc(alias = "hidden")]` never matches)."""
    m = _DOC_ATTR_RE.match(attr_text)
    if m is None:
        return False
    for arg in _split_top_level_commas(m.group(1)):
        if arg.strip() == 'hidden':
            return True
    return False


def _is_doc_hidden(attrs: list) -> bool:
    """Recognize genuine `#[doc(..., hidden, ...)]` attributes in rustdoc JSON."""
    for a in attrs:
        if isinstance(a, str):
            if _doc_attr_str_has_hidden(a):
                return True
        elif isinstance(a, dict):
            other = a.get('other')
            if isinstance(other, str) and _doc_attr_str_has_hidden(other):
                return True
            if a.get('doc') == 'hidden':
                return True
            if 'hidden' in a and a.get('hidden') is True:
                return True
    return False


def _fmt_rustdoc_generic_arg(arg: object, type_public_path: dict[str, str]) -> str | None:
    if not isinstance(arg, dict):
        raise RuntimeError(f'check_public_coverage: malformed rustdoc generic arg {arg!r}')
    if 'lifetime' in arg:
        return None
    if 'type' in arg:
        return _fmt_rustdoc_type(arg['type'], type_public_path)
    if 'const' in arg:
        c = arg['const']
        if isinstance(c, dict):
            return str(c.get('value') or c.get('expr') or c)
        return str(c)
    raise RuntimeError(f'check_public_coverage: unsupported rustdoc generic arg encoding {arg!r}')


def _fmt_rustdoc_type(ty: dict, type_public_path: dict[str, str]) -> str:
    if not isinstance(ty, dict):
        raise RuntimeError(f'check_public_coverage: malformed rustdoc type {ty!r}')
    if 'resolved_path' in ty:
        rp = ty['resolved_path']
        tid = str(rp['id'])
        base = type_public_path.get(tid, rp['path'])
        args = rp.get('args')
        if args is not None:
            _require(isinstance(args, dict), f'malformed resolved_path args {args!r}')
            if 'angle_bracketed' in args:
                ab = args['angle_bracketed']
                _require(not ab.get('constraints'), f'unsupported associated type constraints {ab!r}')
                fmt_args = [
                    fa for fa in (_fmt_rustdoc_generic_arg(a, type_public_path) for a in ab.get('args', []))
                    if fa is not None
                ]
                if fmt_args:
                    return f'{base}<{", ".join(fmt_args)}>'
            else:
                raise RuntimeError(f'check_public_coverage: unsupported resolved_path args encoding {args!r}')
        return base
    if 'slice' in ty:
        return f'[{_fmt_rustdoc_type(ty["slice"], type_public_path)}]'
    if 'array' in ty:
        a = ty['array']
        return f'[{_fmt_rustdoc_type(a["type"], type_public_path)}; {a["len"]}]'
    if 'primitive' in ty:
        return str(ty['primitive'])
    if 'borrowed_ref' in ty:
        br = ty['borrowed_ref']
        mut = 'mut ' if br.get('is_mutable') else ''
        return f'&{mut}{_fmt_rustdoc_type(br["type"], type_public_path)}'
    if 'tuple' in ty:
        elems = ', '.join(_fmt_rustdoc_type(e, type_public_path) for e in ty['tuple'])
        return f'({elems})'
    if 'raw_pointer' in ty:
        rp = ty['raw_pointer']
        mut = 'mut' if rp.get('is_mutable') else 'const'
        return f'*{mut} {_fmt_rustdoc_type(rp["type"], type_public_path)}'
    if 'generic' in ty:
        return str(ty['generic'])
    raise RuntimeError(f'check_public_coverage: unsupported rustdoc type encoding {ty!r}')


def _rustdoc_defining_path(data: dict, tid: object, fallback_name: str = '', *, require_in_paths: bool = False) -> str:
    paths = data.get('paths')
    if isinstance(paths, dict) and str(tid) in paths:
        entry = paths[str(tid)]
        _require(isinstance(entry, dict), f'malformed rustdoc `paths` entry for id `{tid}`')
        _require(type(entry.get('crate_id')) is int, f'malformed crate_id on rustdoc `paths` entry `{tid}`')
        segs = entry.get('path')
        if isinstance(segs, list) and segs:
            if segs[0] == 'blake3_servil_core':
                return 'crate::' + '::'.join(segs[1:])
            return '::'.join(segs)
    if require_in_paths:
        raise RuntimeError(f'check_public_coverage: missing rustdoc `paths` entry for id `{tid}` ({fallback_name})')
    return fallback_name


def _record_pub_item(pub_items: dict[str, str], key: str, def_path: str) -> None:
    """Record a public callable binding, failing closed on any duplicate or conflicting binding."""
    if key in pub_items:
        raise RuntimeError(
            f'check_public_coverage: duplicate or conflicting public binding for `{key}` '
            f'({pub_items[key]!r} vs {def_path!r})'
        )
    pub_items[key] = def_path


def _span_mod_path(item: dict) -> str | None:
    span = item.get('span')
    if not isinstance(span, dict):
        return None
    fn = span.get('filename')
    if not isinstance(fn, str):
        return None
    norm = Path(fn).as_posix()
    if norm.startswith('src/') and norm.endswith('.rs'):
        rel = norm[len('src/'):-len('.rs')]
        if rel == 'lib':
            return 'crate'
        parts = rel.split('/')
        if len(parts) >= 2 and parts[-1] == 'mod':
            parts = parts[:-1]
        return 'crate::' + '::'.join(parts)
    return None


class _UnnameableLocalType(Exception):
    """Internal probe signal distinguishing an unexported local type from schema errors."""


def extract_rustdoc_public_api(
    data: dict,
    *,
    impl_scopes_out: dict[str, set[str]] | None = None,
    require_paths: bool = True,
) -> dict[str, str]:
    """Extract `public_callable_key -> defining_rust_path` from compiler-emitted rustdoc JSON."""
    fmt_ver = data.get('format_version')
    _require(
        type(fmt_ver) is int and 33 <= fmt_ver <= 65,
        f'unsupported or missing rustdoc JSON format_version: {fmt_ver!r}',
    )
    idx = data.get('index')
    paths_tbl = data.get('paths')
    root_id = data.get('root')
    _require(isinstance(idx, dict) and str(root_id) in idx, 'missing root/index in rustdoc JSON')
    _require(isinstance(paths_tbl, dict), 'missing paths table in rustdoc JSON')
    if require_paths:
        _require(bool(paths_tbl), 'empty paths table in rustdoc JSON')

    type_public_path: dict[str, str] = {}
    type_defining_path: dict[str, str] = {}
    pub_items: dict[str, str] = {}
    pub_const_or_static_ids: list[tuple[str, dict]] = []
    pub_fn_sigs: list[tuple[str, dict]] = []
    visited_mods: set[tuple[str, str]] = set()

    def _validate_idx_item(key: str, item: object, where: str, *, kind_label: str = 'item') -> dict:
        _require(isinstance(item, dict), f'dangling rustdoc {kind_label} id `{key}` in `{where}`')
        _require(type(item.get('crate_id')) is int, f'malformed crate_id on index item `{key}` in `{where}`')
        if 'id' in item:
            _require(str(item['id']) == key, f'mismatched rustdoc item id `{item["id"]!r}` at index key `{key}` in `{where}`')
        return item

    def _validate_paths_entry(key: str, where: str) -> dict | None:
        pe = paths_tbl.get(key)
        if pe is not None:
            _require(isinstance(pe, dict), f'malformed rustdoc paths entry `{key}` in `{where}`')
            _require(type(pe.get('crate_id')) is int, f'malformed crate_id on paths entry `{key}` in `{where}`')
        return pe

    def walk_target(tid: object, prefix: str, alias: str) -> None:
        key = str(tid)
        full = f'{prefix}::{alias}' if prefix else alias
        c = idx.get(key)
        if not isinstance(c, dict):
            pe = _validate_paths_entry(key, full)
            _require(isinstance(pe, dict), f'unresolved rustdoc re-export `{full}` (id={key})')
            cid = pe.get('crate_id')
            _require(
                type(cid) is int and cid > 0,
                f'local or malformed crate_id={cid!r} item `{full}` missing from rustdoc index',
            )
            pkind = pe.get('kind')
            ext_segs = pe.get('path', [])
            ext_path = '::'.join(ext_segs) if isinstance(ext_segs, list) else str(ext_segs)
            if pkind == 'constant' and full == 'BUILD_VERSION' and ext_segs == ['blake3_servil_version', 'BUILD_VERSION']:
                return
            if pkind == 'function':
                _record_pub_item(pub_items, f'fn:{full}', ext_path)
                return
            raise RuntimeError(f'check_public_coverage: unsupported external re-export `{full}` -> `{ext_path}` (kind={pkind!r})')
        _validate_idx_item(key, c, full)
        _require(
            c.get('crate_id') == 0,
            f'unexpected non-local crate_id={c.get("crate_id")!r} on indexed item `{full}`',
        )
        _validate_paths_entry(key, full)
        ci = c.get('inner', {})
        if 'function' in ci:
            _require(
                ci['function'].get('has_body') is True,
                f'public free function `{full}` missing body (`has_body={ci["function"].get("has_body")!r}`)',
            )
            _record_pub_item(
                pub_items,
                f'fn:{full}',
                _rustdoc_defining_path(data, tid, f'crate::{full}', require_in_paths=require_paths),
            )
            pub_fn_sigs.append((f'fn:{full}', ci['function']))
        elif 'struct' in ci or 'enum' in ci or 'union' in ci or 'trait' in ci:
            _require(
                not _is_doc_hidden(c.get('attrs', [])),
                f'unexpected #[doc(hidden)] public type/trait `{full}`',
            )
            if key in type_public_path and type_public_path[key] != full:
                raise RuntimeError(
                    f'check_public_coverage: duplicate public export path for type `{type_public_path[key]}` and `{full}`'
                )
            type_public_path[key] = full
            type_defining_path[key] = _rustdoc_defining_path(data, tid, f'crate::{full}', require_in_paths=require_paths)
        elif 'type_alias' in ci:
            raise RuntimeError(f'check_public_coverage: unmapped public type alias `{full}`')
        elif 'module' in ci:
            if full == '__private':
                _require(_is_doc_hidden(c.get('attrs', [])), 'pub mod __private must be #[doc(hidden)]')
                return
            _require(not _is_doc_hidden(c.get('attrs', [])), f'unexpected #[doc(hidden)] public module `{full}`')
            walk_mod(tid, full)
        elif 'constant' in ci or 'static' in ci:
            pub_const_or_static_ids.append((full, ci.get('constant') or ci.get('static') or {}))
            return
        else:
            raise RuntimeError(
                f'check_public_coverage: unsupported public rustdoc item `{full}` (kinds={sorted(ci.keys())})'
            )

    def walk_mod(mod_id: object, prefix: str) -> None:
        mk = (str(mod_id), prefix)
        if mk in visited_mods:
            return
        visited_mods.add(mk)
        item = _validate_idx_item(str(mod_id), idx.get(str(mod_id)), prefix or 'crate')
        _require('module' in item.get('inner', {}), f'malformed module {mod_id!r}')
        for cid in item['inner']['module'].get('items', []):
            c = _validate_idx_item(str(cid), idx.get(str(cid)), prefix or 'crate', kind_label='module child')
            ci = c.get('inner', {})
            cname = c.get('name') or ''
            if 'use' in ci:
                _require(
                    not _is_doc_hidden(c.get('attrs', [])),
                    f'unexpected #[doc(hidden)] `pub use` in `{prefix}`',
                )
                u = ci['use']
                _require(not u.get('is_glob'), f'glob re-export in `{prefix or "crate"}` is forbidden: {u!r}')
                _require(u.get('id') is not None, f'unresolved `pub use` in `{prefix}`: {u!r}')
                walk_target(u['id'], prefix, u.get('name') or cname)
            else:
                walk_target(cid, prefix, cname)

    walk_mod(root_id, '')

    seen_impl_ids: set[str] = set()
    trait_item_ids: set[str] = set()

    def check_generic_bounds(bounds: object, where: str, *, _probe: bool = False) -> None:
        if not isinstance(bounds, list):
            return
        for b in bounds:
            _require(isinstance(b, dict), f'malformed generic bound {b!r} in {where}')
            if 'trait_bound' in b:
                tb = b['trait_bound']
                if isinstance(tb, dict):
                    if isinstance(tb.get('trait'), dict):
                        assert_no_unnameable_local_type({'resolved_path': tb['trait']}, where, _probe=_probe)
                    check_generic_params(tb.get('generic_params'), where, _probe=_probe)
            elif 'outlives' in b or 'use' in b:
                continue
            else:
                raise RuntimeError(f'check_public_coverage: unsupported rustdoc generic bound {b!r} in {where}')

    def check_generic_params(params: object, where: str, *, _probe: bool = False) -> None:
        if not isinstance(params, list):
            return
        for p in params:
            if not isinstance(p, dict):
                continue
            kind = p.get('kind') or {}
            if isinstance(kind, dict):
                if 'type' in kind and isinstance(kind['type'], dict):
                    check_generic_bounds(kind['type'].get('bounds'), where, _probe=_probe)
                    assert_no_unnameable_local_type(kind['type'].get('default'), where, _probe=_probe)
                elif 'const' in kind and isinstance(kind['const'], dict):
                    assert_no_unnameable_local_type(kind['const'].get('type'), where, _probe=_probe)

    def check_generics(gen: object, where: str) -> None:
        if not isinstance(gen, dict):
            return
        check_generic_params(gen.get('params'), where)
        for wp in gen.get('where_predicates') or []:
            if not isinstance(wp, dict):
                continue
            if 'bound_predicate' in wp and isinstance(wp['bound_predicate'], dict):
                bp = wp['bound_predicate']
                assert_no_unnameable_local_type(bp.get('type'), where)
                check_generic_bounds(bp.get('bounds'), where)
                check_generic_params(bp.get('generic_params'), where)
            elif 'eq_predicate' in wp and isinstance(wp['eq_predicate'], dict):
                ep = wp['eq_predicate']
                assert_no_unnameable_local_type(ep.get('lhs'), where)
                rhs = ep.get('rhs')
                if isinstance(rhs, dict) and 'type' in rhs:
                    assert_no_unnameable_local_type(rhs['type'], where)
                elif isinstance(rhs, dict):
                    assert_no_unnameable_local_type(rhs, where)

    def check_generic_args(args: object, where: str, *, _probe: bool = False) -> None:
        if args is None:
            return
        _require(isinstance(args, dict), f'malformed generic args {args!r} in {where}')
        if 'angle_bracketed' in args:
            ab = args['angle_bracketed'] or {}
            for a in ab.get('args', []):
                if isinstance(a, dict) and 'type' in a:
                    assert_no_unnameable_local_type(a['type'], where, _probe=_probe)
            for cns in ab.get('constraints', []):
                _require(isinstance(cns, dict), f'malformed assoc constraint {cns!r} in {where}')
                check_generic_args(cns.get('args'), where, _probe=_probe)
                binding = cns.get('binding')
                if isinstance(binding, dict):
                    if 'equality' in binding:
                        eq = binding['equality']
                        if isinstance(eq, dict) and 'type' in eq:
                            assert_no_unnameable_local_type(eq['type'], where, _probe=_probe)
                        elif isinstance(eq, dict) and 'constant' in eq:
                            continue
                        else:
                            raise RuntimeError(f'check_public_coverage: unsupported constraint equality {binding!r} in {where}')
                    elif 'constraint' in binding:
                        check_generic_bounds(binding['constraint'], where, _probe=_probe)
                    else:
                        raise RuntimeError(f'check_public_coverage: unsupported constraint binding {binding!r} in {where}')
        elif 'parenthesized' in args:
            par = args['parenthesized'] or {}
            for inp in par.get('inputs', []):
                assert_no_unnameable_local_type(inp, where, _probe=_probe)
            assert_no_unnameable_local_type(par.get('output'), where, _probe=_probe)
        elif 'return_type_notation' in args:
            return
        else:
            raise RuntimeError(f'check_public_coverage: unsupported rustdoc generic args {args!r} in {where}')

    def assert_no_unnameable_local_type(ty: object, where: str, *, _probe: bool = False) -> None:
        """Exhaustively walk every rustdoc JSON `Type` variant, failing closed on any
        unexported `crate_id == 0` type or unclassified JSON `Type` encoding."""
        if ty is None:
            return
        _require(isinstance(ty, dict) and len(ty) == 1, f'malformed rustdoc Type {ty!r} in {where}')
        tag, val = next(iter(ty.items()))
        if tag == 'resolved_path':
            rtid = str(val.get('id'))
            it = idx.get(rtid)
            pe = _validate_paths_entry(rtid, where)
            if isinstance(it, dict):
                _validate_idx_item(rtid, it, where)
            if rtid not in type_public_path:
                _require(
                    isinstance(it, dict) or isinstance(pe, dict),
                    f'dangling rustdoc type id `{rtid}` reachable via `{where}`',
                )
                is_local = (
                    (isinstance(it, dict) and it.get('crate_id') == 0)
                    or (isinstance(pe, dict) and pe.get('crate_id') == 0)
                )
                if is_local:
                    lpath = _rustdoc_defining_path(data, rtid, val.get('path', rtid))
                    if _probe:
                        raise _UnnameableLocalType(lpath)
                    raise RuntimeError(
                        f'check_public_coverage: unnameable local type `{lpath}` reachable via `{where}`'
                    )
            check_generic_args(val.get('args'), where, _probe=_probe)
        elif tag == 'impl_trait':
            check_generic_bounds(val, where, _probe=_probe)
        elif tag == 'dyn_trait':
            _require(isinstance(val, dict), f'malformed dyn_trait {val!r} in {where}')
            for pt in val.get('traits', []):
                if isinstance(pt, dict):
                    if isinstance(pt.get('trait'), dict):
                        assert_no_unnameable_local_type({'resolved_path': pt['trait']}, where, _probe=_probe)
                    check_generic_params(pt.get('generic_params'), where, _probe=_probe)
        elif tag == 'slice':
            assert_no_unnameable_local_type(val, where, _probe=_probe)
        elif tag in ('array', 'borrowed_ref', 'raw_pointer', 'pat'):
            _require(isinstance(val, dict), f'malformed {tag} {val!r} in {where}')
            assert_no_unnameable_local_type(val.get('type'), where, _probe=_probe)
        elif tag == 'tuple':
            _require(isinstance(val, list), f'malformed tuple {val!r} in {where}')
            for elem in val:
                assert_no_unnameable_local_type(elem, where, _probe=_probe)
        elif tag == 'qualified_path':
            _require(isinstance(val, dict), f'malformed qualified_path {val!r} in {where}')
            assert_no_unnameable_local_type(val.get('self_type'), where, _probe=_probe)
            if isinstance(val.get('trait'), dict):
                assert_no_unnameable_local_type({'resolved_path': val['trait']}, where, _probe=_probe)
            check_generic_args(val.get('args'), where, _probe=_probe)
        elif tag == 'function_pointer':
            _require(isinstance(val, dict), f'malformed function_pointer {val!r} in {where}')
            sig = val.get('sig')
            _require(isinstance(sig, dict), f'missing/malformed function_pointer sig {sig!r} in {where}')
            for _, pt in sig.get('inputs', []):
                assert_no_unnameable_local_type(pt, where, _probe=_probe)
            assert_no_unnameable_local_type(sig.get('output'), where, _probe=_probe)
            check_generic_params(val.get('generic_params'), where, _probe=_probe)
        elif tag in ('primitive', 'generic', 'infer'):
            return
        else:
            raise RuntimeError(f'check_public_coverage: unsupported rustdoc Type `{tag}` reachable via `{where}`')

    def check_fn_sig(label: str, fbody: dict) -> None:
        sig = fbody.get('sig')
        _require(isinstance(sig, dict), f'missing/malformed rustdoc fn sig on `{label}`')
        for _, pt in sig.get('inputs', []):
            assert_no_unnameable_local_type(pt, label)
        assert_no_unnameable_local_type(sig.get('output'), label)
        check_generics(fbody.get('generics'), label)

    def check_impl_reachability(label: str, im: dict) -> None:
        check_generics(im.get('generics'), label)
        assert_no_unnameable_local_type(im.get('for'), label)
        if isinstance(im.get('trait'), dict):
            assert_no_unnameable_local_type({'resolved_path': im['trait']}, label)
        for mid in im.get('items', []):
            m = idx.get(str(mid))
            _require(isinstance(m, dict), f'dangling rustdoc impl item id `{mid}` on `{label}`')
            mi = m.get('inner', {})
            mname = m.get('name') or ''
            if 'function' in mi:
                check_fn_sig(f'{label}::{mname}', mi['function'])
            elif 'assoc_const' in mi:
                assert_no_unnameable_local_type(mi['assoc_const'].get('type'), f'assoc_const:{label}::{mname}')
            elif 'assoc_type' in mi:
                at = mi['assoc_type']
                assert_no_unnameable_local_type(at.get('type'), f'assoc_type:{label}::{mname}')
                check_generic_bounds(at.get('bounds'), f'assoc_type:{label}::{mname}')
                check_generics(at.get('generics'), f'assoc_type:{label}::{mname}')

    def record_trait_impl(impl_id: object, tr_ref: dict | None, fallback_tr_path: str, tr_def: str, im: dict) -> None:
        ik = str(impl_id)
        if ik in seen_impl_ids:
            return
        seen_impl_ids.add(ik)
        _require(isinstance(tr_ref, dict), f'missing trait reference on impl `{impl_id}` ({fallback_tr_path})')
        tr_fmt = _fmt_rustdoc_type({'resolved_path': tr_ref}, type_public_path)
        for_s = _fmt_rustdoc_type(im['for'], type_public_path)
        check_impl_reachability(f'impl {tr_fmt} for {for_s}', im)
        overridden: set[str] = set()
        recorded = 0
        for mid in im.get('items', []):
            mk = str(mid)
            _require(mk not in trait_item_ids, f'rustdoc trait impl `{impl_id}` reuses trait declaration id `{mid}`')
            m = _validate_idx_item(mk, idx.get(mk), f'{tr_fmt} for {for_s}')
            if 'function' in m.get('inner', {}):
                fbody = m['inner']['function']
                _require(
                    fbody.get('has_body') is True,
                    f'rustdoc trait impl method `{tr_fmt}::{m.get("name")} for {for_s}` must have `has_body: true`',
                )
                overridden.add(m['name'])
                item_key = f'trait_impl:{tr_fmt}::{m["name"]} for {for_s}'
                _record_pub_item(pub_items, item_key, f'{{impl {tr_def} for _}}')
                if impl_scopes_out is not None:
                    mod_p = _span_mod_path(idx.get(ik, {}))
                    if mod_p:
                        impl_scopes_out.setdefault(item_key, set()).add(mod_p)
                recorded += 1
        for pm in im.get('provided_trait_methods', []):
            if pm in overridden or (tr_fmt == 'throughput::Prepared' and pm == 'part'):
                continue
            raise RuntimeError(
                f'check_public_coverage: concrete crate-trait impl `impl {tr_fmt} for {for_s}` '
                f'relies on unreviewed default/provided method `{pm}` without explicit override'
            )
        _require(
            recorded > 0,
            f'concrete crate-trait impl `impl {tr_fmt} for {for_s}` declares no recorded method items',
        )

    for full_c, cbody in pub_const_or_static_ids:
        assert_no_unnameable_local_type(cbody.get('type'), f'const/static:{full_c}')

    for label, fbody in pub_fn_sigs:
        check_fn_sig(label, fbody)

    # Walk traits BEFORE structs/enums/unions so trait method requirements (`has_body`)
    # are verified before concrete impls are recorded.
    sorted_types = sorted(
        type_public_path.items(),
        key=lambda kv: (0 if 'trait' in idx[kv[0]].get('inner', {}) else 1, kv[1]),
    )
    for tid, tpath in sorted_types:
        t = idx[tid]
        ti = t.get('inner', {})
        tdef = type_defining_path[tid]
        if 'trait' in ti:
            tr = ti['trait']
            check_generics(tr.get('generics'), f'trait:{tpath}')
            check_generic_bounds(tr.get('bounds'), f'trait:{tpath}')
            for iid in tr.get('items', []):
                trait_item_ids.add(str(iid))
                it = _validate_idx_item(str(iid), idx.get(str(iid)), f'trait:{tpath}')
                iti = it.get('inner', {})
                if 'function' in iti:
                    fname = it['name']
                    fbody = iti['function']
                    hb = fbody.get('has_body')
                    if tpath == 'throughput::Prepared':
                        _require(type(hb) is bool, f'missing boolean `has_body` on `{tpath}::{fname}`')
                        if fname == 'as_batch':
                            _require(hb is False, 'throughput::Prepared::as_batch must remain a required trait method without a default body')
                        elif fname == 'part':
                            _require(hb is True, 'throughput::Prepared::part must remain a provided default trait method')
                    _record_pub_item(pub_items, f'trait_method:{tpath}::{fname}', f'{tdef}::{fname}')
                    check_fn_sig(f'trait_method:{tpath}::{fname}', fbody)
                elif 'assoc_const' in iti:
                    assert_no_unnameable_local_type(iti['assoc_const'].get('type'), f'assoc_const:{tpath}::{it["name"]}')
                elif 'assoc_type' in iti:
                    at = iti['assoc_type']
                    assert_no_unnameable_local_type(at.get('type'), f'assoc_type:{tpath}::{it["name"]}')
                    check_generic_bounds(at.get('bounds'), f'assoc_type:{tpath}::{it["name"]}')
                    check_generics(at.get('generics'), f'assoc_type:{tpath}::{it["name"]}')
            for impl_id in tr.get('implementations', []):
                imp = _validate_idx_item(str(impl_id), idx.get(str(impl_id)), f'trait:{tpath}')
                _require('impl' in imp.get('inner', {}), f'dangling rustdoc trait impl id `{impl_id}` on `{tpath}`')
                im = imp['inner']['impl']
                record_trait_impl(impl_id, im.get('trait'), tpath, tdef, im)
        else:
            body = ti.get('struct') or ti.get('enum') or ti.get('union') or {}
            check_generics(body.get('generics'), f'type:{tpath}')
            field_ids: list = []
            if 'union' in ti:
                field_ids.extend(body.get('fields', []))
            else:
                kind_body = body.get('kind') or {}
                if isinstance(kind_body, dict):
                    if 'plain' in kind_body and isinstance(kind_body['plain'], dict):
                        field_ids.extend(kind_body['plain'].get('fields', []))
                    elif 'tuple' in kind_body and isinstance(kind_body['tuple'], list):
                        field_ids.extend([fid for fid in kind_body['tuple'] if fid is not None])
            for fid in field_ids:
                fitem = idx.get(str(fid))
                _require(
                    isinstance(fitem, dict) and 'struct_field' in fitem.get('inner', {}),
                    f'dangling rustdoc field id `{fid}` on `{tpath}`',
                )
                assert_no_unnameable_local_type(fitem['inner']['struct_field'], f'field:{tpath}::{fitem.get("name")}')
            for vid in body.get('variants', []):
                vitem = idx.get(str(vid))
                _require(
                    isinstance(vitem, dict) and 'variant' in vitem.get('inner', {}),
                    f'dangling rustdoc variant id `{vid}` on `{tpath}`',
                )
                vk = vitem['inner']['variant'].get('kind') or {}
                vfields = []
                if isinstance(vk, dict):
                    if 'tuple' in vk and isinstance(vk['tuple'], list):
                        vfields.extend([fid for fid in vk['tuple'] if fid is not None])
                    elif 'struct' in vk and isinstance(vk['struct'], dict):
                        vfields.extend(vk['struct'].get('fields', []))
                for fid in vfields:
                    fitem = idx.get(str(fid))
                    _require(
                        isinstance(fitem, dict) and 'struct_field' in fitem.get('inner', {}),
                        f'dangling rustdoc variant field id `{fid}` on `{tpath}::{vitem.get("name")}`',
                    )
                    assert_no_unnameable_local_type(fitem['inner']['struct_field'], f'variant_field:{tpath}::{vitem.get("name")}')
            for impl_id in body.get('impls', []):
                imp = _validate_idx_item(str(impl_id), idx.get(str(impl_id)), f'type:{tpath}', kind_label='impl')
                _require('impl' in imp.get('inner', {}), f'dangling rustdoc impl id `{impl_id}` on `{tpath}`')
                im = imp['inner']['impl']
                if im.get('trait') is None:
                    ik = str(impl_id)
                    if ik in seen_impl_ids:
                        continue
                    seen_impl_ids.add(ik)
                    check_impl_reachability(f'impl {tpath}', im)
                    for mid in im.get('items', []):
                        mk = str(mid)
                        _require(mk not in trait_item_ids, f'rustdoc inherent impl `{impl_id}` reuses trait declaration id `{mid}`')
                        m = _validate_idx_item(mk, idx.get(mk), f'impl {tpath}')
                        mi = m.get('inner', {})
                        if 'function' in mi:
                            _require(
                                mi['function'].get('has_body') is True,
                                f'rustdoc inherent method `{tpath}::{m.get("name")}` must have `has_body: true`',
                            )
                            item_key = f'method:{tpath}::{m["name"]}'
                            _record_pub_item(pub_items, item_key, f'{tdef}::{m["name"]}')
                            if impl_scopes_out is not None:
                                mod_p = _span_mod_path(imp)
                                if mod_p:
                                    impl_scopes_out.setdefault(item_key, set()).add(mod_p)
                else:
                    tr_ref = im['trait']
                    _require(isinstance(tr_ref, dict), f'missing trait reference on impl `{impl_id}` for `{tpath}`')
                    tr_id_key = str(tr_ref.get('id'))
                    tr_item = idx.get(tr_id_key)
                    if isinstance(tr_item, dict):
                        _validate_idx_item(tr_id_key, tr_item, f'impl for {tpath}')
                    if isinstance(tr_item, dict) and tr_item.get('crate_id') == 0:
                        tr_path = type_public_path.get(tr_id_key, tr_ref['path'])
                        tr_def = type_defining_path.get(tr_id_key, f'crate::{tr_path}')
                        record_trait_impl(impl_id, tr_ref, tr_path, tr_def, im)
                    else:
                        check_impl_reachability(f'impl {tr_ref.get("path")} for {tpath}', im)

    # Also audit any remaining `crate_id == 0` trait impls in `idx` whose `for` type is
    # publicly nameable (e.g. `impl TryFrom<crate::Hash> for u32 { type Error = Private; }`
    # or a crate-trait impl on a foreign/primitive type).
    def _type_is_publicly_nameable(ty: object) -> bool:
        try:
            assert_no_unnameable_local_type(ty, 'probe', _probe=True)
            return True
        except _UnnameableLocalType:
            return False

    for ik, imp in sorted(idx.items()):
        if ik in seen_impl_ids or not isinstance(imp, dict) or imp.get('crate_id') != 0:
            continue
        im = imp.get('inner', {}).get('impl')
        if not isinstance(im, dict) or im.get('is_synthetic') or im.get('blanket_impl') is not None:
            continue
        tr_ref = im.get('trait')
        if tr_ref is None:
            continue
        if not _type_is_publicly_nameable(im.get('for')):
            continue
        tr_id_key = str(tr_ref.get('id'))
        tr_item = idx.get(tr_id_key)
        if isinstance(tr_item, dict) and tr_item.get('crate_id') == 0 and tr_id_key in type_public_path:
            record_trait_impl(ik, tr_ref, type_public_path[tr_id_key], type_defining_path[tr_id_key], im)
        elif not (isinstance(tr_item, dict) and tr_item.get('crate_id') == 0):
            for_s = _fmt_rustdoc_type(im.get('for'), type_public_path)
            check_impl_reachability(f'impl {tr_ref.get("path")} for {for_s}', im)
    return pub_items


def _scan_type_item_end(masked: str, start: int) -> int | None:
    """Given the index of `type` at an item start, return the inclusive index of its
    terminating `;` at balanced brace/paren/bracket/angle depth 0, or None."""
    n = len(masked)
    p = start + 4
    bdepth = 0
    adepth = 0
    while p < n:
        ch = masked[p]
        if ch == '-' and p + 1 < n and masked[p + 1] == '>':
            p += 2
            continue
        if ch in '{([':
            bdepth += 1
        elif ch in '})]':
            if bdepth == 0:
                return None
            bdepth -= 1
        elif bdepth == 0 and ch == '<':
            adepth += 1
        elif bdepth == 0 and ch == '>' and adepth > 0:
            adepth -= 1
        elif bdepth == 0 and adepth == 0 and ch == ';':
            return p
        p += 1
    return None


def _assert_expanded_no_dyn_impl(expanded_src: str, *, profile: str) -> None:
    """Scan compiler-expanded Rust source (`rustc -Z unpretty=expanded`) for ANY
    `dyn` token inside an `impl` header or ANY `type ...;` item (generic parameters,
    defaults, bounds, `where` clauses, RHS, and associated types included), closing
    rustdoc JSON's omission of inherent `impl dyn Trait` blocks even behind macros,
    `include!`, nested generics, defaulted alias parameters, or `#[cfg(not(debug_assertions))]`."""
    masked = mask_rust_code(expanded_src)
    for m in re.finditer(r'\bimpl\b', masked):
        if _is_item_start_before(masked, m.start()):
            parsed = _parse_impl_header(masked, m.start())
            _require(
                parsed is not None,
                f'compiler-expanded `{profile}` source contains unparseable `impl` header near `{masked[m.start():m.start() + 80].strip()}`',
            )
            head, brace = parsed[0], parsed[3]
            full_hdr = masked[m.start():brace]
            _require(
                not re.search(r'\bdyn\b', full_hdr),
                f'compiler-expanded `{profile}` source contains unsupported trait-object `impl {head}`',
            )
    for m in re.finditer(r'\btype\b', masked):
        if _is_item_start_before(masked, m.start()):
            end_semi = _scan_type_item_end(masked, m.start())
            _require(
                end_semi is not None,
                f'compiler-expanded `{profile}` source contains unparseable `type` item near `{masked[m.start():m.start() + 80].strip()}`',
            )
            decl = masked[m.start():end_semi + 1]
            _require(
                not re.search(r'\bdyn\b', decl),
                f'compiler-expanded `{profile}` source contains unsupported trait-object type item `{" ".join(decl.split())}`',
            )


_ALLOWED_ASM_INCLUDE_LINE_RE = re.compile(
    r'^core::arch::global_asm!\(include_str!\(concat!\(env!\("OUT_DIR"\),\s*"/[A-Za-z0-9_.-]+\.s"\)\),\s*options\(raw\)\);\s*$'
)


def _verify_generated_asm_includes(target_dir: Path, target: str) -> None:
    """Verify every generated `OUT_DIR/asm_includes.rs` under `target_dir / target`
    emits ONLY `core::arch::global_asm!(include_str!(...))` statements (zero Rust items)."""
    found = sorted((target_dir / target).rglob('asm_includes.rs'))
    _require(bool(found), f'missing generated OUT_DIR/asm_includes.rs for target `{target}`')
    for path in found:
        for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            _require(
                _ALLOWED_ASM_INCLUDE_LINE_RE.match(line) is not None,
                f'unexpected non-global_asm line in generated `{path.name}` ({target}:{lineno}): {line!r}',
            )


def _prepare_expanded_for_rustdoc(expanded_raw: str) -> str:
    """Wrap compiler-expanded `rustc -Z unpretty=expanded` output with the minimal
    nightly feature gates and inline-asm macro stubs needed by standalone `rustdoc`."""
    lines = expanded_raw.splitlines(keepends=True)
    idx = 0
    while idx < len(lines) and (lines[idx].lstrip().startswith(('#![', '//!')) or not lines[idx].strip()):
        idx += 1
    header = (
        '#![feature(forced_keywords, internal_syntax, rustc_attrs, coverage_attribute, '
        'stmt_expr_attributes, core_intrinsics, fmt_internals)]\n'
    )
    macros = (
        'macro_rules! asm { ($($t:tt)*) => { () }; }\n'
        'macro_rules! global_asm { ($($t:tt)*) => {}; }\n'
    )
    return header + ''.join(lines[:idx]) + macros + ''.join(lines[idx:])


def run_rustdoc_json_profiles(
    repo_root: Path,
    *,
    toolchain: str | None = None,
    cargo_home: Path | None = None,
    targets: tuple[str, ...] | None = None,
) -> dict[str, dict]:
    """Generate compiler-authoritative rustdoc JSON (with `--document-hidden-items`)
    for BOTH `dev` (default `cargo rustdoc`) and `release` (`cargo rustc --release
    -C panic=abort -Z unpretty=expanded` fed into `rustdoc`) across EVERY target in
    `run.RUST_TARGETS` (`aarch64-apple-darwin`, `x86_64-unknown-linux-gnu`), verify
    generated `OUT_DIR/asm_includes.rs` contains only `global_asm!`, and verify zero
    `dyn` trait-object `impl`/`type` items in every expanded AST — 100% offline."""
    with tempfile.TemporaryDirectory(prefix='blake3-rustdoc-cov-') as td:
        stage = Path(td) / 'src'
        stage.mkdir()
        for rel in ('Cargo.toml', 'build.rs', 'build', 'src', 'c', 'version', 'README.md'):
            src_p = repo_root / rel
            dst_p = stage / rel
            if src_p.is_dir():
                shutil.copytree(src_p, dst_p)
            elif src_p.is_file():
                shutil.copy2(src_p, dst_p)
        cargo_toml = (stage / 'Cargo.toml').read_text(encoding='utf-8')
        cargo_toml = re.sub(r'\[(?:workspace|dev-dependencies|target\.[^\]]*\.dev-dependencies)\][\s\S]*?(?=\n\[|\Z)', '', cargo_toml)
        (stage / 'Cargo.toml').write_text(cargo_toml, encoding='utf-8')
        target_dir = Path(td) / 'target'
        api_run = import_module('run')
        tc = toolchain or api_run.RUST_TOOLCHAIN
        target_list = tuple(targets) if targets is not None else tuple(api_run.RUST_TARGETS)
        _require(bool(target_list), 'empty target list for run_rustdoc_json_profiles')
        env = {
            k: v for k, v in os.environ.items()
            if not (
                k.startswith(('CARGO_', 'RUSTC', 'RUSTDOC'))
                or k in ('RUSTFLAGS', 'RUSTDOCFLAGS')
            )
        }
        env['CARGO_NET_OFFLINE'] = 'true'
        if cargo_home is not None:
            env['CARGO_HOME'] = str(cargo_home)
        else:
            cached_home = Path.home() / '.cache' / 'blake3-servil-api-verify' / 'cargo-home'
            if cached_home.is_dir():
                env['CARGO_HOME'] = str(cached_home)
            elif 'CARGO_HOME' in os.environ:
                env['CARGO_HOME'] = os.environ['CARGO_HOME']
        rd_bin = subprocess.run(
            ['rustup', 'which', '--toolchain', tc, 'rustdoc'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
        ).stdout.strip()

        results: dict[str, dict] = {}
        for target in target_list:
            dev_cmd = [
                'cargo', f'+{tc}', 'rustdoc', '-p', 'blake3-servil-core', '--lib',
                '--offline', '--target', target, '--target-dir', str(target_dir),
                '--', '-Z', 'unstable-options', '--output-format', 'json', '--document-hidden-items',
            ]
            res = subprocess.run(dev_cmd, cwd=stage, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if res.returncode != 0:
                raise RuntimeError(f'check_public_coverage: cargo rustdoc JSON ({target}/dev) failed (rc={res.returncode}):\n{res.stdout[-2000:]}')
            dev_json_path = target_dir / target / 'doc' / 'blake3_servil_core.json'
            _require(dev_json_path.is_file(), f'rustdoc JSON not produced at {dev_json_path}')
            results[f'{target}/dev'] = json.loads(dev_json_path.read_text(encoding='utf-8'))

            dev_exp = subprocess.run(
                ['cargo', f'+{tc}', 'rustc', '-p', 'blake3-servil-core', '--lib', '--offline',
                 '--target', target, '--target-dir', str(target_dir), '--', '-Z', 'unpretty=expanded'],
                cwd=stage, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            if dev_exp.returncode != 0:
                raise RuntimeError(f'check_public_coverage: dev unpretty=expanded ({target}) failed (rc={dev_exp.returncode}):\n{dev_exp.stderr[-2000:]}')
            _assert_expanded_no_dyn_impl(dev_exp.stdout, profile=f'{target}/dev-expanded')

            # Feed non-doc `dev` expanded output through rustdoc JSON so items gated on
            # `#[cfg(all(not(doc), debug_assertions))]` are visible to the gate too.
            dev_meta = subprocess.run(
                ['cargo', f'+{tc}', 'rustc', '-p', 'blake3-servil-core', '--lib', '--offline',
                 '--target', target, '--target-dir', str(target_dir), '--', '--emit=metadata'],
                cwd=stage, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            if dev_meta.returncode != 0:
                raise RuntimeError(f'check_public_coverage: dev metadata build ({target}) failed (rc={dev_meta.returncode}):\n{dev_meta.stdout[-2000:]}')
            dev_exp_rs = Path(td) / f'expanded_dev_{target}.rs'
            dev_exp_rs.write_text(_prepare_expanded_for_rustdoc(dev_exp.stdout), encoding='utf-8')
            dev_ver_rmetas = sorted((target_dir / target / 'debug').rglob('libblake3_servil_version-*.rmeta'))
            _require(bool(dev_ver_rmetas), f'missing compiled dev rmeta for blake3_servil_version ({target})')
            dev_ver_rmeta = dev_ver_rmetas[0]
            rd_dev_out = Path(td) / f'rd_dev_expanded_{target}'
            rd_dev_res = subprocess.run(
                [
                    rd_bin, '--crate-name', 'blake3_servil_core', '--crate-type', 'lib', '--edition', '2024',
                    '--target', target,
                    '-Z', 'unstable-options', '--output-format', 'json', '--document-hidden-items',
                    '--extern', f'blake3_servil_version={dev_ver_rmeta}',
                    '-L', f'dependency={dev_ver_rmeta.parent}',
                    '-o', str(rd_dev_out), str(dev_exp_rs),
                ],
                cwd=stage, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            if rd_dev_res.returncode != 0:
                raise RuntimeError(f'check_public_coverage: dev-expanded rustdoc JSON ({target}) failed (rc={rd_dev_res.returncode}):\n{rd_dev_res.stdout[-2000:]}')
            dev_exp_json_path = rd_dev_out / 'blake3_servil_core.json'
            _require(dev_exp_json_path.is_file(), f'dev-expanded rustdoc JSON not produced at {dev_exp_json_path}')
            results[f'{target}/dev-expanded'] = json.loads(dev_exp_json_path.read_text(encoding='utf-8'))

            rel_meta = subprocess.run(
                ['cargo', f'+{tc}', 'rustc', '-p', 'blake3-servil-core', '--lib', '--offline', '--release',
                 '--target', target, '--target-dir', str(target_dir), '--', '-C', 'panic=abort', '--emit=metadata'],
                cwd=stage, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            if rel_meta.returncode != 0:
                raise RuntimeError(f'check_public_coverage: release metadata build ({target}) failed (rc={rel_meta.returncode}):\n{rel_meta.stdout[-2000:]}')
            rel_exp = subprocess.run(
                ['cargo', f'+{tc}', 'rustc', '-p', 'blake3-servil-core', '--lib', '--offline', '--release',
                 '--target', target, '--target-dir', str(target_dir), '--', '-C', 'panic=abort', '-Z', 'unpretty=expanded'],
                cwd=stage, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            if rel_exp.returncode != 0:
                raise RuntimeError(f'check_public_coverage: release unpretty=expanded ({target}) failed (rc={rel_exp.returncode}):\n{rel_exp.stderr[-2000:]}')
            _assert_expanded_no_dyn_impl(rel_exp.stdout, profile=f'{target}/release')
            _verify_generated_asm_includes(target_dir, target)

            exp_rs = Path(td) / f'expanded_release_{target}.rs'
            exp_rs.write_text(_prepare_expanded_for_rustdoc(rel_exp.stdout), encoding='utf-8')
            ver_rmetas = sorted((target_dir / target / 'release').rglob('libblake3_servil_version-*.rmeta'))
            _require(bool(ver_rmetas), f'missing compiled release rmeta for blake3_servil_version ({target})')
            ver_rmeta = ver_rmetas[0]
            rd_out = Path(td) / f'rd_release_{target}'
            rd_res = subprocess.run(
                [
                    rd_bin, '--crate-name', 'blake3_servil_core', '--crate-type', 'lib', '--edition', '2024',
                    '--target', target,
                    '-Z', 'unstable-options', '--output-format', 'json', '--document-hidden-items',
                    '--extern', f'blake3_servil_version={ver_rmeta}',
                    '-L', f'dependency={ver_rmeta.parent}',
                    '-o', str(rd_out), str(exp_rs),
                ],
                cwd=stage, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            if rd_res.returncode != 0:
                raise RuntimeError(f'check_public_coverage: release rustdoc JSON ({target}) failed (rc={rd_res.returncode}):\n{rd_res.stdout[-2000:]}')
            rel_json_path = rd_out / 'blake3_servil_core.json'
            _require(rel_json_path.is_file(), f'release rustdoc JSON not produced at {rel_json_path}')
            results[f'{target}/release'] = json.loads(rel_json_path.read_text(encoding='utf-8'))
        return results


# --- Minimal Rust-syntax helpers (used only on `rustc -Z unpretty=expanded` and Charon paths) ---

_NON_ASCII_RUST_WS_RE = re.compile(r'[\u0085\u200e\u200f\u2028\u2029\ufeff\u202a-\u202e\u2066-\u2069]')

def _reject_bom_or_shebang(text: str) -> None:
    """Reject UTF-8 BOM, Rust shebang lines (`#!...` other than `#![...]`), and
    non-ASCII Rust Pattern_White_Space / Unicode bidi/format characters (such as
    U+200E LEFT-TO-RIGHT MARK) that `rustc` treats as whitespace/invisible."""
    _require(not text.startswith('\ufeff'), 'unsupported UTF-8 BOM in Rust source')
    _require(
        not (text.startswith('#!') and not text.startswith('#![')),
        'unsupported Rust shebang line (`#!...`) in Rust source',
    )
    _require(
        not text.lstrip(' \t\r\n').startswith('---'),
        'unsupported Rust frontmatter (`---`) in Rust source',
    )
    m_ws = _NON_ASCII_RUST_WS_RE.search(text)
    _require(
        m_ws is None,
        f'unsupported non-ASCII whitespace or Unicode format character U+{ord(m_ws.group(0)):04X} in Rust source' if m_ws else '',
    )

def mask_rust_code(text: str) -> str:
    """Replace Rust comments and string/char literal contents with spaces while
    preserving exact line/column structure (and preserving lifetimes like `'a`)."""
    _reject_bom_or_shebang(text)
    out: list[str] = []
    i, n = 0, len(text)
    block_depth = 0
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ''
        if block_depth > 0:
            if ch == '/' and nxt == '*':
                block_depth += 1
                out.append('  ')
                i += 2
            elif ch == '*' and nxt == '/':
                block_depth -= 1
                out.append('  ')
                i += 2
            else:
                out.append('\n' if ch == '\n' else ' ')
                i += 1
            continue
        if ch == '/' and nxt == '/':
            while i < n and text[i] not in ('\n', '\r'):
                out.append(' ')
                i += 1
            continue
        if ch == '/' and nxt == '*':
            block_depth = 1
            out.append('  ')
            i += 2
            continue
        # Raw strings: `r"..."`, `r#"..."#`, `br#"..."#`, `cr#"..."#`.
        if ch in ('r', 'b', 'c'):
            raw_start = i
            if ch in ('b', 'c') and nxt == 'r':
                r_idx = i + 1
            elif ch == 'r':
                r_idx = i
            else:
                r_idx = -1
            if r_idx != -1 and (raw_start == 0 or not (text[raw_start - 1].isalnum() or text[raw_start - 1] in "_'")):
                h = r_idx + 1
                while h < n and text[h] == '#':
                    h += 1
                if h < n and text[h] == '"':
                    hashes = h - (r_idx + 1)
                    out.append(' ' * (h - i + 1))
                    i = h + 1
                    closing = '"' + ('#' * hashes)
                    while i < n:
                        if text.startswith(closing, i):
                            out.append(' ' * len(closing))
                            i += len(closing)
                            break
                        out.append('\n' if text[i] == '\n' else ' ')
                        i += 1
                    while i < n and (text[i].isalnum() or text[i] == '_'):
                        out.append(' ')
                        i += 1
                    continue
        if ch == '"':
            out.append('"')
            i += 1
            while i < n:
                sc = text[i]
                if sc == '\\' and i + 1 < n:
                    if text[i + 1] == '\n':
                        out.append(' \n')
                    else:
                        out.append('  ')
                    i += 2
                elif sc == '"':
                    out.append('"')
                    i += 1
                    break
                else:
                    out.append('\n' if sc == '\n' else ' ')
                    i += 1
            while i < n and (text[i].isalnum() or text[i] == '_'):
                out.append(' ')
                i += 1
            continue
        if ch == "'":
            # Distinguish char literal (`'a'`, `'\n'`, `'\''`, `'\\'`) from lifetime (`'a`, `'_`).
            # Preserve benign alnum/underscore char literals verbatim (so `Prepared<'b'>` matches rustdoc),
            # and replace delimiter/escape char literals with same-length `'?'` / `'??'` tokens.
            if nxt == '\\' and i + 2 < n:
                j = i + 2
                if text[j] in ("'", '"', '\\'):
                    j += 1
                while j < n and text[j] != "'" and text[j] != '\n':
                    j += 1
                if j < n and text[j] == "'":
                    span = j - i + 1
                    out.append("'" + ('?' * max(1, span - 2)) + "'")
                    i = j + 1
                    while i < n and (text[i].isalnum() or text[i] == '_'):
                        out.append(' ')
                        i += 1
                    continue
            elif i + 2 < n and text[i + 2] == "'" and nxt != '\n':
                if nxt not in '\'"\\{}()[];,/<>\r\n':
                    out.append(text[i:i + 3])
                else:
                    out.append("'?'")
                i += 3
                while i < n and (text[i].isalnum() or text[i] == '_'):
                    out.append(' ')
                    i += 1
                continue
            elif nxt.isalpha() or nxt == '_':
                # Consume Rust lifetime `'ident` atomically so `'r"..."` / `'br"..."` / `'cr"..."`
                # can never be misread as `'` followed by a raw/byte/c string literal.
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] == '_'):
                    j += 1
                out.append(text[i:j])
                i = j
                continue
        out.append(ch)
        i += 1
    _require(block_depth == 0, 'unterminated Rust block comment')
    masked_out = ''.join(out)
    m_non_ascii = re.search(r'[^\x00-\x7f]', masked_out)
    _require(
        m_non_ascii is None,
        f'unsupported non-ASCII character U+{ord(m_non_ascii.group(0)):04X} outside comments/strings in Rust source' if m_non_ascii else '',
    )
    return masked_out

def _find_matching_brace(text: str, open_idx: int) -> int:
    _require(open_idx < len(text) and text[open_idx] == '{', 'expected `{`')
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == '{':
            depth += 1
        elif text[i] == '}':
            depth -= 1
            if depth == 0:
                return i
    raise RuntimeError('check_public_coverage: unterminated `{` block in Rust source')

def _split_top_level_commas(expr: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in expr:
        if ch in '([{':
            depth += 1
            cur.append(ch)
        elif ch in ')]}':
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == ',' and depth == 0:
            parts.append(''.join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append(''.join(cur).strip())
    return [p for p in parts if p]

def _parse_impl_header(code: str, start: int) -> tuple[str, str, str, int] | None:
    """Parse an `impl<...> Target [where ...] {` header starting at `impl`,
    preserving `;` inside array types such as `[u8; 128]` and ignoring `<`/`>`
    comparison/shift operators inside `(...)`, `[...]`, and const-generic `{...}`.
    Returns `(head, generics_raw, where_clause, brace_index)`."""
    n = len(code)
    j = start + 4
    while j < n and code[j].isspace():
        j += 1
    generics_raw = ''
    if j < n and code[j] == '<':
        g_start = j + 1
        ang = 0
        br = 0
        while j < n:
            ch = code[j]
            if ch == '-' and j + 1 < n and code[j + 1] == '>':
                j += 2
                continue
            if ch in '([{':
                br += 1
            elif ch in ')]}':
                br = max(0, br - 1)
            elif br == 0 and ch == '<':
                ang += 1
            elif br == 0 and ch == '>':
                ang -= 1
                if ang == 0:
                    generics_raw = code[g_start:j]
                    j += 1
                    break
            j += 1
        while j < n and code[j].isspace():
            j += 1
    head_start = j
    br_depth = 0
    ang_depth = 0
    while j < n:
        ch = code[j]
        if ch == '-' and j + 1 < n and code[j + 1] == '>':
            j += 2
            continue
        if ch in '([':
            br_depth += 1
        elif ch in ')]':
            br_depth = max(0, br_depth - 1)
        elif br_depth == 0 and ch == '<':
            ang_depth += 1
        elif br_depth == 0 and ch == '>' and ang_depth > 0:
            ang_depth -= 1
        elif br_depth == 0 and ang_depth == 0 and ch == '{':
            raw_head = code[head_start:j]
            m_w = re.search(r'\bwhere\b', raw_head)
            if m_w:
                head = raw_head[:m_w.start()].strip()
                where_clause = raw_head[m_w.end():].strip()
            else:
                head = raw_head.strip()
                where_clause = ''
            return head, generics_raw, where_clause, j
        elif br_depth == 0 and ch == '{' and ang_depth > 0:
            # Const generic block inside `<...>` (e.g. `Foo<{ 1 > 0 }>`).
            j = _find_matching_brace(code, j) + 1
            continue
        elif br_depth == 0 and ang_depth == 0 and ch == ';':
            return None
        j += 1
    return None

def _is_item_start_before(code: str, pos: int) -> bool:
    """Return True if `pos` is preceded only by start-of-file, `;`, `{`, `}`, `]`,
    or item modifiers/visibility (`pub`, `pub(...)`, `unsafe`, `const`, `async`, `default`)."""
    k = pos - 1
    while k >= 0:
        while k >= 0 and code[k].isspace():
            k -= 1
        if k < 0 or code[k] in ';{}]':
            return True
        if code[k] == ')':
            # Allow `pub(...)` visibility prefix right before an item keyword.
            d = 1
            q = k - 1
            while q >= 0 and d > 0:
                if code[q] == ')':
                    d += 1
                elif code[q] == '(':
                    d -= 1
                q -= 1
            if d == 0:
                r = q
                while r >= 0 and code[r].isspace():
                    r -= 1
                if r >= 2 and code[r - 2:r + 1] == 'pub' and (r == 2 or not (code[r - 3].isalnum() or code[r - 3] == '_')):
                    k = r - 3
                    continue
            return False
        matched_kw = False
        for kw in ('unsafe', 'default', 'const', 'async', 'pub'):
            kl = len(kw)
            if k >= kl - 1 and code[k - kl + 1:k + 1] == kw and (
                k == kl - 1 or not (code[k - kl].isalnum() or code[k - kl] == '_')
            ):
                k -= kl
                matched_kw = True
                break
        if matched_kw:
            continue
        return False
    return True

def _strip_generics(type_expr: str) -> str:
    """Strip `<...>` lifetime/generic arguments from a Rust type head (used for inherent type name lookup)."""
    out: list[str] = []
    depth = 0
    for ch in type_expr:
        if ch == '<':
            depth += 1
        elif ch == '>':
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
    return ''.join(out).strip()



def _mask_lean_comments(text: str) -> str:
    """Mask Lean 4 comments (`--`, nested `/- ... -/`), raw strings (`r#"..."#`,
    `r##"..."##`), ordinary strings (`"..."`), and char literals (`'...'`) atomically
    so literals and comments can never supply theorem/unfold/symbol evidence."""
    out: list[str] = []
    i, n = 0, len(text)
    depth = 0
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ''
        if depth > 0:
            if ch == '/' and nxt == '-':
                depth += 1
                out.append('  ')
                i += 2
            elif ch == '-' and nxt == '/':
                depth -= 1
                out.append('  ')
                i += 2
            else:
                out.append('\n' if ch == '\n' else ' ')
                i += 1
            continue
        if ch == '/' and nxt == '-':
            depth = 1
            out.append('  ')
            i += 2
            continue
        if ch == '-' and nxt == '-':
            while i < n and text[i] != '\n':
                out.append(' ')
                i += 1
            continue
        # Lean 4 raw string literal: `r#"..."#`, `r##"..."##`, etc.
        if ch == 'r' and nxt == '#' and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in '_.\'!?«»')):
            j = i + 1
            while j < n and text[j] == '#':
                j += 1
            if j < n and text[j] == '"':
                hashes = j - (i + 1)
                closing = '"' + ('#' * hashes)
                end_pos = text.find(closing, j + 1)
                _require(end_pos != -1, 'unterminated Lean raw string literal')
                span_end = end_pos + len(closing)
                out.append(''.join('\n' if c == '\n' else ' ' for c in text[i:span_end]))
                i = span_end
                continue
        if ch == '«':
            end_q = text.find('»', i + 1)
            _require(end_q != -1, 'unterminated Lean «...» identifier')
            _require('\n' not in text[i:end_q], 'newline inside Lean «...» identifier')
            out.append(text[i:end_q + 1])
            i = end_q + 1
            continue
        if ch == '`':
            raise RuntimeError(
                'check_public_coverage: unsupported Lean syntax/name quotation (backtick) in compiled proof module'
            )
        if ch == '!':
            # Reject Lean interpolated strings (`s!"..."`, `s! "..."`, `s! /- gap -/ "..."`,
            # `m! ...`, `f! ...`, or any macro `!` followed across whitespace/comments by `"` or `r#`).
            k = i + 1
            while k < n:
                if text[k].isspace():
                    k += 1
                elif text[k] == '-' and k + 1 < n and text[k + 1] == '-':
                    while k < n and text[k] != '\n':
                        k += 1
                elif text[k] == '/' and k + 1 < n and text[k + 1] == '-':
                    cdepth = 1
                    k += 2
                    while k < n and cdepth > 0:
                        if text[k] == '/' and k + 1 < n and text[k + 1] == '-':
                            cdepth += 1
                            k += 2
                        elif text[k] == '-' and k + 1 < n and text[k + 1] == '/':
                            cdepth -= 1
                            k += 2
                        else:
                            k += 1
                else:
                    break
            if k < n and (text[k] == '"' or (text[k] == 'r' and k + 1 < n and text[k + 1] == '#')):
                raise RuntimeError(
                    'check_public_coverage: unsupported Lean interpolated string (`! ... "..."`) in compiled proof module'
                )
        if ch == '"':
            out.append('"')
            i += 1
            while i < n:
                sc = text[i]
                if sc == '\\' and i + 1 < n:
                    out.append(' \n' if text[i + 1] == '\n' else '  ')
                    i += 2
                elif sc == '"':
                    out.append('"')
                    i += 1
                    break
                else:
                    out.append('\n' if sc == '\n' else ' ')
                    i += 1
            continue
        if ch == "'" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in '_«»')):
            if nxt == '\\' and i + 2 < n:
                j = i + 2
                if text[j] in ("'", '"', '\\'):
                    j += 1
                while j < n and text[j] != "'" and text[j] != '\n':
                    j += 1
                if j < n and text[j] == "'":
                    out.append(' ' * (j - i + 1))
                    i = j + 1
                    continue
            elif i + 2 < n and text[i + 2] == "'" and nxt != '\n':
                out.append('   ')
                i += 3
                continue
        out.append(ch)
        i += 1
    _require(depth == 0, 'unterminated Lean block comment')
    masked_out = ''.join(out)
    _require(
        not re.search(r'\bdbg_trace\b', masked_out),
        'unsupported `dbg_trace` (non-`!` interpolated string) in compiled proof module',
    )
    return masked_out


_GENERATED_AARCH64_MODS = frozenset({
    'Api/Types', 'Api/Funs', 'Signatures', 'Blake3', 'Theorems', 'ChunkSteps',
})
_SUITE_LEAN_PREFIX = {
    'aarch64': 'actual_api',
    'batch': 'batch_api',
    'core_complete': 'core_api',
    'extra': 'extra_api',
    'hex': 'hex_api',
    'inc': 'inc_api',
    'merkle': 'merkle_api',
    'output': 'output_api',
    'range': 'range_api',
    'tree': 'tree_api',
}


def _suite_lean_sources(api_dir: Path, suite: str, mod: object) -> tuple[list[str], list[str]]:
    """Return `(proof_texts, signature_texts)` containing ONLY the comment-masked
    compiled modules listed in `mod.MODULES` (plus `mod.SIGNATURES` if defined).
    Excludes generated/spec-copied AArch64 modules BEFORE any local lookup so
    colliding stray files (`Signatures.lean`, `Api/Funs.lean`, `Blake3.lean`, etc.)
    under `tools/verify/api/` can never supply evidence."""
    mods = getattr(mod, 'MODULES', None)
    _require(bool(mods), f'suite {suite!r} driver is missing compiled MODULES list')
    dir_attrs = [getattr(mod, a) for a in dir(mod) if a.endswith('_DIR') and isinstance(getattr(mod, a), Path)]
    base_dir = dir_attrs[0] if dir_attrs else api_dir

    proof_texts: list[str] = []
    for mod_name in mods:
        _require(isinstance(mod_name, str), f'suite {suite!r} has non-string MODULES entry {mod_name!r}')
        if suite == 'aarch64' and mod_name in _GENERATED_AARCH64_MODS:
            continue
        p = base_dir / f'{mod_name}.lean'
        if not p.is_file():
            p = base_dir / (mod_name.replace('.', '/') + '.lean')
        _require(p.is_file(), f'compiled module `{mod_name}` missing at {p} for suite {suite!r}')
        proof_texts.append(_mask_lean_comments(p.read_text(encoding='utf-8')))

    sig_texts: list[str] = []
    sig = getattr(mod, 'SIGNATURES', None)
    if isinstance(sig, str) and sig.strip():
        sig_texts.append(_mask_lean_comments(sig))
    return proof_texts, sig_texts


def _find_depth0_assign(txt: str, start: int) -> int:
    """Find the first `:=` at bracket depth 0 starting at `start` (skipping `:=`
    inside `{ x with f := v }` struct updates or `(let ... := ...)` subterms)."""
    depth = 0
    i, n = start, len(txt)
    while i + 1 < n:
        ch = txt[i]
        if ch == '«':
            end_q = txt.find('»', i + 1)
            _require(end_q != -1, 'unterminated Lean «...» identifier')
            i = end_q + 1
            continue
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth = max(0, depth - 1)
        elif depth == 0 and ch == ':' and txt[i + 1] == '=':
            return i
        i += 1
    return -1


_LEAN_ID_SEG = r"(?:«[^»]+»|[^\W\d][\w'!?]*)"
_LEAN_QNAME = rf'{_LEAN_ID_SEG}(?:\.{_LEAN_ID_SEG})*'


def _unquote_lean_qname(qname: str) -> str:
    return '.'.join(seg[1:-1] if (seg.startswith('«') and seg.endswith('»')) else seg for seg in qname.split('.'))


_LEAN_CMD_ALTS = (
    r'theorem|lemma|example|def|abbrev|opaque|axiom|inductive|structure|class|instance|'
    r'namespace|section|end|open|variable|universe|attribute|export|mutual|'
    r'run_cmd|run_elab|run_meta|macro|macro_rules|syntax|elab|elab_rules|notation|'
    r'infix|infixl|infixr|prefix|postfix|declare_syntax_cat|initialize|builtin_initialize|'
    r'register_simp_attr|deriving|import|set_option|#[A-Za-z_][A-Za-z0-9_]*'
)
_DECL_MODIFIERS = frozenset({
    'private', 'protected', 'noncomputable', 'unsafe', 'partial', 'nonrec', 'local', 'scoped', 'public', 'meta',
})
_TOP_DECL_OR_CMD_RE = re.compile(
    rf'^(?:@\[[^\]]*\]\s*)*'
    rf'(?:(?:private|protected|noncomputable|partial|unsafe|nonrec|scoped|local|public|meta)\s+)*'
    rf'(?:{_LEAN_CMD_ALTS})\b'
)
# Unified mid-line command boundary (same grammar minus `end`/`open`/`in`-style tactic tokens
# that can appear inside proof terms; `initialize` IS included here!).
_MIDLINE_CMD_ALTS = (
    r'theorem|lemma|example|def|abbrev|opaque|axiom|inductive|structure|class|instance|'
    r'namespace|section|run_cmd|run_elab|run_meta|macro|macro_rules|syntax|elab|elab_rules|'
    r'notation|infix|infixl|infixr|prefix|postfix|declare_syntax_cat|initialize|builtin_initialize|'
    r'register_simp_attr|deriving|set_option|#[A-Za-z_][A-Za-z0-9_]*'
)
_MIDLINE_CMD_RE = re.compile(rf"(?<![\w.'!?«»])(?:{_MIDLINE_CMD_ALTS})(?![\w.'!?«»])")
_ALLOWED_COL0_PROOF_LINE_RE = re.compile(r'^(?:termination_by|decreasing_by|omit\b|@\[)')
_NS_OPEN_RE = re.compile(rf'^namespace\s+({_LEAN_QNAME})(?=\s|$)')
_SEC_OPEN_RE = re.compile(
    rf'^(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable|unsafe|partial|nonrec|local|scoped|public|meta)\s+)*'
    rf'(section)(?:\s+({_LEAN_QNAME}))?(?=\s|$)'
)
_MUTUAL_OPEN_RE = re.compile(r'^mutual(?:\s|$)')
_BLOCK_END_RE = re.compile(rf'^end(?:\s+({_LEAN_QNAME}))?(?=\s|$)')
_MODULE_HDR_RE = re.compile(r'^module(?![\w.\'!?«»])')
_THM_LINE_RE = re.compile(
    rf'^(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable|unsafe|partial|nonrec|local|scoped|public|meta)\s+)*'
    rf'(theorem|lemma)\s+({_LEAN_QNAME})(?=[\s:({{\[])'
)


def _decl_modifiers_before(txt: str, kw_pos: int) -> set[str]:
    """Walk backwards from a declaration/section keyword across arbitrary whitespace,
    balanced `@[...]` attribute blocks (including multi-line and nested brackets),
    and Lean declaration modifiers; return the set of attached modifiers."""
    mods: set[str] = set()
    p = kw_pos
    while p > 0:
        while p > 0 and txt[p - 1].isspace():
            p -= 1
        if p == 0:
            break
        if txt[p - 1] == ']':
            depth = 1
            q = p - 2
            while q >= 0 and depth > 0:
                if txt[q] == ']':
                    depth += 1
                elif txt[q] == '[':
                    depth -= 1
                q -= 1
            if depth == 0 and q >= 0 and txt[q] == '@':
                p = q
                continue
            break
        q = p
        while q > 0 and (txt[q - 1].isalnum() or txt[q - 1] in "_'"):
            q -= 1
        tok = txt[q:p]
        if tok in _DECL_MODIFIERS and (q == 0 or txt[q - 1] not in '.«»'):
            mods.add(tok)
            p = q
            continue
        break
    return mods
_LEAN_QNAME_TOKEN_RE = re.compile(rf'(?<![\w.\'!?«»])({_LEAN_QNAME})(?![\w.\'!?«»])')


def _extract_lean_qnames(text: str) -> set[str]:
    """Extract whole Lean qualified identifier tokens (unquoting `«...»` per segment
    ONLY on exact parsed qnames so `«initialize-aux»` stays `'initialize-aux'` and
    NEVER matches `'initialize'`, while `«initialize»` matches `'initialize'`)."""
    return {_unquote_lean_qname(m.group(1)) for m in _LEAN_QNAME_TOKEN_RE.finditer(text)}


def _truncate_at_midline_command(proof_body: str) -> str:
    """Truncate a proof body at any column-0 non-tactic command line OR any depth-0
    mid-line Lean declaration/command (skipping `«...»` quoted identifiers atomically)."""
    lines = proof_body.splitlines(keepends=True)
    kept: list[str] = []
    for i_ln, ln in enumerate(lines):
        if i_ln > 0 and ln and ln[0] not in (' ', '\t', '\r', '\n'):
            if not _ALLOWED_COL0_PROOF_LINE_RE.match(ln):
                break
        kept.append(ln)
    body = ''.join(kept)
    depth = 0
    n = len(body)
    i = 0
    while i < n:
        ch = body[i]
        if ch == '«':
            end_q = body.find('»', i + 1)
            _require(end_q != -1, 'unterminated Lean «...» identifier')
            i = end_q + 1
            continue
        if ch in '([{':
            depth += 1
            i += 1
            continue
        if ch in ')]}':
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            m = _MIDLINE_CMD_RE.match(body, i)
            if m and (i == 0 or not re.match(r"[\w.'!?«»]", body[i - 1])):
                return body[:i]
        i += 1
    return body


def _extract_lean_theorems(txt: str) -> dict[str, tuple[str, str]]:
    """Parse `theorem`/`lemma` declarations in a comment/string-masked Lean file,
    tracking the exact enclosing `namespace`/`section`/`end` stack (regardless of
    leading indentation), full Lean identifiers including `'` and `«...»`, and
    exact proof-body boundaries terminated by any subsequent declaration/command
    (including `example`)."""
    lines = txt.splitlines(keepends=True)
    offsets: list[int] = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)

    stack: list[tuple[str, list[str], bool]] = []
    decls: list[tuple[int, str, int]] = []
    top_cmd_lines: list[int] = []
    is_module = False
    saw_first_line = False

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.lstrip(' \t').rstrip('\r\n')
        if not stripped:
            continue
        lead = len(raw_line) - len(raw_line.lstrip(' \t'))
        if not saw_first_line:
            saw_first_line = True
            m_mod = _MODULE_HDR_RE.match(stripped)
            if m_mod:
                is_module = True
                rest = stripped[m_mod.end():]
                rest_stripped = rest.lstrip(' \t')
                if not rest_stripped:
                    continue
                lead += m_mod.end() + (len(rest) - len(rest_stripped))
                stripped = rest_stripped
        if _TOP_DECL_OR_CMD_RE.match(stripped):
            top_cmd_lines.append(idx)
        m_ns = _NS_OPEN_RE.match(stripped)
        if m_ns:
            stack.append(('ns', _unquote_lean_qname(m_ns.group(1)).split('.'), False))
            continue
        m_sec = _SEC_OPEN_RE.match(stripped)
        if m_sec:
            sec_kw_pos = offsets[idx] + lead + m_sec.start(1)
            sec_is_pub = 'public' in _decl_modifiers_before(txt, sec_kw_pos)
            name = _unquote_lean_qname(m_sec.group(2)) if m_sec.group(2) else ''
            stack.append(('sec', name.split('.') if name else [], sec_is_pub))
            continue
        if _MUTUAL_OPEN_RE.match(stripped):
            stack.append(('mutual', [], False))
            continue
        m_end = _BLOCK_END_RE.match(stripped)
        if m_end:
            end_name = _unquote_lean_qname(m_end.group(1)) if m_end.group(1) else ''
            if stack:
                if not end_name:
                    stack.pop()
                else:
                    end_parts = end_name.split('.')
                    kind, parts, is_pub = stack[-1]
                    if parts == end_parts:
                        stack.pop()
                    elif kind == 'ns' and len(end_parts) < len(parts) and parts[-len(end_parts):] == end_parts:
                        stack[-1] = (kind, parts[:-len(end_parts)], is_pub)
                    else:
                        raise RuntimeError(
                            f'check_public_coverage: mismatched Lean `end {end_name}` (expected {parts!r})'
                        )
            elif end_name:
                raise RuntimeError(
                    f'check_public_coverage: unmatched Lean `end {end_name}` with empty scope stack'
                )
            continue
        m_thm = _THM_LINE_RE.match(stripped)
        if m_thm:
            kw_abs_pos = offsets[idx] + lead + m_thm.start(1)
            mods = _decl_modifiers_before(txt, kw_abs_pos)
            if 'private' in mods:
                continue
            if is_module and 'public' not in mods and not any(pub for _, _, pub in stack):
                continue
            decl_name = _unquote_lean_qname(m_thm.group(2))
            ns_parts = [p for kind, pts, _ in stack if kind == 'ns' for p in pts]
            full_name = '.'.join(ns_parts + [decl_name]) if ns_parts else decl_name
            decls.append((idx, full_name, offsets[idx] + lead + m_thm.end()))

    out: dict[str, tuple[str, str]] = {}
    for line_idx, full_name, header_start in decls:
        next_end = len(txt)
        for cmd_line in top_cmd_lines:
            if cmd_line > line_idx:
                next_end = offsets[cmd_line]
                break
        assign_idx = _find_depth0_assign(txt, header_start)
        if assign_idx == -1 or assign_idx >= next_end:
            continue
        stmt = txt[header_start:assign_idx]
        proof_body = _truncate_at_midline_command(txt[assign_idx + 2:next_end])
        _require(full_name not in out, f'duplicate Lean theorem/lemma `{full_name}`')
        out[full_name] = (stmt, proof_body)
    return out


def _extract_unfold_targets(proof_body: str) -> set[str]:
    """Extract ONLY the exact Lean identifiers passed as targets to `unfold` tactics
    in `proof_body`, skipping `«...»` quoted identifiers atomically so a quoted local
    name like `«unfold block.Batch.part here»` is NEVER parsed as an `unfold` tactic."""
    targets: set[str] = set()
    id_re = re.compile(rf'^{_LEAN_QNAME}$')
    i, n = 0, len(proof_body)
    while i < n:
        if proof_body[i] == '«':
            end_q = proof_body.find('»', i + 1)
            _require(end_q != -1, 'unterminated Lean «...» identifier in proof body')
            i = end_q + 1
            continue
        if proof_body.startswith('unfold', i):
            prev_ok = (i == 0 or not re.match(r"[\w.'!?«»]", proof_body[i - 1]))
            nxt_idx = i + 6
            nxt_ok = (nxt_idx < n and proof_body[nxt_idx].isspace())
            if prev_ok and nxt_ok:
                tail = proof_body[nxt_idx:]
                line_part = re.split(r'[\n\r;|·]|<;>|:=', tail, maxsplit=1)[0]
                for tok in line_part.split():
                    if tok == 'at':
                        break
                    if not id_re.match(tok):
                        break
                    targets.add(_unquote_lean_qname(tok))
                i = nxt_idx
                continue
        i += 1
    return targets


def _find_sig_check_statement(sig_texts: list[str], full_claim: str) -> str | None:
    """Locate an EXACT qualified `#check (@<full_claim> : ...)` in compiled signature text
    using exact Lean qualified identifier matching (without lossy guillemet stripping)."""
    chk_re = re.compile(rf'#check\s+\(@({_LEAN_QNAME})\s*:')
    for txt in sig_texts:
        for m in chk_re.finditer(txt):
            if _unquote_lean_qname(m.group(1)) != full_claim:
                continue
            open_p = txt.index('(', m.start())
            depth = 0
            for idx in range(open_p, len(txt)):
                if txt[idx] == '(':
                    depth += 1
                elif txt[idx] == ')':
                    depth -= 1
                    if depth == 0:
                        return txt[m.end():idx]
    return None


def _split_charon_segments(path: str) -> list[str]:
    """Split a Charon item pattern on `::` at brace/angle/bracket depth 0 so
    `{impl crate::block::Prepared for crate::block::Part}` stays one segment."""
    segs: list[str] = []
    cur: list[str] = []
    depth = 0
    i, n = 0, len(path)
    while i < n:
        ch = path[i]
        if ch in '{[<(':
            depth += 1
            cur.append(ch)
            i += 1
        elif ch in '}]>)':
            depth = max(0, depth - 1)
            cur.append(ch)
            i += 1
        elif depth == 0 and ch == ':' and i + 1 < n and path[i + 1] == ':':
            segs.append(''.join(cur).strip())
            cur = []
            i += 2
        else:
            cur.append(ch)
            i += 1
    if cur:
        segs.append(''.join(cur).strip())
    return [s for s in segs if s]


_LOCAL_CRATE_NAME = 'blake3_servil_core'


def _normalize_charon_inner_path(expr: str) -> str:
    """Normalize whitespace (including inside slice/array syntax) and replace leading
    local crate name `blake3_servil_core::` with `crate::` inside `{impl ...}`."""
    s = re.sub(r'\s*::\s*', '::', ' '.join(expr.split()).strip())
    s = re.sub(r'\s*([\[\];,<>()])\s*', r'\1', s)
    s = s.replace(';', '; ').replace(',', ', ')
    if s == _LOCAL_CRATE_NAME:
        return 'crate'
    if s.startswith(_LOCAL_CRATE_NAME + '::'):
        return 'crate::' + s[len(_LOCAL_CRATE_NAME) + 2:]
    return s


def _clean_charon_seg(seg: str) -> str:
    """Normalize whitespace inside `{ impl ... }`, rewrite local crate name
    `blake3_servil_core` -> `crate`, normalize `{impl Trait}` to `{impl Trait for _}`,
    strip optional Charon generic argument wildcards (`position<_>`, `as_part<>`),
    and reject any unclassified pattern syntax."""
    s = ' '.join(seg.split()).strip()
    if s.startswith('{') and s.endswith('}'):
        inner = ' '.join(s[1:-1].split()).strip()
        if inner.startswith('impl '):
            rest = inner[len('impl '):].strip()
            m_for = re.fullmatch(r'(.+?)\s+for\s+(.+)', rest)
            if m_for:
                tr_n = _normalize_charon_inner_path(m_for.group(1))
                sf_n = _normalize_charon_inner_path(m_for.group(2))
                return f'{{impl {tr_n} for {sf_n}}}'
            # Charon 0.1.341 accepts `{impl Trait}` with omitted `for _` (matches any Self)!
            if rest and not re.search(r'\s', rest):
                tr_n = _normalize_charon_inner_path(rest)
                return f'{{impl {tr_n} for _}}'
            raise RuntimeError(f'check_public_coverage: unclassified Charon impl pattern segment `{seg}`')
        raise RuntimeError(f'check_public_coverage: unclassified Charon brace pattern segment `{seg}`')
    if '<' in s:
        _require(s.endswith('>'), f'malformed Charon generic pattern segment `{seg}`')
        s = _strip_generics(s).strip()
    if s == _LOCAL_CRATE_NAME:
        return 'crate'
    _require(
        s == '_' or bool(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', s)),
        f'unclassified Charon pattern segment `{seg}`',
    )
    return s


def _normalize_charon_segs(path: str, *, driver_prefixes_crate: bool = False) -> list[str]:
    raw_segs = _split_charon_segments(path.strip())
    if not raw_segs:
        return []
    segs = [_clean_charon_seg(s) for s in raw_segs]
    if driver_prefixes_crate:
        # Matches `check.py:268-270`, which unconditionally prepends `crate::`.
        return ['crate'] + segs
    return segs


def _impl_seg_matches(pat_seg: str, tgt_seg: str) -> bool:
    """Match a Charon `{impl Trait for Self}` pattern segment against a concrete impl segment."""
    if pat_seg == '_' or pat_seg == tgt_seg:
        return True
    pm = re.fullmatch(r'\{impl\s+(.+?)\s+for\s+(.+)\}', pat_seg)
    tm = re.fullmatch(r'\{impl\s+(.+?)\s+for\s+(.+)\}', tgt_seg)
    if not (pm and tm):
        return False
    pt, ps = pm.group(1).strip(), pm.group(2).strip()
    tt, ts = tm.group(1).strip(), tm.group(2).strip()
    tr_ok = (pt == '_' or _charon_segs_prefix_match(_normalize_charon_segs(pt), _normalize_charon_segs(tt)))
    if not tr_ok:
        return False
    if ps == '_' or ts == '_':
        return True
    if ps == ts:
        return True
    return _charon_segs_prefix_match(_normalize_charon_segs(ps), _normalize_charon_segs(ts))


def _charon_segs_prefix_match(pat_segs: list[str], tgt_segs: list[str]) -> bool:
    if not pat_segs or len(pat_segs) > len(tgt_segs):
        return False
    for ps, ts in zip(pat_segs, tgt_segs):
        if ps == '_' or ps == ts:
            continue
        if ps.startswith('{impl ') and ts.startswith('{impl '):
            if _impl_seg_matches(ps, ts):
                continue
        return False
    return True


def _concrete_charon_target_paths(
    root: str,
    item: str | None,
    *,
    impl_mod_paths: set[str] | None = None,
) -> list[list[str]]:
    """Expand a selection root, optional public coverage key, and actual Rust `impl`-block
    container module paths (e.g. `crate::loc`, `crate::block::relocated`) into all concrete
    Charon item/method paths that `--opaque` can hide."""
    norm_root_segs = _normalize_charon_segs(
        root,
        driver_prefixes_crate=(not root.startswith('crate::') and not root.startswith('{impl ')),
    )
    targets: list[list[str]] = [norm_root_segs]
    extra_mods = sorted(impl_mod_paths or ())
    if item is None:
        if root.startswith('{impl '):
            m_tr = re.match(r'^\{impl\s+([^\s]+)\s+for\s+', root)
            if m_tr:
                targets.append(_normalize_charon_segs(m_tr.group(1)))
                targets.append(['crate', 'block', root, 'as_batch'])
                targets.append([root, 'as_batch'])
        return targets

    if item.startswith('method:') and len(norm_root_segs) >= 2:
        mname = norm_root_segs[-1]
        for em in extra_mods:
            em_segs = _normalize_charon_segs(em)
            if em_segs:
                targets.append(em_segs + ['{impl_inherent}', mname])
                targets.append(em_segs + [norm_root_segs[-2], mname])

    if item == 'trait_method:throughput::Prepared::as_batch':
        concrete_selfs = ('crate::block::Batch', '[[u8; 16]]', '[[u8; 32]]', '[[u8; 64]]')
        targets.append(['crate', 'block', 'Prepared', 'as_batch'])
        for cself in concrete_selfs:
            imp_seg = f'{{impl crate::block::Prepared for {cself}}}'
            targets.append([imp_seg, 'as_batch'])
            targets.append(['crate', 'block', imp_seg, 'as_batch'])
            for em in extra_mods:
                em_segs = _normalize_charon_segs(em)
                if em_segs:
                    targets.append(em_segs + [imp_seg, 'as_batch'])
        return targets

    if item.startswith('trait_impl:throughput::Prepared::as_batch for '):
        for_ty = item[len('trait_impl:throughput::Prepared::as_batch for '):]
        self_map = {
            'throughput::Batch': 'crate::block::Batch',
        }
        cself = self_map.get(for_ty, for_ty)
        imp_seg = f'{{impl crate::block::Prepared for {cself}}}'
        targets.append(['crate', 'block', 'Prepared', 'as_batch'])
        targets.append([imp_seg, 'as_batch'])
        targets.append(['crate', 'block', imp_seg, 'as_batch'])
        for em in extra_mods:
            em_segs = _normalize_charon_segs(em)
            if em_segs:
                targets.append(em_segs + [imp_seg, 'as_batch'])
        return targets

    return targets


def _charon_pattern_matches(
    pattern: str,
    root: str,
    *,
    item: str | None = None,
    driver_prefixes_crate: bool = False,
    impl_mod_paths: set[str] | None = None,
) -> bool:
    """Match a Charon 0.1.341 `--opaque` / `CUTS` pattern against a selection root
    AND its concrete method paths (including relocated `impl` container modules),
    applying each driver's actual `crate::` prefixing rule (`check.py` prepends `crate::`;
    other suites pass `OPAQUE` verbatim)."""
    pat_segs = _normalize_charon_segs(pattern, driver_prefixes_crate=driver_prefixes_crate)
    if not pat_segs:
        return False
    for tgt_segs in _concrete_charon_target_paths(root, item, impl_mod_paths=impl_mod_paths):
        if _charon_segs_prefix_match(pat_segs, tgt_segs):
            return True
    return False


def _verify_entry_correspondence(
    item: str,
    entry: CoverageEntry,
    actual_defining_path: str,
) -> None:
    """Require strict correspondence between the public item's actual defining Rust
    identity, `entry.charon_root`, `entry.lean_def`, and `entry.lean_symbol`, with
    only explicit, audited exceptions for delegation (`Part::part`) and required
    trait-method dispatch (`Prepared::as_part`)."""
    # 1. `charon_root` must match `actual_defining_path`.
    norm_root = (
        entry.charon_root
        if (entry.charon_root.startswith('crate::') or entry.charon_root.startswith('{impl '))
        else f'crate::{entry.charon_root}'
    )
    if item == 'trait_method:throughput::Prepared::as_batch':
        _require(
            actual_defining_path == 'crate::block::Prepared::as_batch'
            and entry.charon_root == '{impl crate::block::Prepared for _}',
            f'{item}: unexpected Prepared::as_part defining/root binding ({actual_defining_path!r} vs {entry.charon_root!r})',
        )
    else:
        _require(
            norm_root == actual_defining_path,
            f'{item}: defining path {actual_defining_path!r} does not match charon_root {entry.charon_root!r}',
        )

    # 2. `lean_def` must have the expected suite prefix and Aeneas symbol derived from `actual_defining_path`.
    expected_prefix = _SUITE_LEAN_PREFIX.get(entry.suite)
    _require(expected_prefix is not None, f'{item}: unknown suite prefix for {entry.suite!r}')
    _require(
        entry.lean_def.startswith(expected_prefix + '.'),
        f'{item}: lean_def {entry.lean_def!r} must start with `{expected_prefix}.`',
    )
    rel_def = entry.lean_def[len(expected_prefix) + 1:]

    if item.startswith('trait_impl:throughput::Prepared::as_batch for '):
        for_ty = item[len('trait_impl:throughput::Prepared::as_batch for '):]
        m_arr = re.fullmatch(r'\[\[u8; (\d+)\]\]', for_ty)
        if m_arr:
            expected_rel = f'SliceArrayU8{m_arr.group(1)}.Insts.Blake3_servil_coreBlockPrepared.as_batch'
        elif for_ty == 'throughput::Batch':
            expected_rel = 'block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch'
        elif for_ty == 'throughput::Part':
            expected_rel = 'block.Part.Insts.Blake3_servil_coreBlockPrepared.as_batch'
        else:
            raise RuntimeError(f'check_public_coverage: unmapped Prepared impl target `{for_ty}`')
        _require(rel_def == expected_rel, f'{item}: lean_def {entry.lean_def!r} does not match `{expected_rel}`')
        _require(entry.lean_symbol == rel_def, f'{item}: lean_symbol {entry.lean_symbol!r} must equal `{rel_def}`')
        return

    if item == 'trait_method:throughput::Prepared::as_batch':
        _require(
            rel_def == 'block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch'
            and entry.lean_symbol == 'Blake3_servil_coreBlockPrepared.as_batch',
            f'{item}: unexpected Prepared::as_batch lean_def/lean_symbol ({rel_def!r}, {entry.lean_symbol!r})',
        )
        return

    # Free function, inherent method, or default trait method.
    _require(actual_defining_path.startswith('crate::'), f'{item}: non-crate defining path {actual_defining_path!r}')
    dp_dots = actual_defining_path[len('crate::'):].replace('::', '.')
    dp_parts = dp_dots.split('.')
    allowed_rel_defs = {dp_dots}
    if len(dp_parts) >= 2:
        # Aeneas inserts `.impl.` when a type has multiple inherent impl blocks.
        allowed_rel_defs.add('.'.join(dp_parts[:-1] + ['impl', dp_parts[-1]]))
    if item.startswith('trait_method:'):
        allowed_rel_defs.add(dp_dots + '.default')
    _require(
        rel_def in allowed_rel_defs,
        f'{item}: lean_def {entry.lean_def!r} does not correspond to defining path {actual_defining_path!r} (expected one of {sorted(allowed_rel_defs)})',
    )

    # 3. `lean_symbol` must match `rel_def` (with explicit checked exceptions).
    if item == 'method:throughput::Batch::part':
        _require(
            entry.lean_symbol == 'block.Prepared.part.default' and 'block.Batch.part' in entry.unfolds,
            f'{item}: delegated Part::part entry must reference `block.Prepared.part.default` and unfold `block.Batch.part`',
        )
    elif entry.suite == 'aarch64' and rel_def.startswith('throughput.') and entry.lean_symbol == rel_def[len('throughput.'):]:
        pass
    else:
        _require(
            entry.lean_symbol == rel_def,
            f'{item}: lean_symbol {entry.lean_symbol!r} does not correspond to lean_def `{rel_def}`',
        )


_PREPARED_AS_PART_CONCRETE_TUPLES: frozenset[tuple[str, ...]] = frozenset({
    ('core_api', 'block', 'Batch', 'Insts', 'Blake3_servil_coreBlockPrepared', 'as_batch'),
    ('core_api', 'SliceArrayU816', 'Insts', 'Blake3_servil_coreBlockPrepared', 'as_batch'),
    ('core_api', 'SliceArrayU832', 'Insts', 'Blake3_servil_coreBlockPrepared', 'as_batch'),
    ('core_api', 'SliceArrayU864', 'Insts', 'Blake3_servil_coreBlockPrepared', 'as_batch'),
})


class _KernelExport:
    """Strict `lean4export` 3.1.0 NDJSON reader preserving exact declaration tags
    (`def` vs `opaque` vs `axiom` vs `thm`) and structured Lean name component tuples
    (`tuple[str | int, ...]`, never flattening with `'.'.join`)."""

    def __init__(self, path: Path) -> None:
        self.names: dict[int, tuple[str | int, ...]] = {0: ()}
        self.exprs: dict[int, tuple] = {}
        self.defs: dict[tuple[str | int, ...], int] = {}
        self.thms: dict[tuple[str | int, ...], int] = {}
        self.seen_decls: dict[tuple[str | int, ...], str] = {}
        saw_meta = False
        with path.open('r', encoding='utf-8') as fh:
            for lineno, raw in enumerate(fh, 1):
                line = raw.strip()
                if not line:
                    continue
                rec = json.loads(line)
                _require(isinstance(rec, dict), f'malformed NDJSON record at {path}:{lineno}')
                if 'meta' in rec:
                    meta = rec['meta']
                    _require(isinstance(meta, dict), f'malformed meta record at {path}:{lineno}')
                    exp = meta.get('exporter')
                    fmt = meta.get('format')
                    _require(
                        isinstance(exp, dict) and exp.get('name') == 'lean4export',
                        f'unexpected lean4export exporter metadata {exp!r} in {path}',
                    )
                    _require(
                        isinstance(fmt, dict) and fmt.get('version') == '3.1.0',
                        f'unsupported lean4export format version {fmt!r} in {path} (expected 3.1.0)',
                    )
                    saw_meta = True
                    continue
                if 'in' in rec:
                    idx = rec['in']
                    _require(type(idx) is int and idx > 0 and idx not in self.names, f'invalid name index `{idx}` at {path}:{lineno}')
                    if 'str' in rec:
                        srec = rec['str']
                        pre, seg = srec['pre'], srec['str']
                        _require(pre in self.names and type(seg) is str, f'malformed str name at {path}:{lineno}')
                        self.names[idx] = self.names[pre] + (seg,)
                    elif 'num' in rec:
                        nrec = rec['num']
                        pre, seg = nrec['pre'], nrec['i']
                        _require(pre in self.names and type(seg) is int, f'malformed num name at {path}:{lineno}')
                        self.names[idx] = self.names[pre] + (seg,)
                    else:
                        raise RuntimeError(f'check_public_coverage: unknown name record {sorted(rec)!r} at {path}:{lineno}')
                    continue
                if 'ie' in rec:
                    ie = rec['ie']
                    _require(type(ie) is int and ie >= 0 and ie not in self.exprs, f'invalid expr index `{ie}` at {path}:{lineno}')
                    if 'const' in rec:
                        self.exprs[ie] = ('const', rec['const']['name'])
                    elif 'app' in rec:
                        self.exprs[ie] = ('kids', rec['app']['fn'], rec['app']['arg'])
                    elif 'forallE' in rec:
                        self.exprs[ie] = ('kids', rec['forallE']['type'], rec['forallE']['body'])
                    elif 'lam' in rec:
                        self.exprs[ie] = ('kids', rec['lam']['type'], rec['lam']['body'])
                    elif 'letE' in rec:
                        self.exprs[ie] = ('kids', rec['letE']['type'], rec['letE']['value'], rec['letE']['body'])
                    elif 'proj' in rec:
                        self.exprs[ie] = ('proj', rec['proj']['typeName'], rec['proj']['struct'])
                    elif any(k in rec for k in ('bvar', 'sort', 'natVal', 'strVal')):
                        self.exprs[ie] = ('leaf',)
                    else:
                        raise RuntimeError(f'check_public_coverage: unknown expr record {sorted(rec)!r} at {path}:{lineno}')
                    continue
                if 'il' in rec:
                    continue
                for tag in ('def', 'thm', 'opaque', 'axiom'):
                    if tag in rec:
                        d = rec[tag]
                        nid = d['name']
                        _require(nid in self.names, f'dangling decl name id `{nid}` at {path}:{lineno}')
                        nm = self.names[nid]
                        _require(nm not in self.seen_decls, f'duplicate declaration `{nm!r}` in {path}')
                        self.seen_decls[nm] = tag
                        if tag == 'def':
                            _require(d.get('safety') == 'safe', f'non-safe def `{nm!r}` (safety={d.get("safety")!r}) in {path}')
                            val_ie = d.get('value')
                            _require(type(val_ie) is int and val_ie in self.exprs, f'def `{nm!r}` missing valid value expr in {path}')
                            self.defs[nm] = val_ie
                        elif tag == 'thm':
                            ty_ie = d.get('type')
                            _require(type(ty_ie) is int and ty_ie in self.exprs, f'thm `{nm!r}` missing valid type expr in {path}')
                            self.thms[nm] = ty_ie
                        break
        _require(saw_meta, f'missing meta header in {path}')

    def expr_consts(self, root_ie: int) -> set[tuple[str | int, ...]]:
        out: set[tuple[str | int, ...]] = set()
        seen: set[int] = set()
        stack: list[int] = [root_ie]
        while stack:
            ie = stack.pop()
            if ie in seen:
                continue
            seen.add(ie)
            _require(ie in self.exprs, f'dangling expr id `{ie}` in proof export')
            node = self.exprs[ie]
            tag = node[0]
            if tag == 'const':
                nid = node[1]
                _require(nid in self.names, f'dangling const name id `{nid}` in proof export')
                out.add(self.names[nid])
            elif tag == 'proj':
                nid = node[1]
                _require(nid in self.names, f'dangling proj typeName id `{nid}` in proof export')
                out.add(self.names[nid])
                stack.append(node[2])
            elif tag == 'kids':
                stack.extend(node[1:])
        return out


def _verify_kernel_exports(proof_out: Path, cov: dict[str, CoverageEntry]) -> None:
    """Verify every covered item directly against the `proof.ndjson` exports
    (`dev` and `release`) produced by `run.py --suite all`:
    1. `entry.lean_def` MUST be an exact structured-name `def` (`safety == "safe"`),
       never an `opaque`, `axiom`, missing constant, or single-component dotted name.
    2. Every listed claim MUST exist as an exact structured-name `thm` in `kexp.thms`,
       and at least one claim's elaborated statement constants MUST reference the exact
       `def` tuple (or, for delegated `Part::part`, `kexp.defs[deleg_tuple]` for
       `Prepared.part.default` references `entry.lean_def` (`Part.part`) while the claim
       statement references `Prepared.part.default`; and for `Prepared::as_part`, all five
       concrete impls exist as `def`s and the claim statement references one of them)."""
    by_suite: dict[str, list[tuple[str, CoverageEntry]]] = {}
    for item, entry in sorted(cov.items()):
        by_suite.setdefault(entry.suite, []).append((item, entry))

    # Process ONE `(suite, profile)` export at a time so peak memory stays bounded.
    for suite, suite_entries in sorted(by_suite.items()):
        pfx = _SUITE_LEAN_PREFIX[suite]
        for profile in ('dev', 'release'):
            ep = proof_out / suite / profile / 'proof.ndjson'
            _require(ep.is_file(), f'missing kernel proof export `{ep}` for suite `{suite}` ({profile})')
            kexp = _KernelExport(ep)
            for item, entry in suite_entries:
                def_tuple = tuple(entry.lean_def.split('.'))
                _require(
                    def_tuple in kexp.defs,
                    f'{item}: `{entry.lean_def}` is opaque/axiom/non-def or missing from `{suite}/{profile}/proof.ndjson`',
                )
                if item == 'trait_method:throughput::Prepared::as_batch':
                    for ct in sorted(_PREPARED_AS_PART_CONCRETE_TUPLES):
                        _require(
                            ct in kexp.defs,
                            f'{item}: concrete Prepared impl `{ct}` missing as `def` in `{suite}/{profile}/proof.ndjson`',
                        )
                stmt_ok = False
                for claim in entry.claims:
                    claim_tuple = tuple(claim.split('.'))
                    _require(
                        claim_tuple in kexp.thms,
                        f'{item}: claim `{claim}` missing as `thm` from `{suite}/{profile}/proof.ndjson`',
                    )
                    stmt_consts = kexp.expr_consts(kexp.thms[claim_tuple])
                    if item == 'method:throughput::Batch::part':
                        deleg_tuple = (pfx,) + tuple(entry.lean_symbol.split('.'))
                        if deleg_tuple in kexp.defs:
                            body_consts = kexp.expr_consts(kexp.defs[deleg_tuple])
                            if def_tuple in body_consts and deleg_tuple in stmt_consts:
                                stmt_ok = True
                    elif item == 'trait_method:throughput::Prepared::as_batch':
                        if bool(stmt_consts & _PREPARED_AS_PART_CONCRETE_TUPLES):
                            stmt_ok = True
                    else:
                        if def_tuple in stmt_consts:
                            stmt_ok = True
                _require(
                    stmt_ok,
                    f'{item}: none of claims {entry.claims!r} in `{suite}/{profile}/proof.ndjson` '
                    f'reference exact kernel `def` `{entry.lean_def}` in their elaborated statement',
                )


def _expected_defining_path(item: str, entry: CoverageEntry) -> str:
    if item == 'trait_method:throughput::Prepared::as_batch':
        return 'crate::block::Prepared::as_batch'
    if entry.charon_root.startswith('crate::') or entry.charon_root.startswith('{impl '):
        return entry.charon_root
    return f'crate::{entry.charon_root}'


def verify_suite_backing(
    repo_root: Path,
    coverage: dict[str, CoverageEntry] | None = None,
    *,
    defining_paths: dict[str, str] | None = None,
    impl_scopes: dict[str, set[str]] | None = None,
    proof_out: Path | None = None,
) -> dict[str, int]:
    """Cross-verify every entry in `coverage` against the live active proof suites
    in `tools/verify/api/run.py`, their exact compiled `MODULES` / `SIGNATURES`,
    actual `--opaque` / `block.CUTS` filters (including relocated `impl` modules),
    defining-path correspondence, and (when `proof_out` is given) kernel `proof.ndjson`."""
    cov = PUBLIC_API_COVERAGE if coverage is None else coverage
    if defining_paths is None:
        def_map = {item: _expected_defining_path(item, entry) for item, entry in cov.items()}
    else:
        def_map = defining_paths
    scopes_map = impl_scopes or {}
    api_dir = repo_root / 'tools' / 'verify' / 'api'
    if str(api_dir) not in sys.path:
        sys.path.insert(0, str(api_dir))
    api_run = import_module('run')
    active_suites = set(api_run.resolve_suites('all'))

    mod_cache: dict[str, object] = {}
    thms_cache: dict[str, dict[str, tuple[str, str]]] = {}
    sigs_cache: dict[str, list[str]] = {}
    per_suite: dict[str, int] = {}

    for item, entry in sorted(cov.items()):
        _require(
            entry.suite in active_suites,
            f'{item}: suite {entry.suite!r} is not scheduled by run.py --suite all (active={sorted(active_suites)})',
        )
        _require(
            item in def_map,
            f'{item}: missing defining Rust path for coverage entry',
        )
        _verify_entry_correspondence(item, entry, def_map[item])

    for item, entry in sorted(cov.items()):
        if entry.suite not in mod_cache:
            driver = api_run.SUITES[entry.suite][0].removesuffix('.py')
            mod = import_module(driver)
            mod_cache[entry.suite] = mod
            proof_texts, sig_texts = _suite_lean_sources(api_dir, entry.suite, mod)
            merged_thms: dict[str, tuple[str, str]] = {}
            for txt in proof_texts:
                for tname, tpair in _extract_lean_theorems(txt).items():
                    _require(
                        tname not in merged_thms,
                        f'duplicate Lean theorem/lemma `{tname}` across modules in suite {entry.suite!r}',
                    )
                    merged_thms[tname] = tpair
            thms_cache[entry.suite] = merged_thms
            sigs_cache[entry.suite] = sig_texts

        mod = mod_cache[entry.suite]
        roots = set(getattr(mod, 'START_FROM', None) or getattr(mod, 'ROOTS', None) or ())
        opaque = set(getattr(mod, 'OPAQUE', None) or ())
        if entry.suite == 'aarch64':
            blk_mod = import_module('block')
            opaque |= set(getattr(blk_mod, 'CUTS', None) or ())
        defs = getattr(mod, 'DEFINITIONS', None)
        claims_obj = getattr(mod, 'CLAIMS', None)
        claims_set = set(claims_obj.keys() if isinstance(claims_obj, dict) else (claims_obj or ()))

        _require(
            entry.charon_root in roots,
            f'{item}: charon_root {entry.charon_root!r} not in {entry.suite} START_FROM/ROOTS',
        )
        matched_opaque = [
            pat for pat in sorted(opaque)
            if _charon_pattern_matches(
                pat,
                entry.charon_root,
                item=item,
                driver_prefixes_crate=(entry.suite == 'aarch64'),
                impl_mod_paths=scopes_map.get(item),
            )
        ]
        _require(
            not matched_opaque,
            f'{item}: charon_root {entry.charon_root!r} is matched by OPAQUE/CUTS {matched_opaque!r} in suite {entry.suite!r}',
        )
        if defs is not None:
            _require(
                entry.lean_def in set(defs),
                f'{item}: lean_def {entry.lean_def!r} not in {entry.suite} DEFINITIONS',
            )
        _require(bool(entry.claims), f'{item}: must declare at least one verified Lean claim')

        suite_thms = thms_cache[entry.suite]
        suite_sigs = sigs_cache[entry.suite]
        symbol_matched = False
        matched_proof_bodies: list[str] = []
        pfx = _SUITE_LEAN_PREFIX[entry.suite]
        allowed_syms = {entry.lean_def, entry.lean_symbol}
        if entry.suite == 'aarch64' and entry.lean_def.startswith(f'{pfx}.throughput.'):
            allowed_syms.add(f'throughput.{entry.lean_symbol}')

        def stmt_mentions_symbol(stmt_txt: str) -> bool:
            qnames = _extract_lean_qnames(stmt_txt)
            if item == 'trait_method:throughput::Prepared::as_batch':
                return any(
                    q == entry.lean_symbol or q.endswith('.' + entry.lean_symbol)
                    for q in qnames
                )
            return bool(qnames & allowed_syms)

        for claim in entry.claims:
            _require(claim in claims_set, f'{item}: claim {claim!r} not in {entry.suite} CLAIMS')
            sig_stmt = _find_sig_check_statement(suite_sigs, claim)
            thm_entry = suite_thms.get(claim)
            _require(
                thm_entry is not None,
                f'{item}: unable to locate compiled Lean theorem/lemma `{claim}` in suite {entry.suite!r} MODULES',
            )
            thm_stmt, proof_body = thm_entry
            if (sig_stmt is not None and stmt_mentions_symbol(sig_stmt)) or stmt_mentions_symbol(thm_stmt):
                symbol_matched = True
                matched_proof_bodies.append(proof_body)
        _require(
            symbol_matched,
            f'{item}: none of claims {entry.claims!r} in suite {entry.suite!r} reference `{entry.lean_symbol}` in their Lean statement',
        )
        for uf in entry.unfolds:
            allowed_ufs = {f'{pfx}.{uf}', uf}
            _require(
                any(bool(_extract_unfold_targets(pb) & allowed_ufs) for pb in matched_proof_bodies),
                f'{item}: expected `unfold ... {uf}` inside proof body of matched claim(s) {entry.claims!r} in suite {entry.suite!r}',
            )
        per_suite[entry.suite] = per_suite.get(entry.suite, 0) + 1
    if proof_out is not None:
        _verify_kernel_exports(proof_out, cov)
    return per_suite


def check_all(
    repo_root: Path = ROOT,
    *,
    rustdoc_json: Path | None = None,
    run_rustdoc: bool = False,
    toolchain: str | None = None,
    cargo_home: Path | None = None,
    proof_out: Path | None = None,
    coverage: dict[str, CoverageEntry] | None = None,
) -> dict:
    """Run all fail-closed 100% public API coverage checks and return a summary dict."""
    cov = PUBLIC_API_COVERAGE if coverage is None else coverage
    cov_keys = set(cov.keys())
    _require(bool(cov_keys), 'PUBLIC_API_COVERAGE is empty')

    rustdoc_checked = False
    defining_paths: dict[str, str] | None = None
    impl_scopes: dict[str, set[str]] = {}
    if rustdoc_json is not None or run_rustdoc:
        _require(
            not (rustdoc_json is not None and run_rustdoc),
            '--rustdoc-json and --run-rustdoc are mutually exclusive',
        )
        profile_jsons = (
            {'json': json.loads(rustdoc_json.read_text(encoding='utf-8'))}
            if rustdoc_json is not None
            else run_rustdoc_json_profiles(repo_root, toolchain=toolchain, cargo_home=cargo_home)
        )
        _require(bool(profile_jsons), 'empty rustdoc profile map')
        for prof_label, data in sorted(profile_jsons.items()):
            doc_map = extract_rustdoc_public_api(data, impl_scopes_out=impl_scopes)
            doc_keys = set(doc_map.keys())
            missing_doc = sorted(doc_keys - cov_keys)
            stale_doc = sorted(cov_keys - doc_keys)
            _require(
                not missing_doc and not stale_doc,
                f'rustdoc JSON ({prof_label}) public API mismatch: missing_from_proofs={missing_doc}, stale_in_coverage={stale_doc}',
            )
            if defining_paths is None:
                defining_paths = doc_map
            else:
                path_diffs = sorted(
                    (k, defining_paths[k], doc_map[k]) for k in cov_keys if defining_paths[k] != doc_map[k]
                )
                _require(
                    not path_diffs,
                    f'defining-path mismatch across rustdoc JSON profiles ({prof_label}): {path_diffs}',
                )
        rustdoc_checked = True

    per_suite = verify_suite_backing(
        repo_root,
        coverage=cov,
        defining_paths=defining_paths,
        impl_scopes=impl_scopes,
        proof_out=proof_out,
    )
    by_kind: dict[str, int] = {}
    for k in cov_keys:
        kind = k.split(':', 1)[0]
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {
        'total_public_items': len(cov_keys),
        'public_functions_and_methods': by_kind.get('fn', 0) + by_kind.get('method', 0) + by_kind.get('trait_method', 0),
        'concrete_trait_impls': by_kind.get('trait_impl', 0),
        'by_kind': dict(sorted(by_kind.items())),
        'by_suite': dict(sorted(per_suite.items())),
        'coverage_pct': 100.0,
        'rustdoc_json_checked': rustdoc_checked,
        'kernel_exports_checked': proof_out is not None,
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    rustdoc_path: Path | None = None
    run_rustdoc = False
    toolchain: str | None = None
    cargo_home: Path | None = None
    proof_out: Path | None = None
    emit_json = False
    i = 0
    while i < len(args):
        a = args[i]
        if a in ('-h', '--help'):
            print(
                'usage: check_public_coverage.py [--rustdoc-json PATH] [--run-rustdoc]\n'
                '                                [--toolchain TC] [--cargo-home DIR]\n'
                '                                [--proof-out DIR] [--json]\n'
                '\n'
                'Verify 100% Lean 4 proof coverage of blake3-servil-core public callables.'
            )
            return 0
        elif a == '--rustdoc-json':
            if i + 1 >= len(args):
                raise SystemExit('--rustdoc-json requires a file path')
            rustdoc_path = Path(args[i + 1])
            i += 2
        elif a == '--run-rustdoc':
            run_rustdoc = True
            i += 1
        elif a == '--toolchain':
            if i + 1 >= len(args):
                raise SystemExit('--toolchain requires a rustup toolchain name')
            toolchain = args[i + 1]
            i += 2
        elif a == '--cargo-home':
            if i + 1 >= len(args):
                raise SystemExit('--cargo-home requires a directory path')
            cargo_home = Path(args[i + 1])
            i += 2
        elif a == '--proof-out':
            if i + 1 >= len(args):
                raise SystemExit('--proof-out requires a directory path')
            proof_out = Path(args[i + 1])
            i += 2
        elif a == '--json':
            emit_json = True
            i += 1
        else:
            raise SystemExit(f'unknown argument: {a!r}')
    res = check_all(
        ROOT,
        rustdoc_json=rustdoc_path,
        run_rustdoc=run_rustdoc,
        toolchain=toolchain,
        cargo_home=cargo_home,
        proof_out=proof_out,
    )
    if emit_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        parts: list[str] = []
        if res['rustdoc_json_checked']:
            parts.append('rustdoc-json')
        parts.append('live-suites')
        if res['kernel_exports_checked']:
            parts.append('kernel-exports')
        mode = ' + '.join(parts)
        print(
            f"[public-coverage] PASS ({mode}): "
            f"{res['public_functions_and_methods']}/{res['public_functions_and_methods']} public functions/methods + "
            f"{res['concrete_trait_impls']}/{res['concrete_trait_impls']} concrete Prepared impls = "
            f"{res['total_public_items']}/{res['total_public_items']} (100.0%) verified across {len(res['by_suite'])} active suites."
        )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
