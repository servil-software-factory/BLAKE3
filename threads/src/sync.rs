//! Standard-library concurrency primitives shared across the Shuttle-tested
//! concurrency modules (`action_ring`, `finish`, `park`, `waker`, `pipeline`).
//!
//! Each `tests/shuttle_*.rs` harness compiles the corresponding production
//! source file beside its own Shuttle-backed `*_sync` module so model checking
//! exercises the exact production code with zero copy drift. Keeping the
//! five thin scoped re-export submodules here deduplicates `SeqAtomicUsize`,
//! `SeqAtomicU64`, and `seq_fence()` while preserving the compile-time
//! `SeqCst`-only boundary (`finish`, `park`, and `waker` cannot import
//! `Ordering`).

use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering, fence};

pub(crate) struct SeqAtomicUsize(AtomicUsize);
impl SeqAtomicUsize {
    #[inline(always)]
    pub(crate) fn new(v: usize) -> Self {
        Self(AtomicUsize::new(v))
    }
    #[inline(always)]
    pub(crate) fn load(&self) -> usize {
        self.0.load(Ordering::SeqCst)
    }
    #[inline(always)]
    pub(crate) fn store(&self, v: usize) {
        self.0.store(v, Ordering::SeqCst);
    }
    #[inline(always)]
    pub(crate) fn fetch_add(&self, v: usize) -> usize {
        self.0.fetch_add(v, Ordering::SeqCst)
    }
    #[inline(always)]
    pub(crate) fn fetch_or(&self, v: usize) -> usize {
        self.0.fetch_or(v, Ordering::SeqCst)
    }
    #[inline(always)]
    pub(crate) fn fetch_and(&self, v: usize) -> usize {
        self.0.fetch_and(v, Ordering::SeqCst)
    }
    #[inline(always)]
    pub(crate) fn compare_exchange(&self, cur: usize, new: usize) -> Result<usize, usize> {
        self.0.compare_exchange(cur, new, Ordering::SeqCst, Ordering::SeqCst)
    }
}

pub(crate) struct SeqAtomicU64(AtomicU64);
impl SeqAtomicU64 {
    #[inline(always)]
    pub(crate) fn new(v: u64) -> Self {
        Self(AtomicU64::new(v))
    }
    #[inline(always)]
    pub(crate) fn load(&self) -> u64 {
        self.0.load(Ordering::SeqCst)
    }
    #[cfg(test)]
    #[inline(always)]
    pub(crate) fn store(&self, v: u64) {
        self.0.store(v, Ordering::SeqCst);
    }
    #[cfg(any(target_os = "linux", all(target_os = "windows", target_pointer_width = "64"), test))]
    #[inline(always)]
    pub(crate) fn swap(&self, v: u64) -> u64 {
        self.0.swap(v, Ordering::SeqCst)
    }
    #[inline(always)]
    pub(crate) fn fetch_or(&self, v: u64) -> u64 {
        self.0.fetch_or(v, Ordering::SeqCst)
    }
    #[inline(always)]
    pub(crate) fn fetch_and(&self, v: u64) -> u64 {
        self.0.fetch_and(v, Ordering::SeqCst)
    }
    #[inline(always)]
    pub(crate) fn compare_exchange(&self, cur: u64, new: u64) -> Result<u64, u64> {
        self.0.compare_exchange(cur, new, Ordering::SeqCst, Ordering::SeqCst)
    }
}

#[inline(always)]
pub(crate) fn seq_fence() {
    fence(Ordering::SeqCst);
}

/// Primitives for `src/action_ring.rs` (Shuttle harness: `tests/shuttle_source_ring.rs`).
pub(crate) mod action_ring_sync {
    pub use core::sync::atomic::{AtomicBool, AtomicPtr, AtomicU64, AtomicUsize, Ordering};
}

/// Primitives for `src/finish.rs` (Shuttle harness: `tests/shuttle_finish.rs`).
/// Omits `Ordering` so every atomic op inside `finish.rs` is `SeqCst` at compile time.
pub(crate) mod finish_sync {
    pub(crate) use super::SeqAtomicUsize;
    pub use std::sync::Mutex;
    pub use std::sync::atomic::AtomicUsize;
    use std::sync::atomic::Ordering;
    pub use std::thread;

    #[inline(always)]
    pub fn load_seqcst(a: &AtomicUsize) -> usize {
        a.load(Ordering::SeqCst)
    }

    #[cfg(test)]
    #[inline(always)]
    pub fn store_seqcst(a: &AtomicUsize, v: usize) {
        a.store(v, Ordering::SeqCst);
    }
}

/// Primitives for `src/park.rs` (Shuttle harness: `tests/shuttle_park.rs`).
/// Omits `Ordering` so every atomic op inside `park.rs` is `SeqCst` at compile time.
pub(crate) mod park_sync {
    pub(crate) use super::{SeqAtomicU64, seq_fence};
    pub use std::sync::OnceLock;
    pub use std::thread;
}

/// Primitives for `src/waker.rs` (Shuttle harness: `tests/shuttle_waker.rs`).
/// Omits `Ordering` so every atomic op inside `waker.rs` is `SeqCst` at compile time.
pub(crate) mod waker_sync {
    pub(crate) use super::{SeqAtomicUsize, seq_fence};
    pub use core::cell::UnsafeCell;

    #[inline(always)]
    pub fn spin() {
        core::hint::spin_loop();
    }
    #[cold]
    pub fn fail_stop() -> ! {
        blake3_servil_core::__private::fail_stop()
    }
    #[inline(always)]
    pub unsafe fn with_mut<T, R>(cell: &UnsafeCell<T>, f: impl FnOnce(&mut T) -> R) -> R {
        // Sound: caller's safety contract guarantees exclusive access to `cell`.
        f(unsafe { &mut *cell.get() })
    }
}

/// Primitives for `src/pipeline.rs` (Shuttle harness: `tests/shuttle_pipeline.rs`).
pub(crate) mod pipeline_sync {
    pub use core::cell::UnsafeCell;
    pub use std::sync::Mutex;
    pub use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
    pub use std::thread;
    pub use std::thread_local;
    /// A static for the life of the process. (The model's is for one run.)
    macro_rules! process_static {
        ($(#[$attribute:meta])* static $name:ident: $kind:ty = $first:expr;) => {
            $(#[$attribute])*
            static $name: $kind = $first;
        };
    }
    pub(crate) use process_static;
    macro_rules! register_storage {
        ($st:expr) => {};
    }
    pub(crate) use register_storage;
    macro_rules! retire_storage {
        ($st:expr) => {{
            // Sound: caller released the final holder reference; free cleanly.
            unsafe { drop(Box::from_raw($st)) };
        }};
    }
    pub(crate) use retire_storage;

    #[repr(transparent)]
    pub(crate) struct SlotRef<T: 'static>(&'static T);
    impl<T: 'static> SlotRef<T> {
        #[inline(always)]
        pub(crate) fn new(r: &'static T) -> Self {
            Self(r)
        }
        #[inline(always)]
        pub(crate) fn get(&self) -> &'static T {
            self.0
        }
        #[inline(always)]
        pub(crate) fn poison(&self) {}
    }
}
