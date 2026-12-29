//! Production-library integration tests for `initialize()` publication.
//!
//! Links the shipped library where observing an unpublished `DETECTED == 0`
//! panics immediately.

#[path = "common/golden.rs"]
mod golden;

#[test]
fn fast_path_initialize_publishes_platform_to_preexisting_worker() {
    use core::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    // Empty `finalize_each` must return cleanly even before `initialize()`.
    blake3_servil_core::throughput::finalize_each::<blake3_servil_core::convenience::Hasher>(&mut [], &mut []);

    let expected = blake3_servil_core::Hash::from_bytes(golden::from_hex("d87dcd315bacdc43adb7b58593307983c09285723089bb019adfb3683b3708fa"));
    let worker_ready = Arc::new(AtomicBool::new(false));
    let init_done = Arc::new(AtomicBool::new(false));

    let wr = Arc::clone(&worker_ready);
    let id = Arc::clone(&init_done);
    let handle = std::thread::spawn(move || {
        wr.store(true, Ordering::Release);
        // Wait with Acquire on the caller-side handoff flag, then call
        // `initialize()` on a preexisting worker thread, verifying it observes
        // the published platform without panicking.
        while !id.load(Ordering::Acquire) {
            core::hint::spin_loop();
        }
        blake3_servil_core::initialize();
        let got = blake3_servil_core::convenience::hash(b"fast-path-publication");
        assert_eq!(got.as_bytes(), expected.as_bytes());
    });

    while !worker_ready.load(Ordering::Acquire) {
        std::thread::yield_now();
    }
    blake3_servil_core::initialize();
    init_done.store(true, Ordering::Release);
    handle.join().expect("preexisting worker must observe published Platform after fast-path initialize()");
}
