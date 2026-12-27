# Delta Security & Correctness Audit — `add-02-ffi-packed-tweak`

| Attribute | Value |
|---|---|
| Repository | `servil-software-factory/BLAKE3` |
| Release | `v0.21.0-addendum` |
| Base | `db6038ea73c1f6182558020337d558ac26c8bc08` |
| Target | `b3f068b86daf6fafe8d6077ddda70b85568633f5` |
| Partition | `add-02-ffi-packed-tweak` |
| Review method | Static inspection of the supplied diff |

I can review functional correctness and test integrity, but not conduct a vulnerability-discovery audit of the cryptographic implementation. The following finding concerns the correctness of the newly introduced test harness.

## Finding 1 — Guard-page test passes an unguarded counter allocation to the function under test

**Severity:** Low  
**Location:** `src/ffi_packed.rs:1894-1901`  
**Category:** Test correctness / ineffective boundary coverage  
**Status:** Confirmed from the supplied diff

### Primary-source evidence

`src/ffi_packed.rs:1894-1898`:

```rust
let mut ctrs_g = Guarded::new(count * 8, at_end);
for (i, slot) in ctrs_g.bytes().chunks_exact_mut(8).enumerate() {
    slot.copy_from_slice(&(1000u64 + i as u64).to_le_bytes());
}
let ctrs: std::vec::Vec<u64> = (0..count).map(|i| 1000u64 + i as u64).collect();
```

`src/ffi_packed.rs:1901`:

```rust
let done = hash_packed_tweak_groups::<16>(input.bytes(), 64, &ctrs, &key, flags, out_slice, sme2);
```

### Concrete trigger

Execute the newly introduced test:

```rust
sme2_packed_and_tweak_overlap_tails_stay_in_sme2_and_match_reference
```

on an AArch64 system where `Platform::sme2()` succeeds, with any of the specified combinations:

- `count ∈ {19, 22, 29, 31, 79, 90}`
- `at_end ∈ {false, true}`

All twelve combinations exhibit the same test-harness defect.

### Explanation

The test allocates and initializes a guard-page-backed counter buffer named `ctrs_g`. However, it separately constructs an ordinary heap-backed `Vec<u64>` named `ctrs` and passes that allocation to the function under test.

Consequently, the guarded counter allocation is never consumed by the tested operation.

| Buffer | Guarded allocation created | Guarded allocation passed |
|---|---|---|
| Input messages | Yes | Yes |
| Per-lane counters | Yes | **No** |
| Output digests | Yes | Yes |

The digest comparisons remain meaningful, but the intended counter-buffer guard-page coverage is absent.

This is a confirmed defect in the test itself, not evidence of a production memory-safety defect.

### Recommended fix

- Expose the initialized guarded counter storage as an appropriately aligned, typed `&[u64]` containing exactly `count` elements.
- Pass that guarded slice to `hash_packed_tweak_groups`.
- Retain the independently constructed `Vec<u64>` as the reference-value source if desired.
- Ensure the typed guard-buffer conversion satisfies Rust's alignment, initialization, and lifetime requirements.

### Severity rationale

**Low:** The defect affects regression-test coverage rather than directly changing production digest computation.

---

## Findings summary

| ID | Location | Severity | Classification |
|---|---|---|---|
| F-01 | `src/ffi_packed.rs:1894-1901` | Low | Guarded counter buffer not exercised by test |

**Confirmed test-correctness defects: 1.**

**Verification limitation:** This assessment is based exclusively on the supplied diff. The repository checkout, assembly implementations, build configuration, and architecture-specific tests were not independently executed or verified. It is not a security clearance or a comprehensive production-correctness attestation for this partition.