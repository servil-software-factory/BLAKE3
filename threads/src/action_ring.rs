//! Single-publisher, multi-claimer atomic ticket ring for `Pipeline` actions.
//!
//! Used by `lanes::sources::Source` in production (on `core::sync::atomic`)
//! and compiled directly under `--cfg shuttle` in `tests/shuttle_source_ring.rs`
//! (on `shuttle::sync::atomic`) so Shuttle exercises the exact production
//! publish/claim wrap-around protocol without a hand-copied stand-in (M4).

use crate::action_ring_sync::{AtomicBool, AtomicPtr, AtomicU64, AtomicUsize, Ordering};

/// One action ticket in a `Source`'s ring buffer (24 B): the context pointer,
/// the encoded `ActionArg`, and the speculative local-cache wake hint.
pub(crate) struct Action {
    pub(crate) context: AtomicPtr<()>,
    pub(crate) arg: AtomicU64,
    pub(crate) near: AtomicBool,
    #[cfg(all(target_os = "windows", target_pointer_width = "64"))]
    pub(crate) confine_ccx: AtomicBool,
}

impl Action {
    pub(crate) fn empty() -> Self {
        Self {
            context: AtomicPtr::new(core::ptr::null_mut()),
            arg: AtomicU64::new(0),
            near: AtomicBool::new(false),
            #[cfg(all(target_os = "windows", target_pointer_width = "64"))]
            confine_ccx: AtomicBool::new(false),
        }
    }
}

/// Publish `args` in order into `actions` with a single `Release` store on
/// `published`. Panics if `args` would overwrite any ticket not yet claimed.
#[cfg(shuttle)]
pub(crate) fn publish_slice(actions: &[Action], published: &AtomicUsize, claimed: &AtomicUsize, context: *const (), args: &[u64], near: bool) {
    publish_slice_with_confine(actions, published, claimed, context, args, near, false);
}

/// Publish `args` in order into `actions` with a single `Release` store on
/// `published`, recording each ticket's per-action 64-bit Windows CCX
/// confinement policy (`confine_ccx`). Panics if `args` would overwrite any
/// ticket not yet claimed.
pub(crate) fn publish_slice_with_confine(
    actions: &[Action],
    published: &AtomicUsize,
    claimed: &AtomicUsize,
    context: *const (),
    args: &[u64],
    near: bool,
    confine_ccx: bool,
) {
    // Debug-only: internal pool entry; callers only publish non-empty job slices.
    debug_assert!(!args.is_empty());
    let p = published.load(Ordering::Relaxed);
    let next = p.checked_add(args.len()).expect("Source action ticket counter exhausted");
    let cap = actions.len();
    assert!(p - claimed.load(Ordering::Acquire) + args.len() <= cap, "a source's actions hold every item not yet taken");
    for (k, &arg) in args.iter().enumerate() {
        let slot = &actions[(p + k) % cap];
        slot.context.store(context as *mut (), Ordering::Relaxed);
        slot.arg.store(arg, Ordering::Relaxed);
        slot.near.store(near, Ordering::Relaxed);
        #[cfg(all(target_os = "windows", target_pointer_width = "64"))]
        slot.confine_ccx.store(confine_ccx, Ordering::Relaxed);
        #[cfg(not(all(target_os = "windows", target_pointer_width = "64")))]
        let _ = confine_ccx;
    }
    published.store(next, Ordering::Release);
}

/// Claim the next published action ticket, returning `(ticket_seq, context, arg)`.
/// Reads the slot speculatively before winning `claimed` with `AcqRel` CAS;
/// a slot cannot be overwritten until its ticket is claimed and the publisher
/// wraps `actions.len()` tickets later, so any winning CAS guarantees the
/// pre-read `(context, arg)` belonged to `ticket_seq`.
#[cfg(any(shuttle, not(all(target_os = "windows", target_pointer_width = "64"))))]
pub(crate) fn take_one(actions: &[Action], published: &AtomicUsize, claimed: &AtomicUsize) -> Option<(usize, *const (), u64)> {
    let mut c = claimed.load(Ordering::Acquire);
    let cap = actions.len();
    loop {
        let p = published.load(Ordering::Acquire);
        if c >= p {
            return None;
        }
        let slot = &actions[c % cap];
        let context = slot.context.load(Ordering::Relaxed) as *const ();
        let arg = slot.arg.load(Ordering::Relaxed);
        match claimed.compare_exchange_weak(c, c + 1, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return Some((c, context, arg)),
            Err(now) => c = now,
        }
    }
}

/// Claim the next published action ticket, returning `(ticket_seq, context,
/// arg, confine_ccx)` read before the winning `AcqRel` CAS.
#[cfg(all(target_os = "windows", target_pointer_width = "64"))]
pub(crate) fn take_one_win(actions: &[Action], published: &AtomicUsize, claimed: &AtomicUsize) -> Option<(usize, *const (), u64, bool)> {
    let mut c = claimed.load(Ordering::Acquire);
    let cap = actions.len();
    loop {
        let p = published.load(Ordering::Acquire);
        if c >= p {
            return None;
        }
        let slot = &actions[c % cap];
        let context = slot.context.load(Ordering::Relaxed) as *const ();
        let arg = slot.arg.load(Ordering::Relaxed);
        let confine_ccx = slot.confine_ccx.load(Ordering::Relaxed);
        match claimed.compare_exchange_weak(c, c + 1, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return Some((c, context, arg, confine_ccx)),
            Err(now) => c = now,
        }
    }
}
