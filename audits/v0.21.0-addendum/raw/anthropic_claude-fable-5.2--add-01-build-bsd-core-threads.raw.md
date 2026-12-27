# Delta audit: `add-01-build-bsd-core-threads` (`db6038ea` → `b3f068b8`)

**Verdict: no confirmed Critical or High defect in this partition.** I found no memory-safety, counter, domain-flag or key-handling error in the code visible in this diff. There are two Medium findings (one assurance regression, one unexecuted-target claim) and five Low findings.

This is a static review of the diff only; nothing was built or run. Line numbers are post-image, computed from hunk headers.

## Findings

### F1 — Medium — x86 chunk proof dropped from the verify gate while x86 chunk compression is rerouted
- **Location:** `.github/workflows/ci.yml:873`, with `src/platform.rs:719-727` and `ci.yml:238`.
- **Quote:** `- … run.py --suite all --jobs 1 --arm-chunk --x86-chunk --guarantee …` becomes `+ … --arm-chunk --guarantee …`.
- **Related change:** `compress_blocks` now does `if matches!(self, Platform::AVX512) && wide_avx512() { … compress_x86_zen5_scalar_run(cv, whole, None, counter, flags, flags_start) }; return;`. This is new compiler-generated code, not the proved assembly.
- **Contradicting comment:** the new job says the BSDs "run the same Z3-proved x86-64 assembly as Linux".
- **Trigger:** every CI run after this commit; the x86 chunk obligation no longer executes, and wide-AVX-512 CPUs take an unproved path for every chunk's blocks.
- **Caveat:** the flag may have moved to a job outside this partition; I cannot see that.
- **Fix:** restore `--x86-chunk`, or extend the proof to the new path and correct the comment.

### F2 — Medium — BSD targets accepted by the build but never linked or executed
- **Location:** `build/target.rs:76-77`, `ci.yml:258-282`.
- **Quote:** `// Tier 2 BSDs: natively CI-tested in virtual machines` above `("x86_64" | "aarch64", "freebsd" | "openbsd" | "netbsd", "64") => bsd_env`.
- **What CI actually does:** only FreeBSD x86-64 runs tests. For the rest the workflow says "Their suites are not run here": AArch64 FreeBSD/OpenBSD/NetBSD and x86-64 OpenBSD get `build -Zbuild-std=core … --lib` of the core only, and NetBSD x86-64 gets `check`/`build --lib`.
- **Trigger:** a user builds for OpenBSD or any AArch64 BSD; `validate_target` accepts it.
- **Hazard (not confirmed):** an rlib build cannot catch link or runtime faults. OpenBSD in particular enforces execute-only text and mandatory IBT/BTI. Whether the "kernels the Linux targets assemble" keep their tables out of `.text` and carry landing pads is not visible here.
- **Fix:** run at least one OpenBSD and one AArch64 BSD suite in a VM, or accept only FreeBSD x86-64 until then; correct the comment.

### F3 — Low — RISC-V vector-control check covers only the hwprobe path
- **Location:** `src/platform.rs:1397-1434`; fallback at `:1436`.
- **Quote:** `// Fallback for pre-6.4 Linux kernels lacking riscv_hwprobe: check AT_HWCAP 'V' bit.`
- **Trigger:** Linux ≥ 6.5 with `abi.riscv_v_default_allow=0` (or vector set OFF for the process) and `riscv_hwprobe` denied, for example by a seccomp filter returning an errno. Assuming a failed hwprobe reaches the fallback, AT_HWCAP still reports `V` and the `csrr vlenb` SIGILL the comment describes remains.
- **Side effect:** initialization now issues `prctl`. Under a kill-on-unknown-syscall filter this is a new way to die; under an errno filter RVV is silently disabled, which is safe.
- **Fix:** apply the same `PR_RISCV_V_GET_CONTROL` check before trusting the HWCAP result.
- The constants are correct (167, 70, mask 0x3, OFF = 1, `-EINVAL` tolerated).

### F4 — Low — `hash_pow2_chunks_zen5` is a safe function with unchecked unsafe preconditions
- **Location:** `src/many.rs:535-706`.
- **Quote:** `debug_assert!(matches!(_platform, Platform::AVX512) && matches!(chunks, 2 | 4 | 8));` and `// … caller verified Platform::AVX512 and input.len() == outputs.len() * len`.
- **Trigger:** any caller with `input.len() < outputs.len() * len`, or a non-AVX-512 platform in release. The result is an out-of-bounds read through `in_ptr.add(...)` or an illegal instruction.
- **Regression aspect:** these sizes previously went through `hash_across`, which takes slices; the new path has no release-mode check of its own. The current caller looks consistent, so this is hardening.
- **Fix:** add `assert!(input.len() >= outputs.len() * len)`, or make it `unsafe fn`.

### F5 — Low — AArch64 3–15 one-block shortcut ignores `platform` and always returns `false`
- **Location:** `src/many.rs:957-961` and `:1084-1087`.
- **Quote:** `if (3..=15).contains(&outputs.len()) { crate::ffi_packed::hash_one_block_x4_aarch64(messages, BLOCK_LEN, key, flags, outputs); return false; }`.
- **Trigger:** any caller that forces a platform at these counts. The function's doc says `self_test` uses the return value "so a declined SME2 call downgrades publication to verified NEON".
- **Consequence:** such a caller can no longer exercise an SME2 kernel at 3–15 blocks. What `false` means to `self_test` is not visible in this partition.
- **Also:** with `ONE_BLOCK_PAD_MIN = 16`, the `outputs.len() % 16 >= ONE_BLOCK_PAD_MIN` arm in `hash_run` can never be true.
- **Fix:** confirm `self_test` does not rely on these counts and that the new x4 kernel is itself self-tested; remove the dead arm.

### F6 — Low — New Zen 5 batch test can pass vacuously
- **Location:** `src/many.rs:2129-2134`.
- **Quote:** `for i in 0..done { … assert_eq!(out[i], expected, …) }`.
- **Trigger:** a regression that makes the function return `done == 0`, or write garbage into `out[done..count]`; the test still passes.
- **Fix:** assert the expected `done` per `(chunks, count)` and that `out[done..count]` keeps its `0xAA` fill.

### F7 — Low — CI hygiene in the new jobs
- **Location:** `ci.yml:267` and `ci.yml:249-256`.
- **Quote:** `runs-on: ubuntu-latest` (every other job shown pins `ubuntu-24.04`).
- **Trigger:** a runner image change silently alters the cross-build job.
- **Also:** `actions/checkout` runs with default credential persistence before the workspace is handed to the third-party `vmactions/freebsd-vm` action, whose VM image is not covered by the tree pin.
- **Fix:** pin the runner; set `persist-credentials: false` on that checkout.

## Checked and found correct

- **Zen 5 scalar block** (`platform.rs:576+`): permutation vector equals the BLAKE3 message permutation; G indices and rotations (16/12/8/7) are right; 7 rounds; the two buffers alternate so no round reads the slot it writes; state layout and feed-forward are right; start/end flags are applied correctly in `compress_x86_zen5_scalar_run`.
- **Zen 5 batch** (`many.rs:535-706`): for 2, 4 and 8 chunks, every tier's input offsets, lane counts, parent level count and `PARENT`/`ROOT` placement are correct. The largest fill is exactly 128 CVs in `cvs_a` and 64 in `cvs_b`; nothing uninitialized is read. The remainder hand-off to `hash_across` is consistent.
- **Framed-prefix path** (`incremental.rs:633-641`, `714-786`): the guard guarantees at least 16 chunks, so all slices are in bounds. The power-of-two computation, counter 0, chunk flags and parent reduction (32→2 or 16→2) are correct. The single-CV versus two-halves choice matches BLAKE3 tree shape.
- **BSD libc surface** (`os.rs`): `pollfd` layout, `POLLOUT = 0x0004` and `nfds_t = unsigned int` are correct for FreeBSD, OpenBSD and NetBSD.
- **Pins** (`.bolt/pins.lock`): I decoded all five unchanged pins (cache, checkout, deploy-pages, download-artifact, upload-artifact) from the new `b3:` Crockford base32 form; each equals its old hex tree hash. `docs.yml` matches the new upload-pages-artifact SHA.
- **Smaller changes:** `block.rs` provenance fix, `pair.rs` `wrapping_add`, `hash_many_keyed_one` turn handling, `io.rs` rounding, `run_job` zero-piece and saturating fixes, `Plan::near`, the fork guards in `sources`, and the `NONE` slot asserts in `pipeline.rs` are all sound as written.

## Not verifiable from this partition

These symbols are used but not defined in the diff:
- `sme2::compress_subtree_flat_with_first_to_cv` / `_to_parent`
- `ffi_packed::hash_one_block_x4_aarch64`, `ffi_packed::entries_neon`
- `avx512_32::hash32_raw` / `hash16_raw`
- `blake3_servil_sme2_packed64`
- `Stage::take_with`, `advance_chunks`, `FORKED`, `tree_for_worker`

Three assumptions deserve a check in the partitions that define them:
1. `HasherCore::count()` includes bytes buffered in the chunk state. If it counts only whole chunks, the framed-prefix guard is too weak.
2. `CvStack` merges lazily and tolerates two unmerged sibling CVs after a raw `push`, both on finalize and on later updates.
3. `hash16_raw` with table `0` means "no per-lane counter increment". It has no `IncrementCounter` argument, unlike `hash32_raw`; if table 0 means lanes 0..15, every parent reduced through `reduce_p16_raw` is wrong.

Other items I could not confirm:
- Whether the x4 kernel reads in bounds for 3 messages and zero-masks slot bytes past `last_len`.
- Whether the `fmt` match in `build/target.rs` has an ELF arm for the BSD OS names.
- Whether any workflow still references the old `servil-software-factory/.github` SHA `f952a7a5…`.