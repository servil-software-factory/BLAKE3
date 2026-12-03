#!/usr/bin/env python3
"""Generate direct-load x86-64 AVX-512 (32-lane double-pumped & 16-lane) and
AVX2 (8-lane) in-place 16-byte Merkle pair-folding kernels for
`TreeHasher::hash_pairs_16_trunc16`.

Each pair `i` hashes the 48-byte message:
  [prefix(12) || (start_u + i).to_le_bytes()(4) || children[2*i](16) || children[2*i+1](16)]
and writes the first 16 bytes of the BLAKE3 digest to `out[i]`.

System V x86-64 ABI:
  fn(
      children: *const u8,  // rdi: 32 * W * groups bytes (16 B left || 16 B right per pair)
      groups: u64,          // rsi: number of W-pair groups
      prefix: *const u32,   // rdx: 3 x u32 (12-byte domain prefix)
      start_and_flags: u64, // rcx: (start_u as u32) | ((root_flags as u64) << 32)
      key: *const u32,      // r8:  8 x u32 key words
      out: *mut u8,         // r9:  16 * W * groups bytes
  )

Emits:
  - blake3_servil_avx512_pairs16_x32_trunc16: 32 pairs/group (2x16 interleaved)
  - blake3_servil_avx512_pairs16_trunc16:     16 pairs/group
  - blake3_servil_avx2_pairs16_trunc16:        8 pairs/group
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


def emit_avx512(name):
    """16-lane AVX-512 pairs16_trunc16 kernel:
    zmm16..18 = broadcast prefix[0..2] (persistent across groups!),
    zmm19 = u + [0..15] (incremented by +16 each group),
    zmm20..27 = transposed 32-byte children pairs,
    zmm0..15 = compression state."""
    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    loop_lbl = f".L_{name}_loop"
    done_lbl = f".L_{name}_done"

    e("endbr64")
    e("test rsi, rsi")
    e(f"jz {done_lbl}")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    e("and rsp, -64")
    e("sub rsp, 64")

    # Build lane offset vector matching the transpose4x4 lane permutation
    # [0,4,8,12 | 1,5,9,13 | 2,6,10,14 | 3,7,11,15], add start_u -> zmm19.
    avx512_lanes = [0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15]
    for i, lane in enumerate(avx512_lanes):
        e(f"mov dword ptr [rsp + {4 * i}], {lane}")
    e("vpbroadcastd zmm19, ecx")
    e("vpaddd zmm19, zmm19, zmmword ptr [rsp]")

    # Broadcast prefix[0..2] once into zmm16..18.
    for i in range(3):
        e(f"vpbroadcastd zmm{16 + i}, dword ptr [rdx + {4 * i}]")

    # r10d = root_flags (high 32 bits of rcx)
    e("mov r10, rcx")
    e("shr r10, 32")

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    # Load 16 x 32 B = 512 B from children (rdi) into m[4..11] = zmm20..27.
    for p in range(4):
        e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {128 * p}]")
        e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {128 * p + 64}]")
        e(f"vshufi32x4 zmm{20 + p}, zmm0, zmm1, 0x88")
        e(f"vshufi32x4 zmm{24 + p}, zmm0, zmm1, 0xdd")
    L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
    L.extend(transpose4x4("zmm24", "zmm25", "zmm26", "zmm27", "zmm28", "zmm29", "zmm30", "zmm31"))

    for i in range(8):
        e(f"vpbroadcastd zmm{i}, dword ptr [r8 + {4 * i}]")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e(f"vpbroadcastd zmm{8 + i}, eax")
    e("vpxord zmm12, zmm12, zmm12")
    e("vpxord zmm13, zmm13, zmm13")
    e("mov eax, 48")
    e("vpbroadcastd zmm14, eax")
    e("vpbroadcastd zmm15, r10d")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            cols = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, _, _, _, mx, _ in cols:
                if mx < 12:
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
                if my < 12:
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

    # Truncated 16-byte output: h[0..3] = v[0..3] ^ v[8..11], 256 B stored.
    # Lanes are [0,4,8,12 | 1,5,9,13 | 2,6,10,14 | 3,7,11,15], so
    # transpose4x4(zmm0..3) directly produces [0..3], [4..7], [8..11], [12..15].
    for i in range(4):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
    L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm28", "zmm29", "zmm30", "zmm31"))
    e("vmovdqu32 zmmword ptr [r9], zmm0")
    e("vmovdqu32 zmmword ptr [r9 + 64], zmm1")
    e("vmovdqu32 zmmword ptr [r9 + 128], zmm2")
    e("vmovdqu32 zmmword ptr [r9 + 192], zmm3")

    e("mov eax, 16")
    e("vpbroadcastd zmm28, eax")
    e("vpaddd zmm19, zmm19, zmm28")
    e("add rdi, 512")
    e("add r9, 256")
    e("dec rsi")
    e(f"jnz {loop_lbl}")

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


def emit_avx512_x32(name):
    """32-lane double-pumped (2x16 interleaved) AVX-512 pairs16_trunc16 kernel:
    Group A state in zmm0..15, Group B state in zmm16..31 (zero state spills),
    shared prefix[0..2] + per-group counter u + transposed children on aligned L1 stack."""
    F_PFX = 0         # 3 * 64 = 192 B (shared prefix[0..2])
    F_UA = 192        # 64 B (Group A u vector)
    F_UB = 256        # 64 B (Group B u vector)
    F_MA = 320        # 8 * 64 = 512 B (Group A children words 4..11)
    F_MB = 832        # 8 * 64 = 512 B (Group B children words 4..11)
    F_IV = 1344       # 6 * 64 = 384 B (IV0..3, blen=48, flags)
    F_STEP = 1728     # 64 B (broadcast 32)
    FRAME = 1792
    assert FRAME % 64 == 0 and FRAME < 4096

    def msg_addr(is_b, w):
        if w < 3:
            return F_PFX + 64 * w
        if w == 3:
            return F_UB if is_b else F_UA
        return (F_MB if is_b else F_MA) + 64 * (w - 4)

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    loop_lbl = f".L_{name}_loop"
    done_lbl = f".L_{name}_done"

    e("endbr64")
    e("test rsi, rsi")
    e(f"jz {done_lbl}")

    e("push rbp")
    L.append(".cfi_def_cfa_offset 16")
    L.append(".cfi_offset rbp, -16")
    e("mov rbp, rsp")
    L.append(".cfi_def_cfa_register rbp")
    e("and rsp, -64")
    e(f"sub rsp, {FRAME}")

    # Shared prefix[0..2] once.
    for i in range(3):
        e(f"vpbroadcastd zmm0, dword ptr [rdx + {4 * i}]")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_PFX + 64 * i}], zmm0")

    # Initial u vectors matching transpose4x4 lane order:
    # F_UA = start_u + [0,4,8,12, 1,5,9,13, 2,6,10,14, 3,7,11,15], F_UB = F_UA + 16.
    avx512_lanes = [0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15]
    for i, lane in enumerate(avx512_lanes):
        e(f"mov dword ptr [rsp + {F_UA + 4 * i}], {lane}")
        e(f"mov dword ptr [rsp + {F_UB + 4 * i}], {16 + lane}")
    e("vpbroadcastd zmm0, ecx")
    e(f"vpaddd zmm1, zmm0, zmmword ptr [rsp + {F_UA}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UA}], zmm1")
    e(f"vpaddd zmm2, zmm0, zmmword ptr [rsp + {F_UB}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UB}], zmm2")

    # Broadcast 32 into F_STEP.
    e("mov eax, 32")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_STEP}], zmm0")

    # Broadcast IV[0..3], blen=48, flags.
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vpbroadcastd zmm0, eax")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 64 * i}], zmm0")
    e("mov eax, 48")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 256}], zmm0")
    e("mov r10, rcx")
    e("shr r10, 32")
    e("vpbroadcastd zmm0, r10d")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 320}], zmm0")

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    for in_off, dst_off in ((0, F_MA), (512, F_MB)):
        for p in range(4):
            e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {in_off + 128 * p}]")
            e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {in_off + 128 * p + 64}]")
            e(f"vshufi32x4 zmm{16 + p}, zmm0, zmm1, 0x88")
            e(f"vshufi32x4 zmm{20 + p}, zmm0, zmm1, 0xdd")
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
        L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
        for w in range(8):
            e(f"vmovdqa32 zmmword ptr [rsp + {dst_off + 64 * w}], zmm{16 + w}")

    for i in range(8):
        e(f"vpbroadcastd zmm{i}, dword ptr [r8 + {4 * i}]")
        e(f"vmovdqa32 zmm{16 + i}, zmm{i}")
    for i in range(4):
        e(f"vmovdqa32 zmm{8 + i}, zmmword ptr [rsp + {F_IV + 64 * i}]")
        e(f"vmovdqa32 zmm{24 + i}, zmm{8 + i}")
    e("vpxord zmm12, zmm12, zmm12")
    e("vpxord zmm13, zmm13, zmm13")
    e("vpxord zmm28, zmm28, zmm28")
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
                if mx < 12:
                    e(f"vpaddd {aA}, {aA}, zmmword ptr [rsp + {msg_addr(False, mx)}]")
                    e(f"vpaddd {aB}, {aB}, zmmword ptr [rsp + {msg_addr(True, mx)}]")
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
                if my < 12:
                    e(f"vpaddd {aA}, {aA}, zmmword ptr [rsp + {msg_addr(False, my)}]")
                    e(f"vpaddd {aB}, {aB}, zmmword ptr [rsp + {msg_addr(True, my)}]")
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

    L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm8", "zmm9", "zmm10", "zmm11"))
    e("vmovdqu32 zmmword ptr [r9], zmm0")
    e("vmovdqu32 zmmword ptr [r9 + 64], zmm1")
    e("vmovdqu32 zmmword ptr [r9 + 128], zmm2")
    e("vmovdqu32 zmmword ptr [r9 + 192], zmm3")

    L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm0", "zmm1", "zmm2", "zmm3"))
    e("vmovdqu32 zmmword ptr [r9 + 256], zmm16")
    e("vmovdqu32 zmmword ptr [r9 + 320], zmm17")
    e("vmovdqu32 zmmword ptr [r9 + 384], zmm18")
    e("vmovdqu32 zmmword ptr [r9 + 448], zmm19")

    # Advance counters F_UA, F_UB by +32.
    e(f"vmovdqa32 zmm0, zmmword ptr [rsp + {F_STEP}]")
    e(f"vpaddd zmm1, zmm0, zmmword ptr [rsp + {F_UA}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UA}], zmm1")
    e(f"vpaddd zmm2, zmm0, zmmword ptr [rsp + {F_UB}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UB}], zmm2")

    e("add rdi, 1024")
    e("add r9, 512")
    e("dec rsi")
    e(f"jnz {loop_lbl}")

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


def emit_avx2(name):
    """8-lane AVX2 pairs16_trunc16 kernel."""
    F_MSG = 0      # 12 * 32 = 384 B (m[0..2] prefix, m[3] u, m[4..11] children)
    F_D = 384      # 4 * 32 = 128 B (spilled d row v12..15)
    F_SCR = 512    # 32 B scratch (ROT tables + step)
    F_STEP = 544   # 32 B broadcast 8
    FRAME = 576
    assert FRAME % 32 == 0

    L = [
        ".p2align 6",
        f".global {name}",
        f".hidden {name}",
        f".type {name}, @function",
        f"{name}:",
        ".cfi_startproc",
    ]
    e = lambda s: L.append(f"    {s}")

    loop_lbl = f".L_{name}_loop"
    done_lbl = f".L_{name}_done"

    e("endbr64")
    e("test rsi, rsi")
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

    # Broadcast prefix[0..2] once into F_MSG + 0/32/64.
    for i in range(3):
        e(f"vpbroadcastd ymm0, dword ptr [rdx + {4 * i}]")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * i}], ymm0")

    # Initial u vector in F_MSG + 96 matching AVX2 transpose4x4 lane order
    # [0, 2, 4, 6 | 1, 3, 5, 7].
    avx2_lanes = [0, 2, 4, 6, 1, 3, 5, 7]
    for i, lane in enumerate(avx2_lanes):
        e(f"mov dword ptr [rsp + {F_MSG + 96 + 4 * i}], {lane}")
    e("vmovd xmm0, ecx")
    e("vpbroadcastd ymm0, xmm0")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_MSG + 96}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm0")

    # Broadcast 8 into F_STEP.
    e("mov eax, 8")
    e("vmovd xmm0, eax")
    e("vpbroadcastd ymm0, xmm0")
    e(f"vmovdqa ymmword ptr [rsp + {F_STEP}], ymm0")

    e("mov r10, rcx")
    e("shr r10, 32")

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    # Load 8 x 32 B = 256 B children into m[4..11].
    for p in range(4):
        e(f"vmovdqu ymm8, ymmword ptr [rdi + {64 * p}]")
        e(f"vmovdqu ymm9, ymmword ptr [rdi + {64 * p + 32}]")
        e(f"vperm2i128 ymm{p}, ymm8, ymm9, 0x20")
        e(f"vperm2i128 ymm{4 + p}, ymm8, ymm9, 0x31")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{i}")
    L.extend(transpose4x4("ymm4", "ymm5", "ymm6", "ymm7", "ymm8", "ymm9", "ymm10", "ymm11"))
    for i in range(4):
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (8 + i)}], ymm{4 + i}")

    for i in range(8):
        e(f"vpbroadcastd ymm{i}, dword ptr [r8 + {4 * i}]")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vmovd xmm12, eax")
        e(f"vpbroadcastd ymm{8 + i}, xmm12")
    e("vpxor ymm12, ymm12, ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D}], ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 32}], ymm12")
    e("mov eax, 48")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 64}], ymm12")
    e("vmovd xmm12, r10d")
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
                if mx < 12:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * mx}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm13")
                e(f"vpaddd {c}, {c}, ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 12")
                e(f"vpslld {b}, {b}, 20")
                e(f"vpor {b}, {b}, ymm15")
                if my < 12:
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
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    e("vmovdqu ymmword ptr [r9], ymm0")
    e("vmovdqu ymmword ptr [r9 + 32], ymm1")
    e("vmovdqu ymmword ptr [r9 + 64], ymm2")
    e("vmovdqu ymmword ptr [r9 + 96], ymm3")

    e(f"vmovdqa ymm0, ymmword ptr [rsp + {F_MSG + 96}]")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_STEP}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm0")
    e("add rdi, 256")
    e("add r9, 128")
    e("dec rsi")
    e(f"jnz {loop_lbl}")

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


def main():
    parts = [
        "// Generated by tools/gen_pairs_x86.py; direct-load x86-64 pairs16_trunc16 contract in its header.",
        ".intel_syntax noprefix\n.text",
        emit_avx512_x32("blake3_servil_avx512_pairs16_x32_trunc16"),
        emit_avx512("blake3_servil_avx512_pairs16_trunc16"),
        emit_avx2("blake3_servil_avx2_pairs16_trunc16"),
        '.section .note.GNU-stack,"",@progbits',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
