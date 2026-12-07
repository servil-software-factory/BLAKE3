#!/usr/bin/env python3
"""Generate c/blake3_chain_neon_aarch64.S: 11-lane AArch64 NEON dual-quad +
3 sequential scalar (8+3) fused multi-step hash-chain kernels for 32-byte
(`chain32_trunc16`, #584/#607) slots:

- `blake3_servil_neon_p11_chain32_trunc16`: fixed-step groups of 11 chains (32 B -> 16 B).
- `blake3_servil_neon_p11_chain32_varlen_trunc16`: single-entry continuous-refill varlen (32 B -> 16 B).

x18 untouched; d8-d15 and x19-x30 preserved.

    python3 tools/gen_chain_neon.py > c/blake3_chain_neon_aarch64.S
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
ROT8_TABLE = [1, 2, 3, 0, 5, 6, 7, 4, 9, 10, 11, 8, 13, 14, 15, 12]

SC_REGS = [f"w{i}" for i in list(range(6, 18)) + list(range(19, 23))]


def frame_layout(nwords):
    sc_stride = 32 if nwords == 8 else 48
    msg_bytes = 16 * nwords  # 128 B, 144 B, or 160 B
    F_SC = 0
    F_IVT = 3 * sc_stride
    F_KSC = F_IVT + 16          # 32 B: scalar [k0+k4..k3+k7, k4..k7]
    F_R0_SC = F_KSC + 32        # 96 B (3 x 32 B): fixed-only hoisted scalar Round-0
    F_ROT8 = F_R0_SC + 96
    F_ONE = F_ROT8 + 16
    F_X19 = F_ONE + 16
    F_D8 = F_X19 + 96
    F_KVEC = F_D8 + 64          # 128 B (8 x 16 B): NEON [k0+k4..k3+k7, k4..k7]
    F_IVVEC = F_KVEC + 128      # 96 B (6 x 16 B): NEON [IV0..3, in_bytes, flags]
    F_DSPILL = F_IVVEC + 96
    F_MSG0 = F_DSPILL + 64
    F_MSG1 = F_MSG0 + msg_bytes
    F_R0_0 = F_MSG1 + msg_bytes # 128 B (8 x 16 B): fixed-only Quad 0 hoisted Round-0
    F_R0_1 = F_R0_0 + 128       # 128 B (8 x 16 B): fixed-only Quad 1 hoisted Round-0
    F_GROUPS = F_R0_1 + 128
    F_STEPS = F_GROUPS + 8
    FRAME = ((F_STEPS + 4 + 15) // 16) * 16
    V_REM = F_MSG1 + msg_bytes  # varlen reclaims F_R0_0/F_R0_1
    V_IDX = V_REM + 48
    V_CNT = V_IDX + 96
    V_ORD = V_CNT + 272
    V_FRAME = ((V_ORD + 1024 + 15) // 16) * 16
    assert F_SC == 0
    assert (2 * msg_bytes) % 32 == 0
    assert F_R0_SC + 92 <= 252         # all w-pair offsets fit signed 7-bit * 4
    assert F_D8 + 48 <= 504            # all x/d-pair offsets fit signed 7-bit * 8
    assert F_MSG1 + msg_bytes <= 1008  # all hot-loop q-pair offsets fit signed 7-bit * 16
    assert V_FRAME % 16 == 0 and V_FRAME < 4096
    return {
        "sc_stride": sc_stride,
        "msg_bytes": msg_bytes,
        "F_SC": F_SC,
        "F_IVT": F_IVT,
        "F_KSC": F_KSC,
        "F_R0_SC": F_R0_SC,
        "F_ROT8": F_ROT8,
        "F_ONE": F_ONE,
        "F_X19": F_X19,
        "F_D8": F_D8,
        "F_KVEC": F_KVEC,
        "F_IVVEC": F_IVVEC,
        "F_DSPILL": F_DSPILL,
        "F_MSG0": F_MSG0,
        "F_MSG1": F_MSG1,
        "F_R0_0": F_R0_0,
        "F_R0_1": F_R0_1,
        "F_GROUPS": F_GROUPS,
        "F_STEPS": F_STEPS,
        "FRAME": FRAME,
        "V_REM": V_REM,
        "V_IDX": V_IDX,
        "V_CNT": V_CNT,
        "V_ORD": V_ORD,
        "V_FRAME": V_FRAME,
    }


def emit_addr_stride(e, dst, base, idx, stride):
    assert dst != base and dst != idx
    if stride == 16:
        e(f"add {dst}, {base}, {idx}, lsl #4")
    elif stride == 32:
        e(f"add {dst}, {base}, {idx}, lsl #5")
    elif stride == 20:
        e(f"add {dst}, {idx}, {idx}, lsl #2")
        e(f"add {dst}, {base}, {dst}, lsl #2")
    elif stride == 24:
        e(f"add {dst}, {idx}, {idx}, lsl #1")
        e(f"add {dst}, {base}, {dst}, lsl #3")
    elif stride == 36:
        e(f"add {dst}, {idx}, {idx}, lsl #3")
        e(f"add {dst}, {base}, {dst}, lsl #2")
    elif stride == 40:
        e(f"add {dst}, {idx}, {idx}, lsl #2")
        e(f"add {dst}, {base}, {dst}, lsl #3")
    elif stride == 48:
        e(f"add {dst}, {idx}, {idx}, lsl #1")
        e(f"add {dst}, {base}, {dst}, lsl #4")
    else:
        raise ValueError(stride)


def interleave(a, b):
    if not a:
        return list(b)
    if not b:
        return list(a)
    out = []
    na, nb = len(a), len(b)
    ia = ib = 0
    while ia < na or ib < nb:
        if ia < na and (ib == nb or ia * nb <= ib * na):
            out.append(a[ia])
            ia += 1
        else:
            out.append(b[ib])
            ib += 1
    return out


def emit_precompute_tables(lay, nwords):
    """Precompute once per call:
    - F_IVT:   4 scalar IV0..3
    - F_KSC:   8 scalars [k0+k4..k3+k7, k4..k7]
    - F_KVEC:  8 NEON vectors [k0+k4..k3+k7, k4..k7]
    - F_IVVEC: 6 NEON vectors [IV0..3, in_bytes, flags]
    Expects x26 = key ptr, w28 = flags; clobbers w6..w9, v0..v1."""
    in_bytes = 4 * nwords
    L = []
    e = lambda inst: L.append(f"    {inst}")
    for i in range(0, 4, 2):
        e(f"mov w6, #{IV[i] & 0xffff}")
        e(f"movk w6, #{IV[i] >> 16}, lsl #16")
        e(f"mov w7, #{IV[i + 1] & 0xffff}")
        e(f"movk w7, #{IV[i + 1] >> 16}, lsl #16")
        e(f"stp w6, w7, [sp, #{lay['F_IVT'] + 4 * i}]")
        e("dup v0.4s, w6")
        e("dup v1.4s, w7")
        e(f"stp q0, q1, [sp, #{lay['F_IVVEC'] + 16 * i}]")
    e(f"mov w6, #{in_bytes}")
    e("dup v0.4s, w6")
    e("dup v1.4s, w28")
    e(f"stp q0, q1, [sp, #{lay['F_IVVEC'] + 64}]")
    for col in range(0, 4, 2):
        e(f"ldp w6, w7, [x26, #{4 * col}]")
        e(f"ldp w8, w9, [x26, #{4 * (col + 4)}]")
        e("add w6, w6, w8")
        e("add w7, w7, w9")
        e(f"stp w6, w7, [sp, #{lay['F_KSC'] + 4 * col}]")
        e(f"stp w8, w9, [sp, #{lay['F_KSC'] + 16 + 4 * col}]")
        e("dup v0.4s, w6")
        e("dup v1.4s, w7")
        e(f"stp q0, q1, [sp, #{lay['F_KVEC'] + 16 * col}]")
        e("dup v0.4s, w8")
        e("dup v1.4s, w9")
        e(f"stp q0, q1, [sp, #{lay['F_KVEC'] + 64 + 16 * col}]")
    return L


def emit_hoist_r0_lane_regs(lay):
    """Compute Round-0 Col 0 (v0,v4,v8,v12) and Half-Col 1 (a1,b1,c1,d1) in GPRs
    from m0=w9, m1=w10, m2=w11 using F_KSC & F_IVT.
    Outputs: w12=v0, w14=v4, w16=v8, w19=v12; w13=a1, w15=b1, w17=c1, w20=d1."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    e(f"ldp w12, w13, [sp, #{lay['F_KSC']}]")
    e(f"ldp w14, w15, [sp, #{lay['F_KSC'] + 16}]")
    e(f"ldp w16, w17, [sp, #{lay['F_IVT']}]")
    e("add w12, w12, w9")
    e("ror w19, w12, #16")
    e("add w16, w16, w19")
    e("eor w14, w14, w16")
    e("ror w14, w14, #12")
    e("add w12, w12, w10")
    e("add w12, w12, w14")
    e("eor w19, w19, w12")
    e("ror w19, w19, #8")
    e("add w16, w16, w19")
    e("eor w14, w14, w16")
    e("ror w14, w14, #7")
    e("add w13, w13, w11")
    e("ror w20, w13, #16")
    e("add w17, w17, w20")
    e("eor w15, w15, w17")
    e("ror w15, w15, #12")
    return L


def emit_hoist_r0_quad(msg_base, r0_base, lay):
    """Compute Round-0 Col 0 (m0,m1) and Half-Col 1 (m2) across 4 NEON lanes once
    per fixed group, storing [v0,v4,v8,v12, a1,b1,c1,d1] at [sp + r0_base]."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    e(f"ldp q0, q1, [sp, #{lay['F_KVEC']}]")
    e(f"ldp q4, q5, [sp, #{lay['F_KVEC'] + 64}]")
    e(f"ldp q8, q9, [sp, #{lay['F_IVVEC']}]")
    e(f"ldp q28, q29, [sp, #{msg_base}]")
    e(f"ldr q30, [sp, #{msg_base + 32}]")
    e("add v0.4s, v0.4s, v28.4s")
    e("add v1.4s, v1.4s, v30.4s")
    e("rev32 v12.8h, v0.8h")
    e("rev32 v13.8h, v1.8h")
    e("add v8.4s, v8.4s, v12.4s")
    e("add v9.4s, v9.4s, v13.4s")
    e("eor v4.16b, v4.16b, v8.16b")
    e("eor v5.16b, v5.16b, v9.16b")
    e("shl v28.4s, v4.4s, #20")
    e("sri v28.4s, v4.4s, #12")
    e("shl v30.4s, v5.4s, #20")
    e("sri v30.4s, v5.4s, #12")
    e(f"str q1, [sp, #{r0_base + 64}]")
    e(f"str q30, [sp, #{r0_base + 80}]")
    e(f"str q9, [sp, #{r0_base + 96}]")
    e(f"str q13, [sp, #{r0_base + 112}]")
    e("add v0.4s, v0.4s, v29.4s")
    e("add v0.4s, v0.4s, v28.4s")
    e("eor v12.16b, v12.16b, v0.16b")
    e("tbl v12.16b, {v12.16b}, v31.16b")
    e("add v8.4s, v8.4s, v12.4s")
    e("eor v28.16b, v28.16b, v8.16b")
    e("shl v4.4s, v28.4s, #25")
    e("sri v4.4s, v28.4s, #7")
    e(f"str q0, [sp, #{r0_base}]")
    e(f"str q4, [sp, #{r0_base + 16}]")
    e(f"str q8, [sp, #{r0_base + 32}]")
    e(f"str q12, [sp, #{r0_base + 48}]")
    return L


def scalar_one_step(slot, lay, nwords=8, hoisted_r0=False):
    s = SC_REGS
    in_bytes = 4 * nwords
    base_off = lay["F_SC"] + lay["sc_stride"] * slot
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if hoisted_r0:
        r0_off = lay["F_R0_SC"] + 32 * slot
        e(f"ldp {s[0]}, {s[4]}, [sp, #{r0_off}]")
        e(f"ldp {s[8]}, {s[12]}, [sp, #{r0_off + 8}]")
        e(f"ldp {s[1]}, {s[5]}, [sp, #{r0_off + 16}]")
        e(f"ldp {s[9]}, {s[13]}, [sp, #{r0_off + 24}]")
        e(f"ldp {s[2]}, {s[3]}, [sp, #{lay['F_KSC'] + 8}]")
        e(f"ldp {s[6]}, {s[7]}, [sp, #{lay['F_KSC'] + 24}]")
        e(f"ldp {s[10]}, {s[11]}, [sp, #{lay['F_IVT'] + 8}]")
        # Round 0 Cols Half 1 for Col 2 (m4) & Col 3 (m6) only
        for col in (2, 3):
            a, b, c, d = s[col], s[col + 4], s[col + 8], s[col + 12]
            e(f"ldr w23, [sp, #{base_off + 4 * (2 * col)}]")
            e(f"add {a}, {a}, w23")
            if col == 2:
                e(f"mov {d}, #{in_bytes}")
                e(f"eor {d}, {d}, {a}")
                e(f"ror {d}, {d}, #16")
            else:
                e(f"eor {d}, w28, {a}")
                e(f"ror {d}, {d}, #16")
            e(f"add {c}, {c}, {d}")
            e(f"eor {b}, {b}, {c}")
            e(f"ror {b}, {b}, #12")
        # Round 0 Cols Half 2 for Col 1 (m3), Col 2 (m5), Col 3 (m7)
        for col in (1, 2, 3):
            a, b, c, d = s[col], s[col + 4], s[col + 8], s[col + 12]
            e(f"ldr w23, [sp, #{base_off + 4 * (2 * col + 1)}]")
            e(f"add {a}, {a}, w23")
            e(f"add {a}, {a}, {b}")
            e(f"eor {d}, {d}, {a}")
            e(f"ror {d}, {d}, #8")
            e(f"add {c}, {c}, {d}")
            e(f"eor {b}, {b}, {c}")
            e(f"ror {b}, {b}, #7")
    else:
        # Load pre-summed k0+k4..k3+k7 into s[0..3], k4..k7 into s[4..7], IV0..3 into s[8..11].
        for i in range(0, 8, 2):
            e(f"ldp {s[i]}, {s[i + 1]}, [sp, #{lay['F_KSC'] + 4 * i}]")
        e(f"ldp {s[8]}, {s[9]}, [sp, #{lay['F_IVT']}]")
        e(f"ldp {s[10]}, {s[11]}, [sp, #{lay['F_IVT'] + 8}]")

        # Round 0 Cols Half 1: s[0..3] already hold k[col]+k[col+4], s[12..13] init is 0.
        for col in range(4):
            a, b, c, d = s[col], s[col + 4], s[col + 8], s[col + 12]
            e(f"ldr w23, [sp, #{base_off + 4 * (2 * col)}]")
            e(f"add {a}, {a}, w23")
            if col < 2:
                e(f"ror {d}, {a}, #16")
            elif col == 2:
                e(f"mov {d}, #{in_bytes}")
                e(f"eor {d}, {d}, {a}")
                e(f"ror {d}, {d}, #16")
            else:
                e(f"eor {d}, w28, {a}")
                e(f"ror {d}, {d}, #16")
            e(f"add {c}, {c}, {d}")
            e(f"eor {b}, {b}, {c}")
            e(f"ror {b}, {b}, #12")
        # Round 0 Cols Half 2 (my = 1, 3, 5, 7)
        for col in range(4):
            a, b, c, d = s[col], s[col + 4], s[col + 8], s[col + 12]
            e(f"ldr w23, [sp, #{base_off + 4 * (2 * col + 1)}]")
            e(f"add {a}, {a}, w23")
            e(f"add {a}, {a}, {b}")
            e(f"eor {d}, {d}, {a}")
            e(f"ror {d}, {d}, #8")
            e(f"add {c}, {c}, {d}")
            e(f"eor {b}, {b}, {c}")
            e(f"ror {b}, {b}, #7")

    for r in range(7):
        sched = SCHEDULE[r]
        halves = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in halves:
            for half, (r1, r2) in ((0, (16, 12)), (1, (8, 7))):
                for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                    a, b, c, d = s[ai], s[bi], s[ci], s[di]
                    word = sched[base + k + half]
                    if word < nwords:
                        e(f"ldr w23, [sp, #{base_off + 4 * word}]")
                        e(f"add {a}, {a}, w23")
                    e(f"add {a}, {a}, {b}")
                    e(f"eor {d}, {d}, {a}")
                    e(f"ror {d}, {d}, #{r1}")
                    e(f"add {c}, {c}, {d}")
                    e(f"eor {b}, {b}, {c}")
                    e(f"ror {b}, {b}, #{r2}")

    for i in range(4):
        e(f"eor {s[i]}, {s[i]}, {s[i + 8]}")
    e(f"stp {s[0]}, {s[1]}, [sp, #{base_off + 16}]")
    e(f"stp {s[2]}, {s[3]}, [sp, #{base_off + 24}]")
    if nwords >= 9:
        e(f"eor {s[4]}, {s[4]}, {s[12]}")
        e(f"str {s[4]}, [sp, #{base_off + 32}]")
    if nwords == 10:
        e(f"eor {s[5]}, {s[5]}, {s[13]}")
        e(f"str {s[5]}, [sp, #{base_off + 36}]")
    e(f"ldr w23, [sp, #{base_off + 12}]")
    e("add w23, w23, #1")
    e(f"str w23, [sp, #{base_off + 12}]")
    return L


def neon_transpose_quad(slots, msg_base, nwords=8):
    in_bytes = 4 * nwords
    L = []
    e = lambda inst: L.append(f"    {inst}")
    for q in range(2):
        for j in range(4):
            off = in_bytes * slots[j] + 16 * q
            if off % 16 == 0:
                e(f"ldr q{j}, [x30, #{off}]")
            else:
                e(f"add x8, x30, #{off}")
                e(f"ldr q{j}, [x8]")
        e("trn1 v4.4s, v0.4s, v1.4s")
        e("trn2 v5.4s, v0.4s, v1.4s")
        e("trn1 v6.4s, v2.4s, v3.4s")
        e("trn2 v7.4s, v2.4s, v3.4s")
        e("trn1 v0.2d, v4.2d, v6.2d")
        e("trn1 v1.2d, v5.2d, v7.2d")
        e("trn2 v2.2d, v4.2d, v6.2d")
        e("trn2 v3.2d, v5.2d, v7.2d")
        e(f"stp q0, q1, [sp, #{msg_base + 64 * q}]")
        e(f"stp q2, q3, [sp, #{msg_base + 64 * q + 32}]")
    if nwords >= 9:
        for j in range(4):
            e(f"ldr w6, [x30, #{in_bytes * slots[j] + 32}]")
            e(f"str w6, [sp, #{msg_base + 128 + 4 * j}]")
    if nwords == 10:
        for j in range(4):
            e(f"ldr w6, [x30, #{in_bytes * slots[j] + 36}]")
            e(f"str w6, [sp, #{msg_base + 144 + 4 * j}]")
    return L


def neon_quad_g(base_reg, ai, bi, ci, di, msg_base, mx, my, lay, nwords=8):
    a = f"v{base_reg + ai}"
    b = f"v{base_reg + bi}"
    c = f"v{base_reg + ci}"
    t = "v30"
    L = []
    e = lambda inst: L.append(f"    {inst}")
    doff = lay["F_DSPILL"] + 16 * (di - 12)
    e(f"ldr q29, [sp, #{doff}]")
    if mx < nwords:
        e(f"ldr q28, [sp, #{msg_base + 16 * mx}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
    e(f"add {a}.4s, {a}.4s, {b}.4s")
    e(f"eor v29.16b, v29.16b, {a}.16b")
    e("rev32 v29.8h, v29.8h")
    e(f"add {c}.4s, {c}.4s, v29.4s")
    e(f"eor {b}.16b, {b}.16b, {c}.16b")
    e(f"shl {t}.4s, {b}.4s, #20")
    e(f"sri {t}.4s, {b}.4s, #12")
    if my < nwords:
        e(f"ldr q28, [sp, #{msg_base + 16 * my}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
    e(f"add {a}.4s, {a}.4s, {t}.4s")
    e(f"eor v29.16b, v29.16b, {a}.16b")
    e("tbl v29.16b, {v29.16b}, v31.16b")
    e(f"add {c}.4s, {c}.4s, v29.4s")
    e(f"str q29, [sp, #{doff}]")
    e(f"eor {t}.16b, {t}.16b, {c}.16b")
    e(f"shl {b}.4s, {t}.4s, #25")
    e(f"sri {b}.4s, {t}.4s, #7")
    return L


def neon_quad_half_step(base_reg, spill_d, quads, sched, base, msg_base, lay, nwords=8):
    if spill_d:
        out = []
        for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
            out.extend(neon_quad_g(base_reg, ai, bi, ci, di, msg_base, sched[base + k], sched[base + k + 1], lay, nwords=nwords))
        return out
    cols = [(f"v{base_reg + ai}", f"v{base_reg + bi}", f"v{base_reg + ci}", f"v{base_reg + di}", sched[base + k], sched[base + k + 1])
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
    home = [b for _, b, _, _, _, _ in cols]
    at, spare = list(home), "v30"
    out = []
    e = lambda inst: out.append(f"    {inst}")
    for a, _, _, _, mx, _ in cols:
        if mx < nwords:
            e(f"ldr q28, [sp, #{msg_base + 16 * mx}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
    for a, b, _, _, _, _ in cols:
        e(f"add {a}.4s, {a}.4s, {b}.4s")
    for a, _, _, d, _, _ in cols:
        e(f"eor {d}.16b, {d}.16b, {a}.16b")
    for _, _, _, d, _, _ in cols:
        e(f"rev32 {d}.8h, {d}.8h")
    for _, _, c, d, _, _ in cols:
        e(f"add {c}.4s, {c}.4s, {d}.4s")
    for _, b, c, _, _, _ in cols:
        e(f"eor {b}.16b, {b}.16b, {c}.16b")
    for j in range(4):
        e(f"shl {spare}.4s, {at[j]}.4s, #20")
        e(f"sri {spare}.4s, {at[j]}.4s, #12")
        at[j], spare = spare, at[j]
    for a, _, _, _, _, my in cols:
        if my < nwords:
            e(f"ldr q28, [sp, #{msg_base + 16 * my}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
    for j in range(4):
        e(f"add {cols[j][0]}.4s, {cols[j][0]}.4s, {at[j]}.4s")
    for a, _, _, d, _, _ in cols:
        e(f"eor {d}.16b, {d}.16b, {a}.16b")
    for _, _, _, d, _, _ in cols:
        e(f"tbl {d}.16b, {{{d}.16b}}, v31.16b")
    for _, _, c, d, _, _ in cols:
        e(f"add {c}.4s, {c}.4s, {d}.4s")
    for j in range(4):
        e(f"eor {at[j]}.16b, {at[j]}.16b, {cols[j][2]}.16b")
    for j in reversed(range(4)):
        e(f"shl {spare}.4s, {at[j]}.4s, #25")
        e(f"sri {spare}.4s, {at[j]}.4s, #7")
        at[j], spare = spare, at[j]
    assert at == home and spare == "v30"
    return out


def neon_store_quad(msg_base, slots, out_words=4):
    out_bytes = 4 * out_words
    L = []
    e = lambda inst: L.append(f"    {inst}")
    e(f"ldp q0, q1, [sp, #{msg_base + 64}]")
    e(f"ldp q2, q3, [sp, #{msg_base + 96}]")
    e("trn1 v4.4s, v0.4s, v1.4s")
    e("trn2 v5.4s, v0.4s, v1.4s")
    e("trn1 v6.4s, v2.4s, v3.4s")
    e("trn2 v7.4s, v2.4s, v3.4s")
    e("trn1 v8.2d, v4.2d, v6.2d")
    e("trn1 v9.2d, v5.2d, v7.2d")
    e("trn2 v10.2d, v4.2d, v6.2d")
    e("trn2 v11.2d, v5.2d, v7.2d")
    for j in range(4):
        off = out_bytes * slots[j]
        if out_words == 4:
            e(f"str q{8 + j}, [x25, #{off}]")
        else:
            e(f"add x6, x25, #{off}")
            e(f"str q{8 + j}, [x6]")
            e(f"ldr w7, [sp, #{msg_base + 128 + 4 * j}]")
            e("str w7, [x6, #16]")
            if out_words == 6:
                e(f"ldr w7, [sp, #{msg_base + 144 + 4 * j}]")
                e("str w7, [x6, #20]")
    return L


def neon_quad_r0_cols_hoisted(base_reg, spill_d, msg_base, r0_base, lay):
    """Fixed-group Round 0 column half reusing hoisted Col 0 [v0,v4,v8,v12]
    and Half-Col 1 [a1,b1,c1,d1] from [sp + r0_base]."""
    out = []
    e = lambda inst: out.append(f"    {inst}")
    e(f"ldr q{base_reg + 0}, [sp, #{r0_base}]")
    e(f"ldr q{base_reg + 4}, [sp, #{r0_base + 16}]")
    if spill_d:
        t = "v30"
        e(f"ldr q{base_reg + 8}, [sp, #{r0_base + 32}]")
        e(f"ldr q29, [sp, #{r0_base + 48}]")
        e(f"str q29, [sp, #{lay['F_DSPILL']}]")
        e(f"ldr q{base_reg + 1}, [sp, #{r0_base + 64}]")
        e(f"ldr q{base_reg + 5}, [sp, #{r0_base + 80}]")
        e(f"ldr q{base_reg + 9}, [sp, #{r0_base + 96}]")
        e(f"ldr q29, [sp, #{r0_base + 112}]")
        e(f"ldr q28, [sp, #{msg_base + 48}]")
        e(f"add v{base_reg + 1}.4s, v{base_reg + 1}.4s, v28.4s")
        e(f"add v{base_reg + 1}.4s, v{base_reg + 1}.4s, v{base_reg + 5}.4s")
        e(f"eor v29.16b, v29.16b, v{base_reg + 1}.16b")
        e("tbl v29.16b, {v29.16b}, v31.16b")
        e(f"add v{base_reg + 9}.4s, v{base_reg + 9}.4s, v29.4s")
        e(f"str q29, [sp, #{lay['F_DSPILL'] + 16}]")
        e(f"eor v{base_reg + 5}.16b, v{base_reg + 5}.16b, v{base_reg + 9}.16b")
        e(f"shl {t}.4s, v{base_reg + 5}.4s, #25")
        e(f"sri {t}.4s, v{base_reg + 5}.4s, #7")
        e(f"mov v{base_reg + 5}.16b, {t}.16b")
        e(f"ldp q{base_reg + 2}, q{base_reg + 3}, [sp, #{lay['F_KVEC'] + 32}]")
        e(f"ldp q{base_reg + 6}, q{base_reg + 7}, [sp, #{lay['F_KVEC'] + 96}]")
        e(f"ldp q{base_reg + 10}, q{base_reg + 11}, [sp, #{lay['F_IVVEC'] + 32}]")
        for col in (2, 3):
            a = f"v{base_reg + col}"
            b = f"v{base_reg + 4 + col}"
            c = f"v{base_reg + 8 + col}"
            doff = lay["F_DSPILL"] + 16 * col
            e(f"ldr q28, [sp, #{msg_base + 16 * (2 * col)}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
            e(f"ldr q29, [sp, #{lay['F_IVVEC'] + 64 + 16 * (col - 2)}]")
            e(f"eor v29.16b, v29.16b, {a}.16b")
            e("rev32 v29.8h, v29.8h")
            e(f"add {c}.4s, {c}.4s, v29.4s")
            e(f"eor {b}.16b, {b}.16b, {c}.16b")
            e(f"shl {t}.4s, {b}.4s, #20")
            e(f"sri {t}.4s, {b}.4s, #12")
            e(f"ldr q28, [sp, #{msg_base + 16 * (2 * col + 1)}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
            e(f"add {a}.4s, {a}.4s, {t}.4s")
            e(f"eor v29.16b, v29.16b, {a}.16b")
            e("tbl v29.16b, {v29.16b}, v31.16b")
            e(f"add {c}.4s, {c}.4s, v29.4s")
            e(f"str q29, [sp, #{doff}]")
            e(f"eor {t}.16b, {t}.16b, {c}.16b")
            e(f"shl {b}.4s, {t}.4s, #25")
            e(f"sri {b}.4s, {t}.4s, #7")
        return out

    e(f"ldr q{base_reg + 8}, [sp, #{r0_base + 32}]")
    e(f"ldr q{base_reg + 12}, [sp, #{r0_base + 48}]")
    e(f"ldr q{base_reg + 1}, [sp, #{r0_base + 64}]")
    e(f"ldr q{base_reg + 5}, [sp, #{r0_base + 80}]")
    e(f"ldr q{base_reg + 9}, [sp, #{r0_base + 96}]")
    e(f"ldr q{base_reg + 13}, [sp, #{r0_base + 112}]")
    e(f"ldp q{base_reg + 2}, q{base_reg + 3}, [sp, #{lay['F_KVEC'] + 32}]")
    e(f"ldp q{base_reg + 6}, q{base_reg + 7}, [sp, #{lay['F_KVEC'] + 96}]")
    e(f"ldp q{base_reg + 10}, q{base_reg + 11}, [sp, #{lay['F_IVVEC'] + 32}]")
    e(f"ldp q{base_reg + 14}, q{base_reg + 15}, [sp, #{lay['F_IVVEC'] + 64}]")
    e(f"ldr q28, [sp, #{msg_base + 64}]")
    e(f"add v{base_reg + 2}.4s, v{base_reg + 2}.4s, v28.4s")
    e(f"ldr q28, [sp, #{msg_base + 96}]")
    e(f"add v{base_reg + 3}.4s, v{base_reg + 3}.4s, v28.4s")
    e(f"eor v{base_reg + 14}.16b, v{base_reg + 14}.16b, v{base_reg + 2}.16b")
    e(f"eor v{base_reg + 15}.16b, v{base_reg + 15}.16b, v{base_reg + 3}.16b")
    e(f"rev32 v{base_reg + 14}.8h, v{base_reg + 14}.8h")
    e(f"rev32 v{base_reg + 15}.8h, v{base_reg + 15}.8h")
    e(f"add v{base_reg + 10}.4s, v{base_reg + 10}.4s, v{base_reg + 14}.4s")
    e(f"add v{base_reg + 11}.4s, v{base_reg + 11}.4s, v{base_reg + 15}.4s")
    e(f"eor v{base_reg + 6}.16b, v{base_reg + 6}.16b, v{base_reg + 10}.16b")
    e(f"eor v{base_reg + 7}.16b, v{base_reg + 7}.16b, v{base_reg + 11}.16b")
    e(f"shl v30.4s, v{base_reg + 6}.4s, #20")
    e(f"sri v30.4s, v{base_reg + 6}.4s, #12")
    e(f"shl v{base_reg + 6}.4s, v{base_reg + 7}.4s, #20")
    e(f"sri v{base_reg + 6}.4s, v{base_reg + 7}.4s, #12")
    for col, breg in ((1, f"v{base_reg + 5}"), (2, "v30"), (3, f"v{base_reg + 6}")):
        e(f"ldr q28, [sp, #{msg_base + 16 * (2 * col + 1)}]")
        e(f"add v{base_reg + col}.4s, v{base_reg + col}.4s, v28.4s")
        e(f"add v{base_reg + col}.4s, v{base_reg + col}.4s, {breg}.4s")
    for col in (1, 2, 3):
        e(f"eor v{base_reg + 12 + col}.16b, v{base_reg + 12 + col}.16b, v{base_reg + col}.16b")
    for col in (1, 2, 3):
        e(f"tbl v{base_reg + 12 + col}.16b, {{v{base_reg + 12 + col}.16b}}, v31.16b")
    for col in (1, 2, 3):
        e(f"add v{base_reg + 8 + col}.4s, v{base_reg + 8 + col}.4s, v{base_reg + 12 + col}.4s")
    e(f"eor v{base_reg + 6}.16b, v{base_reg + 6}.16b, v{base_reg + 11}.16b")
    e(f"shl v{base_reg + 7}.4s, v{base_reg + 6}.4s, #25")
    e(f"sri v{base_reg + 7}.4s, v{base_reg + 6}.4s, #7")
    e(f"eor v30.16b, v30.16b, v{base_reg + 10}.16b")
    e(f"shl v{base_reg + 6}.4s, v30.4s, #25")
    e(f"sri v{base_reg + 6}.4s, v30.4s, #7")
    e(f"eor v{base_reg + 5}.16b, v{base_reg + 5}.16b, v{base_reg + 9}.16b")
    e(f"shl v30.4s, v{base_reg + 5}.4s, #25")
    e(f"sri v30.4s, v{base_reg + 5}.4s, #7")
    e(f"mov v{base_reg + 5}.16b, v30.16b")
    return out


def neon_quad_r0_cols(base_reg, spill_d, msg_base, lay):
    """Round 0 column half for one NEON quad loading pre-summed F_KVEC/F_IVVEC."""
    out = []
    e = lambda inst: out.append(f"    {inst}")
    e(f"ldp q{base_reg + 0}, q{base_reg + 1}, [sp, #{lay['F_KVEC']}]")
    e(f"ldp q{base_reg + 2}, q{base_reg + 3}, [sp, #{lay['F_KVEC'] + 32}]")
    e(f"ldp q{base_reg + 4}, q{base_reg + 5}, [sp, #{lay['F_KVEC'] + 64}]")
    e(f"ldp q{base_reg + 6}, q{base_reg + 7}, [sp, #{lay['F_KVEC'] + 96}]")
    e(f"ldp q{base_reg + 8}, q{base_reg + 9}, [sp, #{lay['F_IVVEC']}]")
    e(f"ldp q{base_reg + 10}, q{base_reg + 11}, [sp, #{lay['F_IVVEC'] + 32}]")
    if spill_d:
        t = "v30"
        for col in range(4):
            a = f"v{base_reg + col}"
            b = f"v{base_reg + 4 + col}"
            c = f"v{base_reg + 8 + col}"
            doff = lay["F_DSPILL"] + 16 * col
            e(f"ldr q28, [sp, #{msg_base + 16 * (2 * col)}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
            if col < 2:
                e(f"rev32 v29.8h, {a}.8h")
            else:
                e(f"ldr q29, [sp, #{lay['F_IVVEC'] + 64 + 16 * (col - 2)}]")
                e(f"eor v29.16b, v29.16b, {a}.16b")
                e("rev32 v29.8h, v29.8h")
            e(f"add {c}.4s, {c}.4s, v29.4s")
            e(f"eor {b}.16b, {b}.16b, {c}.16b")
            e(f"shl {t}.4s, {b}.4s, #20")
            e(f"sri {t}.4s, {b}.4s, #12")
            e(f"ldr q28, [sp, #{msg_base + 16 * (2 * col + 1)}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
            e(f"add {a}.4s, {a}.4s, {t}.4s")
            e(f"eor v29.16b, v29.16b, {a}.16b")
            e("tbl v29.16b, {v29.16b}, v31.16b")
            e(f"add {c}.4s, {c}.4s, v29.4s")
            e(f"str q29, [sp, #{doff}]")
            e(f"eor {t}.16b, {t}.16b, {c}.16b")
            e(f"shl {b}.4s, {t}.4s, #25")
            e(f"sri {b}.4s, {t}.4s, #7")
        return out

    e(f"ldp q{base_reg + 14}, q{base_reg + 15}, [sp, #{lay['F_IVVEC'] + 64}]")
    for col in range(4):
        e(f"ldr q28, [sp, #{msg_base + 16 * (2 * col)}]")
        e(f"add v{base_reg + col}.4s, v{base_reg + col}.4s, v28.4s")
    e(f"rev32 v{base_reg + 12}.8h, v{base_reg + 0}.8h")
    e(f"rev32 v{base_reg + 13}.8h, v{base_reg + 1}.8h")
    e(f"eor v{base_reg + 14}.16b, v{base_reg + 14}.16b, v{base_reg + 2}.16b")
    e(f"eor v{base_reg + 15}.16b, v{base_reg + 15}.16b, v{base_reg + 3}.16b")
    e(f"rev32 v{base_reg + 14}.8h, v{base_reg + 14}.8h")
    e(f"rev32 v{base_reg + 15}.8h, v{base_reg + 15}.8h")
    for col in range(4):
        e(f"add v{base_reg + 8 + col}.4s, v{base_reg + 8 + col}.4s, v{base_reg + 12 + col}.4s")
    for col in range(4):
        e(f"eor v{base_reg + 4 + col}.16b, v{base_reg + 4 + col}.16b, v{base_reg + 8 + col}.16b")
    home = [f"v{base_reg + 4 + col}" for col in range(4)]
    at, spare = list(home), "v30"
    for j in range(4):
        e(f"shl {spare}.4s, {at[j]}.4s, #20")
        e(f"sri {spare}.4s, {at[j]}.4s, #12")
        at[j], spare = spare, at[j]
    for col in range(4):
        e(f"ldr q28, [sp, #{msg_base + 16 * (2 * col + 1)}]")
        e(f"add v{base_reg + col}.4s, v{base_reg + col}.4s, v28.4s")
    for j in range(4):
        e(f"add v{base_reg + j}.4s, v{base_reg + j}.4s, {at[j]}.4s")
    for col in range(4):
        e(f"eor v{base_reg + 12 + col}.16b, v{base_reg + 12 + col}.16b, v{base_reg + col}.16b")
    for col in range(4):
        e(f"tbl v{base_reg + 12 + col}.16b, {{v{base_reg + 12 + col}.16b}}, v31.16b")
    for col in range(4):
        e(f"add v{base_reg + 8 + col}.4s, v{base_reg + 8 + col}.4s, v{base_reg + 12 + col}.4s")
    for j in range(4):
        e(f"eor {at[j]}.16b, {at[j]}.16b, v{base_reg + 8 + j}.16b")
    for j in reversed(range(4)):
        e(f"shl {spare}.4s, {at[j]}.4s, #25")
        e(f"sri {spare}.4s, {at[j]}.4s, #7")
        at[j], spare = spare, at[j]
    assert at == home and spare == "v30"
    return out


def emit_p11_step_body(lay, nwords=8, hoisted_r0=False):
    L = []
    e = lambda inst: L.append(f"    {inst}")

    neon_stream = []
    if hoisted_r0:
        neon_stream.extend(neon_quad_r0_cols_hoisted(0, False, lay["F_MSG0"], lay["F_R0_0"], lay))
        neon_stream.extend(neon_quad_r0_cols_hoisted(16, True, lay["F_MSG1"], lay["F_R0_1"], lay))
    else:
        neon_stream.extend(neon_quad_r0_cols(0, False, lay["F_MSG0"], lay))
        neon_stream.extend(neon_quad_r0_cols(16, True, lay["F_MSG1"], lay))
    for r in range(7):
        sched = SCHEDULE[r]
        halves = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in halves:
            neon_stream.extend(neon_quad_half_step(0, False, quads, sched, base, lay["F_MSG0"], lay, nwords=nwords))
            neon_stream.extend(neon_quad_half_step(16, True, quads, sched, base, lay["F_MSG1"], lay, nwords=nwords))

    scalar_stream = []
    for s in range(3):
        scalar_stream.extend(scalar_one_step(s, lay, nwords=nwords, hoisted_r0=hoisted_r0))

    L.extend(interleave(neon_stream, scalar_stream))

    for i in range(4):
        e(f"eor v{i}.16b, v{i}.16b, v{8 + i}.16b")
    e(f"stp q0, q1, [sp, #{lay['F_MSG0'] + 64}]")
    e(f"stp q2, q3, [sp, #{lay['F_MSG0'] + 96}]")
    if nwords >= 9:
        e("eor v4.16b, v4.16b, v12.16b")
        e(f"str q4, [sp, #{lay['F_MSG0'] + 128}]")
    if nwords == 10:
        e("eor v5.16b, v5.16b, v13.16b")
        e(f"str q5, [sp, #{lay['F_MSG0'] + 144}]")
    e(f"ldr q28, [sp, #{lay['F_MSG0'] + 48}]")
    e(f"ldr q29, [sp, #{lay['F_ONE']}]")
    e("add v28.4s, v28.4s, v29.4s")
    e(f"str q28, [sp, #{lay['F_MSG0'] + 48}]")

    for i in range(4):
        e(f"eor v{16 + i}.16b, v{16 + i}.16b, v{24 + i}.16b")
    e(f"stp q16, q17, [sp, #{lay['F_MSG1'] + 64}]")
    e(f"stp q18, q19, [sp, #{lay['F_MSG1'] + 96}]")
    if nwords >= 9:
        e(f"ldr q28, [sp, #{lay['F_DSPILL']}]")
        e("eor v20.16b, v20.16b, v28.16b")
        e(f"str q20, [sp, #{lay['F_MSG1'] + 128}]")
    if nwords == 10:
        e(f"ldr q28, [sp, #{lay['F_DSPILL'] + 16}]")
        e("eor v21.16b, v21.16b, v28.16b")
        e(f"str q21, [sp, #{lay['F_MSG1'] + 144}]")
    e(f"ldr q28, [sp, #{lay['F_MSG1'] + 48}]")
    e("add v28.4s, v28.4s, v29.4s")
    e(f"str q28, [sp, #{lay['F_MSG1'] + 48}]")

    forbidden = {f"{p}{r}" for p in ("x", "w") for r in (*range(6), 18, *range(24, 31))} | {"v31", "q31", "d31"}
    for line in L:
        parts = line.strip().split(None, 1)
        if not parts or parts[0] in ("stp", "str"):
            continue
        dst = parts[1].split(",")[0].strip().split(".")[0]
        assert dst not in forbidden, f"emit_p11_step_body clobbered pinned register {dst}: {line}"
    return L


def emit_kernel(name, nwords=8):
    lay = frame_layout(nwords)
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words

    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda inst: L.append(f"    {inst}")

    done_lbl = f"L_{name}_done"
    group_lbl = f"L_{name}_group"
    step_lbl = f"L_{name}_step"

    e(f"cbz x1, {done_lbl}")
    e(f"cbz w5, {done_lbl}")

    e(f"sub sp, sp, #{lay['FRAME']}")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"stp x{r}, x{r + 1}, [sp, #{lay['F_X19'] + 16 * i}]")
    e(f"add x29, sp, #{lay['F_X19'] + 16 * 5}")
    for i, r in enumerate(range(8, 16, 2)):
        e(f"stp d{r}, d{r + 1}, [sp, #{lay['F_D8'] + 16 * i}]")

    e("mov x30, x0")
    e(f"str x1, [sp, #{lay['F_GROUPS']}]")
    e("mov x26, x2")
    e("mov w28, w3")
    e("mov x25, x4")
    e(f"str w5, [sp, #{lay['F_STEPS']}]")

    L.extend(emit_precompute_tables(lay, nwords))
    lo = sum(ROT8_TABLE[i] << (8 * i) for i in range(8))
    hi = sum(ROT8_TABLE[8 + i] << (8 * i) for i in range(8))
    for reg, val in (("x6", lo), ("x7", hi)):
        e(f"mov {reg}, #{val & 0xffff}")
        for sh in range(1, 4):
            e(f"movk {reg}, #{(val >> (16 * sh)) & 0xffff}, lsl #{16 * sh}")
    e(f"stp x6, x7, [sp, #{lay['F_ROT8']}]")
    e(f"ldr q31, [sp, #{lay['F_ROT8']}]")
    e("mov w6, #1")
    e("dup v0.4s, w6")
    e(f"str q0, [sp, #{lay['F_ONE']}]")

    u0_slots = [3, 4, 5, 6]
    u1_slots = [7, 8, 9, 10]

    L.append(f"{group_lbl}:")

    for slot in range(3):
        dst_off = lay["F_SC"] + lay["sc_stride"] * slot
        src_off = in_bytes * slot
        if nwords == 8:
            e(f"ldp w9, w10, [x30, #{src_off}]")
            e(f"ldp w11, w6, [x30, #{src_off + 8}]")
            e(f"stp w9, w10, [sp, #{dst_off}]")
            e(f"stp w11, w6, [sp, #{dst_off + 8}]")
            e(f"ldp x6, x7, [x30, #{src_off + 16}]")
            e(f"stp x6, x7, [sp, #{dst_off + 16}]")
        else:
            e(f"add x8, x30, #{src_off}")
            e("ldp w9, w10, [x8, #0]")
            e("ldp w11, w6, [x8, #8]")
            e(f"stp w9, w10, [sp, #{dst_off}]")
            e(f"stp w11, w6, [sp, #{dst_off + 8}]")
            e("ldp x6, x7, [x8, #16]")
            e(f"stp x6, x7, [sp, #{dst_off + 16}]")
            if nwords == 9:
                e("ldr w6, [x8, #32]")
                e(f"str w6, [sp, #{dst_off + 32}]")
            else:
                e("ldr x6, [x8, #32]")
                e(f"str x6, [sp, #{dst_off + 32}]")
        L.extend(emit_hoist_r0_lane_regs(lay))
        r0_sc = lay["F_R0_SC"] + 32 * slot
        e(f"stp w12, w14, [sp, #{r0_sc}]")
        e(f"stp w16, w19, [sp, #{r0_sc + 8}]")
        e(f"stp w13, w15, [sp, #{r0_sc + 16}]")
        e(f"stp w17, w20, [sp, #{r0_sc + 24}]")

    L.extend(neon_transpose_quad(u0_slots, lay["F_MSG0"], nwords=nwords))
    L.extend(neon_transpose_quad(u1_slots, lay["F_MSG1"], nwords=nwords))
    L.extend(emit_hoist_r0_quad(lay["F_MSG0"], lay["F_R0_0"], lay))
    L.extend(emit_hoist_r0_quad(lay["F_MSG1"], lay["F_R0_1"], lay))

    e(f"ldr w27, [sp, #{lay['F_STEPS']}]")

    L.append(f"{step_lbl}:")
    L.extend(emit_p11_step_body(lay, nwords=nwords, hoisted_r0=True))
    e("subs w27, w27, #1")
    e(f"b.ne {step_lbl}")

    for slot in range(3):
        src_off = lay["F_SC"] + lay["sc_stride"] * slot + 16
        dst_off = out_bytes * slot
        if out_words == 4:
            e(f"ldp x6, x7, [sp, #{src_off}]")
            e(f"stp x6, x7, [x25, #{dst_off}]")
        else:
            e(f"add x8, x25, #{dst_off}")
            e(f"ldp x6, x7, [sp, #{src_off}]")
            if out_words == 5:
                e(f"ldr w9, [sp, #{src_off + 16}]")
                e("stp x6, x7, [x8, #0]")
                e("str w9, [x8, #16]")
            else:
                e(f"ldr x9, [sp, #{src_off + 16}]")
                e("stp x6, x7, [x8, #0]")
                e("str x9, [x8, #16]")
    L.extend(neon_store_quad(lay["F_MSG0"], u0_slots, out_words=out_words))
    L.extend(neon_store_quad(lay["F_MSG1"], u1_slots, out_words=out_words))

    e(f"add x30, x30, #{11 * in_bytes}")
    e(f"add x25, x25, #{11 * out_bytes}")
    e(f"ldr x6, [sp, #{lay['F_GROUPS']}]")
    e("subs x6, x6, #1")
    e(f"str x6, [sp, #{lay['F_GROUPS']}]")
    e(f"b.ne {group_lbl}")

    for i, r in enumerate(range(8, 16, 2)):
        e(f"ldp d{r}, d{r + 1}, [sp, #{lay['F_D8'] + 16 * i}]")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"ldp x{r}, x{r + 1}, [sp, #{lay['F_X19'] + 16 * i}]")
    e(f"add sp, sp, #{lay['FRAME']}")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def emit_load_slot(k, src_reg, lay, nwords=8):
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if k < 3:
        off = lay["F_SC"] + lay["sc_stride"] * k
        e(f"ldp x9, x10, [{src_reg}, #0]")
        e(f"stp x9, x10, [sp, #{off}]")
        e(f"ldp x9, x10, [{src_reg}, #16]")
        e(f"stp x9, x10, [sp, #{off + 16}]")
        if nwords == 9:
            e(f"ldr w9, [{src_reg}, #32]")
            e(f"str w9, [sp, #{off + 32}]")
        elif nwords == 10:
            e(f"ldr x9, [{src_reg}, #32]")
            e(f"str x9, [sp, #{off + 32}]")
    else:
        msg_base = lay["F_MSG0"] if k < 7 else lay["F_MSG1"]
        j = (k - 3) if k < 7 else (k - 7)
        for w in range(0, 8, 2):
            e(f"ldp w9, w10, [{src_reg}, #{4 * w}]")
            e(f"str w9, [sp, #{msg_base + 16 * w + 4 * j}]")
            e(f"str w10, [sp, #{msg_base + 16 * (w + 1) + 4 * j}]")
        if nwords >= 9:
            e(f"ldr w9, [{src_reg}, #32]")
            e(f"str w9, [sp, #{msg_base + 128 + 4 * j}]")
        if nwords == 10:
            e(f"ldr w9, [{src_reg}, #36]")
            e(f"str w9, [sp, #{msg_base + 144 + 4 * j}]")
    return L


def emit_transpose_quad_ptrs(ptr_regs, msg_base, nwords=8):
    """Transpose 4 arbitrary chain pointers `ptr_regs[0..4]` into 16-byte aligned
    `[sp + msg_base]` using NEON `trn1`/`trn2` (zero 4B->16B STLF stalls)."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    for q in range(2):
        for j in range(4):
            e(f"ldr q{j}, [{ptr_regs[j]}, #{16 * q}]")
        e("trn1 v4.4s, v0.4s, v1.4s")
        e("trn2 v5.4s, v0.4s, v1.4s")
        e("trn1 v6.4s, v2.4s, v3.4s")
        e("trn2 v7.4s, v2.4s, v3.4s")
        e("trn1 v0.2d, v4.2d, v6.2d")
        e("trn1 v1.2d, v5.2d, v7.2d")
        e("trn2 v2.2d, v4.2d, v6.2d")
        e("trn2 v3.2d, v5.2d, v7.2d")
        e(f"stp q0, q1, [sp, #{msg_base + 64 * q}]")
        e(f"stp q2, q3, [sp, #{msg_base + 64 * q + 32}]")
    if nwords >= 9:
        for j in range(4):
            e(f"ldr w6, [{ptr_regs[j]}, #32]")
            e(f"mov v0.s[{j}], w6")
        e(f"str q0, [sp, #{msg_base + 128}]")
    if nwords == 10:
        for j in range(4):
            e(f"ldr w6, [{ptr_regs[j]}, #36]")
            e(f"mov v0.s[{j}], w6")
        e(f"str q0, [sp, #{msg_base + 144}]")
    return L


def emit_store_slot(k, dst_reg, lay, out_words=4):
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if k < 3:
        off = lay["F_SC"] + lay["sc_stride"] * k + 16
        e(f"ldp x9, x10, [sp, #{off}]")
        e(f"stp x9, x10, [{dst_reg}, #0]")
        if out_words == 5:
            e(f"ldr w9, [sp, #{off + 16}]")
            e(f"str w9, [{dst_reg}, #16]")
        elif out_words == 6:
            e(f"ldr x9, [sp, #{off + 16}]")
            e(f"str x9, [{dst_reg}, #16]")
    else:
        msg_base = lay["F_MSG0"] if k < 7 else lay["F_MSG1"]
        j = (k - 3) if k < 7 else (k - 7)
        e(f"ldr w9, [sp, #{msg_base + 64 + 4 * j}]")
        e(f"ldr w10, [sp, #{msg_base + 80 + 4 * j}]")
        e(f"stp w9, w10, [{dst_reg}, #0]")
        e(f"ldr w9, [sp, #{msg_base + 96 + 4 * j}]")
        e(f"ldr w10, [sp, #{msg_base + 112 + 4 * j}]")
        e(f"stp w9, w10, [{dst_reg}, #8]")
        if out_words >= 5:
            e(f"ldr w9, [sp, #{msg_base + 128 + 4 * j}]")
            e(f"str w9, [{dst_reg}, #16]")
        if out_words == 6:
            e(f"ldr w9, [sp, #{msg_base + 144 + 4 * j}]")
            e(f"str w9, [{dst_reg}, #20]")
    return L


def emit_extract_slot_to_sc(k, dst_ptr_reg, lay, nwords=8):
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if k < 3:
        off = lay["F_SC"] + lay["sc_stride"] * k
        for w in range(0, 8, 2):
            e(f"ldp w9, w10, [sp, #{off + 4 * w}]")
            e(f"stp w9, w10, [{dst_ptr_reg}, #{4 * w}]")
        if nwords == 9:
            e(f"ldr w9, [sp, #{off + 32}]")
            e(f"str w9, [{dst_ptr_reg}, #32]")
        elif nwords == 10:
            e(f"ldr x9, [sp, #{off + 32}]")
            e(f"str x9, [{dst_ptr_reg}, #32]")
    else:
        msg_base = lay["F_MSG0"] if k < 7 else lay["F_MSG1"]
        j = (k - 3) if k < 7 else (k - 7)
        for w in range(0, 8, 2):
            e(f"ldr w9, [sp, #{msg_base + 16 * w + 4 * j}]")
            e(f"ldr w10, [sp, #{msg_base + 16 * (w + 1) + 4 * j}]")
            e(f"stp w9, w10, [{dst_ptr_reg}, #{4 * w}]")
        if nwords >= 9:
            e(f"ldr w9, [sp, #{msg_base + 128 + 4 * j}]")
            e(f"str w9, [{dst_ptr_reg}, #32]")
        if nwords == 10:
            e(f"ldr w9, [sp, #{msg_base + 144 + 4 * j}]")
            e(f"str w9, [{dst_ptr_reg}, #36]")
    return L


def emit_varlen_kernel(name, nwords=8):
    lay = frame_layout(nwords)
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words

    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda inst: L.append(f"    {inst}")

    p = f"L_{name}"
    e(f"cbz x3, {p}_done")

    e(f"sub sp, sp, #{lay['V_FRAME']}")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"stp x{r}, x{r + 1}, [sp, #{lay['F_X19'] + 16 * i}]")
    e(f"add x29, sp, #{lay['F_X19'] + 16 * 5}")
    for i, r in enumerate(range(8, 16, 2)):
        e(f"stp d{r}, d{r + 1}, [sp, #{lay['F_D8'] + 16 * i}]")

    e("mov x26, x4")
    e("mov w28, w5")
    e("mov x25, x6")

    L.extend(emit_precompute_tables(lay, nwords))

    e(f"cbnz x2, {p}_have_order")
    e(f"add x14, sp, #{lay['V_CNT']}")
    for zoff in range(0, 256, 16):
        e(f"stp xzr, xzr, [x14, #{zoff}]")
    e("str wzr, [x14, #256]")

    e("mov x7, #0")
    e("mov w16, #0")
    L.append(f"{p}_c1:")
    e("ldr w8, [x1, x7, lsl #2]")
    e(f"cbnz w8, {p}_c1_nz")
    emit_addr_stride(e, "x9", "x0", "x7", in_bytes)
    e("ldp x10, x11, [x9, #16]")
    if out_words == 5:
        e("ldr w13, [x9, #32]")
    elif out_words == 6:
        e("ldr x13, [x9, #32]")
    emit_addr_stride(e, "x12", "x25", "x7", out_bytes)
    e("stp x10, x11, [x12, #0]")
    if out_words == 5:
        e("str w13, [x12, #16]")
    elif out_words == 6:
        e("str x13, [x12, #16]")
    e(f"b {p}_c1_next")
    L.append(f"{p}_c1_nz:")
    e("cmp w8, w16")
    e("csel w16, w8, w16, hi")
    e("ldr w9, [x14, x8, lsl #2]")
    e("add w9, w9, #1")
    e("str w9, [x14, x8, lsl #2]")
    L.append(f"{p}_c1_next:")
    e("add x7, x7, #1")
    e("cmp x7, x3")
    e(f"b.lo {p}_c1")

    e(f"cbz w16, {p}_epilogue")
    e("mov w13, #0")
    e("mov w7, w16")
    L.append(f"{p}_c2:")
    e("ldr w8, [x14, x7, lsl #2]")
    e("str w13, [x14, x7, lsl #2]")
    e("add w13, w13, w8")
    e("subs x7, x7, #1")
    e(f"b.ne {p}_c2")
    e(f"cbz w13, {p}_epilogue")

    e(f"add x15, sp, #{lay['V_ORD']}")
    e("mov x7, #0")
    L.append(f"{p}_c3:")
    e("ldr w8, [x1, x7, lsl #2]")
    e(f"cbz w8, {p}_c3_next")
    e("ldr w9, [x14, x8, lsl #2]")
    e("add w10, w9, #1")
    e("str w10, [x14, x8, lsl #2]")
    e("str x7, [x15, x9, lsl #3]")
    L.append(f"{p}_c3_next:")
    e("add x7, x7, #1")
    e("cmp x7, x3")
    e(f"b.lo {p}_c3")

    e("mov x2, x15")
    e("mov w3, w13")

    L.append(f"{p}_have_order:")
    e("cmp x3, #2")
    e(f"b.hi {p}_init_p11")
    e("ldr x7, [x2, #0]")
    e(f"str x7, [sp, #{lay['V_IDX']}]")
    e("ldr w6, [x1, x7, lsl #2]")
    e(f"str w6, [sp, #{lay['V_REM']}]")
    emit_addr_stride(e, "x8", "x0", "x7", in_bytes)
    L.extend(emit_load_slot(0, "x8", lay, nwords=nwords))
    e("cmp x3, #1")
    e(f"b.eq {p}_phase3")
    e("ldr x7, [x2, #8]")
    e(f"str x7, [sp, #{lay['V_IDX'] + 8}]")
    e("ldr w6, [x1, x7, lsl #2]")
    e(f"str w6, [sp, #{lay['V_REM'] + 4}]")
    emit_addr_stride(e, "x8", "x0", "x7", in_bytes)
    L.extend(emit_load_slot(1, "x8", lay, nwords=nwords))
    e(f"b {p}_phase2")

    L.append(f"{p}_init_p11:")
    lo = sum(ROT8_TABLE[i] << (8 * i) for i in range(8))
    hi = sum(ROT8_TABLE[8 + i] << (8 * i) for i in range(8))
    for reg, val in (("x6", lo), ("x7", hi)):
        e(f"mov {reg}, #{val & 0xffff}")
        for sh in range(1, 4):
            e(f"movk {reg}, #{(val >> (16 * sh)) & 0xffff}, lsl #{16 * sh}")
    e(f"stp x6, x7, [sp, #{lay['F_ROT8']}]")
    e(f"ldr q31, [sp, #{lay['F_ROT8']}]")
    e("mov w6, #1")
    e("dup v0.4s, w6")
    e(f"str q0, [sp, #{lay['F_ONE']}]")

    e(f"add x14, sp, #{lay['V_REM']}")
    for off in (0, 16, 32):
        e(f"stp xzr, xzr, [x14, #{off}]")
    e("cmp x3, #11")
    e(f"b.hs {p}_load_init11")
    e("movi v0.4s, #0")
    for off in range(0, 2 * lay["msg_bytes"], 32):
        e(f"stp q0, q0, [sp, #{lay['F_MSG0'] + off}]")

    e("mov x4, #0")
    for k in range(11):
        if k >= 3:
            e("cmp x4, x3")
            e(f"b.hs {p}_init_done")
        e("ldr x7, [x2, x4, lsl #3]")
        e("add x4, x4, #1")
        e(f"str x7, [sp, #{lay['V_IDX'] + 8 * k}]")
        e("ldr w6, [x1, x7, lsl #2]")
        e(f"str w6, [sp, #{lay['V_REM'] + 4 * k}]")
        emit_addr_stride(e, "x8", "x0", "x7", in_bytes)
        L.extend(emit_load_slot(k, "x8", lay, nwords=nwords))
    e(f"b {p}_init_done")

    # Fast n >= 11 init: 3 scalar slots + 2x4 NEON-transposed quads (aligned 16B stores).
    L.append(f"{p}_load_init11:")
    for k in range(3):
        e(f"ldr x7, [x2, #{8 * k}]")
        e(f"str x7, [sp, #{lay['V_IDX'] + 8 * k}]")
        e("ldr w6, [x1, x7, lsl #2]")
        e(f"str w6, [sp, #{lay['V_REM'] + 4 * k}]")
        emit_addr_stride(e, "x8", "x0", "x7", in_bytes)
        L.extend(emit_load_slot(k, "x8", lay, nwords=nwords))
    for q_idx, (k0, msg_base) in enumerate(((3, lay["F_MSG0"]), (7, lay["F_MSG1"]))):
        ptrs = ("x8", "x9", "x10", "x11")
        for j in range(4):
            k = k0 + j
            e(f"ldr x7, [x2, #{8 * k}]")
            e(f"str x7, [sp, #{lay['V_IDX'] + 8 * k}]")
            e("ldr w6, [x1, x7, lsl #2]")
            e(f"str w6, [sp, #{lay['V_REM'] + 4 * k}]")
            emit_addr_stride(e, ptrs[j], "x0", "x7", in_bytes)
        L.extend(emit_transpose_quad_ptrs(ptrs, msg_base, nwords=nwords))
    e("mov x4, #11")
    L.append(f"{p}_init_done:")
    e("mov x5, x4")

    L.append(f"{p}_phase1:")
    e("mov w27, #-1")
    for k in range(11):
        e(f"ldr w6, [sp, #{lay['V_REM'] + 4 * k}]")
        e("cmp w6, #0")
        e("csel w7, w27, w6, eq")
        e("cmp w7, w27")
        e("csel w27, w7, w27, lo")
    e("mov w24, w27")

    L.append(f"{p}_p1_step:")
    L.extend(emit_p11_step_body(lay, nwords=nwords))
    e("subs w27, w27, #1")
    e(f"b.ne {p}_p1_step")

    for k in range(11):
        e(f"ldr w6, [sp, #{lay['V_REM'] + 4 * k}]")
        e(f"cbz w6, {p}_refill_{k}_done")
        e("subs w6, w6, w24")
        e(f"str w6, [sp, #{lay['V_REM'] + 4 * k}]")
        e(f"b.ne {p}_refill_{k}_done")
        e(f"ldr x7, [sp, #{lay['V_IDX'] + 8 * k}]")
        emit_addr_stride(e, "x8", "x25", "x7", out_bytes)
        L.extend(emit_store_slot(k, "x8", lay, out_words=out_words))
        e("cmp x4, x3")
        e(f"b.hs {p}_refill_{k}_idle")
        e("ldr x7, [x2, x4, lsl #3]")
        e("add x4, x4, #1")
        e(f"str x7, [sp, #{lay['V_IDX'] + 8 * k}]")
        e("ldr w6, [x1, x7, lsl #2]")
        e(f"str w6, [sp, #{lay['V_REM'] + 4 * k}]")
        emit_addr_stride(e, "x8", "x0", "x7", in_bytes)
        L.extend(emit_load_slot(k, "x8", lay, nwords=nwords))
        e(f"b {p}_refill_{k}_done")
        L.append(f"{p}_refill_{k}_idle:")
        e("sub x5, x5, #1")
        L.append(f"{p}_refill_{k}_done:")

    e("cmp x5, #3")
    e(f"b.hs {p}_phase1")
    e(f"cbz x5, {p}_epilogue")

    e("mov x12, sp")
    e("mov x13, #0")
    e(f"add x14, sp, #{lay['V_REM']}")
    e(f"add x15, sp, #{lay['V_IDX']}")
    for k in range(11):
        e(f"ldr w6, [sp, #{lay['V_REM'] + 4 * k}]")
        e(f"cbz w6, {p}_cmp_{k}_done")
        e(f"ldr x7, [sp, #{lay['V_IDX'] + 8 * k}]")
        e("str w6, [x14, x13, lsl #2]")
        e("str x7, [x15, x13, lsl #3]")
        emit_addr_stride(e, "x8", "x12", "x13", lay["sc_stride"])
        L.extend(emit_extract_slot_to_sc(k, "x8", lay, nwords=nwords))
        e("add x13, x13, #1")
        L.append(f"{p}_cmp_{k}_done:")

    e("cmp x5, #1")
    e(f"b.eq {p}_phase3")

    L.append(f"{p}_phase2:")
    e(f"ldr w6, [sp, #{lay['V_REM']}]")
    e(f"ldr w7, [sp, #{lay['V_REM'] + 4}]")
    e("cmp w6, w7")
    e("csel w27, w6, w7, lo")
    e("mov w24, w27")
    L.append(f"{p}_p2_step:")
    L.extend(scalar_one_step(0, lay, nwords=nwords))
    L.extend(scalar_one_step(1, lay, nwords=nwords))
    e("subs w27, w27, #1")
    e(f"b.ne {p}_p2_step")

    e(f"ldr w6, [sp, #{lay['V_REM']}]")
    e("subs w6, w6, w24")
    e(f"str w6, [sp, #{lay['V_REM']}]")
    e(f"b.ne {p}_p2_chk1")
    e(f"ldr x7, [sp, #{lay['V_IDX']}]")
    emit_addr_stride(e, "x8", "x25", "x7", out_bytes)
    L.extend(emit_store_slot(0, "x8", lay, out_words=out_words))

    L.append(f"{p}_p2_chk1:")
    e(f"ldr w7, [sp, #{lay['V_REM'] + 4}]")
    e("subs w7, w7, w24")
    e(f"str w7, [sp, #{lay['V_REM'] + 4}]")
    e(f"b.ne {p}_p2_keep1")
    e(f"ldr x7, [sp, #{lay['V_IDX'] + 8}]")
    emit_addr_stride(e, "x8", "x25", "x7", out_bytes)
    L.extend(emit_store_slot(1, "x8", lay, out_words=out_words))
    e(f"cbz w6, {p}_epilogue")
    e(f"b {p}_phase3")

    L.append(f"{p}_p2_keep1:")
    e(f"str w7, [sp, #{lay['V_REM']}]")
    e(f"ldr x8, [sp, #{lay['V_IDX'] + 8}]")
    e(f"str x8, [sp, #{lay['V_IDX']}]")
    for w in range(0, 8, 2):
        e(f"ldp w9, w10, [sp, #{lay['F_SC'] + lay['sc_stride'] + 4 * w}]")
        e(f"stp w9, w10, [sp, #{lay['F_SC'] + 4 * w}]")
    if nwords == 9:
        e(f"ldr w9, [sp, #{lay['F_SC'] + lay['sc_stride'] + 32}]")
        e(f"str w9, [sp, #{lay['F_SC'] + 32}]")
    elif nwords == 10:
        e(f"ldr x9, [sp, #{lay['F_SC'] + lay['sc_stride'] + 32}]")
        e(f"str x9, [sp, #{lay['F_SC'] + 32}]")

    L.append(f"{p}_phase3:")
    e(f"ldr w27, [sp, #{lay['V_REM']}]")
    L.append(f"{p}_p3_step:")
    L.extend(scalar_one_step(0, lay, nwords=nwords))
    e("subs w27, w27, #1")
    e(f"b.ne {p}_p3_step")
    e(f"ldr x7, [sp, #{lay['V_IDX']}]")
    emit_addr_stride(e, "x8", "x25", "x7", out_bytes)
    L.extend(emit_store_slot(0, "x8", lay, out_words=out_words))

    L.append(f"{p}_epilogue:")
    for i, r in enumerate(range(8, 16, 2)):
        e(f"ldp d{r}, d{r + 1}, [sp, #{lay['F_D8'] + 16 * i}]")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"ldp x{r}, x{r + 1}, [sp, #{lay['F_X19'] + 16 * i}]")
    e(f"add sp, sp, #{lay['V_FRAME']}")
    L.append(f"{p}_done:")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def main():
    parts = [
        "// Generated by tools/gen_chain_neon.py; 11-lane NEON 8+3 fused hash-chain contract in its header.",
        ".text",
        emit_kernel("blake3_servil_neon_p11_chain32_trunc16", 8),
        emit_varlen_kernel("blake3_servil_neon_p11_chain32_varlen_trunc16", 8),
        '#if defined(__ELF__) && defined(__linux__)\n.section .note.GNU-stack,"",@progbits\n#endif',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
