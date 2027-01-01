# Rust API proofs

These proofs check that Rust code in `blake3-servil-core` and the
[`threads/`](../../../threads/) wrappers agrees with the
[C2SP BLAKE3 specification](../../../c2sp/BLAKE3/Blake3.lean)
under the assumptions each theorem states.

Charon and Aeneas translate the Rust source to Lean 4. The runner checks
the proofs independently in the `dev` and `release` profiles.
A separate Z3 check covers selected Arm64 macOS release kernels.

- [Verification scorecard](../../../docs/verification-scorecard.md) — current claim, control and public API counts, with per-suite inventories.
- [Guarantee.lean](Guarantee.lean) — the Arm64 API contracts and their assumptions.

## Replay the proofs locally

Run these commands from the repository root on Linux or macOS.
Use CPython 3.11 or later, rustup and GNU `timeout` with `-k` support.
For the Arm64 machine-code check, install `z3-solver` in a Python
virtual environment.

### One command

```sh
python3 -I -B tools/verify/local.py --profile api
```

Or invoke the [API runner](run.py) directly:

```sh
python3 -I -B tools/verify/api/run.py --suite all --arm-chunk --guarantee --coverage
```

The runner installs the pinned Rust nightly and target libraries,
verifies the Lean and Aeneas/Charon archive hashes, and caches the
toolchains and Cargo dependencies under
`~/.cache/blake3-servil-api-verify`. The proof builds run offline.

| Option | What it checks |
| --- | --- |
| `--suite all` | Every active suite in both Rust profiles |
| `--arm-chunk` | Selected Arm64 macOS release kernels and their Rust call sites, using Z3 |
| `--guarantee` | Which premises each reported API result still needs |
| `--coverage` | The public API inventory against compiler output and proof exports |
| `--controls` | Whether the proofs catch planted Rust faults |

To run one suite or add the fault controls:

```sh
python3 -I -B tools/verify/api/run.py --suite aarch64
python3 -I -B tools/verify/api/run.py --suite all --controls
```

Use `--jobs` to limit concurrent controls. To keep the proof exports,
logs and generated Lean files, give `--out-dir` a new directory outside
the checkout:

```sh
python3 -I -B tools/verify/api/run.py --suite all --out-dir ../api-proofs
```

### Replay saved proofs offline

Each profile produces a `proof.ndjson` export. Both `leanchecker` and
`leanchecker-paranoid` must accept the same bytes in `--from-export`
mode. This replay does not run the producer's Rust build.

For exports with a `passed.json` policy, use your own reviewed copy of
[certificate.py](certificate.py) and Lean tools. Set `MY_POLICY` to the
path of an independently approved `passed.json`, then run:

```sh
python3 -I -B tools/verify/api/certificate.py /path/to/dev/proof.ndjson "$MY_POLICY" dev
python3 -I -B tools/verify/api/certificate.py /path/to/release/proof.ndjson "$MY_POLICY" release
```

The reader checks the export digest, declaration names, axioms and proof
terms. Replay alone does not establish which Rust source produced an
export. To check that correspondence, rerun the suite on the revision
under review.

## What the proofs establish

The [Lean specification](../../../c2sp/BLAKE3/Blake3.lean) defines the
reference compression, tree hash and extendable output (XOF).
The suites check returned bytes, state changes, bounds and error paths.
Some theorems prove a result directly; others require a lower-level
function to meet a stated contract.

Examples:

- **Whole messages.** [HashAll.lean](HashAll.lean) proves that
  `TreeHasher::hash` returns the C2SP digest for every input length
  under the required worker contracts. [Entry.lean](Entry.lean) proves
  that reusing a prepared context key gives the same bytes as
  `convenience::hash_with` for every material length.
- **Tree construction.** [Split.lean](Split.lean) proves the Rust split
  agrees with C2SP for every representable length above one chunk.
  [Walk/Hash.lean](Walk/Hash.lean) proves the generic tree hash under
  the [kernel contracts](Walk/Contract.lean).
- **Streaming.** [Lifecycle.lean](inc/Lifecycle.lean) checks `update`,
  `finalize` and `finalize_xof`. [SeekRead.lean](stdio/SeekRead.lean)
  relates finite sequences of seeks and reads to the C2SP output stream.
- **Threaded wrappers.** [Fold.lean](threads/Fold.lean) proves that
  combining valid pieces in the modeled pipeline produces the C2SP
  tree root under the core API contract.

Read the named theorem for its input limits and premises. A proof that
a wrapper forwards the right arguments does not establish that the
called worker computes the right digest.

## What a passing run relies on

### The assumption ledger

[Guarantee.lean](Guarantee.lean) groups the Arm64 entry suite's premises
into four records. [`--guarantee`](guarantee.py) checks their fields
against both proof exports and reports the premises for each result.

| Group | Meaning |
| --- | --- |
| **Checked** | Z3 checked the release machine code for this premise with `--arm-chunk` in the same run. |
| **Assumed** | The proof requires a contract that the run did not establish. |
| **Caller** | The caller must have completed `initialize()` and published a platform. |
| **Std** | The proof relies on standard-library behavior, such as an atomic load returning a value. |

For example, `Guarantee.machine_checked_api` covers startup followed by
hashing through 1,024 bytes, `TreeHasher::hash` through 2,048 bytes and
single-block compression at every `u64` counter. It needs no open
kernel assumptions or standard-library premises.

The arbitrary-length contract in `Guarantee.full_public_api` requires
the caller obligation (`Ready`), standard-library atomic replies
(`HashAll.Flag`) and batch and packed-worker laws (`Walk.Batches` and
`Tweak.Groups`). `Guarantee.full_launch` drops `Ready` after observed startup.
`--require-closed` rejects a report with any assumed premise.

The report checks premise names, not their full mathematical meaning.
It covers the entry results, not every theorem in every suite.
Other suites state their own contracts, such as the
[streaming I/O contract](stdio/Contract.lean).

### Where Lean meets machine code

With `--arm-chunk`, [chunk_call.py](chunk_call.py) builds the Arm64 macOS
release archive from the source snapshot that passed Lean.
It checks the scalar chunk kernels, short-block compression, two-chunk
workers, cold prefetch and selected compiled Rust wrappers.

[ChunkKernel.lean](ChunkKernel.lean) relates the compression steps used
by the [machine-code prover](../prove_hybrid.py) to C2SP.
The runner checks that the release proof and the machine-code prover
use the same step tables.

Z3 runs outside Lean. This check relies on the instruction model,
disassembly tools, calling convention, valid buffers and translation
of machine operations into Z3 expressions.

### What remains outside the proofs

- **Extraction.** The proofs rely on the Rust compiler's intermediate
  representation, Charon, Aeneas, the library models and the bindings
  between generated and handwritten Lean. Lean checks the translation's
  results, not the correctness of the translators.
- **Lean.** The checks rely on the Lean kernel and admit only `propext`,
  `Classical.choice` and `Quot.sound` as axioms.
- **Native execution.** Outside the specific `--arm-chunk` checks,
  the proofs do not verify compiler code generation, every inlined
  caller, the final link or an application binary. Value models of
  slices and pointers do not establish native memory safety.
- **Concurrency.** The Lean suites check sequential behavior, including
  queue operations and wake counts. They do not prove thread scheduling,
  memory ordering or progress. Shuttle and `check-waker-order.py`
  check concurrency separately.

## Coverage and fault controls

The generated [verification scorecard](../../../docs/verification-scorecard.md)
lists the current inventories. CI checks it with
`python3 -I -B tools/verify/scorecard.py --check`.

The [public API coverage check](check_public_coverage.py) matches
compiler-reported callables to active suites, extracted definitions and
proof claims. A match establishes coverage, not the strength of a theorem.

**Planted faults.** `--controls` changes disposable copies of the Rust
source, for example by swapping two children or removing a release-only
bounds check. Each change must translate cleanly and fail the intended
Lean proof with the [expected diagnostic](control_result.py).
A timeout, translation failure or unrelated compiler error does not count.
Some suites also prove that the changed function gives a wrong result
on a concrete input.

## Directory map

`x86_scalar` targets `x86_64-unknown-linux-gnu`.
The other 13 suites target `aarch64-apple-darwin`.

| Suite or file | Scope |
| --- | --- |
| [`aarch64`](check.py) | Startup, whole-message hashing, single-block/tweak compression, chunk calls, stored roots, tree walks and dispatch |
| [`x86_scalar`](x86_scalar_check.py) | Pure-Rust scalar compression against C2SP |
| [`hasher`](hasher_check.py) | Incremental counters, chunk rollover and stack merges |
| [`extra`](extra_check.py) | Equality, key modes, descriptors and tree coordinates |
| [`threads`](threads_check.py) | Work splitting, queues, wake counts and piece merging |
| [`inc`](inc_check.py) | Hasher construction, update, reset and finalization |
| [`tree`](tree_check.py) | Public `TreeHasher` methods and `hash_xof` |
| [`batch`](batch_check.py) | Batch layout, bounds and counter-wrap guards |
| [`range`](range_check.py) | Counter ranges and per-output compression |
| [`merkle`](merkle_check.py) | Merkle paths, sibling checks and parent values |
| [`hex`](hex_check.py) | Hash conversions, subtree sizing and block padding |
| [`output`](output_check.py) | Output encoding, chaining-value stack and keyed hashing |
| [`core_complete`](core_complete_check.py) | Public constructors, readers, batches and multi-input APIs |
| [`stdio`](stdio_check.py) | Owned batches, streaming I/O, reads and seeks |
| [run.py](run.py) | Toolchain setup and suite execution |
| [certificate.py](certificate.py) | Proof export and certificate checks |
| [Guarantee.lean](Guarantee.lean) · [guarantee.py](guarantee.py) | Assumption ledger and report |
| [chunk_call.py](chunk_call.py) | Arm64 release machine-code checks |
| [check_public_coverage.py](check_public_coverage.py) | Public API inventory and proof correspondence |
