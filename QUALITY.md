# How we check BLAKE3-Servil

BLAKE3-Servil computes standard BLAKE3 hashes, and it computes them fast. Much of the speed comes from hand-written assembly, where one wrong rotation, or one byte read past the end of a buffer, can hide behind a great many passing tests.

So we check the machine code itself. We assemble the kernels and use the Z3 solver to check the resulting instructions against our Lean 4 formalization of the [C2SP BLAKE3 specification](https://c2sp.org/BLAKE3). For the inputs and preconditions stated by each proof, we check functional equivalence, buffer bounds, calling-convention preservation, and that no branch or memory address depends on secret input (these proofs do not defend against all hardware microarchitectural side channels). Then we plant bugs in the kernels and make sure the proofs reject each one. We rely on a check once we have seen it catch a real mistake.

The Rust around the kernels is tested against fixed golden test vectors, not an oracle implementation. At startup the library hashes known inputs, and it aborts if an answer is wrong. Hand it a buffer that is too short, and it panics before it returns a wrong hash.

## Run the tests

Building and testing the library takes only Rust and [cargo-nextest](https://nexte.st).

```sh
cargo nextest run --release --lib --tests
cargo nextest run --release --manifest-path threads/Cargo.toml --lib --tests
```

## Run the formal proofs locally

You can replay the formal-verification suites locally without Docker or containers. The runner (`tools/verify/local.py`) requires Python 3.12+ and uses only the Python standard library; individual profiles require the local tools listed below. (Runtime tests use `cargo nextest` above, and release reproducibility uses [Verify a release](#verify-a-release) below.)

### Quick start (setup, environment check, and `fast` profile)

Run all commands from the repository root. Put the Python virtual environment anywhere outside the checkout and activate it so `z3-solver` is visible both directly and under isolated `python3 -I` mode (used by `tools/verify/api/run.py --arm-chunk`):

```sh
# 1. Create a Python 3.12+ virtual environment with Z3 >= 4.15 (do not use 4.13.3):
python3 -m venv "$HOME/.venvs/blake3-verify"
. "$HOME/.venvs/blake3-verify/bin/activate"
python3 -m pip install 'z3-solver>=4.15'

# 2. Provision the pinned Lean 4.36.0 toolchain (includes `leanexport` and
#    `leanchecker-paranoid`, which bare `elan` does not ship; ~760 MiB download,
#    ~12 GiB unpacked in ~/.cache/blake3-servil-api-verify/).
#    On macOS first install GNU timeout: `brew install coreutils` (and `brew install llvm` for RISC-V).
python3 tools/verify/api/run.py --bootstrap-only

# 3. Inspect prerequisites without running any proofs:
python3 tools/verify/local.py --doctor --profile fast

# 4. Run the fast specification, invariant, and self-test profile (~1.5 min on Apple M6):
python3 tools/verify/local.py --profile fast
```

> **What a successful `fast` run means:** The Lean 4 specifications, Lean→Z3 generated spec synchronization, `unsafe`/`debug_assert!` rationale audit, crash-only MIR Drop audit, and verifier self-tests passed. It does **not** replay the Rust API proofs or the assembled-kernel proofs — use `api` and `kernels` below for those.

### Replay implementation proofs (`api`, `kernels`, `full`)

Before choosing a kernel command, check your host limits:

- **Complete kernel matrix (`kernels` / `full`):** Requires **Linux** (AArch64 or x86-64 with `gcc-aarch64-linux-gnu`) and **>= 24 GiB RAM** for the 55 wide AVX-512 cases in `prove_x86.py` (up to 22 GiB each). Note that `--x86-representative` still includes all 55 wide cases; use `--x86-no-wide` on 16 GiB Linux hosts.
- **macOS (Apple Silicon):** Runs `fast`, `api`, `prove_sme2.py` (all 41 SME2 cases), `prove_packed_aarch64.py`, `prove_output_aarch64.py`, `prove_thumb.py`, all 442 non-wide x86 cases, and `prove_riscv.py` (using either `brew install llvm` or `rustc --target=riscv64gc-unknown-linux-gnu` + rustup `llvm-tools`). Pass `--darwin-kernels` to omit the two Linux-only items (`prove_hybrid.py` and the 55 `prove_x86.py` wide cases) explicitly.

```sh
# Preview exact shell-quoted commands before running anything:
python3 tools/verify/local.py --list --profile api

# Replay all 14 Rust-to-C2SP Lean 4 API proof suites (100% of `blake3-servil-core`, dev + release + assumption ledger + Arm64 handoff):
python3 tools/verify/local.py --profile api --jobs 4

# Replay assembly-kernel proofs (single fast ISA, Linux 16 GiB non-wide x86, or macOS subset):
python3 tools/verify/local.py --profile kernels --isa thumb
python3 tools/verify/local.py --profile kernels --isa x86 --x86-no-wide
python3 tools/verify/local.py --profile kernels --isa aarch64 --darwin-kernels

# Run all three layers serially on a >= 24 GiB Linux host (saving logs to a new dir outside the repo):
python3 tools/verify/local.py --profile full --jobs 4 --log-dir "$HOME/tmp/blake3-verify-logs"
```

| Profile | What a successful run checks | Additional tools (beyond Python 3.12+) | Typical wall-clock |
|---|---|---|---|
| `fast` | Lean 4 specs, Lean→Z3 spec sync, `unsafe`/`debug_assert!` audit, crash-only MIR Drop audit, verifier self-tests | `z3-solver >= 4.15` (venv), Lean 4 + `leanexport` + `leanchecker-paranoid`, `rustup` (with standard targets or `--install-targets`) | ~1.5 min (Apple M6) |
| `api` | All 14 Rust-to-C2SP Lean 4 API proof suites covering 100% (`89/89`) of `blake3-servil-core`'s public API and `blake3-servil-multithreaded`'s `std::io`, owning-batch, and lane/wire/fold wrappers (475 claims, 285 planted controls, `dev` + `release`), assumption ledger (`--guarantee`), and Arm64 release machine-code handoff (`--arm-chunk`) | `rustup`, `cargo`, `curl`, `zstd`, GNU `timeout -k`, `z3-solver >= 4.15` in a venv (supported hosts: Linux x86-64/arm64, Apple Silicon macOS) | ~6–15 min (warm cache) |
| `kernels` | Assembled machine code vs. the Lean 4 BLAKE3 formalization across AArch64, x86-64, Cortex-M, and RISC-V 64 (RV64I + RVV) | `z3-solver >= 4.15`, Clang/LLVM >= 17 (`llvm-objdump`, `ld.lld`); Linux + >= 24 GiB RAM for full matrix | 7.5 s (`thumb`) to ~45 min (full) |
| `full` | `fast` → `api` → `kernels` in strict serial order | Union of the above | ~1 hour |

**No silent skips:** `local.py` fails closed in `--doctor` if any prerequisite for the requested profile is missing rather than silently dropping checks. Any reduced-coverage opt-out (`--no-mir`, `--no-arm-chunk`, `--x86-no-wide`, `--x86-representative`, `--sme2-fast`, `--darwin-kernels`) must be passed explicitly and is printed as `OMITTED:` in the final summary and `summary.json`. Pass `--log-dir <new-dir>` (must not exist yet and must be outside the repository checkout) to archive per-step logs. A zero exit status means every planned step succeeded; exit 1 means a prerequisite or proof failed; exit 2 means invalid flags or log-dir path.

The [live verification scorecard](docs/verification-scorecard.md), the [quality manual](docs/quality-manual.md#proofs), and [`tools/verify/api/README.md`](tools/verify/api/README.md) list every underlying script, exact claim and case count, pinned toolchain version, assumption, and planted-fault control (including `tools/verify/api/run.py --controls` and `--require-closed`, which fails while any open premise remains in the assumption ledger).

## What we check, and where each check stops

| Layer | How we check it | Where it stops |
|---|---|---|
| Assembly kernels | [Z3 proofs](tools/verify/README.md) check assembled machine code against our Lean 4 formalization of the C2SP BLAKE3 specification across AArch64 (NEON/SME2), x86-64 (SSE4.1/AVX2/AVX-512/Zen 5), Arm Cortex-M (Thumb-2/Helium MVE), and RISC-V 64 (RV64I scalar and RVV `Zve32x`/optional `Zvkb` across VLEN 128, 256, 512, and parametric VLEN >= 512 for every crate-callable `vl`). | The input shapes and preconditions each proof states, instruction models (checked against hardware/QEMU/Arm Isla), the toolchain, and hardware microarchitectural side channels. |
| Rust interfaces | Private fields and checked constructors reject bad input; [Lean 4 API proofs](tools/verify/api/README.md) check 100% (`89/89`) of `blake3-servil-core`'s public Rust entry points (enforced by CI) and `blake3-servil-multithreaded`'s `std::io`, owning-batch, and lane/wire/fold wrappers in both `dev` and `release` builds; `check_mir_drops.py` runs the crash-only MIR Drop audit (confirming only `Sme2Turn` and `Failed` have `Drop` impls); and guard pages crash any test that strays one byte out of bounds. | Extraction and modeling boundaries listed by `--guarantee` and [`docs/verification-scorecard.md`](docs/verification-scorecard.md), the multithreaded `Pipeline` / pool concurrency layer (covered by Shuttle and safe `Pipeline::scope` lifetimes), and combining only subtree chaining values computed under the same key. |
| Threads | [Shuttle](https://github.com/awslabs/shuttle) runs the thread pool and pipeline through thousands of schedules, and must catch the concurrency bugs we plant. | Schedules it has not tried; the thread pool and `Pipeline` are tested under Shuttle rather than proved in Lean 4. |
| `unsafe` Rust | Every block carries a `// Sound:` comment giving its reason, enforced by `tools/unsafe_reasons.py`. | The script finds a missing reason; reviews and audits judge a weak one. |
| Behavior | Tests check results against fixed golden test vectors (not an oracle implementation), and each bug fix brings a test that catches the bug on the old code. | The shapes the tests cover. |
| Supply chain | The shipped libraries have no third-party runtime or build dependencies. Even constant-time comparison is our own, in [`src/ct.rs`](src/ct.rs). | The Rust compiler, the system C library, and development tools. |
| Correctness & security audits | Every change gets an independent AI review from a different model family; before each release, multiple independent model families run [simplicity](https://github.com/servil-software-factory/.github/blob/main/manual/simplicity-audit-prompt.md) and [pre-registered security audits](https://github.com/servil-software-factory/.github/blob/main/manual/07-preregistered-audits.md) with prompts and raw transcripts published. | What the models notice with those prompts; audits work alongside tests and proofs. |

The assembly proofs cover kernels used across Tier 1 targets (Linux and Windows x86-64, macOS and Linux AArch64, and bare-metal targets sharing those kernels, all tuned on dedicated hardware) and Tier 2 targets sharing those kernels (Intel macOS, Windows AArch64, and FreeBSD, OpenBSD, and NetBSD — including execute-only `.text` / XOM-safe `.rodata` schedules across all AArch64 kernels for OpenBSD/arm64). Tier 2 RISC-V 64 (RV64I and RVV across all crate-callable `(VLEN, vl)` shapes) and bare-metal Arm Cortex-M (Thumb-2 and Helium MVE) kernels meet the same Z3 formal-check and CI/QEMU correctness bar, without dedicated-hardware tuning.

## Audits you can read

Every change to shipped code goes through an independent AI review from a different model family before it lands. Before each stable release, AI models from at least two independent families audit the full crate for security and correctness. Models trained by different companies have different blind spots, and one will often stop at a line another passed over. We publish the prompts before the audit begins and the raw transcripts after it ends, unedited, so you can compare what we asked with what we were told.

The question matters as much as the model. Across fourteen audits of one release candidate, a single model caught a wrong hash. Asked to write down the contract of the type involved, six of nine caught it.

A separate [simplicity audit](https://github.com/servil-software-factory/.github/blob/main/manual/simplicity-audit-prompt.md) looks only for things to delete.

- [Live formal-verification scorecard (`docs/verification-scorecard.md`)](docs/verification-scorecard.md)
- [`v0.22.0` pre-registered 3-family security audit (`audits/v0.22.0/REPORT.md`, 54 runs)](audits/v0.22.0/REPORT.md) and [`v0.22.0-addendum` (`audits/v0.22.0-addendum/REPORT.md`, 12 runs)](audits/v0.22.0-addendum/REPORT.md)
- [All published audits: plans, prompts, transcripts, and reports](https://github.com/servil-software-factory/BLAKE3/tree/next/audits)
- [Pre-registered audits and their fixes](https://github.com/servil-software-factory/BLAKE3/issues?q=in%3Atitle+%22pre-registered%22)
- [All audit issues](https://github.com/servil-software-factory/BLAKE3/issues?q=in%3Atitle+audit)
- [Simplicity audits](https://github.com/servil-software-factory/BLAKE3/issues?q=in%3Atitle+simplicity)

## Verify a release

From a clean checkout of the release tag, build the crates, then compare them with the published ones:

```sh
sh tools/crates-release.sh
python3 tools/release_artifacts.py <TAG> --published --rebuilt
```

A match shows that the published crates are, byte for byte, what the tagged source produces. Releases ship with SHA-256 and BLAKE3 digests in place of publisher signatures, so get the digests from a channel you verify. The command-line tool has its own home and its own releases at [`b3sum`](https://github.com/servil-software-factory/b3sum).

## How we work

The Servil manual explains the methods behind this page:

1. [Philosophy](https://github.com/servil-software-factory/.github/blob/main/manual/01-philosophy.md)
2. [Contracts, modes, and shifting obligation to callers](https://github.com/servil-software-factory/.github/blob/main/manual/02-contracts-and-caller-obligations.md)
3. [Crash-only fault handling](https://github.com/servil-software-factory/.github/blob/main/manual/03-crash-only.md)
4. [Causal testing](https://github.com/servil-software-factory/.github/blob/main/manual/04-causal-testing.md)
5. [Supply chain](https://github.com/servil-software-factory/.github/blob/main/manual/05-supply-chain.md)
6. [Compiler checks and lints](https://github.com/servil-software-factory/.github/blob/main/manual/06-compiler-checks-and-lints.md)
7. [Pre-registered audits](https://github.com/servil-software-factory/.github/blob/main/manual/07-preregistered-audits.md)
8. [Formal verification](https://github.com/servil-software-factory/.github/blob/main/manual/08-formal-verification.md)
