# Delta audit: `tools/gen_packed_x86.py`, partition `add-05-asm-gen-packed-x86` (`db6038ea` → `b3f068b8`)

**Verdict: No confirmed defects in this delta partition.** Everything I can check from the diff alone is correct. However, the diff omits the unchanged function bodies, so several register-liveness assumptions cannot be settled here; one of them (item A1) should block sign-off until checked.

Line numbers are post-image positions computed from the hunk headers. Nothing was assembled or run.

## Verified correct from the diff

- **In-register message permutation (`emit_avx512`, ~L251–256):** the 14 moves plus 2 spill/reloads implement BLAKE3's permutation `[2,6,3,10,7,0,4,13,1,11,12,5,9,14,15,8]` exactly, and no source is overwritten before it is read. Seven rounds run with six permutes.
- **Schedule tables (`main`):** the scale factors match their consumers (`.long 64*w` with `[rsp+idx]`, `.byte 16*w` with `rax*2`, `.byte 4*w` with `r13*8` and `[rsp+r13+F_SCM]`, `.long 4*w` with `{1to16}`). The `0xff` sentinel cannot collide with any entry (maximum 240), and `start_off` of 16 or 64 skips exactly round 0.
- **Zero slots:** every clamped index `min(w, nw)` lands on a slot that is zeroed in the prologue. The exception is the merkle16 leaf, which re-zeroes `F_M+256` each pass from `zmm29` (correct, since the node pass overwrites it). No visible store touches a zero slot.
- **Frame layouts:** all relocated offsets are contiguous, non-overlapping and keep 32/64-byte alignment; `F_R9`, `F_S11`, `F_IN` and the moved `F_META` fit inside their frames.
- **Rolled G functions:** the vector and scalar sequences match the unrolled ones, including the spilled-`v11` path in `emit_avx2_p9_rolled_rounds`.
- **New prologue/epilogue and CFI** in `emit_avx512` and `_emit_avx2_packed_tweak_p9_rolled` are balanced and correct.
- **Constant time:** table indices and loop bounds are public constants; no secret-dependent branch or address is introduced.

## Unresolved: depends on code outside the diff

Each severity below applies only if the unshown code turns out as described.

| # | Location | What the delta assumes | Trigger if wrong | Severity if wrong |
|---|---|---|---|---|
| A1 | L4035 (`emit_avx512_tweak_seq32`), L3694 (`emit_avx512_tweak_range16`) | `r9` is dead during the rounds | Any call with `groups ≥ 1` stores output through a small integer (≤ 512) and faults | Critical |
| A2 | L1197, L2961 (`chain16_x32`, `chain16_strided`) | `r12` is already pushed | Caller's `r12` silently corrupted on every call | High |
| A3 | L1906 via L2654 (`emit_avx2_tweak_seq32_p9`); L4429 (`emit_avx2_tweak_range0_p9`) | `r15` is already pushed | Caller's `r15` silently corrupted on every call | High |
| A4 | L4629 (`emit_avx512_xof_many32`), L4848 (`emit_avx2_xof_many`) | `X_MSG == 0`, `XF_MSG == 0` | Rounds read the wrong stack slots; wrong XOF output | High |
| A5 | L191–192 (`emit_avx512`) | No later setup (e.g. tweak counter load, in the hidden lines ~196–206) uses `zmm{16+nwords}..31` as scratch | Non-zero "padding" words; wrong digests for 16/32-byte inputs | High |
| A6 | Remaining rolled-loop call sites | The scratch registers listed below are dead across the rounds | Corrupted pointer or loop counter | High |

- **A1.** The new call is `emit_avx512_mem_rolled_rounds(L, name, x32, ".Lsched_packed32", 7, F_MB, "r10", "r11d", "rax", "r9")`, which emits `mov r9d, dword ptr [r10 + …]`. The docstring context line for seq32 in this diff reads `fn(inputs…, start_ctr, groups, key, flags, out)` → `rdi rsi rdx rcx r8d r9`, i.e. `r9` is `out`. The seq32 frame has no spill slot for it (`F_KIV` + 960 equals `FRAME`). The range16 AVX-512 signature is not shown; its AVX2 twin has the same `out`-in-`r9` signature. Fix: use a register that is dead after the prologue (`rsi` or `rcx`), or spill and reload `r9`.
- **A2.** `cnt_reg="r12d"` emits `mov r12d, 6`, and no prologue hunk for these functions adds a push. Fix: confirm the push list, or use a caller-saved counter.
- **A3.** The helper emits `lea r15, [rip + …]`, and range0_p9 emits `mov r15d, 6`. Only the new `_emit_avx2_packed_tweak_p9_rolled` visibly pushes `r15`. Fix: confirm or add `r15` to both push/pop lists and CFI.
- **A4.** The old code used `X_MSG + 64*mx` and `XF_MSG + 32*mx`; the new code uses bare `[rsp + rax]` and `[rsp + rax*2]` with `m_off` left at 0. The same applies to `F_MSG` in `emit_avx2` (L733), though its old 64-byte layout (`f_d = 512`) implies `F_MSG == 0`. Fix: pass the base explicitly, or add `assert X_MSG == 0` and equivalents.
- **A5.** The old code never read those registers; the new code adds them every round, relying on the zeroing right after the load. Fix: move the zeroing to immediately before `mov r11d, 7`.
- **A6.** The registers to check are:
  - `rax` at L1597 and L1812 (xof0), and in every AVX2 and AVX-512 rolled loop;
  - `rdx` at L4628 (xof_many32);
  - `rcx` at L1197 (chain16_x32);
  - `r9`, `r10`, `r11` at L5036 and L5090 (merkle16);
  - `r10` at L5276 (merkle8) and L733 (`emit_avx2`);
  - `r11` at L1391, L3168, L3877 and L4200;
  - `r10`, `r11` at L395–396 (`emit_avx512_x32`), and `r11` at L212 (`emit_avx512`).

  The author did save `r9` for the tweak case at L394, which suggests liveness was considered, but that is not proof for the other sites.

Also confirm that the merkle8 leaf pass calls `emit_avx2_rounds(4, F_CUR)` rather than `(4, F_M)`. With `F_M`, the clamped index reads message word 4 (stale node data) instead of a zero slot.

## Low-severity observations (confirmed, not defects)

- **L251–252, stack residue.** `emit_avx512` was frameless; it now spills two message vectors (`vmovdqa32 zmmword ptr [rsp], zmm16` and `[rsp + 64], zmm17`) and never wipes them. Other kernels already keep messages on the stack, so this is not a new class of exposure. Fix: zero the 128 bytes before `mov rsp, rbp`.
- **L3588–3590 vs round 0, mixed sources.** Round 0 of range16 still reads `[rdi + 4*mx]{1to16}` live, while rounds 1–6 read the prologue snapshot at `F_IN`. This only matters if `out` aliases `input16`. Fix: read round 0 from `F_IN` as well.
- **L1980–1984, dead docstring.** The early `return _emit_avx2_packed_tweak_p9_rolled(...)` sits above the docstring, so it is no longer a docstring. The rolled copy also keeps an unreachable `nbytes == 64` branch and a docstring claiming `{16, 32, 64}`.