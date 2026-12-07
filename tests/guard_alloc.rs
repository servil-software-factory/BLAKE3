//! Trailing guard-page allocator suite for `blake3-servil-core` (Approved Default 4).
//!
//! Uses `tools/guard_alloc_common.rs` as `#[global_allocator]` so every heap
//! allocation sits right-aligned before a mapped `PROT_NONE` trailing guard
//! page (zero trailing slack when `size % align == 0`, including all `Vec<u8>`
//! buffers with exact capacity). Note that types with internal block/line
//! padding (such as `Packed`) still have logical padding before the allocation
//! end; this test targets exact-sized byte buffers and slice boundaries.
#![cfg(unix)]

#[path = "../tools/guard_alloc_common.rs"]
mod guard_alloc_common;

use blake3_servil_core::{Mode, convenience::Hasher, initialize, throughput::*};
use guard_alloc_common::{GuardAllocator, page_size, verify_guard_page_faults_on_overread};

#[global_allocator]
static ALLOC: GuardAllocator = GuardAllocator;

fn official(mode: Mode<'static>, bytes: &[u8]) -> [u8; 32] {
    match mode {
        Mode::Plain => *blake3::hash(bytes).as_bytes(),
        Mode::Keyed(k) => *blake3::keyed_hash(k, bytes).as_bytes(),
        Mode::DeriveKey(ctx) => blake3::derive_key(ctx, bytes),
        _ => unreachable!(),
    }
}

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
    verify_guard_page_faults_on_overread();
}

#[test]
fn core_operations_never_overread_or_overwrite_under_guard_pages() {
    initialize();
    const KEY: [u8; 32] = [0x3Cu8; 32];
    let modes = [Mode::Plain, Mode::Keyed(&KEY), Mode::DeriveKey("guard-alloc-core-context")];
    let lengths = [0usize, 1, 63, 64, 65, 1023, 1024, 1025, 2048, 4095, 4096, 4097, 16384, 16385, 32768, 65537];

    for &mode in &modes {
        let tree = TreeHasher::new(mode);
        for &len in &lengths {
            let mut input = vec![0u8; len];
            for (i, b) in input.iter_mut().enumerate() {
                *b = low_byte(i.wrapping_mul(29) ^ (i >> 7));
            }
            let want = official(mode, &input);

            // 1. Direct one-shot hash and streaming Hasher across split boundaries.
            assert_eq!(blake3_servil_core::convenience::hash_with(mode, &input).as_bytes(), &want, "oneshot len={len}");
            let mut h = Hasher::new(mode, Some(len as u64));
            let split = len / 3;
            h.update(&input[..split]);
            h.update(&input[split..]);
            assert_eq!(h.finalize().as_bytes(), &want, "stream len={len}");

            // 2. XOF OutputReader into exact-sized heap buffers (zero slack!).
            let mut xof = h.finalize_xof();
            for out_len in [1usize, 32, 63, 64, 65, 191, 513] {
                let mut out = vec![0u8; out_len];
                xof.set_position(0);
                xof.fill(&mut out);
                let mut ref_h = match mode {
                    Mode::Plain => blake3::Hasher::new(),
                    Mode::Keyed(k) => blake3::Hasher::new_keyed(k),
                    Mode::DeriveKey(c) => blake3::Hasher::new_derive_key(c),
                    _ => unreachable!(),
                };
                ref_h.update(&input);
                let mut ref_out = vec![0u8; out_len];
                ref_h.finalize_xof().fill(&mut ref_out);
                assert_eq!(out, ref_out, "xof len={len} out={out_len}");
            }

            // 3. TreeHasher whole-message / subtree paths.
            if len > 1024 {
                let left_chunks = len.div_ceil(1024).next_power_of_two() / 2;
                let left_bytes = left_chunks * 1024;
                let level = left_chunks.trailing_zeros();
                let left = tree.subtree_cv(level, 0, &input[..left_bytes]);
                let right = tree.last_cv(left_chunks as u64, &input[left_bytes..]);
                assert_eq!(tree.root_hash(&left, &right, len as u64).as_bytes(), &want, "tree len={len}");
            }
        }
    }

    // 4. Grouped update_each / finalize_each / hash_each / Batch & Packed under guard pages.
    let mut hashers: Vec<Hasher> = (0..35).map(|i| Hasher::new(modes[i % 3], None)).collect();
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
    let which: Vec<usize> = (0..hashers.len()).collect();
    let mut digests = vec![[0u8; 32]; hashers.len()];
    finalize_each(&mut hashers, &which, &mut digests);
    for (i, d) in digests.iter().enumerate() {
        assert_eq!(d, &official(modes[i % 3], &payloads[i]), "finalize_each {i}");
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
    let items: Vec<(&[Block], usize)> = block_payloads.iter().map(|(b, l)| (b.as_slice(), *l)).collect();
    let mut each_out = vec![[0u8; 32]; items.len()];
    hash_each(Mode::Plain, &items, &mut each_out);
    for (i, d) in each_out.iter().enumerate() {
        assert_eq!(d, &official(Mode::Plain, &payloads[i]), "hash_each {i}");
    }

    let mut batch_storage = vec![Block::ZERO; 16 * 33];
    let batch = Batch::from_blocks_with(&mut batch_storage, 1024, |i, msg| {
        for (j, b) in msg.iter_mut().enumerate() {
            *b = low_byte(i * 19 + j);
        }
    });
    let mut batch_out = vec![[0u8; 32]; batch.len()];
    hash_many(Mode::Plain, &batch, &mut batch_out);
    for i in 0..batch.len() {
        let expected: Vec<u8> = (0..1024).map(|j| low_byte(i * 19 + j)).collect();
        assert_eq!(batch_out[i], official(Mode::Plain, &expected), "batch {i}");
    }
    let mut packed = vec![[0u8; 32]; 33];
    for i in 0..33 {
        let expected: [u8; 32] = core::array::from_fn(|j| low_byte(i * 19 + j));
        packed[i].copy_from_slice(&expected);
    }
    let mut packed_out = vec![[0u8; 32]; packed.len()];
    hash_many(Mode::Plain, packed.as_slice(), &mut packed_out);
    for i in 0..packed.len() {
        let expected: [u8; 32] = core::array::from_fn(|j| low_byte(i * 19 + j));
        assert_eq!(packed_out[i], official(Mode::Plain, &expected), "packed {i}");
    }

    // 5. 0.16.0 BLINCS/packed64/merkle/chain/pairs/counter APIs under exact-sized trailing guard pages.
    let packed64: Vec<[u8; 64]> = (0..35).map(|i| core::array::from_fn(|j| low_byte(i * 23 + j * 7 + 1))).collect();
    let mut packed64_out32 = vec![[0u8; 32]; packed64.len()];
    let mut packed64_out16 = vec![[0u8; 16]; packed64.len()];
    hash_many(Mode::Plain, packed64.as_slice(), &mut packed64_out32);
    hash_many_trunc16(Mode::Plain, packed64.as_slice(), &mut packed64_out16);
    for (i, msg) in packed64.iter().enumerate() {
        let want = official(Mode::Plain, msg);
        assert_eq!(packed64_out32[i], want, "packed64 full32 {i}");
        assert_eq!(packed64_out16[i], want[..16], "packed64 trunc16 {i}");
    }

    let pfx = *b"guard-pfx-01";
    let children: Vec<[u8; 16]> = (0..70).map(|i| core::array::from_fn(|j| low_byte(i * 11 + j))).collect();
    let mut parents = vec![[0u8; 16]; 35];
    hash_pairs_16_trunc16(Mode::Plain, &pfx, 100, &children, &mut parents);
    for i in 0..parents.len() {
        let mut msg = [0u8; 48];
        msg[..12].copy_from_slice(&pfx);
        msg[12..16].copy_from_slice(&(100u32 + u32::try_from(i).unwrap()).to_le_bytes());
        msg[16..32].copy_from_slice(&children[2 * i]);
        msg[32..48].copy_from_slice(&children[2 * i + 1]);
        assert_eq!(parents[i], official(Mode::Plain, &msg)[..16], "pairs16 {i}");
    }

    let sibs: Vec<[u8; 16]> = (0..14).map(|i| core::array::from_fn(|j| low_byte(i * 41 + j + 3))).collect();
    let leaf: [u8; 16] = core::array::from_fn(|j| low_byte(j * 5 + 9));
    let got_root = hash_merkle_path_16(Mode::Plain, &pfx, 0, 0x2A5D, &leaf, &sibs);
    let mut want_node = leaf;
    let mut idx = 0x2A5Du64;
    for (h, sib) in sibs.iter().enumerate() {
        let swap = (idx & 1) != 0;
        idx >>= 1;
        let mut msg = [0u8; 48];
        msg[..12].copy_from_slice(&pfx);
        msg[3] = low_byte(h);
        msg[12..16].copy_from_slice(&u32::try_from(idx).unwrap().to_le_bytes());
        if swap {
            msg[16..32].copy_from_slice(sib);
            msg[32..48].copy_from_slice(&want_node);
        } else {
            msg[16..32].copy_from_slice(&want_node);
            msg[32..48].copy_from_slice(sib);
        }
        want_node.copy_from_slice(&official(Mode::Plain, &msg)[..16]);
    }
    assert_eq!(got_root, want_node, "merkle_path_16");

    let chains: Vec<[u8; 32]> = (0..35).map(|i| core::array::from_fn(|j| low_byte(i * 17 + j * 3))).collect();
    let mut chain_fixed = vec![[0u8; 16]; chains.len()];
    let mut chain_varlen = vec![[0u8; 16]; chains.len()];
    let steps: Vec<u32> = (0..chains.len()).map(|i| u32::try_from(i % 7).unwrap()).collect();
    hash_chains_32_trunc16(Mode::Plain, &chains, 3, &mut chain_fixed);
    hash_chains_varlen_32_trunc16(Mode::Plain, &chains, &steps, &mut chain_varlen);
    for (i, init) in chains.iter().enumerate() {
        let advance = |n: u32| {
            let mut slot = *init;
            let mut st = u32::from_le_bytes([slot[12], slot[13], slot[14], slot[15]]);
            for _ in 0..n {
                slot[12..16].copy_from_slice(&st.to_le_bytes());
                let d = official(Mode::Plain, &slot);
                slot[16..32].copy_from_slice(&d[..16]);
                st = st.wrapping_add(1);
            }
            let mut out = [0u8; 16];
            out.copy_from_slice(&slot[16..32]);
            out
        };
        assert_eq!(chain_fixed[i], advance(3), "chain_fixed {i}");
        assert_eq!(chain_varlen[i], advance(steps[i]), "chain_varlen {i}");
    }

    let mut tmpl = [0u8; 36];
    tmpl[..12].copy_from_slice(&pfx);
    let mut ctr_out = vec![[0u8; 16]; 35];
    hash_counter_range_trunc16(Mode::Plain, &tmpl, 3, 50, &mut ctr_out);
    for (i, got) in ctr_out.iter().enumerate() {
        let mut msg = tmpl;
        msg[12..16].copy_from_slice(&(50u32 + u32::try_from(i).unwrap()).to_le_bytes());
        assert_eq!(*got, official(Mode::Plain, &msg)[..16], "counter_trunc16 {i}");
    }
}
