//! Trailing guard-page allocator suite for `blake3-servil-core` (Approved Default 4).
//!
//! Uses `tools/guard_alloc_common.rs` as `#[global_allocator]` so every heap
//! allocation sits right-aligned before a mapped `PROT_NONE` trailing guard
//! page (zero trailing slack when `size % align == 0`, including all `Vec<u8>`
//! buffers with exact capacity). Note that types with internal block/line
//! padding (such as `Packed`) still have logical padding before the allocation
//! end; this test targets exact-sized byte buffers and slice boundaries.
#![cfg(any(unix, target_os = "windows"))]

#[path = "common/golden.rs"]
mod golden;
#[path = "../tools/guard_alloc_common.rs"]
mod guard_alloc_common;

use blake3_servil_core::{Mode, convenience::Hasher, initialize, throughput::*};
use guard_alloc_common::{GuardAllocator, page_size, verify_guard_page_faults_on_overread};

#[global_allocator]
static ALLOC: GuardAllocator = GuardAllocator;

#[inline]
fn low_byte(v: usize) -> u8 {
    v.to_le_bytes()[0]
}

#[test]
fn guard_allocator_places_byte_buffers_flush_against_prot_none_page() {
    let ps = page_size();
    for len in [1usize, 13, 63, 64, 65, 1024, 16385] {
        let buf = vec![0xA5u8; len];
        let end = (buf.as_ptr() as usize) + buf.capacity();
        assert_eq!(end % ps, 0, "1-byte aligned buffer of len {len} must sit flush against trailing PROT_NONE page");
    }
    verify_guard_page_faults_on_overread("guard_allocator_places_byte_buffers_flush_against_prot_none_page");
}

#[test]
fn core_operations_never_overread_or_overwrite_under_guard_pages() {
    initialize();
    const KEY: [u8; 32] = [0x3Cu8; 32];
    let modes = [Mode::Plain, Mode::Keyed(&KEY), Mode::DeriveKey(&blake3_servil_core::ContextKey::new("guard-alloc-core-context"))];
    let lengths = [0usize, 1, 63, 64, 65, 1023, 1024, 1025, 2048, 4095, 4096, 4097, 16384, 16385, 32768, 65537];

    let mut g = golden::Golden::new("core_guard_alloc");
    for &mode in &modes {
        let tree = TreeHasher::new(mode);
        for &len in &lengths {
            let mut input = vec![0u8; len];
            for (i, b) in input.iter_mut().enumerate() {
                *b = low_byte(i.wrapping_mul(29) ^ (i >> 7));
            }
            // 1. Direct one-shot hash and streaming Hasher across split boundaries.
            let got = *blake3_servil_core::convenience::hash_with(mode, &input).as_bytes();
            g.add(&got);
            let mut h = Hasher::new(mode);
            let split = len / 3;
            h.update(&input[..split]);
            h.update(&input[split..]);
            assert_eq!(h.finalize().as_bytes(), &got, "stream len={len}");

            // 2. XOF OutputReader into exact-sized heap buffers (zero slack!).
            let mut xof = h.finalize_xof();
            for out_len in [1usize, 32, 63, 64, 65, 191, 513] {
                let mut out = vec![0u8; out_len];
                xof.set_position(0);
                xof.fill(&mut out);
                g.add(&out);
            }

            // 3. TreeHasher whole-message / subtree paths.
            if len > 1024 {
                let left_chunks = len.div_ceil(1024).next_power_of_two() / 2;
                let left_bytes = left_chunks * 1024;
                let level = left_chunks.trailing_zeros();
                let left = tree.subtree_cv(level, 0, &input[..left_bytes]);
                let right = tree.last_cv(left_chunks as u64, &input[left_bytes..]);
                assert_eq!(tree.root_hash(&left, &right, len as u64).as_bytes(), &got, "tree len={len}");
            }
        }
    }

    // 4. Grouped update_each / finalize_each / hash_each / Batch & Packed under guard pages.
    let mut hashers: Vec<Hasher> = (0..35).map(|i| Hasher::new(modes[i % 3])).collect();
    let payloads: Vec<Vec<u8>> = (0..35)
        .map(|i| {
            let n = lengths[i % lengths.len()];
            (0..n).map(|j| low_byte(i * 31 + j * 13)).collect()
        })
        .collect();
    let first_turn: Vec<(usize, &[u8])> = payloads.iter().enumerate().map(|(i, p)| (i, &p[..p.len() / 2])).collect();
    let second_turn: Vec<(usize, &[u8])> = payloads.iter().enumerate().map(|(i, p)| (i, &p[p.len() / 2..])).collect();
    update_each(&mut hashers, &first_turn);
    update_each(&mut hashers, &second_turn);
    let mut digests = vec![[0u8; 32]; hashers.len()];
    let mut refs: Vec<&mut Hasher> = hashers.iter_mut().collect();
    finalize_each(&mut refs, &mut digests);
    for d in &digests {
        g.add(d);
    }

    let block_payloads: Vec<(Vec<Block>, usize)> = payloads
        .iter()
        .map(|p| {
            let nblocks = p.len().div_ceil(64).max(1);
            let mut blocks = vec![Block::ZERO; nblocks];
            Block::bytes_mut(&mut blocks)[..p.len()].copy_from_slice(p);
            (blocks, p.len())
        })
        .collect();
    let items: Vec<blake3_servil_core::throughput::Blocks<'_>> =
        block_payloads.iter().map(|(b, l)| blake3_servil_core::throughput::Blocks::from_zero_padded(b.as_slice(), *l).unwrap()).collect();
    let mut each_out = vec![[0u8; 32]; items.len()];
    hash_each(Mode::Plain, &items, &mut each_out);
    let slice_items: Vec<&[u8]> = payloads.iter().map(Vec::as_slice).collect();
    let mut each_slices_out = vec![[0u8; 32]; slice_items.len()];
    blake3_servil_core::throughput::hash_each_slices(Mode::Plain, &slice_items, &mut each_slices_out);
    assert_eq!(each_slices_out, each_out);
    for d in &each_out {
        g.add(d);
    }

    let mut batch_storage = vec![Block::ZERO; 16 * 33];
    let batch = Batch::from_blocks_with(&mut batch_storage, 1024, |i, msg| {
        for (j, b) in msg.iter_mut().enumerate() {
            *b = low_byte(i * 19 + j);
        }
    });
    let mut batch_out = vec![[0u8; 32]; batch.len()];
    hash_many(Mode::Plain, &batch, &mut batch_out);
    for d in &batch_out {
        g.add(d);
    }
    let mut packed = vec![[0u8; 32]; 33];
    for (i, slot) in packed.iter_mut().enumerate() {
        *slot = core::array::from_fn(|j| low_byte(i * 19 + j));
    }
    let mut packed_out = vec![[0u8; 32]; packed.len()];
    hash_many(Mode::Plain, packed.as_slice(), &mut packed_out);
    for d in &packed_out {
        g.add(d);
    }

    // 5. Packed64 + counter-tweaked BLINCS-0x63 APIs under exact-sized trailing guard pages.
    let packed64: Vec<[u8; 64]> = (0..35).map(|i| core::array::from_fn(|j| low_byte(i * 23 + j * 7 + 1))).collect();
    let mut packed64_out32 = vec![[0u8; 32]; packed64.len()];
    hash_many(Mode::Plain, packed64.as_slice(), &mut packed64_out32);
    for d in &packed64_out32 {
        g.add(d);
    }
    g.check(0x072a2728228d865b);

    let comp = TreeHasher::new(Mode::Plain).compressor();
    let in16: Vec<[u8; 16]> = (0..35).map(|i| core::array::from_fn(|j| low_byte(i * 11 + j))).collect();
    let ctrs: Vec<u64> = (0..35).map(|i| 0x0001_0000_FFFF_FFF0u64 + u64::try_from(i).unwrap()).collect();
    let mut out16 = vec![[0u8; 16]; 35];
    comp.compress_many_at(&in16, &ctrs, &mut out16);
    for i in 0..35 {
        assert_eq!(out16[i], comp.compress_at(&in16[i], ctrs[i]).as_bytes()[..16], "tweak16 {i}");
    }
    let in32: Vec<[u8; 32]> = (0..35).map(|i| core::array::from_fn(|j| low_byte(i * 17 + j * 3))).collect();
    comp.compress_many_32_sequential(&in32, 0x0001_0000_FFFF_FFF8, &mut out16);
    for i in 0..35 {
        assert_eq!(out16[i], comp.compress_at(&in32[i], 0x0001_0000_FFFF_FFF8 + u64::try_from(i).unwrap()).as_bytes()[..16], "seq32 {i}");
    }
    comp.compress_chains_16(&in16, &ctrs, 3, &mut out16);
    comp.compress_chains_16_strided(&in16, 100, 16, 3, &mut out16);
    let mut out32 = vec![[0u8; 32]; 35];
    comp.compress_counter_range(&in16[0], 0x0001_0000_FFFF_FFF8, &mut out32);
    for i in 0..35 {
        assert_eq!(out32[i], *comp.compress_at(&in16[0], 0x0001_0000_FFFF_FFF8 + u64::try_from(i).unwrap()).as_bytes(), "range16 {i}");
    }
}
