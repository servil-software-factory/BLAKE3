#!/usr/bin/env python3
"""Generate direct-load x86-64 AVX-512 (32-lane double-pumped & 16-lane) and
AVX2 (8-lane) in-place Merkle pair-folding kernels for:
  - `TreeHasher::hash_pairs_16_trunc16` (16 B children -> 48 B input -> 16 B output)

Each pair `i` hashes the `(16 + 2 * N)`-byte message:
  [prefix(12) || (start_u + i).to_le_bytes()(4) || children[2*i](N) || children[2*i+1](N)]
and writes the first `N` bytes of the BLAKE3 digest to `out[i]`.

System V x86-64 ABI:
  fn(
      children: *const u8,  // rdi: (2 * N) * W * groups bytes
      groups: u64,          // rsi: number of W-pair groups
      prefix: *const u32,   // rdx: 3 x u32 (12-byte domain prefix)
      start_and_flags: u64, // rcx: (start_u as u32) | ((root_flags as u64) << 32)
      key: *const u32,      // r8:  8 x u32 key words
      out: *mut u8,         // r9:  N * W * groups bytes
  )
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


def emit_avx512_load_pairs(L, child_len, dst_base, in_off=0):
    """Load 16 x (2*child_len) bytes from [rdi + in_off] into transposed
    zmm{dst_base .. dst_base + 2*child_len/4 - 1}. Uses zmm0..3 and
    zmm28..31 (for child_len=16) or zmm30..31/zmm0..3 (for child_len=20)."""
    e = lambda s: L.append(f"    {s}")
    pair_bytes = 2 * child_len
    if child_len == 16:
        for p in range(4):
            e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {in_off + 128 * p}]")
            e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {in_off + 128 * p + 64}]")
            e(f"vshufi32x4 zmm{dst_base + p}, zmm0, zmm1, 0x88")
            e(f"vshufi32x4 zmm{dst_base + 4 + p}, zmm0, zmm1, 0xdd")
        L.extend(transpose4x4(
            f"zmm{dst_base}", f"zmm{dst_base + 1}", f"zmm{dst_base + 2}", f"zmm{dst_base + 3}",
            "zmm28", "zmm29", "zmm30", "zmm31",
        ))
        L.extend(transpose4x4(
            f"zmm{dst_base + 4}", f"zmm{dst_base + 5}", f"zmm{dst_base + 6}", f"zmm{dst_base + 7}",
            "zmm28", "zmm29", "zmm30", "zmm31",
        ))
    elif child_len == 20:
        # 40 B/pair: two 16-byte groups (words 0..7) + one 8-byte tail (words 8..9).
        for g in range(2):
            off = 16 * g
            for p in range(4):
                e(f"vmovdqu xmm0, xmmword ptr [rdi + {in_off + (4 * p) * pair_bytes + off}]")
                e(f"vinserti32x4 ymm0, ymm0, xmmword ptr [rdi + {in_off + (4 * p + 1) * pair_bytes + off}], 1")
                e(f"vmovdqu xmm1, xmmword ptr [rdi + {in_off + (4 * p + 2) * pair_bytes + off}]")
                e(f"vinserti32x4 ymm1, ymm1, xmmword ptr [rdi + {in_off + (4 * p + 3) * pair_bytes + off}], 1")
                e(f"vinserti64x4 zmm{dst_base + 4 * g + p}, zmm0, ymm1, 1")
            b = dst_base + 4 * g
            L.extend(transpose4x4(f"zmm{b}", f"zmm{b + 1}", f"zmm{b + 2}", f"zmm{b + 3}", "zmm0", "zmm1", "zmm2", "zmm3"))
        for q in range(4):
            e(f"vmovq xmm0, qword ptr [rdi + {in_off + q * pair_bytes + 32}]")
            e(f"vpinsrq xmm0, xmm0, qword ptr [rdi + {in_off + (4 + q) * pair_bytes + 32}], 1")
            e(f"vmovq xmm1, qword ptr [rdi + {in_off + (8 + q) * pair_bytes + 32}]")
            e(f"vpinsrq xmm1, xmm1, qword ptr [rdi + {in_off + (12 + q) * pair_bytes + 32}], 1")
            if q == 0:
                e("vmovdqa32 zmm2, zmm0")
                e("vmovdqa32 zmm3, zmm1")
            else:
                e(f"vinserti32x4 zmm2, zmm2, xmm0, {q}")
                e(f"vinserti32x4 zmm3, zmm3, xmm1, {q}")
        e("vpshufd zmm2, zmm2, 0xd8")
        e("vpshufd zmm3, zmm3, 0xd8")
        e(f"vpunpcklqdq zmm{dst_base + 8}, zmm2, zmm3")
        e(f"vpunpckhqdq zmm{dst_base + 9}, zmm2, zmm3")
    elif child_len == 24:
        # 48 B/pair: four pairs = 192 B = three full ZMM loads per p-group.
        for p in range(4):
            base = in_off + 192 * p
            e(f"vmovdqu32 zmm0, zmmword ptr [rdi + {base}]")
            e(f"vmovdqu32 zmm1, zmmword ptr [rdi + {base + 64}]")
            e(f"vmovdqu32 zmm2, zmmword ptr [rdi + {base + 128}]")
            e("vshufi32x4 zmm3, zmm1, zmm2, 0x12")
            e(f"vshufi32x4 zmm{dst_base + p}, zmm0, zmm3, 0x8c")
            e("vshufi32x4 zmm3, zmm0, zmm1, 0x01")
            e("vshufi32x4 zmm4, zmm1, zmm2, 0x23")
            e(f"vshufi32x4 zmm{dst_base + 4 + p}, zmm3, zmm4, 0x88")
            e("vshufi32x4 zmm3, zmm0, zmm1, 0x12")
            e(f"vshufi32x4 zmm{dst_base + 8 + p}, zmm3, zmm2, 0xc8")
        for g in (0, 4, 8):
            b = dst_base + g
            L.extend(transpose4x4(f"zmm{b}", f"zmm{b + 1}", f"zmm{b + 2}", f"zmm{b + 3}", "zmm0", "zmm1", "zmm2", "zmm3"))
    else:
        raise ValueError(child_len)


def emit_x86_hoist_r0(L, msg_bytes, store_word):
    """Precompute the 16 Round-0 hoisted initial state words S0[0..15] in scalar
    GPRs (clobbering eax, ecx, r10d, r11d; reads [r8] key and [rdx] prefix;
    expects caller to have already saved flags to S0[15] before calling!)."""
    e = lambda s: L.append(f"    {s}")
    # Column 0 (0, 4, 8, 12) with m0 = prefix[0], m1 = prefix[1].
    e("mov eax, dword ptr [r8]")
    e("mov ecx, dword ptr [r8 + 16]")
    e("add eax, ecx")
    e("add eax, dword ptr [rdx]")
    e("mov r11d, eax")
    e("ror r11d, 16")
    e(f"mov r10d, {IV[0]}")
    e("add r10d, r11d")
    e("xor ecx, r10d")
    e("ror ecx, 12")
    e("add eax, ecx")
    e("add eax, dword ptr [rdx + 4]")
    e("xor r11d, eax")
    e("ror r11d, 8")
    e("add r10d, r11d")
    e("xor ecx, r10d")
    e("ror ecx, 7")
    store_word(0, "eax")
    store_word(4, "ecx")
    store_word(8, "r10d")
    store_word(12, "r11d")
    # Column 1 half-1 (1, 5, 9, 13) with m2 = prefix[2].
    e("mov eax, dword ptr [r8 + 4]")
    e("mov ecx, dword ptr [r8 + 20]")
    e("add eax, ecx")
    e("add eax, dword ptr [rdx + 8]")
    e("mov r11d, eax")
    e("ror r11d, 16")
    e(f"mov r10d, {IV[1]}")
    e("add r10d, r11d")
    e("xor ecx, r10d")
    e("ror ecx, 12")
    store_word(1, "eax")
    store_word(5, "ecx")
    store_word(9, "r10d")
    store_word(13, "r11d")
    # Columns 2 & 3 pre-adds (k2+k6, k3+k7), k6, k7, IV[2..3], msg_bytes.
    e("mov eax, dword ptr [r8 + 8]")
    e("add eax, dword ptr [r8 + 24]")
    store_word(2, "eax")
    e("mov eax, dword ptr [r8 + 12]")
    e("add eax, dword ptr [r8 + 28]")
    store_word(3, "eax")
    e("mov eax, dword ptr [r8 + 24]")
    store_word(6, "eax")
    e("mov eax, dword ptr [r8 + 28]")
    store_word(7, "eax")
    e(f"mov eax, {IV[2]}")
    store_word(10, "eax")
    e(f"mov eax, {IV[3]}")
    store_word(11, "eax")
    e(f"mov eax, {msg_bytes}")
    store_word(14, "eax")


def emit_avx512_store_trunc(L, child_len, s_base, t0, t1, t2, t3, dst_reg, dst_off):
    e = lambda s: L.append(f"    {s}")
    nwords = child_len // 4
    for i in range(nwords):
        e(f"vpxord zmm{s_base + i}, zmm{s_base + i}, zmm{s_base + 8 + i}")
    if child_len == 24:
        e(f"vpunpckldq zmm{t0}, zmm{s_base + 4}, zmm{s_base + 5}")
        e(f"vpunpckhdq zmm{t1}, zmm{s_base + 4}, zmm{s_base + 5}")
        for q in range(4):
            if q == 0:
                e(f"vmovdqa32 xmm{t2}, xmm{t0}")
                e(f"vmovdqa32 xmm{t3}, xmm{t1}")
            else:
                e(f"vshufi32x4 zmm{t2}, zmm{t0}, zmm{t0}, {q}")
                e(f"vshufi32x4 zmm{t3}, zmm{t1}, zmm{t1}, {q}")
            e(f"vmovq qword ptr [{dst_reg} + {dst_off + 24 * q + 16}], xmm{t2}")
            e(f"vpunpckhqdq xmm{t2}, xmm{t2}, xmm{t2}")
            e(f"vmovq qword ptr [{dst_reg} + {dst_off + 24 * (4 + q) + 16}], xmm{t2}")
            e(f"vmovq qword ptr [{dst_reg} + {dst_off + 24 * (8 + q) + 16}], xmm{t3}")
            e(f"vpunpckhqdq xmm{t3}, xmm{t3}, xmm{t3}")
            e(f"vmovq qword ptr [{dst_reg} + {dst_off + 24 * (12 + q) + 16}], xmm{t3}")
    L.extend(transpose4x4(
        f"zmm{s_base}", f"zmm{s_base + 1}", f"zmm{s_base + 2}", f"zmm{s_base + 3}",
        f"zmm{t0}", f"zmm{t1}", f"zmm{t2}", f"zmm{t3}",
    ))
    if child_len == 16:
        for p in range(4):
            e(f"vmovdqu32 zmmword ptr [{dst_reg} + {dst_off + 64 * p}], zmm{s_base + p}")
    elif child_len == 20:
        for p in range(4):
            for q in range(4):
                lane = 4 * p + q
                e(f"vextracti32x4 xmmword ptr [{dst_reg} + {dst_off + 20 * lane}], zmm{s_base + p}, {q}")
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
    elif child_len == 24:
        for p in range(4):
            for q in range(4):
                lane = 4 * p + q
                e(f"vextracti32x4 xmmword ptr [{dst_reg} + {dst_off + 24 * lane}], zmm{s_base + p}, {q}")
    else:
        raise ValueError(child_len)


def emit_avx512(name, child_len):
    """16-lane AVX-512 pairs{16,20}_trunc{16,20} kernel:
    zmm16..18 = broadcast prefix[0..2] (persistent across groups!),
    zmm19 = u + [0..15] (incremented by +16 each group),
    zmm20..(20+2*child_len/4-1) = transposed child pairs,
    zmm0..15 = compression state."""
    pair_bytes = 2 * child_len
    msg_bytes = 16 + pair_bytes
    msg_words = msg_bytes // 4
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

    avx512_lanes = [0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15]
    for i, lane in enumerate(avx512_lanes):
        e(f"mov dword ptr [rsp + {4 * i}], {lane}")
    e("vpbroadcastd zmm19, ecx")
    e("vpaddd zmm19, zmm19, zmmword ptr [rsp]")

    for i in range(3):
        e(f"vpbroadcastd zmm{16 + i}, dword ptr [rdx + {4 * i}]")

    e("mov r10, rcx")
    e("shr r10, 32")
    e("mov dword ptr [rsp + 60], r10d")
    emit_x86_hoist_r0(L, msg_bytes, lambda idx, reg: e(f"mov dword ptr [rsp + {4 * idx}], {reg}"))

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    emit_avx512_load_pairs(L, child_len, dst_base=20, in_off=0)

    for i in range(16):
        e(f"vpbroadcastd zmm{i}, dword ptr [rsp + {4 * i}]")

    # Round 0 Columns: Col 0 and Col 1 half-1 + k2+k6/k3+k7 are precomputed in S0.
    for a, b, c, d, mx in (("zmm2", "zmm6", "zmm10", "zmm14", 4), ("zmm3", "zmm7", "zmm11", "zmm15", 6)):
        e(f"vpaddd {a}, {a}, zmm{16 + mx}")
    for a, _, _, d, _ in (("zmm2", "zmm6", "zmm10", "zmm14", 4), ("zmm3", "zmm7", "zmm11", "zmm15", 6)):
        e(f"vpxord {d}, {d}, {a}")
    for _, _, _, d, _ in (("zmm2", "zmm6", "zmm10", "zmm14", 4), ("zmm3", "zmm7", "zmm11", "zmm15", 6)):
        e(f"vprord {d}, {d}, 16")
    for _, _, c, d, _ in (("zmm2", "zmm6", "zmm10", "zmm14", 4), ("zmm3", "zmm7", "zmm11", "zmm15", 6)):
        e(f"vpaddd {c}, {c}, {d}")
    for _, b, c, _, _ in (("zmm2", "zmm6", "zmm10", "zmm14", 4), ("zmm3", "zmm7", "zmm11", "zmm15", 6)):
        e(f"vpxord {b}, {b}, {c}")
    for _, b, _, _, _ in (("zmm2", "zmm6", "zmm10", "zmm14", 4), ("zmm3", "zmm7", "zmm11", "zmm15", 6)):
        e(f"vprord {b}, {b}, 12")
    r0_h2 = [
        ("zmm1", "zmm5", "zmm9", "zmm13", 3),
        ("zmm2", "zmm6", "zmm10", "zmm14", 5),
        ("zmm3", "zmm7", "zmm11", "zmm15", 7),
    ]
    for a, _, _, _, my in r0_h2:
        e(f"vpaddd {a}, {a}, zmm{16 + my}")
    for a, b, _, _, _ in r0_h2:
        e(f"vpaddd {a}, {a}, {b}")
    for a, _, _, d, _ in r0_h2:
        e(f"vpxord {d}, {d}, {a}")
    for _, _, _, d, _ in r0_h2:
        e(f"vprord {d}, {d}, 8")
    for _, _, c, d, _ in r0_h2:
        e(f"vpaddd {c}, {c}, {d}")
    for _, b, c, _, _ in r0_h2:
        e(f"vpxord {b}, {b}, {c}")
    for _, b, _, _, _ in r0_h2:
        e(f"vprord {b}, {b}, 7")

    for r in range(7):
        sched = SCHEDULE[r]
        steps = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in steps:
            cols = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, _, _, _, mx, _ in cols:
                if mx < msg_words:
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
                if my < msg_words:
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

    emit_avx512_store_trunc(L, child_len, 0, 28, 29, 30, 31, "r9", 0)

    e("mov eax, 16")
    e("vpbroadcastd zmm28, eax")
    e("vpaddd zmm19, zmm19, zmm28")
    e(f"add rdi, {16 * pair_bytes}")
    e(f"add r9, {16 * child_len}")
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


def emit_avx512_x32(name, child_len):
    """32-lane double-pumped (2x16 interleaved) AVX-512 pairs{16,20}_trunc{16,20} kernel."""
    pair_bytes = 2 * child_len
    pair_words = pair_bytes // 4
    msg_bytes = 16 + pair_bytes
    msg_words = msg_bytes // 4

    F_PFX = 0                              # 3 * 64 = 192 B
    F_UA = 192                             # 64 B
    F_UB = 256                             # 64 B
    F_MA = 320                             # pair_words * 64 B
    F_MB = F_MA + 64 * pair_words          # pair_words * 64 B
    F_R0 = F_MB + 64 * pair_words          # 16 * 64 = 1024 B (hoisted S0[0..15])
    F_STEP = F_R0 + 1024                   # 64 B
    FRAME = F_STEP + 64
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

    for i in range(3):
        e(f"vpbroadcastd zmm0, dword ptr [rdx + {4 * i}]")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_PFX + 64 * i}], zmm0")

    avx512_lanes = [0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15]
    for i, lane in enumerate(avx512_lanes):
        e(f"mov dword ptr [rsp + {F_UA + 4 * i}], {lane}")
        e(f"mov dword ptr [rsp + {F_UB + 4 * i}], {16 + lane}")
    e("vpbroadcastd zmm0, ecx")
    e(f"vpaddd zmm1, zmm0, zmmword ptr [rsp + {F_UA}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UA}], zmm1")
    e(f"vpaddd zmm2, zmm0, zmmword ptr [rsp + {F_UB}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UB}], zmm2")

    e("mov eax, 32")
    e("vpbroadcastd zmm0, eax")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_STEP}], zmm0")

    e("mov r10, rcx")
    e("shr r10, 32")
    e("vpbroadcastd zmm0, r10d")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_R0 + 64 * 15}], zmm0")
    def store_r0_zmm(idx, reg):
        e(f"vpbroadcastd zmm0, {reg}")
        e(f"vmovdqa32 zmmword ptr [rsp + {F_R0 + 64 * idx}], zmm0")
    emit_x86_hoist_r0(L, msg_bytes, store_r0_zmm)

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    for in_off, dst_off in ((0, F_MA), (16 * pair_bytes, F_MB)):
        emit_avx512_load_pairs(L, child_len, dst_base=16, in_off=in_off)
        for w in range(pair_words):
            e(f"vmovdqa32 zmmword ptr [rsp + {dst_off + 64 * w}], zmm{16 + w}")

    for i in range(16):
        e(f"vmovdqa32 zmm{i}, zmmword ptr [rsp + {F_R0 + 64 * i}]")
        e(f"vmovdqa32 zmm{16 + i}, zmm{i}")

    # Round 0 Columns: Col 0 and Col 1 half-1 + k2+k6/k3+k7 are precomputed in F_R0.
    r0_h1 = [(2, 6, 10, 14, 4), (3, 7, 11, 15, 6)]
    for ai, _, _, _, mx in r0_h1:
        e(f"vpaddd zmm{ai}, zmm{ai}, zmmword ptr [rsp + {msg_addr(False, mx)}]")
        e(f"vpaddd zmm{16 + ai}, zmm{16 + ai}, zmmword ptr [rsp + {msg_addr(True, mx)}]")
    for ai, _, _, di, _ in r0_h1:
        e(f"vpxord zmm{di}, zmm{di}, zmm{ai}")
        e(f"vpxord zmm{16 + di}, zmm{16 + di}, zmm{16 + ai}")
    for _, _, _, di, _ in r0_h1:
        e(f"vprord zmm{di}, zmm{di}, 16")
        e(f"vprord zmm{16 + di}, zmm{16 + di}, 16")
    for _, _, ci, di, _ in r0_h1:
        e(f"vpaddd zmm{ci}, zmm{ci}, zmm{di}")
        e(f"vpaddd zmm{16 + ci}, zmm{16 + ci}, zmm{16 + di}")
    for _, bi, ci, _, _ in r0_h1:
        e(f"vpxord zmm{bi}, zmm{bi}, zmm{ci}")
        e(f"vpxord zmm{16 + bi}, zmm{16 + bi}, zmm{16 + ci}")
    for _, bi, _, _, _ in r0_h1:
        e(f"vprord zmm{bi}, zmm{bi}, 12")
        e(f"vprord zmm{16 + bi}, zmm{16 + bi}, 12")

    r0_h2 = [(1, 5, 9, 13, 3), (2, 6, 10, 14, 5), (3, 7, 11, 15, 7)]
    for ai, _, _, _, my in r0_h2:
        e(f"vpaddd zmm{ai}, zmm{ai}, zmmword ptr [rsp + {msg_addr(False, my)}]")
        e(f"vpaddd zmm{16 + ai}, zmm{16 + ai}, zmmword ptr [rsp + {msg_addr(True, my)}]")
    for ai, bi, _, _, _ in r0_h2:
        e(f"vpaddd zmm{ai}, zmm{ai}, zmm{bi}")
        e(f"vpaddd zmm{16 + ai}, zmm{16 + ai}, zmm{16 + bi}")
    for ai, _, _, di, _ in r0_h2:
        e(f"vpxord zmm{di}, zmm{di}, zmm{ai}")
        e(f"vpxord zmm{16 + di}, zmm{16 + di}, zmm{16 + ai}")
    for _, _, _, di, _ in r0_h2:
        e(f"vprord zmm{di}, zmm{di}, 8")
        e(f"vprord zmm{16 + di}, zmm{16 + di}, 8")
    for _, _, ci, di, _ in r0_h2:
        e(f"vpaddd zmm{ci}, zmm{ci}, zmm{di}")
        e(f"vpaddd zmm{16 + ci}, zmm{16 + ci}, zmm{16 + di}")
    for _, bi, ci, _, _ in r0_h2:
        e(f"vpxord zmm{bi}, zmm{bi}, zmm{ci}")
        e(f"vpxord zmm{16 + bi}, zmm{16 + bi}, zmm{16 + ci}")
    for _, bi, _, _, _ in r0_h2:
        e(f"vprord zmm{bi}, zmm{bi}, 7")
        e(f"vprord zmm{16 + bi}, zmm{16 + bi}, 7")

    for r in range(7):
        sched = SCHEDULE[r]
        steps = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in steps:
            colsA = [(f"zmm{ai}", f"zmm{bi}", f"zmm{ci}", f"zmm{di}", sched[base + k], sched[base + k + 1])
                     for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            colsB = [(f"zmm{16 + ai}", f"zmm{16 + bi}", f"zmm{16 + ci}", f"zmm{16 + di}", sched[base + k], sched[base + k + 1])
                     for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for (aA, _, _, _, mx, _), (aB, _, _, _, _, _) in zip(colsA, colsB):
                if mx < msg_words:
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
                if my < msg_words:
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

    emit_avx512_store_trunc(L, child_len, 0, 8, 9, 10, 11, "r9", 0)
    emit_avx512_store_trunc(L, child_len, 16, 0, 1, 2, 3, "r9", 16 * child_len)

    e(f"vmovdqa32 zmm0, zmmword ptr [rsp + {F_STEP}]")
    e(f"vpaddd zmm1, zmm0, zmmword ptr [rsp + {F_UA}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UA}], zmm1")
    e(f"vpaddd zmm2, zmm0, zmmword ptr [rsp + {F_UB}]")
    e(f"vmovdqa32 zmmword ptr [rsp + {F_UB}], zmm2")

    e(f"add rdi, {32 * pair_bytes}")
    e(f"add r9, {32 * child_len}")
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


def emit_avx2(name, child_len):
    """8-lane AVX2 pairs{16,20}_trunc{16,20} kernel."""
    pair_bytes = 2 * child_len
    msg_bytes = 16 + pair_bytes
    msg_words = msg_bytes // 4

    F_MSG = 0                  # msg_words * 32 B
    F_D = 32 * msg_words       # 4 * 32 = 128 B
    F_SCR = F_D + 128          # 32 B
    F_STEP = F_SCR + 32        # 32 B
    F_R0 = F_STEP + 32         # 16 * 4 = 64 B (scalar hoisted S0[0..15])
    FRAME = F_R0 + 64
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

    for i in range(3):
        e(f"vpbroadcastd ymm0, dword ptr [rdx + {4 * i}]")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * i}], ymm0")

    avx2_lanes = [0, 2, 4, 6, 1, 3, 5, 7]
    for i, lane in enumerate(avx2_lanes):
        e(f"mov dword ptr [rsp + {F_MSG + 96 + 4 * i}], {lane}")
    e("vmovd xmm0, ecx")
    e("vpbroadcastd ymm0, xmm0")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_MSG + 96}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm0")

    e("mov eax, 8")
    e("vmovd xmm0, eax")
    e("vpbroadcastd ymm0, xmm0")
    e(f"vmovdqa ymmword ptr [rsp + {F_STEP}], ymm0")

    e("mov r10, rcx")
    e("shr r10, 32")
    e(f"mov dword ptr [rsp + {F_R0 + 60}], r10d")
    emit_x86_hoist_r0(L, msg_bytes, lambda idx, reg: e(f"mov dword ptr [rsp + {F_R0 + 4 * idx}], {reg}"))

    L.append(".p2align 5")
    L.append(f"{loop_lbl}:")

    if child_len == 16:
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
    elif child_len == 20:
        for g in range(2):
            off = 16 * g
            for p in range(4):
                e(f"vmovdqu xmm{p}, xmmword ptr [rdi + {2 * p * pair_bytes + off}]")
                e(f"vinserti128 ymm{p}, ymm{p}, xmmword ptr [rdi + {(2 * p + 1) * pair_bytes + off}], 1")
            L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
            for i in range(4):
                e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + 4 * g + i)}], ymm{i}")
        e(f"vmovq xmm0, qword ptr [rdi + {0 * pair_bytes + 32}]")
        e(f"vpinsrq xmm0, xmm0, qword ptr [rdi + {2 * pair_bytes + 32}], 1")
        e(f"vmovq xmm1, qword ptr [rdi + {4 * pair_bytes + 32}]")
        e(f"vpinsrq xmm1, xmm1, qword ptr [rdi + {6 * pair_bytes + 32}], 1")
        e(f"vmovq xmm2, qword ptr [rdi + {1 * pair_bytes + 32}]")
        e(f"vpinsrq xmm2, xmm2, qword ptr [rdi + {3 * pair_bytes + 32}], 1")
        e(f"vmovq xmm3, qword ptr [rdi + {5 * pair_bytes + 32}]")
        e(f"vpinsrq xmm3, xmm3, qword ptr [rdi + {7 * pair_bytes + 32}], 1")
        e("vinserti128 ymm0, ymm0, xmm2, 1")
        e("vinserti128 ymm1, ymm1, xmm3, 1")
        e("vpshufd ymm0, ymm0, 0xd8")
        e("vpshufd ymm1, ymm1, 0xd8")
        e("vpunpcklqdq ymm2, ymm0, ymm1")
        e("vpunpckhqdq ymm3, ymm0, ymm1")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * 12}], ymm2")
        e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * 13}], ymm3")
    elif child_len == 24:
        for g in range(3):
            off = 16 * g
            for p in range(4):
                e(f"vmovdqu xmm{p}, xmmword ptr [rdi + {2 * p * pair_bytes + off}]")
                e(f"vinserti128 ymm{p}, ymm{p}, xmmword ptr [rdi + {(2 * p + 1) * pair_bytes + off}], 1")
            L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
            for i in range(4):
                e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 32 * (4 + 4 * g + i)}], ymm{i}")
    else:
        raise ValueError(child_len)

    for i in range(12):
        e(f"vpbroadcastd ymm{i}, dword ptr [rsp + {F_R0 + 4 * i}]")
    for i in range(4):
        e(f"vpbroadcastd ymm12, dword ptr [rsp + {F_R0 + 4 * (12 + i)}]")
        e(f"vmovdqa ymmword ptr [rsp + {F_D + 32 * i}], ymm12")

    # Round 0 Columns: Col 0 and Col 1 half-1 + k2+k6/k3+k7 are precomputed in F_R0.
    e(f"vmovdqa ymm12, ymmword ptr [rsp + {F_D + 32}]")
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
    for ai, bi, ci, di, mx, my in ((2, 6, 10, 14, 4, 5), (3, 7, 11, 15, 6, 7)):
        a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
        doff = F_D + 32 * (di - 12)
        e(f"vmovdqa ymm12, ymmword ptr [rsp + {doff}]")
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

    for r in range(7):
        sched = SCHEDULE[r]
        steps = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in steps:
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                a, b, c = f"ymm{ai}", f"ymm{bi}", f"ymm{ci}"
                doff = F_D + 32 * (di - 12)
                mx, my = sched[base + k], sched[base + k + 1]
                e(f"vmovdqa ymm12, ymmword ptr [rsp + {doff}]")
                if mx < msg_words:
                    e(f"vpaddd {a}, {a}, ymmword ptr [rsp + {F_MSG + 32 * mx}]")
                e(f"vpaddd {a}, {a}, {b}")
                e(f"vpxor ymm12, ymm12, {a}")
                e("vpshufb ymm12, ymm12, ymm13")
                e(f"vpaddd {c}, {c}, ymm12")
                e(f"vpxor {b}, {b}, {c}")
                e(f"vpsrld ymm15, {b}, 12")
                e(f"vpslld {b}, {b}, 20")
                e(f"vpor {b}, {b}, ymm15")
                if my < msg_words:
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
    if child_len == 16:
        L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
        e("vmovdqu ymmword ptr [r9], ymm0")
        e("vmovdqu ymmword ptr [r9 + 32], ymm1")
        e("vmovdqu ymmword ptr [r9 + 64], ymm2")
        e("vmovdqu ymmword ptr [r9 + 96], ymm3")
    elif child_len == 20:
        e(f"vpxor ymm4, ymm4, ymmword ptr [rsp + {F_D}]")
        L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
        for p in range(4):
            e(f"vmovdqu xmmword ptr [r9 + {20 * (2 * p)}], xmm{p}")
            e(f"vextracti128 xmmword ptr [r9 + {20 * (2 * p + 1)}], ymm{p}, 1")
        for q in range(2):
            if q == 0:
                e("vmovdqa xmm8, xmm4")
            else:
                e("vperm2i128 ymm8, ymm4, ymm4, 1")
            e(f"vmovd dword ptr [r9 + {20 * q + 16}], xmm8")
            for p in (1, 2, 3):
                e("vpshufd xmm8, xmm8, 0x39")
                e(f"vmovd dword ptr [r9 + {20 * (2 * p + q) + 16}], xmm8")
    elif child_len == 24:
        e(f"vpxor ymm4, ymm4, ymmword ptr [rsp + {F_D}]")
        e(f"vpxor ymm5, ymm5, ymmword ptr [rsp + {F_D + 32}]")
        e("vpunpckldq ymm10, ymm4, ymm5")
        e("vpunpckhdq ymm11, ymm4, ymm5")
        for q in range(2):
            if q == 0:
                e("vmovdqa xmm12, xmm10")
                e("vmovdqa xmm15, xmm11")
            else:
                e("vperm2i128 ymm12, ymm10, ymm10, 1")
                e("vperm2i128 ymm15, ymm11, ymm11, 1")
            e(f"vmovq qword ptr [r9 + {24 * q + 16}], xmm12")
            e("vpunpckhqdq xmm12, xmm12, xmm12")
            e(f"vmovq qword ptr [r9 + {24 * (2 + q) + 16}], xmm12")
            e(f"vmovq qword ptr [r9 + {24 * (4 + q) + 16}], xmm15")
            e("vpunpckhqdq xmm15, xmm15, xmm15")
            e(f"vmovq qword ptr [r9 + {24 * (6 + q) + 16}], xmm15")
        L.extend(transpose4x4("ymm0", "ymm1", "ymm2", "ymm3", "ymm8", "ymm9", "ymm10", "ymm11"))
        for p in range(4):
            e(f"vmovdqu xmmword ptr [r9 + {24 * (2 * p)}], xmm{p}")
            e(f"vextracti128 xmmword ptr [r9 + {24 * (2 * p + 1)}], ymm{p}, 1")
    else:
        raise ValueError(child_len)

    e(f"vmovdqa ymm0, ymmword ptr [rsp + {F_MSG + 96}]")
    e(f"vpaddd ymm0, ymm0, ymmword ptr [rsp + {F_STEP}]")
    e(f"vmovdqa ymmword ptr [rsp + {F_MSG + 96}], ymm0")
    e(f"add rdi, {8 * pair_bytes}")
    e(f"add r9, {8 * child_len}")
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
        emit_avx512_x32("blake3_servil_avx512_pairs16_x32_trunc16", 16),
        emit_avx512("blake3_servil_avx512_pairs16_trunc16", 16),
        emit_avx2("blake3_servil_avx2_pairs16_trunc16", 16),
        '.section .note.GNU-stack,"",@progbits',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
