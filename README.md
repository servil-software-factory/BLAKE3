# BLAKE3-Servil

A fast implementation of the [BLAKE3](https://c2sp.org/BLAKE3) cryptographic hash function, with
machine-checked assembly kernels for AArch64, x86-64, RISC-V 64, and Arm Cortex-M, from the
[Servil Software Factory](https://github.com/servil-software-factory).

Two crates live in this repository:
- **`blake3-servil-core`** — the single-threaded, strictly `#![no_std]` library with every proved
  assembly kernel and zero `alloc` or background threads.
- **`blake3-servil-multithreaded`** — re-exports `blake3-servil-core` and adds a shared worker pool,
  `std::io` adapters, owning batches, and the streaming `Pipeline`.

**Before 1.0.** The Servil Software Factory aims at software that serves its users reliably
and loyally; [its page](https://github.com/servil-software-factory) says how, and what it
promises for a project it supports. It counts a project as supported from version 1.0.
[SECURITY.md](SECURITY.md) says what we do
about a vulnerability today, and the API may still change between minor versions.

## Contract

What callers may rely on — and what stays internal. Full crate-level contracts live under
`# Contract` in [`blake3-servil-core`](src/lib.rs) ([docs.rs](https://docs.rs/blake3-servil-core/#contract))
and [`blake3-servil-multithreaded`](threads/src/lib.rs) ([docs.rs](https://docs.rs/blake3-servil-multithreaded/#contract)).

- **BLAKE3 specification:** every call computes the BLAKE3 hash and XOF function as defined
  mathematically in the [C2SP BLAKE3 specification](https://c2sp.org/BLAKE3) (formalized in
  Lean 4 in [`c2sp/BLAKE3/`](c2sp/BLAKE3/)), with zero third-party runtime or C-compiler build
  dependencies.
- **Explicit initialization (no silent lazy init):** call `initialize()` once before single-threaded
  hashing, or `initialize_multithreaded(...)` once before hashing (which initializes both
  single-threaded and multithreaded paths). Calling hashing APIs before initialization completes
  panics loudly in every build.
- **Strict `#![no_std]` / zero-`alloc` / zero-thread core:** `blake3-servil-core` never links
  `std` or `alloc`, starts zero threads, and has zero Cargo feature flags. The worker pool,
  `std::io` adapters, and owning batch helpers live in `blake3-servil-multithreaded`.
- **Software-level key-independent timing:** secret key bytes (including derived keys) select
  neither branches, memory-access addresses, nor kernels.
- **Crash-only fail-stop & no memory wiping:** a startup self-test mismatch or internal pool
  invariant failure terminates the process immediately with zero fail-stop I/O, threads, or timers
  (`abort()` on Unix, `TerminateProcess` on Windows, architectural trap on bare-metal). Neither
  crate wipes memory or provides `Zeroize`.
- **Supported platforms:** Tier 1 (proved and native-tuned: x86-64 Linux/Windows, AArch64
  Linux/macOS, plus bare-metal) and Tier 2 (proved and CI/emulated, without dedicated-hardware
  tuning: Intel macOS, Windows AArch64, FreeBSD/OpenBSD/NetBSD, 64-bit RISC-V, and Arm Cortex-M;
  see the full target list below). Unsupported targets fail at build time.
- **What stays internal:** pre-1.0 Rust APIs may change between minor versions; internal kernel
  selection, scratch mechanics, and panic message prose are internal implementation details rather
  than compatibility guarantees.

## How fast

<img src="docs/images/hash-epyc-128mib.svg" alt="Hashing one 128 MiB message on an AMD EPYC 9255: BLAKE3 on every core and on one core, beside SHA-256, SHA-1 and SHA3-256, in GB/s" width="720">

Speed depends on your machine and on how your program hashes.
[bench-hashes](https://github.com/servil-software-factory/bench-hashes) measures both on your own
computer; its published maps cover an [Apple M6](https://servil-software-factory.github.io/bench-hashes/benchmark-results/latest/AppleM6/bench-hashes.map.html),
an [AMD Ryzen 7 9700X](https://servil-software-factory.github.io/bench-hashes/benchmark-results/latest/AMDRyzen79700X8CoreProcessor/bench-hashes.map.html),
an [AMD Ryzen 9 3900X on Windows 11](https://servil-software-factory.github.io/bench-hashes/benchmark-results/latest/AMDRyzen93900X12CoreProcessor/bench-hashes.map.html),
an [AMD EPYC 9255](https://servil-software-factory.github.io/bench-hashes/benchmark-results/latest/AMDEPYC925524CoreProcessor/bench-hashes.map.html),
an [AMD EPYC 7443](https://servil-software-factory.github.io/bench-hashes/benchmark-results/latest/AMDEPYC744324CoreProcessor/bench-hashes.map.html),
and an [Intel Xeon Gold 6330](https://servil-software-factory.github.io/bench-hashes/benchmark-results/latest/IntelRXeonRGold6330CPU200GHz/bench-hashes.map.html);
[an overview](https://servil-software-factory.github.io/bench-hashes/) sets every machine side by side.

For independent third-party benchmarking in djb's eBACS / SUPERCOP harness,
`tools/supercop_export.py` generates a deterministic zero-Rust C99 + assembly
bundle from our proved kernels (verified in CI for KATs, zero IFUNC/constructors,
namespace hygiene, and Linux `SECCOMP_MODE_STRICT`); see
[supercop/README.md](supercop/README.md) for quiet native SUPERCOP comparisons
against upstream `crypto_hash/blake3`.

We measure and tune on one memory node. On Linux, the library keeps its
workers on one node, within the CPUs the initializing thread is allowed:
that thread's node or, where another node holds at least twice as many
of those CPUs, the node that holds the most. The application still controls
its own threads and buffer placement. This is for speed, and no hash depends
on it. On a machine with several memory nodes it needs the node topology
under `/sys/devices/system` to be readable and `sched_setaffinity` to be
allowed: where a sandbox hides the one, no node is chosen, and where it
refuses the other for a thread, that thread runs on the CPUs it has. (A pool
of one thread asked for by number,
`initialize_multithreaded(NonZeroUsize::new(1))`, has no workers, so it
reads no topology and binds nothing.)

## Formal verification

You can replay the proofs for BLAKE3-Servil’s Rust API and assembled machine code on your own machine. No containers needed.

**AI systems wrote BLAKE3-Servil under Zooko’s direction.** Several families of AI models conducted pre-registered security audits. See the [v0.22.0 audits](audits/v0.22.0/), [addendum](audits/v0.22.0-addendum/), and [quality checks](QUALITY.md).

### Run the proofs locally

Run all commands from the repository root.

**1. Check your setup.** This command reports what’s installed without running any proofs:

```sh
python3 tools/verify/local.py --doctor
```

You’ll need Python 3.12 or later with `z3-solver>=4.15` in a virtual environment. On macOS, run `brew install coreutils` for GNU `timeout`. Then install the pinned Lean 4.36.0 toolchain:

```sh
python3 tools/verify/api/run.py --bootstrap-only
```

**2. Run a quick check.** This checks the formal specification and the verification tools. **It does not replay the Rust API or assembly proofs.**

```sh
python3 tools/verify/local.py --profile fast
```

**3. Replay the Rust API proofs:**

```sh
python3 tools/verify/local.py --profile api
```

**4. Replay the assembly proofs:**

```sh
python3 tools/verify/local.py --profile kernels
```

The full assembly suite requires Linux with at least 24 GiB of RAM. On macOS or a Linux machine with 16 GiB, you can run a subset. See [Run the formal proofs locally](QUALITY.md#run-the-formal-proofs-locally) for setup, commands, and timings.

### What the proofs cover

- **Machine code:** Z3 checks the assembled code against our Lean 4 version of the [BLAKE3 specification](https://c2sp.org/BLAKE3). Under the conditions stated for each proof, the code produces the specified output, stays within buffer bounds, and follows the calling convention. Secrets do not affect which branches it takes or which memory addresses it accesses.
- **Rust API:** Lean 4 checks the public API of `blake3-servil-core` and the I/O and batch wrappers in `blake3-servil-multithreaded`, in both `dev` and `release` builds. See the [proof coverage scorecard](docs/verification-scorecard.md).

**The worker pool and streaming `Pipeline` are tested, not formally proved.** We use Shuttle to test concurrent execution and deliberately introduce faults to check that the tests catch them.

See [What we check, and where each check stops](QUALITY.md#what-we-check-and-where-each-check-stops) for the assumptions and limits of each check.

## Using it

```toml
[dependencies]
# Single-threaded, strictly #![no_std] core library:
blake3-servil-core = { git = "https://github.com/servil-software-factory/BLAKE3", rev = "<the release's commit>", version = "=<X.Y.Z+hash>" }
# Or, with multithreading, std::io adapters, and streaming Pipeline:
# blake3-servil-multithreaded = { git = "https://github.com/servil-software-factory/BLAKE3", rev = "<the release's commit>", version = "=<X.Y.Z+hash>" }
```

In a clone with the [release](https://github.com/servil-software-factory/BLAKE3/releases)
tag, replace `TAG` with its full name. Use `git rev-parse 'TAG^{commit}'`
for `rev` and the package version in `git show TAG:Cargo.toml`
for `version` (note: Cargo ignores build metadata after `+` when matching
version requirements, so `rev` pins the exact commit). The `+b3-` suffix
in the crate version carries the 52-character base32 `git-bolt` BLAKE3
digest of its parent commit; the release tag carries the digest of the
tagged commit itself: see [Checking what you downloaded](SECURITY.md#checking-what-you-downloaded).

`blake3_servil_core::BUILD_VERSION` (also re-exported as `blake3_servil_multithreaded::BUILD_VERSION`) reports the full version. Development builds
include the commit, and builds with local changes also include the Git tree
ID: `X.Y.Z+dev.<commit>.dirty.<tree>`.

```rust
// With `blake3-servil-core` (or substitute `blake3_servil_multithreaded` when depending on `blake3-servil-multithreaded`):
blake3_servil_core::initialize(); // once during startup, before any other call
let hash = blake3_servil_core::convenience::hash(b"foobarbaz");
```

### Initialization and crash-only contract (no `catch_unwind`)

**Startup coordination:** call `blake3_servil_core::initialize()` once during single-threaded process startup (or under caller-side synchronization) before constructing `Hasher`/`TreeHasher`/`Compressor`, hashing, spawning hashing threads, or calling `fork()`. Once `initialize()` has completed, later calls from any thread are idempotent no-ops; calling `initialize()` concurrently while the initial self-test is still running violates this contract and fails-stop immediately. Multithreaded applications that prefer library-managed concurrent startup coordination can call `blake3_servil_multithreaded::initialize_multithreaded(...)` (which synchronizes via `std::sync::OnceLock`).

In order to make `blake3-servil-core` as secure as possible, we support *only* abort/crash on fault or panic, and disallow any recovery or catch functionality. The benefits include preventing cryptographically-dangerous re-use or disclosure of data after a fault, supporting 100% (`92/92`) Lean 4 formal verification of `blake3-servil-core`'s public API (enforced in CI), and simplifying the code base so that our security and correctness auditing can focus on remaining risks.

`blake3-servil-core` builds out of the box under both `panic = "abort"` and Cargo's default `panic = "unwind"` (without requiring downstream `Cargo.toml` edits): it contains zero unwind-cleanup logic and wraps post-preflight mutating paths with a fail-stop abort guard so any panic after mutation begins terminates the process immediately even under `catch_unwind`. If you require `catch_unwind` recovery behavior, be advised that `blake3-servil-core` does not currently support that use case. Your options include using a different implementation of BLAKE3 (see our list of alternative implementations in [About BLAKE3](#about-blake3)), or forking the source code to add support for `catch_unwind` yourself.

`blake3-servil-core` is strictly `#![no_std]` with zero `alloc` usage, zero Cargo features, zero background threads, and zero third-party runtime or build dependencies (no C compiler needed). It provides all single-threaded hashing paths — including `hash_many` on packed `&[[u8; N]]` slices (`N` = 16, 32, or 64), single-block compression with 64-bit counters, chain and Merkle path operations, extended output (`OutputReader::fill`), zero-alloc `Batch::from_blocks` / `Batch::from_blocks_with`, and stack-waved `hash_each` / `hash_each_slices` across x86-64 (SSE4.1/AVX2/AVX-512), AArch64 (NEON/SME2), Tier 2 64-bit RISC-V (`RV64I` + `RVV 1.0 Zve32x/Zvkb`), and Tier 2 Arm Cortex-M (Thumb-2 scalar + 4-lane Helium MVE) — and builds for bare-metal `x86_64-unknown-none`, `aarch64-unknown-none`, `riscv64gc-unknown-none-elf`, `thumbv8m.main-none-eabi`, and `thumbv8m.main-none-eabihf` as well as Linux, macOS (Tier 1 AArch64 and Tier 2 Intel `x86_64-apple-darwin`), Tier 1 Windows x86-64 (`x86_64-pc-windows-msvc`/`gnu`), and Tier 2 Windows AArch64 (`aarch64-pc-windows-msvc`/`gnu`). `blake3-servil-multithreaded` wraps `blake3-servil-core` with `std::io` adapters (`Hasher::update_reader`, `Hasher::update_reader_with_buf`, `throughput::hash_reader_multithreaded`, `Write`, `OutputReader`'s `Read`/`Seek`), owning heap-allocated `OwnedBatch::new` and 128-byte-aligned `Packed<N>` for the same three widths, and multithreading: a multithreaded form of each call (including `throughput::hash_blocks_multithreaded`), and the `Pipeline`, which hashes a stream of messages as they arrive (with streaming `room`/`commit`, zero-copy caller-owned buffers via `Pipeline::new` + `Pipeline::owned`, 100% safe zero-copy borrowed slices via `Pipeline::scope` + `ScopedPipeline::lent`, fixed-length `OwnedBatch` and `Packed<N>` batches via `Pipeline::batch`, and per-message `Mode` via `Pipeline::message_with`).

The crate documentation covers [`blake3-servil-core`](https://servil-software-factory.github.io/BLAKE3/blake3_servil_core/)
and [`blake3-servil-multithreaded`](https://servil-software-factory.github.io/BLAKE3/blake3_servil_multithreaded/).
The command-line tool `b3sum` lives in its own repository,
[`servil-software-factory/b3sum`](https://github.com/servil-software-factory/b3sum),
and the deprecated/experimental C API wrapper was split out into
[`servil-software-factory/blake3-servil-c`](https://github.com/servil-software-factory/blake3-servil-c)
(not supported).

`blake3-servil-core` runs on Tier 1 64-bit little-endian Arm (Linux GNU/musl, macOS, and bare-metal `aarch64-unknown-none`) and x86-64 (Linux GNU/musl, Windows `x86_64-pc-windows-msvc`/`gnu`, and bare-metal `x86_64-unknown-none`, on a CPU with SSSE3 and SSE4.1: Intel since 2008, AMD since 2011 — using the exact same Z3-proved x86-64 SSE4.1/AVX2/AVX-512 assembly via `core::arch::global_asm!` with zero C compiler required, Win64 COFF `.pdata`/`.xdata` SEH unwind tables for every non-leaf assembly frame, guard-page allocation tests, and native Windows 11 hardware benchmarks), plus Tier 2 Intel macOS (`x86_64-apple-darwin`, same Z3-proved x86-64 SSE4.1/AVX2/AVX-512 Mach-O assembly via `core::arch::global_asm!` with zero C compiler, natively CI-tested on GitHub Actions Intel macOS), Tier 2 Windows AArch64 (`aarch64-pc-windows-msvc` and `aarch64-pc-windows-gnu`, build-verified AArch64 NEON assembly via `core::arch::global_asm!`), Tier 2 FreeBSD, OpenBSD, and NetBSD (the Linux targets' System V ELF assembly, with execute-only `.text` / XOM-safe `.rodata` schedules across all AArch64 kernels for OpenBSD/arm64; FreeBSD x86-64 natively CI-tested in a virtual machine, the others build-verified), Tier 2 64-bit RISC-V (`riscv64gc-unknown-linux-gnu` and bare-metal `riscv64gc-unknown-none-elf`), and Tier 2 Arm Cortex-M (`thumbv8m.main-none-eabi` and `thumbv8m.main-none-eabihf`: Thumb-2 scalar by default for Cortex-M33 and up, plus 4-lane Helium MVE when built with `-C target-cpu=cortex-m55`, `cortex-m85`, `cortex-m52`, or `+mve`; firmware targeting Helium MVE must enable `SCB->CPACR` CP10/CP11 before calling `initialize()`). Tier 2 targets meet the same formal-proof, cross-check, and CI-test correctness bar as Tier 1, without dedicated-hardware tuning or physical-board timing claims (silicon errata and board-specific quirks rely on community hardware reports). Builds use the latest stable Rust; `blake3-servil-multithreaded` runs on the OS-backed targets (Linux GNU/musl, macOS, Tier 1 Windows x86-64, Tier 2 Windows AArch64, and Tier 2 FreeBSD/OpenBSD/NetBSD); [`BLAKE3-team/BLAKE3`](https://github.com/BLAKE3-team/BLAKE3) serves other platforms and portable Rust.

## About BLAKE3

BLAKE3 is a cryptographic hash function: fast, secure, and parallel, serving as a hash,
MAC, KDF and XOF. It was designed by Jack O'Connor, Samuel Neves, Jean-Philippe Aumasson
and Zooko; the [paper](https://github.com/BLAKE3-team/BLAKE3-specs/blob/master/blake3.pdf)
gives the design and [C2SP](https://c2sp.org/BLAKE3) the specification. It is not a
password hash; for passwords, use [Argon2](https://github.com/P-H-C/phc-winner-argon2).

Other implementations:
- [`BLAKE3-team/BLAKE3`](https://github.com/BLAKE3-team/BLAKE3) in Rust and C (and its [reference implementation](https://github.com/BLAKE3-team/BLAKE3/blob/master/reference_impl/reference_impl.rs), the clearest place to see how BLAKE3 works)
- [Commonware](https://github.com/commonwarexyz/monorepo) (`commonware-cryptography-blake3`) in Rust
- [lukechampine.com/blake3](https://github.com/lukechampine/blake3) in Go and [zeebo/blake3](https://github.com/zeebo/blake3) in Go

## What comes from `BLAKE3-team/BLAKE3`

BLAKE3-Servil began as a fork of `BLAKE3-team/BLAKE3` 1.8.7. On
x86-64, compression runs Samuel Neves' SSE4.1, AVX2 and AVX-512 assembly, renamed and
with one fix, except where BLAKE3-Servil's own kernels below take over; the speed of a single
message there is his, except on AMD Zen 5 and later. The API (`Hasher`, `update`,
`finalize`, `finalize_xof`, `OutputReader`, `Hash`, key derivation) and the crate's architecture are
Jack O'Connor's, kept and rebuilt around. `b3sum`'s command line and checkfiles and the test
vectors are the BLAKE3 team's. BLAKE3-Servil adds the
64-bit Arm kernels (NEON with integer lanes, and SME2), the 64-bit RISC-V scalar and vector kernels,
the Arm Cortex-M Thumb-2 scalar and 4-lane Helium MVE kernels,
the x86-64 kernels for whole chunks with a partial one, for the chunk root, for 32-lane
AVX-512 packed batches, for counter tweaks and Merkle paths, and on AMD Zen 5
and later for 32 chunks or 16 parent nodes at once, the thread pool, the batch calls, the
Pipeline, the tree API, the proofs, and the tests of the tests.

## Thanks to our contributors

Thank you to the external contributors who sent fixes, caught proof-tooling bugs, or reviewed designs and implementations on BLAKE3-Servil (in addition to the `BLAKE3-team/BLAKE3` authors credited above):

- [@kobizk](https://github.com/kobizk) — `clocks` polling fix (`70ddb676`) and Apple Silicon Metal CPU/GPU hashing ([#170](https://github.com/servil-software-factory/BLAKE3/pull/170)).
- [@lcp2077](https://github.com/lcp2077) — independent Rust review and `ZAPITRA` audit against the streaming `Pipeline` API ([#356](https://github.com/servil-software-factory/BLAKE3/issues/356)).
- [@nazar-pc](https://github.com/nazar-pc) — RISC-V proof-tooling bug reports ([#633](https://github.com/servil-software-factory/BLAKE3/issues/633), [#634](https://github.com/servil-software-factory/BLAKE3/issues/634)) and `no_std`, Zve64x, workspace, and portable-fallback reviews ([#595](https://github.com/servil-software-factory/BLAKE3/issues/595), [#661](https://github.com/servil-software-factory/BLAKE3/issues/661), [#662](https://github.com/servil-software-factory/BLAKE3/issues/662)).

## Contributing and licenses

[CONTRIBUTING.md](CONTRIBUTING.md) says how to work on this repository.

Copyright (c) the BLAKE3-Servil contributors. You may use BLAKE3-Servil under the terms of any of these
four Free and Open Source Software licences, at your choice:

* MIT license ([LICENSE-MIT](LICENSE-MIT))
* Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
* Transitive Grace Period Public Licence 1.0 ([LICENSE-TGPPL](LICENSE-TGPPL)):
  *Licensed under the Transitive Grace Period Public Licence version 1.0*
* Bootstrap Open Source Licence v1.0 ([LICENSE-BOSL.txt](LICENSE-BOSL.txt)):
  *Licensed under the Bootstrap Open Source Licence version 1.0*

BLAKE3-Servil began as a fork of [BLAKE3](https://github.com/BLAKE3-team/BLAKE3), whose authors
released it into the public domain under CC0 1.0; their code is used here on those terms.

## Thanks and Acknowledgments

* The [BLAKE3 team](https://github.com/BLAKE3-team/BLAKE3) (Jack O'Connor, Jean-Philippe Aumasson,
  Samuel Neves, and Zooko Wilcox-O'Hearn) for designing BLAKE3 and releasing the upstream reference
  and assembly implementations into the public domain under CC0 1.0.
* [Commonware](https://github.com/commonwarexyz/monorepo) (`commonware-cryptography-blake3`), whose
  short-input and wide-XOF engineering motivated our zero-stack x86-64 32 B / 64 B one-shot kernels
  (`blake3_servil_{sse41,avx2,avx512}_{chunk_root,root32}` — unrolled 3-operand VEX/EVEX on AVX2/AVX-512
  and compact rolled SSE4.1), unrolled AArch64 single-block leaf kernels (`blake3_servil_hybrid_{b1,b1_32}`),
  and 32-lane AVX-512 XOF kernel (`blake3_servil_xof_many32_avx512`).
