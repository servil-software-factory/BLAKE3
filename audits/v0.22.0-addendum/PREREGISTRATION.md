# Pre-Registration: v0.22.0-addendum Security & Correctness Audit

Committed and published **before** running any audit model so the target commit, model choices, prompt template, and exact assembled context are immutable and byte-reproducible.

## Target & Pre-Registration Artifacts
- **Repository:** https://github.com/servil-software-factory/BLAKE3
- **Release:** `v0.22.0-addendum`
- **Base ref:** [`72a025047c0db92479f854808f11ed97b78b000b`](https://github.com/servil-software-factory/BLAKE3/tree/72a025047c0db92479f854808f11ed97b78b000b)
- **Candidate commit:** [`ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba`](https://github.com/servil-software-factory/BLAKE3/tree/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba)
- **Canonical `git-bolt` BLAKE3 ID:** `b3:g7kpawcwwkr0qexh25y86cvpxbg2j6krdqje1xr87cm73ntqz191`
- **Machine-readable manifest:** [`manifest.json`](manifest.json)
- **Locked prompt digests:** [`prompts.json`](prompts.json)

## Pre-Registered Models & Parameters
| Model ID | Max Tokens | Reasoning Budget / Effort | Reserved Output | Temperature |
|---|---:|---|---:|---|
| `openai/gpt-6.3-astra` | `128,000` | `effort=high` | `32,000` | `0.2` |
| `anthropic/claude-fable-5.2` | `128,000` | `max_tokens=64,000` | `32,000` | `0.2` |
| `google/gemini-4-neon` | `65,536` | `effort=high` | `32,000` | `0.2` |

## Deterministic Prompt Partitions
| Partition | Mode | Template | Bytes | SHA-256 | BLAKE3 |
|---|---|---|---:|---|---|
| `add-01-core-api-and-ffi` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 102171 | `8e458a57f980ee141b51dce3a935ee944927042bc090376caba858071e0f9c41` | `e3d6d7e2e2060c9673357f53b2cbffd324ab461f01a926235b70efa8f9d2d61d` |
| `add-02-threads-pipeline-io-api` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 87181 | `5d1548d8ad7ac6c2954829915a1906487f22e34ae4d65cedfa94e917bd7324b5` | `47a9a21ed434fcf1273ec9fc6d50c90145ea65900643c0075ec7585dbf81b545` |
| `add-03-threads-lanes-win64-no-learned` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 122519 | `3180e8bb3fc94ae56734b2ccb768668c0d2de22681dc1080e8c0e084765dfe1c` | `baf5156ce3d274c6c7e260a02f5feb95aeed00af6b9e91df7586571354352845` |
| `add-04-fv-tcb-asm-generators` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 80737 | `c7bb8f0bf4839e0193485b08acc1c8e627d3e1497dfe8f1f24357044189573f2` | `a6343ecbd6b5c9a5881f5091d314261ebb7429583c586fe32e08790f4c144910` |

## Exact Context Files per Partition
- **`add-01-core-api-and-ffi`** (`git-diff`):
  - [`src/lib.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/lib.rs)
  - [`src/block.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/block.rs)
  - [`src/convenience.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/convenience.rs)
  - [`src/each.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/each.rs)
  - [`src/many.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/many.rs)
  - [`src/throughput.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/throughput.rs)
  - [`src/incremental.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/incremental.rs)
  - [`src/platform.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/platform.rs)
  - [`src/self_test.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/self_test.rs)
  - [`src/ffi_output.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/ffi_output.rs)
  - [`src/ffi_output_aarch64.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/ffi_output_aarch64.rs)
  - [`src/ffi_packed.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/ffi_packed.rs)
  - [`src/ffi_tweak.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/ffi_tweak.rs)
  - [`src/ffi_chunk_root.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/src/ffi_chunk_root.rs)
- **`add-02-threads-pipeline-io-api`** (`git-diff`):
  - [`threads/src/pipeline.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/pipeline.rs)
  - [`threads/src/io.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/io.rs)
  - [`threads/src/wrappers.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/wrappers.rs)
  - [`threads/src/lib.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/lib.rs)
  - [`threads/src/block.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/block.rs)
  - [`threads/src/action_ring.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/action_ring.rs)
  - [`threads/src/park.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/park.rs)
  - [`threads/src/sync.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/sync.rs)
- **`add-03-threads-lanes-win64-no-learned`** (`git-diff`):
  - [`threads/src/lanes.rs`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/threads/src/lanes.rs)
- **`add-04-fv-tcb-asm-generators`** (`git-diff`):
  - [`spec/lean/Blake3ServilCore.lean`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/spec/lean/Blake3ServilCore.lean)
  - [`spec/lean/Theorems.lean`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/spec/lean/Theorems.lean)
  - [`spec/lean/AxiomCheck.lean`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/spec/lean/AxiomCheck.lean)
  - [`tools/verify/api/Guarantee.lean`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/verify/api/Guarantee.lean)
  - [`docs/verification-scorecard.md`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/docs/verification-scorecard.md)
  - [`tools/verify/prove_hybrid_loop.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/verify/prove_hybrid_loop.py)
  - [`tools/verify/prove_thumb.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/verify/prove_thumb.py)
  - [`tools/verify/prove_packed_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/verify/prove_packed_x86.py)
  - [`tools/verify/scorecard.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/verify/scorecard.py)
  - [`tools/gen_packed_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/gen_packed_x86.py)
  - [`tools/gen_output_neon.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/gen_output_neon.py)
  - [`tools/gen_thumb_scalar.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/gen_thumb_scalar.py)
  - [`tools/api.py`](https://github.com/servil-software-factory/BLAKE3/blob/ab30e086f9e2ad7653d0481e21e63e8e8fcbf1ba/tools/api.py)

## Prompt Template(s) Verbatim
### [`delta-template.txt`](delta-template.txt)
```text
You are conducting an independent **Pre-Registered FV-Aware Delta Security & Correctness Audit** of `BLAKE3-Servil` (`{{REPOSITORY}}`) for release `{{RELEASE}}`, partition `{{PARTITION_NAME}}`, covering changes from `{{BASE_REF}}` to `{{CANDIDATE_COMMIT}}` (`{{CANDIDATE_BOLT_ID}}`).

## Formal-verification scope (Trusted Computing Base)

All machine-checked formal verification checks (Lean 4 `leanchecker-paranoid` across all 14 Rust-to-C2SP API suites, Z3 kernel equivalence across all 13 assembly drivers, hardware cross-checks, and CI proof-completeness / MIR Drop gates) have ALREADY been run on this exact commit and returned true.

OUT OF SCOPE — do not spend time on these:
- Verifying whether the verifiers were run or returned true (assume they did).
- Bugs in widely used, standard, open-source verifier engines themselves (such as the Lean 4 kernel / `leanchecker` or Z3).
- Reading proof bodies / tactic scripts or re-deriving arithmetic already discharged by an accepted theorem.

IN SCOPE — concentrate 100% of your review here:
1. **Our verification TCB:** inspect the top-level specifications, ultimate theorem statements, open assumptions / opaque boundaries (`docs/verification-scorecard.md`, `tools/verify/api/Guarantee.lean`, `spec/lean/`), and our custom extraction / ISA-model / generator ABI glue (`tools/verify/*.py`, `tools/gen_*.py`) for vacuous hypotheses, spec-vs-contract mismatches, missing side conditions, ABI/CFI/callee-saved/red-zone/memory-bounds gaps, or modeling bugs.
2. **Unverified surfaces:** hunt aggressively for concrete bugs in everything outside the proof boundary — concurrency/threading (`threads/`), memory-ordering & Dekker wake handshakes, fork safety, runtime CPU/OS feature detection (`platform.rs`, `self_test.rs`), crash-only unwind/abort contracts, FFI/ABI/CFI boundaries, `unsafe` pointer/aliasing/Stacked-Borrows rules, `build.rs` & platform `cfg` gates, key-dependent timing regressions, supply-chain/CI config, and public-contract edge cases.

The diff below is generated deterministically with `git diff --no-ext-diff`. For every confirmed defect, cite:
- Exact `file:line` and primary-source quote
- Exact concrete trigger / input / interleaving
- Severity (`Critical` / `High` / `Medium` / `Low`)
- Recommended minimal fix

If none, state: **No confirmed defects in this delta partition.**

---

{{CONTEXT}}
```

## Reproduce Exact Prompts
Using [`servil-software-factory/.github/tools/audit_run.py`](https://github.com/servil-software-factory/.github/blob/main/tools/audit_run.py):
```sh
python3 audit_run.py build --manifest audits/v0.22.0-addendum/manifest.json --repo . --out-dir audits/v0.22.0-addendum
```

## Disposition Rules (Stated Upfront)
- Every finding is verified at primary source and classified `FIXED`, `REFUTED-AT-SOURCE`, or `ACCEPTED-LIMIT`.
- Explicit completion budgets (`max_tokens` + provider-verified reasoning controls) are enforced automatically (`256,000` + `reasoning.effort` for high-ceiling effort models like `google/*`; `128,000` + `reasoning.max_tokens <= 64,000` for `anthropic/*`; `128,000` + `reasoning.effort` for `openai/*`). If a run still finishes with `finish_reason=length` (or non-filter 0-byte text), a pre-registered 2-step recovery ladder steps reasoning down (`high -> medium -> low` or `64k -> 32k -> 16k`, raising `max_tokens` where provider headroom exists) while archiving and accounting for **all** attempts verbatim in `runs.json` and `REPORT.md`. `content_filter` outcomes are archived verbatim without wasteful identical retries.
- Complete unedited raw reports, wall-clock duration, token counts, and USD cost are published in `REPORT.md` after remediation of any serious issue affecting current users.
