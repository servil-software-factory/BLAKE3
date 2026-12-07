// The contract's check, in a process of its own: a call before initialize()
// panics, in every build, saying what the caller must do. (Its first line
// names initialize, so tools/call_initialize.py leaves it as it is.)

#[test]
#[should_panic(expected = "call blake3_servil_core::initialize() once, before any other call")]
fn a_call_before_initialize_panics() {
    // Deliberately without initialize(): this test is the contract's check.
    blake3_servil_core::convenience::hash(b"");
}

#[test]
fn every_platform_constructor_before_initialize_panics() {
    use blake3_servil_core::__private::{Sme2Turn, has_sme2};
    // Hidden thread_support platform/turn accessors must enforce initialize()
    // so safe callers cannot query CPU features or take turns before the
    // self-test runs (`Platform` itself is crate-private; #460).
    let assert_panic_contains = |name: &str, expected: &str, f: fn()| {
        let err = std::panic::catch_unwind(f).expect_err(&format!("{name} must panic"));
        let msg = err.downcast_ref::<String>().map(String::as_str).or_else(|| err.downcast_ref::<&str>().copied()).unwrap_or("");
        assert!(msg.contains(expected), "{name} panicked with {msg:?}, expected {expected:?}");
    };
    assert_panic_contains("thread_support::has_sme2", "initialize()", || {
        let _ = has_sme2();
    });
    assert_panic_contains("thread_support::Sme2Turn::acquire", "initialize()", || {
        let _ = Sme2Turn::acquire();
    });
    // Empty counter ranges must validate bounds first, then enforce initialize()
    // on both the free function and `TreeHasher::hash_counter_range`.
    assert_panic_contains("empty hash_counter_range (invalid template)", "fit in one block", || {
        blake3_servil_core::throughput::hash_counter_range(blake3_servil_core::Mode::Plain, &[0u8; 65], 0, 0, &mut []);
    });
    assert_panic_contains("empty hash_counter_range (invalid word)", "out of bounds", || {
        blake3_servil_core::throughput::hash_counter_range(blake3_servil_core::Mode::Plain, &[0u8; 4], 1, 0, &mut []);
    });
    assert_panic_contains("empty hash_counter_range (valid)", "initialize()", || {
        blake3_servil_core::throughput::hash_counter_range(blake3_servil_core::Mode::Plain, &[0u8; 4], 0, 0, &mut []);
    });
    assert_panic_contains("empty TreeHasher::hash_counter_range (invalid template)", "fit in one block", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        tree.hash_counter_range(&[0u8; 65], 0, 0, &mut []);
    });
    assert_panic_contains("empty TreeHasher::hash_counter_range (invalid word)", "out of bounds", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        tree.hash_counter_range(&[0u8; 4], 1, 0, &mut []);
    });
    assert_panic_contains("empty TreeHasher::hash_counter_range (valid)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        tree.hash_counter_range(&[0u8; 4], 0, 0, &mut []);
    });
    // `TreeHasher::hash` must enforce initialize() on both its <= 64 B fast
    // path and its multi-block path (with or without `on_this_core()`).
    assert_panic_contains("TreeHasher::hash (<= 64 B)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        let _ = tree.hash(b"hello");
    });
    assert_panic_contains("TreeHasher::on_this_core().hash (<= 64 B)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain).on_this_core();
        let _ = tree.hash(&[0u8; 48]);
    });
    assert_panic_contains("TreeHasher::hash (> 64 B)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        let _ = tree.hash(&[0u8; 65]);
    });
    assert_panic_contains("TreeHasher::on_this_core().hash (> 64 B)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain).on_this_core();
        let _ = tree.hash(&[0u8; 65]);
    });
    // Chain APIs must validate lengths first, then enforce initialize() even on empty inputs.
    assert_panic_contains("empty hash_chains_32_trunc16 (mismatched)", "one 16-byte output", || {
        blake3_servil_core::throughput::hash_chains_32_trunc16(blake3_servil_core::Mode::Plain, &[[0u8; 32]], 0, &mut []);
    });
    assert_panic_contains("empty hash_chains_32_trunc16 (valid)", "initialize()", || {
        blake3_servil_core::throughput::hash_chains_32_trunc16(blake3_servil_core::Mode::Plain, &[], 0, &mut []);
    });
    assert_panic_contains("empty TreeHasher::hash_chains_32_trunc16 (valid)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        tree.hash_chains_32_trunc16(&[], 0, &mut []);
    });
    assert_panic_contains("empty hash_chains_varlen_32_trunc16 (mismatched)", "one step count", || {
        blake3_servil_core::throughput::hash_chains_varlen_32_trunc16(blake3_servil_core::Mode::Plain, &[[0u8; 32]], &[], &mut [[0u8; 16]]);
    });
    assert_panic_contains("empty hash_chains_varlen_32_trunc16 (valid)", "initialize()", || {
        blake3_servil_core::throughput::hash_chains_varlen_32_trunc16(blake3_servil_core::Mode::Plain, &[], &[], &mut []);
    });
    assert_panic_contains("empty TreeHasher::hash_chains_varlen_32_trunc16 (valid)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        tree.hash_chains_varlen_32_trunc16(&[], &[], &mut []);
    });
    assert_panic_contains("empty hash_counter_range_trunc16 (valid)", "initialize()", || {
        blake3_servil_core::throughput::hash_counter_range_trunc16(blake3_servil_core::Mode::Plain, &[0u8; 4], 0, 0, &mut []);
    });
    assert_panic_contains("empty TreeHasher::hash_counter_range_trunc16 (valid)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        tree.hash_counter_range_trunc16(&[0u8; 4], 0, 0, &mut []);
    });
    assert_panic_contains("empty find_counter_range (invalid template)", "fit in one block", || {
        let _ = blake3_servil_core::throughput::find_counter_range(blake3_servil_core::Mode::Plain, &[0u8; 65], 0, 0, 0, 0, 0, &mut []);
    });
    assert_panic_contains("empty find_counter_range (valid)", "initialize()", || {
        let _ = blake3_servil_core::throughput::find_counter_range(blake3_servil_core::Mode::Plain, &[0u8; 4], 0, 0, 0, 0, 0, &mut []);
    });
    assert_panic_contains("empty TreeHasher::find_counter_range (valid)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        let _ = tree.find_counter_range(&[0u8; 4], 0, 0, 0, 0, 0, &mut []);
    });
    assert_panic_contains("empty hash_merkle_path_16 (valid)", "initialize()", || {
        let _ = blake3_servil_core::throughput::hash_merkle_path_16(blake3_servil_core::Mode::Plain, &[0u8; 12], 0, 0, &[0u8; 16], &[]);
    });
    assert_panic_contains("empty TreeHasher::hash_merkle_path_16 (valid)", "initialize()", || {
        let tree = blake3_servil_core::throughput::TreeHasher::new(blake3_servil_core::Mode::Plain);
        let _ = tree.hash_merkle_path_16(&[0u8; 12], 0, 0, &[0u8; 16], &[]);
    });
}
