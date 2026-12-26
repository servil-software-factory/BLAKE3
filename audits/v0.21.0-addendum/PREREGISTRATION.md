# Pre-Registration: v0.21.0-addendum Security & Correctness Audit

Committed and published **before** running any audit model so the target commit, model choices, prompt template, and exact assembled context are immutable and byte-reproducible.

## Target & Pre-Registration Artifacts
- **Repository:** https://github.com/servil-software-factory/BLAKE3
- **Release:** `v0.21.0-addendum`
- **Base ref:** [`db6038ea73c1f6182558020337d558ac26c8bc08`](https://github.com/servil-software-factory/BLAKE3/tree/db6038ea73c1f6182558020337d558ac26c8bc08)
- **Candidate commit:** [`b3f068b86daf6fafe8d6077ddda70b85568633f5`](https://github.com/servil-software-factory/BLAKE3/tree/b3f068b86daf6fafe8d6077ddda70b85568633f5)
- **Canonical `git-bolt` BLAKE3 ID:** `b3:101aqmwvb3kq1crqevhf1n366744nxnptjr4mxmyynnc9vg8g5zh`
- **Machine-readable manifest:** [`manifest.json`](manifest.json)
- **Locked prompt digests:** [`prompts.json`](prompts.json)

## Pre-Registered Models & Parameters
| Model ID | Max Tokens | Reasoning Budget / Effort | Reserved Output | Temperature |
|---|---:|---|---:|---|
| `openai/gpt-6.3-astra` | `128,000` | `effort=high` | `32,000` | `0.2` |
| `anthropic/claude-fable-5.2` | `128,000` | `max_tokens=64,000` | `32,000` | `0.2` |

## Deterministic Prompt Partitions
| Partition | Mode | Template | Bytes | SHA-256 | BLAKE3 |
|---|---|---|---:|---|---|
| `add-01-build-bsd-core-threads` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 99664 | `e8c17d94aa4b0eab52d57fc3f347d3b757d368304d68910ba52f7883518f6276` | `0813decad8c5311e8f7cb8f179d5ecc3e3cd4c57f6596aeead6d9023d5107332` |
| `add-02-ffi-packed-tweak` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 61305 | `1fb1c05dc1924e49699bc5867d2e1ac4152ef8804bab44a867291f3cb4d74523` | `4a83a52afb814f9ad9be1ee903e51a642b6ccb02f6dcc6b4b8fae1832542b982` |
| `add-03-ffi-x86-arm` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 55141 | `028a21b681e91326c7cd63e806ba1a940c876b1be116c0cb08c958e46a19b1f8` | `259443b0d086b29b9e7dff6b62caa99ef135cad1dced1a0a0196e1564c474c41` |
| `add-04-asm-generators-non-packed` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 46958 | `d66a601012dbf09e4c175287c352e2cefaaf436f4a7e11c8e9e5b0a3560ba172` | `fbf5cc648d2661058eadfc3b95ecce6f03a52da3af3c8c868fceeecff8005f55` |
| `add-05-asm-gen-packed-x86` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 128192 | `6f7766e1224abc079c46a3c5d4438788c8e9c5aed82c94047f8d7c27bef9019d` | `3628a3373359035624777933b22923aa2ebbe47c27a629c298d67f9d5f2c1078` |
| `add-06-asm-hand-edited-x86` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 85115 | `d980f832a65e1fff797b99bebf74f71cdf046df6509b74462d750d4c712a30e0` | `7fe5f1e51bea623b7e4dd847718b10c76bd17f6fa6bb5f4b7482bf024e7da172` |
| `add-07-asm-hand-edited-avx512` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 188671 | `d296091a940c3ec3a04d2d8baaf53234e8b0ae6a87ccb6455f74ce852a1fd9ae` | `931611a53c6b66796d82085a28b113717bb7516acb5915eedad4e70d0bb73dce` |

## Exact Context Files per Partition
- **`add-01-build-bsd-core-threads`** (`git-diff`):
  - [`Cargo.toml`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/Cargo.toml)
  - [`threads/Cargo.toml`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/threads/Cargo.toml)
  - [`build/target.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/build/target.rs)
  - [`.bolt/policy`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/.bolt/policy)
  - [`.bolt/pins.lock`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/.bolt/pins.lock)
  - [`.github/workflows/ci.yml`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/.github/workflows/ci.yml)
  - [`.github/workflows/docs.yml`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/.github/workflows/docs.yml)
  - [`tools/ci-bsd.sh`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/ci-bsd.sh)
  - [`tools/ci-tools.sh`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/ci-tools.sh)
  - [`src/lib.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/lib.rs)
  - [`src/os.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/os.rs)
  - [`src/self_test.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/self_test.rs)
  - [`src/block.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/block.rs)
  - [`src/pair.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/pair.rs)
  - [`src/platform.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/platform.rs)
  - [`src/incremental.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/incremental.rs)
  - [`src/throughput.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/throughput.rs)
  - [`src/many.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/many.rs)
  - [`threads/src/io.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/threads/src/io.rs)
  - [`threads/src/lanes.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/threads/src/lanes.rs)
  - [`threads/src/pipeline.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/threads/src/pipeline.rs)
  - [`threads/src/pipeline_wire.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/threads/src/pipeline_wire.rs)
  - [`src/test.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/test.rs)
- **`add-02-ffi-packed-tweak`** (`git-diff`):
  - [`src/ffi_packed.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_packed.rs)
  - [`src/ffi_tweak.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_tweak.rs)
- **`add-03-ffi-x86-arm`** (`git-diff`):
  - [`src/ffi_avx512_32.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_avx512_32.rs)
  - [`src/ffi_avx512_32_guard_tests.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_avx512_32_guard_tests.rs)
  - [`src/ffi_chunk_root.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_chunk_root.rs)
  - [`src/ffi_partial.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_partial.rs)
  - [`src/ffi_cortex_m.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_cortex_m.rs)
  - [`src/ffi_scalar_tier2.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_scalar_tier2.rs)
  - [`src/ffi_neon_hybrid.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_neon_hybrid.rs)
  - [`src/ffi_sme2.rs`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/src/ffi_sme2.rs)
- **`add-04-asm-generators-non-packed`** (`git-diff`):
  - [`tools/gen_avx512_32.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/gen_avx512_32.py)
  - [`tools/gen_output8.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/gen_output8.py)
  - [`tools/gen_packed_neon.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/gen_packed_neon.py)
  - [`tools/gen_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/gen_x86.py)
  - [`tools/gen_x86_chunk_root.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/gen_x86_chunk_root.py)
  - [`tools/test_gen_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/test_gen_x86.py)
  - [`tools/test_gen_x86_chunk_root.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/test_gen_x86_chunk_root.py)
  - [`tools/test_gen_packed_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/test_gen_packed_x86.py)
- **`add-05-asm-gen-packed-x86`** (`git-diff`):
  - [`tools/gen_packed_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/tools/gen_packed_x86.py)
- **`add-06-asm-hand-edited-x86`** (`git-diff`):
  - [`c/blake3_avx2_x86-64_unix.S`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/c/blake3_avx2_x86-64_unix.S)
  - [`c/blake3_sse41_x86-64_unix.S`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/c/blake3_sse41_x86-64_unix.S)
  - [`c/blake3_avx512_32.S`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/c/blake3_avx512_32.S)
- **`add-07-asm-hand-edited-avx512`** (`git-diff`):
  - [`c/blake3_avx512_x86-64_unix.S`](https://github.com/servil-software-factory/BLAKE3/blob/b3f068b86daf6fafe8d6077ddda70b85568633f5/c/blake3_avx512_x86-64_unix.S)

## Prompt Template(s) Verbatim
### [`delta-template.txt`](delta-template.txt)
```text
You are conducting an independent **Delta Security & Correctness Audit** of all changes in `BLAKE3-Servil` (`{{REPOSITORY}}`) for release `{{RELEASE}}`, partition `{{PARTITION_NAME}}`, from `{{BASE_REF}}` to `{{CANDIDATE_COMMIT}}` (`{{CANDIDATE_BOLT_ID}}`).

The diff below is generated deterministically with `git diff --no-ext-diff`. Focus strictly on concrete regressions, subtle bugs, UB/memory-safety errors, concurrency/ordering hazards, domain-flag/counter/boundary bugs, key-dependence regressions, or cross-platform/ABI/initialization defects introduced in this release delta.

For every finding, cite exact `file:line`, exact concrete trigger, primary-source quote, severity (`Critical`/`High`/`Medium`/`Low`), and recommended fix. If none, state **No confirmed defects in this delta partition**.

---

{{CONTEXT}}
```

## Reproduce Exact Prompts
Using [`servil-software-factory/.github/tools/audit_run.py`](https://github.com/servil-software-factory/.github/blob/main/tools/audit_run.py):
```sh
python3 audit_run.py build --manifest audits/v0.21.0-addendum/manifest.json --repo . --out-dir audits/v0.21.0-addendum
```

## Disposition Rules (Stated Upfront)
- Every finding is verified at primary source and classified `FIXED`, `REFUTED-AT-SOURCE`, or `ACCEPTED-LIMIT`.
- Explicit completion budgets (`max_tokens` + provider-verified reasoning controls) are enforced automatically (`256,000` + `reasoning.effort` for high-ceiling effort models like `google/*`; `128,000` + `reasoning.max_tokens <= 64,000` for `anthropic/*`; `128,000` + `reasoning.effort` for `openai/*`). If a run still finishes with `finish_reason=length` (or non-filter 0-byte text), a pre-registered 2-step recovery ladder steps reasoning down (`high -> medium -> low` or `64k -> 32k -> 16k`, raising `max_tokens` where provider headroom exists) while archiving and accounting for **all** attempts verbatim in `runs.json` and `REPORT.md`. `content_filter` outcomes are archived verbatim without wasteful identical retries.
- Complete unedited raw reports, wall-clock duration, token counts, and USD cost are published in `REPORT.md` after remediation of any serious issue affecting current users.
