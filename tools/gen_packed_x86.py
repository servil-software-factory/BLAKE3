#!/usr/bin/env python3
"""Generate direct-load x86-64 AVX-512 and AVX2 kernels for Packed<16>,
Packed<32>, Packed<48>, and Packed<56> (#501, N=20).

Every kernel hashes contiguous packed one-block messages directly from input
memory with zero stack expansion, zero pointer table, and zero-word message
adds omitted at generation time.

System V x86-64 ABI (all twelve kernels):
  fn(input: *const u8, groups: u64, key: *const u32, flags: u32, out: *mut u8)
     rdi               rsi          rdx              ecx         r8
  - blake3_servil_avx512_packed{16,32,48,56}_x32: 32 messages/group (2x16 interleaved)
  - blake3_servil_avx512_packed{16,32,48,56}:     16 messages/group, 0-byte stack frame
  - blake3_servil_avx2_packed{16,32,48,56}:        8 messages/group, 608-byte frame
  Requires groups >= 1 (returns immediately if groups == 0).
  `flags` carries `CHUNK_START | CHUNK_END | ROOT | mode_flags` in bits `0..7`
  and optional mutually exclusive output-mode bits in bits `8..10`:
  - `0`       : 32-byte digests (standard)
  - `0x100`   : 16-byte truncated digests (`trunc16`, 4 words)
  - `0x200`   : 20-byte truncated digests (`trunc20`, 5 words)
  - `0x400`   : 40-byte single-block XOF digests (`xof40`, 10 words: `v[0..8]^v[8..16]` || `v[8..10]^key[0..2]`)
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

F_MSG = 0
F_D = 448      # 14 * 32 = 448 B (fits up to Packed<56>)
F_SCR = 576
FRAME = 608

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


def emit_avx512_load(L, nbytes, in_off=0):
    """Load 16 x nbytes from [rdi + in_off] into transposed message vectors
    zmm16..(16 + nwords - 1) using zmm0..3, zmm28..31 as scratch."""
    e = lambda s: L.append(f"    {s}")
    if nbytes == 16:
        for p in range(4):
            e(f"vmovdqu32 zmm{16 + p}, zmmword ptr [rdi + {in_off + 64 * p}]")
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
    elif nbytes == 32:
        for p in range(4):
            e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {in_off + 128 * p}]")
            e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {in_off + 128 * p + 64}]")
            e(f"vshufi32x4 zmm{16 + p}, zmm0, zmm1, 0x88")
            e(f"vshufi32x4 zmm{20 + p}, zmm0, zmm1, 0xdd")
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
        L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
    elif nbytes == 48:
        for p in range(4):
            base = in_off + 192 * p
            e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {base}]")
            e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {base + 64}]")
            e(f"vmovdqu32 zmm2, zmmword ptr [rdi + {base + 128}]")
            e("vshufi32x4 zmm28, zmm1, zmm2, 0x12")
            e(f"vshufi32x4 zmm{16 + p}, zmm0, zmm28, 0x8c")
            e("vshufi32x4 zmm28, zmm0, zmm1, 0x01")
            e("vshufi32x4 zmm29, zmm1, zmm2, 0x23")
            e(f"vshufi32x4 zmm{20 + p}, zmm28, zmm29, 0x88")
            e("vshufi32x4 zmm28, zmm0, zmm1, 0x12")
            e(f"vshufi32x4 zmm{24 + p}, zmm28, zmm2, 0xc8")
        L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm28", "zmm29", "zmm30", "zmm31"))
        L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm28", "zmm29", "zmm30", "zmm31"))
        L.extend(transpose4x4("zmm24", "zmm25", "zmm26", "zmm27", "zmm28", "zmm29", "zmm30", "zmm31"))
    elif nbytes == 56:
        # Three 16-byte groups (words 0..11) via exact-bounds xmm loads + insert.
        for g in range(3):
            off = 16 * g
            for p in range(4):
                e(f"vmovdqu xmm0, xmmword ptr [rdi + {in_off + (4 * p) * 56 + off}]")
                e(f"vinserti32x4 ymm0, ymm0, xmmword ptr [rdi + {in_off + (4 * p + 1) * 56 + off}], 1")
                e(f"vmovdqu xmm1, xmmword ptr [rdi + {in_off + (4 * p + 2) * 56 + off}]")
                e(f"vinserti32x4 ymm1, ymm1, xmmword ptr [rdi + {in_off + (4 * p + 3) * 56 + off}], 1")
                e(f"vinserti64x4 zmm{16 + 4 * g + p}, zmm0, ymm1, 1")
            b = 16 + 4 * g
            L.extend(transpose4x4(f"zmm{b}", f"zmm{b + 1}", f"zmm{b + 2}", f"zmm{b + 3}", "zmm28", "zmm29", "zmm30", "zmm31"))
        # Final 2 words (bytes 48..56) into zmm28 (w12) and zmm29 (w13) in
        # AVX512_LANES order [0,4,8,12 | 1,5,9,13 | 2,6,10,14 | 3,7,11,15].
        for q in range(4):
            e(f"vmovq xmm0, qword ptr [rdi + {in_off + q * 56 + 48}]")
            e(f"vpinsrq xmm0, xmm0, qword ptr [rdi + {in_off + (4 + q) * 56 + 48}], 1")
            e(f"vmovq xmm1, qword ptr [rdi + {in_off + (8 + q) * 56 + 48}]")
            e(f"vpinsrq xmm1, xmm1, qword ptr [rdi + {in_off + (12 + q) * 56 + 48}], 1")
            if q == 0:
                e("vmovdqa32 zmm2, zmm0")
                e("vmovdqa32 zmm3, zmm1")
            else:
                e(f"vinserti32x4 zmm2, zmm2, xmm0, {q}")
                e(f"vinserti32x4 zmm3, zmm3, xmm1, {q}")
        e("vpshufd zmm2, zmm2, 0xd8")
        e("vpshufd zmm3, zmm3, 0xd8")
        e("vpunpcklqdq zmm28, zmm2, zmm3")
        e("vpunpckhqdq zmm29, zmm2, zmm3")
    else:
        raise ValueError(nbytes)


def emit_avx512_store_trunc20(L, s_base, t0, t1, t2, t3, dst_reg, dst_off):
    """Store 16 x 20-byte truncated digests from state zmm{s_base..s_base+12}
    using scratch zmm{t0..t3} to [dst_reg + dst_off + 20*lane]."""
    e = lambda s: L.append(f"    {s}")
    for i in range(5):
        e(f"vpxord zmm{s_base + i}, zmm{s_base + i}, zmm{s_base + 8 + i}")
    L.extend(transpose4x4(
        f"zmm{s_base}", f"zmm{s_base + 1}", f"zmm{s_base + 2}", f"zmm{s_base + 3}",
        f"zmm{t0}", f"zmm{t1}", f"zmm{t2}", f"zmm{t3}",
    ))
    for p in range(4):
        for q in range(4):
            lane = 4 * p + q
            e(f"vextracti32x4 xmmword ptr [{dst_reg} + {dst_off + 20 * lane}], zmm{s_base + p}, {q}")
    # Word 4 sits in zmm{s_base+4} in AVX512_LANES order:
    # 128-bit chunk q holds lanes [0+q, 4+q, 8+q, 12+q].
    w4 = s_base + 4
    for q in range(4):
        if q == 0:
            e(f"vmovdqa32 xmm{t0}, xmm{w4}")
        else:
            e(f"vshufi32x4 zmm{t0}, zmm{w4}, zmm{w4}, {q}")
        e(f"vmovd dword ptr [{dst_reg} + {dst_off + 20 * q + 16}], xmm{t0}")
        for p in (1, 2, 3):
            e(f"vpshufd xmm{t0}, xmm{t0}, 0x39")
            e(f"vmovd dword ptr [{dst_reg} + {dst_off + 20 * (4 * p + q) + 16}], xmm{t0}")


def emit_avx512_store_xof40(L, s_base, t0, t1, t2, t3, key_reg, dst_reg, dst_off):
    """Store 16 x 40-byte single-block XOF digests from state zmm{s_base..s_base+15}
    using scratch zmm{t0..t3} to [dst_reg + dst_off + 40*lane]."""
    e = lambda s: L.append(f"    {s}")
    for i in range(8):
        e(f"vpxord zmm{s_base + i}, zmm{s_base + i}, zmm{s_base + 8 + i}")
    # Compute and store words 8..9 = v[8..9] ^ key[0..1] BEFORE transpose4x4
    # (which may reuse s_base+8..11 as scratch).
    e(f"vpbroadcastd zmm{t0}, dword ptr [{key_reg}]")
    e(f"vpbroadcastd zmm{t1}, dword ptr [{key_reg} + 4]")
    e(f"vpxord zmm{s_base + 8}, zmm{s_base + 8}, zmm{t0}")
    e(f"vpxord zmm{s_base + 9}, zmm{s_base + 9}, zmm{t1}")
    e(f"vpunpckldq zmm{t0}, zmm{s_base + 8}, zmm{s_base + 9}")
    e(f"vpunpckhdq zmm{t1}, zmm{s_base + 8}, zmm{s_base + 9}")
    for q in range(4):
        if q == 0:
            e(f"vmovdqa32 xmm{t2}, xmm{t0}")
            e(f"vmovdqa32 xmm{t3}, xmm{t1}")
        else:
            e(f"vshufi32x4 zmm{t2}, zmm{t0}, zmm{t0}, {q}")
            e(f"vshufi32x4 zmm{t3}, zmm{t1}, zmm{t1}, {q}")
        e(f"vmovq qword ptr [{dst_reg} + {dst_off + 40 * q + 32}], xmm{t2}")
        e(f"vpunpckhqdq xmm{t2}, xmm{t2}, xmm{t2}")
        e(f"vmovq qword ptr [{dst_reg} + {dst_off + 40 * (4 + q) + 32}], xmm{t2}")
        e(f"vmovq qword ptr [{dst_reg} + {dst_off + 40 * (8 + q) + 32}], xmm{t3}")
        e(f"vpunpckhqdq xmm{t3}, xmm{t3}, xmm{t3}")
        e(f"vmovq qword ptr [{dst_reg} + {dst_off + 40 * (12 + q) + 32}], xmm{t3}")

    L.extend(transpose4x4(
        f"zmm{s_base}", f"zmm{s_base + 1}", f"zmm{s_base + 2}", f"zmm{s_base + 3}",
        f"zmm{t0}", f"zmm{t1}", f"zmm{t2}", f"zmm{t3}",
    ))
    L.extend(transpose4x4(
        f"zmm{s_base + 4}", f"zmm{s_base + 5}", f"zmm{s_base + 6}", f"zmm{s_base + 7}",
        f"zmm{t0}", f"zmm{t1}", f"zmm{t2}", f"zmm{t3}",
    ))
    for p in range(4):
        for q in range(4):
            lane = 4 * p + q
            e(f"vextracti32x4 xmmword ptr [{dst_reg} + {dst_off + 40 * lane}], zmm{s_base + p}, {q}")
            e(f"vextracti32x4 xmmword ptr [{dst_reg} + {dst_off + 40 * lane + 16}], zmm{s_base + 4 + p}, {q}")


def emit_avx512(name, nbytes):
    nwords = nbytes // 4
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

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    emit_avx512_load(L, nbytes, in_off=0)

    for i in range(8):
        e(f"vpbroadcastd zmm{i}, dword ptr [rdx + {4 * i}]")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e(f"vpbroadcastd zmm{8 + i}, eax")
    e("vpxord zmm12, zmm12, zmm12")
    e("vpxord zmm13, zmm13, zmm13")
    e(f"mov eax, {nbytes}")
    e("vpbroadcastd zmm14, eax")
    e("mov eax, ecx")
    e("and eax, 255")
    e("vpbroadcastd zmm15, eax")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            cols = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, _, _, _, mx, _ in cols:
                if mx < nwords:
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
                if my < nwords:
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

    t16_lbl = f".L_{name}_t16"
    t20_lbl = f".L_{name}_t20"
    x40_lbl = f".L_{name}_x40"
    nxt_lbl = f".L_{name}_next"

    e("test ecx, 256")
    e(f"jnz {t16_lbl}")
    e("test ecx, 512")
    e(f"jnz {t20_lbl}")
    e("test ecx, 1024")
    e(f"jnz {x40_lbl}")

    for i in range(8):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
    L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm28", "zmm29", "zmm30", "zmm31"))
    L.extend(transpose4x4("zmm4", "zmm5", "zmm6", "zmm7", "zmm28", "zmm29", "zmm30", "zmm31"))
    for p in range(4):
        e(f"vshufi32x4 zmm28, zmm{p}, zmm{4 + p}, 0x44")
        e("vshufi32x4 zmm28, zmm28, zmm28, 0xd8")
        e(f"vmovdqu32 zmmword ptr [r8 + {128 * p}], zmm28")
        e(f"vshufi32x4 zmm29, zmm{p}, zmm{4 + p}, 0xee")
        e("vshufi32x4 zmm29, zmm29, zmm29, 0xd8")
        e(f"vmovdqu32 zmmword ptr [r8 + {128 * p + 64}], zmm29")
    e("add r8, 512")
    e(f"jmp {nxt_lbl}")

    L.append(f"{t16_lbl}:")
    for i in range(4):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
    L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm28", "zmm29", "zmm30", "zmm31"))
    e("vmovdqu32 zmmword ptr [r8], zmm0")
    e("vmovdqu32 zmmword ptr [r8 + 64], zmm1")
    e("vmovdqu32 zmmword ptr [r8 + 128], zmm2")
    e("vmovdqu32 zmmword ptr [r8 + 192], zmm3")
    e("add r8, 256")
    e(f"jmp {nxt_lbl}")

    L.append(f"{t20_lbl}:")
    emit_avx512_store_trunc20(L, 0, 28, 29, 30, 31, "r8", 0)
    e("add r8, 320")
    e(f"jmp {nxt_lbl}")

    L.append(f"{x40_lbl}:")
    emit_avx512_store_xof40(L, 0, 28, 29, 30, 31, "rdx", "r8", 0)
    e("add r8, 640")

    L.append(f"{nxt_lbl}:")
    e(f"add rdi, {16 * nbytes}")
    e("dec rsi")
    e(f"jnz {loop_lbl}")
    e("vzeroupper")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(".cfi_endproc")
    L.append(f".size {name}, .-{name}")
    return "\n".join(L)


def emit_avx512_x32(name, nbytes):
    """32-lane double-pumped (2x16 interleaved) AVX-512 Packed<16/32/48/56> kernel:
    Group A state in zmm0..15, Group B state in zmm16..31 (zero state spills),
    messages on 64-byte aligned L1 stack memory-folded into vpaddd."""
    nwords = nbytes // 4
    F_MA = 0
    F_MB = 64 * nwords
    F_IV = 2 * 64 * nwords
    FRAME = F_IV + 384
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

    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vpbroadcastd zmm0, eax")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 64 * i}], zmm0")
    e(f"mov eax, {nbytes}")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 256}], zmm0")
    e("mov eax, ecx")
    e("and eax, 255")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_IV + 320}], zmm0")

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    for in_off, dst_off in ((0, F_MA), (16 * nbytes, F_MB)):
        emit_avx512_load(L, nbytes, in_off=in_off)
        for i in range(nwords):
            e(f"vmovdqa32 zmmword ptr [rsp + {dst_off + 64 * i}], zmm{16 + i}")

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

    t16_lbl = f".L_{name}_t16"
    t20_lbl = f".L_{name}_t20"
    x40_lbl = f".L_{name}_x40"
    nxt_lbl = f".L_{name}_next"

    e("test ecx, 256")
    e(f"jnz {t16_lbl}")
    e("test ecx, 512")
    e(f"jnz {t20_lbl}")
    e("test ecx, 1024")
    e(f"jnz {x40_lbl}")

    for i in range(8):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
        e(f"vpxord zmm{16 + i}, zmm{16 + i}, zmm{24 + i}")

    # Untranspose Group A (zmm0..7) using zmm8..15 as temps.
    L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm8", "zmm9", "zmm10", "zmm11"))
    L.extend(transpose4x4("zmm4", "zmm5", "zmm6", "zmm7", "zmm12", "zmm13", "zmm14", "zmm15"))
    for p in range(4):
        e(f"vshufi32x4 zmm8, zmm{p}, zmm{4 + p}, 0x44")
        e("vshufi32x4 zmm8, zmm8, zmm8, 0xd8")
        e(f"vmovdqu32 zmmword ptr [r8 + {128 * p}], zmm8")
        e(f"vshufi32x4 zmm9, zmm{p}, zmm{4 + p}, 0xee")
        e("vshufi32x4 zmm9, zmm9, zmm9, 0xd8")
        e(f"vmovdqu32 zmmword ptr [r8 + {128 * p + 64}], zmm9")

    # Untranspose Group B (zmm16..23) using zmm0..7 as temps.
    L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm0", "zmm1", "zmm2", "zmm3"))
    L.extend(transpose4x4("zmm20", "zmm21", "zmm22", "zmm23", "zmm4", "zmm5", "zmm6", "zmm7"))
    for p in range(4):
        e(f"vshufi32x4 zmm0, zmm{16 + p}, zmm{20 + p}, 0x44")
        e("vshufi32x4 zmm0, zmm0, zmm0, 0xd8")
        e(f"vmovdqu32 zmmword ptr [r8 + {512 + 128 * p}], zmm0")
        e(f"vshufi32x4 zmm1, zmm{16 + p}, zmm{20 + p}, 0xee")
        e("vshufi32x4 zmm1, zmm1, zmm1, 0xd8")
        e(f"vmovdqu32 zmmword ptr [r8 + {512 + 128 * p + 64}], zmm1")
    e("add r8, 1024")
    e(f"jmp {nxt_lbl}")

    L.append(f"{t16_lbl}:")
    for i in range(4):
        e(f"vpxord zmm{i}, zmm{i}, zmm{8 + i}")
        e(f"vpxord zmm{16 + i}, zmm{16 + i}, zmm{24 + i}")
    L.extend(transpose4x4("zmm0", "zmm1", "zmm2", "zmm3", "zmm8", "zmm9", "zmm10", "zmm11"))
    e("vmovdqu32 zmmword ptr [r8], zmm0")
    e("vmovdqu32 zmmword ptr [r8 + 64], zmm1")
    e("vmovdqu32 zmmword ptr [r8 + 128], zmm2")
    e("vmovdqu32 zmmword ptr [r8 + 192], zmm3")
    L.extend(transpose4x4("zmm16", "zmm17", "zmm18", "zmm19", "zmm0", "zmm1", "zmm2", "zmm3"))
    e("vmovdqu32 zmmword ptr [r8 + 256], zmm16")
    e("vmovdqu32 zmmword ptr [r8 + 320], zmm17")
    e("vmovdqu32 zmmword ptr [r8 + 384], zmm18")
    e("vmovdqu32 zmmword ptr [r8 + 448], zmm19")
    e("add r8, 512")
    e(f"jmp {nxt_lbl}")

    L.append(f"{t20_lbl}:")
    emit_avx512_store_trunc20(L, 0, 8, 9, 10, 11, "r8", 0)
    emit_avx512_store_trunc20(L, 16, 0, 1, 2, 3, "r8", 320)
    e("add r8, 640")
    e(f"jmp {nxt_lbl}")

    L.append(f"{x40_lbl}:")
    # Group A uses zmm12..15 as temps (already consumed by vpxord zmm4..7, zmm12..15).
    emit_avx512_store_xof40(L, 0, 12, 13, 14, 15, "rdx", "r8", 0)
    emit_avx512_store_xof40(L, 16, 0, 1, 2, 3, "rdx", "r8", 640)
    e("add r8, 1280")

    L.append(f"{nxt_lbl}:")
    e(f"add rdi, {32 * nbytes}")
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


def emit_avx2(name, nbytes):
    nwords = nbytes // 4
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

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    if nbytes == 16:
        for p in range(4):
            e(f"vmovdqu ymm{p}, ymmword ptr [rdi + {32 * p}]")
        L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
        for i in range(4):
            e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * i}], ymm{i}")
    elif nbytes == 32:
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
    elif nbytes == 48:
        for p in range(4):
            base = 96 * p
            e(f"vmovdqu xmm{p}, xmmword ptr [rdi + {base}]")
            e(f"vinserti128 ymm{p}, ymm{p}, xmmword ptr [rdi + {base + 48}], 1")
            e(f"vmovdqu xmm{4 + p}, xmmword ptr [rdi + {base + 16}]")
            e(f"vinserti128 ymm{4 + p}, ymm{4 + p}, xmmword ptr [rdi + {base + 64}], 1")
        L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
        for i in range(4):
            e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * i}], ymm{i}")
        L.extend(transpose4x4("ymm4", "ymm5", "ymm6", "ymm7", "ymm8", "ymm9", "ymm10", "ymm11"))
        for i in range(4):
            e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + i)}], ymm{4 + i}")
        for p in range(4):
            base = 96 * p
            e(f"vmovdqu xmm{p}, xmmword ptr [rdi + {base + 32}]")
            e(f"vinserti128 ymm{p}, ymm{p}, xmmword ptr [rdi + {base + 80}], 1")
        L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
        for i in range(4):
            e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (8 + i)}], ymm{i}")
    elif nbytes == 56:
        for g in range(3):
            off = 16 * g
            for p in range(4):
                e(f"vmovdqu xmm{p}, xmmword ptr [rdi + {2 * p * 56 + off}]")
                e(f"vinserti128 ymm{p}, ymm{p}, xmmword ptr [rdi + {(2 * p + 1) * 56 + off}], 1")
            L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
            for i in range(4):
                e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 * g + i)}], ymm{i}")
        # Final 2 words (bytes 48..56) in AVX2_LANES order [0,2,4,6 | 1,3,5,7].
        e("vmovq xmm0, qword ptr [rdi + 48]")
        e("vpinsrq xmm0, xmm0, qword ptr [rdi + 160], 1")
        e("vmovq xmm1, qword ptr [rdi + 272]")
        e("vpinsrq xmm1, xmm1, qword ptr [rdi + 384], 1")
        e("vmovq xmm2, qword ptr [rdi + 104]")
        e("vpinsrq xmm2, xmm2, qword ptr [rdi + 216], 1")
        e("vmovq xmm3, qword ptr [rdi + 328]")
        e("vpinsrq xmm3, xmm3, qword ptr [rdi + 440], 1")
        e("vinserti128 ymm0, ymm0, xmm2, 1")
        e("vinserti128 ymm1, ymm1, xmm3, 1")
        e("vpshufd ymm0, ymm0, 0xd8")
        e("vpshufd ymm1, ymm1, 0xd8")
        e("vpunpcklqdq ymm2, ymm0, ymm1")
        e("vpunpckhqdq ymm3, ymm0, ymm1")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * 12}], ymm2")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * 13}], ymm3")
    else:
        raise ValueError(nbytes)

    for i in range(8):
        e(f"vpbroadcastd ymm{i}, dword ptr [rdx + {4 * i}]")
    for i in range(4):
        e(f"mov eax, {IV[i]}")
        e("vmovd xmm12, eax")
        e(f"vpbroadcastd ymm{8 + i}, xmm12")
    e("vpxor ymm12, ymm12, ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D}], ymm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 32}], ymm12")
    e(f"mov eax, {nbytes}")
    e("vmovd xmm12, eax")
    e("vpbroadcastd ymm12, xmm12")
    e(f"vmovdqa ymmword ptr [rsp + {F_D + 64}], ymm12")
    e("mov eax, ecx")
    e("and eax, 255")
    e("vmovd xmm12, eax")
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

    t16_lbl = f".L_{name}_t16"
    t20_lbl = f".L_{name}_t20"
    x40_lbl = f".L_{name}_x40"
    nxt_lbl = f".L_{name}_next"

    for i in range(4):
        e(f"vpxor ymm{i}, ymm{i}, ymm{8 + i}")
    e("test ecx, 256")
    e(f"jnz {t16_lbl}")
    e("test ecx, 512")
    e(f"jnz {t20_lbl}")
    e("test ecx, 1024")
    e(f"jnz {x40_lbl}")

    for i in range(4):
        e(f"vpxor ymm{4 + i}, ymm{4 + i}, ymmword ptr [rsp + {F_D + 32 * i}]")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    L.extend(transpose4x4("ymm4", "ymm5", "ymm6", "ymm7", "ymm8", "ymm9", "ymm10", "ymm11"))
    for p in range(4):
        e(f"vperm2i128 ymm8, ymm{p}, ymm{4 + p}, 0x20")
        e(f"vperm2i128 ymm9, ymm{p}, ymm{4 + p}, 0x31")
        e(f"vmovdqu ymmword ptr [r8 + {64 * p}], ymm8")
        e(f"vmovdqu ymmword ptr [r8 + {64 * p + 32}], ymm9")
    e("add r8, 256")
    e(f"jmp {nxt_lbl}")

    L.append(f"{t16_lbl}:")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    e("vmovdqu ymmword ptr [r8], ymm0")
    e("vmovdqu ymmword ptr [r8 + 32], ymm1")
    e("vmovdqu ymmword ptr [r8 + 64], ymm2")
    e("vmovdqu ymmword ptr [r8 + 96], ymm3")
    e("add r8, 128")
    e(f"jmp {nxt_lbl}")

    L.append(f"{t20_lbl}:")
    e(f"vpxor ymm4, ymm4, ymmword ptr [rsp + {F_D}]")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    for p in range(4):
        e(f"vmovdqu xmmword ptr [r8 + {20 * (2 * p)}], xmm{p}")
        e(f"vextracti128 xmmword ptr [r8 + {20 * (2 * p + 1)}], ymm{p}, 1")
    # Word 4 in ymm4: low 128-bit holds lanes [0,2,4,6], high holds [1,3,5,7].
    for q in range(2):
        if q == 0:
            e("vmovdqa xmm8, xmm4")
        else:
            e("vperm2i128 ymm8, ymm4, ymm4, 1")
        e(f"vmovd dword ptr [r8 + {20 * q + 16}], xmm8")
        for p in (1, 2, 3):
            e("vpshufd xmm8, xmm8, 0x39")
            e(f"vmovd dword ptr [r8 + {20 * (2 * p + q) + 16}], xmm8")
    e("add r8, 160")
    e(f"jmp {nxt_lbl}")

    L.append(f"{x40_lbl}:")
    for i in range(4):
        e(f"vpxor ymm{4 + i}, ymm{4 + i}, ymmword ptr [rsp + {F_D + 32 * i}]")
    # Words 8..9 = ymm8 ^ key[0], ymm9 ^ key[1] before transpose clobbers ymm8..11.
    e("vpbroadcastd ymm12, dword ptr [rdx]")
    e("vpbroadcastd ymm15, dword ptr [rdx + 4]")
    e("vpxor ymm8, ymm8, ymm12")
    e("vpxor ymm9, ymm9, ymm15")
    e("vpunpckldq ymm10, ymm8, ymm9")
    e("vpunpckhdq ymm11, ymm8, ymm9")
    for q in range(2):
        if q == 0:
            e("vmovdqa xmm12, xmm10")
            e("vmovdqa xmm15, xmm11")
        else:
            e("vperm2i128 ymm12, ymm10, ymm10, 1")
            e("vperm2i128 ymm15, ymm11, ymm11, 1")
        e(f"vmovq qword ptr [r8 + {40 * q + 32}], xmm12")
        e("vpunpckhqdq xmm12, xmm12, xmm12")
        e(f"vmovq qword ptr [r8 + {40 * (2 + q) + 32}], xmm12")
        e(f"vmovq qword ptr [r8 + {40 * (4 + q) + 32}], xmm15")
        e("vpunpckhqdq xmm15, xmm15, xmm15")
        e(f"vmovq qword ptr [r8 + {40 * (6 + q) + 32}], xmm15")
    L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
    L.extend(transpose4x4("ymm4", "ymm5", "ymm6", "ymm7", "ymm8", "ymm9", "ymm10", "ymm11"))
    for p in range(4):
        e(f"vmovdqu xmmword ptr [r8 + {40 * (2 * p)}], xmm{p}")
        e(f"vmovdqu xmmword ptr [r8 + {40 * (2 * p) + 16}], xmm{4 + p}")
        e(f"vextracti128 xmmword ptr [r8 + {40 * (2 * p + 1)}], ymm{p}, 1")
        e(f"vextracti128 xmmword ptr [r8 + {40 * (2 * p + 1) + 16}], ymm{4 + p}, 1")
    e("add r8, 320")

    L.append(f"{nxt_lbl}:")
    e(f"add rdi, {8 * nbytes}")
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
        "// Generated by tools/gen_packed_x86.py; direct-load Packed<16/32/48/56> contract in its header.",
        ".intel_syntax noprefix\n.text",
    ]
    for n in (16, 32, 48, 56):
        parts.append(emit_avx512_x32(f"blake3_servil_avx512_packed{n}_x32", n))
    for n in (16, 32, 48, 56):
        parts.append(emit_avx512(f"blake3_servil_avx512_packed{n}", n))
    for n in (16, 32, 48, 56):
        parts.append(emit_avx2(f"blake3_servil_avx2_packed{n}", n))
    parts.append('.section .note.GNU-stack,"",@progbits')
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
