//! SME2 thread park announcement and source-slot visibility scan.
//!
//! Besides `aligned.rs`, nothing here names the rest of the crate, so
//! `tools/check-waker-order.py` compiles this exact file directly with
//! `rustc --target aarch64-apple-darwin` without parsing Rust in Python.

use core::sync::atomic::{AtomicBool, AtomicPtr, AtomicU64, AtomicUsize, Ordering, fence};
use std::sync::OnceLock;
use std::thread;

use super::aligned::Aligned128;

/// Sources registered at once. A stream or a job that finds none free
/// is hashed on its own thread.
pub(crate) const SLOTS: usize = 64;

/// A registered source's wait-visibility fields (`published`, `claimed`, and
/// whether it carries stream/pipeline tasks).
pub(crate) trait SourceWait: Sync + 'static {
    fn carries_tasks(&self) -> bool;
    fn published(&self) -> &AtomicUsize;
    fn claimed(&self) -> &AtomicUsize;

    #[inline(always)]
    fn waiting(&self) -> usize {
        self.published().load(Ordering::Acquire).saturating_sub(self.claimed().load(Ordering::Acquire))
    }
}

/// Fixed-capacity registry of `'static` sources scanned by workers and the SME2 thread.
pub(crate) struct SlotRegistry<S: Sync + 'static> {
    registered: [AtomicPtr<S>; SLOTS],
    active: Aligned128<AtomicU64>,
}

impl<S: Sync + 'static> SlotRegistry<S> {
    pub(crate) const fn new() -> Self {
        Self { registered: [const { AtomicPtr::new(core::ptr::null_mut()) }; SLOTS], active: Aligned128(AtomicU64::new(0)) }
    }

    pub(crate) fn register(&self, source: &'static S) -> Option<usize> {
        self.register_from(source, 0)
    }

    /// Register `source` starting right after the highest active slot (or at 0
    /// when idle), so a fast caller finishing a one-shot job (`Work::Each`)
    /// enqueues behind an older waiting caller instead of reclaiming slot 0
    /// ahead of it under `TURN = 16`, without disturbing lowest-slot-first
    /// cache locality for multi-level `MerkleTree` (`Work::Messages`) callers.
    pub(crate) fn register_fifo(&self, source: &'static S) -> Option<usize> {
        let active = self.active.0.load(Ordering::Relaxed);
        let start = if active == 0 { 0 } else { (SLOTS - active.leading_zeros() as usize) % SLOTS };
        self.register_from(source, start)
    }

    fn register_from(&self, source: &'static S, start: usize) -> Option<usize> {
        let ptr = source as *const S as *mut S;
        let slot = (0..SLOTS)
            .map(|offset| (start + offset) % SLOTS)
            .find(|&i| self.registered[i].compare_exchange(core::ptr::null_mut(), ptr, Ordering::SeqCst, Ordering::Relaxed).is_ok())?;
        self.active.0.fetch_or(1 << slot, Ordering::SeqCst);
        Some(slot)
    }

    pub(crate) fn unregister(&self, slot: usize) {
        self.active.0.fetch_and(!(1 << slot), Ordering::SeqCst);
        self.registered[slot].store(core::ptr::null_mut(), Ordering::SeqCst);
    }

    #[cfg(test)]
    pub(crate) fn is_active(&self, slot: usize) -> bool {
        self.active.0.load(Ordering::SeqCst) & (1 << slot) != 0
    }

    #[cfg(test)]
    pub(crate) fn is_registered(&self, slot: usize) -> bool {
        !self.registered[slot].load(Ordering::SeqCst).is_null()
    }

    /// The slot of the first registered source for which `f` says yes, in
    /// a walk of the slots from `start` up and then of those below it.
    #[inline(always)]
    pub(crate) fn find_from(&self, start: usize, mut f: impl FnMut(&'static S) -> bool) -> Option<usize> {
        let mut active = self.active.0.load(Ordering::SeqCst).rotate_right(u32::try_from(start).expect("start fits in u32"));
        while active != 0 {
            let slot = (active.trailing_zeros() as usize + start) % SLOTS;
            active &= active - 1;
            let ptr = self.registered[slot].load(Ordering::Acquire);
            // Sound: `S: Sync` and every non-null slot entry was registered from `&'static S` and never freed.
            if !ptr.is_null() && f(unsafe { &*ptr }) {
                return Some(slot);
            }
        }
        None
    }

    #[inline(always)]
    pub(crate) fn find(&self, f: impl FnMut(&'static S) -> bool) -> bool {
        self.find_from(0, f).is_some()
    }

    /// Whether any registered source has work waiting (`streams`: any stream or pipeline).
    #[inline(always)]
    pub(crate) fn visible(&self, streams: bool) -> bool
    where
        S: SourceWait,
    {
        self.find(|source| (!streams || source.carries_tasks()) && source.waiting() > 0)
    }
}

/// The SME2 thread's park state and SeqCst-fenced visibility re-check.
pub(crate) struct Sme2Park {
    thread: OnceLock<thread::Thread>,
    parked: AtomicBool,
}

impl Sme2Park {
    pub(crate) const fn new() -> Self {
        Self { thread: OnceLock::new(), parked: AtomicBool::new(false) }
    }

    pub(crate) fn set_thread(&self, current: thread::Thread) {
        assert!(self.thread.set(current).is_ok(), "one SME2 thread");
    }

    pub(crate) fn is_parked(&self) -> bool {
        self.parked.load(Ordering::SeqCst)
    }

    #[inline(always)]
    pub(crate) fn wake(&self) {
        if self.parked.swap(false, Ordering::SeqCst) {
            if let Some(thread) = self.thread.get() {
                thread.unpark();
            }
        }
    }

    /// Announce parked, fence SeqCst against RCpc Acquire loads, and re-check
    /// `registry.visible(true)`. Returns `true` if work became visible (after
    /// clearing the parked flag).
    #[inline(always)]
    pub(crate) fn announce_then_recheck<S: SourceWait>(&self, registry: &SlotRegistry<S>) -> bool {
        self.parked.store(true, Ordering::SeqCst);
        fence(Ordering::SeqCst);
        if registry.visible(true) {
            self.parked.store(false, Ordering::SeqCst);
            return true;
        }
        false
    }

    /// Park as a worker does: the flag, one more look, the token.
    pub(crate) fn park_unless_visible<S: SourceWait>(&self, registry: &SlotRegistry<S>) {
        if self.announce_then_recheck(registry) {
            return;
        }
        while self.parked.load(Ordering::SeqCst) {
            thread::park();
        }
    }
}
