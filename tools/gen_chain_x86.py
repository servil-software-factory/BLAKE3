#!/usr/bin/env python3
"""Generate c/blake3_chain_x86-64_unix.S: x86-64 AVX-512 (32-lane double-pumped,
16-lane, and single-entry 16-lane variable-length) and AVX2 (8-lane and
single-entry 8-lane variable-length) fused multi-step hash-chain kernels for
32-byte (`chain32_trunc16`, #584) chain slots.

Each chain slot holds `[prefix12 || start_step_u32_le || state]`:
  - `chain32_trunc16`: 32-byte slot (`16 B` state), 16-byte output

For each step `s in 0..steps`:

    state_{s+1} = BLAKE3_compress(key, [prefix12, start_step + s, state_s],
                                  len=in_bytes, counter=0, flags)[..out_bytes]

Fixed-step System V x86-64 ABI (32-lane AVX-512, 16-lane AVX-512, 8-lane AVX2):
  fn(
      init: *const u8,   // rdi: lanes * groups * in_bytes
      groups: u64,       // rsi: number of groups (0 returns early)
      key: *const u32,   // rdx: 8 x u32 key words
      flags: u32,        // ecx: root block flags
      out: *mut u8,      // r8:  lanes * groups * out_bytes
      steps: u32,        // r9d: number of iterations (0 returns early)
  )

Variable-length System V x86-64 ABI (16-lane AVX-512, 8-lane AVX2):
  fn(
      init: *const u8,      // rdi: n * in_bytes (base slice)
      steps: *const u32,    // rsi: n * 4 bytes (base slice)
      order: *const usize,  // rdx: optional LPT-ordered nonzero u64 indices;
                            //      NULL => in-asm counting sort (n <= 128, steps[i] <= 64)
      n_and_flags: u64,     // rcx: (n as u32) | ((root_flags as u64) << 32)
      key: *const u32,      // r8:  8 x u32 key words
      out: *mut u8,         // r9:  n * out_bytes (base slice)
  )

All kernels are leaf functions using only baseline AVX-512F+VL / AVX2 + x86-64
instructions (no BMI1/BMI2/POPCNT requirements) with 64/32-byte aligned stack
frames well under 4 KiB and full CFI metadata.

    python3 tools/gen_chain_x86.py > c/blake3_chain_x86-64_unix.S
"""

IV = [0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A]
SCHEDULE = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
    [2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8],
    [3, 4, 10, 12, 13, 2, 7, 14, 6, 5, 9, 0, 11, 15, 8, 1],
    [10, 7, 12, 9, 14, 3, 13, 15, 4, 0, 11, 2, 5, 8, 1, 6],
    [12, 13, 9, 11, 15, 10, 14, 8, 7, 2, 5, 3, 0, 1, 6, 4],
    [9, 14, 11, 5, 8, 12, 15, 1, 13, 3, 0, 10, 2, 6, 4, 7],
    [11, 15, 5, 0, 1, 9, 8, 6, 14, 10, 2, 12, 3, 4, 7, 13],
]
COLS = [(0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15)]
DIAGS = [(0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14)]

ROT16_LO = 0x0504070601000302
ROT16_HI = 0x0D0C0F0E09080B0A
ROT8_LO = 0x0407060500030201
ROT8_HI = 0x0C0F0E0D080B0A09


def interleave(a, b):
    if not b:
        return list(a)
    if not a:
        return list(b)
    out, j = [], 0
    for i, ins in enumerate(a):
        out.append(ins)
        target = (i + 1) * len(b) // len(a)
        while j < target:
            out.append(b[j])
            j += 1
    out += b[j:]
    return out


def scalar_hoist_r0_insns(sc_off, sr0_off, key_reg):
    """Pre-bake scalar Round-0 Col 0 (m0, m1 -> v0,v4,v8,v12) and Half-Col 1
    (m2 -> a1,b1,c1,d1) into `[rsp + sr0_off..sr0_off + 32]`.
    Clobbers eax, ebx, ecx, edx only.
    """
    L = []
    e = lambda s: L.append(f"    {s}")
    e(f"mov eax, dword ptr [{key_reg} + 0]")
    e(f"mov ebx, dword ptr [{key_reg} + 16]")
    e(f"mov ecx, {IV[0]}")
    e(f"add eax, dword ptr [rsp + {sc_off + 0}]")
    e("add eax, ebx")
    e("mov edx, eax")
    e("ror edx, 16")
    e("add ecx, edx")
    e("xor ebx, ecx")
    e("ror ebx, 12")
    e(f"add eax, dword ptr [rsp + {sc_off + 4}]")
    e("add eax, ebx")
    e("xor edx, eax")
    e("ror edx, 8")
    e("add ecx, edx")
    e("xor ebx, ecx")
    e("ror ebx, 7")
    e(f"mov dword ptr [rsp + {sr0_off + 0}], eax")
    e(f"mov dword ptr [rsp + {sr0_off + 4}], ebx")
    e(f"mov dword ptr [rsp + {sr0_off + 8}], ecx")
    e(f"mov dword ptr [rsp + {sr0_off + 12}], edx")

    e(f"mov eax, dword ptr [{key_reg} + 4]")
    e(f"mov ebx, dword ptr [{key_reg} + 20]")
    e(f"mov ecx, {IV[1]}")
    e(f"add eax, dword ptr [rsp + {sc_off + 8}]")
    e("add eax, ebx")
    e("mov edx, eax")
    e("ror edx, 16")
    e("add ecx, edx")
    e("xor ebx, ecx")
    e("ror ebx, 12")
    e(f"mov dword ptr [rsp + {sr0_off + 16}], eax")
    e(f"mov dword ptr [rsp + {sr0_off + 20}], ebx")
    e(f"mov dword ptr [rsp + {sr0_off + 24}], ecx")
    e(f"mov dword ptr [rsp + {sr0_off + 28}], edx")
    return L


def scalar_step_hoisted_insns(sc_off, scd_off, sr0_off, key_reg, flags_off, nwords=8):
    """One full 7-round scalar GPR chain step using hoisted Round-0 Col 0 and Half-Col 1.
    Uses GPRs eax..r14d + key_reg (r15) and disjoint stack offsets `[rsp + sc_off/scd_off/sr0_off]`.
    Does not touch any YMM/XMM register.
    """
    assert nwords == 8
    L = []
    e = lambda s: L.append(f"    {s}")
    S = ["eax", "ebx", "ecx", "edx", "esi", "edi", "r8d", "r9d", "r10d", "r11d", "r12d", "r13d"]
    DT = "r14d"
    e(f"mov {S[0]}, dword ptr [rsp + {sr0_off + 0}]")
    e(f"mov {S[4]}, dword ptr [rsp + {sr0_off + 4}]")
    e(f"mov {S[8]}, dword ptr [rsp + {sr0_off + 8}]")
    e(f"mov {DT}, dword ptr [rsp + {sr0_off + 12}]")
    e(f"mov dword ptr [rsp + {scd_off + 0}], {DT}")

    e(f"mov {S[1]}, dword ptr [rsp + {sr0_off + 16}]")
    e(f"mov {S[5]}, dword ptr [rsp + {sr0_off + 20}]")
    e(f"mov {S[9]}, dword ptr [rsp + {sr0_off + 24}]")
    e(f"mov {DT}, dword ptr [rsp + {sr0_off + 28}]")
    e(f"add {S[1]}, dword ptr [rsp + {sc_off + 12}]")
    e(f"add {S[1]}, {S[5]}")
    e(f"xor {DT}, {S[1]}")
    e(f"ror {DT}, 8")
    e(f"add {S[9]}, {DT}")
    e(f"mov dword ptr [rsp + {scd_off + 4}], {DT}")
    e(f"xor {S[5]}, {S[9]}")
    e(f"ror {S[5]}, 7")

    for col_i, (ai, bi, ci, di, mx, my) in enumerate(((2, 6, 10, 14, 4, 5), (3, 7, 11, 15, 6, 7))):
        a, b, c = S[ai], S[bi], S[ci]
        doff = scd_off + 4 * (di - 12)
        e(f"mov {a}, dword ptr [{key_reg} + {4 * ai}]")
        e(f"mov {b}, dword ptr [{key_reg} + {4 * bi}]")
        e(f"mov {c}, {IV[ci - 8]}")
        if col_i == 0:
            e(f"mov {DT}, 32")
        else:
            e(f"mov {DT}, dword ptr [rsp + {flags_off}]")
        e(f"add {a}, dword ptr [rsp + {sc_off + 4 * mx}]")
        e(f"add {a}, {b}")
        e(f"xor {DT}, {a}")
        e(f"ror {DT}, 16")
        e(f"add {c}, {DT}")
        e(f"xor {b}, {c}")
        e(f"ror {b}, 12")
        e(f"add {a}, dword ptr [rsp + {sc_off + 4 * my}]")
        e(f"add {a}, {b}")
        e(f"xor {DT}, {a}")
        e(f"ror {DT}, 8")
        e(f"add {c}, {DT}")
        e(f"mov dword ptr [rsp + {doff}], {DT}")
        e(f"xor {b}, {c}")
        e(f"ror {b}, 7")

    for r in range(7):
        sched = SCHEDULE[r]
        phases = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in phases:
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                a, b, c = S[ai], S[bi], S[ci]
                doff = scd_off + 4 * (di - 12)
                mx, my = sched[base + k], sched[base + k + 1]
                e(f"mov {DT}, dword ptr [rsp + {doff}]")
                if mx < nwords:
                    e(f"add {a}, dword ptr [rsp + {sc_off + 4 * mx}]")
                e(f"add {a}, {b}")
                e(f"xor {DT}, {a}")
                e(f"ror {DT}, 16")
                e(f"add {c}, {DT}")
                e(f"xor {b}, {c}")
                e(f"ror {b}, 12")
                if my < nwords:
                    e(f"add {a}, dword ptr [rsp + {sc_off + 4 * my}]")
                e(f"add {a}, {b}")
                e(f"xor {DT}, {a}")
                e(f"ror {DT}, 8")
                e(f"add {c}, {DT}")
                if not (r == 6 and base == 8):
                    e(f"mov dword ptr [rsp + {doff}], {DT}")
                    e(f"xor {b}, {c}")
                    e(f"ror {b}, 7")

    for i in range(4):
        e(f"xor {S[i]}, {S[8 + i]}")
        e(f"mov dword ptr [rsp + {sc_off + 16 + 4 * i}], {S[i]}")
    e(f"mov {DT}, dword ptr [rsp + {sc_off + 12}]")
    e(f"inc {DT}")
    e(f"mov dword ptr [rsp + {sc_off + 12}], {DT}")
    return L


def transpose4x4(a, b, c, d, t0, t1, t2, t3):
    return [
        f"    vpunpckldq {t0}, {a}, {b}",
        f"    vpunpckhdq {t1}, {a}, {b}",
        f"    vpunpckldq {t2}, {c}, {d}",
        f"    vpunpckhdq {t3}, {c}, {d}",
        f"    vpunpcklqdq {a}, {t0}, {t2}",
        f"    vpunpckhqdq {b}, {t0}, {t2}",
        f"    vpunpcklqdq {c}, {t1}, {t3}",
        f"    vpunpckhqdq {d}, {t1}, {t3}",
    ]


def emit_mul_stride(e, dst, src, stride, tmp=None):
    """Compute dst = src * stride for stride in {16, 20, 24, 32, 36, 40} using integer shifts/adds."""
    if stride == 16:
        if dst != src:
            e(f"mov {dst}, {src}")
        e(f"shl {dst}, 4")
    elif stride == 32:
        if dst != src:
            e(f"mov {dst}, {src}")
        e(f"shl {dst}, 5")
    elif stride == 20:
        if dst != src:
            e(f"mov {dst}, {src}")
            e(f"shl {dst}, 2")
            e(f"add {dst}, {src}")
            e(f"shl {dst}, 2")
        else:
            assert tmp is not None and tmp != dst
            e(f"mov {tmp}, {src}")
            e(f"shl {dst}, 2")
            e(f"add {dst}, {tmp}")
            e(f"shl {dst}, 2")
    elif stride == 24:
        if dst != src:
            e(f"mov {dst}, {src}")
            e(f"shl {dst}, 1")
            e(f"add {dst}, {src}")
            e(f"shl {dst}, 3")
        else:
            assert tmp is not None and tmp != dst
            e(f"mov {tmp}, {src}")
            e(f"shl {dst}, 1")
            e(f"add {dst}, {tmp}")
            e(f"shl {dst}, 3")
    elif stride == 36:
        if dst != src:
            e(f"mov {dst}, {src}")
            e(f"shl {dst}, 3")
            e(f"add {dst}, {src}")
            e(f"shl {dst}, 2")
        else:
            assert tmp is not None and tmp != dst
            e(f"mov {tmp}, {src}")
            e(f"shl {dst}, 3")
            e(f"add {dst}, {tmp}")
            e(f"shl {dst}, 2")
    elif stride == 40:
        if dst != src:
            e(f"mov {dst}, {src}")
            e(f"shl {dst}, 2")
            e(f"add {dst}, {src}")
            e(f"shl {dst}, 3")
        else:
            assert tmp is not None and tmp != dst
            e(f"mov {tmp}, {src}")
            e(f"shl {dst}, 2")
            e(f"add {dst}, {tmp}")
            e(f"shl {dst}, 3")
    else:
        raise ValueError(stride)


def emit_inline_scalar_drain(L, prefix, sc_off, scd_off, key_reg, flags_off, rem_off, out_ptr_off, nwords=8):
    """Inline pure-GPR lone-outlier scalar chain drainer (leaf, no CALL).

    Preconditions:
      - `[rsp + sc_off..sc_off + 4*nwords]` holds the 32- or 36-byte chain slot
      - `[rsp + rem_off]` holds `rem > 0`
      - `key_reg` (`r15`) holds `*const u32` key pointer
      - `[rsp + flags_off]` holds `u32` root flags
      - `[rsp + out_ptr_off]` holds `*mut u8` destination for the 16- or 20-byte digest
    Clobbers all GPRs except `rsp`, `rbp`, and `r15`.
    """
    out_words = nwords - 4
    in_bytes = 4 * nwords
    e = lambda s: L.append(f"    {s}")
    S = ["eax", "ebx", "ecx", "edx", "esi", "edi", "r8d", "r9d", "r10d", "r11d", "r12d", "r13d"]
    DT = "r14d"
    L.append(".p2align 4")
    L.append(f".L_{prefix}_sc_step:")
    for i in range(8):
        e(f"mov {S[i]}, dword ptr [{key_reg} + {4 * i}]")
    for i in range(4):
        e(f"mov {S[8 + i]}, {IV[i]}")
    e(f"mov dword ptr [rsp + {scd_off}], 0")
    e(f"mov dword ptr [rsp + {scd_off + 4}], 0")
    e(f"mov dword ptr [rsp + {scd_off + 8}], {in_bytes}")
    e(f"mov {DT}, dword ptr [rsp + {flags_off}]")
    e(f"mov dword ptr [rsp + {scd_off + 12}], {DT}")
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                a, b, c = S[ai], S[bi], S[ci]
                doff = scd_off + 4 * (di - 12)
                mx, my = sched[base + k], sched[base + k + 1]
                e(f"mov {DT}, dword ptr [rsp + {doff}]")
                if mx < nwords:
                    e(f"add {a}, dword ptr [rsp + {sc_off + 4 * mx}]")
                e(f"add {a}, {b}")
                e(f"xor {DT}, {a}")
                e(f"ror {DT}, 16")
                e(f"add {c}, {DT}")
                e(f"xor {b}, {c}")
                e(f"ror {b}, 12")
                if my < nwords:
                    e(f"add {a}, dword ptr [rsp + {sc_off + 4 * my}]")
                e(f"add {a}, {b}")
                e(f"xor {DT}, {a}")
                e(f"ror {DT}, 8")
                e(f"add {c}, {DT}")
                e(f"mov dword ptr [rsp + {doff}], {DT}")
                e(f"xor {b}, {c}")
                e(f"ror {b}, 7")
    for i in range(4):
        e(f"xor {S[i]}, {S[8 + i]}")
        e(f"mov dword ptr [rsp + {sc_off + 16 + 4 * i}], {S[i]}")
    if out_words >= 5:
        e(f"xor {S[4]}, dword ptr [rsp + {scd_off}]")
        e(f"mov dword ptr [rsp + {sc_off + 32}], {S[4]}")
    if out_words == 6:
        e(f"xor {S[5]}, dword ptr [rsp + {scd_off + 4}]")
        e(f"mov dword ptr [rsp + {sc_off + 36}], {S[5]}")
    e(f"mov {DT}, dword ptr [rsp + {sc_off + 12}]")
    e(f"inc {DT}")
    e(f"mov dword ptr [rsp + {sc_off + 12}], {DT}")
    e(f"mov {DT}, dword ptr [rsp + {rem_off}]")
    e(f"dec {DT}")
    e(f"mov dword ptr [rsp + {rem_off}], {DT}")
    e(f"jnz .L_{prefix}_sc_step")
    e(f"mov r14, qword ptr [rsp + {out_ptr_off}]")
    for i in range(out_words):
        e(f"mov dword ptr [r14 + {4 * i}], {S[i]}")


def emit_avx512_load16_36(e, L, in_off, dst_regs, word8_reg):
    """Exact-bounds load + transpose of 16 x 36-byte slots at [rdi + in_off]
    into dst_regs[0..8] (m0..m7) and word8_reg (m8), in linear lane order 0..15.
    Clobbers zmm0..3, zmm28..31 (and dst_regs, word8_reg)."""
    for q in range(4):
        e(f"vmovdqu xmm0, xmmword ptr [rdi + {in_off + 36 * q}]")
        e(f"vinserti32x4 ymm0, ymm0, xmmword ptr [rdi + {in_off + 36 * (4 + q)}], 1")
        e(f"vmovdqu xmm1, xmmword ptr [rdi + {in_off + 36 * (8 + q)}]")
        e(f"vinserti32x4 ymm1, ymm1, xmmword ptr [rdi + {in_off + 36 * (12 + q)}], 1")
        e(f"vinserti64x4 {dst_regs[q]}, zmm0, ymm1, 1")
        e(f"vmovdqu xmm2, xmmword ptr [rdi + {in_off + 36 * q + 16}]")
        e(f"vinserti32x4 ymm2, ymm2, xmmword ptr [rdi + {in_off + 36 * (4 + q) + 16}], 1")
        e(f"vmovdqu xmm3, xmmword ptr [rdi + {in_off + 36 * (8 + q) + 16}]")
        e(f"vinserti32x4 ymm3, ymm3, xmmword ptr [rdi + {in_off + 36 * (12 + q) + 16}], 1")
        e(f"vinserti64x4 {dst_regs[4 + q]}, zmm2, ymm3, 1")
    L.extend(transpose4x4(dst_regs[0], dst_regs[1], dst_regs[2], dst_regs[3], "zmm28", "zmm29", "zmm30", "zmm31"))
    L.extend(transpose4x4(dst_regs[4], dst_regs[5], dst_regs[6], dst_regs[7], "zmm28", "zmm29", "zmm30", "zmm31"))
    for p in range(4):
        e(f"vmovd xmm{p}, dword ptr [rdi + {in_off + 36 * (4 * p) + 32}]")
        for q in range(1, 4):
            e(f"vpinsrd xmm{p}, xmm{p}, dword ptr [rdi + {in_off + 36 * (4 * p + q) + 32}], {q}")
    e("vinserti32x4 ymm0, ymm0, xmm1, 1")
    e("vinserti32x4 ymm2, ymm2, xmm3, 1")
    e(f"vinserti64x4 {word8_reg}, zmm0, ymm2, 1")


def emit_avx512_load16_40(e, L, in_off, dst_regs, word8_reg, word9_reg):
    """Exact-bounds load + transpose of 16 x 40-byte slots at [rdi + in_off]
    into dst_regs[0..8] (m0..m7), word8_reg (m8), and word9_reg (m9), in linear lane order 0..15.
    Clobbers zmm0..3, zmm28..31 (and dst_regs, word8_reg, word9_reg)."""
    for q in range(4):
        e(f"vmovdqu xmm0, xmmword ptr [rdi + {in_off + 40 * q}]")
        e(f"vinserti32x4 ymm0, ymm0, xmmword ptr [rdi + {in_off + 40 * (4 + q)}], 1")
        e(f"vmovdqu xmm1, xmmword ptr [rdi + {in_off + 40 * (8 + q)}]")
        e(f"vinserti32x4 ymm1, ymm1, xmmword ptr [rdi + {in_off + 40 * (12 + q)}], 1")
        e(f"vinserti64x4 {dst_regs[q]}, zmm0, ymm1, 1")
        e(f"vmovdqu xmm2, xmmword ptr [rdi + {in_off + 40 * q + 16}]")
        e(f"vinserti32x4 ymm2, ymm2, xmmword ptr [rdi + {in_off + 40 * (4 + q) + 16}], 1")
        e(f"vmovdqu xmm3, xmmword ptr [rdi + {in_off + 40 * (8 + q) + 16}]")
        e(f"vinserti32x4 ymm3, ymm3, xmmword ptr [rdi + {in_off + 40 * (12 + q) + 16}], 1")
        e(f"vinserti64x4 {dst_regs[4 + q]}, zmm2, ymm3, 1")
    L.extend(transpose4x4(dst_regs[0], dst_regs[1], dst_regs[2], dst_regs[3], "zmm28", "zmm29", "zmm30", "zmm31"))
    L.extend(transpose4x4(dst_regs[4], dst_regs[5], dst_regs[6], dst_regs[7], "zmm28", "zmm29", "zmm30", "zmm31"))
    for w_off, dst_w in ((32, word8_reg), (36, word9_reg)):
        for p in range(4):
            e(f"vmovd xmm{p}, dword ptr [rdi + {in_off + 40 * (4 * p) + w_off}]")
            for q in range(1, 4):
                e(f"vpinsrd xmm{p}, xmm{p}, dword ptr [rdi + {in_off + 40 * (4 * p + q) + w_off}], {q}")
        e("vinserti32x4 ymm0, ymm0, xmm1, 1")
        e("vinserti32x4 ymm2, ymm2, xmm3, 1")
        e(f"vinserti64x4 {dst_w}, zmm0, ymm2, 1")


def emit_avx512_store16_20(e, L, h_regs, h4_reg, tmp_idx, dst_off):
    """Transpose h_regs[0..4] and store 16 x 20-byte digests (h[0..4] + h4_reg)
    to [r8 + dst_off]. tmp_idx is a tuple of 5 scratch reg numbers in 0..15."""
    t0, t1, t2, t3, t4 = (f"zmm{k}" for k in tmp_idx)
    x4 = f"xmm{tmp_idx[4]}"
    L.extend(transpose4x4(h_regs[0], h_regs[1], h_regs[2], h_regs[3], t0, t1, t2, t3))
    for p in range(4):
        if p == 0:
            e(f"vmovdqa32 {t4}, {h4_reg}")
        else:
            e(f"vshufi32x4 {t4}, {h4_reg}, {h4_reg}, {0x55 * p}")
        for q in range(4):
            lane = 4 * p + q
            e(f"vextracti32x4 xmmword ptr [r8 + {dst_off + 20 * lane}], {h_regs[q]}, {p}")
            e(f"vmovd dword ptr [r8 + {dst_off + 20 * lane + 16}], {x4}")
            if q < 3:
                e(f"vpshufd {x4}, {x4}, 0x39")


def emit_avx512_store16_24(e, L, h_regs, h4_reg, h5_reg, tmp_idx, dst_off):
    """Transpose h_regs[0..4] and store 16 x 24-byte digests (h[0..4] + h4_reg + h5_reg)
    to [r8 + dst_off]. tmp_idx is a tuple of 6 scratch reg numbers in 0..15."""
    t0, t1, t2, t3, t4, t5 = (f"zmm{k}" for k in tmp_idx)
    x2, x3 = f"xmm{tmp_idx[2]}", f"xmm{tmp_idx[3]}"
    # Interleave (w4, w5) pairs into 64-bit chunks before transposing h_regs[0..4]:
    # t4 lane p = [L(4p+0).w4, L(4p+0).w5, L(4p+1).w4, L(4p+1).w5]
    # t5 lane p = [L(4p+2).w4, L(4p+2).w5, L(4p+3).w4, L(4p+3).w5]
    e(f"vpunpckldq {t4}, {h4_reg}, {h5_reg}")
    e(f"vpunpckhdq {t5}, {h4_reg}, {h5_reg}")
    for p in range(4):
        if p == 0:
            e(f"vmovdqa32 {x2}, xmm{tmp_idx[4]}")
            e(f"vmovdqa32 {x3}, xmm{tmp_idx[5]}")
        else:
            e(f"vshufi32x4 {t2}, {t4}, {t4}, {0x55 * p}")
            e(f"vshufi32x4 {t3}, {t5}, {t5}, {0x55 * p}")
        e(f"vmovq qword ptr [r8 + {dst_off + 24 * (4 * p + 0) + 16}], {x2}")
        e(f"vpunpckhqdq {x2}, {x2}, {x2}")
        e(f"vmovq qword ptr [r8 + {dst_off + 24 * (4 * p + 1) + 16}], {x2}")
        e(f"vmovq qword ptr [r8 + {dst_off + 24 * (4 * p + 2) + 16}], {x3}")
        e(f"vpunpckhqdq {x3}, {x3}, {x3}")
        e(f"vmovq qword ptr [r8 + {dst_off + 24 * (4 * p + 3) + 16}], {x3}")
    L.extend(transpose4x4(h_regs[0], h_regs[1], h_regs[2], h_regs[3], t0, t1, t2, t3))
    for p in range(4):
        for q in range(4):
            lane = 4 * p + q
            e(f"vextracti32x4 xmmword ptr [r8 + {dst_off + 24 * lane}], {h_regs[q]}, {p}")


def _emit_avx512_x32_quad_step(e, quads, sched, base, F_MA, F_MB, nwords):
    """Emit one 4-way double-pumped half-round (cols or diags) for Group A (zmm0..15)
    and Group B (zmm16..31) with messages folded from L1 stack `[rsp + F_MA/F_MB]`."""
    colsA = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
             for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
    colsB = [(f"zmm{16 + ai}", f"zmm{16 + bi}", f"zmm{16 + ci}", f"zmm{16 + di}", sched[base + k], sched[base + k + 1])
             for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]

    for (aA, _, _, _, mx, _), (aB, _, _, _, _, _) in zip(colsA, colsB):
        if mx < nwords:
            e(f"vpaddd {aA}, {aA}, zmmword ptr [rsp + {F_MA + 64 * mx}]")
            e(f"vpaddd {aB}, {aB}, zmmword ptr [rsp + {F_MB + 64 * mx}]")
    for (aA, bA, _, _, _, _), (aB, bB, _, _, _, _) in zip(colsA, colsB):
        e(f"vpaddd {aA}, {aA}, {bA}")
        e(f"vpaddd {aB}, {aB}, {bB}")
    for (aA, _, _, dA, _, _), (aB, _, _, dB, _, _) in zip(colsA, colsB):
        e(f"vpxord {dA}, {dA}, {aA}")
        e(f"vpxord {dB}, {dB}, {aB}")
    for (_, _, _, dA, _, _), (_, _, _, dB, _, _) in zip(colsA, colsB):
        e(f"vprord {dA}, {dA}, 16")
        e(f"vprord {dB}, {dB}, 16")
    for (_, _, cA, dA, _, _), (_, _, cB, dB, _, _) in zip(colsA, colsB):
        e(f"vpaddd {cA}, {cA}, {dA}")
        e(f"vpaddd {cB}, {cB}, {dB}")
    for (_, bA, cA, _, _, _), (_, bB, cB, _, _, _) in zip(colsA, colsB):
        e(f"vpxord {bA}, {bA}, {cA}")
        e(f"vpxord {bB}, {bB}, {cB}")
    for (_, bA, _, _, _, _), (_, bB, _, _, _, _) in zip(colsA, colsB):
        e(f"vprord {bA}, {bA}, 12")
        e(f"vprord {bB}, {bB}, 12")

    for (aA, _, _, _, _, my), (aB, _, _, _, _, _) in zip(colsA, colsB):
        if my < nwords:
            e(f"vpaddd {aA}, {aA}, zmmword ptr [rsp + {F_MA + 64 * my}]")
            e(f"vpaddd {aB}, {aB}, zmmword ptr [rsp + {F_MB + 64 * my}]")
    for (aA, bA, _, _, _, _), (aB, bB, _, _, _, _) in zip(colsA, colsB):
        e(f"vpaddd {aA}, {aA}, {bA}")
        e(f"vpaddd {aB}, {aB}, {bB}")
    for (aA, _, _, dA, _, _), (aB, _, _, dB, _, _) in zip(colsA, colsB):
        e(f"vpxord {dA}, {dA}, {aA}")
        e(f"vpxord {dB}, {dB}, {aB}")
    for (_, _, _, dA, _, _), (_, _, _, dB, _, _) in zip(colsA, colsB):
        e(f"vprord {dA}, {dA}, 8")
        e(f"vprord {dB}, {dB}, 8")
    for (_, _, cA, dA, _, _), (_, _, cB, dB, _, _) in zip(colsA, colsB):
        e(f"vpaddd {cA}, {cA}, {dA}")
        e(f"vpaddd {cB}, {cB}, {dB}")
    for (_, bA, cA, _, _, _), (_, bB, cB, _, _, _) in zip(colsA, colsB):
        e(f"vpxord {bA}, {bA}, {cA}")
        e(f"vpxord {bB}, {bB}, {cB}")
    for (_, bA, _, _, _, _), (_, bB, _, _, _, _) in zip(colsA, colsB):
        e(f"vprord {bA}, {bA}, 7")
        e(f"vprord {bB}, {bB}, 7")


def emit_avx512_x32(name, nwords=8):
    """32-lane double-pumped (2x16 interleaved) AVX-512 fixed-step kernel:
    Group A state in zmm0..15, Group B state in zmm16..31 (zero state spills),
    messages on 64-byte aligned L1 stack memory-folded into vpaddd, with
    Round-0 constant-prefix hoisting (Col 0, Half-Col 1, K26, K37 computed
    once per group/call rather than every chain step)."""
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    F_MA = 0
    F_MB = 64 * nwords
    F_ONE = 128 * nwords
    F_IV = F_ONE + 64           # IV0..3, in_bytes, flags (384 B)
    F_KPRE = F_IV + 384         # K26, K6, K37, K7 (256 B)
    # Invariant: step-loop tail updates only F_MA/F_MB words >= 3 (counter word 3 + digest
    # words 4..nwords), leaving m[0..3] loop-invariant across all steps of a group.
    F_R0A = F_KPRE + 256        # Group A hoisted [v0,v4,v8,v12, a1,b1,c1,d1] (512 B)
    F_R0B = F_R0A + 512         # Group B hoisted [v0,v4,v8,v12, a1,b1,c1,d1] (512 B)
    X32_FRAME = F_R0B + 512
    assert X32_FRAME % 64 == 0 and X32_FRAME < 4096

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    group_lbl = f".L_{name}_group"
    step_lbl = f".L_{name}_step"
    step0_lbl = f".L_{name}_step0"
    store_lbl = f".L_{name}_store"
    done_lbl = f".L_{name}_done"

    e("endbr64")
    e("test rsi, rsi")
    e(f"jz {done_lbl}")
    e("test r9d, r9d")
    e(f"jz {done_lbl}")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    e("and rsp, -64")
    e(f"sub rsp, {X32_FRAME}")

    e("mov eax, 1")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_ONE}], zmm0")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vpbroadcastd zmm0, eax")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 64 * i}], zmm0")
    e(f"mov eax, {in_bytes}")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 256}], zmm0")
    e("vpbroadcastd zmm0, ecx")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 320}], zmm0")

    # Precompute K26 = key[2]+key[6], K6, K37 = key[3]+key[7], K7 once per call.
    e("vpbroadcastd zmm0, dword ptr [rdx + 8]")
    e("vpbroadcastd zmm1, dword ptr [rdx + 24]")
    e("vpaddd zmm0, zmm0, zmm1")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_KPRE + 0}], zmm0")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_KPRE + 64}], zmm1")
    e("vpbroadcastd zmm0, dword ptr [rdx + 12]")
    e("vpbroadcastd zmm1, dword ptr [rdx + 28]")
    e("vpaddd zmm0, zmm0, zmm1")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_KPRE + 128}], zmm0")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_KPRE + 192}], zmm1")

    L.append(".p2align 5")
    L.append(f"{group_lbl}:")

    for in_off, dst_off in ((0, F_MA), (16 * in_bytes, F_MB)):
        if nwords == 8:
            for p in range(4):
                e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {in_off + 128 * p}]")
                e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {in_off + 128 * p + 64}]")
                e(f"vshufi32x4 zmm{16 + p}, zmm0, zmm1, 0x88")
                e(f"vshufi32x4 zmm{20 + p}, zmm0, zmm1, 0xdd")
            L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
            L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
            for i in range(8):
                e(f"vmovdqa32 zmmword ptr [rsp + {dst_off + 64 * i}], zmm{16 + i}")
        elif nwords == 9:
            emit_avx512_load16_36(e, L, in_off, [f"zmm{16 + i}" for i in range(8)], "zmm24")
            for i in range(9):
                e(f"vmovdqa32 zmmword ptr [rsp + {dst_off + 64 * i}], zmm{16 + i}")
        else:
            emit_avx512_load16_40(e, L, in_off, [f"zmm{16 + i}" for i in range(8)], "zmm24", "zmm25")
            for i in range(10):
                e(f"vmovdqa32 zmmword ptr [rsp + {dst_off + 64 * i}], zmm{16 + i}")

    # Hoist Round-0 Col 0 (m0, m1) and Half-Col 1 (m2) once per 32-lane group.
    # Group A in (zmm0,4,8,12 / zmm1,5,9,13); Group B in (zmm16,20,24,28 / zmm17,21,25,29).
    e("vpbroadcastd zmm0, dword ptr [rdx + 0]")
    e("vpbroadcastd zmm4, dword ptr [rdx + 16]")
    e("vpaddd zmm0, zmm0, zmm4")
    e("vmovdqa32 zmm16, zmm0")
    e("vmovdqa32 zmm20, zmm4")
    e(f"vmovdqa32 zmm8, zmmword ptr [rsp + {F_IV + 0}]")
    e("vmovdqa32 zmm24, zmm8")
    e("vpbroadcastd zmm1, dword ptr [rdx + 4]")
    e("vpbroadcastd zmm5, dword ptr [rdx + 20]")
    e("vpaddd zmm1, zmm1, zmm5")
    e("vmovdqa32 zmm17, zmm1")
    e("vmovdqa32 zmm21, zmm5")
    e(f"vmovdqa32 zmm9, zmmword ptr [rsp + {F_IV + 64}]")
    e("vmovdqa32 zmm25, zmm9")

    # Col 0 half 1 (m0) & Col 1 half 1 (m2), noting v12 = v13 = 0 initially (0 ^ a == a).
    e(f"vpaddd zmm0, zmm0, zmmword ptr [rsp + {F_MA + 0}]")
    e(f"vpaddd zmm16, zmm16, zmmword ptr [rsp + {F_MB + 0}]")
    e(f"vpaddd zmm1, zmm1, zmmword ptr [rsp + {F_MA + 128}]")
    e(f"vpaddd zmm17, zmm17, zmmword ptr [rsp + {F_MB + 128}]")
    e("vprord zmm12, zmm0, 16")
    e("vprord zmm28, zmm16, 16")
    e("vprord zmm13, zmm1, 16")
    e("vprord zmm29, zmm17, 16")
    e("vpaddd zmm8, zmm8, zmm12")
    e("vpaddd zmm24, zmm24, zmm28")
    e("vpaddd zmm9, zmm9, zmm13")
    e("vpaddd zmm25, zmm25, zmm29")
    e("vpxord zmm4, zmm4, zmm8")
    e("vpxord zmm20, zmm20, zmm24")
    e("vpxord zmm5, zmm5, zmm9")
    e("vpxord zmm21, zmm21, zmm25")
    e("vprord zmm4, zmm4, 12")
    e("vprord zmm20, zmm20, 12")
    e("vprord zmm5, zmm5, 12")
    e("vprord zmm21, zmm21, 12")

    # Finish Col 0 half 2 (m1) directly in registers (zmm0,4,8,12 / zmm16,20,24,28).
    e(f"vpaddd zmm0, zmm0, zmmword ptr [rsp + {F_MA + 64}]")
    e(f"vpaddd zmm16, zmm16, zmmword ptr [rsp + {F_MB + 64}]")
    e("vpaddd zmm0, zmm0, zmm4")
    e("vpaddd zmm16, zmm16, zmm20")
    e("vpxord zmm12, zmm12, zmm0")
    e("vpxord zmm28, zmm28, zmm16")
    e("vprord zmm12, zmm12, 8")
    e("vprord zmm28, zmm28, 8")
    e("vpaddd zmm8, zmm8, zmm12")
    e("vpaddd zmm24, zmm24, zmm28")
    e("vpxord zmm4, zmm4, zmm8")
    e("vpxord zmm20, zmm20, zmm24")
    e("vprord zmm4, zmm4, 7")
    e("vprord zmm20, zmm20, 7")

    # On step 0, all 16 hoisted Col 0 & Half-Col 1 vectors are already live in registers!
    # Only spill them to F_R0A/F_R0B when steps > 1 so single-step calls (FORS leaves)
    # pay zero 1 KiB spill/reload traffic, and even multi-step calls skip step 0's reload.
    e("mov r10d, r9d")
    e("cmp r9d, 1")
    e(f"je {step0_lbl}")
    for idx, (ra, rb) in enumerate((("zmm0", "zmm16"), ("zmm4", "zmm20"), ("zmm8", "zmm24"), ("zmm12", "zmm28"))):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_R0A + 64 * idx}], {ra}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_R0B + 64 * idx}], {rb}")
    for idx, (ra, rb) in enumerate((("zmm1", "zmm17"), ("zmm5", "zmm21"), ("zmm9", "zmm25"), ("zmm13", "zmm29"))):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_R0A + 256 + 64 * idx}], {ra}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_R0B + 256 + 64 * idx}], {rb}")
    e(f"jmp {step0_lbl}")

    L.append(".p2align 5")
    L.append(f"{step_lbl}:")
    for idx, (ra, rb) in enumerate((("zmm0", "zmm16"), ("zmm4", "zmm20"), ("zmm8", "zmm24"), ("zmm12", "zmm28"))):
        e(f"vmovdqa32 {ra}, zmmword ptr [rsp + {F_R0A + 64 * idx}]")
        e(f"vmovdqa32 {rb}, zmmword ptr [rsp + {F_R0B + 64 * idx}]")
    for idx, (ra, rb) in enumerate((("zmm1", "zmm17"), ("zmm5", "zmm21"), ("zmm9", "zmm25"), ("zmm13", "zmm29"))):
        e(f"vmovdqa32 {ra}, zmmword ptr [rsp + {F_R0A + 256 + 64 * idx}]")
        e(f"vmovdqa32 {rb}, zmmword ptr [rsp + {F_R0B + 256 + 64 * idx}]")

    L.append(f"{step0_lbl}:")

    # Round 0 Col 0 & Half-Col 1 are live in registers; load Col 2 & Col 3.
    e(f"vmovdqa32 zmm2, zmmword ptr [rsp + {F_KPRE + 0}]")
    e("vmovdqa32 zmm18, zmm2")
    e(f"vmovdqa32 zmm6, zmmword ptr [rsp + {F_KPRE + 64}]")
    e("vmovdqa32 zmm22, zmm6")
    e(f"vmovdqa32 zmm10, zmmword ptr [rsp + {F_IV + 128}]")
    e("vmovdqa32 zmm26, zmm10")
    e(f"vmovdqa32 zmm14, zmmword ptr [rsp + {F_IV + 256}]")
    e("vmovdqa32 zmm30, zmm14")

    e(f"vmovdqa32 zmm3, zmmword ptr [rsp + {F_KPRE + 128}]")
    e("vmovdqa32 zmm19, zmm3")
    e(f"vmovdqa32 zmm7, zmmword ptr [rsp + {F_KPRE + 192}]")
    e("vmovdqa32 zmm23, zmm7")
    e(f"vmovdqa32 zmm11, zmmword ptr [rsp + {F_IV + 192}]")
    e("vmovdqa32 zmm27, zmm11")
    e(f"vmovdqa32 zmm15, zmmword ptr [rsp + {F_IV + 320}]")
    e("vmovdqa32 zmm31, zmm15")

    # Round 0 Col 2 & Col 3 half 1 (K26 / K37 already include b = K6 / K7!).
    e(f"vpaddd zmm2, zmm2, zmmword ptr [rsp + {F_MA + 64 * 4}]")
    e(f"vpaddd zmm18, zmm18, zmmword ptr [rsp + {F_MB + 64 * 4}]")
    e(f"vpaddd zmm3, zmm3, zmmword ptr [rsp + {F_MA + 64 * 6}]")
    e(f"vpaddd zmm19, zmm19, zmmword ptr [rsp + {F_MB + 64 * 6}]")
    e("vpxord zmm14, zmm14, zmm2")
    e("vpxord zmm30, zmm30, zmm18")
    e("vpxord zmm15, zmm15, zmm3")
    e("vpxord zmm31, zmm31, zmm19")
    e("vprord zmm14, zmm14, 16")
    e("vprord zmm30, zmm30, 16")
    e("vprord zmm15, zmm15, 16")
    e("vprord zmm31, zmm31, 16")
    e("vpaddd zmm10, zmm10, zmm14")
    e("vpaddd zmm26, zmm26, zmm30")
    e("vpaddd zmm11, zmm11, zmm15")
    e("vpaddd zmm27, zmm27, zmm31")
    e("vpxord zmm6, zmm6, zmm10")
    e("vpxord zmm22, zmm22, zmm26")
    e("vpxord zmm7, zmm7, zmm11")
    e("vpxord zmm23, zmm23, zmm27")
    e("vprord zmm6, zmm6, 12")
    e("vprord zmm22, zmm22, 12")
    e("vprord zmm7, zmm7, 12")
    e("vprord zmm23, zmm23, 12")

    # Half-Col 1 [a1, b1, c1, d1] and Col 0 [v0, v4, v8, v12] are already live in registers!
    cols123A = [("zmm1", "zmm5", "zmm9", "zmm13", 3), ("zmm2", "zmm6", "zmm10", "zmm14", 5), ("zmm3", "zmm7", "zmm11", "zmm15", 7)]
    cols123B = [("zmm17", "zmm21", "zmm25", "zmm29", 3), ("zmm18", "zmm22", "zmm26", "zmm30", 5), ("zmm19", "zmm23", "zmm27", "zmm31", 7)]
    for (aA, _, _, _, my), (aB, _, _, _, _) in zip(cols123A, cols123B):
        e(f"vpaddd {aA}, {aA}, zmmword ptr [rsp + {F_MA + 64 * my}]")
        e(f"vpaddd {aB}, {aB}, zmmword ptr [rsp + {F_MB + 64 * my}]")
    for (aA, bA, _, _, _), (aB, bB, _, _, _) in zip(cols123A, cols123B):
        e(f"vpaddd {aA}, {aA}, {bA}")
        e(f"vpaddd {aB}, {aB}, {bB}")
    for (aA, _, _, dA, _), (aB, _, _, dB, _) in zip(cols123A, cols123B):
        e(f"vpxord {dA}, {dA}, {aA}")
        e(f"vpxord {dB}, {dB}, {aB}")
    for (_, _, _, dA, _), (_, _, _, dB, _) in zip(cols123A, cols123B):
        e(f"vprord {dA}, {dA}, 8")
        e(f"vprord {dB}, {dB}, 8")
    for (_, _, cA, dA, _), (_, _, cB, dB, _) in zip(cols123A, cols123B):
        e(f"vpaddd {cA}, {cA}, {dA}")
        e(f"vpaddd {cB}, {cB}, {dB}")
    for (_, bA, cA, _, _), (_, bB, cB, _, _) in zip(cols123A, cols123B):
        e(f"vpxord {bA}, {bA}, {cA}")
        e(f"vpxord {bB}, {bB}, {cB}")
    for (_, bA, _, _, _), (_, bB, _, _, _) in zip(cols123A, cols123B):
        e(f"vprord {bA}, {bA}, 7")
        e(f"vprord {bB}, {bB}, 7")

    # Round 0 Diagonals + Rounds 1..6.
    _emit_avx512_x32_quad_step(e, DIAGS, SCHEDULE[0], 8, F_MA, F_MB, nwords)
    for r in range(1, 7):
        sched = SCHEDULE[r]
        _emit_avx512_x32_quad_step(e, COLS, sched, 0, F_MA, F_MB, nwords)
        _emit_avx512_x32_quad_step(e, DIAGS, sched, 8, F_MA, F_MB, nwords)

    for i in range(out_words):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
        e(f"vpxord zmm{16 + i}, zmm{16 + i}, zmm{24 + i}")
    e("dec r10d")
    e(f"jz {store_lbl}")
    for i in range(out_words):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * (4 + i)}], zmm{i}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 64 * (4 + i)}], zmm{16 + i}")
    # Preserve zmm4..5 / zmm20..21 for out_words in {5, 6} by picking the next dead register for the counter bump.
    ctr_a, ctr_b = {4: ("zmm4", "zmm20"), 5: ("zmm5", "zmm21"), 6: ("zmm6", "zmm22")}[out_words]
    e(f"vmovdqa32 {ctr_a}, zmmword ptr [rsp + {F_MA + 192}]")
    e(f"vmovdqa32 {ctr_b}, zmmword ptr [rsp + {F_MB + 192}]")
    e(f"vpaddd {ctr_a}, {ctr_a}, zmmword ptr [rsp + {F_ONE}]")
    e(f"vpaddd {ctr_b}, {ctr_b}, zmmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 192}], {ctr_a}")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 192}], {ctr_b}")
    e(f"jmp {step_lbl}")

    L.append(f"{store_lbl}:")

    if out_words == 4:
        L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm8", "zmm9", "zmm10", "zmm11"))
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm24", "zmm25", "zmm26", "zmm27"))
        for p in range(4):
            e(f"vmovdqu32 zmmword ptr [r8 + {64 * p}], zmm{p}")
        for p in range(4):
            e(f"vmovdqu32 zmmword ptr [r8 + {256 + 64 * p}], zmm{16 + p}")
    elif out_words == 5:
        emit_avx512_store16_20(e, L, ["zmm0", "zmm1", "zmm2", "zmm3"], "zmm4", (8, 9, 10, 11, 12), 0)
        emit_avx512_store16_20(e, L, ["zmm16", "zmm17", "zmm18", "zmm19"], "zmm20", (8, 9, 10, 11, 12), 320)
    else:
        emit_avx512_store16_24(e, L, ["zmm0", "zmm1", "zmm2", "zmm3"], "zmm4", "zmm5", (8, 9, 10, 11, 12, 13), 0)
        emit_avx512_store16_24(e, L, ["zmm16", "zmm17", "zmm18", "zmm19"], "zmm20", "zmm21", (8, 9, 10, 11, 12, 13), 384)

    e(f"add rdi, {32 * in_bytes}")
    e(f"add r8, {32 * out_bytes}")
    e("dec rsi")
    e(f"jnz {group_lbl}")

    e("vzeroupper")
    e("mov rsp, rbp")
    e("pop rbp")
    L.append(".cfi_def_cfa rsp, 8")
    L.append(".cfi_restore rbp")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def _emit_avx512_precompute_key(e, key_reg, f_key):
    """Precompute F_KEY[0..3] = key[0..3] + key[4..7] and F_KEY[4..7] = key[4..7]."""
    for col in range(4):
        e(f"vpbroadcastd zmm0, dword ptr [{key_reg} + {4 * col}]")
        e(f"vpbroadcastd zmm1, dword ptr [{key_reg} + {4 * (col + 4)}]")
        e("vpaddd zmm0, zmm0, zmm1")
        e(f"vmovdqa32 zmmword ptr [rsp + {f_key + 64 * col}], zmm0")
        e(f"vmovdqa32 zmmword ptr [rsp + {f_key + 64 * (col + 4)}], zmm1")


def _emit_avx512_hoist_c0_regs(e, msg_reg, f_key, f_iv, dst=("zmm27", "zmm28", "zmm29", "zmm30")):
    """Compute Round-0 Col 0 (m0, m1) once per 16-lane group directly into 4 live
    ZMM registers `dst = (v0, v4, v8, v12)` — zero stack spill/reload traffic."""
    r0, r4, r8, r12 = dst
    e(f"vpaddd {r0}, {msg_reg(0)}, zmmword ptr [rsp + {f_key}]")
    e(f"vprord {r12}, {r0}, 16")
    e(f"vpaddd {r8}, {r12}, zmmword ptr [rsp + {f_iv}]")
    e(f"vpxord {r4}, {r8}, zmmword ptr [rsp + {f_key + 256}]")
    e(f"vprord {r4}, {r4}, 12")
    e(f"vpaddd {r0}, {r0}, {msg_reg(1)}")
    e(f"vpaddd {r0}, {r0}, {r4}")
    e(f"vpxord {r12}, {r12}, {r0}")
    e(f"vprord {r12}, {r12}, 8")
    e(f"vpaddd {r8}, {r8}, {r12}")
    e(f"vpxord {r4}, {r4}, {r8}")
    e(f"vprord {r4}, {r4}, 7")


def _emit_avx512_r0_cols_reg_c0(e, msg_reg, f_key, f_iv, src=("zmm27", "zmm28", "zmm29", "zmm30")):
    """Round 0 column half for 16-lane AVX-512 reusing hoisted Col 0 from `src`."""
    r0, r4, r8, r12 = src
    e(f"vmovdqa32 zmm0, {r0}")
    e(f"vmovdqa32 zmm4, {r4}")
    e(f"vmovdqa32 zmm8, {r8}")
    e(f"vmovdqa32 zmm12, {r12}")
    for col in (1, 2, 3):
        e(f"vpaddd zmm{col}, {msg_reg(2 * col)}, zmmword ptr [rsp + {f_key + 64 * col}]")
    e("vprord zmm13, zmm1, 16")
    e(f"vpxord zmm14, zmm2, zmmword ptr [rsp + {f_iv + 256}]")
    e(f"vpxord zmm15, zmm3, zmmword ptr [rsp + {f_iv + 320}]")
    e("vprord zmm14, zmm14, 16")
    e("vprord zmm15, zmm15, 16")
    for col in (1, 2, 3):
        e(f"vpaddd zmm{8 + col}, zmm{12 + col}, zmmword ptr [rsp + {f_iv + 64 * col}]")
    for col in (1, 2, 3):
        e(f"vpxord zmm{4 + col}, zmm{8 + col}, zmmword ptr [rsp + {f_key + 64 * (4 + col)}]")
    for col in (1, 2, 3):
        e(f"vprord zmm{4 + col}, zmm{4 + col}, 12")
    for col in (1, 2, 3):
        e(f"vpaddd zmm{col}, zmm{col}, {msg_reg(2 * col + 1)}")
    for col in (1, 2, 3):
        e(f"vpaddd zmm{col}, zmm{col}, zmm{4 + col}")
    for col in (1, 2, 3):
        e(f"vpxord zmm{12 + col}, zmm{12 + col}, zmm{col}")
    for col in (1, 2, 3):
        e(f"vprord zmm{12 + col}, zmm{12 + col}, 8")
    for col in (1, 2, 3):
        e(f"vpaddd zmm{8 + col}, zmm{8 + col}, zmm{12 + col}")
    for col in (1, 2, 3):
        e(f"vpxord zmm{4 + col}, zmm{4 + col}, zmm{8 + col}")
    for col in (1, 2, 3):
        e(f"vprord zmm{4 + col}, zmm{4 + col}, 7")


def _emit_avx512_r0_cols_reg(e, msg_reg, f_key, f_iv):
    """Round 0 column half for 16-lane AVX-512 (messages in ZMM regs, F_KEY holding
    [k0+k4..k3+k7, k4..k7], F_IV holding [IV0..3, in_bytes, flags]). Eliminates
    all 16 state-init loads/zeroings, 4 key adds, and 2 zero-XORs per step."""
    for col in range(4):
        e(f"vpaddd zmm{col}, {msg_reg(2 * col)}, zmmword ptr [rsp + {f_key + 64 * col}]")
    e("vprord zmm12, zmm0, 16")
    e("vprord zmm13, zmm1, 16")
    e(f"vpxord zmm14, zmm2, zmmword ptr [rsp + {f_iv + 256}]")
    e(f"vpxord zmm15, zmm3, zmmword ptr [rsp + {f_iv + 320}]")
    e("vprord zmm14, zmm14, 16")
    e("vprord zmm15, zmm15, 16")
    for col in range(4):
        e(f"vpaddd zmm{8 + col}, zmm{12 + col}, zmmword ptr [rsp + {f_iv + 64 * col}]")
    for col in range(4):
        e(f"vpxord zmm{4 + col}, zmm{8 + col}, zmmword ptr [rsp + {f_key + 64 * (4 + col)}]")
    for col in range(4):
        e(f"vprord zmm{4 + col}, zmm{4 + col}, 12")
    # Half 2 (my = 1, 3, 5, 7 — all < 8 <= nwords)
    for col in range(4):
        e(f"vpaddd zmm{col}, zmm{col}, {msg_reg(2 * col + 1)}")
    for col in range(4):
        e(f"vpaddd zmm{col}, zmm{col}, zmm{4 + col}")
    for col in range(4):
        e(f"vpxord zmm{12 + col}, zmm{12 + col}, zmm{col}")
    for col in range(4):
        e(f"vprord zmm{12 + col}, zmm{12 + col}, 8")
    for col in range(4):
        e(f"vpaddd zmm{8 + col}, zmm{8 + col}, zmm{12 + col}")
    for col in range(4):
        e(f"vpxord zmm{4 + col}, zmm{4 + col}, zmm{8 + col}")
    for col in range(4):
        e(f"vprord zmm{4 + col}, zmm{4 + col}, 7")


def _emit_avx512_x32_r0_cols(e, f_ma, f_mb, f_key, f_iv):
    """Round 0 column half for 32-lane double-pumped AVX-512 (messages on stack at
    F_MA/F_MB, F_KEY holding [k0+k4..k3+k7, k4..k7], F_IV holding [IV0..3, in_bytes, flags])."""
    for col in range(4):
        mx = 2 * col
        e(f"vmovdqa32 zmm{col}, zmmword ptr [rsp + {f_key + 64 * col}]")
        e(f"vpaddd zmm{16 + col}, zmm{col}, zmmword ptr [rsp + {f_mb + 64 * mx}]")
        e(f"vpaddd zmm{col}, zmm{col}, zmmword ptr [rsp + {f_ma + 64 * mx}]")
    e("vprord zmm12, zmm0, 16")
    e("vprord zmm28, zmm16, 16")
    e("vprord zmm13, zmm1, 16")
    e("vprord zmm29, zmm17, 16")
    e(f"vmovdqa32 zmm14, zmmword ptr [rsp + {f_iv + 256}]")
    e("vpxord zmm30, zmm14, zmm18")
    e("vpxord zmm14, zmm14, zmm2")
    e(f"vmovdqa32 zmm15, zmmword ptr [rsp + {f_iv + 320}]")
    e("vpxord zmm31, zmm15, zmm19")
    e("vpxord zmm15, zmm15, zmm3")
    e("vprord zmm14, zmm14, 16")
    e("vprord zmm30, zmm30, 16")
    e("vprord zmm15, zmm15, 16")
    e("vprord zmm31, zmm31, 16")
    for col in range(4):
        e(f"vmovdqa32 zmm{8 + col}, zmmword ptr [rsp + {f_iv + 64 * col}]")
        e(f"vpaddd zmm{24 + col}, zmm{8 + col}, zmm{28 + col}")
        e(f"vpaddd zmm{8 + col}, zmm{8 + col}, zmm{12 + col}")
    for col in range(4):
        e(f"vmovdqa32 zmm{4 + col}, zmmword ptr [rsp + {f_key + 64 * (4 + col)}]")
        e(f"vpxord zmm{20 + col}, zmm{4 + col}, zmm{24 + col}")
        e(f"vpxord zmm{4 + col}, zmm{4 + col}, zmm{8 + col}")
    for col in range(4):
        e(f"vprord zmm{4 + col}, zmm{4 + col}, 12")
        e(f"vprord zmm{20 + col}, zmm{20 + col}, 12")
    # Half 2 (my = 1, 3, 5, 7)
    for col in range(4):
        my = 2 * col + 1
        e(f"vpaddd zmm{col}, zmm{col}, zmmword ptr [rsp + {f_ma + 64 * my}]")
        e(f"vpaddd zmm{16 + col}, zmm{16 + col}, zmmword ptr [rsp + {f_mb + 64 * my}]")
    for col in range(4):
        e(f"vpaddd zmm{col}, zmm{col}, zmm{4 + col}")
        e(f"vpaddd zmm{16 + col}, zmm{16 + col}, zmm{20 + col}")
    for col in range(4):
        e(f"vpxord zmm{12 + col}, zmm{12 + col}, zmm{col}")
        e(f"vpxord zmm{28 + col}, zmm{28 + col}, zmm{16 + col}")
    for col in range(4):
        e(f"vprord zmm{12 + col}, zmm{12 + col}, 8")
        e(f"vprord zmm{28 + col}, zmm{28 + col}, 8")
    for col in range(4):
        e(f"vpaddd zmm{8 + col}, zmm{8 + col}, zmm{12 + col}")
        e(f"vpaddd zmm{24 + col}, zmm{24 + col}, zmm{28 + col}")
    for col in range(4):
        e(f"vpxord zmm{4 + col}, zmm{4 + col}, zmm{8 + col}")
        e(f"vpxord zmm{20 + col}, zmm{20 + col}, zmm{24 + col}")
    for col in range(4):
        e(f"vprord zmm{4 + col}, zmm{4 + col}, 7")
        e(f"vprord zmm{20 + col}, zmm{20 + col}, 7")


def emit_avx512(name, nwords=8):
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    # m0..m7 in zmm16..23; ONE in zmm24; m8 in zmm25; m9 in zmm26.
    msg_reg = lambda idx: f"zmm{16 + idx}" if idx < 8 else f"zmm{17 + idx}"
    F_IV  = 0          # 6 x 64 B = 384 B (IV0..3, in_bytes, flags)
    F_KEY = 384        # 8 x 64 B = 512 B (k0+k4..k3+k7, k4..k7)
    FRAME = F_KEY + 512
    assert FRAME % 64 == 0 and FRAME < 4096

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    group_lbl = f".L_{name}_group"
    step_lbl = f".L_{name}_step"
    done_lbl = f".L_{name}_done"

    e("endbr64")
    e("test rsi, rsi")
    e(f"jz {done_lbl}")
    e("test r9d, r9d")
    e(f"jz {done_lbl}")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    e("and rsp, -64")
    e(f"sub rsp, {FRAME}")

    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vpbroadcastd zmm0, eax")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 64 * i}], zmm0")
    e(f"mov eax, {in_bytes}")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 256}], zmm0")
    e("vpbroadcastd zmm0, ecx")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 320}], zmm0")
    _emit_avx512_precompute_key(e, "rdx", F_KEY)

    e("mov eax, 1")
    e("vpbroadcastd zmm24, eax")

    L.append(".p2align 5")
    L.append(f"{group_lbl}:")

    if nwords == 8:
        for p in range(4):
            e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {128 * p}]")
            e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {128 * p + 64}]")
            e(f"vshufi32x4 zmm{16 + p}, zmm0, zmm1, 0x88")
            e(f"vshufi32x4 zmm{20 + p}, zmm0, zmm1, 0xdd")
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
        L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
    elif nwords == 9:
        emit_avx512_load16_36(e, L, 0, [f"zmm{16 + i}" for i in range(8)], "zmm25")
    else:
        emit_avx512_load16_40(e, L, 0, [f"zmm{16 + i}" for i in range(8)], "zmm25", "zmm26")

    _emit_avx512_hoist_c0_regs(e, msg_reg, F_KEY, F_IV)
    e("mov r10d, r9d")

    L.append(".p2align 5")
    L.append(f"{step_lbl}:")

    _emit_avx512_r0_cols_reg_c0(e, msg_reg, F_KEY, F_IV)

    for r in range(7):
        sched = SCHEDULE[r]
        halves = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in halves:
            cols = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, _, _, _, mx, _ in cols:
                if mx < nwords:
                    e(f"vpaddd {a}, {a}, {msg_reg(mx)}")
            for a, b, _, _, _, _ in cols:
                e(f"vpaddd {a}, {a}, {b}")
            for a, _, _, d, _, _ in cols:
                e(f"vpxord {d}, {d}, {a}")
            for _, _, _, d, _, _ in cols:
                e(f"vprord {d}, {d}, 16")
            for _, _, c, d, _, _ in cols:
                e(f"vpaddd {c}, {c}, {d}")
            for _, b, c, _, _, _ in cols:
                e(f"vpxord {b}, {b}, {c}")
            for _, b, _, _, _, _ in cols:
                e(f"vprord {b}, {b}, 12")

            for a, _, _, _, _, my in cols:
                if my < nwords:
                    e(f"vpaddd {a}, {a}, {msg_reg(my)}")
            for a, b, _, _, _, _ in cols:
                e(f"vpaddd {a}, {a}, {b}")
            for a, _, _, d, _, _ in cols:
                e(f"vpxord {d}, {d}, {a}")
            for _, _, _, d, _, _ in cols:
                e(f"vprord {d}, {d}, 8")
            for _, _, c, d, _, _ in cols:
                e(f"vpaddd {c}, {c}, {d}")
            for _, b, c, _, _, _ in cols:
                e(f"vpxord {b}, {b}, {c}")
            for _, b, _, _, _, _ in cols:
                e(f"vprord {b}, {b}, 7")

    for i in range(4):
        e(f"vpxord zmm{20 + i}, zmm{i}, zmm{8 + i}")
    if out_words >= 5:
        e("vpxord zmm25, zmm4, zmm12")
    if out_words == 6:
        e("vpxord zmm26, zmm5, zmm13")
    e("vpaddd zmm19, zmm19, zmm24")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    if out_words == 4:
        L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
        for p in range(4):
            e(f"vmovdqu32 zmmword ptr [r8 + {64 * p}], zmm{20 + p}")
    elif out_words == 5:
        emit_avx512_store16_20(e, L, ["zmm20", "zmm21", "zmm22", "zmm23"], "zmm25", (0, 1, 2, 3, 4), 0)
    else:
        emit_avx512_store16_24(e, L, ["zmm20", "zmm21", "zmm22", "zmm23"], "zmm25", "zmm26", (0, 1, 2, 3, 4, 5), 0)

    e(f"add rdi, {16 * in_bytes}")
    e(f"add r8, {16 * out_bytes}")
    e("dec rsi")
    e(f"jnz {group_lbl}")
    e("vzeroupper")
    e("mov rsp, rbp")
    e("pop rbp")
    L.append(".cfi_def_cfa rsp, 8")
    L.append(".cfi_restore rbp")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def emit_avx512_varlen(name, nwords=8):
    """Single-entry 16-lane AVX-512 variable-length chain kernel:
    - order == NULL: copies st==0 directly and counting-sorts nonzero steps (<= 64, n <= 128)
      into stack u64 order[] in LPT (descending) order.
    - order != NULL: reads n distinct LPT-ordered u64 indices from `order` (arbitrary steps > 0).
    - Keeps all 16 chains transposed in zmm16..23 (+ zmm27 for nwords==9) across the wave,
      refilling finished lanes in place via single-lane masked `vpbroadcastd zmm{k3}, [src]`.
    - Inline lone-outlier scalar drain when `next == nz` and `active_count == 1`.
    """
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    msg_reg = lambda idx: f"zmm{16 + idx}" if idx < 8 else f"zmm{19 + idx}"

    F_CNT = 0        # 65 x u32 -> 288 B (0..288)
    F_ORD = 320      # 128 x u64 = 1,024 B (320..1344)
    F_IDX = 1344     # 16 x u64 = 128 B (1344..1472) active caller indices
    F_IV  = 1472     # 6 x 64 B = 384 B (1472..1856) IV0..3, in_bytes, flags
    F_KEY = 1856     # 8 x 64 B = 512 B (1856..2368) [k0+k4..k3+k7, k4..k7]
    F_SPILL = 2368   # (nwords + 1) x 64 B: m[0..nwords] + rem (zmm25)
    F_SPILL_REM = F_SPILL + 64 * nwords
    F_SC  = F_SPILL_REM + 64    # 32/36/40 B lone-outlier scalar buffer (padded to 48 B if > 32)
    F_SCD = F_SC + (32 if nwords == 8 else 48)
    F_META = F_SCD + 16         # 64 B metadata: +0=flags, +4=acnt, +8=sc_rem, +16=sc_out_ptr, +24=ord_ptr
    V_FRAME = ((F_META + 64 + 63) // 64) * 64
    assert V_FRAME % 64 == 0 and V_FRAME < 4096

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    e("endbr64")
    e("mov eax, ecx")          # eax = n (low 32 bits of n_and_flags)
    e("test eax, eax")
    e(f"jz .L_{name}_ret0")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    for idx, reg in enumerate(("rbx", "r12", "r13", "r14", "r15"), start=1):
        e(f"push {reg}")
        L.append(f".cfi_offset {reg}, {-16 - 8 * idx}")
    e("and rsp, -64")
    e(f"sub rsp, {V_FRAME}")

    e("mov r12, rdi")
    e("mov r13, rsi")
    e("mov r14, r9")
    e("mov r15, r8")
    e("mov rbx, rcx")
    e("shr rbx, 32")           # ebx = root_flags
    e(f"mov dword ptr [rsp + {F_META}], ebx")
    e("mov r8d, eax")

    e("test rdx, rdx")
    e(f"jz .L_{name}_csort")
    e(f"mov qword ptr [rsp + {F_META + 24}], rdx")
    e(f"jmp .L_{name}_order_ready")

    L.append(f".L_{name}_csort:")
    e("vpxord zmm0, zmm0, zmm0")
    for off in (0, 64, 128, 192):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_CNT + off}], zmm0")
    e(f"mov dword ptr [rsp + {F_CNT + 256}], 0")

    e("mov edx, r8d")          # rdx = n (zero-extended)
    e("xor eax, eax")          # i = 0
    e("xor r8d, r8d")          # nz = 0
    e("xor r9d, r9d")          # max_st = 0
    L.append(f".L_{name}_p1:")
    e("mov ecx, dword ptr [r13 + rax*4]")
    e("test ecx, ecx")
    e(f"jnz .L_{name}_p1_nz")
    # st == 0: copy init[i][16..in_bytes] -> out[i]
    emit_mul_stride(e, "r10", "rax", in_bytes)
    e("vmovdqu xmm1, xmmword ptr [r12 + r10 + 16]")
    if out_words == 5:
        e("mov r11d, dword ptr [r12 + r10 + 32]")
    elif out_words == 6:
        e("mov r11, qword ptr [r12 + r10 + 32]")
    emit_mul_stride(e, "r10", "rax", out_bytes)
    e("vmovdqu xmmword ptr [r14 + r10], xmm1")
    if out_words == 5:
        e("mov dword ptr [r14 + r10 + 16], r11d")
    elif out_words == 6:
        e("mov qword ptr [r14 + r10 + 16], r11")
    e(f"jmp .L_{name}_p1_next")
    L.append(f".L_{name}_p1_nz:")
    e("inc r8d")
    e(f"mov r10d, dword ptr [rsp + {F_CNT} + rcx*4]")
    e("inc r10d")
    e(f"mov dword ptr [rsp + {F_CNT} + rcx*4], r10d")
    e("cmp ecx, r9d")
    e("cmova r9d, ecx")
    L.append(f".L_{name}_p1_next:")
    e("inc rax")
    e("cmp rax, rdx")
    e(f"jb .L_{name}_p1")

    e("test r8d, r8d")
    e(f"jz .L_{name}_done")

    e("xor eax, eax")
    e("mov ecx, r9d")
    L.append(f".L_{name}_pref:")
    e(f"mov r10d, dword ptr [rsp + {F_CNT} + rcx*4]")
    e(f"mov dword ptr [rsp + {F_CNT} + rcx*4], eax")
    e("add eax, r10d")
    e("dec ecx")
    e(f"jnz .L_{name}_pref")

    e("xor eax, eax")
    L.append(f".L_{name}_p2:")
    e("mov ecx, dword ptr [r13 + rax*4]")
    e("test ecx, ecx")
    e(f"jz .L_{name}_p2_next")
    e(f"mov r10d, dword ptr [rsp + {F_CNT} + rcx*4]")
    e("mov r11d, r10d")
    e("inc r11d")
    e(f"mov dword ptr [rsp + {F_CNT} + rcx*4], r11d")
    e(f"mov qword ptr [rsp + {F_ORD} + r10*8], rax")
    L.append(f".L_{name}_p2_next:")
    e("inc rax")
    e("cmp rax, rdx")
    e(f"jb .L_{name}_p2")

    e(f"lea rdx, [rsp + {F_ORD}]")
    e(f"mov qword ptr [rsp + {F_META + 24}], rdx")

    L.append(f".L_{name}_order_ready:")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vpbroadcastd zmm0, eax")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 64 * i}], zmm0")
    e(f"mov eax, {in_bytes}")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 256}], zmm0")
    e("vpbroadcastd zmm0, ebx")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 320}], zmm0")
    _emit_avx512_precompute_key(e, "r15", F_KEY)

    e("mov eax, 1")
    e("vpbroadcastd zmm24, eax")
    e("vpxord zmm26, zmm26, zmm26")
    e("vpxord zmm25, zmm25, zmm25")
    for w in range(nwords):
        rname = msg_reg(w)
        e(f"vpxord {rname}, {rname}, {rname}")

    e("mov r11d, 16")
    e("cmp r8d, r11d")
    e("cmovb r11d, r8d")
    e(f"mov dword ptr [rsp + {F_META + 4}], r11d")
    e(f"mov rdx, qword ptr [rsp + {F_META + 24}]")
    e("xor eax, eax")
    e("mov esi, 1")
    e("xor r10d, r10d")
    L.append(f".L_{name}_init_lane:")
    e("mov rcx, qword ptr [rdx + rax*8]")
    e(f"mov qword ptr [rsp + {F_IDX} + rax*8], rcx")
    e("mov r9d, dword ptr [r13 + rcx*4]")
    e("or r10d, esi")
    e("kmovw k3, esi")
    e("vpbroadcastd zmm25{k3}, r9d")
    emit_mul_stride(e, "rcx", "rcx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"vpbroadcastd {msg_reg(w)}{{k3}}, dword ptr [r12 + rcx + {4 * w}]")
    e("shl esi, 1")
    e("inc eax")
    e("cmp eax, r11d")
    e(f"jb .L_{name}_init_lane")
    e("kmovw k4, r10d")

    L.append(f".L_{name}_check_tail:")
    e("cmp r11d, r8d")
    e(f"jb .L_{name}_step")
    e(f"mov eax, dword ptr [rsp + {F_META + 4}]")
    e("cmp eax, 1")
    e(f"je .L_{name}_lone_scalar")

    L.append(".p2align 5")
    L.append(f".L_{name}_step:")
    _emit_avx512_r0_cols_reg(e, msg_reg, F_KEY, F_IV)

    for r in range(7):
        sched = SCHEDULE[r]
        halves = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in halves:
            cols = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, _, _, _, mx, _ in cols:
                if mx < nwords:
                    e(f"vpaddd {a}, {a}, {msg_reg(mx)}")
            for a, b, _, _, _, _ in cols:
                e(f"vpaddd {a}, {a}, {b}")
            for a, _, _, d, _, _ in cols:
                e(f"vpxord {d}, {d}, {a}")
            for _, _, _, d, _, _ in cols:
                e(f"vprord {d}, {d}, 16")
            for _, _, c, d, _, _ in cols:
                e(f"vpaddd {c}, {c}, {d}")
            for _, b, c, _, _, _ in cols:
                e(f"vpxord {b}, {b}, {c}")
            for _, b, _, _, _, _ in cols:
                e(f"vprord {b}, {b}, 12")
            for a, _, _, _, _, my in cols:
                if my < nwords:
                    e(f"vpaddd {a}, {a}, {msg_reg(my)}")
            for a, b, _, _, _, _ in cols:
                e(f"vpaddd {a}, {a}, {b}")
            for a, _, _, d, _, _ in cols:
                e(f"vpxord {d}, {d}, {a}")
            for _, _, _, d, _, _ in cols:
                e(f"vprord {d}, {d}, 8")
            for _, _, c, d, _, _ in cols:
                e(f"vpaddd {c}, {c}, {d}")
            for _, b, c, _, _, _ in cols:
                e(f"vpxord {b}, {b}, {c}")
            for _, b, _, _, _, _ in cols:
                e(f"vprord {b}, {b}, 7")

    for i in range(4):
        e(f"vpxord zmm{20 + i}{{k4}}, zmm{i}, zmm{8 + i}")
    if out_words >= 5:
        e("vpxord zmm27{k4}, zmm4, zmm12")
    if out_words == 6:
        e("vpxord zmm28{k4}, zmm5, zmm13")
    e("vpaddd zmm19{k4}, zmm19, zmm24")
    e("vpsubd zmm25{k4}, zmm25, zmm24")
    e("vpcmpeqd k2, zmm25, zmm26")
    e("kmovw eax, k2")
    e("and eax, r10d")
    e(f"jz .L_{name}_step")

    for w in range(out_words):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_SPILL + 64 * (4 + w)}], {msg_reg(4 + w)}")
    e(f"mov rbx, qword ptr [rsp + {F_META + 24}]")
    e("xor ecx, ecx")
    e("mov esi, 1")
    L.append(f".L_{name}_fin_loop:")
    e("test eax, 1")
    e(f"jz .L_{name}_fin_skip")
    e(f"mov rdx, qword ptr [rsp + {F_IDX} + rcx*8]")
    emit_mul_stride(e, "rdx", "rdx", out_bytes, tmp="r9")
    for w in range(out_words):
        e(f"mov r9d, dword ptr [rsp + {F_SPILL + 64 * (4 + w)} + rcx*4]")
        e(f"mov dword ptr [r14 + rdx + {4 * w}], r9d")
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_deact")
    e("mov rdx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {F_IDX} + rcx*8], rdx")
    e("mov r9d, dword ptr [r13 + rdx*4]")
    e("kmovw k3, esi")
    e("vpbroadcastd zmm25{k3}, r9d")
    emit_mul_stride(e, "rdx", "rdx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"vpbroadcastd {msg_reg(w)}{{k3}}, dword ptr [r12 + rdx + {4 * w}]")
    e(f"jmp .L_{name}_fin_skip")
    L.append(f".L_{name}_deact:")
    e("xor r10d, esi")
    e(f"mov r9d, dword ptr [rsp + {F_META + 4}]")
    e("dec r9d")
    e(f"mov dword ptr [rsp + {F_META + 4}], r9d")
    L.append(f".L_{name}_fin_skip:")
    e("shr eax, 1")
    e("shl esi, 1")
    e("inc ecx")
    e("test eax, eax")
    e(f"jnz .L_{name}_fin_loop")

    e("test r10d, r10d")
    e(f"jz .L_{name}_done")
    e("kmovw k4, r10d")
    e(f"jmp .L_{name}_check_tail")

    L.append(f".L_{name}_lone_scalar:")
    for w in range(nwords):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_SPILL + 64 * w}], {msg_reg(w)}")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_SPILL_REM}], zmm25")
    e("vzeroupper")
    e("xor ecx, ecx")
    L.append(f".L_{name}_find_lone:")
    e("test r10d, 1")
    e(f"jnz .L_{name}_found_lone")
    e("shr r10d, 1")
    e("inc ecx")
    e(f"jmp .L_{name}_find_lone")
    L.append(f".L_{name}_found_lone:")
    for w in range(nwords):
        e(f"mov eax, dword ptr [rsp + {F_SPILL + 64 * w} + rcx*4]")
        e(f"mov dword ptr [rsp + {F_SC + 4 * w}], eax")
    e(f"mov eax, dword ptr [rsp + {F_SPILL_REM} + rcx*4]")
    e(f"mov dword ptr [rsp + {F_META + 8}], eax")
    e(f"mov rax, qword ptr [rsp + {F_IDX} + rcx*8]")
    emit_mul_stride(e, "rax", "rax", out_bytes, tmp="rdx")
    e("add rax, r14")
    e(f"mov qword ptr [rsp + {F_META + 16}], rax")
    emit_inline_scalar_drain(L, name, F_SC, F_SCD, "r15", F_META, F_META + 8, F_META + 16, nwords=nwords)
    e(f"jmp .L_{name}_done_novzu")

    L.append(f".L_{name}_done:")
    e("vzeroupper")
    L.append(f".L_{name}_done_novzu:")
    e("lea rsp, [rbp - 40]")
    for reg in ("r15", "r14", "r13", "r12", "rbx"):
        e(f"pop {reg}")
        L.append(f".cfi_restore {reg}")
    e("pop rbp")
    L.append(".cfi_def_cfa rsp, 8")
    L.append(".cfi_restore rbp")
    L.append(f".L_{name}_ret0:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def emit_avx512_x32_varlen(name, nwords=8):
    """Single-entry 32-lane double-pumped (2x16) AVX-512 variable-length chain
    kernel for wide AVX-512 cores (Zen 5):
    - Phase 1: runs Group A (zmm0..15) and Group B (zmm16..31) in lockstep with
      zero state spills and L1-folded messages (F_MA / F_MB), refilling finished
      lanes in place from LPT-sorted `order[]`.
    - Phase 2: once one group empties (`next == nz`, <= 16 active chains left),
      drops seamlessly into an in-register 16-lane AVX-512 loop.
    - Phase 3: when `active == 1`, drains the lone outlier via inline scalar GPR.
    """
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    msg_reg = lambda idx: f"zmm{16 + idx}" if idx < 8 else f"zmm{19 + idx}"

    if nwords <= 9:
        F_CNT = 0                         # 65 x u32 -> 288 B (0..288)
        F_ORD = 320                       # 128 x u64 = 1,024 B (320..1344)
        F_IDXA = 1344                     # 16 x u64 = 128 B
        F_IDXB = 1472                     # 16 x u64 = 128 B
        F_IV = 1600                       # 7 x 64 B = 448 B: IV0..3, in_bytes, flags, ONE
        F_ONE = F_IV + 384
        F_KEY = 2048                      # 8 x 64 B = 512 B: [k0+k4..k3+k7, k4..k7]
        F_MA = 2560                       # nwords x 64 B
        F_MB = F_MA + 64 * nwords         # nwords x 64 B
        F_REMA = F_MB + 64 * nwords       # 64 B
        F_REMB = F_REMA + 64              # 64 B
        F_SC = F_REMB + 64                # 48 B lone-outlier scalar buffer
        F_SCD = F_SC + 48                 # 16 B
        F_META = F_SCD + 16               # 64 B: +0=flags, +4=acntA, +8=maskB, +12=acntB,
                                          #       +16=sc_rem, +24=ord_ptr, +32=sc_out_ptr, +40=finB
    else:
        # Share F_CNT (used strictly during csort before order_ready) with F_IV
        # (448 B >= 260 B, initialized in order_ready) so V_FRAME stays 3776 < 4096.
        F_ORD = 0                         # 128 x u64 = 1,024 B (0..1024)
        F_IDXA = 1024                     # 16 x u64 = 128 B
        F_IDXB = 1152                     # 16 x u64 = 128 B
        F_IV = 1280                       # 7 x 64 B = 448 B: IV0..3, in_bytes, flags, ONE
        F_CNT = F_IV                      # 65 x u32 = 260 B (disjoint lifetime from F_IV)
        F_ONE = F_IV + 384
        F_KEY = 1728                      # 8 x 64 B = 512 B
        F_MA = 2240                       # 10 x 64 B = 640 B
        F_MB = F_MA + 64 * nwords         # 10 x 64 B = 640 B
        F_REMA = F_MB + 64 * nwords       # 64 B
        F_REMB = F_REMA + 64              # 64 B
        F_SC = F_REMB + 64                # 48 B
        F_SCD = F_SC + 48                 # 16 B
        F_META = F_SCD + 16               # 64 B
    V_FRAME = ((F_META + 64 + 63) // 64) * 64
    assert V_FRAME % 64 == 0 and V_FRAME < 4096

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    e("endbr64")
    e("mov eax, ecx")
    e("test eax, eax")
    e(f"jz .L_{name}_ret0")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    for idx, reg in enumerate(("rbx", "r12", "r13", "r14", "r15"), start=1):
        e(f"push {reg}")
        L.append(f".cfi_offset {reg}, {-16 - 8 * idx}")
    e("and rsp, -64")
    e(f"sub rsp, {V_FRAME}")

    e("mov r12, rdi")
    e("mov r13, rsi")
    e("mov r14, r9")
    e("mov r15, r8")
    e("mov rbx, rcx")
    e("shr rbx, 32")
    e(f"mov dword ptr [rsp + {F_META}], ebx")
    e("mov r8d, eax")

    e("test rdx, rdx")
    e(f"jz .L_{name}_csort")
    e(f"mov qword ptr [rsp + {F_META + 24}], rdx")
    e(f"jmp .L_{name}_order_ready")

    L.append(f".L_{name}_csort:")
    e("vpxord zmm0, zmm0, zmm0")
    for off in (0, 64, 128, 192):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_CNT + off}], zmm0")
    e(f"mov dword ptr [rsp + {F_CNT + 256}], 0")

    e("mov edx, r8d")
    e("xor eax, eax")
    e("xor r8d, r8d")
    e("xor r9d, r9d")
    L.append(f".L_{name}_p1:")
    e("mov ecx, dword ptr [r13 + rax*4]")
    e("test ecx, ecx")
    e(f"jnz .L_{name}_p1_nz")
    emit_mul_stride(e, "r10", "rax", in_bytes)
    e("vmovdqu xmm1, xmmword ptr [r12 + r10 + 16]")
    if out_words == 5:
        e("mov r11d, dword ptr [r12 + r10 + 32]")
    elif out_words == 6:
        e("mov r11, qword ptr [r12 + r10 + 32]")
    emit_mul_stride(e, "r10", "rax", out_bytes)
    e("vmovdqu xmmword ptr [r14 + r10], xmm1")
    if out_words == 5:
        e("mov dword ptr [r14 + r10 + 16], r11d")
    elif out_words == 6:
        e("mov qword ptr [r14 + r10 + 16], r11")
    e(f"jmp .L_{name}_p1_next")
    L.append(f".L_{name}_p1_nz:")
    e("inc r8d")
    e(f"mov r10d, dword ptr [rsp + {F_CNT} + rcx*4]")
    e("inc r10d")
    e(f"mov dword ptr [rsp + {F_CNT} + rcx*4], r10d")
    e("cmp ecx, r9d")
    e("cmova r9d, ecx")
    L.append(f".L_{name}_p1_next:")
    e("inc rax")
    e("cmp rax, rdx")
    e(f"jb .L_{name}_p1")

    e("test r8d, r8d")
    e(f"jz .L_{name}_done")

    e("xor eax, eax")
    e("mov ecx, r9d")
    L.append(f".L_{name}_pref:")
    e(f"mov r10d, dword ptr [rsp + {F_CNT} + rcx*4]")
    e(f"mov dword ptr [rsp + {F_CNT} + rcx*4], eax")
    e("add eax, r10d")
    e("dec ecx")
    e(f"jnz .L_{name}_pref")

    e("xor eax, eax")
    L.append(f".L_{name}_p2:")
    e("mov ecx, dword ptr [r13 + rax*4]")
    e("test ecx, ecx")
    e(f"jz .L_{name}_p2_next")
    e(f"mov r10d, dword ptr [rsp + {F_CNT} + rcx*4]")
    e("mov r11d, r10d")
    e("inc r11d")
    e(f"mov dword ptr [rsp + {F_CNT} + rcx*4], r11d")
    e(f"mov qword ptr [rsp + {F_ORD} + r10*8], rax")
    L.append(f".L_{name}_p2_next:")
    e("inc rax")
    e("cmp rax, rdx")
    e(f"jb .L_{name}_p2")

    e(f"lea rdx, [rsp + {F_ORD}]")
    e(f"mov qword ptr [rsp + {F_META + 24}], rdx")

    L.append(f".L_{name}_order_ready:")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vpbroadcastd zmm0, eax")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 64 * i}], zmm0")
    e(f"mov eax, {in_bytes}")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 256}], zmm0")
    e("vpbroadcastd zmm0, ebx")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 320}], zmm0")
    e("mov eax, 1")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_ONE}], zmm0")
    _emit_avx512_precompute_key(e, "r15", F_KEY)

    # Zero F_MA, F_MB, F_REMA, F_REMB so inactive lanes hold deterministic zeros.
    e("vpxord zmm0, zmm0, zmm0")
    for w in range(nwords):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * w}], zmm0")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 64 * w}], zmm0")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_REMA}], zmm0")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_REMB}], zmm0")

    # Fill Group A (up to 16 chains from order[0..na]).
    e("mov r11d, 16")
    e("cmp r8d, r11d")
    e("cmovb r11d, r8d")
    e(f"mov dword ptr [rsp + {F_META + 4}], r11d")
    e(f"mov rbx, qword ptr [rsp + {F_META + 24}]")
    e("xor eax, eax")
    e("mov esi, 1")
    e("xor r10d, r10d")
    L.append(f".L_{name}_initA:")
    e("mov rcx, qword ptr [rbx + rax*8]")
    e(f"mov qword ptr [rsp + {F_IDXA} + rax*8], rcx")
    e("mov r9d, dword ptr [r13 + rcx*4]")
    e(f"mov dword ptr [rsp + {F_REMA} + rax*4], r9d")
    e("or r10d, esi")
    emit_mul_stride(e, "rcx", "rcx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"mov r9d, dword ptr [r12 + rcx + {4 * w}]")
        e(f"mov dword ptr [rsp + {F_MA + 64 * w} + rax*4], r9d")
    e("shl esi, 1")
    e("inc eax")
    e("cmp eax, r11d")
    e(f"jb .L_{name}_initA")

    # If nz <= 16, skip Phase 1 and enter Phase 2 (16-lane in-register loop) directly.
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_enter_p2")

    # Fill Group B (nb = min(16, nz - 16) chains from order[16..16+nb]).
    e("mov edx, r8d")
    e("sub edx, r11d")
    e("mov ecx, 16")
    e("cmp edx, ecx")
    e("cmova edx, ecx")
    e(f"mov dword ptr [rsp + {F_META + 12}], edx")
    e("xor eax, eax")
    e("mov esi, 1")
    e("xor edi, edi")
    L.append(f".L_{name}_initB:")
    e("mov rcx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {F_IDXB} + rax*8], rcx")
    e("mov r9d, dword ptr [r13 + rcx*4]")
    e(f"mov dword ptr [rsp + {F_REMB} + rax*4], r9d")
    e("or edi, esi")
    emit_mul_stride(e, "rcx", "rcx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"mov r9d, dword ptr [r12 + rcx + {4 * w}]")
        e(f"mov dword ptr [rsp + {F_MB + 64 * w} + rax*4], r9d")
    e("shl esi, 1")
    e("inc eax")
    e("cmp eax, edx")
    e(f"jb .L_{name}_initB")
    e(f"mov dword ptr [rsp + {F_META + 8}], edi")

    # Phase 1: 32-lane double-pumped lockstep step loop (maskA != 0 && maskB != 0).
    L.append(".p2align 5")
    L.append(f".L_{name}_step32:")
    _emit_avx512_x32_r0_cols(e, F_MA, F_MB, F_KEY, F_IV)

    for r in range(7):
        sched = SCHEDULE[r]
        if r > 0:
            _emit_avx512_x32_quad_step(e, COLS, sched, 0, F_MA, F_MB, nwords)
        _emit_avx512_x32_quad_step(e, DIAGS, sched, 8, F_MA, F_MB, nwords)

    for i in range(out_words):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
        e(f"vpxord zmm{16 + i}, zmm{16 + i}, zmm{24 + i}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * (4 + i)}], zmm{i}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 64 * (4 + i)}], zmm{16 + i}")
    e(f"vmovdqa32 zmm0, zmmword ptr [rsp + {F_MA + 192}]")
    e(f"vmovdqa32 zmm16, zmmword ptr [rsp + {F_MB + 192}]")
    e(f"vpaddd zmm0, zmm0, zmmword ptr [rsp + {F_ONE}]")
    e(f"vpaddd zmm16, zmm16, zmmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 192}], zmm0")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 192}], zmm16")

    e(f"vmovdqa32 zmm1, zmmword ptr [rsp + {F_REMA}]")
    e(f"vmovdqa32 zmm17, zmmword ptr [rsp + {F_REMB}]")
    e(f"vpsubd zmm1, zmm1, zmmword ptr [rsp + {F_ONE}]")
    e(f"vpsubd zmm17, zmm17, zmmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_REMA}], zmm1")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_REMB}], zmm17")

    e("vpxord zmm2, zmm2, zmm2")
    e("vpcmpeqd k2, zmm1, zmm2")
    e("vpcmpeqd k3, zmm17, zmm2")
    e("kmovw eax, k2")
    e("and eax, r10d")
    e("kmovw edx, k3")
    e(f"and edx, dword ptr [rsp + {F_META + 8}]")
    e("mov ecx, eax")
    e("or ecx, edx")
    e(f"jz .L_{name}_step32")

    e(f"mov dword ptr [rsp + {F_META + 40}], edx")
    e(f"mov rbx, qword ptr [rsp + {F_META + 24}]")

    # Drain & refill Group A if finA != 0.
    e("test eax, eax")
    e(f"jz .L_{name}_chk_finB")
    e("xor ecx, ecx")
    e("mov esi, 1")
    L.append(f".L_{name}_finA_loop:")
    e("test eax, 1")
    e(f"jz .L_{name}_finA_skip")
    e(f"mov rdx, qword ptr [rsp + {F_IDXA} + rcx*8]")
    emit_mul_stride(e, "rdx", "rdx", out_bytes, tmp="r9")
    for w in range(out_words):
        e(f"mov r9d, dword ptr [rsp + {F_MA + 64 * (4 + w)} + rcx*4]")
        e(f"mov dword ptr [r14 + rdx + {4 * w}], r9d")
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_deactA")
    e("mov rdx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {F_IDXA} + rcx*8], rdx")
    e("mov r9d, dword ptr [r13 + rdx*4]")
    e(f"mov dword ptr [rsp + {F_REMA} + rcx*4], r9d")
    emit_mul_stride(e, "rdx", "rdx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"mov r9d, dword ptr [r12 + rdx + {4 * w}]")
        e(f"mov dword ptr [rsp + {F_MA + 64 * w} + rcx*4], r9d")
    e(f"jmp .L_{name}_finA_skip")
    L.append(f".L_{name}_deactA:")
    e("xor r10d, esi")
    e(f"mov r9d, dword ptr [rsp + {F_META + 4}]")
    e("dec r9d")
    e(f"mov dword ptr [rsp + {F_META + 4}], r9d")
    L.append(f".L_{name}_finA_skip:")
    e("shr eax, 1")
    e("shl esi, 1")
    e("inc ecx")
    e("test eax, eax")
    e(f"jnz .L_{name}_finA_loop")

    # Drain & refill Group B if finB != 0.
    L.append(f".L_{name}_chk_finB:")
    e(f"mov eax, dword ptr [rsp + {F_META + 40}]")
    e("test eax, eax")
    e(f"jz .L_{name}_after_fin")
    e("xor ecx, ecx")
    e("mov esi, 1")
    L.append(f".L_{name}_finB_loop:")
    e("test eax, 1")
    e(f"jz .L_{name}_finB_skip")
    e(f"mov rdx, qword ptr [rsp + {F_IDXB} + rcx*8]")
    emit_mul_stride(e, "rdx", "rdx", out_bytes, tmp="r9")
    for w in range(out_words):
        e(f"mov r9d, dword ptr [rsp + {F_MB + 64 * (4 + w)} + rcx*4]")
        e(f"mov dword ptr [r14 + rdx + {4 * w}], r9d")
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_deactB")
    e("mov rdx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {F_IDXB} + rcx*8], rdx")
    e("mov r9d, dword ptr [r13 + rdx*4]")
    e(f"mov dword ptr [rsp + {F_REMB} + rcx*4], r9d")
    emit_mul_stride(e, "rdx", "rdx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"mov r9d, dword ptr [r12 + rdx + {4 * w}]")
        e(f"mov dword ptr [rsp + {F_MB + 64 * w} + rcx*4], r9d")
    e(f"jmp .L_{name}_finB_skip")
    L.append(f".L_{name}_deactB:")
    e(f"mov r9d, dword ptr [rsp + {F_META + 8}]")
    e("xor r9d, esi")
    e(f"mov dword ptr [rsp + {F_META + 8}], r9d")
    e(f"mov r9d, dword ptr [rsp + {F_META + 12}]")
    e("dec r9d")
    e(f"mov dword ptr [rsp + {F_META + 12}], r9d")
    L.append(f".L_{name}_finB_skip:")
    e("shr eax, 1")
    e("shl esi, 1")
    e("inc ecx")
    e("test eax, eax")
    e(f"jnz .L_{name}_finB_loop")

    L.append(f".L_{name}_after_fin:")
    e(f"mov edi, dword ptr [rsp + {F_META + 8}]")
    e("test r10d, r10d")
    e(f"jz .L_{name}_chk_onlyB")
    e("test edi, edi")
    e(f"jnz .L_{name}_step32")
    e(f"jmp .L_{name}_enter_p2")

    L.append(f".L_{name}_chk_onlyB:")
    e("test edi, edi")
    e(f"jz .L_{name}_done")
    # Only Group B remains active: move Group B state into Group A slots.
    for w in range(nwords):
        e(f"vmovdqa32 zmm0, zmmword ptr [rsp + {F_MB + 64 * w}]")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * w}], zmm0")
    e(f"vmovdqa32 zmm0, zmmword ptr [rsp + {F_REMB}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_REMA}], zmm0")
    for off in (0, 64):
        e(f"vmovdqa32 zmm0, zmmword ptr [rsp + {F_IDXB + off}]")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IDXA + off}], zmm0")
    e("mov r10d, edi")
    e(f"mov eax, dword ptr [rsp + {F_META + 12}]")
    e(f"mov dword ptr [rsp + {F_META + 4}], eax")

    # Phase 2: <= 16 active chains in Group A, next == nz (no refills needed).
    L.append(f".L_{name}_enter_p2:")
    e(f"mov eax, dword ptr [rsp + {F_META + 4}]")
    e("cmp eax, 1")
    e(f"je .L_{name}_lone_scalar_mem")

    for w in range(nwords):
        e(f"vmovdqa32 {msg_reg(w)}, zmmword ptr [rsp + {F_MA + 64 * w}]")
    e(f"vmovdqa32 zmm25, zmmword ptr [rsp + {F_REMA}]")
    e(f"vmovdqa32 zmm24, zmmword ptr [rsp + {F_ONE}]")
    e("vpxord zmm26, zmm26, zmm26")
    e("kmovw k4, r10d")
    if nwords == 8:
        p2_c0 = ("zmm27", "zmm28", "zmm29", "zmm30")
        _emit_avx512_hoist_c0_regs(e, msg_reg, F_KEY, F_IV, dst=p2_c0)
    elif nwords == 9:
        p2_c0 = ("zmm28", "zmm29", "zmm30", "zmm31")
        _emit_avx512_hoist_c0_regs(e, msg_reg, F_KEY, F_IV, dst=p2_c0)

    L.append(".p2align 5")
    L.append(f".L_{name}_step16:")
    if nwords == 8:
        _emit_avx512_r0_cols_reg_c0(e, msg_reg, F_KEY, F_IV, src=p2_c0)
    elif nwords == 9:
        _emit_avx512_r0_cols_reg_c0(e, msg_reg, F_KEY, F_IV, src=p2_c0)
    else:
        _emit_avx512_r0_cols_reg(e, msg_reg, F_KEY, F_IV)

    for r in range(7):
        sched = SCHEDULE[r]
        halves = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in halves:
            cols = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, _, _, _, mx, _ in cols:
                if mx < nwords:
                    e(f"vpaddd {a}, {a}, {msg_reg(mx)}")
            for a, b, _, _, _, _ in cols:
                e(f"vpaddd {a}, {a}, {b}")
            for a, _, _, d, _, _ in cols:
                e(f"vpxord {d}, {d}, {a}")
            for _, _, _, d, _, _ in cols:
                e(f"vprord {d}, {d}, 16")
            for _, _, c, d, _, _ in cols:
                e(f"vpaddd {c}, {c}, {d}")
            for _, b, c, _, _, _ in cols:
                e(f"vpxord {b}, {b}, {c}")
            for _, b, _, _, _, _ in cols:
                e(f"vprord {b}, {b}, 12")
            for a, _, _, _, _, my in cols:
                if my < nwords:
                    e(f"vpaddd {a}, {a}, {msg_reg(my)}")
            for a, b, _, _, _, _ in cols:
                e(f"vpaddd {a}, {a}, {b}")
            for a, _, _, d, _, _ in cols:
                e(f"vpxord {d}, {d}, {a}")
            for _, _, _, d, _, _ in cols:
                e(f"vprord {d}, {d}, 8")
            for _, _, c, d, _, _ in cols:
                e(f"vpaddd {c}, {c}, {d}")
            for _, b, c, _, _, _ in cols:
                e(f"vpxord {b}, {b}, {c}")
            for _, b, _, _, _, _ in cols:
                e(f"vprord {b}, {b}, 7")

    for i in range(4):
        e(f"vpxord zmm{20 + i}{{k4}}, zmm{i}, zmm{8 + i}")
    if out_words >= 5:
        e("vpxord zmm27{k4}, zmm4, zmm12")
    if out_words == 6:
        e("vpxord zmm28{k4}, zmm5, zmm13")
    e("vpaddd zmm19{k4}, zmm19, zmm24")
    e("vpsubd zmm25{k4}, zmm25, zmm24")
    e("vpcmpeqd k2, zmm25, zmm26")
    e("kmovw eax, k2")
    e("and eax, r10d")
    e(f"jz .L_{name}_step16")

    for w in range(out_words):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * (4 + w)}], {msg_reg(4 + w)}")
    e("xor ecx, ecx")
    e("mov esi, 1")
    L.append(f".L_{name}_p2_fin:")
    e("test eax, 1")
    e(f"jz .L_{name}_p2_skip")
    e(f"mov rdx, qword ptr [rsp + {F_IDXA} + rcx*8]")
    emit_mul_stride(e, "rdx", "rdx", out_bytes, tmp="r9")
    for w in range(out_words):
        e(f"mov r9d, dword ptr [rsp + {F_MA + 64 * (4 + w)} + rcx*4]")
        e(f"mov dword ptr [r14 + rdx + {4 * w}], r9d")
    e("xor r10d, esi")
    e(f"mov r9d, dword ptr [rsp + {F_META + 4}]")
    e("dec r9d")
    e(f"mov dword ptr [rsp + {F_META + 4}], r9d")
    L.append(f".L_{name}_p2_skip:")
    e("shr eax, 1")
    e("shl esi, 1")
    e("inc ecx")
    e("test eax, eax")
    e(f"jnz .L_{name}_p2_fin")

    e("test r10d, r10d")
    e(f"jz .L_{name}_done")
    e("kmovw k4, r10d")
    e(f"mov eax, dword ptr [rsp + {F_META + 4}]")
    e("cmp eax, 1")
    e(f"jne .L_{name}_step16")

    # Spill in-register Phase-2 state back to F_MA/F_REMA and enter inline scalar drain.
    for w in range(nwords):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * w}], {msg_reg(w)}")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_REMA}], zmm25")

    L.append(f".L_{name}_lone_scalar_mem:")
    e("vzeroupper")
    e("xor ecx, ecx")
    L.append(f".L_{name}_find_lone:")
    e("test r10d, 1")
    e(f"jnz .L_{name}_found_lone")
    e("shr r10d, 1")
    e("inc ecx")
    e(f"jmp .L_{name}_find_lone")
    L.append(f".L_{name}_found_lone:")
    for w in range(nwords):
        e(f"mov eax, dword ptr [rsp + {F_MA + 64 * w} + rcx*4]")
        e(f"mov dword ptr [rsp + {F_SC + 4 * w}], eax")
    e(f"mov eax, dword ptr [rsp + {F_REMA} + rcx*4]")
    e(f"mov dword ptr [rsp + {F_META + 16}], eax")
    e(f"mov rax, qword ptr [rsp + {F_IDXA} + rcx*8]")
    emit_mul_stride(e, "rax", "rax", out_bytes, tmp="rdx")
    e("add rax, r14")
    e(f"mov qword ptr [rsp + {F_META + 32}], rax")
    emit_inline_scalar_drain(L, name, F_SC, F_SCD, "r15", F_META, F_META + 16, F_META + 32, nwords=nwords)
    e(f"jmp .L_{name}_done_novzu")

    L.append(f".L_{name}_done:")
    e("vzeroupper")
    L.append(f".L_{name}_done_novzu:")
    e("lea rsp, [rbp - 40]")
    for reg in ("r15", "r14", "r13", "r12", "rbx"):
        e(f"pop {reg}")
        L.append(f".cfi_restore {reg}")
    e("pop rbp")
    L.append(".cfi_def_cfa rsp, 8")
    L.append(".cfi_restore rbp")
    L.append(f".L_{name}_ret0:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def emit_avx2(name, nwords=8):
    """8-lane AVX2 fused multi-step hash-chain kernel with hoisted Round-0 Col 0 and Half-Col 1."""
    assert nwords == 8
    in_bytes = 32
    out_bytes = 16
    F_MSG = 0
    F_D = 256
    F_ONE = F_D + 128
    F_KEY = F_ONE + 32
    F_IV = F_KEY + 256
    F_R0 = F_IV + 192
    F_K26 = F_R0 + 256
    F_SCR = F_K26 + 64
    FRAME = F_SCR + 32
    assert FRAME % 32 == 0 and FRAME < 4096

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    group_lbl = f".L_{name}_group"
    step_lbl = f".L_{name}_step"
    done_lbl = f".L_{name}_done"

    e("endbr64")
    e("test rsi, rsi")
    e(f"jz {done_lbl}")
    e("test r9d, r9d")
    e(f"jz {done_lbl}")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    e("and rsp, -32")
    e(f"sub rsp, {FRAME}")

    e(f"movabs rax, {ROT16_LO}")
    e(f"mov qword ptr [rsp + {F_SCR}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 16}], rax")
    e(f"movabs rax, {ROT16_HI}")
    e(f"mov qword ptr [rsp + {F_SCR + 8}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 24}], rax")
    e(f"vmovdqa ymm13, ymmword ptr [rsp + {F_SCR}]")

    e(f"movabs rax, {ROT8_LO}")
    e(f"mov qword ptr [rsp + {F_SCR}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 16}], rax")
    e(f"movabs rax, {ROT8_HI}")
    e(f"mov qword ptr [rsp + {F_SCR + 8}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 24}], rax")
    e(f"vmovdqa ymm14, ymmword ptr [rsp + {F_SCR}]")

    e("mov eax, 1")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_ONE}], ymm12")

    for i in range(8):
        e(f"vpbroadcastd ymm{i}, dword ptr [rdx + {4 * i}]")
        e(f"vmovdqa ymmword ptr [rsp + {F_KEY + 32 * i}], ymm{i}")
    e("vpaddd ymm12, ymm2, ymm6")
    e(f"vmovdqa ymmword ptr [rsp + {F_K26}], ymm12")
    e("vpaddd ymm12, ymm3, ymm7")
    e(f"vmovdqa ymmword ptr [rsp + {F_K26 + 32}], ymm12")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vmovd xmm12, eax")
        e("vpbroadcastd ymm12, xmm12")
        e(f"vmovdqa ymmword ptr [rsp + {F_IV + 32 * i}], ymm12")
    e(f"mov eax, {in_bytes}")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_IV + 128}], ymm12")
    e("vmovd xmm12, ecx")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_IV + 160}], ymm12")

    L.append(".p2align 5")
    L.append(f"{group_lbl}:")
    for p in range(4):
        e(f"vmovdqu ymm8, ymmword ptr [rdi + {64 * p}]")
        e(f"vmovdqu ymm9, ymmword ptr [rdi + {64 * p + 32}]")
        e(f"vperm2i128 ymm{p}, ymm8, ymm9, 0x20")
        e(f"vperm2i128 ymm{4 + p}, ymm8, ymm9, 0x31")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * i}], ymm{i}")
    L.extend(transpose4x4("ymm4", "ymm5", "ymm6", "ymm7", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{4 + i}")

    e(f"vmovdqa ymm0, ymmword ptr [rsp + {F_KEY}]")
    e(f"vmovdqa ymm4, ymmword ptr [rsp + {F_KEY + 128}]")
    e(f"vmovdqa ymm8, ymmword ptr [rsp + {F_IV}]")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_MSG}]")
    e("vpaddd ymm0, ymm0, ymm4")
    e("vpshufb ymm12, ymm0, ymm13")
    e("vpaddd ymm8, ymm8, ymm12")
    e("vpxor ymm4, ymm4, ymm8")
    e("vpsrld ymm15, ymm4, 12")
    e("vpslld ymm4, ymm4, 20")
    e("vpor ymm4, ymm4, ymm15")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_MSG + 32}]")
    e("vpaddd ymm0, ymm0, ymm4")
    e("vpxor ymm12, ymm12, ymm0")
    e("vpshufb ymm12, ymm12, ymm14")
    e("vpaddd ymm8, ymm8, ymm12")
    e("vpxor ymm4, ymm4, ymm8")
    e("vpsrld ymm15, ymm4, 7")
    e("vpslld ymm4, ymm4, 25")
    e("vpor ymm4, ymm4, ymm15")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0}], ymm0")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 32}], ymm4")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 64}], ymm8")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 96}], ymm12")

    e(f"vmovdqa ymm1, ymmword ptr [rsp + {F_KEY + 32}]")
    e(f"vmovdqa ymm5, ymmword ptr [rsp + {F_KEY + 160}]")
    e(f"vmovdqa ymm9, ymmword ptr [rsp + {F_IV + 32}]")
    e(f"vpaddd ymm1, ymm1, ymmword ptr [rsp + {F_MSG + 64}]")
    e("vpaddd ymm1, ymm1, ymm5")
    e("vpshufb ymm12, ymm1, ymm13")
    e("vpaddd ymm9, ymm9, ymm12")
    e("vpxor ymm5, ymm5, ymm9")
    e("vpsrld ymm15, ymm5, 12")
    e("vpslld ymm5, ymm5, 20")
    e("vpor ymm5, ymm5, ymm15")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 128}], ymm1")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 160}], ymm5")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 192}], ymm9")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 224}], ymm12")

    e("mov r10d, r9d")
    L.append(".p2align 5")
    L.append(f"{step_lbl}:")
    e(f"vmovdqa ymm1, ymmword ptr [rsp + {F_R0 + 128}]")
    e(f"vmovdqa ymm5, ymmword ptr [rsp + {F_R0 + 160}]")
    e(f"vmovdqa ymm9, ymmword ptr [rsp + {F_R0 + 192}]")
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {F_R0 + 224}]")
    e(f"vpaddd ymm1, ymm1, ymmword ptr [rsp + {F_MSG + 96}]")
    e("vpaddd ymm1, ymm1, ymm5")
    e("vpxor ymm12, ymm12, ymm1")
    e("vpshufb ymm12, ymm12, ymm14")
    e("vpaddd ymm9, ymm9, ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 32}], ymm12")
    e("vpxor ymm5, ymm5, ymm9")
    e("vpsrld ymm15, ymm5, 7")
    e("vpslld ymm5, ymm5, 25")
    e("vpor ymm5, ymm5, ymm15")

    for col_i, (ai, bi, ci, di, k26_off, mx, my) in enumerate((
        (2, 6, 10, 14, F_K26, 4, 5),
        (3, 7, 11, 15, F_K26 + 32, 6, 7),
    )):
        a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
        doff = F_D + 32 * (di - 12)
        e(f"vmovdqa {a}, ymmword ptr [rsp + {k26_off}]")
        e(f"vmovdqa {b}, ymmword ptr [rsp + {F_KEY + 32 * bi}]")
        e(f"vmovdqa {c}, ymmword ptr [rsp + {F_IV + 32 * (ci - 8)}]")
        e(f"vmovdqa ymm12, ymmword ptr [rsp + {F_IV + 128 + 32 * col_i}]")
        e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * mx}]")
        e(f"vpxor ymm12, ymm12, {a}")
        e("vpshufb ymm12, ymm12, ymm13")
        e(f"vpaddd {c}, {c}, ymm12")
        e(f"vpxor {b}, {b}, {c}")
        e(f"vpsrld ymm15, {b}, 12")
        e(f"vpslld {b}, {b}, 20")
        e(f"vpor {b}, {b}, ymm15")
        e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * my}]")
        e(f"vpaddd {a}, {a}, {b}")
        e(f"vpxor ymm12, ymm12, {a}")
        e("vpshufb ymm12, ymm12, ymm14")
        e(f"vpaddd {c}, {c}, ymm12")
        e(f"vmovdqa ymmword ptr [rsp + {doff}], ymm12")
        e(f"vpxor {b}, {b}, {c}")
        e(f"vpsrld ymm15, {b}, 7")
        e(f"vpslld {b}, {b}, 25")
        e(f"vpor {b}, {b}, ymm15")

    e(f"vmovdqa ymm0, ymmword ptr [rsp + {F_R0}]")
    e(f"vmovdqa ymm4, ymmword ptr [rsp + {F_R0 + 32}]")
    e(f"vmovdqa ymm8, ymmword ptr [rsp + {F_R0 + 64}]")
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {F_R0 + 96}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_D}], ymm12")

    for r in range(7):
        sched = SCHEDULE[r]
        phases = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in phases:
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
                doff = F_D + 32 * (di - 12)
                mx, my = sched[base + k], sched[base + k + 1]
                e(f"vmovdqa ymm12, ymmword ptr [rsp + {doff}]")
                if mx < nwords:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * mx}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm13")
                e(f"vpaddd {c}, {c}, ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 12")
                e(f"vpslld {b}, {b}, 20")
                e(f"vpor {b}, {b}, ymm15")
                if my < nwords:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * my}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm14")
                e(f"vpaddd {c}, {c}, ymm12")
                if not (r == 6 and base == 8):
                    e(f"vmovdqa ymmword ptr [rsp + {doff}], ymm12")
                    e(f"vpxor {b}, {b}, {c}")
                    e(f"vpsrld ymm15, {b}, 7")
                    e(f"vpslld {b}, {b}, 25")
                    e(f"vpor {b}, {b}, ymm15")

    for i in range(4):
        e(f"vpxor ymm{i}, ymm{i}, ymm{8 + i}")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{i}")
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {F_MSG + 96}]")
    e(f"vpaddd ymm12, ymm12, ymmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm12")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for p in range(4):
        e(f"vmovdqu ymmword ptr [r8 + {32 * p}], ymm{p}")

    e(f"add rdi, {8 * in_bytes}")
    e(f"add r8, {8 * out_bytes}")
    e("dec rsi")
    e(f"jnz {group_lbl}")

    e("vzeroupper")
    e("mov rsp, rbp")
    e("pop rbp")
    L.append(".cfi_def_cfa rsp, 8")
    L.append(".cfi_restore rbp")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def emit_avx2_p9(name, nwords=8):
    """9-lane (8 AVX2 + 1 GPR scalar) hybrid fused multi-step hash-chain kernel (#644).

    Interleaves one Round-0-hoisted GPR scalar lane inside the 8-lane AVX2 step loop,
    utilizing idle integer ALU ports alongside AVX2 FP pipes (+12.5% lane capacity,
    measured -8.4% to -9.5% latency per chain-step on AMD EPYC 7443 Zen 3).
    """
    assert nwords == 8
    in_bytes = 32
    out_bytes = 16
    lanes = 9
    F_MSG = 0
    F_D = 256
    F_ONE = F_D + 128
    F_KEY = F_ONE + 32          # 8 x 32 B: pre-broadcasted key[0..7]
    F_IV = F_KEY + 256          # 6 x 32 B: pre-broadcasted IV0..3, in_bytes, flags
    F_R0 = F_IV + 192           # 8 x 32 B: hoisted Round-0 [v0,v4,v8,v12, a1,b1,c1,d1]
    F_K26 = F_R0 + 256          # 2 x 32 B: pre-computed key[2]+key[6], key[3]+key[7]
    F_SCR = F_K26 + 64          # 32 B
    F_SC = F_SCR + 32           # 32 B: scalar lane 8 chain slot
    F_SCD = F_SC + 32           # 16 B: scalar d0..d3
    F_SR0 = F_SCD + 16          # 32 B: scalar hoisted Round-0 Col 0 + Half-Col 1
    F_SAVED = F_SR0 + 32        # +0=init, +8=groups, +16=out, +24=steps, +28=flags, +32=step_rem
    FRAME = ((F_SAVED + 64 + 31) // 32) * 32
    assert FRAME % 32 == 0 and FRAME < 4096

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    group_lbl = f".L_{name}_group"
    step_lbl = f".L_{name}_step"
    done_lbl = f".L_{name}_done"

    e("endbr64")
    e("test rsi, rsi")
    e(f"jz {done_lbl}")
    e("test r9d, r9d")
    e(f"jz {done_lbl}")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    for idx, reg in enumerate(("rbx", "r12", "r13", "r14", "r15"), start=1):
        e(f"push {reg}")
        L.append(f".cfi_offset {reg}, {-16 - 8 * idx}")
    e("and rsp, -32")
    e(f"sub rsp, {FRAME}")

    e(f"mov qword ptr [rsp + {F_SAVED + 0}], rdi")
    e(f"mov qword ptr [rsp + {F_SAVED + 8}], rsi")
    e(f"mov qword ptr [rsp + {F_SAVED + 16}], r8")
    e(f"mov dword ptr [rsp + {F_SAVED + 24}], r9d")
    e(f"mov dword ptr [rsp + {F_SAVED + 28}], ecx")
    e("mov r15, rdx")

    e(f"movabs rax, {ROT16_LO}")
    e(f"mov qword ptr [rsp + {F_SCR}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 16}], rax")
    e(f"movabs rax, {ROT16_HI}")
    e(f"mov qword ptr [rsp + {F_SCR + 8}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 24}], rax")
    e(f"vmovdqa ymm13, ymmword ptr [rsp + {F_SCR}]")

    e(f"movabs rax, {ROT8_LO}")
    e(f"mov qword ptr [rsp + {F_SCR}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 16}], rax")
    e(f"movabs rax, {ROT8_HI}")
    e(f"mov qword ptr [rsp + {F_SCR + 8}], rax")
    e(f"mov qword ptr [rsp + {F_SCR + 24}], rax")
    e(f"vmovdqa ymm14, ymmword ptr [rsp + {F_SCR}]")

    e("mov eax, 1")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_ONE}], ymm12")

    for i in range(8):
        e(f"vpbroadcastd ymm{i}, dword ptr [r15 + {4 * i}]")
        e(f"vmovdqa ymmword ptr [rsp + {F_KEY + 32 * i}], ymm{i}")
    e("vpaddd ymm12, ymm2, ymm6")
    e(f"vmovdqa ymmword ptr [rsp + {F_K26}], ymm12")
    e("vpaddd ymm12, ymm3, ymm7")
    e(f"vmovdqa ymmword ptr [rsp + {F_K26 + 32}], ymm12")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vmovd xmm12, eax")
        e("vpbroadcastd ymm12, xmm12")
        e(f"vmovdqa ymmword ptr [rsp + {F_IV + 32 * i}], ymm12")
    e(f"mov eax, {in_bytes}")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_IV + 128}], ymm12")
    e(f"vpbroadcastd ymm12, dword ptr [rsp + {F_SAVED + 28}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_IV + 160}], ymm12")

    L.append(".p2align 5")
    L.append(f"{group_lbl}:")
    e(f"mov rdi, qword ptr [rsp + {F_SAVED + 0}]")
    for p in range(4):
        e(f"vmovdqu ymm8, ymmword ptr [rdi + {64 * p}]")
        e(f"vmovdqu ymm9, ymmword ptr [rdi + {64 * p + 32}]")
        e(f"vperm2i128 ymm{p}, ymm8, ymm9, 0x20")
        e(f"vperm2i128 ymm{4 + p}, ymm8, ymm9, 0x31")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * i}], ymm{i}")
    L.extend(transpose4x4("ymm4", "ymm5", "ymm6", "ymm7", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{4 + i}")
    # Load scalar lane 8 and hoist its loop-invariant Round-0 Col 0 & Half-Col 1.
    e("vmovdqu ymm8, ymmword ptr [rdi + 256]")
    e(f"vmovdqa ymmword ptr [rsp + {F_SC}], ymm8")
    L.extend(scalar_hoist_r0_insns(F_SC, F_SR0, "r15"))

    # Hoist AVX2 Round-0 Col 0 (m0, m1) and Half-Col 1 (m2) once per 9-lane group.
    e(f"vmovdqa ymm0, ymmword ptr [rsp + {F_KEY}]")
    e(f"vmovdqa ymm4, ymmword ptr [rsp + {F_KEY + 128}]")
    e(f"vmovdqa ymm8, ymmword ptr [rsp + {F_IV}]")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_MSG}]")
    e("vpaddd ymm0, ymm0, ymm4")
    e("vpshufb ymm12, ymm0, ymm13")
    e("vpaddd ymm8, ymm8, ymm12")
    e("vpxor ymm4, ymm4, ymm8")
    e("vpsrld ymm15, ymm4, 12")
    e("vpslld ymm4, ymm4, 20")
    e("vpor ymm4, ymm4, ymm15")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_MSG + 32}]")
    e("vpaddd ymm0, ymm0, ymm4")
    e("vpxor ymm12, ymm12, ymm0")
    e("vpshufb ymm12, ymm12, ymm14")
    e("vpaddd ymm8, ymm8, ymm12")
    e("vpxor ymm4, ymm4, ymm8")
    e("vpsrld ymm15, ymm4, 7")
    e("vpslld ymm4, ymm4, 25")
    e("vpor ymm4, ymm4, ymm15")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0}], ymm0")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 32}], ymm4")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 64}], ymm8")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 96}], ymm12")

    e(f"vmovdqa ymm1, ymmword ptr [rsp + {F_KEY + 32}]")
    e(f"vmovdqa ymm5, ymmword ptr [rsp + {F_KEY + 160}]")
    e(f"vmovdqa ymm9, ymmword ptr [rsp + {F_IV + 32}]")
    e(f"vpaddd ymm1, ymm1, ymmword ptr [rsp + {F_MSG + 64}]")
    e("vpaddd ymm1, ymm1, ymm5")
    e("vpshufb ymm12, ymm1, ymm13")
    e("vpaddd ymm9, ymm9, ymm12")
    e("vpxor ymm5, ymm5, ymm9")
    e("vpsrld ymm15, ymm5, 12")
    e("vpslld ymm5, ymm5, 20")
    e("vpor ymm5, ymm5, ymm15")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 128}], ymm1")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 160}], ymm5")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 192}], ymm9")
    e(f"vmovdqa ymmword ptr [rsp + {F_R0 + 224}], ymm12")

    e(f"mov eax, dword ptr [rsp + {F_SAVED + 24}]")
    e(f"mov dword ptr [rsp + {F_SAVED + 32}], eax")

    L.append(".p2align 5")
    L.append(f"{step_lbl}:")

    A = []
    ae = lambda s: A.append(f"    {s}")
    ae(f"vmovdqa ymm1, ymmword ptr [rsp + {F_R0 + 128}]")
    ae(f"vmovdqa ymm5, ymmword ptr [rsp + {F_R0 + 160}]")
    ae(f"vmovdqa ymm9, ymmword ptr [rsp + {F_R0 + 192}]")
    ae(f"vmovdqa ymm12, ymmword ptr [rsp + {F_R0 + 224}]")
    ae(f"vpaddd ymm1, ymm1, ymmword ptr [rsp + {F_MSG + 96}]")
    ae("vpaddd ymm1, ymm1, ymm5")
    ae("vpxor ymm12, ymm12, ymm1")
    ae("vpshufb ymm12, ymm12, ymm14")
    ae("vpaddd ymm9, ymm9, ymm12")
    ae(f"vmovdqa ymmword ptr [rsp + {F_D + 32}], ymm12")
    ae("vpxor ymm5, ymm5, ymm9")
    ae("vpsrld ymm15, ymm5, 7")
    ae("vpslld ymm5, ymm5, 25")
    ae("vpor ymm5, ymm5, ymm15")

    for col_i, (ai, bi, ci, di, k26_off, mx, my) in enumerate((
        (2, 6, 10, 14, F_K26, 4, 5),
        (3, 7, 11, 15, F_K26 + 32, 6, 7),
    )):
        a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
        doff = F_D + 32 * (di - 12)
        ae(f"vmovdqa {a}, ymmword ptr [rsp + {k26_off}]")
        ae(f"vmovdqa {b}, ymmword ptr [rsp + {F_KEY + 32 * bi}]")
        ae(f"vmovdqa {c}, ymmword ptr [rsp + {F_IV + 32 * (ci - 8)}]")
        ae(f"vmovdqa ymm12, ymmword ptr [rsp + {F_IV + 128 + 32 * col_i}]")
        ae(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * mx}]")
        ae(f"vpxor ymm12, ymm12, {a}")
        ae("vpshufb ymm12, ymm12, ymm13")
        ae(f"vpaddd {c}, {c}, ymm12")
        ae(f"vpxor {b}, {b}, {c}")
        ae(f"vpsrld ymm15, {b}, 12")
        ae(f"vpslld {b}, {b}, 20")
        ae(f"vpor {b}, {b}, ymm15")
        ae(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * my}]")
        ae(f"vpaddd {a}, {a}, {b}")
        ae(f"vpxor ymm12, ymm12, {a}")
        ae("vpshufb ymm12, ymm12, ymm14")
        ae(f"vpaddd {c}, {c}, ymm12")
        ae(f"vmovdqa ymmword ptr [rsp + {doff}], ymm12")
        ae(f"vpxor {b}, {b}, {c}")
        ae(f"vpsrld ymm15, {b}, 7")
        ae(f"vpslld {b}, {b}, 25")
        ae(f"vpor {b}, {b}, ymm15")

    ae(f"vmovdqa ymm0, ymmword ptr [rsp + {F_R0}]")
    ae(f"vmovdqa ymm4, ymmword ptr [rsp + {F_R0 + 32}]")
    ae(f"vmovdqa ymm8, ymmword ptr [rsp + {F_R0 + 64}]")
    ae(f"vmovdqa ymm12, ymmword ptr [rsp + {F_R0 + 96}]")
    ae(f"vmovdqa ymmword ptr [rsp + {F_D}], ymm12")

    for r in range(7):
        sched = SCHEDULE[r]
        phases = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in phases:
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
                doff = F_D + 32 * (di - 12)
                mx, my = sched[base + k], sched[base + k + 1]
                ae(f"vmovdqa ymm12, ymmword ptr [rsp + {doff}]")
                if mx < nwords:
                    ae(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * mx}]")
                ae(f"vpaddd {a}, {a}, {b}")
                ae(f"vpxor ymm12, ymm12, {a}")
                ae("vpshufb ymm12, ymm12, ymm13")
                ae(f"vpaddd {c}, {c}, ymm12")
                ae(f"vpxor {b}, {b}, {c}")
                ae(f"vpsrld ymm15, {b}, 12")
                ae(f"vpslld {b}, {b}, 20")
                ae(f"vpor {b}, {b}, ymm15")
                if my < nwords:
                    ae(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * my}]")
                ae(f"vpaddd {a}, {a}, {b}")
                ae(f"vpxor ymm12, ymm12, {a}")
                ae("vpshufb ymm12, ymm12, ymm14")
                ae(f"vpaddd {c}, {c}, ymm12")
                if not (r == 6 and base == 8):
                    ae(f"vmovdqa ymmword ptr [rsp + {doff}], ymm12")
                    ae(f"vpxor {b}, {b}, {c}")
                    ae(f"vpsrld ymm15, {b}, 7")
                    ae(f"vpslld {b}, {b}, 25")
                    ae(f"vpor {b}, {b}, ymm15")

    for i in range(4):
        ae(f"vpxor ymm{i}, ymm{i}, ymm{8 + i}")
        ae(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{i}")
    ae(f"vmovdqa ymm12, ymmword ptr [rsp + {F_MSG + 96}]")
    ae(f"vpaddd ymm12, ymm12, ymmword ptr [rsp + {F_ONE}]")
    ae(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm12")

    SC = scalar_step_hoisted_insns(F_SC, F_SCD, F_SR0, "r15", F_SAVED + 28, nwords=nwords)
    L.extend(interleave(A, SC))

    e(f"mov eax, dword ptr [rsp + {F_SAVED + 32}]")
    e("dec eax")
    e(f"mov dword ptr [rsp + {F_SAVED + 32}], eax")
    e(f"jnz {step_lbl}")

    e(f"mov r8, qword ptr [rsp + {F_SAVED + 16}]")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for p in range(4):
        e(f"vmovdqu ymmword ptr [r8 + {32 * p}], ymm{p}")
    e(f"vmovdqu xmm8, xmmword ptr [rsp + {F_SC + 16}]")
    e("vmovdqu xmmword ptr [r8 + 128], xmm8")

    e(f"mov rdi, qword ptr [rsp + {F_SAVED + 0}]")
    e(f"add rdi, {lanes * in_bytes}")
    e(f"mov qword ptr [rsp + {F_SAVED + 0}], rdi")
    e(f"add r8, {lanes * out_bytes}")
    e(f"mov qword ptr [rsp + {F_SAVED + 16}], r8")
    e(f"mov rsi, qword ptr [rsp + {F_SAVED + 8}]")
    e("dec rsi")
    e(f"mov qword ptr [rsp + {F_SAVED + 8}], rsi")
    e(f"jnz {group_lbl}")

    e("vzeroupper")
    e("lea rsp, [rbp - 40]")
    for reg in ("r15", "r14", "r13", "r12", "rbx"):
        e(f"pop {reg}")
        L.append(f".cfi_restore {reg}")
    e("pop rbp")
    L.append(".cfi_def_cfa rsp, 8")
    L.append(".cfi_restore rbp")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def emit_avx2_varlen(name, nwords=8):
    """Single-entry 9-lane (8 AVX2 + 1 GPR scalar) hybrid variable-length chain kernel (#644):
    - order == NULL: copies st==0 directly and counting-sorts nonzero steps (<= 64, n <= 128).
    - order != NULL: reads n distinct LPT-ordered u64 indices from `order` (arbitrary steps > 0).
    - Phase 1 (9 active lanes while scalar lane + >=1 AVX2 lane are active): interleaves 1
      Round-0-hoisted GPR scalar lane with 8 transposed AVX2 lanes, refilling finished lanes
      in place (zero re-transpose).
    - Phase 2 (pure 8-lane AVX2 once scalar lane finishes and queue is empty).
    - Phase 3 (inline GPR scalar drain when a single AVX2 or scalar chain remains).
    """
    assert nwords == 8
    in_bytes = 32
    out_words = 4
    out_bytes = 16
    V_MSG  = 0
    V_D    = 256
    V_ONE  = V_D + 128          # 32 B
    V_KEY  = V_ONE + 32         # 8 x 32 B = 256 B (pre-broadcasted key[0..7])
    V_IV   = V_KEY + 256        # 6 x 32 B = 192 B (IV0..3, in_bytes, flags)
    V_REM  = V_IV + 192         # 8 x u32 = 32 B
    V_IDX  = V_REM + 32         # 8 x u64 = 64 B
    V_CNT  = V_IDX + 64         # 65 x u32 -> 288 B
    V_ORD  = V_CNT + 288        # 128 x u64 = 1,024 B
    V_SCR  = V_ORD + 1024       # 32 B
    V_SC   = V_SCR + 32         # 32 B (active scalar lane 8 / lone-scalar drain slot)
    V_SCD  = V_SC + 32          # 16 B (scalar d0..d3)
    V_SR0  = V_SCD + 16         # 32 B (scalar hoisted Round-0 Col 0 + Half-Col 1)
    # V_META layout:
    #   +0  flags (4)        +4  avx_acnt (4)     +8  sc_rem (4)
    #   +16 sc_out_ptr (8)   +24 ord_ptr (8)      +32 init_ptr (8)
    #   +40 steps_ptr (8)    +48 out_ptr (8)      +56 avx_mask (4)
    #   +60 next_pos (4)     +64 total_nz (4)     +72 sc_idx (8)
    V_META = V_SR0 + 32
    V_FRAME = ((V_META + 96 + 31) // 32) * 32
    assert V_FRAME % 32 == 0 and V_FRAME < 4096

    def avx2_varlen_step_insns():
        A = []
        ae = lambda s: A.append(f"    {s}")
        for i in range(8):
            ae(f"vmovdqa ymm{i}, ymmword ptr [rsp + {V_KEY + 32 * i}]")
        for i in range(4):
            ae(f"vmovdqa ymm{8 + i}, ymmword ptr [rsp + {V_IV + 32 * i}]")
        ae("vpxor ymm12, ymm12, ymm12")
        ae(f"vmovdqa ymmword ptr [rsp + {V_D}], ymm12")
        ae(f"vmovdqa ymmword ptr [rsp + {V_D + 32}], ymm12")
        ae(f"vmovdqa ymm12, ymmword ptr [rsp + {V_IV + 128}]")
        ae(f"vmovdqa ymmword ptr [rsp + {V_D + 64}], ymm12")
        ae(f"vmovdqa ymm12, ymmword ptr [rsp + {V_IV + 160}]")
        ae(f"vmovdqa ymmword ptr [rsp + {V_D + 96}], ymm12")
        for r in range(7):
            sched = SCHEDULE[r]
            for quads, base in ((COLS, 0), (DIAGS, 8)):
                for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                    a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
                    doff = V_D + 32 * (di - 12)
                    mx, my = sched[base + k], sched[base + k + 1]
                    ae(f"vmovdqa ymm12, ymmword ptr [rsp + {doff}]")
                    if mx < nwords:
                        ae(f"vpaddd {a}, {a}, ymmword ptr [rsp + {V_MSG + 32 * mx}]")
                    ae(f"vpaddd {a}, {a}, {b}")
                    ae(f"vpxor ymm12, ymm12, {a}")
                    ae("vpshufb ymm12, ymm12, ymm13")
                    ae(f"vpaddd {c}, {c}, ymm12")
                    ae(f"vpxor {b}, {b}, {c}")
                    ae(f"vpsrld ymm15, {b}, 12")
                    ae(f"vpslld {b}, {b}, 20")
                    ae(f"vpor {b}, {b}, ymm15")
                    if my < nwords:
                        ae(f"vpaddd {a}, {a}, ymmword ptr [rsp + {V_MSG + 32 * my}]")
                    ae(f"vpaddd {a}, {a}, {b}")
                    ae(f"vpxor ymm12, ymm12, {a}")
                    ae("vpshufb ymm12, ymm12, ymm14")
                    ae(f"vpaddd {c}, {c}, ymm12")
                    if not (r == 6 and base == 8):
                        ae(f"vmovdqa ymmword ptr [rsp + {doff}], ymm12")
                        ae(f"vpxor {b}, {b}, {c}")
                        ae(f"vpsrld ymm15, {b}, 7")
                        ae(f"vpslld {b}, {b}, 25")
                        ae(f"vpor {b}, {b}, ymm15")
        for i in range(4):
            ae(f"vpxor ymm{i}, ymm{i}, ymm{8 + i}")
            ae(f"vmovdqa ymmword ptr [rsp + {V_MSG + 32 * (4 + i)}], ymm{i}")
        ae(f"vmovdqa ymm12, ymmword ptr [rsp + {V_MSG + 96}]")
        ae(f"vpaddd ymm12, ymm12, ymmword ptr [rsp + {V_ONE}]")
        ae(f"vmovdqa ymmword ptr [rsp + {V_MSG + 96}], ymm12")
        return A

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    e("endbr64")
    e("mov eax, ecx")
    e("test eax, eax")
    e(f"jz .L_{name}_ret0")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    for idx, reg in enumerate(("rbx", "r12", "r13", "r14", "r15"), start=1):
        e(f"push {reg}")
        L.append(f".cfi_offset {reg}, {-16 - 8 * idx}")
    e("and rsp, -32")
    e(f"sub rsp, {V_FRAME}")

    e("mov r12, rdi")
    e("mov r13, rsi")
    e("mov r14, r9")
    e("mov r15, r8")
    e(f"mov qword ptr [rsp + {V_META + 32}], r12")
    e(f"mov qword ptr [rsp + {V_META + 40}], r13")
    e(f"mov qword ptr [rsp + {V_META + 48}], r14")
    e("mov rbx, rcx")
    e("shr rbx, 32")
    e(f"mov dword ptr [rsp + {V_META}], ebx")
    e("mov r8d, eax")

    e("test rdx, rdx")
    e(f"jz .L_{name}_csort")
    e(f"mov qword ptr [rsp + {V_META + 24}], rdx")
    e(f"jmp .L_{name}_order_ready")

    L.append(f".L_{name}_csort:")
    e("vpxor ymm0, ymm0, ymm0")
    for off in range(V_CNT, V_CNT + 288, 32):
        e(f"vmovdqa ymmword ptr [rsp + {off}], ymm0")
    e("mov edx, r8d")
    e("xor eax, eax")
    e("xor r8d, r8d")
    e("xor r9d, r9d")
    L.append(f".L_{name}_p1:")
    e("mov ecx, dword ptr [r13 + rax*4]")
    e("test ecx, ecx")
    e(f"jnz .L_{name}_p1_nz")
    emit_mul_stride(e, "r10", "rax", in_bytes)
    e("vmovdqu xmm1, xmmword ptr [r12 + r10 + 16]")
    emit_mul_stride(e, "r10", "rax", out_bytes)
    e("vmovdqu xmmword ptr [r14 + r10], xmm1")
    e(f"jmp .L_{name}_p1_next")
    L.append(f".L_{name}_p1_nz:")
    e("inc r8d")
    e(f"mov r10d, dword ptr [rsp + {V_CNT} + rcx*4]")
    e("inc r10d")
    e(f"mov dword ptr [rsp + {V_CNT} + rcx*4], r10d")
    e("cmp ecx, r9d")
    e("cmova r9d, ecx")
    L.append(f".L_{name}_p1_next:")
    e("inc rax")
    e("cmp rax, rdx")
    e(f"jb .L_{name}_p1")
    e("test r8d, r8d")
    e(f"jz .L_{name}_done")

    e("xor eax, eax")
    e("mov ecx, r9d")
    L.append(f".L_{name}_pref:")
    e(f"mov r10d, dword ptr [rsp + {V_CNT} + rcx*4]")
    e(f"mov dword ptr [rsp + {V_CNT} + rcx*4], eax")
    e("add eax, r10d")
    e("dec ecx")
    e(f"jnz .L_{name}_pref")

    e("xor eax, eax")
    L.append(f".L_{name}_p2:")
    e("mov ecx, dword ptr [r13 + rax*4]")
    e("test ecx, ecx")
    e(f"jz .L_{name}_p2_next")
    e(f"mov r10d, dword ptr [rsp + {V_CNT} + rcx*4]")
    e("mov r11d, r10d")
    e("inc r11d")
    e(f"mov dword ptr [rsp + {V_CNT} + rcx*4], r11d")
    e(f"mov qword ptr [rsp + {V_ORD} + r10*8], rax")
    L.append(f".L_{name}_p2_next:")
    e("inc rax")
    e("cmp rax, rdx")
    e(f"jb .L_{name}_p2")

    e(f"lea rdx, [rsp + {V_ORD}]")
    e(f"mov qword ptr [rsp + {V_META + 24}], rdx")

    L.append(f".L_{name}_order_ready:")
    e(f"mov dword ptr [rsp + {V_META + 64}], r8d")

    e(f"movabs rax, {ROT16_LO}")
    e(f"mov qword ptr [rsp + {V_SCR}], rax")
    e(f"mov qword ptr [rsp + {V_SCR + 16}], rax")
    e(f"movabs rax, {ROT16_HI}")
    e(f"mov qword ptr [rsp + {V_SCR + 8}], rax")
    e(f"mov qword ptr [rsp + {V_SCR + 24}], rax")
    e(f"vmovdqa ymm13, ymmword ptr [rsp + {V_SCR}]")

    e(f"movabs rax, {ROT8_LO}")
    e(f"mov qword ptr [rsp + {V_SCR}], rax")
    e(f"mov qword ptr [rsp + {V_SCR + 16}], rax")
    e(f"movabs rax, {ROT8_HI}")
    e(f"mov qword ptr [rsp + {V_SCR + 8}], rax")
    e(f"mov qword ptr [rsp + {V_SCR + 24}], rax")
    e(f"vmovdqa ymm14, ymmword ptr [rsp + {V_SCR}]")

    e("mov eax, 1")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {V_ONE}], ymm12")
    for i in range(8):
        e(f"vpbroadcastd ymm12, dword ptr [r15 + {4 * i}]")
        e(f"vmovdqa ymmword ptr [rsp + {V_KEY + 32 * i}], ymm12")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vmovd xmm12, eax")
        e("vpbroadcastd ymm12, xmm12")
        e(f"vmovdqa ymmword ptr [rsp + {V_IV + 32 * i}], ymm12")
    e(f"mov eax, {in_bytes}")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {V_IV + 128}], ymm12")
    e("vmovd xmm12, ebx")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {V_IV + 160}], ymm12")

    e("vpxor ymm0, ymm0, ymm0")
    for off in range(V_MSG, V_MSG + 32 * nwords, 32):
        e(f"vmovdqa ymmword ptr [rsp + {off}], ymm0")
    e(f"vmovdqa ymmword ptr [rsp + {V_REM}], ymm0")
    e(f"mov dword ptr [rsp + {V_META + 8}], 0")

    e("mov r11d, 8")
    e("cmp r8d, r11d")
    e("cmovb r11d, r8d")
    e(f"mov dword ptr [rsp + {V_META + 4}], r11d")
    e(f"mov rdx, qword ptr [rsp + {V_META + 24}]")
    e("xor eax, eax")
    e("mov esi, 1")
    e("xor r10d, r10d")
    L.append(f".L_{name}_init:")
    e("mov rcx, qword ptr [rdx + rax*8]")
    e(f"mov qword ptr [rsp + {V_IDX} + rax*8], rcx")
    e("mov r9d, dword ptr [r13 + rcx*4]")
    e(f"mov dword ptr [rsp + {V_REM} + rax*4], r9d")
    e("or r10d, esi")
    emit_mul_stride(e, "rcx", "rcx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"mov r9d, dword ptr [r12 + rcx + {4 * w}]")
        e(f"mov dword ptr [rsp + {V_MSG + 32 * w} + rax*4], r9d")
    e("shl esi, 1")
    e("inc eax")
    e("cmp eax, r11d")
    e(f"jb .L_{name}_init")

    # If >= 9 nonzero chains exist, prime scalar lane 8 and hoist its Round-0 state.
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_init_done")
    e("mov rcx, qword ptr [rdx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {V_META + 72}], rcx")
    e("mov r9d, dword ptr [r13 + rcx*4]")
    e(f"mov dword ptr [rsp + {V_META + 8}], r9d")
    emit_mul_stride(e, "rcx", "rcx", in_bytes, tmp="r9")
    e("vmovdqu ymm0, ymmword ptr [r12 + rcx]")
    e(f"vmovdqa ymmword ptr [rsp + {V_SC}], ymm0")
    L.extend(scalar_hoist_r0_insns(V_SC, V_SR0, "r15"))

    L.append(f".L_{name}_init_done:")
    e(f"mov dword ptr [rsp + {V_META + 56}], r10d")
    e(f"mov dword ptr [rsp + {V_META + 60}], r11d")

    # Central phase dispatcher (expects V_META +4/+8/+56/+60/+64 up to date).
    L.append(f".L_{name}_dispatch:")
    e(f"mov eax, dword ptr [rsp + {V_META + 8}]")
    e("test eax, eax")
    e(f"jz .L_{name}_enter_avx")
    e(f"mov ecx, dword ptr [rsp + {V_META + 56}]")
    e("test ecx, ecx")
    e(f"jz .L_{name}_sc_only_drain")

    # Phase 1: 9-lane (8 AVX2 + 1 GPR scalar) interleaved step loop.
    L.append(".p2align 5")
    L.append(f".L_{name}_step_hyb:")
    A_hyb = avx2_varlen_step_insns()
    SC_hyb = scalar_step_hoisted_insns(V_SC, V_SCD, V_SR0, "r15", V_META, nwords=nwords)
    L.extend(interleave(A_hyb, SC_hyb))
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {V_REM}]")
    e(f"vpsubd ymm12, ymm12, ymmword ptr [rsp + {V_ONE}]")
    e(f"vmovdqa ymmword ptr [rsp + {V_REM}], ymm12")
    e("vpxor ymm15, ymm15, ymm15")
    e("vpcmpeqd ymm12, ymm12, ymm15")
    e("vmovmskps eax, ymm12")
    e(f"mov ecx, dword ptr [rsp + {V_META + 56}]")
    e("and eax, ecx")
    e(f"mov edx, dword ptr [rsp + {V_META + 8}]")
    e("dec edx")
    e(f"mov dword ptr [rsp + {V_META + 8}], edx")
    e(f"jz .L_{name}_fin_hyb")
    e("test eax, eax")
    e(f"jz .L_{name}_step_hyb")

    L.append(f".L_{name}_fin_hyb:")
    e(f"mov r12, qword ptr [rsp + {V_META + 32}]")
    e(f"mov r13, qword ptr [rsp + {V_META + 40}]")
    e(f"mov r14, qword ptr [rsp + {V_META + 48}]")
    e(f"mov rbx, qword ptr [rsp + {V_META + 24}]")
    e(f"mov r10d, dword ptr [rsp + {V_META + 56}]")
    e(f"mov r11d, dword ptr [rsp + {V_META + 60}]")
    e(f"mov r8d, dword ptr [rsp + {V_META + 64}]")
    e("test eax, eax")
    e(f"jz .L_{name}_fin_hyb_sc")
    e("xor ecx, ecx")
    e("mov esi, 1")
    L.append(f".L_{name}_fin_hyb_avx:")
    e("test eax, 1")
    e(f"jz .L_{name}_fin_hyb_avx_skip")
    e(f"mov rdx, qword ptr [rsp + {V_IDX} + rcx*8]")
    emit_mul_stride(e, "rdx", "rdx", out_bytes, tmp="r9")
    for w in range(out_words):
        e(f"mov r9d, dword ptr [rsp + {V_MSG + 32 * (4 + w)} + rcx*4]")
        e(f"mov dword ptr [r14 + rdx + {4 * w}], r9d")
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_fin_hyb_avx_deact")
    e("mov rdx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {V_IDX} + rcx*8], rdx")
    e("mov r9d, dword ptr [r13 + rdx*4]")
    e(f"mov dword ptr [rsp + {V_REM} + rcx*4], r9d")
    emit_mul_stride(e, "rdx", "rdx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"mov r9d, dword ptr [r12 + rdx + {4 * w}]")
        e(f"mov dword ptr [rsp + {V_MSG + 32 * w} + rcx*4], r9d")
    e(f"jmp .L_{name}_fin_hyb_avx_skip")
    L.append(f".L_{name}_fin_hyb_avx_deact:")
    e("xor r10d, esi")
    e(f"mov r9d, dword ptr [rsp + {V_META + 4}]")
    e("dec r9d")
    e(f"mov dword ptr [rsp + {V_META + 4}], r9d")
    L.append(f".L_{name}_fin_hyb_avx_skip:")
    e("shr eax, 1")
    e("shl esi, 1")
    e("inc ecx")
    e("test eax, eax")
    e(f"jnz .L_{name}_fin_hyb_avx")

    L.append(f".L_{name}_fin_hyb_sc:")
    e(f"mov eax, dword ptr [rsp + {V_META + 8}]")
    e("test eax, eax")
    e(f"jnz .L_{name}_fin_hyb_done")
    # Scalar lane 8 finished: write its 16-byte digest and refill if queue non-empty.
    e(f"mov rdx, qword ptr [rsp + {V_META + 72}]")
    emit_mul_stride(e, "rdx", "rdx", out_bytes, tmp="r9")
    e(f"vmovdqu xmm0, xmmword ptr [rsp + {V_SC + 16}]")
    e("vmovdqu xmmword ptr [r14 + rdx], xmm0")
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_fin_hyb_done")
    e("mov rdx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {V_META + 72}], rdx")
    e("mov r9d, dword ptr [r13 + rdx*4]")
    e(f"mov dword ptr [rsp + {V_META + 8}], r9d")
    emit_mul_stride(e, "rdx", "rdx", in_bytes, tmp="r9")
    e("vmovdqu ymm0, ymmword ptr [r12 + rdx]")
    e(f"vmovdqa ymmword ptr [rsp + {V_SC}], ymm0")
    L.extend(scalar_hoist_r0_insns(V_SC, V_SR0, "r15"))

    L.append(f".L_{name}_fin_hyb_done:")
    e(f"mov dword ptr [rsp + {V_META + 56}], r10d")
    e(f"mov dword ptr [rsp + {V_META + 60}], r11d")
    e(f"jmp .L_{name}_dispatch")

    # Phase 2: pure 8-lane AVX2 (sc_rem == 0, queue is empty or n <= 8).
    L.append(f".L_{name}_enter_avx:")
    e(f"mov r12, qword ptr [rsp + {V_META + 32}]")
    e(f"mov r13, qword ptr [rsp + {V_META + 40}]")
    e(f"mov r14, qword ptr [rsp + {V_META + 48}]")
    e(f"mov r10d, dword ptr [rsp + {V_META + 56}]")
    e(f"mov r11d, dword ptr [rsp + {V_META + 60}]")
    e(f"mov r8d, dword ptr [rsp + {V_META + 64}]")
    e("test r10d, r10d")
    e(f"jz .L_{name}_done")

    L.append(f".L_{name}_check_tail:")
    e("cmp r11d, r8d")
    e(f"jb .L_{name}_step")
    e(f"mov eax, dword ptr [rsp + {V_META + 4}]")
    e("cmp eax, 1")
    e(f"je .L_{name}_lone_scalar")

    L.append(".p2align 5")
    L.append(f".L_{name}_step:")
    L.extend(avx2_varlen_step_insns())
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {V_REM}]")
    e(f"vpsubd ymm12, ymm12, ymmword ptr [rsp + {V_ONE}]")
    e(f"vmovdqa ymmword ptr [rsp + {V_REM}], ymm12")
    e("vpxor ymm15, ymm15, ymm15")
    e("vpcmpeqd ymm12, ymm12, ymm15")
    e("vmovmskps eax, ymm12")
    e("and eax, r10d")
    e(f"jz .L_{name}_step")

    e(f"mov rbx, qword ptr [rsp + {V_META + 24}]")
    e("xor ecx, ecx")
    e("mov esi, 1")
    L.append(f".L_{name}_fin:")
    e("test eax, 1")
    e(f"jz .L_{name}_fin_skip")
    e(f"mov rdx, qword ptr [rsp + {V_IDX} + rcx*8]")
    emit_mul_stride(e, "rdx", "rdx", out_bytes, tmp="r9")
    for w in range(out_words):
        e(f"mov r9d, dword ptr [rsp + {V_MSG + 32 * (4 + w)} + rcx*4]")
        e(f"mov dword ptr [r14 + rdx + {4 * w}], r9d")
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_deact")
    e("mov rdx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {V_IDX} + rcx*8], rdx")
    e("mov r9d, dword ptr [r13 + rdx*4]")
    e(f"mov dword ptr [rsp + {V_REM} + rcx*4], r9d")
    emit_mul_stride(e, "rdx", "rdx", in_bytes, tmp="r9")
    for w in range(nwords):
        e(f"mov r9d, dword ptr [r12 + rdx + {4 * w}]")
        e(f"mov dword ptr [rsp + {V_MSG + 32 * w} + rcx*4], r9d")
    e(f"jmp .L_{name}_fin_skip")
    L.append(f".L_{name}_deact:")
    e("xor r10d, esi")
    e(f"mov r9d, dword ptr [rsp + {V_META + 4}]")
    e("dec r9d")
    e(f"mov dword ptr [rsp + {V_META + 4}], r9d")
    L.append(f".L_{name}_fin_skip:")
    e("shr eax, 1")
    e("shl esi, 1")
    e("inc ecx")
    e("test eax, eax")
    e(f"jnz .L_{name}_fin")

    e("test r10d, r10d")
    e(f"jz .L_{name}_done")
    e(f"jmp .L_{name}_check_tail")

    # Phase 3a: scalar lane 8 outlasted all 8 AVX2 lanes (already in V_SC, rem in V_META+8).
    L.append(f".L_{name}_sc_only_drain:")
    e("vzeroupper")
    e(f"mov r14, qword ptr [rsp + {V_META + 48}]")
    e(f"mov rax, qword ptr [rsp + {V_META + 72}]")
    emit_mul_stride(e, "rax", "rax", out_bytes, tmp="rdx")
    e("add rax, r14")
    e(f"mov qword ptr [rsp + {V_META + 16}], rax")
    e(f"jmp .L_{name}_run_scalar_drain")

    # Phase 3b: single remaining AVX2 lane copied into V_SC.
    L.append(f".L_{name}_lone_scalar:")
    e("vzeroupper")
    e("xor ecx, ecx")
    L.append(f".L_{name}_find_lone:")
    e("test r10d, 1")
    e(f"jnz .L_{name}_found_lone")
    e("shr r10d, 1")
    e("inc ecx")
    e(f"jmp .L_{name}_find_lone")
    L.append(f".L_{name}_found_lone:")
    for w in range(nwords):
        e(f"mov eax, dword ptr [rsp + {V_MSG + 32 * w} + rcx*4]")
        e(f"mov dword ptr [rsp + {V_SC + 4 * w}], eax")
    e(f"mov eax, dword ptr [rsp + {V_REM} + rcx*4]")
    e(f"mov dword ptr [rsp + {V_META + 8}], eax")
    e(f"mov rax, qword ptr [rsp + {V_IDX} + rcx*8]")
    emit_mul_stride(e, "rax", "rax", out_bytes, tmp="rdx")
    e("add rax, r14")
    e(f"mov qword ptr [rsp + {V_META + 16}], rax")
    L.append(f".L_{name}_run_scalar_drain:")
    emit_inline_scalar_drain(L, name, V_SC, V_SCD, "r15", V_META, V_META + 8, V_META + 16, nwords=nwords)
    e(f"jmp .L_{name}_done_novzu")

    L.append(f".L_{name}_done:")
    e("vzeroupper")
    L.append(f".L_{name}_done_novzu:")
    e("lea rsp, [rbp - 40]")
    for reg in ("r15", "r14", "r13", "r12", "rbx"):
        e(f"pop {reg}")
        L.append(f".cfi_restore {reg}")
    e("pop rbp")
    L.append(".cfi_def_cfa rsp, 8")
    L.append(".cfi_restore rbp")
    L.append(f".L_{name}_ret0:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def main():
    parts = [
        "// Generated by tools/gen_chain_x86.py; AVX-512/AVX2 fused hash-chain contract in its header.",
        ".intel_syntax noprefix\n.text",
        emit_avx512_x32("blake3_servil_avx512_chain32_x32_trunc16", 8),
        emit_avx512("blake3_servil_avx512_chain32_trunc16", 8),
        emit_avx512_x32_varlen("blake3_servil_avx512_chain32_x32_varlen_trunc16", 8),
        emit_avx512_varlen("blake3_servil_avx512_chain32_varlen_trunc16", 8),
        emit_avx2("blake3_servil_avx2_chain32_trunc16", 8),
        emit_avx2_p9("blake3_servil_avx2_p9_chain32_trunc16", 8),
        emit_avx2_varlen("blake3_servil_avx2_chain32_varlen_trunc16", 8),
        '.section .note.GNU-stack,"",@progbits',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
