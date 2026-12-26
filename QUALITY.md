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
engineering, testing, supply-chain, compiler-lint, and audit policies live in
the [Servil Software Factory Manual](https://github.com/servil-software-factory/.github/blob/main/manual/01-philosophy.md)
(named and linked below rather than duplicated here).

## What we check

| Layer | How we check it | What remains outside it |
|---|---|---|
| Assembly kernels | [The Z3 proof suites](tools/verify/README.md) compare assembled machine instructions directly against a Lean specification of BLAKE3 (`c2sp/BLAKE3/`). They check outputs, memory bounds, alignment, calling conventions, and whether branches or memory addresses depend on secrets. Coverage spans 390 x86-64 core + 51 x86-64 induction + 248 x86-64 packed cases and 511 AArch64 NEON hybrid + 36+ SME2 + 172 AArch64 packed cases (including counter tweaks, chains, and Merkle paths), plus separate suites for RISC-V scalar and RVV 1.0 (`Zve32x`/`Zvkb`) and Arm Cortex-M Thumb-2 scalar and Helium MVE. Instruction models are cross-checked against native CPUs or QEMU (and Arm's Isla specification for AArch64). On Tier 1 Windows x86-64 COFF builds, `build.rs` emits Microsoft x64 `.pdata`/`.xdata` SEH unwind tables for all 52 stack-adjusting assembly frames (verified via `llvm-readobj --unwind` and live Windows `RtlLookupFunctionEntry` / `RtlVirtualUnwind` on dedicated Windows 11 hardware). | Each harness specifies which group counts, step counts, and pointer contracts it proves. On `main`, the proofs do not cover other shapes, erasure of scratch space, the surrounding Rust (see `next` for the Lean 4 Rust API proofs), or defects in the toolchain, hardware, or emulator. |
| Rust types and invariants | Stateful types hold invariants behind private fields, checked constructors, and RAII guards (`Domain`, `Stage`, `CvStack`, `Block`, `Batch`, `TreeHasher`/`Cv`/`LastCv`, `Loan`), and internal callers go through the same checked APIs as external callers. Cheap, critical invariant checks stay active in release builds; `Pipeline` keeps its worker-facing `PipeSlot` alive for the process, frees per-pipeline storage once the `Pipeline` and last surviving `Room` drop (`Lent` observes the retained slot), and aborts if an active loan guard drops early. | Keeping loaned memory valid until its hash finishes in the `unsafe` lending call. |
| Thread schedules and memory order | [Shuttle](https://github.com/awslabs/shuttle) runs the thread pool's wake-up code and the `Pipeline` across thousands of schedules, and seventeen planted concurrency bugs each fail the `Pipeline` model. For Apple Arm64 weak ordering, `tools/check-waker-order.py` compiles wait-handshake probes (`WakerSlot`, `Park`, and `sme2_serve`'s announcement/fence paired with a synthetic Acquire load) and verifies their binary CFG fences against `RCpc` loads, rejecting unfenced controls. | Schedules Shuttle has not tried, and weak-memory paths outside those compiled probes. |
| Memory bounds | Guard-page tests and custom guard-page allocators (`tests/guard_alloc.rs`, `threads/tests/guard_alloc.rs`) place unreadable guard pages beside input and output buffers on Linux, macOS, and Windows (`VirtualAlloc` + `PAGE_NOACCESS`), so reading or writing one byte too far crashes at once. | Paths no test runs. |
| `unsafe` Rust, `debug_assert!`, and lints | Follows [Manual Chapter 4: Compiler Checks and Lints](https://github.com/servil-software-factory/.github/blob/main/manual/04-compiler-checks-and-lints.md). Every `unsafe` block across all three shipped crates (`version`, `core`, `threads`) and build scripts carries a `// Sound:` comment, and every shipped `debug_assert!` carries a `// Debug-only:` comment explaining why it cannot run in release builds; both are checked mechanically by `tools/unsafe_reasons.py` (0 undocumented blocks or `debug_assert!`s). | Whether each stated reason holds: people and audits check that. |
| Causal Testing & fault controls | Follows [Manual Chapter 2: Causal Testing](https://github.com/servil-software-factory/.github/blob/main/manual/02-causal-testing.md) ([`cargo-causal`](https://github.com/servil-software-factory/cargo-causal) red→green split checks plus cross-family semantic fault planting). Every BLAKE3 path is checked against official test vectors, the official `blake3` crate, lifecycle work-count checks (`src/lifecycle_counts.rs`), and handcrafted planted-fault controls (`pipeline_model_controls.py`, `verify/mutants.py`, `dependency_policy.py controls`). | Bugs outside tested shapes and planted fault classes. |
| Supply chain | Shipped library crates (`blake3-servil-core`, `blake3-servil`) have **zero third-party runtime or build dependencies** on every supported platform (constant-time equality lives in `src/ct.rs`, `libc` is dev-only, and `core::arch::global_asm!` assembles all kernels inside `rustc` with no C compiler). Follows [Manual Chapter 3: Supply-Chain Defenses](https://github.com/servil-software-factory/.github/blob/main/manual/03-supply-chain.md) (`git-bolt` 256-bit BLAKE3 commit/tag integrity, pinned CI/containers/tools, `--locked` builds, and `tools/dependency_policy.py` enforcing `cargo-deny` and `cargo-vet` with planted-fault controls). | Bugs or compromise in the Rust compiler, OS C library, or remaining dev/test dependencies. |
| Startup (`initialize()`) | Runs a unified six-case chained pass (~5.5 KiB total input) exercising the active scalar/SIMD execution units (including SME2 on Apple Silicon) against official BLAKE3 reference answers (plus x86-64 `LZCNT`/`BMI1` compiled-feature checks) and aborts on a mismatch. | Tampered binaries, later hardware faults, and individual unrolled static assembly variants (covered by Z3 proofs and unit tests). |
| Pre-release Simplicity & Security Audits | Every change to shipped code receives an independent cross-family AI review in a sandbox before landing. Before every stable release, BLAKE3-Servil runs two distinct organization-wide audit passes: (1) multi-family [Simplicity, Consistency, and Elegance Audits](https://github.com/servil-software-factory/.github/blob/main/manual/01-philosophy.md#simplicity-audits-hunt-for-deletions-separately-from-bugs) ([prompt template](https://github.com/servil-software-factory/.github/blob/main/manual/simplicity-audit-prompt.md)) to hunt for deletions and simplifications separately from bug-hunting, and (2) [Manual Chapter 5: Pre-Registered & Published Pre-Release Audits](https://github.com/servil-software-factory/.github/blob/main/manual/05-preregistered-audits.md) for security and correctness, with prompts and target commits committed and archived before running and unedited transcripts published verbatim (see [Past audits](#past-audits)). *(After our stateful-type redesign, 12 blinded before/after audits dropped findings 82.7%, `168 → 29`, with `0` memory-safety findings.)* | Shared AI blind spots: across fourteen audits of an earlier release candidate, only one model caught a wrong hash it held (six of nine caught it when asked to write the type's contract). No independent human security audit has been done. |

We also test the proof tools themselves by planting bugs in kernels (such as a
wrong rotation or an out-of-bounds write) and checking that the tools reject
them.

## Past audits

These links resolve directly against the repository and GitHub search so they
stay current as new releases ship:

- **Published pre-registered security & correctness audit bundles** (manifests, verbatim prompts, raw unedited transcripts, and remediation reports): [`audits/` on `next`](https://github.com/servil-software-factory/BLAKE3/tree/next/audits)
- **Pre-registered security & correctness audits and remediations (live query):** [`in:title "pre-registered"`](https://github.com/servil-software-factory/BLAKE3/issues?q=in%3Atitle+%22pre-registered%22) (and [all historical security, safety, and supply-chain audits (`in:title audit`)](https://github.com/servil-software-factory/BLAKE3/issues?q=in%3Atitle+audit))
- **Simplicity, consistency, and elegance audits (live query):** [`in:title simplicity`](https://github.com/servil-software-factory/BLAKE3/issues?q=in%3Atitle+simplicity)

## Verify a release

Stable releases follow [Manual Chapter 3 §5: Byte-Reproducible Releases and Post-Publish Verification](https://github.com/servil-software-factory/.github/blob/main/manual/03-supply-chain.md#5-byte-reproducible-releases-and-post-publish-verification),
[Manual Chapter 3 §4: `git-bolt` Integrity](https://github.com/servil-software-factory/.github/blob/main/manual/03-supply-chain.md#4-mandatory-256-bit-blake3-commit-tag-and-workflow-pin-integrity-git-bolt--jj-bolt),
and complete both [Simplicity Audits](https://github.com/servil-software-factory/.github/blob/main/manual/01-philosophy.md#simplicity-audits-hunt-for-deletions-separately-from-bugs)
and [Chapter 5 Pre-Registered Security & Correctness Audits](https://github.com/servil-software-factory/.github/blob/main/manual/05-preregistered-audits.md)
before promotion:

- **Reproducible crates:** rebuild `blake3-servil-core` and `blake3-servil` byte-for-byte from any digest-bound release tag with `sh tools/crates-release.sh` and compare published crates.io / GitHub Release artifacts against a clean rebuild with `python3 tools/release_artifacts.py <TAG> --published --rebuilt`. GitHub Actions independently verifies cross-architecture (`x86_64` and `aarch64`) build parity and publishes dual `.sha256` and `.b3` sidecar digests.
- **CLI binaries:** the `b3sum` CLI lives in [`servil-software-factory/b3sum`](https://github.com/servil-software-factory/b3sum) and ships reproducible Tier 1 release binaries per [Manual Chapter 1](https://github.com/servil-software-factory/.github/blob/main/manual/01-philosophy.md#reproducible-release-binaries-across-tier-1-platforms-including-windows-x86-64).
- **Boundary:** release tags are immutable and digest-bound (`git bolt check`), and artifacts ship with `.sha256` and `.b3` sidecars rather than GPG/Sigstore signatures; check the digests from a channel you rely on before depending on a release artifact.

## Run the tests

Building the shipped library crates requires only Rust (no C compiler).
Running the full test suite also uses [cargo-nextest](https://nexte.st)
and a C compiler (for the official `blake3` test oracle):

```sh
cargo nextest run --release --lib --tests
cargo nextest run --release --manifest-path threads/Cargo.toml --lib --tests
```

The [quality manual](docs/quality-manual.md) gives commands for the Z3 assembly
proofs and the fault controls.
