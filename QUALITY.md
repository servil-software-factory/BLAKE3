# How BLAKE3-Servil protects your results

BLAKE3-Servil computes official BLAKE3 hashes and stays within your buffers.
When a call breaks a checkable rule (such as bad shape, unaligned or short
buffers, or out-of-range tree coordinates), the call panics before returning a
wrong hash (and startup self-test failure or early drop of an active `Pipeline`
loan aborts the process); properties the library cannot inspect, such as
supplying `Cv`s produced under a mismatched key to `TreeHasher`, remain the
caller's responsibility as documented on `TreeHasher`.

The [quality manual](docs/quality-manual.md) holds BLAKE3-Servil's full
verification contracts and reproduction commands. Organization-wide
engineering and supply-chain standards live in the
[Servil Software Factory Manual](https://github.com/servil-software-factory).

## What we check

| Layer | How we check it | What remains outside it |
|---|---|---|
| Assembly kernels | Symbolic proofs check the assembled instructions against a BLAKE3 specification for the contracts and parameter shapes listed by each harness (`tools/verify/long-proofs.sh`): Arm block/chunk/output/packed/pair/counter-tweak/Merkle-climb kernels (16- and 32-byte digest shapes, including 238 AArch64 packed, SME2 separate-region hybrid `h18`/`h19`, SME2 `merkle16`, and counter-tweak cases), x86-64 block/chunk/output/packed/pair/counter-tweak/Merkle-climb kernels (including in-place aliased pair folding, zero-spill AVX-512 `merkle16`, 32-lane double-pumped AVX-512 varlen chains, 9-lane AVX2+GPR hybrid kernels, and 347 x86-64 packed & counter-tweak cases), 64-bit RISC-V scalar and RVV 1.0 (`Zve32x`/`Zvkb`) multi-lane compression and `chain32` kernels (`44` RVV cases across `VLEN=128/256`), Arm Cortex-M Thumb-2 scalar and 4-lane Helium MVE compression, `xof_many`, `range0`, and in-loop chain kernels (`chain32_trunc16`), and bounded step/group matrices for multi-step chain and counter-range kernels. Instruction-model cross-checkers (`cross_check_x86.py`, `cross_check.py`, `cross_check_sme.py`, `cross_check_riscv.py`, `cross_check_thumb.py`, including QEMU Cortex-M33/M55 execution through `steps = 255` with `u32::MAX` counter wraparound and QEMU 11.1.2 RISC-V `VLEN=64/128/256/512/1024`) and verifier unit tests (`test_thumb.py`, `test_riscv.py`) verify the verifier models directly against CPU/QEMU execution in CI. The proofs check outputs, memory bounds, alignment (including `CCR.UNALIGN_TRP = 1` on Cortex-M), the calling convention, and secret-independent branches and addresses. | Shapes outside each proof harness's matrix, stack-frame zeroization on low-level kernels, the Rust code around the kernels, and your compiler, assembler, and CPU (plus physical-board silicon errata on emulated Tier 2 targets). |
| Rust types, lints, and calls | Stateful types hold invariants behind private fields, checked constructors, and RAII guards (`Domain`, `Stage`, `CvStack`, `Block`, `Batch`, `TreeHasher`/`Cv`/`LastCv`, `Loan`), and internal callers go through the same checked APIs as external callers (`hazmat` is gone). Crate `[lints]` tables deny `unsafe_op_in_unsafe_fn`, `unused_must_use`, `unreachable_patterns`, `clippy::correctness`, and narrowing `as` casts (`clippy::cast_possible_truncation = "deny"`, zero shipped suppressions). Cheap, critical invariants run in every build; `Pipeline` keeps its worker-facing `PipeSlot` alive for the process, frees per-pipeline storage once the `Pipeline` and last surviving `Room` drop (`Lent` observes the retained slot), and aborts if a loan guard drops early; `tools/counts.py` blocks rising counts of undocumented `unsafe`, undocumented `debug_assert!`, `debug_assert!`, silent narrowings, and truncation allows. | Keeping loaned memory valid until its hash finishes in the `unsafe` lending call. |
| Thread schedules and memory order | [Shuttle](https://github.com/awslabs/shuttle) runs the thread pool's wake-up code and the `Pipeline` across thousands of schedules, and seventeen planted concurrency bugs each fail the `Pipeline` model. For Apple Arm64 weak ordering, `tools/check-waker-order.py` compiles wait-handshake probes (`WakerSlot`, `Park`, and `sme2_serve`'s announcement/fence paired with a synthetic Acquire load) and verifies their binary CFG fences against `RCpc` loads, rejecting unfenced controls. | Schedules Shuttle has not tried, and weak-memory paths outside those compiled probes. |
| Memory bounds | Guard-page tests and custom guard-page allocators (`tests/guard_alloc.rs`, `threads/tests/guard_alloc.rs`) place unreadable guard pages beside input and output buffers, so reading or writing one byte too far crashes at once. | Paths no test runs. |
| `unsafe` Rust and `debug_assert!` | Every `unsafe` block across all three shipped crates (`version`, `core`, `threads`) and build scripts carries a `// Sound:` comment, and every shipped `debug_assert!` carries a `// Debug-only:` comment explaining why it cannot run in release builds; both are verified by `tools/unsafe_reasons.py` (0 undocumented blocks or `debug_assert!`s). | Whether each stated reason holds: people and audits check that. |
| Causal Testing | Every path is checked against official BLAKE3 test vectors and outputs from the official `blake3` crate, plus arithmetic work-count lifecycle tests (`src/lifecycle_counts.rs`). **Causal Testing** (`cargo-causal`) splits each commit's tests from its code to verify red→green causality (`--mode fix` requires `BASE + test_diff` to fail at runtime and `HEAD` to pass; default `auto` mode passes commits whose tests fail to compile on `BASE` due to new/changed symbols and relies on Rule 2 semantic fault planting), paired with cross-family AI semantic fault planting in Rule 2 reviews and handcrafted planted-fault controls (`pipeline_model_controls.py`, `verify/mutants.py`, `dependency_policy.py controls`). | Bugs outside tested shapes and planted fault classes. |
| Supply chain | Shipped library crates (`blake3-servil-core`, `blake3-servil`) have **zero third-party runtime or build dependencies** on every supported platform (`src/ct.rs` replaces `constant_time_eq`, `libc` is dev-only in `6366776f`, and `core::arch::global_asm!` replaces `cc` in `e36ef4d1` / `#487`). CI actions, containers, and bootstrap tools are pinned by full SHA/digest; builds run `--locked`; `tools/dependency_policy.py` enforces `cargo-deny` and `cargo-vet` with ten planted-fault controls. | Bugs or compromise in the Rust compiler, OS C library, or remaining dev/test dependencies. |
| Startup (`initialize()`) | Runs a unified six-case chained pass (~5.5 KiB total input) exercising the active scalar/SIMD/SME2 hardware execution units against official BLAKE3 reference answers (plus x86-64 `LZCNT`/`BMI1` compiled-feature checks) and aborts on a mismatch. | Tampered binaries, later hardware faults, and individual unrolled static assembly variants (covered by Z3 proofs and unit tests). |
| Landing & release reviews | Every change to shipped code gets a cross-family AI landing review (Rule 2) in a sandbox on our build host (`review-landing`). Before each stable release, multiple separate AI agents using leading-edge models with measured recall on a real defect tree audit the source, stateful types' contracts, and the final version diff. *(After `#499`'s stateful-type rollout, 12 blinded before/after GPT Astra audits dropped findings 82.7%, `168 → 29`, with `0` memory-safety findings.)* | Shared AI blind spots: of fourteen audits of the 0.10 candidate, one model reported the wrong hash it held (six of nine found it when asked to write the type's contract). No independent human security audit has been done. |

We also test the proof tools by planting bugs in kernels (such as a wrong
rotation or an out-of-bounds write) and checking that the tools reject them.

## Verify a release

The published Rust library crates build reproducibly from the release tag,
byte for byte (`sh tools/crates-release.sh` and `tools/release_artifacts.py`).
The `b3sum` CLI lives in [`servil-software-factory/b3sum`](https://github.com/servil-software-factory/b3sum).
GitHub Actions rebuilds them on each release and compares each builder's output
independently against the published release artifacts and their digest files.
Release tags are locked against changes.

Releases are not cryptographically signed. Check the SHA-256 and BLAKE3 digests
from a channel you rely on before running or depending on a release artifact.

## Run the tests

Building the shipped library crates requires only Rust (no C compiler).
Running the full test suite also uses [cargo-nextest](https://nexte.st)
and a C compiler (for the official `blake3` test oracle):

```sh
cargo nextest run --release --lib --tests
cargo nextest run --release --manifest-path threads/Cargo.toml --lib --tests
```

The [quality manual](docs/quality-manual.md) gives commands for the assembly
proofs and the fault controls.
