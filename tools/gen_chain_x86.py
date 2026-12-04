#!/usr/bin/env python3
"""Generate c/blake3_chain_x86-64_unix.S: x86-64 AVX-512 (32-lane double-pumped,
16-lane, and single-entry 16-lane variable-length) and AVX2 (8-lane and
single-entry 8-lane variable-length) fused multi-step hash-chain kernels for
both 32-byte (`chain32_trunc16`, #584) and 36-byte (`chain36_trunc20`, N=20)
chain slots.

Each chain slot holds `[prefix12 || start_step_u32_le || state]`:
  - `chain32_trunc16`: 32-byte slot (`16 B` state), 16-byte output
  - `chain36_trunc20`: 36-byte slot (`20 B` state), 20-byte output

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
    """Compute dst = src * stride for stride in {16, 20, 32, 36} using integer shifts/adds."""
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
    if out_words == 5:
        e(f"xor {S[4]}, dword ptr [rsp + {scd_off}]")
        e(f"mov dword ptr [rsp + {sc_off + 32}], {S[4]}")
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


def emit_avx512_store16_20(e, L, h_regs, h4_reg, tmp_idx, dst_off):
    """Transpose h_regs[0..4] and store 16 x 20-byte digests (h[0..4] + h4_reg)
    to [r8 + dst_off]. tmp_idx is a tuple of 5 scratch reg numbers in 0..15."""
    t0, t1, t2, t3, t4 = (f"zmm{k}" for k in tmp_idx)
    x0, x4 = f"xmm{tmp_idx[0]}", f"xmm{tmp_idx[4]}"
    L.extend(transpose4x4(h_regs[0], h_regs[1], h_regs[2], h_regs[3], t0, t1, t2, t3))
    for p in range(4):
        if p == 0:
            e(f"vmovdqa32 {t4}, {h4_reg}")
        else:
            e(f"vshufi32x4 {t4}, {h4_reg}, {h4_reg}, {0x55 * p}")
        for q in range(4):
            lane = 4 * p + q
            if p == 0:
                e(f"vmovdqa32 {t0}, {h_regs[q]}")
            else:
                e(f"vshufi32x4 {t0}, {h_regs[q]}, {h_regs[q]}, {0x55 * p}")
            e(f"vmovdqu xmmword ptr [r8 + {dst_off + 20 * lane}], {x0}")
            e(f"vmovd dword ptr [r8 + {dst_off + 20 * lane + 16}], {x4}")
            if q < 3:
                e(f"vpshufd {x4}, {x4}, 0x39")


def emit_avx512_x32(name, nwords=8):
    """32-lane double-pumped (2x16 interleaved) AVX-512 fixed-step kernel:
    Group A state in zmm0..15, Group B state in zmm16..31 (zero state spills),
    messages on 64-byte aligned L1 stack memory-folded into vpaddd."""
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    F_MA = 0
    F_MB = 64 * nwords
    F_ONE = 128 * nwords
    F_IV = F_ONE + 64
    X32_FRAME = F_IV + 384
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
        else:
            emit_avx512_load16_36(e, L, in_off, [f"zmm{16 + i}" for i in range(8)], "zmm24")
            for i in range(9):
                e(f"vmovdqa32 zmmword ptr [rsp + {dst_off + 64 * i}], zmm{16 + i}")

    e("mov r10d, r9d")

    L.append(".p2align 5")
    L.append(f"{step_lbl}:")

    for i in range(8):
        e(f"vpbroadcastd zmm{i}, dword ptr [rdx + {4 * i}]")
        e(f"vmovdqa32 zmm{16 + i}, zmm{i}")
    for i in range(4):
        e(f"vmovdqa32 zmm{8 + i}, zmmword ptr [rsp + {F_IV + 64 * i}]")
        e(f"vmovdqa32 zmm{24 + i}, zmm{8 + i}")
    e("vpxord zmm12, zmm12, zmm12")
    e("vpxord zmm28, zmm28, zmm28")
    e("vpxord zmm13, zmm13, zmm13")
    e("vpxord zmm29, zmm29, zmm29")
    e(f"vmovdqa32 zmm14, zmmword ptr [rsp + {F_IV + 256}]")
    e("vmovdqa32 zmm30, zmm14")
    e(f"vmovdqa32 zmm15, zmmword ptr [rsp + {F_IV + 320}]")
    e("vmovdqa32 zmm31, zmm15")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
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

    for i in range(out_words):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
        e(f"vpxord zmm{16 + i}, zmm{16 + i}, zmm{24 + i}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * (4 + i)}], zmm{i}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 64 * (4 + i)}], zmm{16 + i}")
    # Preserve zmm4/zmm20 for out_words == 5 by using zmm5/zmm21 for the counter bump.
    ctr_a, ctr_b = ("zmm4", "zmm20") if out_words == 4 else ("zmm5", "zmm21")
    e(f"vmovdqa32 {ctr_a}, zmmword ptr [rsp + {F_MA + 192}]")
    e(f"vmovdqa32 {ctr_b}, zmmword ptr [rsp + {F_MB + 192}]")
    e(f"vpaddd {ctr_a}, {ctr_a}, zmmword ptr [rsp + {F_ONE}]")
    e(f"vpaddd {ctr_b}, {ctr_b}, zmmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 192}], {ctr_a}")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 192}], {ctr_b}")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    if out_words == 4:
        L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm8", "zmm9", "zmm10", "zmm11"))
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm24", "zmm25", "zmm26", "zmm27"))
        for p in range(4):
            e(f"vmovdqu32 zmmword ptr [r8 + {64 * p}], zmm{p}")
        for p in range(4):
            e(f"vmovdqu32 zmmword ptr [r8 + {256 + 64 * p}], zmm{16 + p}")
    else:
        emit_avx512_store16_20(e, L, ["zmm0", "zmm1", "zmm2", "zmm3"], "zmm4", (8, 9, 10, 11, 12), 0)
        emit_avx512_store16_20(e, L, ["zmm16", "zmm17", "zmm18", "zmm19"], "zmm20", (8, 9, 10, 11, 12), 320)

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


def emit_avx512(name, nwords=8):
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    # m0..m7 in zmm16..23; ONE in zmm24; m8 (if nwords==9) in zmm25.
    msg_reg = lambda idx: f"zmm{16 + idx}" if idx < 8 else "zmm25"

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
    else:
        emit_avx512_load16_36(e, L, 0, [f"zmm{16 + i}" for i in range(8)], "zmm25")

    e("mov r10d, r9d")

    L.append(".p2align 5")
    L.append(f"{step_lbl}:")

    for i in range(8):
        e(f"vpbroadcastd zmm{i}, dword ptr [rdx + {4 * i}]")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e(f"vpbroadcastd zmm{8 + i}, eax")
    e("vpxord zmm12, zmm12, zmm12")
    e("vpxord zmm13, zmm13, zmm13")
    e(f"mov eax, {in_bytes}")
    e("vpbroadcastd zmm14, eax")
    e("vpbroadcastd zmm15, ecx")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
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
    if out_words == 5:
        e("vpxord zmm25, zmm4, zmm12")
    e("vpaddd zmm19, zmm19, zmm24")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    if out_words == 4:
        L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
        for p in range(4):
            e(f"vmovdqu32 zmmword ptr [r8 + {64 * p}], zmm{20 + p}")
    else:
        emit_avx512_store16_20(e, L, ["zmm20", "zmm21", "zmm22", "zmm23"], "zmm25", (0, 1, 2, 3, 4), 0)

    e(f"add rdi, {16 * in_bytes}")
    e(f"add r8, {16 * out_bytes}")
    e("dec rsi")
    e(f"jnz {group_lbl}")
    e("vzeroupper")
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
    msg_reg = lambda idx: f"zmm{16 + idx}" if idx < 8 else "zmm27"

    F_CNT = 0        # 65 x u32 -> 288 B (0..288)
    F_ORD = 320      # 128 x u64 = 1,024 B (320..1344)
    F_IDX = 1344     # 16 x u64 = 128 B (1344..1472) active caller indices
    F_IV  = 1472     # 6 x 64 B = 384 B (1472..1856) IV0..3, in_bytes, flags
    F_KEY = 1856     # 8 x 64 B = 512 B (1856..2368) pre-broadcasted key[0..7]
    F_SPILL = 2368   # (nwords + 1) x 64 B: m[0..nwords] + rem (zmm25)
    F_SPILL_REM = F_SPILL + 64 * nwords
    F_SC  = F_SPILL_REM + 64    # 32 or 36 B lone-outlier scalar buffer (padded to 48 B if 36)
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
    emit_mul_stride(e, "r10", "rax", out_bytes)
    e("vmovdqu xmmword ptr [r14 + r10], xmm1")
    if out_words == 5:
        e("mov dword ptr [r14 + r10 + 16], r11d")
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
    for i in range(8):
        e(f"vpbroadcastd zmm0, dword ptr [r15 + {4 * i}]")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_KEY + 64 * i}], zmm0")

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
    for i in range(8):
        e(f"vmovdqa32 zmm{i}, zmmword ptr [rsp + {F_KEY + 64 * i}]")
    for i in range(4):
        e(f"vmovdqa32 zmm{8 + i}, zmmword ptr [rsp + {F_IV + 64 * i}]")
    e("vpxord zmm12, zmm12, zmm12")
    e("vpxord zmm13, zmm13, zmm13")
    e(f"vmovdqa32 zmm14, zmmword ptr [rsp + {F_IV + 256}]")
    e(f"vmovdqa32 zmm15, zmmword ptr [rsp + {F_IV + 320}]")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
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
    if out_words == 5:
        e("vpxord zmm27{k4}, zmm4, zmm12")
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


def emit_avx2(name, nwords=8):
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    F_MSG = 0
    F_D = 32 * nwords
    F_ONE = F_D + 128
    F_SCR = F_ONE + 32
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

    L.append(".p2align 5")
    L.append(f"{group_lbl}:")

    if nwords == 8:
        for p in range(4):
            e(f"vmovdqu ymm8, ymmword ptr [rdi + {64 * p}]")
            e(f"vmovdqu ymm9, ymmword ptr [rdi + {64 * p + 32}]")
            e(f"vperm2i128 ymm{p}, ymm8, ymm9, 0x20")
            e(f"vperm2i128 ymm{4 + p}, ymm8, ymm9, 0x31")
    else:
        for q in range(4):
            e(f"vmovdqu xmm{q}, xmmword ptr [rdi + {36 * q}]")
            e(f"vinserti128 ymm{q}, ymm{q}, xmmword ptr [rdi + {36 * (4 + q)}], 1")
            e(f"vmovdqu xmm{4 + q}, xmmword ptr [rdi + {36 * q + 16}]")
            e(f"vinserti128 ymm{4 + q}, ymm{4 + q}, xmmword ptr [rdi + {36 * (4 + q) + 16}], 1")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * i}], ymm{i}")
    L.extend(transpose4x4("ymm4", "ymm5", "ymm6", "ymm7", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{4 + i}")
    if nwords == 9:
        e("vmovd xmm8, dword ptr [rdi + 32]")
        for q in range(1, 4):
            e(f"vpinsrd xmm8, xmm8, dword ptr [rdi + {36 * q + 32}], {q}")
        e(f"vmovd xmm9, dword ptr [rdi + {36 * 4 + 32}]")
        for q in range(1, 4):
            e(f"vpinsrd xmm9, xmm9, dword ptr [rdi + {36 * (4 + q) + 32}], {q}")
        e("vinserti128 ymm8, ymm8, xmm9, 1")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 256}], ymm8")

    e("mov r10d, r9d")

    L.append(".p2align 5")
    L.append(f"{step_lbl}:")

    for i in range(8):
        e(f"vpbroadcastd ymm{i}, dword ptr [rdx + {4 * i}]")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vmovd xmm12, eax")
        e(f"vpbroadcastd ymm{8 + i}, xmm12")
    e("vpxor ymm12, ymm12, ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D}], ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 32}], ymm12")
    e(f"mov eax, {in_bytes}")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 64}], ymm12")
    e("vmovd xmm12, ecx")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 96}], ymm12")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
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
                e(f"vmovdqa ymmword ptr [rsp + {doff}], ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 7")
                e(f"vpslld {b}, {b}, 25")
                e(f"vpor {b}, {b}, ymm15")

    for i in range(4):
        e(f"vpxor ymm{i}, ymm{i}, ymm{8 + i}")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{i}")
    if out_words == 5:
        e(f"vpxor ymm4, ymm4, ymmword ptr [rsp + {F_D}]")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 256}], ymm4")
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {F_MSG + 96}]")
    e(f"vpaddd ymm12, ymm12, ymmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm12")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    if out_words == 4:
        for p in range(4):
            e(f"vmovdqu ymmword ptr [r8 + {32 * p}], ymm{p}")
    else:
        for p in (0, 1):
            if p == 0:
                e("vmovdqa ymm12, ymm4")
            else:
                e("vperm2i128 ymm12, ymm4, ymm4, 0x11")
            for q in range(4):
                lane = 4 * p + q
                if p == 0:
                    e(f"vmovdqu xmmword ptr [r8 + {20 * lane}], xmm{q}")
                else:
                    e(f"vperm2i128 ymm8, ymm{q}, ymm{q}, 0x11")
                    e(f"vmovdqu xmmword ptr [r8 + {20 * lane}], xmm8")
                e(f"vmovd dword ptr [r8 + {20 * lane + 16}], xmm12")
                if q < 3:
                    e("vpshufd xmm12, xmm12, 0x39")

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


def emit_avx2_varlen(name, nwords=8):
    """Single-entry 8-lane AVX2 variable-length chain kernel:
    - order == NULL: copies st==0 directly and counting-sorts nonzero steps (<= 64, n <= 128).
    - order != NULL: reads n distinct LPT-ordered u64 indices from `order` (arbitrary steps > 0).
    - Keeps all 8 lanes transposed in `[rsp + V_MSG]`, refilling finished lanes in place
      (zero re-transpose) and draining a lone remaining chain inline on scalar integer regs.
    """
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    V_MSG  = 0
    V_D    = 32 * nwords
    V_ONE  = V_D + 128
    V_IV   = V_ONE + 32       # 6 x 32 B = 192 B (IV0..3, in_bytes, flags)
    V_REM  = V_IV + 192       # 8 x u32 = 32 B
    V_IDX  = V_REM + 32       # 8 x u64 = 64 B
    V_CNT  = V_IDX + 64       # 65 x u32 -> 288 B
    V_ORD  = V_CNT + 288      # 128 x u64 = 1,024 B
    V_SCR  = V_ORD + 1024     # 32 B
    V_SC   = V_SCR + 32       # 32 B (or 48 B padded for 36 B)
    V_SCD  = V_SC + (32 if nwords == 8 else 48)
    V_META = V_SCD + 16       # 64 B metadata: +0=flags, +4=acnt, +8=sc_rem, +16=sc_out_ptr, +24=ord_ptr
    V_FRAME = ((V_META + 64 + 31) // 32) * 32
    assert V_FRAME % 32 == 0 and V_FRAME < 4096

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
    if out_words == 5:
        e("mov r11d, dword ptr [r12 + r10 + 32]")
    emit_mul_stride(e, "r10", "rax", out_bytes)
    e("vmovdqu xmmword ptr [r14 + r10], xmm1")
    if out_words == 5:
        e("mov dword ptr [r14 + r10 + 16], r11d")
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

    L.append(f".L_{name}_check_tail:")
    e("cmp r11d, r8d")
    e(f"jb .L_{name}_step")
    e(f"mov eax, dword ptr [rsp + {V_META + 4}]")
    e("cmp eax, 1")
    e(f"je .L_{name}_lone_scalar")

    L.append(".p2align 5")
    L.append(f".L_{name}_step:")
    for i in range(8):
        e(f"vpbroadcastd ymm{i}, dword ptr [r15 + {4 * i}]")
    for i in range(4):
        e(f"vmovdqa ymm{8 + i}, ymmword ptr [rsp + {V_IV + 32 * i}]")
    e("vpxor ymm12, ymm12, ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {V_D}], ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {V_D + 32}], ymm12")
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {V_IV + 128}]")
    e(f"vmovdqa ymmword ptr [rsp + {V_D + 64}], ymm12")
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {V_IV + 160}]")
    e(f"vmovdqa ymmword ptr [rsp + {V_D + 96}], ymm12")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
                doff = V_D + 32 * (di - 12)
                mx, my = sched[base + k], sched[base + k + 1]
                e(f"vmovdqa ymm12, ymmword ptr [rsp + {doff}]")
                if mx < nwords:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {V_MSG + 32 * mx}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm13")
                e(f"vpaddd {c}, {c}, ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 12")
                e(f"vpslld {b}, {b}, 20")
                e(f"vpor {b}, {b}, ymm15")
                if my < nwords:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {V_MSG + 32 * my}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm14")
                e(f"vpaddd {c}, {c}, ymm12")
                e(f"vmovdqa ymmword ptr [rsp + {doff}], ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 7")
                e(f"vpslld {b}, {b}, 25")
                e(f"vpor {b}, {b}, ymm15")

    for i in range(4):
        e(f"vpxor ymm{i}, ymm{i}, ymm{8 + i}")
        e(f"vmovdqa ymmword ptr [rsp + {V_MSG + 32 * (4 + i)}], ymm{i}")
    if out_words == 5:
        e(f"vpxor ymm4, ymm4, ymmword ptr [rsp + {V_D}]")
        e(f"vmovdqa ymmword ptr [rsp + {V_MSG + 256}], ymm4")
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {V_MSG + 96}]")
    e(f"vpaddd ymm12, ymm12, ymmword ptr [rsp + {V_ONE}]")
    e(f"vmovdqa ymmword ptr [rsp + {V_MSG + 96}], ymm12")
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
        emit_avx512_varlen("blake3_servil_avx512_chain32_varlen_trunc16", 8),
        emit_avx2("blake3_servil_avx2_chain32_trunc16", 8),
        emit_avx2_varlen("blake3_servil_avx2_chain32_varlen_trunc16", 8),
        emit_avx512_x32("blake3_servil_avx512_chain36_x32_trunc20", 9),
        emit_avx512("blake3_servil_avx512_chain36_trunc20", 9),
        emit_avx512_varlen("blake3_servil_avx512_chain36_varlen_trunc20", 9),
        emit_avx2("blake3_servil_avx2_chain36_trunc20", 9),
        emit_avx2_varlen("blake3_servil_avx2_chain36_varlen_trunc20", 9),
        '.section .note.GNU-stack,"",@progbits',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
