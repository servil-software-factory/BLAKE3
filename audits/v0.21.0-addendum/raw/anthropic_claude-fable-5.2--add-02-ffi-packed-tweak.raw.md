**No confirmed Critical, High or Medium defects in this delta partition.** I found three Low-severity robustness items, listed below. Nothing was compiled or run; line numbers are post-image, derived from the hunk headers.

One limit on that verdict: the six new assembly kernels declared at `src/ffi_packed.rs:1256-1261` are not in this diff. Every new `unsafe` block is sound only if those kernels read and write exactly the lane counts the Rust side assumes.

## What I checked and found clean

- **Bounds on overlap windows.** Every new subtraction is guarded: `total - 16` by `groups > 0` (`ffi_packed.rs:317`), `outputs.len() - 16` by the h19 success (`:676`), `total - 4` and `total - 11` by `done > 0` (`:801`, `:833`), `n - 4` by `n >= 6` (`:902`), `total - 32` by `done > 0` (`:375`), and `seg_len - 16` by `done >= 16` (`ffi_tweak.rs:124`).
- **Overlap idempotence.** All overlapped kernels read from a slice that is borrow-disjoint from `outputs`, so recomputed lanes write identical bytes. The start offset is applied consistently to input, output and counters in every changed closure.
- **Dispatch ladders.** I hand-traced every case in both new mock dispatch tests against the visible code, and the listed counts in the SME2 integration tests against the visible ladder logic; all match.
- **`compress_one_at_le32`.** The pad buffer outlives the pointer, and an oversized input in release would hit a safe slice panic, not UB.
- **x86 `rem == 16` overlap.** The pad path is still reached only with `done == 0`; the updated test predicate is consistent.
- **Key/data dependence.** All new branching depends on lengths and counts only.

## Low-severity findings

### 1. h19 tail skips the NEON fallback when the overlap retry declines

- **Location:** `src/ffi_packed.rs:694-696`
- **Quote:** `if rem < 16 { return done; }`
- **Trigger:** SME2 platform, `len == 64`, count ≥ 76 with a post-h19 remainder of 3..=15, and the second `blake3_servil_sme2_packed_tweak64` call returns `svl != 16`.
- **Effect:** up to 15 lanes are handed back to the caller's scalar loop instead of the NEON 11-lane path. This is slower, not wrong, assuming callers finish any remainder. The trigger is practically unreachable, since the h19 kernel has just returned 16.
- **Inconsistency:** the sibling ladder deliberately avoids this. Its test comment at `ffi_tweak.rs` says "must NOT skip NEON fallback".
- **Fix:** return only when `rem < NEON_TWEAK_PAD_MIN`; otherwise fall through to `run_packed_aarch64`, as the old code did.

### 2. The `platform` argument is now ignored on two AArch64 paths

- **Location:** `src/ffi_packed.rs:606-610` and `:652-654`
- **Quotes:** `let _ = platform;` and `if !matches!(platform, Platform::SME2) || outputs.len() < 16 { return hash_packed_tweak_neon::<OUT>(…) }`
- **Trigger:** any non-NEON, non-SME2 `Platform` value on AArch64. I cannot see the enum, but the surviving gate at `:325` (`matches!(platform, Platform::NEON | Platform::SME2)`) implies one exists. With it, `compress_one_at` on a ≤32-byte input, or `hash_packed_tweak_groups` with ≥3 lanes, now runs NEON assembly. Before, the tweak path did nothing and the scalar path honoured `platform`.
- **Effect:** not a memory-safety issue where NEON is baseline. It does silently defeat a portable override, and any portable-versus-SIMD differential test.
- **Fix:** gate both shortcuts on `matches!(platform, Platform::NEON | Platform::SME2)`.

### 3. `hash_one_block_x4_aarch64` does not enforce its zero-padding precondition

- **Location:** `src/ffi_packed.rs:878-917`, scalar lane at `:897-900`
- **Quote:** `outputs[last] = *crate::hash_one_block_root(&messages[last * crate::BLOCK_LEN..][..last_len], key, flags).as_bytes();`
- **Trigger:** any slot with non-zero bytes past `last_len`. The vector lanes hash the whole 64-byte slot, while the scalar lane (n = 5, 9, 13) hashes only the first `last_len` bytes.
- **Effect:** vector lanes would produce non-BLAKE3 digests while the scalar lane stays correct. This is latent: no caller is in this partition and the test only supplies zero-padded slots.
- **Fix:** add a `debug_assert!` that the slot tails are zero. Also rename `last_len`, which applies to every message, not just the last.

## Verification gaps

- **SME2 tests skip silently.** Both real-kernel overlap tests `return` when `Platform::sme2()` is `None`. On hardware without SME2, only the closure-mocked dispatch tests exercise the new logic.
- **Chain overlap has no reference check.** The chain test asserts only `out_ch == out_cs`; neither output is compared against `ref_compress_at`.
- **`entries_neon()` is incomplete.** At `ffi_packed.rs:919-922` it registers one of the six new entry points.
- **`flags_len` packing.** It places the length at bits 16 and up; I could not confirm `PACKED_TRUNC16_BIT` is disjoint from that field, or that the assembly reads only the low 32 bits of that argument.