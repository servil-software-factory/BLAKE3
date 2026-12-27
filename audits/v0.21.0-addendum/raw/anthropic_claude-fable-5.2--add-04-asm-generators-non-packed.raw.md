# Delta audit: `add-04-asm-generators-non-packed` (`db6038ea` → `b3f068b8`)

**Verdict:** one confirmed counter-boundary defect, two confirmed low-severity contract inconsistencies, and three items whose impact depends on code outside this diff. I did not assemble or run anything; this is a read-through of the generators. Line numbers are reconstructed from the hunk headers, so treat them as ±2.

## Confirmed defects

### F1 — p16 lane-counter add drops the carry into the high word (Medium)

- **Location:** `tools/gen_avx512_32.py:215-224` (`parent16()`).
- **Quote:** `emit(f'vpaddd zmm{registers[12]}, zmm{registers[12]}, ZMMWORD PTR [rax]')`, followed directly by `print('.Lctr16_done:')`.
- **Problem:** the low counter word gets the per-lane offset, but `registers[13]` (the high word) is never adjusted. The k32 path at `:315-321` handles this with `vpcmpud k1, zmm2, zmm0, 1` and a masked `vpaddd zmm5 {k1}`.
- **Trigger:** call p16 with `packed_flags[33:32] = 1` and `counter = 0x0000_0000_FFFF_FFFF`. Odd lanes compress with `t = 0` instead of `0x1_0000_0000`, colliding with counter 0. Modes 2 and 3 fail the same way for the top 3 and 7 values of the low word.
- **Contract conflict:** the docstring at `:16` still says "p32/p16 keep it fixed". p32 really does ignore the selector (`test r10d, r10d` / `jz .Lcounter32`), so p16 and p32 now behave differently for the same `packed_flags`.
- **Fix:** copy the k32 compare-and-masked-add sequence into p16, or drop the selector from p16. Update the docstring and prover either way.
- **Check first:** this code reads `rbx` (`emit('mov rcx, rbx')`). The diff shows `rbx = r8` only in the k32/p32 prologue, and p16 uses a different register map (counter in `r9`). If p16 does not load `packed_flags` into `rbx`, this reads the caller's `rbx` and corrupts parent counters unpredictably, which would be Critical.

### F2 — Truncation flag is decoded differently across the new AArch64 kernels (Low)

- **Location:** `tools/gen_packed_neon.py:~2111`, `~2113-2114`, `~2379`.
- **Quotes:** at16 uses `tbnz w20, #8`; at32 uses `ldrb w16, [sp, #17]` then `cbnz w16`; x4 uses `tbnz w3, #8, L_neon_x4_trunc16`.
- **Problem:** at32 truncates if any of bits 15:8 is set; the other two test bit 8 only. The docstring says "bit 8 of `w3`".
- **Trigger:** `flags_len = 0x0200 | …` gives a 16-byte output from at32 and a 32-byte output from at16 and x4.
- **Related:** the three `packed_tweak{16,32,64}` x4 entries are documented as `flags=w3` but also honour bit 8. If any prototype declares `flags` as `u8`, bits 31:8 are unspecified under AAPCS64 and truncation becomes random.
- **Fix:** use `ldr w16, [sp, #16]` and `tbnz w16, #8` in at32. Document bit 8 for the tweak entries, or mask it there.

### F3 — Header contract no longer matches the code (Low)

- **Location:** `tools/gen_avx512_32.py:9` and `:16`.
- **Quote:** `packed_flags = flags | start << 8 | end << 16 | last_len << 24 | cross_tile_pf << 34.`
- **Problem:** the counter-mode field in bits 33:32 is missing from the ABI line. "k32 increments the u64 counter per input" is false for modes 1–3, which repeat counters across lanes.
- **Consequence:** the text still says "The contract above is what tools/verify/prove_x86.py proves". Unless the prover changed in another partition, modes 1–3 and bit 34 are unproven.
- **Fix:** document `ctr_mode << 32` and extend the prover's wide cases.

## Needs confirmation outside this partition

### F4 — Bits 34:32 of `packed_flags` are now live (High if any caller passes 32 bits)

- **Location:** `tools/gen_avx512_32.py:309-311`, `:327-329`, `:215-217`.
- **Quote:** `emit('mov rax, rbx')`, `emit('shr rax, 32')`, `emit('and eax, 3')`.
- **Problem:** the previous contract used only bits 30:0. If any C or Rust prototype, or the prover harness, declares `packed_flags` as `u32`, the upper half of `r8` is unspecified under SysV.
- **Trigger:** stale bits 33:32 ≠ 0 on a k32 call select the `i % 2/4/8` table. Lanes then share counters and the chunk CVs are silently wrong.
- **Fix:** confirm every declaration is `u64`. Add a prover case with garbage in bits 63:35.

### F5 — Rolled EVEX loop uses the caller's parameter block as scratch (Medium)

- **Location:** `tools/gen_x86.py:452` and `:455`.
- **Quotes:** `self.e(f"vmovdqu32 {self.pm('H')}, {r(msgs[cyc[0]])}")` and `self.e(f"vmovdqu32 {r(msgs[cyc[-1]])}, {self.pm('H')}")`.
- **Problem:** twelve times per block, a raw message-word vector is stored into `H` row 0 of the block at `rdi`. This is only safe if all three of these hold:
  - `H` is writable and not shared between threads.
  - `H` is not re-read from memory (for example by a masked blend for finished lanes) before it is rewritten.
  - Every exit path overwrites row 0, so no message words are left in caller memory.
- **Fix:** use a stack or red-zone slot. The constructor comment already notes the spill slot is "unused by EVEX kernels".

### F6 — Newly clobbered registers and possible label/platform breaks (Low unless one is live)

Each of these is safe only if the unseen surrounding code agrees:

- **`gen_avx512_32.py`:** the block loop needs `r10` (the bit-34 selector) preserved across the whole `.Lblock32` body. It also now clobbers `r8`, `rdx`, `rcx` at the top of each block and `rax`, `r11` in the prologue. In p16, `rax` is clobbered after `.Lflags16`.
- **`gen_x86.py`:** the SSE4.1/AVX2 body now uses `rcx` and `rax`; the EVEX body uses `eax`. The risk is highest for `gen_output8.py`, which reuses the body under a different ABI.
- **`gen_x86_chunk_root.py:331`:** `jnz 2f` now jumps across `body_rolled`. It misbinds if that body defines a numeric `2:` label; the same applies to `4:` and `5:`.
- **`gen_x86.py:557-560`:** `.Lpartial_sched` is emitted only by `unix()`, with ELF-only `.section .rodata`. Any other emitter that calls `Kernel.body` for sse41/avx2, or a Mach-O build of that file, will fail to assemble or link.

## Traced and found correct

- **Chunk-root control flow:** the new `2:/3:/4:/5:` flow gives the right flags, lengths and block pointers for `whole = 0` and `whole = 2`. `xmm2` is restored from `xmm10` before every re-entry.
- **Message permutation:** both 8-cycles, `(0,2,3,10,12,9,11,5)` and `(1,6,4,7,13,14,15,8)`, match the BLAKE3 permutation in the EVEX and NEON x4 code, including the stack-held `m14`/`m15`.
- **Schedule table:** `sched_bytes()` order matches the `4 * half_idx` offsets. The `0xff` sentinel cannot collide with a valid offset (maximum 240) and terminates after exactly 7 rounds.
- **Lane-offset tables:** `mode << 7` indexes four 128-byte tables correctly.
- **Prefetch:** `+32000` is `32768 − 768`, which is correct for blocks 12..15, and prefetches cannot fault.
- **AArch64 kernels:** in `compress_at`, `ldp w2, w3, [x2, #8]` is a legal non-writeback form and is ordered last. The x4 transposes, counter de-interleave, rotations, output layout, `d8–d15` saves and stack alignment are all correct.

## Test coverage

The three new test files check only structure (`dec al` counts, line limits, byte-equality with checked-in `.S`). Nothing in this partition functionally exercises the new NEON kernels, counter modes 1–3, bit 34, or the rolled x86 bodies.