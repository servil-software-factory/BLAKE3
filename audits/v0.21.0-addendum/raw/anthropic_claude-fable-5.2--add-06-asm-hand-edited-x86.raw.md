# Delta audit: `add-06-asm-hand-edited-x86` (`db6038ea…` → `b3f068b8…`)

**Verdict:** one defect is confirmed from the diff text, and one release-blocking question cannot be closed from the diff alone; both are in `c/blake3_avx512_32.S`. The AVX2 and SSE4.1 changes have no confirmed defects.

I reviewed only the diff as supplied. Line numbers are new-file lines derived from the hunk headers, and code outside the hunks (notably the prologues of the AVX-512 functions) was not visible.

## Finding 1 — High (if reachable): `p16` counter stride drops the carry into the high counter word

**Location:** `c/blake3_avx512_32.S:932-944` (`blake3_servil_avx512_p16`)

```
vpbroadcastd zmm13, r9d
mov rcx, r9
shr rcx, 32
vpbroadcastd zmm14, ecx
...
vpaddd zmm13, zmm13, ZMMWORD PTR [rax]
.Lctr16_done:
```

The per-lane offset is added to the low counter word only; `zmm14` (the high word) is never adjusted. The same delta does this correctly in `p32` at lines 65-69 with `vpcmpud k1, zmm2, zmm0, 1` followed by a masked `vpaddd zmm5 {k1}`.

**Trigger:** `rbx[33:32] != 0` and the low 32 bits of the counter in `r9` are within 1, 3 or 7 of `0xFFFFFFFF` (for modes 1, 2, 3). Example: counter `0x00000000_FFFFFFFF`, mode 1. Odd lanes compress with t = `0x00000000_00000000` instead of `0x00000001_00000000`.

**Impact:** silently wrong output at the 2^32 boundary. The affected lanes reproduce the output for a counter 2^32 lower, so the result is a repeated block rather than obvious garbage.

**Fix:** mirror the `p32` sequence. Compute the sum into a scratch register, `vpcmpud k1, sum, zmm13, 1`, add 1 to `zmm14` under `k1`, then move the sum into `zmm13`. Confirm the scratch zmm and `k1` are dead at that point. Add a known-answer test that straddles 2^32 for each mode.

## Finding 2 — Unresolved, release-blocking: new control dependence on `rbx[34:32]` with no definition in the delta

**Locations:** `c/blake3_avx512_32.S:57-62`, `:71-73` (`p32`) and `:936-943` (`p16`)

```
mov rax, rbx        /  mov r10, rbx      /  mov rcx, rbx
shr rax, 32            shr r10, 34          shr rcx, 32
and eax, 3             and r10d, 1          and ecx, 3
```

The delta makes these bits select the counter-index table (and, in `p32`, the prefetch distance). It adds no write to `rbx`. What happens depends on how `rbx` is loaded in the unseen prologues:

- **32-bit load (upper half zero):** the new paths are unreachable and Finding 1 is latent dead code.
- **64-bit copy of a narrower C argument (`uint8_t`, `bool`, `uint32_t`):** bits 32-34 are undefined under the SysV ABI. The counter table then varies with caller codegen, giving wrong chunk counters and wrong digests.
- **Counter, length or pointer:** the mode is keyed off unrelated data. For example, if `rbx` is the counter, any counter ≥ 2^32 switches `p32` to the `0,1,0,1…` table.
- **Not loaded at all in `p16`:** `rbx` is callee-saved and not an argument register, so the function would read the caller's value.

**Fix / to close:** show the instruction that defines `rbx` in each function and confirm it carries a deliberately constructed mode word. Otherwise pass the mode explicitly and zero-extend it.

## Finding 3 — Needs confirmation: new scratch-register clobbers in `p32` and `p16`

I could not check liveness against the hidden code. Each of these is a bug only if the register is live there:

| Lines | Clobbered | Risk |
|---|---|---|
| `:57-62` | `rax`, `r11` (only when `increment_counter != 0`) | In `p16`, `eax` carries the flags (`vpbroadcastd zmm24, eax`). If `p32` follows the same convention, flags are corrupted only on the incrementing path. |
| `:71-73` | `r10` | It held `increment_counter`; it now holds the prefetch bit and must survive the whole round body to `:103` on every block. |
| `:98-104` | `r8`, `rdx`, `rcx` (every `.Lblock32` iteration) | Any of these still holding an argument or loop state is destroyed. |
| `:942` | `rax` in `p16` | The edit hoists the flags broadcast above this, but any later use of `eax` breaks when mode ≠ 0. |

The prefetch change itself cannot fault. The widened `.Lindices32` table (4 × 128 bytes) is indexed in bounds.

## Verified clean: `c/blake3_avx2_x86-64_unix.S` and `c/blake3_sse41_x86-64_unix.S`

No confirmed defects. The loop refactor is equivalent to the removed unrolled code:

- **Schedule tables:** all 7 × 16 entries of `SCHED_AVX2` (scaled ×2) and `SCHED_SSE41` (unscaled) match the removed `[rsp+…]` operands round by round. The `0xFF` terminator cannot collide with a row's first byte.
- **Loop body:** hidden-line counts between hunks (28 for AVX2, 33 for SSE4.1) match the generic round form. The new preamble reproduces the old first-round special case. The final `vpxor ymm0, [rsp+0x200]` / `pxor xmm0, [rsp+0x100]` reads the value the last round stored.
- **Flags:** the inner `cmp`/`jne 6b` destroys the flags that `jne 9b` used to inherit. The added `cmp rdx, qword ptr [rsp+0x2A0]` (AVX2 `:368`) and `cmp rdx, r15` (SSE4.1 `:388`) restore them correctly.
- **Scratch registers:** `rbx`/`eax` (AVX2) and `r14`/`eax` (SSE4.1) are dead inside the block body, going by the upstream BLAKE3 layout as I recall it, which the visible context matches. Table indices are public, so there is no secret-dependent addressing.

One latent dependency: AVX2 `:178-185` now uses `vmovdqa` on `BLAKE3_IV_0..3` and `BLAKE3_BLOCK_LEN`, which requires 32-byte alignment. That holds for the upstream constant layout; confirm the fork has not reordered it.