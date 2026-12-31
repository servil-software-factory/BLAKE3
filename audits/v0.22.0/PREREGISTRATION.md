# Pre-Registration: v0.22.0 Security & Correctness Audit

Committed and published **before** running any audit model so the target commit, model choices, prompt template, and exact assembled context are immutable and byte-reproducible.

## Target & Pre-Registration Artifacts
- **Repository:** https://github.com/servil-software-factory/BLAKE3
- **Release:** `v0.22.0`
- **Base ref:** [`v0.21.0+b3-dg304fyxd2cy674sqs220z42ga22cmmm6j7gcz2tp0hqtzrppdp1`](https://github.com/servil-software-factory/BLAKE3/releases/tag/v0.21.0%2Bb3-dg304fyxd2cy674sqs220z42ga22cmmm6j7gcz2tp0hqtzrppdp1)
- **Candidate commit:** [`72a025047c0db92479f854808f11ed97b78b000b`](https://github.com/servil-software-factory/BLAKE3/tree/72a025047c0db92479f854808f11ed97b78b000b)
- **Canonical `git-bolt` BLAKE3 ID:** `b3:99dnncrnhyesq9sbqcevfryvmkq5fkk0y56z2x6ns3kxnha10jj1`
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
| `delta-01a-platform-and-build` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 75903 | `9a1eb81b346fca7d33c3f06e0618858ec460f7d0ab83a409f50304536db1c6f7` | `14b1bd3300c8458a27a8f4a6b837116e4dc04b59fa74b120029a7501939422b7` |
| `delta-01b-self-test` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 61730 | `584bf7cab21140058b498138d253d5c83e41ddbc4cf3485d385c56fe5c82a37a` | `7bcfeff05c52a892c7948f687e5cdd2df5fc24cb3e16d20582a6f07820afc62d` |
| `delta-01c-core-lib-hasher-block` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 94675 | `6f6389be5c0f53269f381943bb225f90e09a5cd5afefb5aa54bf5ea4fdd5ecfe` | `7ae83f30231d0121c2f26a52261377e3580da22f313a332351d1589198420b2b` |
| `delta-02a-throughput` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 106155 | `a6e8f72bbaf18758c73e0c91070cb932f25753167efbe45bd0335a8d79d5da18` | `2cc0b6676210027752d598689162f6452d008c637bba891451d4efd17ec46052` |
| `delta-02b-incremental-and-tree` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 94243 | `dbbd912bf832d44becb82e974e8d494df428ee8fe620d763f365d89d684462b7` | `16de2520ea1329a2194f30f6b790377ff069baaf42fc7259311b1f967ba25042` |
| `delta-02c-each` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 105225 | `3f61ce5489c25da1600cb83f67d77efef2482592731f3efd8fceb32aeaf941cc` | `addc44b2849f278b08699d137419392340746583be4fa5d6c3ec504e7ad60797` |
| `delta-02d-many` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 47841 | `0e773a7354c1bff9c6f2a56e1031fdff1eb553f36444e6dddc1440f703b7cdd8` | `e5d31950e8367099a3e156c378e3fe30c0c6b74ed75cfbe78a1266bc7b2ecfa6` |
| `delta-03a-ffi-packed` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 92179 | `823a0bf2386949f2bbefbf6ff354f6503b64422517d33c135ad85d4f685d97e4` | `043d6abd6c90d698a6d3ff6276d3d264b15fa590de2e15a8193ef622693700e4` |
| `delta-03b-ffi-output-and-tweak` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 71532 | `6cc01085ddd59ec67167c1df197f473d91143566a1d272ab5942a6e835a9e3be` | `bc1a0c2ab3d87542e8064d3a533dfa2d519935e775ea7c1e95572ee5b5637663` |
| `delta-03c-ffi-x86-arch-and-tier2` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 58388 | `e5a9bc7d414c8fab68e9368ad63987fcde661a0c27794e5f78c9965a651cfadf` | `4e707fb24d72f48316dd43ab1a15362e95a0a90b2dc20bb0b60e04b972befd38` |
| `delta-04-ffi-aarch64-sme2-neon` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 110736 | `d328d9746d6dc59abef21ba47fab93ebc9abe3f98665a8ff31fd078ff2afc9c5` | `bf6f9dea70d7a6c57aecfd32f3d0420898dafb3b7f7ad808b5ab3cf86982f6ef` |
| `delta-05a-threads-lanes` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 77643 | `e4758c9e9ba012183155dd6382481124fadd0d5d12d46d7aa7b30ff5bce320cc` | `1c9a090a61ff628d5af4c6f63e1c6325b7ca96f35b512d52568e4731971f7ff5` |
| `delta-05b-threads-pipeline-sync-api` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 108035 | `0d601d9a4f1aee1e7fc9fe1d1ab90c3e90a6fd4205894478da257426b9af8ad9` | `091d2002672e99fd94de7c1355845715defcccf7656c7670e63149d8aa59d55b` |
| `tcb-06-fv-specs-guarantees-gates` | `git-files` | [`tcb-template.txt`](tcb-template.txt) | 93135 | `a80d58c8a670c95038396ab6a074869bf9e49e34bc001301d8665cc6506a88eb` | `253cb43cd518a780a57ca198986844392bd9b82dc993ea585441b214944b91ac` |
| `tcb-07a-fv-z3-verifiers` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 48391 | `f468b632ae6aeef444ba6c63bed69ea36b7164b69911c3f909572ba9e0dd7f25` | `787ec33bdae5942c2b64bd0d62da5eb66844c705a38ae3dd891e30417ccf518e` |
| `tcb-07b-asm-generators` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 88864 | `3b6e1cbcc7e3a7a242f9fc7e6bd7dc0c776910a2ded4ad9e231b2761a53619d4` | `22b9aa140e72f8e04fab18a24564b5c14b6e1ffe5a488db0452a1828c6c3f58e` |
| `tcb-07c-gen-packed-neon` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 72925 | `e07ba5540b3515f5cff28e27aed7f3634307758e260ea2f3596ab6884d428fd4` | `d2b258a4f5d4546d70f10a0825904d039caf9b28fd9ab8e67641a4d80a6ecc5a` |
| `delta-08-ci-supply-chain-docs` | `git-diff` | [`delta-template.txt`](delta-template.txt) | 100634 | `d70630f7482f3ab19ee5003b26b48c0443c391819a9906df2f8e2e532e8f9f08` | `c310f47f184d6ef7c30a644c588724d40ba1a6a8522d73ab6853735b7c262855` |

## Exact Context Files per Partition
- **`delta-01a-platform-and-build`** (`git-diff`):
  - [`src/platform.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/platform.rs)
  - [`src/os.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/os.rs)
  - [`build/stage.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/build/stage.rs)
  - [`Cargo.toml`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/Cargo.toml)
  - [`threads/Cargo.toml`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/Cargo.toml)
  - [`version/Cargo.toml`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/version/Cargo.toml)
  - [`version/src/lib.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/version/src/lib.rs)
- **`delta-01b-self-test`** (`git-diff`):
  - [`src/self_test.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/self_test.rs)
- **`delta-01c-core-lib-hasher-block`** (`git-diff`):
  - [`src/lib.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/lib.rs)
  - [`src/hasher.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/hasher.rs)
  - [`src/block.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/block.rs)
  - [`src/convenience.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/convenience.rs)
- **`delta-02a-throughput`** (`git-diff`):
  - [`src/throughput.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/throughput.rs)
- **`delta-02b-incremental-and-tree`** (`git-diff`):
  - [`src/incremental.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/incremental.rs)
  - [`src/tree.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/tree.rs)
  - [`src/output_common.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/output_common.rs)
- **`delta-02c-each`** (`git-diff`):
  - [`src/each.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/each.rs)
- **`delta-02d-many`** (`git-diff`):
  - [`src/many.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/many.rs)
- **`delta-03a-ffi-packed`** (`git-diff`):
  - [`src/ffi_packed.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_packed.rs)
- **`delta-03b-ffi-output-and-tweak`** (`git-diff`):
  - [`src/ffi_output.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_output.rs)
  - [`src/ffi_tweak.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_tweak.rs)
- **`delta-03c-ffi-x86-arch-and-tier2`** (`git-diff`):
  - [`src/ffi_avx512.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_avx512.rs)
  - [`src/ffi_avx512_32.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_avx512_32.rs)
  - [`src/ffi_partial.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_partial.rs)
  - [`src/ffi_chunk_root.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_chunk_root.rs)
  - [`src/ffi_riscv.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_riscv.rs)
  - [`src/ffi_cortex_m.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_cortex_m.rs)
- **`delta-04-ffi-aarch64-sme2-neon`** (`git-diff`):
  - [`src/ffi_sme2.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_sme2.rs)
  - [`src/ffi_neon_hybrid.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_neon_hybrid.rs)
  - [`src/ffi_output_aarch64.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/src/ffi_output_aarch64.rs)
- **`delta-05a-threads-lanes`** (`git-diff`):
  - [`threads/src/lanes.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/lanes.rs)
- **`delta-05b-threads-pipeline-sync-api`** (`git-diff`):
  - [`threads/src/pipeline.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/pipeline.rs)
  - [`threads/src/waker.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/waker.rs)
  - [`threads/src/park.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/park.rs)
  - [`threads/src/sync.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/sync.rs)
  - [`threads/src/lib.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/lib.rs)
  - [`threads/src/wrappers.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/wrappers.rs)
  - [`threads/src/block.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/block.rs)
  - [`threads/src/io.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/io.rs)
  - [`threads/src/pipeline_wire.rs`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/threads/src/pipeline_wire.rs)
- **`tcb-06-fv-specs-guarantees-gates`** (`git-files`):
  - [`docs/verification-scorecard.md`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/docs/verification-scorecard.md)
  - [`tools/verify/api/Guarantee.lean`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/api/Guarantee.lean)
  - [`spec/lean/Blake3ServilCore.lean`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/spec/lean/Blake3ServilCore.lean)
  - [`spec/lean/AxiomCheck.lean`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/spec/lean/AxiomCheck.lean)
  - [`tools/verify/check_mir_drops.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/check_mir_drops.py)
  - [`tools/verify/scorecard.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/scorecard.py)
- **`tcb-07a-fv-z3-verifiers`** (`git-diff`):
  - [`tools/verify/check_mir_drops.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/check_mir_drops.py)
  - [`tools/verify/prove_hybrid_loop.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/prove_hybrid_loop.py)
  - [`tools/verify/prove_packed_aarch64.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/prove_packed_aarch64.py)
  - [`tools/verify/prove_packed_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/prove_packed_x86.py)
  - [`tools/verify/prove_thumb.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/prove_thumb.py)
  - [`tools/verify/prove_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/verify/prove_x86.py)
- **`tcb-07b-asm-generators`** (`git-diff`):
  - [`tools/gen_mve.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_mve.py)
  - [`tools/gen_neon_hybrid.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_neon_hybrid.py)
  - [`tools/gen_output_sme2.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_output_sme2.py)
  - [`tools/gen_packed_sme2.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_packed_sme2.py)
  - [`tools/gen_packed_x86.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_packed_x86.py)
  - [`tools/gen_sme2_hybrid.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_sme2_hybrid.py)
  - [`tools/gen_thumb_scalar.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_thumb_scalar.py)
  - [`tools/gen_zen5_scalar.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_zen5_scalar.py)
- **`tcb-07c-gen-packed-neon`** (`git-diff`):
  - [`tools/gen_packed_neon.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/gen_packed_neon.py)
- **`delta-08-ci-supply-chain-docs`** (`git-diff`):
  - [`.github/workflows/ci.yml`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/.github/workflows/ci.yml)
  - [`.github/workflows/docs.yml`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/.github/workflows/docs.yml)
  - [`.github/workflows/release-artifacts.yml`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/.github/workflows/release-artifacts.yml)
  - [`tools/dependency_policy.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/dependency_policy.py)
  - [`tools/release/supply-chain/config.toml`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/release/supply-chain/config.toml)
  - [`tools/api.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/api.py)
  - [`tools/check-waker-order.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/check-waker-order.py)
  - [`tools/stack_budget.py`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/tools/stack_budget.py)
  - [`docs/core-api.md`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/docs/core-api.md)
  - [`README.md`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/README.md)
  - [`SECURITY.md`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/SECURITY.md)
  - [`CONTRIBUTING.md`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/CONTRIBUTING.md)
  - [`CHANGELOG.md`](https://github.com/servil-software-factory/BLAKE3/blob/72a025047c0db92479f854808f11ed97b78b000b/CHANGELOG.md)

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

### [`tcb-template.txt`](tcb-template.txt)
```text
You are conducting an independent **Pre-Registered FV-Aware Trusted Computing Base (TCB) Audit** of `BLAKE3-Servil` (`{{REPOSITORY}}`) for release `{{RELEASE}}`, partition `{{PARTITION_NAME}}`, at candidate commit `{{CANDIDATE_COMMIT}}` (`{{CANDIDATE_BOLT_ID}}`).

## Formal-verification scope (Trusted Computing Base)

All machine-checked formal verification checks (Lean 4 `leanchecker-paranoid` across all 14 Rust-to-C2SP API suites, Z3 kernel equivalence across all 13 assembly drivers, hardware cross-checks, and CI proof-completeness / MIR Drop gates) have ALREADY been run on this exact commit and returned true.

OUT OF SCOPE — do not spend time on these:
- Verifying whether the verifiers were run or returned true (assume they did).
- Bugs in widely used, standard, open-source verifier engines themselves (such as the Lean 4 kernel / `leanchecker` or Z3).
- Proof bodies / tactic scripts (deliberately omitted from this partition).

IN SCOPE — concentrate 100% of your review on *our* verification TCB shown below:
- Top-level specifications and ultimate theorem statements (`spec/lean/Blake3ServilCore.lean`, `spec/lean/AxiomCheck.lean`, `tools/verify/api/Guarantee.lean`): check for vacuous hypotheses, mismatched constants, hidden `sorry`/custom axioms, overstated claims vs. what is actually proved, or spec-vs-public-contract drift.
- Open assumptions, opaque boundaries, and scorecard truthfulness (`docs/verification-scorecard.md`, `tools/verify/scorecard.py`, `tools/verify/check_mir_drops.py`, `tools/verify/api/check_public_coverage.py`): check for silent gaps, bypassed checks, or uncounted `unsafe`/Drop/public-API surfaces.

For every confirmed TCB defect or misleading claim, cite exact `file:line`, primary-source quote, concrete failure/gap scenario, severity (`Critical` / `High` / `Medium` / `Low`), and recommended fix. If none, state: **No confirmed TCB defects in this partition.**

---

{{CONTEXT}}
```

## Reproduce Exact Prompts
Using [`servil-software-factory/.github/tools/audit_run.py`](https://github.com/servil-software-factory/.github/blob/main/tools/audit_run.py):
```sh
python3 audit_run.py build --manifest audits/v0.22.0/manifest.json --repo . --out-dir audits/v0.22.0
```

## Disposition Rules (Stated Upfront)
- Every finding is verified at primary source and classified `FIXED`, `REFUTED-AT-SOURCE`, or `ACCEPTED-LIMIT`.
- Explicit completion budgets (`max_tokens` + provider-verified reasoning controls) are enforced automatically (`256,000` + `reasoning.effort` for high-ceiling effort models like `google/*`; `128,000` + `reasoning.max_tokens <= 64,000` for `anthropic/*`; `128,000` + `reasoning.effort` for `openai/*`). If a run still finishes with `finish_reason=length` (or non-filter 0-byte text), a pre-registered 2-step recovery ladder steps reasoning down (`high -> medium -> low` or `64k -> 32k -> 16k`, raising `max_tokens` where provider headroom exists) while archiving and accounting for **all** attempts verbatim in `runs.json` and `REPORT.md`. `content_filter` outcomes are archived verbatim without wasteful identical retries.
- Complete unedited raw reports, wall-clock duration, token counts, and USD cost are published in `REPORT.md` after remediation of any serious issue affecting current users.
