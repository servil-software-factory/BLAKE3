# Rust API checks

These are source proofs of a slice of the library, not a claim about the whole crate or any binary. They are separate from the kernel proofs and from library builds. They add no build dependency or feature to the core.

## Reusing a derive-key context

Can I build a `TreeHasher` once and get the same key as calling
`convenience::hash_with` for each new input? **Yes, for every input length**
under the contracts below. [Entry.lean](Entry.lean) is compiled against
three independent source captures: `aarch64-apple-darwin`,
`x86_64-unknown-linux-gnu`, and (with `--suite all-targets`)
`x86_64-apple-darwin`. The argument is about those source configurations,
not the code in a particular executable.

- `Entry.context` checks `ContextKey::new` on all context lengths: **all
  UTF-8 bytes**, `IV` and `DERIVE_KEY_CONTEXT`, through the serial tree
  walk. [Initial.lean](Initial.lean) proves the key-word loading and
  `Mode::key` scratch writeback across all three `O(1)` `Mode` variants
  (`Plain`, `Keyed`, `DeriveKey(&ContextKey)`). Plain mode borrows the IV,
  leaving scratch unchanged. The other two modes write the key they return.
  The [scratch model](Api/Scratch.lean) represents fresh storage by `none`,
  not a readable value. No claim about addresses or native uninitialized memory.
- `Entry.receiver` checks one constructor, optional `on_this_core` and
  arbitrarily many subsequent messages, without a prefetch assumption.
  `Entry.equivalent` checks the `Hash` and its exact 32 C2SP bytes against
  `convenience::hash_with` in all three modes. `Entry.plain` also checks
  `convenience::hash`. `Entry.derive` shows a **single** `ContextKey::new`
  and receiver work for **all** material slices, with the `DERIVE_KEY_MATERIAL`
  domain. `Entry.window` connects `ContextKey::new` to `compress_at` for
  messages up to 64 bytes and every XOF block number below `2^58`.

### Worker contracts

| Target | Serial entrance (`Serial.Lower`) | Additional obligations |
| --- | --- | --- |
| [Arm64 macOS](Route.lean) | Successful detection and turn acquisition, ordinary in-place compression, ordinary separate-output chunk compression and four batch laws. | `convenience` needs successful cold prefetch only at 1,025 through 65,535 bytes. The [hot path](#whole-messages-on-aarch64) uses different scalar and two-child calls. |
| x86-64 scalar core (`x86_scalar`) | Pure-Rust x86-64 scalar compression core (`x86_scalar_check.py`). | Older x86-64 entry/chunk suites (`x86-linux`, `x86-macos`, `--x86-chunk`) were retired per `#748`/`#764` (see historical note below). |

On Arm64 macOS the [short serial proofs](Short.lean) need just successful
platform detection and the ordinary scalar chunk worker (`ChunkKernel.Calls
false`). `Serial.plain_short` and `Serial.keyed_short` cover `hash` and
plain or keyed `hash_with` from 0 through 1,024 bytes. `Serial.derive_short`
checks both phases of `hash_with`: one prepared key works for every material
slice in that range. The context and material may **each** occupy 1,024 bytes.

`Serial.local_turn` checks the extracted `Sme2Turn::take`: a small request
returns its platform with `held = false` even if both atomic services would
fail. The proof models load and store replies as arbitrary values. It makes
no claim about memory ordering or scheduling.

The serial proofs follow the returned platform, not the requested one.
`Serial.realized` exhibits a model satisfying the joint hypotheses. This
is not a proof of native availability, implicit cleanup or the external
workers. Other suites' service slots are separate. In particular, a result
about the whole-message path does not discharge an incremental hash contract.

[The native integration test](../../../tests/tree_shape.rs)
`reused_context_and_material_match_official` checks against fixed golden test
vectors (captured from upstream BLAKE3 1.8.7). It varies 19 contexts and 17
material lengths independently, including UTF-8 with embedded NULs, exact 1 KiB
chunks, 16 KiB and 64 KiB boundaries, and the last representable XOF block.
These 1,938 hash and 456 window comparisons exercise the host, not a cross
target.

## From initialization to a short hash on Arm64 macOS

[Launch.short](Started.lean) checks an explicit sequence: `initialize()`,
`convenience::hash` or `hash_with`, then `Hash::as_bytes`. The message
and a raw derive-key context may each contain 0–1,024 bytes. The result
is the same 32 C2SP bytes as above under the ordinary scalar chunk
contract. The proof **derives** successful detection from the observed
startup rather than assuming `Ready`.

The sequence models both an **uncontended first caller** and a **concurrent
second caller**. The proof supplies responses to individual operations and
checks the requests made by the extracted Rust. It leaves the six-case
self-test's reply arbitrary:

* [Publication](Publication.lean) checks the zero initializer of `DETECTED`,
  the acquire check of the low byte, and the relaxed read used by hashing.
  With zero or `INITIALIZING` (`1`) in that byte, even if the high byte is
  nonzero, plain hashing fails at the pre-initialization panic before using a
  worker. Only the family's `repr(u8)` tags are mapped by `Platform::from_code`:
  6 (NEON) and 7 (SME2) here, 3, 4 and 5 on x86-64; any other tag returns
  `none` and triggers the pre-initialization panic.
* `Launch.first` checks that the caller claims `DETECTED` (transitioning low
  byte `0 -> 1` via `compare_exchange` with `AcqRel`/`Acquire`) **before**
  running the self-test. `Launch.begin_step` checks that a CAS failure
  retrying on high-byte churn preserves the observed high byte while still
  targeting `INITIALIZING`, and `Launch.concurrent` proves that observing
  `INITIALIZING` (`1`) returns `ConcurrentInit` so `initialize()` fails closed.
  The monitor can stop at the claim or at the self-test with different errors:
  whichever comes first determines the result. This checks call order in the
  translation, not a race between callers.
* A successful self-test supplies a platform. Publication installs its
  tag in `DETECTED`'s low byte (`Release`), preserving the high byte read at
  that point, which may differ from the earlier high byte. `Launch.record_step`
  checks which word a failed exchange passes to the next iteration.
* `Launch.invoke` uses a successful claim and publication and feeds
  the candidate published word to later reads. A mismatched word fails the
  monitor; that rejection is **not** an extra runtime assertion. On a
  match, detection returns the self-tested platform. `Launch.reused`
  separately checks a second initialization with every startup service
  except the read set to fail.

The model assumes the stated OS and atomic replies, including first-try
success and visibility of publication. It does not verify the self-test
worker (`run_checks`), CPU capabilities, unwinding, the memory model,
concurrent waiting or progress after `fork`. The [separate machine
check](#checking-the-arm64-macos-chunk-call) covers the scalar worker.

## Tree split

[Split.lean](Split.lean) checks the Rust `throughput::left_len` and the internal `tree::left_len`. For **every** representable length above 1024 bytes the result is

```
1024 * Blake3.leftCount(ceil(length / 1024))
```

in mathematical integers. It is positive, strictly smaller than the input length and at least the remaining length. At or below 1024, both calls fail the assertion. No kernel, CPU detection, initialization or hash premise. The proof checks the subtractions, division, leading-zero calculation, shift, product, casts and `expect`. It does not assume the split is correct and does not claim to verify the entire walk. See the [C2SP definition](../../../c2sp/BLAKE3/Blake3.lean) and [tree rules](../../../c2sp/BLAKE3/Theorems.lean).

## Generic tree algorithm

[Walk.hash](Walk/Hash.lean) checks all lengths (including zero) at the generic `tree::hash` entry point. Given [seven kernel laws](Walk/Contract.lean), the translated Rust returns successfully and its 32 bytes equal `Blake3.blake3` for the same key, mode and input. This is **not** a proof of a concrete `PlatformKernels`, of every implementation satisfying the Rust trait, or of `TreeHasher::hash`, which also has other paths.

* A [cut](Walk/Cut.lean) describes an ordered cover of a reference subtree. A tip covers one entire subtree. A fork splits at `Blake3.leftCount`. The left row's size is a power of two at least as large as the right's. Pairing can never cross the split too soon, and an odd child carries unchanged. [Chunk intervals](Walk/Chunks.lean) fix the slice and counter, including a partial last chunk. [Encoding](Walk/Codec.lean) distinguishes unrooted CVs from root output.
* [Walk.wide](Walk/Wide.lean) covers nonempty input, room for counters and the prefetch distance, and space for at least `min(degree, chunks)` values. It proves a cut of the node, not merely that the result fits. Recursion decreases the actual byte length. The [scratch proof](Walk/Steps.lean) reconstructs the borrow, showing there is no gap between left and right. The [reduction loop](Walk/Children.lean) strictly decreases the actual live count until two ordered children remain. All three root scratch tiers and both shortcut decisions are checked. The arithmetic endpoint `1024*i + input.len() + ahead` stays fixed at the original length from the root. This is not permission to access bytes beyond a sub-slice.
* The degree must be a power of two in 2..128. Kernels owe correct chunks, pairwise parents including carry, one-chunk and parent roots, and shortcut contracts. A declined shortcut preserves the buffer length. A successful subtree shortcut must supply a proper cut of two to degree slots, full width only on a power-of-two **byte** length. The other shortcut owes the two correct unrooted children. [Walk.shortcut](Walk/Steps.lean) checks the actual Rust guards without assuming `Laws`: the range test alone permits one value on a non-power-of-two length, which is not enough for `children`. [Walk.realized and Walk.five](Walk/Model.lean) build a witness that can use both shortcuts, including three values for five chunks at degree four. This checks consistency, not production code. The concrete obligations checked separately below use this same contract.

## One block at an arbitrary counter

[BlockClaims](BlockClaims.lean) and [Public](Public.lean) follow `TreeHasher::new`, optional `on_this_core`, `compress_at` and `Hash::as_bytes`. At 0 to 64 bytes inclusive they give the low 32 bytes of the C2SP root compression at **any** `u64` counter. Below `2^58` this is precisely the [XOF window](Window.lean) at byte `64 * counter`. A longer input is refused by `compress_at` without a native premise. [Packed](Packed.lean) covers padding, flags and both output widths (including the internal 16-byte case). The one compile-time width assertion lives with the original zip in `cv_prefix`; [Encode](Encode.lean) checks both valid widths and the translated assertion for all others. There is no runtime call at an invalid width.

The following are the obligations at the one-block boundary. Read the [models](Api/Block.lean), [contract](Kernel.lean) and [binding checks](block.py) together.

1. `Platform::detect` must succeed. [Publication](Publication.lean) proves this for an observed, valid platform tag. The selected platform paths and the `false` branch for this compression are checked.
2. `call_in_place` must meet `C1`: one 64-byte block (including the actual padding), the original key, counter, and `length * 2^24 + flags` give the low eight compression words. The proof checks packing **above** this boundary. The native shim uses `x0 = x6` for the block and `x2 = x5` for the in-place result. Run `python3 tools/verify/prove_hybrid.py c1 c1u` separately on a supported assembly-proof host. This includes both joint aliases, and retains the separate input and last-block cases. The solver and its instruction model are not Lean. The symbol choice in the shim, memory representation, valid accesses, no other effects, trace hook, calling convention and return still need justification. The driver checks reviewed fingerprints to flag drift, not to prove these properties.
3. All three `Mode` variants (`Plain`, `Keyed`, `DeriveKey(&ContextKey)`) prepare their key words and flags in `O(1)` with no hashing premise. `Entry.window` combines `ContextKey::new` with `OneBlock.derive` using the full serial argument above.

The driver inserts the external parameters (`Runtime`, `Pending`, `TweakGroups` and `RootCalls`), qualifies shadowed `platform` and `domain` names and binds the three mutable-row callback types described below. Each transform must be reversible byte-for-byte. The driver checks the template signatures (with zero `transmute` primitives). Aeneas warns about missing mixed zip; we supply the forward mutable/shared cases, chunk views, writebacks and conversions. [Compare.lean](Compare.lean) runs two translated iterator bodies on 380 shapes per profile against [ordinary Rust](fixture.rs), including empty inputs, unequal lengths in both directions, trailing bytes and untouched destinations. This is a model check, not a proof of the standard library.

## Short messages on AArch64

[Hot.same](Hot.lean) compares two different methods on the **same**
`TreeHasher`. For 0 through 64 bytes inclusive, `hash(input)` returns exactly
what `compress_at(input, 0)` returns. Both results are successful and equal
to the 32 C2SP bytes, assuming initialized detection and the two native
contracts below. `Hot.configured` includes the mode constructor, optional
`on_this_core` and `as_bytes`. It needs no context service for a supplied key.
This proof doesn't assume `TreeContract.hash_one_block_root_exact` from the
separate `tree` suite.

* `Hot.route` checks the 64-byte cutoff and detection before hashing, even
  for failing replies. The private `hash_one_block_root` itself refuses
  longer slices in both profiles. The public call then uses the real
  `hash_long` [covered below](#whole-messages-on-aarch64).
* `Hot.arguments` checks the `TryFrom` full-block view, zero padding for
  shorter slices, length conversion, **unpadded** byte count, counter 0,
  base flags, start byte 1, end byte 10, and unrolled selection. It does
  not assume the call is successful. `Hot.hash` relates its answer to
  `Blake3.blake3` under `Ready` and `Hot.C1out` only.
* `C1out` is the one-block `hash_chunk_with::<true>` contract: the last
  block is read and a separate 32-byte array is overwritten. This is **not**
  `Top.C1u` for an in-place parent. `compress_at` uses `OneBlock.C1` instead.
  `Hot.realized` checks consistency, not native correctness. At count one
  `C1out` has to hold for **any** backing slice, since no prefix bytes should
  be read. Addresses, shim flag packing and FFI effects are not proved by
  Lean. We fingerprint the shim and separately exercise all four one-block
  alias combinations in
  `python3 tools/verify/prove_hybrid.py c1 c1u` (68 symbolic cases including
  other block counts). These are distinct proofs, not a binary linkage claim.

**Extraction boundary.** None for these helpers. `hash_one_block_root` and
`neon_hybrid::hash_chunk_slice` (which `hash_one_chunk_root` and
`hash_chunk_slice_unrolled` both call) hand the final block to the kernel
call inside each arm of their `try_into()` match: the block itself when it
is full, a zero-padded copy otherwise. No value borrowed from two places
leaves the match, so the pinned Aeneas translates Charon's output as it
is. The driver checks Charon's local source bytes against the original
snapshot. Earlier versions of this suite rewrote the LLBC of three helpers
before translation and proved the rewrite order-preserving; that program
and its Lean modules are gone, and with them any reliance on its JSON reader.

## Whole messages on AArch64

[HashAll](HashAll.lean) checks the **32 bytes returned by the actual
`TreeHasher::hash` path** against C2SP for every slice. The `plain` and
`keyed` statements include `TreeHasher::new`, optional `on_this_core` and
`Hash::as_bytes`. `prepared` uses the supplied context key. `HashAll.derive`
conditions on the first-phase result. `Entry.derive` additionally proves
that result using `Serial.Lower`. This is a source result
for `aarch64-apple-darwin`, not a claim about all builds, native memory or
the other suites' opaque methods.

The following statements require successful platform detection. Each uses
**only** the additional services in its row:

| Bytes | What the Rust proof checks | Services still required |
|---|---|---|
| 0–1,024 (`one`) | The 64-byte cutoff, the original input and padded or borrowed last block, their lengths, flags and counter zero. | `ChunkKernel.Calls true`: unrolled scalar compression into a separate destination. At 0–64 `Hot.hash` needs just its count-one case. |
| 1,025–2,048 (`two`) | Calls the two-chunk helper, takes the children in order, flattens them and compresses and serializes the parent with `PARENT` and `ROOT`. | `Pairs`: correct **unrooted** child CVs at counters 0 and 1, not their parent. `Top.C1u`: in-place unrolled parent compression. |
| Above 2,048 (`many`) | Chooses the platform to request, sets the size bit at 16 KiB, reads the returned turn and runs `hash_serial_on` and the tree walk. | `Available`: acquisition succeeds. `Walk.Batches` for either possible platform and `OneBlock.C1` for the ordinary in-place parent. **No** scalar chunk-root premise. |

`HashAll.Inputs` collects these laws. `HashAll.realized` constructs a joint
mathematical witness, not a proof of the services. [HashRoute](HashRoute.lean)
checks the handoffs before using any lower digest law. Pinning requests NEON;
the large-input result holds for either platform returned. This proof neither
justifies the accelerator's atomics nor proves its availability or cleanup.
The translation has **no call** for implicit destruction. The driver checks
the signatures and source fingerprints of both unused destructors,
`Sme2Turn::drop` and `self_test::Failed::drop`, and supplies no body for either.

**What does a scalar call have to do?** [ChunkInput](ChunkInput.lean)
checks both wrappers including the release arithmetic and their refusals
above 1,024 bytes. They send 1–16 blocks. The last length is zero only for
empty input and **64**, not zero, for positive multiples of 64.
[ChunkKernel](ChunkKernel.lean) requires that the call succeeds and its
eight little-endian output words match the [kernel prover's compression
steps](../c1.py). `ChunkKernel.calls_iff` proves this equivalent to returning
the exact 32 bytes after chaining the first `blocks - 1` full blocks and
compressing the separately supplied 64-byte block at the given length.
Rust still has to choose the right prefix, count, block, length, variant,
flags and counter.
[Shared chaining lemmas](Chaining.lean) relate this to C2SP `chunkNode`.
`child` checks the unrolled wrapper's unrooted result at any `u64` chunk
counter. `HashAll.same` checks agreement with the ordinary root helper
under the two separate-output contracts, including on empty input.

`as_ptr` is a [value model](Api/FunsExternal.lean) carrying the backing
slice, not a model of pointer arithmetic. [block.py](block.py) binds just
the two forwarding parameters from `ConstRawPtr` to `PrefixPtr`, checks a
byte-for-byte inverse and checks both external signatures under that same
model. The kernel result can depend on only the first `64 * (blocks - 1)`
bytes via that argument. This says nothing about actual addresses read,
prefetch, alias safety, ABI, implicit cleanup, or code generation. The
`hash_chunk_with`, `hash_whole_and_partial_k2`, and `hash_two_chunks_unrolled` bodies are fingerprinted
review boundaries. The optional [machine-code check](#checking-the-arm64-macos-chunk-call)
covers the first of these separately.

For a separate native check, `every_tail_through_two_chunks_matches_official`
in [tree_shape.rs](../../../tests/tree_shape.rs) checks `TreeHasher::hash`
with and without pinning and `convenience::hash_with` against fixed golden test
vectors (captured from official BLAKE3 1.8.7). It tries all four modes, every
byte length from 0 through 2,049 and 16 KiB minus one, exactly and plus one.
This samples the native services; it does not discharge the Lean hypotheses.

## What does a run guarantee a caller?

```sh
python3 tools/verify/api/run.py --suite aarch64 --arm-chunk --guarantee --out-dir ../guarantee
```

After the proofs pass, [`--guarantee`](guarantee.py) reads the two exports
that both kernel checkers accepted and prints every **result**: a checked
theorem whose own statement names a public Rust function and a C2SP
definition. Under each it lists the premises the driver declares, with
bundles such as `Serial.Lower` expanded, in four groups:

- **checked against the release machine code**: the AArch64 chunk-kernel and
  one-block-kernel premises (`C1`, `C1u`, `ChunkKernel.Calls`, `OneBlock.Short`),
  only when `--arm-chunk` ran in the same command. That check is the
  Z3 tool, outside Lean.
- **the caller's obligation**: `initialize()` has returned and published a
  platform. That is the crate's documented contract. `Launch.first` and
  `Launch.published` show that an uncontended first call does so, inside the
  startup model of [Initialize.lean](Initialize.lean).
- **taken from the standard library**: that `AtomicBool::load` returns some
  value and `AtomicBool::store` returns, for the SME2 turn flag. Nothing about
  which value or about other threads.
- **STILL ASSUMED**: everything else, for example the two-chunk helper, the
  batch kernels and the x86-64 feature read.

A premise that is the conclusion of another checked theorem is listed
through that theorem's own premises: `C1out` through `ChunkKernel.one`,
and taking the SME2 turn (`HashAll.Available`) through
`HashAll.available`, which follows the extracted `Sme2Turn::take`.
All three `Mode` variants prepare in `O(1)`, so `DomainOf` needs no
runtime service at all (`Entry.mode` has zero premises).
The report fails unless each such theorem is claimed with exactly those
premises and states that conclusion.

The premises are declared in the drivers, not read from Lean, so the report
holds every theorem it prints to its declaration. `Runtime`, `Pending`,
`RootCalls` and `TweakGroups` are the only way the extracted Rust reaches
anything outside it. In both exports, each constant in a printed theorem's
hypotheses that depends on one of them, directly or through definitions,
must belong to a declared premise, and each declared premise must be named by
a hypothesis. A theorem with an undeclared hypothesis about a kernel, the
startup word or the turn is an error. The match is by name: it does not
compare how a hypothesis uses the constant, and it does not tell
`ChunkKernel.Calls true` from `false`.

With the chunk flag of its family, `Launch.short` is the result with nothing
left in the caller's group or the last one: `initialize()`, then plain `hash`
through 1,024 bytes, and `hash_with` against the specification's output for
its mode, inside the cold-start monitor. `--require-closed` makes the command
fail while any result has an assumed premise, so today it fails.

The report reads statements, not meanings. It does not say for which inputs
a theorem applies; read the theorem it names. A premise it does not know is
an error. It covers the three entry suites, not yet the incremental hasher,
output reader or stream suites, and nothing about translation, ABI or memory.

### Lean-kernel-checked assumption ledger ([Guarantee.lean](Guarantee.lean))

On AArch64, [Guarantee.lean](Guarantee.lean) moves the assumption partition and
end-to-end public-API contract directly into Lean's kernel (`leanchecker` and
`leanchecker-paranoid`, restricted to `[propext, Classical.choice, Quot.sound]`):

- Four explicit `Prop` structures partition every assumption needed across the
  suite: `Guarantee.CallerObligation` (`Ready`), `Guarantee.StdAxioms`
  (`HashAll.Flag`), `Guarantee.MachineChecked` (the 8 premises discharged
  against compiled release machine code under `--arm-chunk`: `C1`, `C1u`,
  `ChunkKernel.Calls false`, `ChunkKernel.Calls true`, `OneBlock.Short`,
  `HashAll.Pairs`, `Serial.Prefetch`, and `Tweak.Groups`),
  and `Guarantee.OpenAssumptions` (the 1 remaining open kernel/dispatch
  premise: `Walk.Batches`).
- `Guarantee.assumptions_consistent` proves inside Lean that all four structures
  hold simultaneously on a concrete model (non-vacuity).
- `Guarantee.zero_assumption_invariants` proves pre-init fail-stop, `left_len`,
  overlong one-block panics, and bad tweak width rejection with **zero**
  assumptions.
- `Guarantee.machine_checked_api`, `Guarantee.machine_checked_tweak`, and
  `Guarantee.machine_checked_api_after_init` bundle cold `initialize()` ->
  0..=1,024 B hashing, 0..=2,048 B `TreeHasher::hash`, `Compressor::compress_at`
  / `compress_at_16` across all 64-bit counters, and arbitrary-length
  `Compressor::compress_many_at<16/32/64, 16/32>` with **zero**
  `OpenAssumptions`.
- `Guarantee.full_public_api` and `Guarantee.full_launch` state the full
  arbitrary-length public-API contract explicitly parameterized by those four
  records.
- `guarantee.py` (`verify_lean_bundles`) additionally inspects each
  `Guarantee.*.mk` constructor in both `dev` and `release` `proof.ndjson`
  exports to enforce exact 1-to-1 field equality between Lean and the report,
  so neither an undeclared field in Lean nor a stale entry in Python can slip
  across the seam.

## From initialization to a short hash on x86-64

x86-64 runs the same `initialize()`, barrier, publication and
`Platform::detect` source, and it translates to the same Lean. The driver
no longer supplies detection as a service: `detect` is extracted, and
[Publication](Publication.lean) and [Initialize](Initialize.lean) are
checked for both families. Only the tag table differs.
The six-case self-test, which is where CPUID is read, stays an arbitrary
reply, exactly as on Arm64.

[Launch.short](x86/Started.lean) then follows `initialize()`,
`convenience::hash` or `hash_with` (plain, keyed, or a raw derive-key
context) and `Hash::as_bytes` for a message and context of 0–1,024 bytes
each. The platform is whichever one the self-test reported and the code
published, so the chunk-kernel contract is required of each variant and
**no detection result is assumed**. `pad_block` is needed only for an
empty or partial last block. `Launch.too_early` shows that hashing before
publication panics. The limits of the monitor are those stated for Arm64
above: one uncontended first caller, the stated OS and atomic replies, and
no claim about the self-test's own correctness.

## Every length after the observed startup

`Launch.short` stops at 1,024 bytes because it needs only the chunk
kernel. [Launch.long](Initialize.lean) makes the same statement for
**every message length** and every mode of `hash_with`, on both families:
`initialize()`, then `convenience::hash` or `hash_with`, then
`Hash::as_bytes` give the C2SP bytes.

Its premises are the worker contracts of `Serial.Lower` (and Arm64's
prefetch reply), stated on `Launch.after r now p`: the runtime as later
calls see it once platform `p` has been published. On that runtime
detection is a theorem (`Launch.published`), so the bundle's `ready` field
is supplied by the proof and **no `Ready` or detection premise is left**.
The contracts are required for each `p`, since the self-test's reply is
arbitrary. `--guarantee` lists this bundle as `Serial.Lower after startup`
and expands it without `Ready`.

This does not make the worker contracts true. It removes startup from the
list of unproved assumptions a caller of `hash` relies on.

## Checking the Arm64 macOS chunk call

For **0 through 1,024 bytes** the [serial APIs](Short.lean) use the ordinary
scalar worker (C1). [HashAll.one_plain](HashAll.lean) follows the plain
`TreeHasher` constructor, optional `on_this_core`, `hash` and `as_bytes`
using the unrolled worker (C1u). Both require successful detection and
separate output. To check both workers, install `z3-solver` in a Python
virtual environment (CI uses 5.4.1.0) and choose a new directory outside the checkout:

```sh
python3 tools/verify/api/run.py --suite aarch64 --arm-chunk --out-dir ../chunk-proof
```

The [checker](chunk_call.py) builds the release source snapshot that passed
Lean, using the same Rust compiler, target and lock. It retains the core and
version archives and their matching Rust metadata under
`../chunk-proof/aarch64/release/lib/`. It compiles [a client](chunk_client.rs)
against those files. On an Arm64 Mac the client runs the real initializer,
checks the first hash, initializes again and checks the empty and 1,024-byte
official vectors for plain, keyed and derived outputs. To rerun that same
executable, use `../chunk-proof/aarch64/release/chunk_client`. Other hosts
retain `chunk_client.o` without linking or running it. To build your own
client on an Arm64 Mac, pass **both** core files to the pinned compiler:

```sh
lib=../chunk-proof/aarch64/release/lib
rustc +nightly-2026-11-25 --edition=2024 -O -C panic=abort --target aarch64-apple-darwin \
  --extern blake3_servil_core="$lib/libblake3_servil_core.rlib" \
  --extern blake3_servil_core="$lib/libblake3_servil_core.rmeta" \
  -L dependency="$lib" tools/verify/api/chunk_client.rs -o ../chunk-proof/client &&
  ../chunk-proof/client
```

The proof reads the two scalar kernels **from that core archive**, including
the round schedule, along with the short single-block kernels
(`blake3_servil_aarch64_compress_at16` and `blake3_servil_aarch64_compress_at32`)
behind `OneBlock.Short` and the two-chunk pair kernels
(`blake3_servil_hybrid_k2` for all 1..=16 block counts and
`blake3_servil_hybrid_kn2` for 16 blocks) behind `HashAll.Pairs`. For each scalar
kernel it checks all 16 block counts plus the one-block case where the prefix and
last-block pointers coincide, and the **in-place** one-block case behind `C1` and
`C1u`: the block is both input and last, and the eight words are written over the
key. For each short kernel it checks both 16-byte (`trunc16`) and 32-byte outputs
for all symbolic inputs, keys, 64-bit counters, flags, and block lengths, and
checks both compiled `compress_one_at_le32` shims (`OUT = 16` and `OUT = 32`)
across all 33 input lengths `0..=32` (strict input bounds, zero padding, kernel
dispatch, arguments, writeback, and AAPCS64 callee-saved registers), discharging
`OneBlock.Short` under `--guarantee`. It checks the compiled two-chunk shim
(`hash_two_chunks_unrolled` and `hash_chunk_slice_unrolled`) across all 1,024
lengths `1025..=2048` under both SHA-3 and plain NEON (2,048 cases), discharging
`HashAll.Pairs`, and checks compiled `prefetch_cold(len, platform, false)` across
all 64,511 lengths `1025..=65535`, both AArch64 platforms (`NEON`, `SME2`), and
all 16-bit `DETECTED` values (752 symbolic intervals verifying zero panics, zero
non-stack writes, bounded in-text `prfm` loops, and full AAPCS64 + `x18` ABI
preservation), discharging `Serial.Prefetch` under `--guarantee`.

**How the two proofs meet.** The [kernel prover](../prove_hybrid.py) takes
its reference calculation from [16 rows](../c1.py), one per block count.
Each step selects a prefix offset or the last block, a length and the start
and end flags to apply. Every compression uses the same counter and passes
its first eight output words to the next step. `gen/ChunkSteps.lean` contains
the actual rows, checked by `ChunkProgram.checked` in both profiles.
[ChunkKernel.agreement](ChunkKernel.lean) relates their [meaning in
Lean](ChunkProgram.lean) to C2SP chaining. The machine run checks the
release proof's row digest and requires each worker to use its assigned
row before retaining the library.

`hash_chunk_with` is private and always inlined. A separate build adds two
C entry points to expose its ordinary and unrolled instances. Starting with
symbolic arguments, the checker follows the compiled moves, loads and flag
packing up to the tail branch. It checks the branch relocation and all seven
arguments against the [assembly prover's entry state](../prove_hybrid.py).
That prover compares the resulting 32 bytes with chained C2SP compressions.

`call_in_place` is the Lean `Runtime.kernel` slot. Two more entry points
expose its ordinary and unrolled instances. Up to the tail branch the
compiled code may only move registers; the checker requires the kernel to
receive the block as input and last, a count of one, the chaining value as
key and output, and the counter and packed word unchanged. With the
in-place kernel case this is the evidence `--guarantee` credits for `C1`
and `C1u`. It does not cover `C1out`, the two-chunk helper or the batch
kernels.

This is separate evidence for [the Lean worker contract](ChunkKernel.lean),
not a Lean proof of the machine model or a check of every inlined caller.
It trusts the probe signatures, Darwin calling convention, LLVM tools,
instruction model, symbolic comparison, the row printer and the translation
of individual steps and byte buffers into Z3 terms. It assumes valid buffers
as in the assembly proofs. It does not check the final link, startup,
multi-chunk workers or an application binary.

## Per-lane compression with independent counters

[Tweak.lean](Tweak.lean) checks the AArch64 Rust path from
`Compressor::compress_many_at<N, OUT>` (both full 32-byte digests with `OUT = 32`
and 16-byte truncated digests with `OUT = 16`) through `compress_many_at_on`.
For 16-, 32- and 64-byte input rows with one counter
and one output per lane, `Tweak.many32` and `Tweak.many` relate **each** result
to the full 32 bytes or first 16 bytes of C2SP root compression on that lane's
original input and `u64` counter. `Tweak.xof32` and `Tweak.xof` identify the corresponding 32- or
16-byte XOF window at `64 * counter` for each counter below `2^58`, even when
other counters are larger.

The entire AArch64 packed-tweak Rust dispatch ladder (`hash_packed_tweak_groups`,
`hash_packed_tweak_neon`, `hash_packed_tweak_after`, and `run_packed_aarch64`) is
extracted and proved directly inside Lean ([TweakDispatch.lean](TweakDispatch.lean):
`Tweak.neon_spec`, `Tweak.after_spec`, `Tweak.groups_spec`) across all `usize`
lengths on both `dev` and `release` profiles, reusing `Dispatch.coverage` on the
concrete extracted closures. Only the four thin leaf FFI wrappers
(`call_sme2_tweak19`, `call_sme2_tweak`, `call_neon_tweak`, `call_neon_tweak_tail`,
captured by `Tweak.Groups`) and `HashAll.Available` (taking the SME2 turn succeeds)
remain external hypotheses in Lean; `--arm-chunk` discharges all 32 compiled leaf
FFI shims (in a separate probe build) and inductively proves all 10
release-archive packed-tweak kernels across all valid `0..=isize::MAX`-byte slice
group counts (`tweak_leaf.py`; `max_len` relies on Rust's `isize::MAX` slice-byte
validity invariant to bridge Lean's `Slice.len <= usize::MAX` element bound to
the native ABI). `Tweak.realized` exhibits a concrete
reference model of `Tweak.Groups`, and `Tweak.finish` proves the extracted scalar
tail loop from any valid prefix using [the one-block proof](Packed.lean) under `C1`.
The public calls also need initialized platform detection. Length mismatches
are refused before either worker (`Tweak.mismatch`, `Tweak.mismatch32`), even
for empty outputs. Unsupported widths fail the translated const assertion, not
a runtime check in a compiled program.

The pinned prelude warns that two overflowing `Step` methods are absent. The
translated range uses `IteratorRange.next` and neither missing method; the
binding checks enforce this. Controls substitute lane zero's counter, overwrite
lane zero, skip the remainder, omit a length check only in release, and zero
the domain flags passed from `Compressor::compress_many_at`.

## AArch64 packed dispatch

[Dispatch.coverage](Dispatch.lean) checks the extracted `run_packed_aarch64`
helper shared by ordinary, per-lane-counter, and iterated-chain hashing. For
every row length, positive padding threshold, SME2 overlap threshold, and
per-index correctness predicate, it returns a count no larger than the row and
a correct prefix of that length. The remaining lane count is strictly below the
padding threshold: at most two for per-lane counters (threshold 3), or seven
for ordinary batches (threshold 8). This includes the case where either SME2
attempt declines. The proof checks the bounds on the groups of 16 and 11, the
in-place overlapping 16-lane SME2 tail, the final overlapping 11-lane NEON call,
and the lone short batch that needs padding. In addition,
`Dispatch.sme2_overlap` proves that whenever SME2 accepts on a row of at least
16 lanes whose remainder reaches the overlap threshold, `run_packed_aarch64`
completes the entire row inside SME2 without invoking either NEON callback
(requiring no hypotheses on `run_neon` or `pad_neon`).

The [callback laws](Dispatch.lean) require the appropriate output values for
in-bounds calls and length preservation. Repeated SME2 and NEON calls must work
on the updated closure state, and a declined SME2 call must preserve any
already-verified prefix. `Dispatch.realized` witnesses these laws with a
supplied reference row; it is not the production implementation. Aeneas emits a
mutable slice writeback in each callback result, but its default `FnMut` type
omits that field. [The binding](block.py) specializes the three parameter types
to [FnMutWithRow](Api/FunsExternal.lean), leaving all five call sites intact.

[TweakDispatch.lean](TweakDispatch.lean) instantiates `Dispatch.Laws` directly on
the three concrete closures of `hash_packed_tweak_after` (bound via
`bind_tweak_closures` in [block.py](block.py)) and composes `Dispatch.coverage` with
the extracted 19-lane SME2 pre-pass and NEON ladder to prove the full
`hash_packed_tweak_groups` worker in Lean for every `usize` length. Under
`--arm-chunk`, [tweak_leaf.py](tweak_leaf.py) discharges all 32 thin leaf FFI shims
and inductively proves all 10 release-archive packed-tweak kernels (`neon_x4`,
`neon_p11`, `sme2_16`, `sme2_h19` × `OUT` in `{16, 32}`) across all `0..=isize::MAX`
valid slice group counts, plus `groups == 0` and SME2 `SVL != 16` zero-write refusal.

## Reconstructing a root from two stored values

[Top.rebuild](Root/Join.lean) checks a second public path. For **any** existing `TreeHasher` and message longer than a chunk, give `Cv::at` and `LastCv::at` the two correct unrooted child values of this message in this domain, at the C2SP split. Both constructors succeed. `root_hash` and `Hash::as_bytes` return exactly the reference hash. With those same children **every other** claimed total length is refused. Storage and provenance are the caller's responsibility: valid positions cannot make arbitrary bytes the right CVs.

* [Top.place and Top.invalid](Root/Place.lean) check packing and reading back every valid whole-subtree coordinate and refusing all invalid coordinates (`Cv.place` is a `NonZeroU64`, so zero is excluded at construction). `Top.configured` also covers mode construction and optional `on_this_core` under `DomainOf` (the observed key in the raw-context case). [Top.last](Root/Last.lean) characterizes acceptance **at the root's right starting positions**, including the `2^64-1` total-byte limit. `Top.check` checks the three conditions on the pair given valid level/index reads and room for the sum when adjacent.
* This path requires initialized detection and **C1u**, not C1. The [unrolled contract](Root/Parent.lean) uses the same pointer arrangement, with length 64 and counter zero. Child byte order, parent and root flags, choice of `true`, and return serialization are proved above it. `Top.compatible` checks joint consistency, not native correctness. No `Walk.Laws` premise is needed if the correct children are supplied. The independent `Walk.root_children` conclusion describes those values.
* Another `as_flattened` binding concatenates the two 32-byte arrays. `u64::trailing_zeros` uses `BitVec.ctz`. The 380 executable rows above also exercise these bindings (zero and every nonzero trailing count). No general claim about malformed internal fields, imported CV authenticity, or the production `subtree_cv` and `last_cv` methods.

## Concrete serial adapter

[Backend](Backend.lean) checks **three of the seven** methods on the real AArch64 `tree::PlatformKernels` implementation:

* `degree` calls `simd_degree` and selects 16 on NEON, 128 on SME2. No compression premise.
* `parent_root` flattens the two CVs, sets `PARENT | ROOT`, uses counter zero and length 64, dispatches to ordinary **C1** and serializes the digest. This is a different route from the C1u call in `TreeHasher::root_hash`.
* `chunk_root` forwards the key and flags to `hash_one_chunk_root`. `Backend.chunk` proves this gives the reference digest under `ChunkKernel.Calls false` (ordinary, separate output).

The checker extracts `hash_serial_on` and its actual trait dictionary.
[Pending](Api/FunsExternal.lean) supplies just `chunks`, `parents`, `subtree`
and `children`. `Backend.serial` needs `C1`, `Walk.Batches` on the chosen
domain and platform, and **only for a message of at most 1,024 bytes** the
ordinary separate-output law. The shared `Walk.Rows.chunk_root` obligation
now applies only at the original message length. `Backend.witness` checks
consistency of the four batch laws with a mathematical implementation. It
does **not** establish them for production, or check hardware ownership or
unsafe effects.

## Pure-Rust x86-64 scalar compression (`x86_scalar`)

[x86_scalar_check.py](x86_scalar_check.py) runs the same offline dual-profile
(`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline targeting
`x86_64-unknown-linux-gnu` with **zero opaque cuts and zero assembly
hypotheses**, checking **2** cryptographic source statements per profile:

* **Full 7-round state and in-place feed-forward equivalence ([x86_scalar/ScalarCompress.lean](x86_scalar/ScalarCompress.lean)).**
  Proves `X86Scalar.state_eq` (`Platform::compress_x86_scalar_le32_state`,
  shared by `compress_in_place_x86_scalar_le32` and
  `ffi_tweak::compress_merkle_path_x86_scalar`) matches the exact 16-word C2SP
  7-round compression state across all seven rounds, quarter-round `g`,
  `MSG_SCHEDULE` permutations, little-endian counter decoding, and zero-padded
  `m[8..16]`, and proves `X86Scalar.compress_eq`
  (`Platform::compress_in_place_x86_scalar_le32`) matches
  `Blake3.first8 (Blake3.BLAKE3_COMPRESS ...)` for every zero-tail 64-byte block.
* **Planted semantic fault controls ([x86_scalar_controls.py](x86_scalar_controls.py)).**
  Six planted Rust faults in `src/platform.rs` (off-by-one rotation `16 → 15`,
  swapped `MSG_SCHEDULE` entry, dropped round 6, swapped counter halves, wrong
  IV word, and dropped feed-forward XOR), each translating cleanly and failing
  in `ScalarCompress`.

## x86-64 Rust API, pure-Rust compression, and feature-lattice checks (historical note)

[x86_check.py](x86_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline for x86-64 targets (`x86_64-unknown-linux-gnu` by default, and `x86_64-apple-darwin` for Tier 2 Intel macOS), sharing target-independent Lean modules (including `Walk/`, `Chaining`, `ChunkProgram` and `Entry`) and [certificate.py](certificate.py). It checks **108** source statements per profile, including the [shared entry proofs](#reusing-a-derive-key-context):

* **Pure-Rust BLAKE3 compression (zero assembly hypotheses).** [x86/ScalarCompress.lean](x86/ScalarCompress.lean) proves `X86Scalar.compress_eq`: the shipped pure-Rust `Platform::compress_in_place_x86_scalar_le32` (`src/platform.rs`, used on Zen 5 wide AVX-512 CPUs for inputs up to 32 bytes) computes the exact low eight words of C2SP `Blake3.BLAKE3_COMPRESS` across all seven rounds, quarter-round `g`, `MSG_SCHEDULE` permutations, little-endian message/counter decoding, and feed-forward XORs. [x86/Public.lean](x86/Public.lean) lifts this to `OneBlock.zen5_le32_no_asm`: the entire public `TreeHasher::new` → optional `on_this_core` → `compress_at` → `Hash::as_bytes` pipeline for `0..=32`-byte inputs on Zen 5 matches C2SP with **no assembly kernel premise**.
* **x86-64 dispatch, one-block, stored-root, and concrete serial adapter.** [x86/Kernel.lean](x86/Kernel.lean), [x86/Packed.lean](x86/Packed.lean), [x86/Public.lean](x86/Public.lean), [x86/Root/Parent.lean](x86/Root/Parent.lean), and [x86/Backend.lean](x86/Backend.lean) verify `Platform::compress_in_place` across `SSE41`, `AVX2`, and `AVX512` (under `C1_x86`, backed separately by `prove_x86.py`), `hasher::parent_output` / `Output::root_hash` (both `dev` with `debug_assert_eq!(counter, 0)` and `release`), and **six of seven** `tree::PlatformKernels` methods (`degree` ∈ {4, 8, 32}, `parent_root`, `chunk_root`, unconditional `subtree = None`, unconditional `children = None`, and `parents`). [x86/Rows.lean](x86/Rows.lean) follows the translated `parents` through `compress_parents_parallel`, and its `StackVec` of block references to the batch worker `hash_many_rounded`, and proves the row of parent chaining values from one premise about that worker (`Rows.Blocks`: on whole 64-byte inputs with counter 0, no counter increment and no start or end flags, it writes one compression per input). `StackVec::as_slice` has a [definition](x86/Api/FunsExternal.lean) (the written prefix), with its source pinned. Only `chunks` and the worker `hash_many_rounded` remain in [Pending](x86/Api/FunsExternal.lean). `Backend.serial` uses the caller proof below when the input fits in one chunk. `HashAll.hash` uses the actual turn and tree adapter.
* **Universal CPUID/XCR0 feature-licensing lattice.** [x86/Features.lean](x86/Features.lean) proves `os_saves_avx`, `cpuid_has_leaf`, `wide_cpu`, `family`, `features_of`, `features_of_lattice_sound`, and `x86_platform` symbolically over **all `2^{129}` possible `CpuWords`**, establishing `WIDE → AVX512 → AVX2 → SSE41`, mandatory `READ`, and full OS `XCR0` register-save checks (`YMM` bits 1–2 for AVX2; opmask + `ZMM` bits 5–7 for AVX-512) before licensing SIMD kernels.
* **Shared tree-geometry helpers.** [x86/Helpers.lean](x86/Helpers.lean) proves `tree::left_chunks` equals `Blake3.leftCount` for every representable `n ≥ 2` (and refuses `n < 2`), and proves `throughput::level_of` returns `k` if and only if `len = 1024 * 2^k` (`k ≤ 53`) and refuses all other `u64` inputs.

### One chunk on x86-64

For **0 through 1,024 bytes**, [X86Chunk.paired](x86/Short.lean) checks that
one `TreeHasher` reused for any number of such messages, with either setting
of `on_this_core`, gives exactly the same 32 C2SP bytes as `hash_with`.
`plain` includes `hash`; `keyed` covers any 32-byte key. `derive` checks
both phases: a raw context and the material can each be 1,024 bytes. A
prepared key is used as supplied; it requires no bound on its original
context. These proofs need successful platform detection and the services
below, **not** `C1`, parent compression, batch workers or a correct hash
of a whole message.

[Blocks.lean](x86/Blocks.lean) follows `chunk_root` and `chunk_root_partial`
with **arbitrary** service replies. A larger input to the private caller
fails its assertion before either service. This is not a limit on the
public hash methods. There are two ways to pass the last block:

| Input | Full blocks before the last | Separate last block | Length byte |
| --- | ---: | --- | ---: |
| 64, 128, …, 1,024 bytes | `len / 64 - 1` | Last block of the input; no padding call | 64 |
| Empty or not a multiple of 64 | `len / 64` | Result of padding the remainder in fresh storage | `len % 64` |

The [bindings](x86/Api/FunsExternal.lean) split off the last element when
present. `Option::filter` runs the **extracted closure** on that pair;
it does not assume which arm to take. Array repetition uses Aeneas's
`Array.repeat`. We check the generated `MaybeUninit<u8>` copy dictionary
separately; the repetition does not call it. No read of `none` supplies a byte.

[Single.lean](x86/Single.lean) states the two remaining contracts:

* `Padding` is needed **only** for the second row. Given fewer than 64 bytes,
  `pad_block` must return those bytes followed by zeros. The returned view
  and the destination writeback must agree on all 64 initialized bytes.
* `Kernel` takes the selected platform, up to 15 full blocks, a key, a separate
  64-byte final block, a length byte at most 64 and any flags byte. The
  eight little-endian words returned by `call` must match the [program](../c1.py)
  selected by the number of **preceding** blocks. `X86Chunk.kernel_iff`
  proves this equivalent to returning the exact 32 bytes: chain the prefix
  at counter zero, then compress the **actual 64 bytes** of the last block
  with the supplied length and root flags. `X86Chunk.value` connects that
  calculation to C2SP `chunkNode`. `realized` witnesses consistency, not
  native correctness.

**Historical note (retired per `#748`/`#764`).** Earlier releases checked x86-64
release archives via `--suite x86-linux --x86-chunk`. That driver has been retired
in favor of the Z3-proved Zen 5 rolled-scalar assembly (`prove_x86.py`) and the
active `x86_scalar` Lean 4 suite (`x86_scalar_check.py`). The historical design
relied on the disassembly, instruction model, row printer, symbolic comparison,
translation to Z3, valid buffer assumptions, and correspondence between the
`-Ccodegen-units=1` probe object and inlined callers in the archive. The
[binding checks](block.py) pin the shims, short-load helper, trace hook,
extern declarations, assembly and proof inputs for review. Memory layout,
inlining/compilation of the caller, and final link remain outside the proof.

### One-block compression kernels

The same command proves the two kernels behind x86-64 `C1`:
`blake3_servil_compress_in_place_sse41` and `_avx512`, **as found in the
archive**. For every chaining value, block, counter, length byte and flags
byte, the eight words written back equal C2SP's compression. Nothing is
assumed about the upper 56 bits of the two byte arguments.

Each kernel loads three 16-byte constants relative to `rip`. The
[checker](chunk_call.py) takes exactly those bytes from the same archive
member: on ELF from the one `.rodata` section through `R_X86_64_PC32`, on
Mach-O from `__static_data` through `X86_64_RELOC_SIGNED`. It rejects a
`rip` operand without such a relocation, a relocation anywhere else, and
any other data read. On Mach-O that section is writable when loaded; the
proof reads the object's bytes and assumes nothing changes them.

`sse41::compress_in_place` and `avx512::compress_in_place` are the Rust
cuts in the Lean extraction. In the probe build each must compile to a
single `jmp` relocated to its kernel, so every argument register and the
stack reach the kernel as the caller left them. [block.py](block.py) pins
both shims and their extern declarations.

With this, [`--guarantee`](guarantee.py) splits `C1_x86` as Lean states it:
the two kernel laws are checked, and `wide_avx512 returns` (a read of the
cached CPU-feature word) is still assumed. The batch kernels behind
`Backend.OpenRows` are not part of this check.

## Streaming `ChunkState`, `Output`, Merkle helpers, and seekable XOF `OutputReader` checks

[stream_check.py](stream_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on the unmodified streaming chunk, Merkle-geometry, parent-node, and seekable XOF source (`src/hasher.rs`, `src/lib.rs`, `src/platform.rs`) for `x86_64-unknown-linux-gnu` and `x86_64-apple-darwin`, checking **35** source statements per profile:

* **Streaming `ChunkState` and `Output` ([stream/Chunk.lean](stream/Chunk.lean)).** Under `C1` only (and reusing the pure-Rust Zen-5 scalar proof `X86Scalar.compress_eq` for `<= 32`-byte blocks), proves `ChunkState::new`, `count`, `start_flag`, `Platform::compress_blocks`, `ChunkState::update` (every branch: partial buffer fill, full-block flush with zero-tail restoration, multi-block `compress_blocks`, trailing buffer fill, and fail-closed overflow refusal above `1024` bytes in both `dev` and `release`), `ChunkState::output` equal to C2SP `Blake3.chunkNode`, `Output::chaining_value`, `Output::root_bytes`, and arbitrary-split multi-call streaming invariance (`Chunk.streaming_split_invariant`).
* **Seekable XOF `OutputReader` and past-`2^64-1` refusal ([stream/Xof.lean](stream/Xof.lean)).** Under `C_xof` (`compress_xof` and `xof_many`, backed separately by `prove_output.py` and `prove_output8.py`), proves `Output::root_output_block`, `OutputReader::{new, position, remaining, set_position, fill_one_block, fill}`, block-cache coherence (`ValidReader`: `cache_valid` holds only strictly mid-block, `set_position` and block-boundary completion invalidate the cache), fail-closed refusal of reads past byte `2^64 - 1` in both `dev` and `release` (`Xof.fill_past_end_refused`), and arbitrary-split multi-call streaming XOF equivalence (`Xof.streaming_split_invariant`) against C2SP `Blake3.output`.
* **Merkle subtree alignment and parent-node XOF composition ([stream/Extra.lean](stream/Extra.lean)).** Proves `hasher::ones` (exact 64-bit popcount `≤ 64`), `hasher::subtree_len` (for every `counter < 2^54` and `1024 < remaining`, overflow-free execution returning the strictly largest power-of-two chunk subtree `1024 * 2^k ≤ remaining` with `2^k ∣ counter`), and `hasher::parent_output` equal to C2SP `Blake3.parentNode` — composed end-to-end with `Output::chaining_value`, `Output::root_bytes`, and seekable `OutputReader::new → set_position → fill`.
* **Planted semantic fault controls ([stream_controls.py](stream_controls.py)).** Planted Rust faults — including release-only past-`2^64-1` XOF guard removal, release-only chunk overflow guard removal, stale `OutputReader` cache on seek or block boundary, missing `ROOT`/`CHUNK_START`/`CHUNK_END` flags, omitted zero-tail buffer clear on flush, big-endian `le_bytes`, off-by-one shift or omitted low-bit mask in `subtree_len`, and swapped children in `parent_output` — each translate cleanly and fail in their exact target Lean module (`Xof`, `Chunk`, `Kernel`, or `Extra`).

## Incremental `Hasher` state machine, `hasher::{push, fill}`, `Hash`, and `convenience::hash` checks

[hasher_check.py](hasher_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on the unmodified incremental `Hasher` state machine, lazy Merkle stack promotion, and public `Hash`/`convenience::hash` entry points (`src/incremental.rs`, `src/hasher.rs`, `src/lib.rs`, `src/convenience.rs`), checking **16** additional source statements per profile:

* **Domain guards and incremental counters ([hasher/State.lean](hasher/State.lean)).** Proves `incremental::check_input_room` exact `2^64 - 1` message-length domain guard (`ok ()` iff `count + incoming < 2^64`, `fail .panic` otherwise), `Domain::is_plain`, exact overflow-free `HasherCore::count` and `Hasher::count`, and `Hasher::is_plain_single_chunk_staged`.
* **Public `Hash` and `convenience::hash` ([hasher/HashApi.lean](hasher/HashApi.lean)).** Proves `Hash::{as_bytes, from_bytes}` roundtrip bijection, `Hash::from_slice` exact 32-byte acceptance/rejection, and `convenience::hash` dispatch with `Blake3.IV` and `flags = 0` against C2SP `Blake3.hash`.
* **Lazy Merkle stack push & chunk-boundary rollover ([hasher/StackFill.lean](hasher/StackFill.lean)).** Proves `hasher::push` exact binary-counter merge (`popcount(counter)`) + CV push, and `hasher::fill` across all three regimes (empty chunk no-op, partial-chunk accumulation with empty remainder and untouched stack, and full-chunk rollover computing `Output::chaining_value`, pushing onto `CvStack`, initializing `ChunkState::new key (counter + 1) flags platform`, and returning the exact unconsumed tail).
* **Planted semantic fault controls ([hasher_controls.py](hasher_controls.py)).** Six planted Rust faults across `src/convenience.rs`, `src/incremental.rs`, `src/lib.rs`, and `src/hasher.rs` (wrong flags in `convenience::hash`, off-by-one `check_input_room`, inverted `Domain::is_plain`, strict `<` single-chunk staged bound, wrong `push` merge target, and skipped counter increment in `fill`), each translating cleanly and failing in its exact target Lean module (`HashApi`, `State`, or `StackFill`).

## Constant-time slice equality, C ABI descriptors, `Domain`/`Mode` key derivation, and parallel Merkle-tree algebra checks

[extra_check.py](extra_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on 21 additional unmodified roots across `src/ct.rs`, `src/output_common.rs`, `src/lib.rs`, `src/platform.rs`, and `src/throughput.rs`, checking **27** additional source statements per profile (including zero-assumption extraction and proof of `platform::words_from_le_bytes_32` against C2SP `Blake3.wordsLE`):

* **Constant-time slice comparison, views, and C ABI descriptor zero-padding ([extra/CtDesc.lean](extra/CtDesc.lean)).** Proves `ct::eq_slice_32` exact length-32 rejection and equality under `ct::eq_32`, `ContextKey::{from_bytes, as_bytes}` bijection, `Hash::as_slice` exact view, and `output_common::Input::new` exact zero-initialization of all 6 C ABI padding bytes.
* **`ContextKey::new` and all three `Domain::from_mode` variants ([extra/DomainMode.lean](extra/DomainMode.lean)).** Closes `ContextKey::new` against C2SP `Blake3.blake3 Blake3.IV Blake3.DERIVE_KEY_CONTEXT`, and proves `Domain::{plain, from_mode, key, flags}` and `TreeHasher::of_domain` exact against C2SP `Blake3.lean` across `Plain`, `Keyed`, and `DeriveKey(&ContextKey)` (zero runtime assumptions for `Domain::from_mode`).
* **Parallel Merkle-tree coordinate algebra and right-edge reduction ([extra/TreeAlgebra.lean](extra/TreeAlgebra.lean)).** Proves `throughput::level_of` exact power-of-two chunk height and refusal, `throughput::place` & `throughput::subtree_place` exact packing and `1024 * 2^level` length check, `throughput::half_places` & `Cv::halves_bytes` exact parallel-pool sibling guard (accepting valid child halves and refusing swapped or wrong-subtree CVs), `Cv`/`LastCv` accessors, and `TreeHasher::last_parent_cv` exact right-edge C2SP `Blake3.parentNode` merge and non-sibling refusal.
* **Planted semantic fault controls ([extra_controls.py](extra_controls.py)).** Ten planted Rust faults across `src/ct.rs`, `src/output_common.rs`, `src/lib.rs`, and `src/throughput.rs`, each translating cleanly and failing in its exact target Lean module (`CtDesc`, `DomainMode`, or `TreeAlgebra`).

## Multi-threaded `blake3-servil-multithreaded` (`threads/`) lane-splitting, wire-queue, park/wake, `OutputReader`, and end-to-end `fold_multi_cvs` Merkle piece-fold checks

[threads_check.py](threads_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on 24 unmodified roots across the multi-threaded `blake3-servil-multithreaded` crate (`threads/src/{lanes,pipeline_wire,pipeline,park,wrappers}.rs`), checking **26** additional source statements per profile:

* **Lane mode splitting and piece sizing ([threads/Lanes.lean](threads/Lanes.lean)).** Proves `lanes::parts` / `lanes::whole` exact roundtrip across all three `Mode` variants (`Plain`, `Keyed`, `DeriveKey`), fail-closed refusal on missing keys, and `lanes::next_piece_len` exact power-of-two chunk sizing in `[8192, 131072]` (`2^13 .. 2^17`) plus fail-closed `threads = 0` refusal in both `dev` (`debug_assert!`) and `release` (`divisionByZero`).
* **FIFO wire queue, room-refword, execution flags, slot tiers, park/wake fanout, and `OutputReader` ([threads/Wire.lean](threads/Wire.lean)).** Proves `pipeline_wire::IndexRing::{is_empty, front, push_back, pop_front}` exact FIFO queue semantics, branchless wraparound, capacity-full panic refusal, and empty-to-empty roundtrip; `RoomRefword::{from_raw, is_closing, credits}` exact disjoint high-bit / credit decomposition; `ActionExec::{from_flags, is_custom, is_sme2}` 2-bit bijection; `pipeline::slot_tier` exact `k - 10` tier indexing; `park::split` exact wake conservation (`now ≤ fanout ∧ now + owed = need`); and `wrappers::OutputReader::{from_core, fill, position, remaining, set_position}` exact XOF delegation, cursor arithmetic (`position + remaining = 2^64 - 1`), and C2SP slice extraction.
* **End-to-end lazy Merkle piece-fold to C2SP root digest ([threads/Fold.lean](threads/Fold.lean)).** Above the verified `blake3-servil-core` `TreeHasher::{parent_cv, last_parent_cv, root_hash}` boundary (`ThreadsContract`, proved non-vacuous by `ThreadsVerify.runtime_consistent`), proves `pipeline::merge_pieces` (no-op and exact `used - popcount64 count` binary-carry sibling merge chain), `pipeline::push_piece` exact lazy settle + slot write, `pipeline::finish_pieces` exact right-to-left `Rev<slice::Iter>` fold, and **full end-to-end `pipeline::fold_multi_cvs`** (`1 ≤ whole.len < 64` arbitrary multi-piece batches → exact C2SP `Blake3.leftCount`-balanced Merkle tree root digest `merkleRoot`, plus empty-slice panic refusal).
* **Planted semantic fault controls ([threads_controls.py](threads_controls.py)).** Twelve planted Rust faults across `threads/src/{lanes,pipeline_wire,pipeline,park,wrappers}.rs` (dropped key in `lanes::parts`, off-by-one shift in `next_piece_len`, inverted `IndexRing::is_empty`, off-by-one wraparound in `push_back`, missing wrap in `pop_front`, unmasked closing bit in `RoomRefword::credits`, broken `ActionExec::is_custom`, double-wake bug in `park::split`, off-by-one `OutputReader::remaining`, swapped sibling children in `merge_pieces`, forward iteration instead of `.rev()` in `finish_pieces`, and wrong preceding count in `fold_multi_cvs`), each translating cleanly and failing in its exact target Lean module (`Lanes`, `Wire`, or `Fold`).

## Public `Hasher` and `HasherCore` streaming lifecycle checks

[inc_check.py](inc_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on 13 unmodified roots across `src/incremental.rs`, checking **25** additional source statements per profile:

* **Construction, key extraction, and 16 KiB SIMD group-push ([inc/GroupPush.lean](inc/GroupPush.lean)).** Proves `Hasher::{new_with_domain, is_plain, fresh_key, take_held}` and `HasherCore::{count, merge_cv_stack, push_cv, push_group}`: exact fresh core construction, empty stage, key extraction, and aligned 16 KiB group push.
* **Reset, `on_this_core`, 5-branch `root_output`, `finalize`, `finalize_xof`, and `update` ([inc/Lifecycle.lean](inc/Lifecycle.lean)).** Proves `Hasher::on_this_core` (core pinning and observational transparency on C2SP `finalize`), `HasherCore::reset` and `Hasher::reset`, and end-to-end `update` / `finalize` / `finalize_xof`. **Proof boundary:** `crate::subtree_output` (used for aligned staged tails in `Hasher::root_output`) is an opaque extraction boundary contracted via `IncContract.subtree_output_exact` (preserving key, flags, starting chunk counter `first_chunk`, and represented bytes); `hasher::above` requires `node.first_chunk = counter`.
* **Planted semantic fault controls ([inc_controls.py](inc_controls.py)).** Eleven planted Rust faults across `src/incremental.rs`, each translating cleanly and failing in its exact target Lean module (`GroupPush` or `Lifecycle`).

## Public `TreeHasher`, `last_max`, `left_len`, and `convenience::hash_xof` checks

[tree_check.py](tree_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on 16 unmodified roots across `src/throughput.rs` and `src/convenience.rs`, checking **29** additional source statements per profile:

* **Merkle split & right-edge byte budget ([tree/LeftAndLast.lean](tree/LeftAndLast.lean)).** Proves `throughput::left_len` exact equality with `1024 * Blake3.leftCount ((len + 1023) / 1024)`, C2SP Section 4.3.2 full-and-big bounds, and `throughput::last_max` right-edge limits.
* **Public `TreeHasher` dispatch & `convenience::hash_xof` ([tree/RootAndApi.lean](tree/RootAndApi.lean)).** Proves `TreeHasher::{new, on_this_core, turn, hash, hasher, compressor, subtree_cv, subtree_cv_under, subtree_halves, last_cv, root_hash}` and `convenience::hash_xof` exact C2SP equivalence (including `r.inner.counter = 0`, `r.inner.platform = .detected`, `r.position_within_block = 0`, and `r.cache_valid = false`) and root truncation refusal. **Proof boundary:** `crate::subtree_output` and `crate::prefetch_cold` are opaque extraction boundaries contracted via `TreeContract.{subtree_output_exact, prefetch_cold_total}` (`subtree_output_exact` establishes the mathematical C2SP subtree XOF stream and `counter = 0` at `ctr = 0`), and `TreeContract.sme2_turn_take` models `Sme2Turn::take` conditionally on an uncontended SME2 turn grant (under contention, `Sme2Turn::take` returns `Platform::NEON`).
* **Planted semantic fault controls ([tree_controls.py](tree_controls.py)).** Seventeen planted Rust faults across `src/throughput.rs` and `src/convenience.rs`, each translating cleanly and failing in its exact target Lean module (`LeftAndLast` or `RootAndApi`).

## Batch, `Prepared`/`Batch` slot layout (`#458`), `many::assert_slots` OOB guard (`#419`), and SME2 batch-sizing checks

[batch_check.py](batch_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on 19 unmodified pure-Rust roots across `src/block.rs`, `src/many.rs`, `src/ffi_packed.rs`, and `src/ffi_tweak.rs` with **zero runtime hooks / zero external crate axioms**, checking **32** additional source statements per profile:

* **Whole-block `Batch`, `Batch::{from_checked_slots, part}` (`#458`), and `Prepared::part` ([batch/BlockSlots.lean](batch/BlockSlots.lean)).** Proves `block::blocks_per`, `block::batch_slot_bytes`, `Batch::from_blocks`, `Batch::from_checked_slots`, `Batch::part`, and `Prepared::part` alignment, overflow, and bounds checks.
* **`many::assert_slots` (`#419`) and SME2 batch-sizing planner ([batch/ManySlots.lean](batch/ManySlots.lean)).** Proves `many::slot_len`, `many::packed`, `many::assert_slots` exact bounds/zero-padding acceptance and OOB refusal, and SME2 batch-sizing bounds.
* **32-bit counter-wrap soundness guards & tweak flags ([batch/WrapGuards.lean](batch/WrapGuards.lean)).** Proves `ffi_packed::non_wrap_u32_len` returns the exact maximal non-carrying segment length; `ffi_tweak::tweak_root_flags` preserves input flags, sets `CHUNK_START | CHUNK_END | ROOT`, and sets bit 8 (`PACKED_TRUNC16_BIT`) iff `OUT == 16`; and `ffi_tweak::merkle_batch_no_u32_wrap` exactly implements its conservative acceptance predicate (`MerkleBatchNoWrap`), whose acceptance guarantees an invariant counter high word (`t_hi`) for every zipped lane and every specified Merkle node level `h < height`. The SIMD kernels themselves are outside these proofs.
* **Planted semantic fault controls ([batch_controls.py](batch_controls.py)).** Nineteen planted Rust faults across `src/block.rs`, `src/many.rs`, `src/ffi_packed.rs`, and `src/ffi_tweak.rs`, each translating cleanly and failing in its exact target Lean module (`BlockSlots`, `ManySlots`, or `WrapGuards`).

## Counter-range segmentation, AArch64 sequential ladder, and `Compressor::compress_counter_range`

[range_check.py](range_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on 5 unmodified roots across `src/ffi_tweak.rs` and `src/throughput.rs`, checking **7** additional source statements per profile:

* **Non-wrap counter segmentation & AArch64 sequential ladder ([range/Ladder.lean](range/Ladder.lean)).** Proves `ffi_tweak::for_non_wrap_u32_segments` partitions any output slice into contiguous non-wrapping `u32` counter segments (each lane `i` receives `start_counter.wrapping_add(i)` with constant high 32-bit word within each segment) and `ffi_tweak::run_seq_aarch64_ladder` runs the hybrid, SME2 16-lane, and NEON 11-lane passes (including overlapping trailing passes) and returns `(done, seg_out)` with `done ≤ seg_out.len`, progress bounds `seg_out.len - done < 11` (and `< 4` whenever `overlap_tail = true` and `11 ≤ seg_out.len`), and every completed lane `j < done` filled with `f j`.
* **Tiled & single-block counter-range dispatch ([range/CounterRange.lean](range/CounterRange.lean)).** Proves `ffi_tweak::compress_tiled_range`, `ffi_tweak::compress_counter_range_on` (exact per-lane output for every element across its `input.len()` dispatch — `0`, `16`, `32`, `64`, and the general scalar loop — plus refusal of `input.len() > 64` and refusal of `OUT ∉ {16, 32}`), and polymorphic `Compressor::compress_counter_range<OUT>` for both `OUT = 16` and `OUT = 32` (including the `out.len() >= SME2_SIZED_BATCH` turn-sizing argument). **Proof boundary:** `CounterRange.lean` proves these theorems conditionally on `CounterRangeHost` (`compress_range0_on` and `compress_range16_on` are opaque extraction boundaries contracted via `hrange0`/`hrange16`, `compress_many_at_on` and `compress_one_at` are contracted via `ManySpec`/`hone`, and `turn_if` is contracted via `hturn`); `CounterRange.lean` does not compose `Ladder.lean`, and the underlying SIMD kernels remain outside these proofs.
* **Planted semantic fault controls ([range_controls.py](range_controls.py)).** Thirteen planted Rust faults across `src/ffi_tweak.rs` and `src/throughput.rs` (including both overlap-offset and progress/remainder faults on `run_seq_aarch64_ladder`), each translating cleanly and failing in its exact target Lean module (`Ladder` or `CounterRange`).

## Parallel Merkle paths, `MerklePaths`, `Compressor` batch/Merkle APIs, `Platform::to_own_core`, and `TreeHasher::{parent_cv, last_parent_cv}`

[merkle_check.py](merkle_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on 15 unmodified roots across `src/ffi_tweak.rs`, `src/throughput.rs`, and `src/platform.rs`, checking **20** additional source statements per profile:

* **Parallel Merkle paths, `MerklePaths` constructors, & six public `Compressor` methods ([merkle/MerklePaths.lean](merkle/MerklePaths.lean)).** Proves `ffi_tweak::compress_merkle_paths_on` empty fast path, per-lane agreement with `laneRoot` (parameterized by arbitrary `LeafOracle` and `PathOracle` functions) across SME2 16-lane, NEON 8-lane, and scalar tail passes (for both `leaf_counters = None` and `Some(lc)`), five fail-closed refusal theorems (`indices.len() != out.len()`, `node_base_counters.len() != out.len()`, `leaf_counters.len() != out.len()`, and—for non-empty output with representable size arithmetic—`record_stride < height + 1` and `records.len() < needed`), `MerklePaths::{from_nodes, from_leaves, len, is_empty, height}` checked descriptor validation and accessors, plus six public `Compressor` entry points: polymorphic `compress_many_at<N, OUT>`, polymorphic `compress_many_32_sequential<OUT>`, `compress_chains_16{,_strided}`, and `compress_merkle_paths_16` (checking `out.len() >= SME2_SIZED_BATCH` turn sizing and domain/platform forwarding), and `compress_merkle_path_16` (checking `self.platform()` dispatch and domain forwarding).
* **`Platform::to_own_core` & `TreeHasher::{parent_cv, last_parent_cv}` ([merkle/Parents.lean](merkle/Parents.lean)).** Proves `Platform::to_own_core` maps `SME2 -> NEON` and preserves `NEON -> NEON`; `TreeHasher::parent_cv` accepts valid sibling `Cv` pairs (even `left.index`, `right.place == left.place + 1`), hashes with `flags | PARENT`, computes exact parent coordinate `(level + 1, left.index / 2)`, and refuses non-siblings; and `TreeHasher::last_parent_cv` accepts valid `(Cv, LastCv)` sibling pairs (`right.first_chunk == (left.index + 1) << level`), computes exact `(index << level, (1024 << level) + right.len)`, and refuses non-siblings.
* **Proof boundary:** All theorems are proved conditionally on the universally quantified `MerkleHost` contract (zero extraction axioms): `MerklePaths.lean` proves agreement relative to arbitrary `LeafOracle` / `PathOracle` functions and prefix-correct `MerkleGroupsSpec` (which permits zero SIMD progress since the scalar tail loop finishes all remaining lanes), not an independent BLAKE3 Merkle-root specification. The opaque SIMD/packed helpers (`run_merkle_groups`, `compress_merkle_path_on`, `compress_one_at`, `compress_many_at_on`, `compress_many_32_seq_on`, `compress_chains_16{,_strided}_on`), the two group-runner closure bodies (`closure_1`, `closure_2`), `Compressor::turn_if`, `Sme2Turn::drop`, and `aarch64_parent_compress` remain outside these proofs. In the `release` profile, the single `1#i32` shift literal inside `throughput::parent_place` is reversibly bound via `IScalar.hcast .U32 1#i32` (matching `batch_check.py`).
* **Planted semantic fault controls ([merkle_controls.py](merkle_controls.py)).** Twenty-one planted Rust faults across `src/ffi_tweak.rs`, `src/throughput.rs`, and `src/platform.rs`, each translating cleanly and failing in its exact target Lean module (`MerklePaths` or `Parents`).

## Pure-Rust `Hash`/`ContextKey` conversions, `subtree_len`, `Blocks`, and `Batch`

[hex_check.py](hex_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on **11 unmodified pure-Rust roots** across `src/lib.rs`, `src/hasher.rs`, and `src/block.rs`, with **zero `Host` class** and **zero opaque crate functions**, checking **12** additional source statements per profile:

* **Key/hash conversions ([hex/HexAndHash.lean](hex/HexAndHash.lean)).** Proves `Hash::from_slice` accepts every 32-byte slice and refuses every other length, `Hash::from_slice(h.as_slice()) = Ok(h)`, `Hash::from_bytes`/`Hash::as_bytes` round-trip, and `ContextKey::as_bytes` preserves its array verbatim.
* **Subtree power-of-two sizing, `ChunkState::start_flag`, `Blocks`, and `Batch` ([hex/SubtreeAndBlocks.lean](hex/SubtreeAndBlocks.lean)).** Proves `ChunkState::start_flag` returns `CHUNK_START` iff `blocks_compressed == 0`; on the domain `remaining > 0` and `counter * 1024 < 2^64`, `hasher::subtree_len` never panics on `.expect("bounded by len: usize")` and returns the exact largest power of two `≤ remaining` that divides `counter * 1024` when `counter > 0` (behavior outside that domain, including `counter * 1024` overflow in `dev`, is not claimed); `Blocks::from_mut` refuses oversized lengths (`len > blocks.len() * 64`), zeroes all trailing bytes past `len` in the final block while preserving every message byte `< len`, and returns the active prefix slice value (`mkDangling` when `len == 0`, else `mkPtr (Slice Block) (&blocks'[..len.div_ceil(64)])`); `Blocks::from_zero_padded` accepts iff the slice is `TrailingZeroPadded` (and unconditionally accepts every buffer prepared by `Blocks::from_mut`); and `Batch::{message_len, is_empty, len}` compute exact counts across all valid strides. **Proof boundary:** `hex/Api/TypesExternal.lean` models `core::ptr::NonNull<T>` as a value-preserving inductive (`mkDangling` vs `mkPtr A val`) capturing source slice content and extent across `NonNull::from` and `NonNull::cast`, NOT allocation identity, raw pointer addresses, alignment, aliasing, or Rust pointer provenance (distinct equal-valued slices are indistinguishable); `hex/Api/FunsExternal.lean` models Rust `core::` helpers (`usize::try_from`, `u64::wrapping_neg`, `usize::saturating_mul`, `Option::and_then`, `slice::Iter::{any, all}`) plus an unreachable panic stub for `TryFromIntError::fmt` (never invoked on the proved `Ok` path of `subtree_len`); both `dev` and `release` run with zero edits to raw Aeneas `Funs.lean`.
* **Planted semantic fault controls ([hex_controls.py](hex_controls.py), [hex_witnesses.py](hex_witnesses.py)).** Sixteen planted Rust faults directly covering all 11 roots across `src/lib.rs`, `src/hasher.rs`, and `src/block.rs` (including dangling-pointer, strict-bound, and oversized-return faults). Each control must translate cleanly, fail the positive Lean proof module (`HexAndHash` or `SubtreeAndBlocks`) with case-specific diagnostic evidence, AND satisfy a zero-axiom Lean 4 concrete refutation witness (`HexWitness.refutes`, strictly `[propext, Classical.choice, Quot.sound]`) proving the mutated function violates the exported specification on a concrete input (preventing behavior-preserving refactors from passing).

## `Output` / `CvStack`, `le_bytes` bijection, single-block `Compressor`, `hash_blocks`, and `hash_many_keyed_one`

[output_check.py](output_check.py) runs the same offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on **15 unmodified pure-Rust roots** across `src/hasher.rs` and `src/throughput.rs` for `aarch64-apple-darwin`, checking **26** additional source statements per profile:

* **Little-endian serialization bijection, `Output`, `parent_output`, `ones`, and `CvStack` ([output/OutputAndStack.lean](output/OutputAndStack.lean)).** Proves `hasher::le_bytes` and `platform::words_from_le_bytes_32` compute exact 32-byte/8-word little-endian encodings and form an exact bijection (`le_bytes_words_roundtrip`, `words_le_bytes_roundtrip`); conditionally on successful expected compression replies, `Output::chaining_value` forwards all `Output` fields to `Platform::compress_in_place` and serializes via `le_bytes`, `Output::root_bytes` forces `counter = 0` and `flags | ROOT`, and `Output::root_hash` matches `Output::root_bytes` for `self.counter == 0` in both `dev` and `release`; `hasher::parent_output` builds `block = left ++ right` with `block_len = 64`, `counter = 0`, and `flags | PARENT`; `hasher::ones` computes exact 64-bit popcount `≤ 64`; `CvStack::clear` resets `len = 0` while preserving `cvs`/`wide`; `CvStack::value` refuses `i ≥ self.len`, returns `rows[i % 8]` when `i < self.len`, `i < 64`, and bit `i` of `self.wide` is set, and returns `ok cv` when `i < self.len`, `i < 55`, bit `i` of `self.wide` is clear, and `self.cvs[i] = some cv`; and `CvStack::push` refuses `self.len ≥ 55`, writes `some cv` at `self.len`, clears bit `self.len` of `self.wide` while preserving all other bits, increments `len`, and round-trips with `CvStack::value` at `self.len` while preserving the modeled `CvStack::value` result (including any failure on an uninitialized slot) at every prior index `< self.len`.
* **Single-block `Compressor`, `TreeHasher::{compressor, hash_blocks}`, `hash_blocks`, and `hash_many_keyed_one` ([output/KeyedAndCompressor.lean](output/KeyedAndCompressor.lean)).** Proves `TreeHasher::compressor` preserves `domain` and `platform`; conditionally on expected `hash_serial_blocks_on` replies, `TreeHasher::hash_blocks` forwards `self.platform`, `input`, `self.domain.key`, and `self.domain.flags` verbatim; conditionally on expected `ffi_packed::compress_one_at` replies, `Compressor::{compress_at, compress_at_16}` forward `domain.key`, `domain.flags`, and `self.platform` at widths `32` and `16`; conditionally on successful `Mode::key`, `Platform::detect`, and `hash_serial_blocks_on` replies, `throughput::hash_blocks` derives `(key, flags)` from an uninitialized slot and forwards them with the detected platform verbatim; and `throughput::hash_many_keyed_one` panics on `keys.len() != out.len()`, returns `ok out` on empty equal slices given successful `Platform::detect`, and for non-empty equal slices proves lane-wise agreement with an arbitrary per-key specification `spec : Bytes32 → Bytes32` — on short inputs (`input.len() ≤ 64`) conditionally on successful detection, length-preserving bounded-progress prefix-correct `output_common::hash_many_keyed_one_block` (given the zero-padded 64-byte block and `input.len() as u8`), and `compress_one_at 32` scalar correctness with `KEYED_HASH` (`16`) and counter `0` for every key; and on long inputs (`input.len() > 64`) conditionally on successful detection, `Sme2Turn::take(plat, input.len() >= 16384)`, and `hash_serial_on` correctness with `KEYED_HASH` (`16`) for every key.
* **Proof boundary:** Host-dependent results are conditional on the successful responses specified in each theorem from an arbitrary, universally quantified, pure `OutputHost` (zero extraction axioms) covering 7 opaque native/runtime boundaries (`Platform::detect`, `Sme2Turn::take`, `Platform::compress_in_place`, `ffi_packed::compress_one_at`, `output_common::hash_many_keyed_one_block`, `hash_serial_blocks_on`, `hash_serial_on`), plus `Sme2Turn::drop` kept opaque in Charon. `Mode::key`, `Mode::key_and_flags`, `Domain::from_mode`, and `platform::words_from_le_bytes_32` are extracted and proved directly (zero key-derivation host assumptions across all three `Mode` variants). No native compression, platform detection, turn acquisition/release, or serial hashing implementation is verified here. The non-empty keyed results establish lane-wise agreement with an arbitrary per-key specification (not an independent BLAKE3 keyed digest), and `OutputHost` is a pure functional interface rather than an execution-trace model (invocation counts and ordering are not independently modeled). Stack reads require the stated index and initialization hypotheses; global stack reachability and initialization invariants are outside this suite, and uninitialized reads are modeled as `fail .undef` rather than defined Rust behavior. `output/Api/TypesExternal.lean` models `MaybeUninit<T>` as `Option T` (`none` = uninitialized), `NonNull<T>` as a value-preserving inductive (`mkDangling` vs `mkPtr A val`, not raw addresses, allocation identity, or Rust pointer provenance), and `ChunksExactMut<T>`; `output/Api/FunsExternal.lean` models Rust `core::` helpers (`u8::try_from`, `u64::count_ones`, `as_chunks`, `chunks_exact_mut`, bidirectional mixed `Zip`, plus an unreachable panic stub for `TryFromIntError::fmt` never invoked on `64usize -> u8`). In the `release` profile, `Output::root_hash` elides its debug-only `debug_assert_eq!(self.counter, 0)` check (covered under the `self.counter = 0#u64` hypothesis), and two shift-count operands inside `CvStack::is_row` and `CvStack::push` are reversibly bound with `UScalar.cast .U32` (exact modulo 64); `output_check.py` verifies exact directional lowering equivalence across all extracted definitions.
* **Planted semantic fault controls ([output_controls.py](output_controls.py), [output_witnesses.py](output_witnesses.py)).** Twenty-five planted Rust faults directly covering all 15 roots plus `platform::words_from_le_bytes_32` and `Mode::key` across `src/hasher.rs`, `src/throughput.rs`, `src/lib.rs`, and `src/platform.rs`. Each control must translate cleanly, fail its exact target Lean proof module (`OutputAndStack` or `KeyedAndCompressor`) with pairwise-distinct single-block diagnostic evidence, AND satisfy a Lean 4 concrete refutation witness (`OutputWitness.refutes`, using no axioms beyond `[propext, Classical.choice, Quot.sound]`) proving the mutated extracted function violates the universally quantified modeled API specification on a concrete input (using discriminating abstract `OutputHost` instances where applicable).

## Complete `blake3-servil-core` public API coverage (`Hasher::new`, `OutputReader`, `Block`/`Blocks`/`Prepared`/`Batch`, `TreeHasher`, `throughput::*`, and `Compressor`)

[core_complete_check.py](core_complete_check.py) runs the offline dual-profile (`dev` and `release`) Charon/Aeneas/Lean 4.36.0 pipeline on all **28 remaining public roots** across `src/incremental.rs`, `src/lib.rs`, `src/block.rs`, `src/throughput.rs`, `src/many.rs`, and `src/each.rs` for `aarch64-apple-darwin` (covering all **85 public functions & methods** + all **4 concrete `Prepared::as_batch` trait impls** across the `run.py` suites), checking **66** source statements and **69** extracted definitions per profile:

* **`Hasher::new` and `OutputReader::{position, set_position, fill}` ([core_complete/XofAndHasher.lean](core_complete/XofAndHasher.lean)).** Extracts `ChunkState::new`, `CvStack::new`, `Stage::new`, `Domain::key`, and `Mode::key` transparently: conditionally on successful `Domain::from_mode` and `Platform::detect` replies, proves full structural equality of the constructed `Hasher` (`core.domain = dom`, all 7 `chunk_state` fields, all 6 `cv_stack` fields including `cvs = [none; 55]`, `widths = [0; 8]`, `rows = [[none; 32]; 8]`, and both `stage` fields `len = 0`, `buf = [none; 16384]`). Proves `OutputReader::position` returns exact `counter * 64 + position_within_block` whenever that value fits in `u64`; `OutputReader::set_position` sets `counter = pos / 64`, `position_within_block = pos % 64`, `cache_valid = false`, and round-trips with `position`; and `OutputReader::fill` returns untouched on empty slices (preserving any pre-existing cache state), refuses reads past `2^64 - 1` bytes (BLAKE3 #423), preserves `r'.inner` up to `counter`, retains a valid cached block whenever the input slice is nonempty and `r'.position_within_block > 0`, agrees with the modeled XOF stream across cached partial bytes, `xof_many` full blocks with `flags | ROOT`, and trailing partial bytes in both `dev` and `release`, and composes across consecutive `fill` calls (`output_reader_fill_compose`).
* **`Block`, `Blocks`, `Prepared`, and `Batch` ([core_complete/BlockAndBatch.lean](core_complete/BlockAndBatch.lean)).** Under concrete value-level `flattenBlocks`/`unflattenBlocks` definitions in `Api/FunsExternal.lean` for `blocks_as_bytes_raw`, `blocks_as_bytes_mut_raw`, `bytes_as_blocks_raw`, and `nonnull_as_blocks_raw` plus the `CoreHost.bytes_align_offset` boundary, proves `Block::bytes` returns `flattenBlocks blocks` (length `blocks.len * 64`); `Block::bytes_mut` returns `flattenBlocks blocks` with writeback `flattenBlocks (back s') = s'` for any length-preserving mutation `s'`; `Block::from_bytes` returns `Some(&[])` on empty slices, `None` when `bytes_align_offset != 0` or `bytes.len % 64 != 0`, and `Some(bs)` with `flattenBlocks bs = bytes` (length `bytes.len / 64`) otherwise; `Blocks::from_bytes_zero_padded` handles empty, overflow, misaligned (`bytes_align_offset != 0`), non-multiple-of-64, short, and aligned trailing-zero-padded slices; `Blocks::{blocks, len, is_empty, as_bytes}`, `Batch::{bytes, message_len, slot, len, is_empty}`, `Prepared::part`, and all 4 concrete `Prepared::as_batch` impls (`Batch`, `[[u8; 16]]`, `[[u8; 32]]`, `[[u8; 64]]`) satisfy exact byte/slot geometry (`Blocks::as_bytes` returns `(flattenBlocks blocks).take len`); and `Batch::from_blocks_with` refuses slot overflow and non-multiple block counts while establishing under reachable-index `FnMut` hypotheses both the pure functional `batchFoldSlots` writeback/return postcondition (zero-filling trailing padding `[message_len, slot)` when `message_len > 0` and preserving original bytes when `message_len == 0`) and propagation of a callback trap (`fail panic`) when the callback succeeds on `0..j` and fails at any reachable index `j < count` including `message_len == 0` (`batch_from_blocks_with_invokes_all_indices`; the pure functional model does not independently export a callback-event trace or invocation multiplicity).
* **`TreeHasher::{hash_slices, hash_many, hash_each, parent_cvs}`, `throughput::{hash_many, hash_each, update_each, finalize_each}`, and `Compressor::{new, on_this_core}` ([core_complete/TreeAndEach.lean](core_complete/TreeAndEach.lean)).** Proves `TreeHasher::hash_slices` computes exact concatenated-slice hashes across all three tiers (`≤ 64 B` stack block, `65..=1024 B` stack chunk, `> 1024 B` or `usize` overflow streaming under a pure `HRel` state contract) via hybrid tail-recursion (`≤ 64` slices) and balanced binary-split fallback (`> 64` slices; an implementation-level bound keeping unoptimized debug stack depth to `≤ 64 + log2(n)` frames, not an exported Lean resource theorem) for total lengths `≤ 2^64 - 1`, and refuses total lengths `> 2^64 - 1` (`tree_hasher_hash_slices_refuses_overflow`). Extracts `many::assert_slots`, `many::hash_many_on`, `hash_many_serial`, and `hash_many_serial_from` transparently, proving length-mismatch refusal (`input.len != slot * out.len`) on both `TreeHasher::hash_many` and `throughput::hash_many` given valid slot geometry (`BatchGeometry`), successful `Prepared::as_batch`, and successful host sizing/turn/platform responses; mode-key derivation, forwarding of opaque `many::sme2_sized` to `turn_if`/`Sme2Turn::take`, empty/singleton fast paths, nonzero-backed empty-message `Batch` handling (`hash_many_nonzero_empty_batch_exact`), and conditional per-lane digest postconditions across opaque multi-message workers (`hash_many_block_run_checked`, `hash_many_multi_checked`, `each::hash_each_on`). Extracts `each::check_piece_indices` transparently, proving out-of-bounds piece-index refusal (`i >= hashers.len`) on `throughput::update_each` before forwarding validated inputs verbatim to opaque `each::update_turn_checked`. Extracts the 128-slot `each::finalize_each_windows` loop transparently, proving length-mismatch refusal, empty/singleton paths (with `Hasher::reset`), and full multi-window digest + reset tiling across arbitrary lengths (including partial trailing windows) conditionally on opaque `each::finalize_each_one_window`. Proves `TreeHasher::parent_cvs` refuses odd child counts, mismatched output lengths, odd first places, and non-consecutive places (under `first.place + children.len() ≤ u64::MAX`), returns empty cleanly on `children.is_empty()`, acquires `turn_if(children.len() >= 32)`, tiles valid layers through `bare_parent_cvs_on`, labels every slot with exact `parent_place` (incrementing the encoded 8-bit high field `(place >> 56) + 1`, where public `Cv::level()` returns `(place >> 56) - 1`, and halving the 56-bit index `(place & ((1 << 56) - 1)) >> 1`), and — under the place-arithmetic headroom and encoded-level bounds stated in `Signatures.lean` — establishes exact values, places, length (`children.len / 2`), and caller writeback (`out'[i] = some res'[i]`) on the returned `&mut [Cv]` slice via the concrete value-level `assume_init_cvs_mut` definition (which fails `.undef` on any uninitialized `none` slot). Proves `Compressor::{new, on_this_core}` initialize `Domain::from_mode` + `Platform::detect` and pin via `Platform::to_own_core`, and proves `NonZero<u64>::new` rejects zero and preserves nonzero values (`nonzero_u64_new_spec`).
* **Proof boundary:** Host-dependent theorems are conditional on the specified responses from an arbitrary, universally quantified, pure functional `CoreHost` (zero extraction axioms; not an execution-order or invocation-count trace) covering the address-dependent alignment query `bytes_align_offset` plus opaque runtime, SIMD, and previously-verified crate boundaries (`Platform::{detect, xof_many}`, `Sme2Turn::{take, platform, drop}`, `Domain::from_mode`, `Output::root_output_block`, `Hasher::{update, finalize, take_root_hash, reset}`, `TreeHasher::{turn_if, hash, hasher, hash_blocks, bare_parent_cvs_on}`, `hash_serial_on`, `hash_serial_blocks_on`, `many::{sme2_sized, hash_many_block_run_checked, hash_many_multi_checked}`, `each::{hash_each_on, update_turn_checked, finalize_each_one_window}`). `Platform::to_own_core` is extracted directly with zero `CoreHost` assumption for `Compressor::on_this_core`. The five remaining private `#[inline(always)]` view helpers (`blocks_as_bytes_raw`, `blocks_as_bytes_mut_raw`, `bytes_as_blocks_raw`, `nonnull_as_blocks_raw`, `assume_init_cvs_mut`) are fixed concrete value-level Lean definitions in `core_complete/Api/FunsExternal.lean` rather than host fields (modeling slice/array byte flattening and `Option`-based initialization, not raw memory addresses, hardware alignment, aliasing, or Rust pointer provenance). In particular, `many::sme2_sized`, `update_each`'s internal `StackVec` batcher (`update_turn_checked`), and multi-lane SIMD batch runners remain outside this suite's extracted body (whereas `hash_many_serial` and `hash_many_serial_from` are extracted transparently). `core_complete/Api/TypesExternal.lean` and `FunsExternal.lean` model `MaybeUninit<T>`, `NonZero<u64>` (checked both structurally and via `nonzero_u64_new_spec`), `NonNull<T>` (value-preserving inductive), `ChunksExactMut<T>`, `[[T; N]]::as_flattened`, `Iterator::all`, and `FnMut`/`Enumerate` helpers. `core_complete_check.py` enforces strict Lean-token lexical validation (rejecting CR/CRLF, Lean char literals, raw/interpolated strings, non-`«end»` French-quoted identifiers, numeral/projection-adjacent identifiers or commands, `#` commands, and indented or mid-line declaration/command keywords), scoped live-span binding reversible byte-for-byte back to raw `Types.lean` and `Funs.lean`, exact-preamble balanced `#check (@CoreVerify.<name> : ...)` signature inventory checking plus independent standalone elaboration (`SignaturesStandalone.lean` with `set_option autoImplicit false`, elaborating each signature proposition as a closed `Prop` before proving `@CoreVerify.<name>` inhabits it), and complete-line-anchored directional `dev → release` lowering equivalence comparing both raw retained lines and masked live code across all chunks.
* **Planted semantic fault controls ([core_complete_controls.py](core_complete_controls.py), [core_complete_witnesses.py](core_complete_witnesses.py)).** Thirty-five planted Rust faults directly covering all 28 roots plus `Platform::to_own_core` across `src/incremental.rs`, `src/lib.rs`, `src/block.rs`, `src/platform.rs`, `src/throughput.rs`, `src/many.rs`, and `src/each.rs` (including separate 16-, 32-, and 64-byte slice-macro evidence records across their three concrete theorems, `many::assert_slots` mismatch refusal, `update_each` out-of-bounds refusal, and 127/129-element `finalize_each_windows` tail coverage). Each control must translate cleanly, fail its exact canonical target Lean proof module (`XofAndHasher`, `BlockAndBatch`, or `TreeAndEach`) with schema-, column/range-, and `(line, col)` declaration-span-pinned structured `lean --json` proof-error diagnostics (attributing every severity-`error` record including secondary diagnostics before evidence matching, rejecting errors outside each case's affected declarations, unrelated elaboration/synthesis errors, and `rfl` mismatches whose `[pos, endPos]` range is not completely contained within a primary `Not a definitional equality` diagnostic in the same declaration), AND satisfy a concrete Lean 4 refutation witness (`CoreCompleteWitness.refutes`, compiled under `-DwarningAsError=true` with no axioms beyond `[propext, Classical.choice, Quot.sound]`) proving an explicit behavioral divergence under a host compatible with the exported theorem premises (with all six custom conditional witness-host contracts independently kernel-checked under `-DwarningAsError=true` by `CoreCompleteWitness.{xofCompat, sliceCompat, bareCompat, thresholdCompat, resetCompat, windowCompat}`).
* **Public API coverage gate ([check_public_coverage.py](check_public_coverage.py)).**
  * **Scope:** Maps all **85** public functions and methods plus all **4** concrete `Prepared::as_batch` trait impls (**89** callables) across the 10 contributing suites of `run.py --suite all`. By design, the inventory excludes crate-root `#[doc(hidden)] pub mod __private` (while still scanning impls inside `__private` on exported types/traits), validates the root `BUILD_VERSION` re-export, and does not enumerate standard-library trait impl methods (e.g. `From`/`PartialEq`/`Debug`), function-pointer constants/statics/struct fields, or tuple struct/enum variant constructors (while checking all reachable types in those positions for unnameable `crate_id == 0` types).
  * **Inputs:** (1) Live proof-suite metadata (`run.py --suite all`, driver `START_FROM`/`ROOTS`, `OPAQUE`/`block.CUTS`, `DEFINITIONS`, `CLAIMS`, compiled `MODULES`/`SIGNATURES`) checked zero-toolchain on every PR in CI `python_tools` (CPython and PyPy); (2) offline compiler-authoritative cross-checks under `--run-rustdoc` (run in CI `api_proofs` via `run.py --coverage` before temporary cleanup, so weekly `--controls` keeps `discard=True`): default (`dev`) `cargo rustdoc --output-format json --document-hidden-items`, compiler-expanded non-doc `dev` (`-Z unpretty=expanded`) fed to `rustdoc` JSON, compiler-expanded `release` (`-C panic=abort -Z unpretty=expanded`) fed to `rustdoc` JSON, generated `OUT_DIR/asm_includes.rs` verification (requiring solely `core::arch::global_asm!(include_str!(...))` lines), and masked expanded-source scans forbidding `dyn` in any `impl` header or `type ...;` declaration across EVERY target in `run.RUST_TARGETS` (`aarch64-apple-darwin` and `x86_64-unknown-linux-gnu`); and (3) pre-generated `dev`/`release` `proof.ndjson` exports supplied via `--proof-out` (produced by `run.py` after `leanchecker` + `leanchecker-paranoid` replay).
  * **Guarantees:** Under `--run-rustdoc`, enforces exact 1-to-1 public-key and defining-path equality between `PUBLIC_API_COVERAGE` and compiler-emitted `rustdoc` JSON across all checked targets and profiles (`dev`, `dev-expanded`, and `release`); checks all reachable public type positions (constants, statics, struct/union/enum fields, generic bounds/defaults, `where` clauses, function/method/trait signatures, GAT generic bounds, inherent/trait impl self types, foreign-type stdlib trait impls, trait arguments, and associated types) for unnameable `crate_id == 0` types; verifies `Prepared::as_batch` stays a required trait method (`has_body == false`) explicitly overridden on every concrete impl; confirms each entry is in an active `run.py --suite all` suite's `START_FROM`/`ROOTS`, not matched by `OPAQUE`/`block.CUTS` under Charon 0.1.341 pattern rules (including file-level impl container modules under `--run-rustdoc`), present in `DEFINITIONS`/`CLAIMS`, and referenced in compiled `MODULES`/`SIGNATURES` (rejecting `!`-interpolated strings, `dbg_trace`, and backtick quotations, with textual `unfold` checks acting as defense-in-depth alongside `--proof-out`'s structural check); and under `--proof-out` parses `lean4export` 3.1.0 NDJSON (validating `meta.exporter.name == "lean4export"` and `meta.format.version == "3.1.0"`) preserving exact declaration tags (`def` with `safety == "safe"` vs `opaque`/`axiom` and `thm`) and structured Lean name component tuples.
  * **Limitations:** Public-API extraction relies on the Rust compiler (`--run-rustdoc` in CI `api_proofs`) across the targets listed in `run.RUST_TARGETS` (`aarch64-apple-darwin` and `x86_64-unknown-linux-gnu`), not every tier-2 target triple (e.g. Windows, RISC-V, Cortex-M); zero-toolchain `python_tools` checks suite backing, Charon opacity, and Lean correspondence without re-implementing a Rust parser in Python; `--proof-out` consumes replay artifacts from `run.py` and does not itself run Charon, Aeneas, or Lean kernel replay; standard-library trait impl methods, function-pointer constants/statics/struct fields, and tuple struct/enum variant constructors are outside the callable inventory by design; and inventory set equality confirms every public callable is mapped to an active proof suite rather than certifying theorem strength beyond each suite's own claims and semantic controls.

## Owning batches, `std::io` adapters and streaming reads

[stdio_check.py](stdio_check.py) checks **44 statements** and requires **36 definitions**
from the wrappers, model and C2SP. It extracts `threads/src/{block,io,wrappers}.rs`
for `aarch64-apple-darwin` (1 MiB heap cap).

* [OwnedAndPacked.lean](stdio/OwnedAndPacked.lean) checks `OwnedBatch` slot rounding,
  multiplication overflow, zero initialization and the guard on `blocks_mut`.
  `Packed<N>` accepts only 16, 32 and 64 bytes and rounds storage up to 128-byte lines.
  These are arithmetic and layout claims in the vector model, not guarantees that a
  native allocation will succeed or fit the allocator's limits.
* [WrappersAndIo.lean](stdio/WrappersAndIo.lean) checks `OutputReader::read` up to
  `u64::MAX` (including EOF and the untouched buffer tail), `Hasher` writes and flushes,
  `fill` retries on `Interrupted`, and rejection of an oversized first read. For a finite
  [ReadModel](stdio/Contract.lean) trace, `stream_heap` and `copy_wide` feed the bytes
  to the hasher in order **before** propagating a read error.
* [Seek.lean](stdio/Seek.lean) checks all `std::io::Seek` requests. `Start`
  accepts the full `u64` range. `Current` adds the signed `i64` offset in
  mathematical integers, refusing a negative target and saturating a target
  above `u64::MAX` **at** `u64::MAX`. It checks the casts, checked and
  wrapping `i128` addition, clamp and conversion. `End` is always refused.
  Both refusals pass `InvalidInput` and the corresponding message to the
  error constructor and preserve the reader. The routing proofs for all
  three cases need no success assumption about core cursor calls. They
  check that the success reply reads the **updated** position.
* [Seek.finalized](stdio/SeekRead.lean) composes `Hasher::finalize_xof` with
  **any finite sequence** of these seeks and reads. Each read gets the
  contiguous C2SP slice at that cursor, clipped at EOF, and leaves the rest
  of the supplied buffer unchanged. The history includes reads after a
  refused seek. At `u64::MAX` a read returns zero; a backward seek can still
  read earlier bytes. `Seek.stream_prefix` derives agreement between output
  lengths directly from `Blake3.output`, not a second window oracle. The
  finite caller is a composition of the extracted methods, not a proof of
  all possible `std::io` clients.
* The public `Hasher::update_reader` proof covers both success and an I/O error.
  In either case, finalizing the resulting state gives the C2SP digest of the prior
  input followed by the bytes delivered. The wrapper returns the modeled error
  unchanged. On success, changes through the returned `&mut Self` write back to
  the caller. Separately, if the initial empty core update fails, the wrapper
  propagates that failure without requiring any reader contract. This does not
  prove which core states panic or model the reader's external side effects.
* For `?` on the error path, the generated call discards an extra writeback field
  that the pinned prelude's `from_residual` does not supply. A [reversible binding](stdio_check.py)
  restricted to this call uses [fromResidualBorrow](stdio/Api/FunsExternal.lean):
  it runs the original conversion and pairs its result with unit. No hasher is
  borrowed through an error.
* Reads may return any positive prefix that fits the supplied buffer. The theorem
  `capped_reader_model` exhibits a reader returning one byte at a time from a single
  chunk of arbitrary length, then an error. A trace fixes the positions of errors and
  retries in advance, not the size of each read. It assumes successful reads leave the
  unused tail alone and errors and EOF leave the buffer unchanged. It does not cover
  every `Read` implementation (for example, an error on every third call rather than
  at a particular byte offset). The 64 KiB heap cap on non-AArch64 targets is not checked here.
* The model assumes `StdioContract` for the core calls, including successful updates on
  unpoisoned states within the cumulative `2^64 - 1` byte limit. The optional length hint
  (`Option<u64>` passed directly to `update_reader`) guides heap buffer sizing (rounding
  hints of `>= 8,192` bytes up to page multiples capped at 1 MiB on AArch64) without
  altering the hashed byte stream. This suite does not prove the core implements the
  contract, cover infinite readers or allocation failures. The seek/read history
  additionally assumes `Seek.Sets`: the core setter changes the cursor but not the output
  stream. It does not strengthen the contract of the older read and update proofs.
* **Seek extraction boundary.** The pinned Aeneas cannot translate the
  `dyn Error` type in the `Into<Box<dyn Error + Send + Sync>>` dictionary
  for `io::Error::new`. Both arguments here are concrete (kind, `&str`).
  [seek_error.py](seek_error.py) checks those two uses in `seek`, drops only
  the type witness, unused opaque foreign conversion and associated metadata,
  and checks structural recovery of the original LLBC. It retains `charon.llbc`
  and `api.llbc`, and checks the Rust source bytes and profile. The opaque
  constructor returns a supplied error token; no proof of its allocation,
  internal representation or display. The adapter, `TryFrom<i128>` model,
  JSON reader and compiler chain are outside Lean's proof boundary.
* [stdio_controls.py](stdio_controls.py) plants 23 faults, including truncating
  the line count, omitting the write, skipping the initial empty update in
  release, swallowing a read error, rolling back bytes already delivered,
  changing signedness, moving on refusal and breaking the seek limit.

## Run on a fresh checkout

### One-command runner (recommended for users and CI)

Users and GitHub Actions CI (`Rust-to-C2SP Lean 4 API proofs`) run the
same script. It installs the pinned Rust nightly via rustup with the
standard libraries for every target in the suite list. That includes
`x86_64-unknown-linux-gnu` even on Arm hosts: both default x86 drivers
use it. The runner checks the archive hashes for Lean `4.36.0` and
Aeneas/Charon and keeps them, the prelude and a clean Cargo cache under
`~/.cache/blake3-servil-api-verify`.

```sh
python3 tools/verify/api/run.py --suite all              # all 14 suites (479 claims), dev + release
python3 tools/verify/api/run.py --suite all --arm-chunk  # also verify the release Arm64 kernels (CI, requires Z3)
python3 tools/verify/api/run.py --suite aarch64          # AArch64 entry suite (142 claims, incl. TreeHasher::hash)
python3 tools/verify/api/run.py --suite stdio            # owning batches and std::io adapters (44 claims)
python3 tools/verify/api/run.py --suite all --controls   # also run all 285 fault controls (weekly CI)
```

### Manual driver invocation (bring your own toolchain)

Supported host configurations: macOS (`otool`, `DYLD_LIBRARY_PATH`) and Linux (`ldd`, `LD_LIBRARY_PATH`), with CPython 3.11+, GNU `timeout` with `-k`, Rustup `nightly-2026-11-25` (rustc `739adecd4`, `rustc-dev`, `rust-src`, `llvm-tools`, plus the target's `rust-std`), Cargo cache populated for `tools/release/Cargo.lock`. No Cargo profile, flags, config or compiler overrides. If needed, use a separate populated `CARGO_HOME` with no config files and run in a directory with no parent Cargo config. Use Aeneas `nightly-2026.12.12-b89ab1e` and bundled Charon 0.1.341, including the built `backends/lean` and `.lake/packages` at its manifest revisions. Use the Lean 4.36.0 release (`611c117bf`) with `leanexport`, `leanchecker` and `leanchecker-paranoid`. These tools are isolated from the repository's other Lean pins. Do not update those pins.

```sh
export RUSTUP_TOOLCHAIN=nightly-2026-11-25
export AEB=/absolute/path/to/aeneas-release/backends/lean
export LEANBIN=/absolute/path/to/lean-4.36.0/bin
export PATH="$AEB/../..:$LEANBIN:$PATH"
mkdir -p "$HOME/tmp"
# AArch64 (142 statements, 72 fault controls):
python3 -I -B tools/verify/api/check.py "$HOME/tmp/check-aarch64"
python3 -I -B tools/verify/api/controls.py "$HOME/tmp/controls-aarch64"
# Incremental Hasher state machine, push/fill, Hash, and convenience::hash (16 statements, 6 fault controls):
python3 -I -B tools/verify/api/hasher_check.py "$HOME/tmp/check-hasher"
python3 -I -B tools/verify/api/hasher_controls.py "$HOME/tmp/controls-hasher"
# Pure-Rust x86-64 scalar compression core (2 statements, 6 fault controls):
python3 -I -B tools/verify/api/x86_scalar_check.py "$HOME/tmp/check-x86-scalar" x86_64-unknown-linux-gnu
python3 -I -B tools/verify/api/x86_scalar_controls.py "$HOME/tmp/controls-x86-scalar"
# Constant-time slice equality, C ABI descriptor, Domain/Mode, ContextKey::new, and parallel Merkle algebra (26 statements, 11 fault controls):
python3 -I -B tools/verify/api/extra_check.py "$HOME/tmp/check-extra"
python3 -I -B tools/verify/api/extra_controls.py "$HOME/tmp/controls-extra"
# Multi-threaded blake3-servil-multithreaded (threads/) lane-splitting, wire rings, park/wake, OutputReader, and fold_multi_cvs Merkle piece fold (26 statements, 12 fault controls):
python3 -I -B tools/verify/api/threads_check.py "$HOME/tmp/check-threads"
python3 -I -B tools/verify/api/threads_controls.py "$HOME/tmp/controls-threads"
# Public Hasher / HasherCore streaming lifecycle (25 statements, 11 fault controls):
python3 -I -B tools/verify/api/inc_check.py "$HOME/tmp/check-inc"
python3 -I -B tools/verify/api/inc_controls.py "$HOME/tmp/controls-inc"
# Public TreeHasher, last_max, left_len, and convenience::hash_xof (29 statements, 17 fault controls):
python3 -I -B tools/verify/api/tree_check.py "$HOME/tmp/check-tree"
python3 -I -B tools/verify/api/tree_controls.py "$HOME/tmp/controls-tree"
# Zero-axiom Batch/Prepared slot layout (#458), many::assert_slots (#419), SME2 batch-sizing, and u32 counter-wrap soundness guards (32 statements, 19 fault controls):
python3 -I -B tools/verify/api/batch_check.py "$HOME/tmp/check-batch"
python3 -I -B tools/verify/api/batch_controls.py "$HOME/tmp/controls-batch"
# Counter-range segmentation, AArch64 sequential ladder, and Compressor::compress_counter_range (7 statements, 13 fault controls):
python3 -I -B tools/verify/api/range_check.py "$HOME/tmp/check-range"
python3 -I -B tools/verify/api/range_controls.py "$HOME/tmp/controls-range"
# Parallel Merkle paths, MerklePaths, Compressor batch/Merkle APIs, Platform::to_own_core, and TreeHasher::{parent_cv, last_parent_cv} (20 statements, 21 fault controls):
python3 -I -B tools/verify/api/merkle_check.py "$HOME/tmp/check-merkle"
python3 -I -B tools/verify/api/merkle_controls.py "$HOME/tmp/controls-merkle"
# Pure-Rust Hash/ContextKey conversions, subtree_len, Blocks, and Batch (14 statements, 16 fault controls):
python3 -I -B tools/verify/api/hex_check.py "$HOME/tmp/check-hex"
python3 -I -B tools/verify/api/hex_controls.py "$HOME/tmp/controls-hex"
# Output/CvStack, le_bytes bijection, single-block Compressor, TreeHasher::hash_blocks, hash_blocks, and hash_many_keyed_one (26 statements, 25 fault controls):
python3 -I -B tools/verify/api/output_check.py "$HOME/tmp/check-output"
python3 -I -B tools/verify/api/output_controls.py "$HOME/tmp/controls-output"
# Complete blake3-servil-core remaining public API (70 statements, 37 fault controls):
python3 -I -B tools/verify/api/core_complete_check.py "$HOME/tmp/check-core-complete"
python3 -I -B tools/verify/api/core_complete_controls.py "$HOME/tmp/controls-core-complete"
# OwnedBatch, Packed<N>, std::io, streaming copy and seek (44 statements, 23 fault controls):
python3 -I -B tools/verify/api/stdio_check.py "$HOME/tmp/check-stdio"
python3 -I -B tools/verify/api/stdio_controls.py "$HOME/tmp/controls-stdio"
```

Each command requires a new output directory outside the checkout. The driver builds two clean copies offline using the release lock. It checks development (overflow and UB checks on) and release (off) **independently**. Rust contract checks are off in both. Each proof uses the actual operators it gets. The driver then checks the arithmetic lowering differences without depending on local variable names. The `stdio` driver records its two certificates, claim counts and arithmetic differences in `summary.json`. For drivers using the policy format below, `passed.json` is written only after both successes. It records the target, both proof digests, theorem/definition inventories and external correctness hypotheses by claim. These labels are a review aid, not a derivation of assumptions. Read the precise statements for input conditions. The driver does not run the native proofs. Each profile has a `checked.json` with source, compiler and proof fingerprints, `raw/` for LLBC and the original translation, `gen/` for Lean inputs, logs and a `proof.ndjson` kernel export. No template is compiled as axioms.

Every suite requires **both** kernel checkers to accept the same bytes and
records both tool digests. For the two full entry suites, the [term
audit](certificate.py) checks 31 proof paths and, separately, 37 execution
paths. Arm adds 47 proof paths and 15 execution paths for the startup
sequence and checked chunk programs. x86-64 adds 77 and 32 for the
same startup sequence and the single-chunk caller, including the filter closure and both lower calls.
Both proof graphs must reach the checked rows through the chunk contracts.
The execution paths must reach translated
definitions without following theorem bodies or calling the specification
or witness machines. The one exception is by name: Arm's startup monitor
ends by converting each result byte with `Walk.byte`, whose own body is
searched under the same rule. In particular a repeated `TreeHasher::hash` cannot
reach context setup. This guards against drift; it does not establish the
soundness of extraction.

The [entry controls](entry_faults.py) alter the context tag, prepared mode,
scratch key, material flags and plain hash on both architectures. They also
change Arm's prefetch and turn threshold and x86's worker and tree flags.
Reversing Arm's size guard must put an atomic load opposite the expected
unheld turn in the same failed goal. The startup faults weaken the acquire check, claim CAS (`AcqRel` → `Relaxed`),
or release publication, confuse the whole word with the low byte, ignore
`ConcurrentInit` on a second caller, move `run()` before the claim, or lose a
high bit during publication. Moving `run()` before the claim must put the two
different call orders in the same failed equation. The high-bit fault affects
only the release build. Each fault requires the changed and expected operands;
repeating the first key word must fail all three non-plain cases. The
three-chunk x86 level control requires the explicit disagreement between
counting trailing zeros of 3 and refusing that subtree. The parallel-tree
control checks that same disagreement on a symbolic chunk count whose
power-of-two test returned false. The inverted FIFO predicate must fail
both the empty and nonempty equations.

The controls change only disposable copies. All suites use [one diagnostic check](control_result.py):
Lean must exit with code 1 and report a recognized proof error in the expected module.
Every positioned error must match that module and a known proof diagnostic or
a secondary message: unused `simp` arguments, an unused termination hint,
or `simp` making no progress. None of those counts as a proof failure.
An unlocated error or a recognized resource
failure invalidates the run even alongside a failed goal.
This is a check of the diagnostic, not a proof of the reason a tactic failed. The runner
keeps at most `--jobs` controls in flight. It removes completed temporary workspaces
before scheduling more, but keeps results requested with `--out-dir`.

A split off by one must stop the proof after successful translation. Removing the short-length assertion in release only must leave the development proof green and stop the release proof. The walk checks must also catch a counter advanced in bytes instead of chunks, stopping at three children, reversing the pair, losing the whole-tree guard and dropping the right length from `ahead`. The one-block controls cover the root bit, counter, length shift, byte order, padding and width. The stored-root controls change the level encoding, maximum right length, child order and total-length check. The adapter checks change NEON's degree, omit the root flag from its parent and drop the chunk's domain flags. A timeout or unrelated compilation error is not success.

The [x86-64 chunk controls](x86_controls.py) invert the filter, count the
last block twice, use 0 for a full block or 64 for a partial one, drop
whole blocks before padding, pad the wrong slice, substitute the IV, or
lose flags or the size check only in release. Each must give its entire
failed equation. Dropping the prefix must include the case with **both**
a nonempty prefix and a nonempty remainder.

The AArch64 chunk and routing controls substitute the tail pointer for the
prefix, force a single block, change padding, final length, start/end flags,
kernel variant, cutoff, counter, child order, pinning or the 16 KiB turn
threshold, or remove a length guard. Each must leave the disputed values
in the same failed Lean goal. The guard and threshold faults change only
the release profile.

## Check locally without running a producer's build

With your own verified copy of [certificate.py](certificate.py), Lean tools and an independently approved `passed.json` for these **reviewed** exports:

```sh
python3 -I -B tools/verify/api/certificate.py /path/to/dev/proof.ndjson "$MY_POLICY" dev
python3 -I -B tools/verify/api/certificate.py /path/to/release/proof.ndjson "$MY_POLICY" release
```

The reader checks the exact export digest, names, axiom inventory and terms, not an attached claim about its origin. Don't get the script or acceptance policy solely from the bundle being checked. To establish correspondence to source, inspect the statement and rerun `check.py` on that source. A certificate passing for one target is not evidence for other targets, or for code inlined or linked into a particular application.

## Relying-on boundary and maintenance

This verification relies on the specification, Rust/MIR extraction, Charon, Aeneas and its standard library models, and the Lean kernel. Only `propext`, `Classical.choice` and `Quot.sound` are admitted as axioms. The extra [prelude](Api/FunsExternal.lean) supplies `TryFrom<u64> for usize` through Aeneas's own checked conversion, a failing (unreachable) formatter and inclusive-range membership (used only for a fresh `usize` range). For the AArch64 dispatcher the prelude also supplies `FnMutWithRow`, modeling Aeneas’s result, closure state and mutable slice writeback as [described above](#aarch64-packed-dispatch). The split and generic walk do not use the one-block or packed-worker slots above. Assertion failure is modeled; text and unwinding are not. UB checks are not a proof of absence of UB.

For each covered change, a core maintainer should regenerate and record the two profiles on the exact revision, check the assumption list, rerun the controls and measure repair time separately from execution time. Missing or stale evidence leaves coverage open. This command neither posts a status nor modifies a release gate.
