#!/usr/bin/env python3
"""Generate c/blake3_chain_sme2_aarch64.S: AArch64 SME2 + integer hybrid fused
multi-step hash-chain kernels for 32-byte (`chain32_trunc16`, #584/#607) slots.

Exports two kernels:
1. `blake3_servil_sme2_chain32_trunc16` — fixed-step 19-lane (16 SME2 + 3 int) 32 B -> 16 B.
2. `blake3_servil_sme2_chain32_varlen_trunc16` — single-entry 18-lane varlen 32 B -> 16 B.

x18 untouched; d8-d15 and x19-x30 preserved.

    python3 tools/gen_chain_sme2.py > c/blake3_chain_sme2_aarch64.S
"""

import re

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
ZA_SELS = ["w12", "w13", "w14", "w15"]

INT_STATE = ["w0", "w1", "w2", "w3", "w4", "w5", "w6", "w7", "w8", "w9", "w10", "w11", "w16", "w17", "w19", "w20"]
INT_M = "w21"
KEY_REG = "x25"
FLAGS_REG = "w26"
STEP_REG = "w27"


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


def emit_addr_stride(e, dst, base, idx, stride):
    """Compute `dst = base + idx * stride` (dst must differ from base and idx)."""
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
    else:
        raise ValueError(stride)


def sme2_hoist_r0_insns(nwords=8):
    """Pre-bake Round-0 loop-invariant state into za0h.s[w12..w15, 0:3] once per 16-chain group:
    - za0h[w12, 0:3] = [v0_done, a1_half, key2 + key6, key3 + key7]
    - za0h[w13, 0:3] = [v4_done, b1_half, key6,        key7]
    - za0h[w14, 0:3] = [v8_done, c1_half, IV2,         IV3]
    - za0h[w15, 0:3] = [v12_done, d1_half, in_bytes,   flags]
    """
    in_bytes = 4 * nwords
    return [
        "mov { z0.s - z3.s }, za3h.s[w12, 0:3]",
        "mov { z4.s - z7.s }, za3h.s[w13, 0:3]",
        "mov { z8.s - z11.s }, za2h.s[w12, 0:3]",
        "mov z12.s, #0",
        "mov z13.s, #0",
        f"mov z14.s, #{in_bytes}",
        f"dup z15.s, {FLAGS_REG}",
        # Pre-add key[2]+key[6] into z2 and key[3]+key[7] into z3; run Half-1 of Col 0 (m0=z16) and Col 1 (m2=z18).
        "add z0.s, z0.s, z4.s",
        "add z1.s, z1.s, z5.s",
        "add z2.s, z2.s, z6.s",
        "add z3.s, z3.s, z7.s",
        "add z0.s, z0.s, z16.s",
        "add z1.s, z1.s, z18.s",
        "xar z12.s, z12.s, z0.s, #16",
        "xar z13.s, z13.s, z1.s, #16",
        "add z8.s, z8.s, z12.s",
        "add z9.s, z9.s, z13.s",
        "xar z4.s, z4.s, z8.s, #12",
        "xar z5.s, z5.s, z9.s, #12",
        # Finish Half-2 of Col 0 (m1=z17); Col 1 stops after Half-1 (before m3=z19 step).
        "add z0.s, z0.s, z4.s",
        "add z0.s, z0.s, z17.s",
        "xar z12.s, z12.s, z0.s, #8",
        "add z8.s, z8.s, z12.s",
        "xar z4.s, z4.s, z8.s, #7",
        "mov za0h.s[w12, 0:3], { z0.s - z3.s }",
        "mov za0h.s[w13, 0:3], { z4.s - z7.s }",
        "mov za0h.s[w14, 0:3], { z8.s - z11.s }",
        "mov za0h.s[w15, 0:3], { z12.s - z15.s }",
    ]


def sme2_step_insns(pred_sel=None, nwords=8, hoisted_r0=False):
    """One full 7-round SME2 compression + in-register feedback + step+=1 for 16 chains.
    - nwords == 8: z16..z18 prefix, z19 step, z20..z23 state[0..3], z28 = 1.
    - nwords == 9: z16..z18 prefix, z19 step, z20..z23 state[0..3], z28 = state[4], z27 = 1.
    - nwords == 10: z16..z18 prefix, z19 step, z20..z23 state[0..3], z28 = state[4], z29 = state[5], z27 = 1.
    """
    in_bytes = 4 * nwords
    one_reg = "z28" if nwords == 8 else "z27"
    msg_z = lambda idx: f"z{16 + idx}" if idx < 8 else f"z{20 + idx}"
    L = []
    if pred_sel is not None:
        L.extend([
            f"cmphi {pred_sel}.s, p0/z, z24.s, z25.s",
            f"add z24.s, {pred_sel}/m, z24.s, z26.s",
        ])
    if hoisted_r0:
        L.extend([
            "mov { z0.s - z3.s }, za0h.s[w12, 0:3]",
            "mov { z4.s - z7.s }, za0h.s[w13, 0:3]",
            "mov { z8.s - z11.s }, za0h.s[w14, 0:3]",
            "mov { z12.s - z15.s }, za0h.s[w15, 0:3]",
            # Round 0 Cols: Col 0 complete, Half-Col 1 complete, z2=k2+k6, z3=k3+k7.
            # Run Half-1 of Cols 2 & 3 (m4=z20, m6=z22).
            "add z2.s, z2.s, z20.s",
            "add z3.s, z3.s, z22.s",
            "xar z14.s, z14.s, z2.s, #16",
            "xar z15.s, z15.s, z3.s, #16",
            "add z10.s, z10.s, z14.s",
            "add z11.s, z11.s, z15.s",
            "xar z6.s, z6.s, z10.s, #12",
            "xar z7.s, z7.s, z11.s, #12",
            # Run Half-2 of Cols 1, 2, 3 (m3=z19, m5=z21, m7=z23).
            "add z1.s, z1.s, z5.s",
            "add z2.s, z2.s, z6.s",
            "add z3.s, z3.s, z7.s",
            "add z1.s, z1.s, z19.s",
            "add z2.s, z2.s, z21.s",
            "add z3.s, z3.s, z23.s",
            "xar z13.s, z13.s, z1.s, #8",
            "xar z14.s, z14.s, z2.s, #8",
            "xar z15.s, z15.s, z3.s, #8",
            "add z9.s, z9.s, z13.s",
            "add z10.s, z10.s, z14.s",
            "add z11.s, z11.s, z15.s",
            "xar z5.s, z5.s, z9.s, #7",
            "xar z6.s, z6.s, z10.s, #7",
            "xar z7.s, z7.s, z11.s, #7",
        ])
    else:
        L.extend([
            "mov { z0.s - z3.s }, za3h.s[w12, 0:3]",
            "mov { z4.s - z7.s }, za3h.s[w13, 0:3]",
            "mov { z8.s - z11.s }, za2h.s[w12, 0:3]",
            "mov z12.s, #0",
            "mov z13.s, #0",
            f"mov z14.s, #{in_bytes}",
            f"dup z15.s, {FLAGS_REG}",
        ])
    for r in range(7):
        sched = SCHEDULE[r]
        phases = ((DIAGS, 8),) if (hoisted_r0 and r == 0) else ((COLS, 0), (DIAGS, 8))
        for quads, base in phases:
            cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, b, _, _, _, _ in cols:
                L.append(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, mx, _ in cols:
                if mx < nwords:
                    L.append(f"add z{a}.s, z{a}.s, {msg_z(mx)}.s")
            for a, _, _, d, _, _ in cols:
                L.append(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d, _, _ in cols:
                L.append(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                L.append(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _, _, _ in cols:
                L.append(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, _, my in cols:
                if my < nwords:
                    L.append(f"add z{a}.s, z{a}.s, {msg_z(my)}.s")
            for a, _, _, d, _, _ in cols:
                L.append(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d, _, _ in cols:
                L.append(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                L.append(f"xar z{b}.s, z{b}.s, z{c}.s, #7")
    if pred_sel is None:
        for i in range(4):
            L.append(f"eor z{20 + i}.d, z{i}.d, z{8 + i}.d")
        if nwords >= 9:
            L.append("eor z28.d, z4.d, z12.d")
        if nwords == 10:
            L.append("eor z29.d, z5.d, z13.d")
        L.append(f"add z19.s, z19.s, {one_reg}.s")
    else:
        for i in range(4):
            L.append(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
        if nwords >= 9:
            L.append("eor z4.d, z4.d, z12.d")
        if nwords == 10:
            L.append("eor z5.d, z5.d, z13.d")
        for i in range(4):
            L.append(f"sel z{20 + i}.s, {pred_sel}, z{i}.s, z{20 + i}.s")
        if nwords >= 9:
            L.append(f"sel z28.s, {pred_sel}, z4.s, z28.s")
        if nwords == 10:
            L.append(f"sel z29.s, {pred_sel}, z5.s, z29.s")
        L.append(f"add z19.s, {pred_sel}/m, z19.s, {one_reg}.s")
    return L


def int_lane_step_insns(buf_off, nwords=8):
    in_bytes = 4 * nwords
    s = INT_STATE
    L = []
    for i in range(0, 8, 2):
        L.append(f"ldp {s[i]}, {s[i + 1]}, [{KEY_REG}, #{4 * i}]")
    for i in range(4):
        L.append(f"mov {s[8 + i]}, #{IV[i] & 0xffff}")
        L.append(f"movk {s[8 + i]}, #{IV[i] >> 16}, lsl #16")
    L.append(f"mov {s[12]}, #0")
    L.append(f"mov {s[13]}, #0")
    L.append(f"mov {s[14]}, #{in_bytes}")
    L.append(f"mov {s[15]}, {FLAGS_REG}")
    for r in range(7):
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            for half in (0, 1):
                rot1, rot2 = (16, 12) if half == 0 else (8, 7)
                for (ai, bi, ci, di), q in zip(quads, range(4)):
                    a, b, c, d = s[ai], s[bi], s[ci], s[di]
                    word = SCHEDULE[r][base + 2 * q + half]
                    if word < nwords:
                        L.append(f"ldr {INT_M}, [sp, #{buf_off + 4 * word}]")
                        L.append(f"add {a}, {a}, {INT_M}")
                    L.append(f"add {a}, {a}, {b}")
                    L.append(f"eor {d}, {d}, {a}")
                    L.append(f"ror {d}, {d}, #{rot1}")
                    L.append(f"add {c}, {c}, {d}")
                    L.append(f"eor {b}, {b}, {c}")
                    L.append(f"ror {b}, {b}, #{rot2}")
    for i in range(4):
        L.append(f"eor {s[i]}, {s[i]}, {s[8 + i]}")
    L.append(f"stp {s[0]}, {s[1]}, [sp, #{buf_off + 16}]")
    L.append(f"stp {s[2]}, {s[3]}, [sp, #{buf_off + 24}]")
    if nwords >= 9:
        L.append(f"eor {s[4]}, {s[4]}, {s[12]}")
        L.append(f"str {s[4]}, [sp, #{buf_off + 32}]")
    if nwords == 10:
        L.append(f"eor {s[5]}, {s[5]}, {s[13]}")
        L.append(f"str {s[5]}, [sp, #{buf_off + 36}]")
    L.append(f"ldr {INT_M}, [sp, #{buf_off + 12}]")
    L.append(f"add {INT_M}, {INT_M}, #1")
    L.append(f"str {INT_M}, [sp, #{buf_off + 12}]")
    return L


def check_step_invariants(sme_insns, int_insns):
    """Invariant: ZA slice selectors w12..w15 and hoisted za0h state must never be clobbered inside a step loop."""
    pinned_sels = {"w12", "w13", "w14", "w15", "x12", "x13", "x14", "x15"}
    writeback_re = re.compile(r"\[(x1[2-5]|w1[2-5])(?:\s*,[^\]]*)?\]!|\[(x1[2-5]|w1[2-5])\],\s*#")
    for ins in int_insns:
        op, rest = ins.split(None, 1)
        assert not writeback_re.search(rest), f"int_lane_step_insns writeback clobbered pinned ZA selector: {ins}"
        if op not in ("str", "stp"):
            ops = [o.strip().rstrip("!") for o in rest.split(",")]
            dests = ops[:2] if op == "ldp" else ops[:1]
            for dst in dests:
                assert dst not in pinned_sels, f"int_lane_step_insns clobbered pinned ZA selector {dst}: {ins}"
    for ins in sme_insns:
        op, rest = ins.split(None, 1)
        dst = rest.split(",")[0].strip()
        assert not (dst.startswith("za0") or (op in ("ld1w", "zero") and "za0" in rest)), (
            f"sme2_step_insns overwrote hoisted za0h: {ins}"
        )


def emit_kernel(name, nwords=8):
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    int_stride = 32 if nwords == 8 else 48
    one_reg = "z28" if nwords == 8 else "z27"

    F_INT0 = 0
    F_INT1 = int_stride
    F_INT2 = 2 * int_stride
    F_D8 = 3 * int_stride
    F_X19 = F_D8 + 64
    F_INIT = F_X19 + 96
    F_OUT = F_INIT + 8
    F_GROUPS = F_OUT + 8
    F_STEPS = F_GROUPS + 8
    FRAME = ((F_STEPS + 4 + 15) // 16) * 16

    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x5, L_{name}_early")
    e(f"cbz w3, L_{name}_early")

    e("mrs x16, tpidr2_el0")
    e(f"cbz x16, L_{name}_tpidr2_ok")
    e("ldrh w15, [x16, #10]")
    e("ldr w14, [x16, #12]")
    e("orr w15, w15, w14")
    e(f"cbz w15, L_{name}_tpidr2_ok")
    e("mov x8, #0")
    e(f"b L_{name}_early")
    L.append(f"L_{name}_tpidr2_ok:")

    e(f"sub sp, sp, #{FRAME}")
    for n in range(8, 16, 2):
        e(f"stp d{n}, d{n + 1}, [sp, #{F_D8 + 8 * (n - 8)}]")
    for n in range(19, 31, 2):
        e(f"stp x{n}, x{n + 1}, [sp, #{F_X19 + 8 * (n - 19)}]")
    e(f"add x29, sp, #{F_X19 + 80}")

    e(f"str x0, [sp, #{F_INIT}]")
    e(f"mov {KEY_REG}, x1")
    e(f"mov {FLAGS_REG}, w2")
    e(f"str w3, [sp, #{F_STEPS}]")
    e(f"str x4, [sp, #{F_OUT}]")
    e(f"str x5, [sp, #{F_GROUPS}]")

    e("mrs x16, tpidr2_el0")
    e(f"cbz x16, L_{name}_za_ok")
    e("ldr x14, [x16]")
    e(f"cbz x14, L_{name}_za_clr")
    e("ldrh w15, [x16, #8]")
    e(f"cbz w15, L_{name}_za_clr")
    e("mov w12, #0")
    L.append(f"L_{name}_za_save:")
    e("str za[w12, 0], [x14]")
    e("addsvl x14, x14, #1")
    e("add w12, w12, #1")
    e("cmp w12, w15")
    e(f"b.lo L_{name}_za_save")
    L.append(f"L_{name}_za_clr:")
    e("msr tpidr2_el0, xzr")
    L.append(f"L_{name}_za_ok:")

    e("smstart sm")
    e("smstart za")

    e("ptrue p0.s")
    e(f"mov x8, #{nwords}")
    e("whilelo p1.s, xzr, x8")
    if out_words >= 5:
        e(f"mov x8, #{out_words}")
        e("whilelo p3.s, xzr, x8")

    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")
    e(f"mov {one_reg}.s, #1")

    for i in range(4):
        e(f"mov w8, #{IV[i] & 0xffff}")
        e(f"movk w8, #{IV[i] >> 16}, lsl #16")
        e(f"dup z{16 + i}.s, w8")
    e("mov za2h.s[w12, 0:3], { z16.s - z19.s }")

    for i in range(8):
        e(f"ldr w8, [{KEY_REG}, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("mov za3h.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za3h.s[w13, 0:3], { z20.s - z23.s }")

    group_lbl = f"L_{name}_group"
    step_lbl = f"L_{name}_step"
    L.append(f"{group_lbl}:")

    e(f"ldr x0, [sp, #{F_INIT}]")
    for r_idx in range(16):
        sel = ZA_SELS[r_idx // 4]
        sl = r_idx % 4
        off = in_bytes * r_idx
        if off == 0:
            e(f"ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x0]")
        else:
            e(f"add x8, x0, #{off}")
            e(f"ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x8]")
    e("mov { z16.s - z19.s }, za0v.s[w12, 0:3]")
    e("mov { z20.s - z23.s }, za0v.s[w13, 0:3]")
    if nwords >= 9:
        e("mov { z28.s - z31.s }, za0v.s[w14, 0:3]")

    for idx, buf_off in ((0, F_INT0), (1, F_INT1), (2, F_INT2)):
        src_off = 16 * in_bytes + idx * in_bytes
        if nwords == 8 and idx == 0:
            e("add x8, x0, #512")
            e("ldp x1, x2, [x8, #0]")
            e(f"stp x1, x2, [sp, #{buf_off}]")
            e("ldp x1, x2, [x8, #16]")
            e(f"stp x1, x2, [sp, #{buf_off + 16}]")
        elif nwords == 8:
            e(f"ldp x1, x2, [x8, #{32 * idx}]")
            e(f"stp x1, x2, [sp, #{buf_off}]")
            e(f"ldp x1, x2, [x8, #{32 * idx + 16}]")
            e(f"stp x1, x2, [sp, #{buf_off + 16}]")
        else:
            e(f"add x8, x0, #{src_off}")
            e("ldp x1, x2, [x8, #0]")
            e(f"stp x1, x2, [sp, #{buf_off}]")
            e("ldp x1, x2, [x8, #16]")
            e(f"stp x1, x2, [sp, #{buf_off + 16}]")
            if nwords == 9:
                e("ldr w1, [x8, #32]")
                e(f"str w1, [sp, #{buf_off + 32}]")
            else:
                e("ldr x1, [x8, #32]")
                e(f"str x1, [sp, #{buf_off + 32}]")
    e(f"add x0, x0, #{19 * in_bytes}")
    e(f"str x0, [sp, #{F_INIT}]")

    for ins in sme2_hoist_r0_insns(nwords=nwords):
        e(ins)

    e(f"ldr {STEP_REG}, [sp, #{F_STEPS}]")

    L.append(f"{step_lbl}:")
    sme_insns = sme2_step_insns(pred_sel=None, nwords=nwords, hoisted_r0=True)
    int_insns = (
        int_lane_step_insns(F_INT0, nwords=nwords)
        + int_lane_step_insns(F_INT1, nwords=nwords)
        + int_lane_step_insns(F_INT2, nwords=nwords)
    )
    check_step_invariants(sme_insns, int_insns)
    for ins in interleave(sme_insns, int_insns):
        e(ins)
    e(f"subs {STEP_REG}, {STEP_REG}, #1")
    e(f"b.ne {step_lbl}")

    e(f"ldr x4, [sp, #{F_OUT}]")
    if out_words == 4:
        e("zip1 z4.s, z20.s, z21.s")
        e("zip2 z5.s, z20.s, z21.s")
        e("zip1 z6.s, z22.s, z23.s")
        e("zip2 z7.s, z22.s, z23.s")
        e("zip1 z0.d, z4.d, z6.d")
        e("zip2 z1.d, z4.d, z6.d")
        e("zip1 z2.d, z5.d, z7.d")
        e("zip2 z3.d, z5.d, z7.d")
        e("st1w { z0.s }, p0, [x4]")
        e("add x8, x4, #64")
        e("st1w { z1.s }, p0, [x8]")
        e("add x8, x4, #128")
        e("st1w { z2.s }, p0, [x8]")
        e("add x8, x4, #192")
        e("st1w { z3.s }, p0, [x8]")
        e(f"ldp x1, x2, [sp, #{F_INT0 + 16}]")
        e("stp x1, x2, [x4, #256]")
        e(f"ldp x1, x2, [sp, #{F_INT1 + 16}]")
        e("stp x1, x2, [x4, #272]")
        e(f"ldp x1, x2, [sp, #{F_INT2 + 16}]")
        e("stp x1, x2, [x4, #288]")
    else:
        e("mov za1v.s[w12, 0:3], { z20.s - z23.s }")
        e("mov za1v.s[w13, 0:3], { z28.s - z31.s }")
        for r_idx in range(16):
            sel = ZA_SELS[r_idx // 4]
            sl = r_idx % 4
            off = out_bytes * r_idx
            if off == 0:
                e(f"st1w {{ za1h.s[{sel}, {sl}] }}, p3, [x4]")
            else:
                e(f"add x8, x4, #{off}")
                e(f"st1w {{ za1h.s[{sel}, {sl}] }}, p3, [x8]")
        for idx, buf_off in ((0, F_INT0), (1, F_INT1), (2, F_INT2)):
            e(f"add x8, x4, #{16 * out_bytes + out_bytes * idx}")
            e(f"ldp x1, x2, [sp, #{buf_off + 16}]")
            if out_words == 5:
                e(f"ldr w3, [sp, #{buf_off + 32}]")
                e("stp x1, x2, [x8, #0]")
                e("str w3, [x8, #16]")
            else:
                e(f"ldr x3, [sp, #{buf_off + 32}]")
                e("stp x1, x2, [x8, #0]")
                e("str x3, [x8, #16]")
    e(f"add x4, x4, #{19 * out_bytes}")
    e(f"str x4, [sp, #{F_OUT}]")

    e(f"ldr x5, [sp, #{F_GROUPS}]")
    e("subs x5, x5, #1")
    e(f"str x5, [sp, #{F_GROUPS}]")
    e(f"b.ne {group_lbl}")

    e("mov x0, #16")
    e("smstop za")
    e("smstop sm")
    for n in range(19, 31, 2):
        e(f"ldp x{n}, x{n + 1}, [sp, #{F_X19 + 8 * (n - 19)}]")
    for n in range(8, 16, 2):
        e(f"ldp d{n}, d{n + 1}, [sp, #{F_D8 + 8 * (n - 8)}]")
    e(f"add sp, sp, #{FRAME}")
    e("ret")

    L.append(f"L_{name}_early:")
    e("mov x0, x8")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def emit_transpose_store_4vecs(e, z_src, dst_off, x_base="x8"):
    z0, z1, z2, z3 = z_src
    e(f"zip1 z4.s, {z0}.s, {z1}.s")
    e(f"zip2 z5.s, {z0}.s, {z1}.s")
    e(f"zip1 z6.s, {z2}.s, {z3}.s")
    e(f"zip2 z7.s, {z2}.s, {z3}.s")
    e("zip1 z0.d, z4.d, z6.d")
    e("zip2 z1.d, z4.d, z6.d")
    e("zip1 z2.d, z5.d, z7.d")
    e("zip2 z3.d, z5.d, z7.d")
    e(f"add {x_base}, sp, #{dst_off}")
    e(f"st1w {{ z0.s }}, p0, [{x_base}]")
    e(f"add {x_base}, {x_base}, #64")
    e(f"st1w {{ z1.s }}, p0, [{x_base}]")
    e(f"add {x_base}, {x_base}, #64")
    e(f"st1w {{ z2.s }}, p0, [{x_base}]")
    e(f"add {x_base}, {x_base}, #64")
    e(f"st1w {{ z3.s }}, p0, [{x_base}]")


def emit_varlen_kernel(name, nwords=8):
    in_bytes = 4 * nwords
    out_words = nwords - 4
    out_bytes = 4 * out_words
    int_stride = 32 if nwords == 8 else 48
    one_reg = "z28" if nwords == 8 else "z27"

    V_INT0 = 0
    V_INT1 = int_stride
    V_ORDER = 2 * int_stride
    V_NEXT = V_ORDER + 8
    V_D = V_NEXT + 8
    V_D8 = ((V_D + 4 + 15) // 16) * 16
    V_X19 = V_D8 + 64
    V_REM = V_X19 + 96
    V_IDX = ((V_REM + 72 + 15) // 16) * 16
    V_DUMP_ST = ((V_IDX + 144 + 63) // 64) * 64
    V_DUMP_PFX = V_DUMP_ST + 256
    V_DUMP_W4 = V_DUMP_PFX + 256 if out_words >= 5 else None
    V_DUMP_W5 = V_DUMP_W4 + 64 if out_words == 6 else None
    V_COUNTS = (
        (V_DUMP_W5 + 64)
        if V_DUMP_W5 is not None
        else ((V_DUMP_W4 + 64) if V_DUMP_W4 is not None else (V_DUMP_PFX + 256))
    )
    V_LOCAL_ORD = ((V_COUNTS + 72 + 15) // 16) * 16
    V_FRAME = ((V_LOCAL_ORD + 1024 + 63) // 64) * 64
    OUTLIER_GAP = 20
    assert V_FRAME % 64 == 0 and V_FRAME < 4096

    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x3, L_{name}_early")

    e("mrs x16, tpidr2_el0")
    e(f"cbz x16, L_{name}_tpidr2_ok")
    e("ldrh w15, [x16, #10]")
    e("ldr w14, [x16, #12]")
    e("orr w15, w15, w14")
    e(f"cbz w15, L_{name}_tpidr2_ok")
    e("mov x8, #0")
    e(f"b L_{name}_early")
    L.append(f"L_{name}_tpidr2_ok:")

    e(f"sub sp, sp, #{V_FRAME}")
    for n in range(8, 16, 2):
        e(f"stp d{n}, d{n + 1}, [sp, #{V_D8 + 8 * (n - 8)}]")
    for n in range(19, 31, 2):
        e(f"stp x{n}, x{n + 1}, [sp, #{V_X19 + 8 * (n - 19)}]")
    e(f"add x29, sp, #{V_X19 + 80}")

    e("mov x22, x0")
    e("mov x23, x1")
    e(f"str x2, [sp, #{V_ORDER}]")
    e("mov x28, x3")
    e(f"mov {KEY_REG}, x4")
    e(f"mov {FLAGS_REG}, w5")
    e("mov x24, x6")

    e(f"cbnz x2, L_{name}_order_ready")
    e(f"add x9, sp, #{V_COUNTS}")
    for off in range(0, 64, 16):
        e(f"stp xzr, xzr, [x9, #{off}]")
    e("str xzr, [x9, #64]")

    e("mov x0, #0")
    e("mov w7, #0")
    L.append(f"L_{name}_csort_p1:")
    e("ldr w4, [x23, x0, lsl #2]")
    e(f"cbnz w4, L_{name}_csort_nz")
    emit_addr_stride(e, "x8", "x22", "x0", in_bytes)
    e("ldp x2, x3, [x8, #16]")
    if out_words == 5:
        e("ldr w5, [x8, #32]")
    elif out_words == 6:
        e("ldr x5, [x8, #32]")
    emit_addr_stride(e, "x8", "x24", "x0", out_bytes)
    e("stp x2, x3, [x8, #0]")
    if out_words == 5:
        e("str w5, [x8, #16]")
    elif out_words == 6:
        e("str x5, [x8, #16]")
    e(f"b L_{name}_csort_p1_next")
    L.append(f"L_{name}_csort_nz:")
    e("ldrb w5, [x9, x4]")
    e("add w5, w5, #1")
    e("strb w5, [x9, x4]")
    e("cmp w4, w7")
    e(f"b.ls L_{name}_csort_p1_next")
    e("mov w7, w4")
    L.append(f"L_{name}_csort_p1_next:")
    e("add x0, x0, #1")
    e("cmp x0, x28")
    e(f"b.lo L_{name}_csort_p1")

    e(f"cbz w7, L_{name}_epilogue")

    e("mov w6, #0")
    e("mov x1, x7")
    L.append(f"L_{name}_csort_pfx:")
    e("ldrb w5, [x9, x1]")
    e("strb w6, [x9, x1]")
    e("add w6, w6, w5")
    e("subs x1, x1, #1")
    e(f"b.ne L_{name}_csort_pfx")

    e(f"add x10, sp, #{V_LOCAL_ORD}")
    e("mov x0, #0")
    L.append(f"L_{name}_csort_p2:")
    e("ldr w4, [x23, x0, lsl #2]")
    e(f"cbz w4, L_{name}_csort_p2_next")
    e("ldrb w5, [x9, x4]")
    e("str x0, [x10, x5, lsl #3]")
    e("add w5, w5, #1")
    e("strb w5, [x9, x4]")
    L.append(f"L_{name}_csort_p2_next:")
    e("add x0, x0, #1")
    e("cmp x0, x28")
    e(f"b.lo L_{name}_csort_p2")

    e(f"str x10, [sp, #{V_ORDER}]")
    e("mov x28, x6")
    L.append(f"L_{name}_order_ready:")

    e("mrs x16, tpidr2_el0")
    e(f"cbz x16, L_{name}_za_ok")
    e("ldr x14, [x16]")
    e(f"cbz x14, L_{name}_za_clr")
    e("ldrh w15, [x16, #8]")
    e(f"cbz w15, L_{name}_za_clr")
    e("mov w12, #0")
    L.append(f"L_{name}_za_save:")
    e("str za[w12, 0], [x14]")
    e("addsvl x14, x14, #1")
    e("add w12, w12, #1")
    e("cmp w12, w15")
    e(f"b.lo L_{name}_za_save")
    L.append(f"L_{name}_za_clr:")
    e("msr tpidr2_el0, xzr")
    L.append(f"L_{name}_za_ok:")

    e("smstart sm")
    e("smstart za")

    e("ptrue p0.s")
    e(f"mov x8, #{nwords}")
    e("whilelo p1.s, xzr, x8")

    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")
    e(f"mov {one_reg}.s, #1")

    for i in range(4):
        e(f"mov w8, #{IV[i] & 0xffff}")
        e(f"movk w8, #{IV[i] >> 16}, lsl #16")
        e(f"dup z{16 + i}.s, w8")
    e("mov za2h.s[w12, 0:3], { z16.s - z19.s }")

    for i in range(8):
        e(f"ldr w8, [{KEY_REG}, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("mov za3h.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za3h.s[w13, 0:3], { z20.s - z23.s }")

    for off in range(0, 2 * int_stride, 16):
        e(f"stp xzr, xzr, [sp, #{off}]")
    e(f"add x9, sp, #{V_REM}")
    for off in range(0, 64, 16):
        e(f"stp xzr, xzr, [x9, #{off}]")
    e("str xzr, [x9, #64]")
    e(f"add x10, sp, #{V_IDX}")
    e("mov x8, #-1")
    for off in range(0, 144, 16):
        e(f"stp x8, x8, [x10, #{off}]")

    e(f"ldr x7, [sp, #{V_ORDER}]")
    e("mov x0, #0")
    e("mov w12, #0")
    L.append(f"L_{name}_init_sme:")
    e("cmp x0, x28")
    e(f"b.hs L_{name}_init_sme_done")
    e("cmp w12, #16")
    e(f"b.hs L_{name}_init_sme_done")
    e("ldr x11, [x7, x0, lsl #3]")
    emit_addr_stride(e, "x8", "x22", "x11", in_bytes)
    e("ld1w { za0h.s[w12, 0] }, p1/z, [x8]")
    e("ldr w1, [x23, x11, lsl #2]")
    e("str w1, [x9, x0, lsl #2]")
    e("str x11, [x10, x0, lsl #3]")
    e("add x0, x0, #1")
    e("add w12, w12, #1")
    e(f"b L_{name}_init_sme")
    L.append(f"L_{name}_init_sme_done:")
    e("mov w12, #0")
    e("mov { z16.s - z19.s }, za0v.s[w12, 0:3]")
    e("mov { z20.s - z23.s }, za0v.s[w13, 0:3]")
    if nwords >= 9:
        e("mov { z28.s - z31.s }, za0v.s[w14, 0:3]")
    for ins in sme2_hoist_r0_insns(nwords=nwords):
        e(ins)

    for lane_idx, buf_off in ((16, V_INT0), (17, V_INT1)):
        e("cmp x0, x28")
        e(f"b.hs L_{name}_init_int_done")
        e("ldr x11, [x7, x0, lsl #3]")
        emit_addr_stride(e, "x8", "x22", "x11", in_bytes)
        e("ldp x1, x2, [x8, #0]")
        e(f"stp x1, x2, [sp, #{buf_off}]")
        e("ldp x1, x2, [x8, #16]")
        e(f"stp x1, x2, [sp, #{buf_off + 16}]")
        if nwords == 9:
            e("ldr w1, [x8, #32]")
            e(f"str w1, [sp, #{buf_off + 32}]")
        elif nwords == 10:
            e("ldr x1, [x8, #32]")
            e(f"str x1, [sp, #{buf_off + 32}]")
        e("ldr w1, [x23, x11, lsl #2]")
        e(f"str w1, [x9, #{4 * lane_idx}]")
        e(f"str x11, [x10, #{8 * lane_idx}]")
        e("add x0, x0, #1")

    L.append(f"L_{name}_init_int_done:")
    e(f"str x0, [sp, #{V_NEXT}]")

    L.append(f"L_{name}_phase1:")
    e(f"ldr x0, [sp, #{V_NEXT}]")
    e("cmp x0, x28")
    e(f"b.hs L_{name}_phase2_enter")

    e(f"add x9, sp, #{V_REM}")
    e("ldr w3, [x9, #0]")
    e("mov x1, #1")
    L.append(f"L_{name}_p1_min:")
    e("ldr w4, [x9, x1, lsl #2]")
    e("cmp w4, w3")
    e(f"b.hs L_{name}_p1_min_next")
    e("mov w3, w4")
    L.append(f"L_{name}_p1_min_next:")
    e("add x1, x1, #1")
    e("cmp x1, #18")
    e(f"b.lo L_{name}_p1_min")

    e(f"str w3, [sp, #{V_D}]")
    e(f"mov {STEP_REG}, w3")
    L.append(f"L_{name}_p1_step:")
    sme_p1 = sme2_step_insns(pred_sel=None, nwords=nwords, hoisted_r0=True)
    int_insns = int_lane_step_insns(V_INT0, nwords=nwords) + int_lane_step_insns(V_INT1, nwords=nwords)
    check_step_invariants(sme_p1, int_insns)
    for ins in interleave(sme_p1, int_insns):
        e(ins)
    e(f"subs {STEP_REG}, {STEP_REG}, #1")
    e(f"b.ne L_{name}_p1_step")

    e(f"ldr w6, [sp, #{V_D}]")
    e(f"add x9, sp, #{V_REM}")
    e(f"add x10, sp, #{V_IDX}")
    e(f"ldr x0, [sp, #{V_NEXT}]")
    e("mov x1, #0")
    e("mov w7, #0")
    L.append(f"L_{name}_p1_sub_sme:")
    e("ldr w4, [x9, x1, lsl #2]")
    e("subs w4, w4, w6")
    e("str w4, [x9, x1, lsl #2]")
    e(f"b.ne L_{name}_p1_sub_next")
    e("mov w7, #1")
    L.append(f"L_{name}_p1_sub_next:")
    e("add x1, x1, #1")
    e("cmp x1, #16")
    e(f"b.lo L_{name}_p1_sub_sme")

    e(f"cbz w7, L_{name}_p1_int")

    emit_transpose_store_4vecs(e, ("z20", "z21", "z22", "z23"), V_DUMP_ST)
    if V_DUMP_W4 is not None:
        e(f"add x8, sp, #{V_DUMP_W4}")
        e("st1w { z28.s }, p0, [x8]")
    if V_DUMP_W5 is not None:
        e(f"add x8, sp, #{V_DUMP_W5}")
        e("st1w { z29.s }, p0, [x8]")
    e("mov w12, #0")
    e("mov za0v.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za0v.s[w13, 0:3], { z20.s - z23.s }")
    if nwords >= 9:
        e("mov za0v.s[w14, 0:3], { z28.s - z31.s }")
    e(f"ldr x7, [sp, #{V_ORDER}]")
    e(f"add x11, sp, #{V_DUMP_ST}")
    e("mov x1, #0")
    e("mov w12, #0")
    L.append(f"L_{name}_p1_refill_sme:")
    e("ldr w4, [x9, x1, lsl #2]")
    e(f"cbnz w4, L_{name}_p1_refill_next")
    e("ldr x5, [x10, x1, lsl #3]")
    e("add x8, x11, x1, lsl #4")
    e("ldp x2, x3, [x8, #0]")
    emit_addr_stride(e, "x8", "x24", "x5", out_bytes)
    e("stp x2, x3, [x8, #0]")
    if V_DUMP_W4 is not None:
        e(f"add x2, sp, #{V_DUMP_W4}")
        e("ldr w2, [x2, x1, lsl #2]")
        e("str w2, [x8, #16]")
    if V_DUMP_W5 is not None:
        e(f"add x2, sp, #{V_DUMP_W5}")
        e("ldr w2, [x2, x1, lsl #2]")
        e("str w2, [x8, #20]")
    e("cmp x0, x28")
    e(f"b.hs L_{name}_p1_sme_idle")
    e("ldr x5, [x7, x0, lsl #3]")
    emit_addr_stride(e, "x8", "x22", "x5", in_bytes)
    e("ld1w { za0h.s[w12, 0] }, p1/z, [x8]")
    e("ldr w4, [x23, x5, lsl #2]")
    e("str w4, [x9, x1, lsl #2]")
    e("str x5, [x10, x1, lsl #3]")
    e("add x0, x0, #1")
    e(f"b L_{name}_p1_refill_next")
    L.append(f"L_{name}_p1_sme_idle:")
    e("mov x8, #-1")
    e("str x8, [x10, x1, lsl #3]")
    L.append(f"L_{name}_p1_refill_next:")
    e("add x1, x1, #1")
    e("add w12, w12, #1")
    e("cmp x1, #16")
    e(f"b.lo L_{name}_p1_refill_sme")
    e("mov w12, #0")
    e("mov { z16.s - z19.s }, za0v.s[w12, 0:3]")
    e("mov { z20.s - z23.s }, za0v.s[w13, 0:3]")
    if nwords >= 9:
        e("mov { z28.s - z31.s }, za0v.s[w14, 0:3]")
    for ins in sme2_hoist_r0_insns(nwords=nwords):
        e(ins)

    L.append(f"L_{name}_p1_int:")
    e(f"ldr x7, [sp, #{V_ORDER}]")
    for lane_idx, buf_off in ((16, V_INT0), (17, V_INT1)):
        done_l = f"L_{name}_p1_int{lane_idx}_done"
        idle_l = f"L_{name}_p1_int{lane_idx}_idle"
        e(f"ldr w4, [x9, #{4 * lane_idx}]")
        e("subs w4, w4, w6")
        e(f"str w4, [x9, #{4 * lane_idx}]")
        e(f"b.ne {done_l}")
        e(f"ldr x5, [x10, #{8 * lane_idx}]")
        e(f"ldp x2, x3, [sp, #{buf_off + 16}]")
        emit_addr_stride(e, "x8", "x24", "x5", out_bytes)
        e("stp x2, x3, [x8, #0]")
        if out_words == 5:
            e(f"ldr w2, [sp, #{buf_off + 32}]")
            e("str w2, [x8, #16]")
        elif out_words == 6:
            e(f"ldr x2, [sp, #{buf_off + 32}]")
            e("str x2, [x8, #16]")
        e("cmp x0, x28")
        e(f"b.hs {idle_l}")
        e("ldr x5, [x7, x0, lsl #3]")
        emit_addr_stride(e, "x8", "x22", "x5", in_bytes)
        e("ldp x2, x3, [x8, #0]")
        e(f"stp x2, x3, [sp, #{buf_off}]")
        e("ldp x2, x3, [x8, #16]")
        e(f"stp x2, x3, [sp, #{buf_off + 16}]")
        if nwords == 9:
            e("ldr w2, [x8, #32]")
            e(f"str w2, [sp, #{buf_off + 32}]")
        elif nwords == 10:
            e("ldr x2, [x8, #32]")
            e(f"str x2, [sp, #{buf_off + 32}]")
        e("ldr w4, [x23, x5, lsl #2]")
        e(f"str w4, [x9, #{4 * lane_idx}]")
        e(f"str x5, [x10, #{8 * lane_idx}]")
        e("add x0, x0, #1")
        e(f"b {done_l}")
        L.append(f"{idle_l}:")
        e("mov x8, #-1")
        e(f"str x8, [x10, #{8 * lane_idx}]")
        L.append(f"{done_l}:")

    e(f"str x0, [sp, #{V_NEXT}]")
    e(f"b L_{name}_phase1")

    L.append(f"L_{name}_phase2_enter:")
    e(f"add x9, sp, #{V_REM}")
    e("ld1w { z24.s }, p0/z, [x9]")
    e("mov z25.s, #0")
    e("mov z26.s, #-1")

    L.append(f"L_{name}_phase2:")
    e(f"add x9, sp, #{V_REM}")
    e("mov x1, #0")
    e("mov w2, #0")
    e("mov w3, #0")
    e("mov w4, #0")
    L.append(f"L_{name}_p2_scan:")
    e("ldr w6, [x9, x1, lsl #2]")
    e(f"cbz w6, L_{name}_p2_scan_next")
    e("add w2, w2, #1")
    e("cmp w6, w3")
    e(f"b.lo L_{name}_p2_chk2")
    e("mov w4, w3")
    e("mov w3, w6")
    e(f"b L_{name}_p2_scan_next")
    L.append(f"L_{name}_p2_chk2:")
    e("cmp w6, w4")
    e(f"b.ls L_{name}_p2_scan_next")
    e("mov w4, w6")
    L.append(f"L_{name}_p2_scan_next:")
    e("add x1, x1, #1")
    e("cmp x1, #18")
    e(f"b.lo L_{name}_p2_scan")

    e(f"cbz w2, L_{name}_phase3_flush")

    e("mov w5, w3")
    e("cmp w2, #1")
    e(f"b.ne L_{name}_p2_multi")
    e(f"cmp w3, #{OUTLIER_GAP}")
    e(f"b.hi L_{name}_phase3_flush")
    e(f"b L_{name}_p2_clamp")
    L.append(f"L_{name}_p2_multi:")
    e("sub w6, w3, w4")
    e(f"cmp w6, #{OUTLIER_GAP}")
    e(f"b.ls L_{name}_p2_clamp")
    e("mov w5, w4")

    L.append(f"L_{name}_p2_clamp:")
    for lane_idx in (16, 17):
        skip_c = f"L_{name}_p2_clamp{lane_idx}_skip"
        e(f"ldr w6, [x9, #{4 * lane_idx}]")
        e(f"cbz w6, {skip_c}")
        e("cmp w6, w5")
        e(f"b.hs {skip_c}")
        e("mov w5, w6")
        L.append(f"{skip_c}:")

    e(f"str w5, [sp, #{V_D}]")
    e(f"mov {STEP_REG}, w5")
    L.append(f"L_{name}_p2_step:")
    sme_p2 = sme2_step_insns(pred_sel="p2", nwords=nwords, hoisted_r0=True)
    check_step_invariants(sme_p2, int_insns)
    for ins in interleave(sme_p2, int_insns):
        e(ins)
    e(f"subs {STEP_REG}, {STEP_REG}, #1")
    e(f"b.ne L_{name}_p2_step")

    e(f"ldr w6, [sp, #{V_D}]")
    e(f"add x9, sp, #{V_REM}")
    e(f"add x10, sp, #{V_IDX}")
    e("mov x1, #0")
    L.append(f"L_{name}_p2_sub_sme:")
    e("ldr w4, [x9, x1, lsl #2]")
    e(f"cbz w4, L_{name}_p2_sub_next")
    e("subs w4, w4, w6")
    e(f"b.hi L_{name}_p2_sub_store")
    e("mov w4, #0")
    L.append(f"L_{name}_p2_sub_store:")
    e("str w4, [x9, x1, lsl #2]")
    L.append(f"L_{name}_p2_sub_next:")
    e("add x1, x1, #1")
    e("cmp x1, #16")
    e(f"b.lo L_{name}_p2_sub_sme")

    for lane_idx, buf_off in ((16, V_INT0), (17, V_INT1)):
        done_l = f"L_{name}_p2_int{lane_idx}_done"
        e(f"ldr w4, [x9, #{4 * lane_idx}]")
        e(f"cbz w4, {done_l}")
        e("subs w4, w4, w6")
        e(f"str w4, [x9, #{4 * lane_idx}]")
        e(f"b.ne {done_l}")
        e(f"ldr x5, [x10, #{8 * lane_idx}]")
        e(f"ldp x2, x3, [sp, #{buf_off + 16}]")
        emit_addr_stride(e, "x8", "x24", "x5", out_bytes)
        e("stp x2, x3, [x8, #0]")
        if out_words == 5:
            e(f"ldr w2, [sp, #{buf_off + 32}]")
            e("str w2, [x8, #16]")
        elif out_words == 6:
            e(f"ldr x2, [sp, #{buf_off + 32}]")
            e("str x2, [x8, #16]")
        e("mov x8, #-1")
        e(f"str x8, [x10, #{8 * lane_idx}]")
        L.append(f"{done_l}:")

    e(f"b L_{name}_phase2")

    L.append(f"L_{name}_phase3_flush:")
    emit_transpose_store_4vecs(e, ("z20", "z21", "z22", "z23"), V_DUMP_ST)
    if V_DUMP_W4 is not None:
        e(f"add x8, sp, #{V_DUMP_W4}")
        e("st1w { z28.s }, p0, [x8]")
    if V_DUMP_W5 is not None:
        e(f"add x8, sp, #{V_DUMP_W5}")
        e("st1w { z29.s }, p0, [x8]")
    e(f"cbz w2, L_{name}_p3_smstop")
    emit_transpose_store_4vecs(e, ("z16", "z17", "z18", "z19"), V_DUMP_PFX)
    L.append(f"L_{name}_p3_smstop:")
    e("smstop za")
    e("smstop sm")

    e(f"cbz w2, L_{name}_p3_scatter")
    for lane_idx, buf_off in ((16, V_INT0), (17, V_INT1)):
        skip_l = f"L_{name}_p3_int{lane_idx}_skip"
        e(f"add x9, sp, #{V_REM}")
        e(f"ldr {STEP_REG}, [x9, #{4 * lane_idx}]")
        e(f"cbz {STEP_REG}, {skip_l}")
        if buf_off != V_INT0:
            for off in range(0, 32, 8):
                e(f"ldp w2, w3, [sp, #{buf_off + off}]")
                e(f"stp w2, w3, [sp, #{V_INT0 + off}]")
            if nwords == 9:
                e(f"ldr w2, [sp, #{buf_off + 32}]")
                e(f"str w2, [sp, #{V_INT0 + 32}]")
            elif nwords == 10:
                e(f"ldr x2, [sp, #{buf_off + 32}]")
                e(f"str x2, [sp, #{V_INT0 + 32}]")
        e(f"add x10, sp, #{V_IDX}")
        e(f"ldr x22, [x10, #{8 * lane_idx}]")
        e(f"b L_{name}_p3_run_outlier")
        L.append(f"{skip_l}:")

    L.append(f"L_{name}_p3_scatter:")
    e("mov x22, #-1")
    e(f"mov {STEP_REG}, #0")
    e(f"add x9, sp, #{V_REM}")
    e(f"add x10, sp, #{V_IDX}")
    e(f"add x11, sp, #{V_DUMP_ST}")
    e("mov x1, #0")
    L.append(f"L_{name}_p3_sme:")
    e("ldr x5, [x10, x1, lsl #3]")
    e("add x8, x5, #1")
    e(f"cbz x8, L_{name}_p3_sme_next")
    e("ldr w4, [x9, x1, lsl #2]")
    e(f"cbnz w4, L_{name}_p3_sme_outlier")
    e("add x8, x11, x1, lsl #4")
    e("ldp x2, x3, [x8, #0]")
    emit_addr_stride(e, "x8", "x24", "x5", out_bytes)
    e("stp x2, x3, [x8, #0]")
    if V_DUMP_W4 is not None:
        e(f"add x2, sp, #{V_DUMP_W4}")
        e("ldr w2, [x2, x1, lsl #2]")
        e("str w2, [x8, #16]")
    if V_DUMP_W5 is not None:
        e(f"add x2, sp, #{V_DUMP_W5}")
        e("ldr w2, [x2, x1, lsl #2]")
        e("str w2, [x8, #20]")
    e(f"b L_{name}_p3_sme_next")
    L.append(f"L_{name}_p3_sme_outlier:")
    e("mov x22, x5")
    e(f"mov {STEP_REG}, w4")
    e(f"add x8, sp, #{V_DUMP_PFX}")
    e("add x8, x8, x1, lsl #4")
    e("ldp w2, w3, [x8, #0]")
    e(f"stp w2, w3, [sp, #{V_INT0}]")
    e("ldp w2, w3, [x8, #8]")
    e(f"stp w2, w3, [sp, #{V_INT0 + 8}]")
    e("add x8, x11, x1, lsl #4")
    e("ldp w2, w3, [x8, #0]")
    e(f"stp w2, w3, [sp, #{V_INT0 + 16}]")
    e("ldp w2, w3, [x8, #8]")
    e(f"stp w2, w3, [sp, #{V_INT0 + 24}]")
    if V_DUMP_W4 is not None:
        e(f"add x8, sp, #{V_DUMP_W4}")
        e("ldr w2, [x8, x1, lsl #2]")
        e(f"str w2, [sp, #{V_INT0 + 32}]")
    if V_DUMP_W5 is not None:
        e(f"add x8, sp, #{V_DUMP_W5}")
        e("ldr w2, [x8, x1, lsl #2]")
        e(f"str w2, [sp, #{V_INT0 + 36}]")
    L.append(f"L_{name}_p3_sme_next:")
    e("add x1, x1, #1")
    e("cmp x1, #16")
    e(f"b.lo L_{name}_p3_sme")

    e(f"cbz {STEP_REG}, L_{name}_epilogue")
    L.append(f"L_{name}_p3_run_outlier:")
    for ins in int_lane_step_insns(V_INT0, nwords=nwords):
        e(ins)
    e(f"subs {STEP_REG}, {STEP_REG}, #1")
    e(f"b.ne L_{name}_p3_run_outlier")
    e(f"ldp x2, x3, [sp, #{V_INT0 + 16}]")
    emit_addr_stride(e, "x8", "x24", "x22", out_bytes)
    e("stp x2, x3, [x8, #0]")
    if out_words == 5:
        e(f"ldr w2, [sp, #{V_INT0 + 32}]")
        e("str w2, [x8, #16]")
    elif out_words == 6:
        e(f"ldr x2, [sp, #{V_INT0 + 32}]")
        e("str x2, [x8, #16]")
    e(f"ldr w4, [sp, #{V_REM + 64}]")
    e(f"ldr w5, [sp, #{V_REM + 68}]")
    e("orr w4, w4, w5")
    e(f"cbz w4, L_{name}_epilogue")
    e(f"str wzr, [sp, #{V_REM + 64}]")
    e(f"str wzr, [sp, #{V_REM + 68}]")
    e(f"b L_{name}_p3_scatter")

    L.append(f"L_{name}_epilogue:")
    e("mov x0, #16")
    for n in range(19, 31, 2):
        e(f"ldp x{n}, x{n + 1}, [sp, #{V_X19 + 8 * (n - 19)}]")
    for n in range(8, 16, 2):
        e(f"ldp d{n}, d{n + 1}, [sp, #{V_D8 + 8 * (n - 8)}]")
    e(f"add sp, sp, #{V_FRAME}")
    e("ret")

    L.append(f"L_{name}_early:")
    e("mov x0, x8")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def main():
    parts = [
        "// Generated by tools/gen_chain_sme2.py; SME2+int hybrid fused hash-chain contract in its header.",
        ".arch armv9-a+sme2\n.text",
        emit_kernel("blake3_servil_sme2_chain32_trunc16", 8),
        emit_varlen_kernel("blake3_servil_sme2_chain32_varlen_trunc16", 8),
        '#if defined(__ELF__) && defined(__linux__)\n.section .note.GNU-stack,"",@progbits\n#endif',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
