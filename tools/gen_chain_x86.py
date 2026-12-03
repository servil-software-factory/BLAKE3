#!/usr/bin/env python3
"""Generate c/blake3_chain_x86-64_unix.S: x86-64 AVX-512 (32-lane double-pumped,
16-lane, and single-entry 16-lane variable-length) and AVX2 (8-lane and
single-entry 8-lane variable-length) fused multi-step 32-byte hash-chain
kernels (#584).

Each 32-byte chain slot holds `[prefix12 || start_step_u32_le || state16]`.
For each step `s in 0..steps`:

    state_{s+1} = BLAKE3_compress(key, [prefix12, start_step + s, state_s],
                                  len=32, counter=0, flags)[..16]

Fixed-step System V x86-64 ABI (32-lane AVX-512, 16-lane AVX-512, 8-lane AVX2):
  fn(
      init: *const u8,   // rdi: lanes * groups * 32 bytes
      groups: u64,       // rsi: number of groups (0 returns early)
      key: *const u32,   // rdx: 8 x u32 key words
      flags: u32,        // ecx: root block flags
      out: *mut u8,      // r8:  lanes * groups * 16 bytes
      steps: u32,        // r9d: number of iterations (0 returns early)
  )

Variable-length System V x86-64 ABI (16-lane AVX-512, 8-lane AVX2):
  fn(
      init: *const u8,      // rdi: n * 32 bytes (base slice)
      steps: *const u32,    // rsi: n * 4 bytes (base slice)
      order: *const usize,  // rdx: optional LPT-ordered nonzero u64 indices;
                            //      NULL => in-asm counting sort (n <= 128, steps[i] <= 64)
      n_and_flags: u64,     // rcx: (n as u32) | ((root_flags as u64) << 32)
      key: *const u32,      // r8:  8 x u32 key words
      out: *mut u8,         // r9:  n * 16 bytes (base slice)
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

F_MSG = 0      # 8 x 32 B = 256 B
F_D = 256      # 4 x 32 B = 128 B
F_ONE = 384    # 32 B ([1u32; 8])
F_SCR = 416    # 32 B
FRAME = 448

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


def emit_inline_scalar_drain(L, prefix, sc_off, scd_off, key_reg, flags_off, rem_off, out_ptr_off):
    """Inline pure-GPR lone-outlier scalar chain drainer (leaf, no CALL).

    Preconditions:
      - `[rsp + sc_off..sc_off+32]` holds the 32-byte chain slot
      - `[rsp + rem_off]` holds `rem > 0`
      - `key_reg` (`r15`) holds `*const u32` key pointer
      - `[rsp + flags_off]` holds `u32` root flags
      - `[rsp + out_ptr_off]` holds `*mut u8` destination for the 16-byte digest
    Clobbers all GPRs except `rsp`, `rbp`, and `r15`.
    """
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
    e(f"mov dword ptr [rsp + {scd_off + 8}], 32")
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
                if mx < 8:
                    e(f"add {a}, dword ptr [rsp + {sc_off + 4 * mx}]")
                e(f"add {a}, {b}")
                e(f"xor {DT}, {a}")
                e(f"ror {DT}, 16")
                e(f"add {c}, {DT}")
                e(f"xor {b}, {c}")
                e(f"ror {b}, 12")
                if my < 8:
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
    e(f"mov {DT}, dword ptr [rsp + {sc_off + 12}]")
    e(f"inc {DT}")
    e(f"mov dword ptr [rsp + {sc_off + 12}], {DT}")
    e(f"mov {DT}, dword ptr [rsp + {rem_off}]")
    e(f"dec {DT}")
    e(f"mov dword ptr [rsp + {rem_off}], {DT}")
    e(f"jnz .L_{prefix}_sc_step")
    e(f"mov r14, qword ptr [rsp + {out_ptr_off}]")
    for i in range(4):
        e(f"mov dword ptr [r14 + {4 * i}], {S[i]}")


def emit_avx512_x32(name):
    """32-lane double-pumped (2x16 interleaved) AVX-512 fixed-step kernel:
    Group A state in zmm0..15, Group B state in zmm16..31 (zero state spills),
    messages on 64-byte aligned L1 stack memory-folded into vpaddd."""
    F_MA = 0        # 8 x 64 B = 512 B
    F_MB = 512      # 8 x 64 B = 512 B
    F_ONE = 1024    # 64 B ([1u32; 16])
    F_IV = 1088     # 6 x 64 B = 384 B (IV0..3, 32, flags)
    X32_FRAME = 1472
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
    e("mov eax, 32")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 256}], zmm0")
    e("vpbroadcastd zmm0, ecx")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 320}], zmm0")

    L.append(".p2align 5")
    L.append(f"{group_lbl}:")

    for in_off, dst_off in ((0, F_MA), (512, F_MB)):
        for p in range(4):
            e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {in_off + 128 * p}]")
            e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {in_off + 128 * p + 64}]")
            e(f"vshufi32x4 zmm{16 + p}, zmm0, zmm1, 0x88")
            e(f"vshufi32x4 zmm{20 + p}, zmm0, zmm1, 0xdd")
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
        L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
        for i in range(8):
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
                if mx < 8:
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
                if my < 8:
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

    for i in range(4):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
        e(f"vpxord zmm{16 + i}, zmm{16 + i}, zmm{24 + i}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 64 * (4 + i)}], zmm{i}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 64 * (4 + i)}], zmm{16 + i}")
    e(f"vmovdqa32 zmm4, zmmword ptr [rsp + {F_MA + 192}]")
    e(f"vmovdqa32 zmm20, zmmword ptr [rsp + {F_MB + 192}]")
    e(f"vpaddd zmm4, zmm4, zmmword ptr [rsp + {F_ONE}]")
    e(f"vpaddd zmm20, zmm20, zmmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MA + 192}], zmm4")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_MB + 192}], zmm20")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    # zmm0..3 = Group A final digests, zmm16..19 = Group B final digests.
    L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm8", "zmm9", "zmm10", "zmm11"))
    L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm24", "zmm25", "zmm26", "zmm27"))
    for p in range(4):
        e(f"vmovdqu32 zmmword ptr [r8 + {64 * p}], zmm{p}")
    for p in range(4):
        e(f"vmovdqu32 zmmword ptr [r8 + {256 + 64 * p}], zmm{16 + p}")

    e("add rdi, 1024")
    e("add r8, 512")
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


def emit_avx512(name):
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

    for p in range(4):
        e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {128 * p}]")
        e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {128 * p + 64}]")
        e(f"vshufi32x4 zmm{16 + p}, zmm0, zmm1, 0x88")
        e(f"vshufi32x4 zmm{20 + p}, zmm0, zmm1, 0xdd")
    L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
    L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))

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
    e("mov eax, 32")
    e("vpbroadcastd zmm14, eax")
    e("vpbroadcastd zmm15, ecx")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            cols = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, _, _, _, mx, _ in cols:
                if mx < 8:
                    e(f"vpaddd {a}, {a}, zmm{16 + mx}")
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
                if my < 8:
                    e(f"vpaddd {a}, {a}, zmm{16 + my}")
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
    e("vpaddd zmm19, zmm19, zmm24")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    # Transpose zmm20..zmm23 -> 4 x 64 B contiguous 16-byte digests (256 B total).
    L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
    for p in range(4):
        e(f"vmovdqu32 zmmword ptr [r8 + {64 * p}], zmm{20 + p}")

    e("add rdi, 512")
    e("add r8, 256")
    e("dec rsi")
    e(f"jnz {group_lbl}")
    e("vzeroupper")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def emit_avx512_varlen(name):
    """Single-entry 16-lane AVX-512 variable-length chain kernel:
    - order == NULL: copies st==0 directly and counting-sorts nonzero steps (<= 64, n <= 128)
      into stack u64 order[] in LPT (descending) order.
    - order != NULL: reads n distinct LPT-ordered u64 indices from `order` (arbitrary steps > 0).
    - Keeps all 16 chains transposed in zmm16..23 across the entire wave, refilling finished
      lanes in place via single-lane masked `vpbroadcastd zmm{k3}, [src]` (zero re-transpose).
    - Inline lone-outlier scalar drain when `next == nz` and `active_count == 1`.
    """
    F_CNT = 0        # 65 x u32 -> 288 B (0..288)
    F_ORD = 320      # 128 x u64 = 1,024 B (320..1344) — matches usize on x86-64!
    F_IDX = 1344     # 16 x u64 = 128 B (1344..1472) active caller indices
    F_IV  = 1472     # 6 x 64 B = 384 B (1472..1856) IV0..3, 32, flags
    F_KEY = 1856     # 8 x 64 B = 512 B (1856..2368) pre-broadcasted key[0..7]
    F_SPILL = 2368   # 9 x 64 B = 576 B (2368..2944): zmm16..23 (512 B) + zmm25 (64 B)
    F_SC  = 2944     # 32 B lone-outlier scalar buffer (2944..2976)
    F_SCD = 2976     # 16 B scalar d0..d3 (2976..2992)
    F_META = 2992    # 64 B metadata: +0=flags, +4=acnt, +8=sc_rem, +16=sc_out_ptr, +24=ord_ptr
    V_FRAME = 3072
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

    # Persistent registers during SIMD phase:
    #   r12 = init, r13 = steps, r14 = out, r15 = key
    #   r8d = nz (count in active order array), r11d = next_ord_pos
    #   r10d = active 16-bit lane mask, ebx = root_flags
    #   [rsp + F_META + 24] = ord_ptr (either caller's `order` or `&rsp[F_ORD]`)
    e("mov r12, rdi")
    e("mov r13, rsi")
    e("mov r14, r9")
    e("mov r15, r8")
    e("mov rbx, rcx")
    e("shr rbx, 32")           # ebx = root_flags
    e(f"mov dword ptr [rsp + {F_META}], ebx")
    e("mov r8d, eax")          # r8d = n (if order != NULL, nz == n)

    e("test rdx, rdx")
    e(f"jz .L_{name}_csort")
    e(f"mov qword ptr [rsp + {F_META + 24}], rdx")
    e(f"jmp .L_{name}_order_ready")

    # In-assembly counting sort (order == NULL; caller guarantees n <= 128, steps[i] <= 64).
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
    # st == 0: copy init[i][16..32] -> out[i]
    e("mov r10, rax")
    e("shl r10, 5")
    e("vmovdqu xmm1, xmmword ptr [r12 + r10 + 16]")
    e("mov r10, rax")
    e("shl r10, 4")
    e("vmovdqu xmmword ptr [r14 + r10], xmm1")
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

    # Descending prefix sums (max_st down to 1).
    e("xor eax, eax")
    e("mov ecx, r9d")
    L.append(f".L_{name}_pref:")
    e(f"mov r10d, dword ptr [rsp + {F_CNT} + rcx*4]")
    e(f"mov dword ptr [rsp + {F_CNT} + rcx*4], eax")
    e("add eax, r10d")
    e("dec ecx")
    e(f"jnz .L_{name}_pref")

    # Scatter nonzero caller indices (as u64) into F_ORD[0..nz].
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
    # Pre-broadcast constants once.
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vpbroadcastd zmm0, eax")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 64 * i}], zmm0")
    e("mov eax, 32")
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
    for m in range(16, 24):
        e(f"vpxord zmm{m}, zmm{m}, zmm{m}")

    # Load initial min(nz, 16) lanes using running single-bit mask in esi.
    e("mov r11d, 16")
    e("cmp r8d, r11d")
    e("cmovb r11d, r8d")
    e(f"mov dword ptr [rsp + {F_META + 4}], r11d")  # active_count = r11d
    e(f"mov rdx, qword ptr [rsp + {F_META + 24}]")  # ord_ptr
    e("xor eax, eax")      # lane = 0
    e("mov esi, 1")        # lane bit = 1 << lane
    e("xor r10d, r10d")    # active mask accumulator
    L.append(f".L_{name}_init_lane:")
    e("mov rcx, qword ptr [rdx + rax*8]")           # caller idx (u64)
    e(f"mov qword ptr [rsp + {F_IDX} + rax*8], rcx")
    e("mov r9d, dword ptr [r13 + rcx*4]")           # rem
    e("or r10d, esi")
    e("kmovw k3, esi")
    e("vpbroadcastd zmm25{k3}, r9d")
    e("shl rcx, 5")
    for w in range(8):
        e(f"vpbroadcastd zmm{16 + w}{{k3}}, dword ptr [r12 + rcx + {4 * w}]")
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
                if mx < 8:
                    e(f"vpaddd {a}, {a}, zmm{16 + mx}")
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
                if my < 8:
                    e(f"vpaddd {a}, {a}, zmm{16 + my}")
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
    e("vpaddd zmm19{k4}, zmm19, zmm24")
    e("vpsubd zmm25{k4}, zmm25, zmm24")
    e("vpcmpeqd k2, zmm25, zmm26")
    e("kmovw eax, k2")
    e("and eax, r10d")
    e(f"jz .L_{name}_step")

    # Spill state words zmm20..23 so we can extract finished lanes cleanly.
    for i in range(4):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_SPILL + 64 * (4 + i)}], zmm{20 + i}")
    e(f"mov rbx, qword ptr [rsp + {F_META + 24}]")  # ord_ptr
    e("xor ecx, ecx")      # lane = 0
    e("mov esi, 1")        # lane bit = 1 << lane
    L.append(f".L_{name}_fin_loop:")
    e("test eax, 1")
    e(f"jz .L_{name}_fin_skip")
    e(f"mov rdx, qword ptr [rsp + {F_IDX} + rcx*8]")
    e("shl rdx, 4")
    for w in range(4):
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
    e("shl rdx, 5")
    for w in range(8):
        e(f"vpbroadcastd zmm{16 + w}{{k3}}, dword ptr [r12 + rdx + {4 * w}]")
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

    # Inline lone-outlier scalar drain (exactly one bit set in r10d).
    L.append(f".L_{name}_lone_scalar:")
    for w in range(8):
        e(f"vmovdqa32 zmmword ptr [rsp + {F_SPILL + 64 * w}], zmm{16 + w}")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_SPILL + 512}], zmm25")
    e("vzeroupper")
    e("xor ecx, ecx")
    L.append(f".L_{name}_find_lone:")
    e("test r10d, 1")
    e(f"jnz .L_{name}_found_lone")
    e("shr r10d, 1")
    e("inc ecx")
    e(f"jmp .L_{name}_find_lone")
    L.append(f".L_{name}_found_lone:")
    for w in range(8):
        e(f"mov eax, dword ptr [rsp + {F_SPILL + 64 * w} + rcx*4]")
        e(f"mov dword ptr [rsp + {F_SC + 4 * w}], eax")
    e(f"mov eax, dword ptr [rsp + {F_SPILL + 512} + rcx*4]")
    e(f"mov dword ptr [rsp + {F_META + 8}], eax")
    e(f"mov rax, qword ptr [rsp + {F_IDX} + rcx*8]")
    e("shl rax, 4")
    e("add rax, r14")
    e(f"mov qword ptr [rsp + {F_META + 16}], rax")
    emit_inline_scalar_drain(L, name, F_SC, F_SCD, "r15", F_META, F_META + 8, F_META + 16)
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


def emit_avx2(name):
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
    e("mov eax, 32")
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
                if mx < 8:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * mx}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm13")
                e(f"vpaddd {c}, {c}, ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 12")
                e(f"vpslld {b}, {b}, 20")
                e(f"vpor {b}, {b}, ymm15")
                if my < 8:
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
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {F_MSG + 96}]")
    e(f"vpaddd ymm12, ymm12, ymmword ptr [rsp + {F_ONE}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm12")
    e("dec r10d")
    e(f"jnz {step_lbl}")

    # ymm0..ymm3 ALREADY hold the final 4 state words after the last step!
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for p in range(4):
        e(f"vmovdqu ymmword ptr [r8 + {32 * p}], ymm{p}")

    e("add rdi, 256")
    e("add r8, 128")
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


def emit_avx2_varlen(name):
    """Single-entry 8-lane AVX2 variable-length chain kernel:
    - order == NULL: copies st==0 directly and counting-sorts nonzero steps (<= 64, n <= 128).
    - order != NULL: reads n distinct LPT-ordered u64 indices from `order` (arbitrary steps > 0).
    - Keeps all 8 lanes transposed in `[rsp + F_MSG]`, refilling finished lanes in place
      (zero re-transpose) and draining a lone remaining chain inline on scalar integer regs.
    """
    V_MSG  = 0       # 8 x 32 B = 256 B
    V_D    = 256     # 4 x 32 B = 128 B
    V_ONE  = 384     # 32 B
    V_IV   = 416     # 6 x 32 B = 192 B (IV0..3, 32, flags)
    V_REM  = 608     # 8 x u32 = 32 B
    V_IDX  = 640     # 8 x u64 = 64 B
    V_CNT  = 704     # 65 x u32 -> 288 B (704..992)
    V_ORD  = 992     # 128 x u64 = 1,024 B (992..2016)
    V_SCR  = 2016    # 32 B
    V_SC   = 2048    # 32 B scalar buffer
    V_SCD  = 2080    # 16 B scalar d0..d3
    V_META = 2096    # 64 B metadata: +0=flags, +4=acnt, +8=sc_rem, +16=sc_out_ptr, +24=ord_ptr
    V_FRAME = 2176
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
    e("mov r10, rax")
    e("shl r10, 5")
    e("vmovdqu xmm1, xmmword ptr [r12 + r10 + 16]")
    e("mov r10, rax")
    e("shl r10, 4")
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
    e("mov eax, 32")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {V_IV + 128}], ymm12")
    e("vmovd xmm12, ebx")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {V_IV + 160}], ymm12")

    e("vpxor ymm0, ymm0, ymm0")
    for off in range(V_MSG, V_MSG + 256, 32):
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
    e("shl rcx, 5")
    for w in range(8):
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
                if mx < 8:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {V_MSG + 32 * mx}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm13")
                e(f"vpaddd {c}, {c}, ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 12")
                e(f"vpslld {b}, {b}, 20")
                e(f"vpor {b}, {b}, ymm15")
                if my < 8:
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
    e("shl rdx, 4")
    for w in range(4):
        e(f"mov r9d, dword ptr [rsp + {V_MSG + 32 * (4 + w)} + rcx*4]")
        e(f"mov dword ptr [r14 + rdx + {4 * w}], r9d")
    e("cmp r11d, r8d")
    e(f"jae .L_{name}_deact")
    e("mov rdx, qword ptr [rbx + r11*8]")
    e("inc r11d")
    e(f"mov qword ptr [rsp + {V_IDX} + rcx*8], rdx")
    e("mov r9d, dword ptr [r13 + rdx*4]")
    e(f"mov dword ptr [rsp + {V_REM} + rcx*4], r9d")
    e("shl rdx, 5")
    for w in range(8):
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
    for w in range(8):
        e(f"mov eax, dword ptr [rsp + {V_MSG + 32 * w} + rcx*4]")
        e(f"mov dword ptr [rsp + {V_SC + 4 * w}], eax")
    e(f"mov eax, dword ptr [rsp + {V_REM} + rcx*4]")
    e(f"mov dword ptr [rsp + {V_META + 8}], eax")
    e(f"mov rax, qword ptr [rsp + {V_IDX} + rcx*8]")
    e("shl rax, 4")
    e("add rax, r14")
    e(f"mov qword ptr [rsp + {V_META + 16}], rax")
    emit_inline_scalar_drain(L, name, V_SC, V_SCD, "r15", V_META, V_META + 8, V_META + 16)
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
        emit_avx512_x32("blake3_servil_avx512_chain32_x32_trunc16"),
        emit_avx512("blake3_servil_avx512_chain32_trunc16"),
        emit_avx512_varlen("blake3_servil_avx512_chain32_varlen_trunc16"),
        emit_avx2("blake3_servil_avx2_chain32_trunc16"),
        emit_avx2_varlen("blake3_servil_avx2_chain32_varlen_trunc16"),
        '.section .note.GNU-stack,"",@progbits',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
