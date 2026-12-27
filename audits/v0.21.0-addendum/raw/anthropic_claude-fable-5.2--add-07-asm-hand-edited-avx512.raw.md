**No confirmed defects in this delta partition.**

This verdict comes from reading the diff only; nothing was assembled or run. The delta replaces the fully unrolled 7-round bodies in the 16-way and 8-way paths of `blake3_servil_hash_many_avx512` and `blake3_servil_xof_many_avx512` with a 7-iteration loop that permutes the message registers between rounds. I found it functionally equivalent to the base.

## What I checked

- **Message permutation.** The 18-move rotation in all four loops implements `new m[i] = old m[PERM[i]]` for `[2,6,3,10,7,0,4,13,1,11,12,5,9,14,15,8]`. It decomposes into two 8-cycles (16←18←19←26←28←25←27←21←16 and 17←22←20←23←29←30←31←24←17), each closed through the stack slot. I spot-checked it against the removed round 2 and round 3 operand order (`zmm18,19,23,20 / 22,26,16,29 / …` and `zmm19,26,29,23 / …`) and it matches.
- **Round count.** `mov ebx|eax, 7` … `dec` / `jz 7f` … `jmp 6b` gives 7 rounds and 6 permutations, with no permutation after the last round.
- **Loop body.** Each loop body is the round-1 schedule: columns use 16,18,20,22 then 17,19,21,23; diagonals use 24,26,28,30 then 25,27,29,31; rotations are 16/12/8/7. I verified the three bodies shown in full or near-full (`hash_many` 8-way, `xof_many` 16-way, `xof_many` 8-way).
- **Flags hazard.** The base relied on flags from the top-of-loop `cmp rdx, [rsp+0x80]` surviving to `jne 9b` / `jne 2b`. `dec ebx` now clobbers them, and the delta correctly re-issues the compare before both branches (`c/blake3_avx512_x86-64_unix.S:383` and the 8-way equivalent). `xof_many` has no such dependency because `cmp r10,0x10` immediately precedes `jae 3b`.
- **Counter registers.** In `hash_many`, `ebx` is dead after `cmove eax, ebx`, is reloaded from `[rbp+0x50]` after the loop, and `rbx` is callee-saved and pushed. In `xof_many`, `eax` is unused on the multi-block path and does not alias `edx` or `r8d`, which are re-broadcast each iteration.
- **Stack frame.** `hash_many` now does `sub rsp, 256` (`:41`) and spills to `[rsp+0xC0..0x100)`. That is clear of the counters at `[rsp..0x80)`, the block length at `+0x80` and the flags at `+0x88`, and stays at or below `rbp`. `xof_many` does `sub rsp,0x100` and spills to `[rsp+0x80..0xC0)`, clear of its counters. `rsp` is 64-aligned, so the aligned `vmovdqa32` accesses are valid. The slot is always written before it is read.
- **Local labels.** The new `6:` / `7:` labels do not sit between any existing `2b/3b/9b/2f/3f/9f` reference and its target.
- **Re-emitted regions.** The diff shows the 4/2/1-way tails, `compress_in_place`, `compress_xof`, the transposes and the counter updates as remove-and-add. I compared them and found no textual change.
- **Constant time.** The loop trip count is a public constant; no secret-dependent branch or address was introduced.

## Observations that are not defects

- **Message words now touch the stack and are not wiped.** `c/blake3_avx512_x86-64_unix.S:354,363` (`vmovdqa32 zmmword ptr [rsp+0xC0], zmm16/zmm17`) and the `[rsp+0x80]` equivalents in `xof_many` leave one transposed message word (up to 64 bytes) in the dead frame on return. The base kept only counters, length and flags there. This matters only if the input is secret, such as derive-key material. I do not rate it a regression because the base already leaves message words in `zmm24–31`, which `vzeroupper` does not clear. If the project has a zeroization policy, overwrite the slot before the epilogue.
- **Performance.** Each permutation adds two store/reload round trips and 16 register moves per round. This has no correctness impact, but the benchmarks should be re-run to confirm the size reduction is worth it.

## What I could not verify from the diff

- The round-1 lines of the `hash_many` 16-way body (about new lines 243–348) and a few lines of the `xof_many` 8-way body are unchanged context the diff does not print. I assumed they match upstream.
- The `xof_many` 4/2/1-way tail is past the end of the diff. I assumed it does not read `[rsp+0x80..0xC0)` expecting earlier contents; the base's 0x90 frame makes that unlikely.

## Recommended gate before release

Run the full test-vector suite against this file on AVX-512 hardware or under Intel SDE. Input counts should cover the 16-way and 8-way paths (for example 8, 15, 16, 17, 24, 31, 32), with multi-block chunks and a counter that crosses the 32-bit carry. A CI runner without AVX-512 will never execute this code.