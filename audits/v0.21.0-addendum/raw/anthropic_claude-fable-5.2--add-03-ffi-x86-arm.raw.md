# Delta audit — `v0.21.0-addendum` / `add-03-ffi-x86-arm` (`db6038ea…` → `b3f068b8…`)

**No confirmed Critical, High or Medium defects in this delta partition.** Two Low findings are confirmed from the diff text. Five further risks depend on sources outside this partition (assembly kernels, module wiring, call sites) and are listed separately as unconfirmed.

This is a read-only review of the diff: nothing was compiled or run. Line numbers are post-image lines derived from the hunk headers.

## Confirmed findings

### F-1 (Low) — Safety docs attached to the wrong function in `src/ffi_sme2.rs`

- **Location:** `src/ffi_sme2.rs:584-596` and `src/ffi_sme2.rs:634-635`.
- **Trigger:** The two `*_with_first_*` functions were inserted between the existing doc comment of `compress_subtree_flat_to_parent` and its `#[inline(never)]`. Any build of the docs or a `clippy::missing_safety_doc` run shows it.
- **Quote:**
  ```
   /// The CPU must support SME2 with 512-bit streaming vectors, and
   /// [`flat_takes`]`(input.len())` must hold (32 to 1024 chunks, power of two).
  +/// The flat walk down to the subtree's two children, with chunk 0 supplied
  ...
  +pub unsafe fn compress_subtree_flat_with_first_to_parent(
  ...
  +
   #[inline(never)]
   pub unsafe fn compress_subtree_flat_to_parent(input: &[u8], ...
  ```
- **Effect:**
  - `compress_subtree_flat_to_parent` (a `pub unsafe fn`) now has no doc and no `# Safety` section.
  - `compress_subtree_flat_with_first_to_parent` carries two safety contracts. The inherited one names a parameter it does not have (`input.len()`) and conflicts with the correct one (`rest.len() + CHUNK_LEN`).
- **Fix:** Move the three new-function blocks below `compress_subtree_flat_to_parent`, or move the original doc block back directly above its `#[inline(never)]`.

### F-2 (Low) — Zen 5 gate disagrees with the documented range in `src/ffi_chunk_root.rs`

- **Location:** `src/ffi_chunk_root.rs:139`, against the doc at `:122-129` and the dispatch in `call`.
- **Trigger:** `Platform::AVX512`, `wide_avx512() == true`, single-chunk root input of 65..=128 bytes (`prefix.len() == 1`).
- **Quote:**
  - Doc: `/// Multi-block single-chunk entry (`1..=15` prefix blocks + final block, i.e. `65..=1024 B`) … On AMD Zen 5 (`wide_avx512()`), runs the compact rolled-scalar + `vpermd` kernel`
  - Code: `if (packed >> 16) > 1 && crate::platform::wide_avx512() {`
  - Caller: `if prefix.is_empty() { … } else { chunk_root_avx512_multi(…) }`
- **Effect:** One-prefix-block inputs never take the Zen 5 kernel. They pay the extra non-inlined hop and then run the assembly path. Output is correct either way; this is a performance and documentation mismatch.
- **Fix:** If the Zen 5 kernel should cover 65..=128 B, change the test to `>= 1` (equivalently, drop it, since `call` already guarantees a non-empty prefix). If the exclusion is deliberate, correct the doc to `2..=15` prefix blocks (129..=1024 B) and have `call` send `prefix.len() == 1` straight to the assembly.

## Unconfirmed risks (need sources outside this diff)

- **U-1 — `src/ffi_neon_hybrid.rs:1455`** (potential High, availability). The new `assert!(sha3_detected(), "hash_last_lanes with count > 1 requires AArch64 SHA-3")` is unconditional for `count > 1`. If any `LAST_KERNELS` entry is plain NEON and reachable on cores without SHA-3, this turns a working path into a panic. Check the `l`-kernel instruction set and every `hash_last_lanes` call site.

- **U-2 — `src/ffi_sme2.rs:268-272, 1320-1323`** (potential High, wrong digest). `hash_block_run` now feeds the return of `blake3_servil_sme2_packed64` into `svl_ok(lanes)`. Unlike its siblings, the new declaration's doc does not say it returns the streaming vector length or that it writes nothing when the length is not 512 bits. If the assembly differs, `done = full_groups * GROUP` is set over unwritten output. Check `blake3_packed_sme2_aarch64.S`.

- **U-3 — `src/ffi_partial.rs:205-214`** (potential Medium). `Params<W>` is now `MaybeUninit`; `h` and `snap` are no longer zeroed. This is sound only if all three kernels store every word of `h` and `snap` that `readback_params_raw` reads, and never load them first. It also assumes `assert_params_layout!` really pins the hand-computed offsets (`8*w`, then key, iv, rot16, rot8, ctr, lens, flags, last). My own check of those offsets against the old struct initialiser found them identical for W = 4, 8, 16.

- **U-4 — `src/ffi_scalar_tier2.rs:13-21, 82-90` with `src/ffi_cortex_m.rs:132-133`** (potential Medium, build break). The new code calls the private `write_le_u32_unalign` under `cfg(target_arch = "arm")`, which is wider than Cortex-M. If `ffi_scalar_tier2.rs` is ever compiled for an Arm target outside the `ffi_cortex_m` module scope, the name does not resolve. Conversely, the helper is now always compiled and may trip `dead_code` in a Cortex-M configuration that uses neither MVE nor tier 2.

- **U-5 — `src/ffi_avx512_32.rs:33, 54`** (Low, hardening). `hash32_raw` and `hash16_raw` check `blocks`, `table` and `counter == 0` only with `debug_assert!`, whereas `hash32` uses `assert!`. `hash32_raw` also accepts `IncrementCounter::No` with `table > 0` without the counter restriction that `hash16_raw` documents for the non-incrementing kernel. Only tests call them in this partition; check the callers in other partitions.

## Reviewed with no defect found

- **`hash32` prefetch bit** (`src/ffi_avx512_32.rs:82-83`): bit 34 does not overlap flags, start, end, block length or the table bits. It is set only for the incrementing kernel with `N == CHUNK_LEN`. The guard-page tests exercise it.
- **`chunk_root_avx512_multi`**: the unpacking of `packed`, the `CHUNK_START` / `CHUNK_END | ROOT` placement, counter 0 and the 32-byte output copy are consistent with the documented contract.
- **`fill_params_raw` / `readback_params_raw`**: msg lanes, counter low/high split, `lens[last][n]`, `flags[0]`, `flags[15]`, `flags[last][n]`, `last[0]` and the `h`/`snap` indexing match the removed code. The `rotation` const fn produces the same values as before.
- **`compress_merkle_paths_mve`**: `msg4[4..8].fill(...)` restores the zero-high-words precondition; it is a fix.
- **NEON hybrid**: the prefetch clamps are safe. The hoisted `n == 1` assert is equivalent, because `lead = len.saturating_sub(9)` leaves one chunk only when `chunks.len() == 1`. The `sha3_detected()` gate on `partial_pays` is a tightening.
- **BSD `cfg` arms**: these take the conservative defaults.
- **SME2 `first` plumbing**: `total_len`, the pointer table (`table[0] = first`, `table[i] = rest + (i-1)*CHUNK_LEN`), the NEON fallback indexing and counters are consistent. `n` is a power of two ≥ 32, so `n / GROUP` is exact.