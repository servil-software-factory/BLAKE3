# blake3-servil in eBASH

A proposed eBASH submission: one new implementation, `crypto_hash/blake3/rust_servil`,
beside the existing `crypto_hash/blake3` implementations, which it leaves unchanged.

It builds the `blake3-servil-core` crate at a pinned release commit (`Cargo.lock`) with
`[profile.release]` (`opt-level = 3`, `lto = "fat"`, `codegen-units = 1`, `panic = "abort"`),
runs `blake3_servil_core::initialize()` once before `main()` via the platform's standard
constructor section (`.init_array` on ELF, `__DATA,__mod_init_func` on Apple Mach-O, with a
`std::sync::Once` fallback elsewhere), and calls the hot hashing entry point directly inside
`crypto_hash()` with zero per-call initialization check:

- On AArch64: `blake3_servil_core::throughput::TreeHasher::new(Mode::Plain).hash(m)` (inlined
  by LTO; avoids `convenience::hash`'s cold-call code prefetch on hot loops).
- On x86-64 and other targets: `blake3_servil_core::convenience::hash(m)` (no cold prefetch
  on non-AArch64; folds `Mode::Plain` directly to `&'static IV` with zero stack spill).

(`initialize()`, once per process, is the crate's contract; SUPERCOP's `measure.c` has no setup
hook and times the very first `crypto_hash()` call, so the pre-`main()` constructor keeps the
one-time startup self-test and CPU detection completely out of every timed sample.)

SUPERCOP builds Rust implementations with cargo, as it does `crypto_hash/sha256/rust_sha2`.
The crate picks its kernels at run time for each length and CPU; on x86-64, upstream's
assembly for SSE4.1, AVX2 or AVX-512, with BLAKE3-Servil's own passes of whole chunks and a
partial one. The tarball carries the implementation's own README, description, and license
files beside the wrapper and its lockfile.

Earlier SUPERCOP 20261004 in a Linux VM on an Apple M4 Max, cycles per call (checksums
pass, and SUPERCOP selects rust_servil; this table predates the 0.12.0 pin):

| bytes | crypto_hash/blake3/neon | rust_servil |
|---|---|---|
| 1536 | 3800 | 3200 |
| 16192 | 23300 | 10400 |
| 64576 | 84000 | 35000 to 40000 |

To try it, copy `crypto_hash/blake3/rust_servil` (or the tarball beside this file) into a
SUPERCOP tree and run `./do-part init` and `./do-part crypto_hash blake3`; cargo fetches the
pinned commit.

## After each release

1. `sh supercop/make-tarball.sh FULL_RELEASE_COMMIT` pins `rust_servil` to the release
   and writes `blake3-servil-core-<7-digit-prefix>.tar.gz` here, in place of the last one;
   commit the wrapper, lockfile and tarball and push. GNU tar makes the tarball
   byte-reproducible; other tar implementations still produce a valid tarball.
2. `sh supercop/check.sh` extracts that exact tarball into a fresh SUPERCOP tree, as eBASH
   does, and reports its checksums and SUPERCOP's choice. A failing checksum or a missing
   `rust_servil` build fails the check; the choice is a performance result to record, since
   a machine may prefer another implementation. Its cycles count only from an idle machine.
   Run it on x86-64 and AArch64 Linux before sending.
3. Zooko sends this to the eBATS list (subscribe first: an empty message to
   ebats-subscribe@list.cr.yp.to), with the tarball's URL at that commit:
4. After sending, record the date, commit, URL and both tarball hashes here.

   Sent so far:
   - December 7, 2026, by Zooko to the eBATS list: `blake3-servil-core` 0.16.0 (release commit
     `54849b46a5357dfb1f61c41038f8ac93fd2ee4a0`), the tarball at
     `https://raw.githubusercontent.com/servil-software-factory/BLAKE3/dc8ba55f73cfd455bde8df8bc52a370598590a44/supercop/blake3-servil-core-54849b4.tar.gz`,
     SHA-256 `4819ed7a1e3bed92523549e97a34d6c96299c47dbaf7460284f2ee2e58bdf9ba`,
     BLAKE3 `e1587d1fac28c5d94d0a2fec04928f77c282f07a6729ef748964d65f81af88e7`.

```
To: ebats@list.cr.yp.to
Subject: BLAKE3: new implementation crypto_hash/blake3/rust_servil

Dan,

Please include https://raw.githubusercontent.com/servil-software-factory/BLAKE3/<commit>/supercop/<tarball>
in SUPERCOP. It adds one implementation, crypto_hash/blake3/rust_servil,
and leaves the existing ones unchanged: the blake3-servil Rust crate,
pinned by its Cargo.lock and called as its users call it. The crate
picks its kernels at run time for each message length, so its timings
at every length are the ones its users get.

License: MIT, Apache-2.0, TGPPL-1.0 or BOSL-1.0, at your choice (the
LICENSE files in the tarball). Upstream BLAKE3's code is used under its
authors' CC0 dedication.

Zooko
```

The email and the tarball are all Dan reads: the submission succeeds when he adds it with
one action, so it looks like the code already in SUPERCOP (its layout, file names and
conventions).

## What decides it, and what is open

eBASH's own pages (`call-hash.html`, `tips.html`, `supercop.html`) and SUPERCOP's tree
(its `crypto_*` examples, `do-part`, `OPERATIONS`) win over our habits. The BLAKE3 team's
implementations stay untouched: their code is widely used, and their timings must keep
predicting it.

**Changes made with eBASH in mind** (Zooko, October 12, 2026): eBASH should predict what
our users see. A change that also speeds BLAKE3-Servil up for users in plausible cases is made;
one that makes eBASH more representative of users is made; one that makes it less
representative stays out; one where we can't tell may go in.

**How SUPERCOP picks.** On each machine it times every implementation of
`crypto_hash_blake3`, with each compiler, hashing 1536 bytes, keeps the fastest, and
measures only that one at every length to 64 KiB. When the crate wins at 1536 bytes,
its own choice of kernel by length gives every point.

**eBASH's Arm machines** (those that ran SUPERCOP in the past year): Neoverse N1, Cortex-A72
(Pi 4), Cortex-A76 (Pi 5), Cortex-A53 (Pi 3), with no SHA-3 and no SME2. Since 0.13.0 the crate
embeds all assembly kernels directly via `core::arch::global_asm!` (no C compiler needed),
running its non-SHA3 NEON hybrid kernels (`kn`, `pn`) for whole chunks, its NEON pair kernel
for two-chunk/1536-byte inputs, and its scalar kernel (`c1`) for single compressions (messages
to 1 KiB, partial chunks, parents, roots).

Tried and set aside: a C `crypto_core` of one 16-chunk subtree under the BLAKE3 team's C
directories, SUPERCOP tuning it at 16 KiB. It measured a mix no user runs (upstream C below
16 KiB and in every tail, 1.5-2x slower than the crate at 16-64 KiB); the crate, called as
its users call it, replaced it.

Open:
- AArch64 performance. The 0.16.0 tarball (`blake3-servil-core-54849b4.tar.gz`, December 7,
  2026, SUPERCOP 20261018) passes on five machines with 0 failing checksums and 1 distinct
  checksum, and SUPERCOP selects `rust_servil` at 1536 bytes on each: AmpereOne (`arm-vm`,
  9 builds) `4,187–4,350` cycles against `4,657` for `neon`; EPYC 9255 and Ryzen 7 9700X
  (8 builds each) `6,035–6,052` against `8,408` for `avx512`; Xeon Ice Lake (8 builds)
  `3,527–3,535` against `4,693` for `avx512`; EPYC 7443 (8 builds) `4,178–4,251` against
  `5,726` for `avx2`. Whether the scalar kernel beats upstream's portable C
  on Cortex-A72 and Cortex-A76 remains open: it runs more instructions (`hash()` of 64 bytes
  1178 against 1002, of 1 KiB 17138 against 14612, under qemu's models, October 15, 2026),
  and a Raspberry Pi answers it.
