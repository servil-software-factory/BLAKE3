//! RISC-V Tier 2 output backend (#598): no independent output lanes yet;
//! tests and dispatch treat width 0 as "always serial".

// The dispatch callers of these interface functions are compiled only on
// x86-64/AArch64 today; the stubs keep the per-arch `ffi_output` interface
// identical so dispatch code stays arch-uniform.
#![allow(dead_code)]

use crate::platform::Platform;

pub(crate) fn lanes(_platform: Platform) -> usize {
    0
}

pub(crate) fn entry() -> *const () {
    core::ptr::null()
}

pub(crate) fn entry8() -> *const () {
    core::ptr::null()
}

pub(crate) fn entry_chunks_keyed() -> *const () {
    core::ptr::null()
}
