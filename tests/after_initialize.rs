// The library as a program builds it (no cfg(test)): after initialize(),
// each kind of call gives official BLAKE3's digest. The unit tests run a
// build that initializes itself, and the test vectors are a crate of
// their own, so this is the suite's one look at the shipped paths.

use blake3_servil_core::{ContextKey, KEY_LEN, Mode, convenience};

#[test]
fn context_key_is_ffi_transparent() {
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct FfiMode {
        kind: u8,
        key: ContextKey,
    }

    #[deny(improper_ctypes_definitions)]
    extern "C" fn roundtrip(mode: FfiMode) -> FfiMode {
        mode
    }

    blake3_servil_core::initialize();
    assert_eq!(core::mem::size_of::<ContextKey>(), KEY_LEN);
    assert_eq!(core::mem::align_of::<ContextKey>(), core::mem::align_of::<[u8; KEY_LEN]>());
    let key = blake3_servil_core::throughput::context_key("ffi-transparent context key");
    let got = roundtrip(FfiMode { kind: 2, key });
    assert_eq!(got.kind, 2);
    assert_eq!(got.key, key);
    assert!(core::ptr::eq(got.key.as_bytes().as_ptr(), (&raw const got.key).cast::<u8>()));
    let via_key = convenience::hash_with(Mode::DeriveKeyWith(&got.key), b"payload");
    let via_ctx = convenience::hash_with(Mode::DeriveKey("ffi-transparent context key"), b"payload");
    assert_eq!(via_key, via_ctx);
}

#[test]
fn after_initialize_each_kind_of_call_hashes() {
    blake3_servil_core::initialize();
    let input: Vec<u8> = (0..5000u32).map(|i| (i % 251) as u8).collect();
    for len in [0, 1, 64, 1024, 1025, 5000] {
        let message = &input[..len];
        let want = *blake3::hash(message).as_bytes();
        assert_eq!(*convenience::hash(message).as_bytes(), want, "hash, {len} bytes");
        let mut hasher = convenience::Hasher::new(Mode::Plain, None);
        hasher.update(&message[..len / 2]).update(&message[len / 2..]);
        assert_eq!(*hasher.finalize().as_bytes(), want, "the Hasher, {len} bytes");
    }
    let key = [7u8; 32];
    assert_eq!(*convenience::hash_with(Mode::Keyed(&key), &input).as_bytes(), *blake3::keyed_hash(&key, &input).as_bytes(), "the keyed hash");
    {
        use blake3_servil_core::throughput::{self, Batch, Block};
        let mut storage = [Block::ZERO; 10];
        let batch = Batch::from_blocks_with(&mut storage, 100, |i, msg| {
            msg.copy_from_slice(&input[i * 100..(i + 1) * 100]);
        });
        let mut out = [[0u8; 32]; 5];
        throughput::hash_many(Mode::Plain, &batch, &mut out);
        for (i, digest) in out.iter().enumerate() {
            assert_eq!(*digest, *blake3::hash(&input[i * 100..(i + 1) * 100]).as_bytes(), "hash_many, message {i}");
        }
    }
}

#[test]
fn varlen_chain32_refills_distinct_prefixes_across_phases() {
    use blake3_servil_core::throughput;
    blake3_servil_core::initialize();

    // 48 chains with distinct 12-byte prefixes, wrapping u32 start steps,
    // zero-step slots, multiple Phase-1 refills, Phase-2 predicated steps,
    // and a Phase-3 lone outlier (steps = 45 > OUTLIER_GAP + 2nd-max).
    const N: usize = 48;
    let mut init = [[0u8; 32]; N];
    let mut steps = [0u32; N];
    for i in 0..N {
        for b in 0..12 {
            init[i][b] = ((i * 29 + b * 13 + 7) & 0xff) as u8;
        }
        let start_step = if i % 7 == 0 { u32::MAX - 2 } else { (i as u32).wrapping_mul(19) };
        init[i][12..16].copy_from_slice(&start_step.to_le_bytes());
        for b in 16..32 {
            init[i][b] = ((i * 41 + b * 5 + 3) & 0xff) as u8;
        }
        steps[i] = match i {
            0 => 45,              // Phase-3 lone outlier
            i if i % 9 == 0 => 0, // zero-step passthrough
            i => ((i * 5) % 11 + 1) as u32,
        };
    }

    let key = [0x5Au8; 32];
    for mode in [Mode::Plain, Mode::Keyed(&key)] {
        let mut got = [[0u8; 16]; N];
        throughput::hash_chains_varlen_32_trunc16(mode, &init, &steps, &mut got);
        for i in 0..N {
            let mut slot = init[i];
            for _ in 0..steps[i] {
                let digest = match mode {
                    Mode::Plain => blake3::hash(&slot),
                    Mode::Keyed(k) => blake3::keyed_hash(k, &slot),
                    _ => unreachable!(),
                };
                slot[16..32].copy_from_slice(&digest.as_bytes()[..16]);
                let s = u32::from_le_bytes([slot[12], slot[13], slot[14], slot[15]]).wrapping_add(1);
                slot[12..16].copy_from_slice(&s.to_le_bytes());
            }
            assert_eq!(got[i], slot[16..32], "chain {i} (steps={}) mismatch", steps[i]);
        }
    }
}

#[test]
fn fixed_and_varlen_chain32_across_9lane_hybrid_boundaries() {
    use blake3_servil_core::throughput;
    blake3_servil_core::initialize();

    let mut init = [[0u8; 32]; 128];
    for (i, slot) in init.iter_mut().enumerate() {
        for b in 0..12 {
            slot[b] = ((i * 23 + b * 11 + 5) & 0xff) as u8;
        }
        let start = if i % 9 == 0 { u32::MAX - 1 } else { (i as u32).wrapping_mul(13) };
        slot[12..16].copy_from_slice(&start.to_le_bytes());
        for b in 16..32 {
            slot[b] = ((i * 37 + b * 7 + 1) & 0xff) as u8;
        }
    }

    let ref_chain = |mut slot: [u8; 32], steps: u32| -> [u8; 16] {
        for _ in 0..steps {
            let d = blake3::hash(&slot);
            slot[16..32].copy_from_slice(&d.as_bytes()[..16]);
            let s = u32::from_le_bytes([slot[12], slot[13], slot[14], slot[15]]).wrapping_add(1);
            slot[12..16].copy_from_slice(&s.to_le_bytes());
        }
        slot[16..32].try_into().unwrap()
    };

    for &n in &[8usize, 9, 10, 16, 17, 18, 32, 64, 128] {
        let mut got = vec![[0u8; 16]; n];
        throughput::hash_chains_32_trunc16(Mode::Plain, &init[..n], 5, &mut got);
        for i in 0..n {
            assert_eq!(got[i], ref_chain(init[i], 5), "fixed n={n} lane={i}");
        }

        let steps: Vec<u32> = (0..n).map(|i| if i % 11 == 0 { 0 } else { ((i * 7) % 13 + 1) as u32 }).collect();
        throughput::hash_chains_varlen_32_trunc16(Mode::Plain, &init[..n], &steps, &mut got);
        for i in 0..n {
            assert_eq!(got[i], ref_chain(init[i], steps[i]), "varlen n={n} lane={i}");
        }
    }
}
