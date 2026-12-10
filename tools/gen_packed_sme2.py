#!/usr/bin/env python3
"""Generate direct-load AArch64 SME2 (SVL=512-bit, 16 lanes/group) kernels for
Packed<16>, Packed<32>, Packed<48>, and Packed<64> (#501, #639).

AArch64 ABI:
  fn(input: *const u8, key: *const u32, flags: u32, out: *mut u8, groups: u64) -> u64
     x0                x1               w2          x3            x4
Returns SVL in 32-bit lanes (16 on Apple M4/M6; does work only when == 16 and groups > 0).
Zero 8 KiB stack buffer, zero pointer table, persistent key in ZA3.S and IV in ZA2.S,
contiguous predicated ld1w directly into ZA0.S pipelined inside rounds 0..3,
and all zero-word message adds omitted at generation time.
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
ZA_SELS = ["w12", "w13", "w14", "w15"]


def emit_load_row(row_idx, nbytes):
    sel = ZA_SELS[row_idx // 4]
    sl = row_idx % 4
    off = row_idx * nbytes
    if off == 0:
        return [f"    ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x0]"]
    return [
        f"    add x8, x0, #{off}",
        f"    ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x8]",
    ]


def emit_half_round(quads, sched, base, nwords, prefetch_rows=()):
    cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
    L = []
    e = lambda s: L.append(f"    {s}")
    for a, b, _, _, _, _ in cols:
        e(f"add z{a}.s, z{a}.s, z{b}.s")
    for a, _, _, _, mx, _ in cols:
        if mx < nwords:
            e(f"add z{a}.s, z{a}.s, z{16 + mx}.s")
    for a, _, _, d, _, _ in cols:
        e(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
    for _, _, c, d, _, _ in cols:
        e(f"add z{c}.s, z{c}.s, z{d}.s")
    for _, b, c, _, _, _ in cols:
        e(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
    if prefetch_rows:
        for r_idx, nb in prefetch_rows[:len(prefetch_rows) // 2]:
            L.extend(emit_load_row(r_idx, nb))
    for a, b, _, _, _, _ in cols:
        e(f"add z{a}.s, z{a}.s, z{b}.s")
    for a, _, _, _, _, my in cols:
        if my < nwords:
            e(f"add z{a}.s, z{a}.s, z{16 + my}.s")
    for a, _, _, d, _, _ in cols:
        e(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
    for _, _, c, d, _, _ in cols:
        e(f"add z{c}.s, z{c}.s, z{d}.s")
    for _, b, c, _, _, _ in cols:
        e(f"xar z{b}.s, z{b}.s, z{c}.s, #7")
    if prefetch_rows:
        for r_idx, nb in prefetch_rows[len(prefetch_rows) // 2:]:
            L.extend(emit_load_row(r_idx, nb))
    return L


def emit_kernel(name, nbytes, tweak=False):
    nwords = nbytes // 4
    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda s: L.append(f"    {s}")

    # Check SVL == 16 lanes (64 B) and groups > 0 before touching SME state.
    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x4, L_{name}_early")

    # Respect AAPCS64 TPIDR2_EL0 reserved bytes [10..15]: if nonzero, decline
    # with 0 without touching stack, TPIDR2_EL0, or ZA so the wrapper falls
    # back to NEON.
    e("mrs x16, tpidr2_el0")
    e(f"cbz x16, L_{name}_tpidr2_ok")
    e("ldrh w15, [x16, #10]")
    e("ldr w14, [x16, #12]")
    e("orr w15, w15, w14")
    e(f"cbz w15, L_{name}_tpidr2_ok")
    e("mov x8, #0")
    e(f"b L_{name}_early")
    L.append(f"L_{name}_tpidr2_ok:")

    e("sub sp, sp, #64")
    e("stp d8, d9, [sp, #0]")
    e("stp d10, d11, [sp, #16]")
    e("stp d12, d13, [sp, #32]")
    e("stp d14, d15, [sp, #48]")

    # AAPCS64 SME private-ZA lazy-saving protocol.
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
    if nbytes > 0:
        e(f"mov x8, #{nwords}")
        e("whilelo p1.s, xzr, x8")

    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")

    # Persistent IV in ZA2 rows 0..3.
    for i in range(4):
        e(f"mov w8, #{IV[i] & 0xffff}")
        e(f"movk w8, #{IV[i] >> 16}, lsl #16")
        e(f"dup z{16 + i}.s, w8")
    e("mov za2h.s[w12, 0:3], { z16.s - z19.s }")

    # Persistent key in ZA3 rows 0..7.
    for i in range(8):
        e(f"ldr w8, [x1, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("mov za3h.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za3h.s[w13, 0:3], { z20.s - z23.s }")

    if nbytes > 0:
        for r_idx in range(16):
            L.extend(emit_load_row(r_idx, nbytes))

    loop_lbl = f"L_{name}_loop"
    last_lbl = f"L_{name}_last"
    ff_lbl = f"L_{name}_ff"
    L.append(f"{loop_lbl}:")

    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    if tweak:
        e("ld1w { z14.s }, p0/z, [x5]")
        e("add x8, x5, #64")
        e("ld1w { z15.s }, p0/z, [x8]")
        e("uzp1 z12.s, z14.s, z15.s")
        e("uzp2 z13.s, z14.s, z15.s")
        e("add x5, x5, #128")
    else:
        e("mov z12.s, #0")
        e("mov z13.s, #0")
    e(f"mov z14.s, #{nbytes}")
    e("and w8, w2, #0xff")
    e("dup z15.s, w8")

    if nwords >= 1:
        e("mov { z16.s - z19.s }, za0v.s[w12, 0:3]")
    if nwords >= 5:
        e("mov { z20.s - z23.s }, za0v.s[w13, 0:3]")
    if nwords >= 9:
        e("mov { z24.s - z27.s }, za0v.s[w14, 0:3]")
    if nwords >= 13:
        e("mov { z28.s - z31.s }, za0v.s[w15, 0:3]")

    if nbytes > 0:
        e(f"add x0, x0, #{16 * nbytes}")
        e("cmp x4, #1")
        e(f"b.eq {last_lbl}")

        row_cursor = 0
        for r in range(7):
            sched = SCHEDULE[r]
            for quads, base in ((COLS, 0), (DIAGS, 8)):
                pf = []
                if row_cursor < 16:
                    pf = [(row_cursor, nbytes), (row_cursor + 1, nbytes)]
                    row_cursor += 2
                L.extend(emit_half_round(quads, sched, base, nwords, pf))
        e(f"b {ff_lbl}")

        L.append(f"{last_lbl}:")
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            L.extend(emit_half_round(quads, sched, base, nwords))

    L.append(f"{ff_lbl}:")
    for i in range(4):
        e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
    e(f"tbnz w2, #8, L_{name}_t16")
    for i in range(4, 8):
        e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")

    # Mirror z0..z7 into both halves of ZA1 (cols 0..7 and 8..15), pack
    # adjacent 32-byte lanes with `ext #32`, and emit 8 full-line 64-byte
    # unmasked `st1w p0` stores (eliminating 16 partial `st1w za1h, p2` stores).
    e("mov za1v.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za1v.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za1v.s[w14, 0:3], { z0.s - z3.s }")
    e("mov za1v.s[w15, 0:3], { z4.s - z7.s }")
    for q, sel in enumerate(ZA_SELS):
        e(f"mov {{ z0.s - z3.s }}, za1h.s[{sel}, 0:3]")
        e("ext z0.b, z0.b, z1.b, #32")
        e("ext z2.b, z2.b, z3.b, #32")
        off0 = 128 * q
        if off0 == 0:
            e("st1w { z0.s }, p0, [x3]")
        else:
            e(f"add x8, x3, #{off0}")
            e("st1w { z0.s }, p0, [x8]")
        e(f"add x8, x3, #{off0 + 64}")
        e("st1w { z2.s }, p0, [x8]")
    e("add x3, x3, #512")
    e(f"b L_{name}_next")

    # 16-byte truncated output (256 B/group): in-register transpose z0..z3
    # into 4 full-line 64-byte `st1w p0` stores (zero ZA tile traffic).
    L.append(f"L_{name}_t16:")
    e("zip1 z4.s, z0.s, z1.s")
    e("zip2 z5.s, z0.s, z1.s")
    e("zip1 z6.s, z2.s, z3.s")
    e("zip2 z7.s, z2.s, z3.s")
    e("zip1 z0.d, z4.d, z6.d")
    e("zip2 z1.d, z4.d, z6.d")
    e("zip1 z2.d, z5.d, z7.d")
    e("zip2 z3.d, z5.d, z7.d")
    e("st1w { z0.s }, p0, [x3]")
    e("add x8, x3, #64")
    e("st1w { z1.s }, p0, [x8]")
    e("add x8, x3, #128")
    e("st1w { z2.s }, p0, [x8]")
    e("add x8, x3, #192")
    e("st1w { z3.s }, p0, [x8]")
    e("add x3, x3, #256")

    L.append(f"L_{name}_next:")
    e("subs x4, x4, #1")
    e(f"b.ne {loop_lbl}")

    e("mov x0, #16")
    e("smstop za")
    e("smstop sm")
    e("ldp d8, d9, [sp, #0]")
    e("ldp d10, d11, [sp, #16]")
    e("ldp d12, d13, [sp, #32]")
    e("ldp d14, d15, [sp, #48]")
    e("add sp, sp, #64")
    e("ret")

    L.append(f"L_{name}_early:")
    e("mov x0, x8")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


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


def emit_tpidr2_and_za_save(L, name, decline_lbl, decline_val, save_x19_off=None, save_d8_off=0, frame=64):
    e = lambda s: L.append(f"    {s}")
    e("mrs x16, tpidr2_el0")
    e(f"cbz x16, L_{name}_tpidr2_ok")
    e("ldrh w15, [x16, #10]")
    e("ldr w14, [x16, #12]")
    e("orr w15, w15, w14")
    e(f"cbz w15, L_{name}_tpidr2_ok")
    if decline_val is not None:
        e(f"mov x8, #{decline_val}")
    e(f"b {decline_lbl}")
    L.append(f"L_{name}_tpidr2_ok:")

    e(f"sub sp, sp, #{frame}")
    for n in range(8, 16, 2):
        e(f"stp d{n}, d{n + 1}, [sp, #{save_d8_off + 8 * (n - 8)}]")
    if save_x19_off is not None:
        for n in range(19, 31, 2):
            e(f"stp x{n}, x{n + 1}, [sp, #{save_x19_off + 8 * (n - 19)}]")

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


def emit_scalar_col_hoist(L, col, key_reg, d_init_insns, mx_insn=None, my_insn=None, dst_off=None, dst_z_base=None):
    """Run Round-0 quarter-round for `col` in scalar w8..w11 (a=w8, b=w9, d=w10, c=w11).
    Optionally stores to `[sp, #dst_off + 4*{col, col+4, col+8, col+12}]` and/or
    broadcasts into `z{dst_z_base + col}`, `z{dst_z_base + col + 4}`, etc."""
    e = lambda s: L.append(f"    {s}")
    e(f"ldr w8, [{key_reg}, #{4 * col}]")
    e(f"ldr w9, [{key_reg}, #{4 * (col + 4)}]")
    e("add w8, w8, w9")
    if mx_insn:
        e(mx_insn)
        e("add w8, w8, w11")
    for ins in d_init_insns:
        e(ins)
    e("eor w10, w10, w8")
    e("ror w10, w10, #16")
    e(f"mov w11, #{IV[col] & 0xffff}")
    e(f"movk w11, #{IV[col] >> 16}, lsl #16")
    e("add w11, w11, w10")
    e("eor w9, w9, w11")
    e("ror w9, w9, #12")
    e("add w8, w8, w9")
    if my_insn:
        e(my_insn)
        e("add w8, w8, w7")
    e("eor w10, w10, w8")
    e("ror w10, w10, #8")
    e("add w11, w11, w10")
    e("eor w9, w9, w11")
    e("ror w9, w9, #7")
    if dst_off is not None:
        e(f"str w8, [sp, #{dst_off + 4 * col}]")
        e(f"str w9, [sp, #{dst_off + 4 * (col + 4)}]")
        e(f"str w11, [sp, #{dst_off + 4 * (col + 8)}]")
        e(f"str w10, [sp, #{dst_off + 4 * (col + 12)}]")
    if dst_z_base is not None:
        e(f"dup z{dst_z_base + col}.s, w8")
        e(f"dup z{dst_z_base + col + 4}.s, w9")
        e(f"dup z{dst_z_base + col + 8}.s, w11")
        e(f"dup z{dst_z_base + col + 12}.s, w10")


def emit_sme2_tweak_chain16(name, addr8=False):
    """Pure 16-lane SME2 fused multi-step chain kernel:
    - addr8=False: 16 B counter-tweak chain (t increments +1/step, blen=16, R0 Cols 2&3 hoisted).
    - addr8=True:  24 B t=0 chain (x_16 || addr_8, addr increments +1/step, blen=24, R0 Col 3 hoisted)."""
    nwords = 6 if addr8 else 4
    L = [f".globl _{name}", f".globl {name}", ".p2align 4", f"_{name}:", f"{name}:"]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x1, L_{name}_early")
    e("lsr x9, x3, #32")
    e(f"cbz x9, L_{name}_early")

    emit_tpidr2_and_za_save(L, name, f"L_{name}_early", 0, save_x19_off=None, save_d8_off=0, frame=64)

    e("smstart sm")
    e("smstart za")
    e("ptrue p0.s")
    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")

    if not addr8:
        for zi, off in ((0, 0), (1, 4), (4, 16), (5, 20)):
            e(f"ldr w8, [x2, #{off}]")
            e(f"dup z{zi}.s, w8")
        for i in (0, 1):
            e(f"mov w8, #{IV[i] & 0xffff}")
            e(f"movk w8, #{IV[i] >> 16}, lsl #16")
            e(f"dup z{8 + i}.s, w8")
        e("mov z12.s, #0")
        e("mov z13.s, #0")
        emit_scalar_col_hoist(L, 2, "x2", ["mov w10, #16"], dst_z_base=0)
    else:
        for zi, off in ((0, 0), (1, 4), (2, 8), (4, 16), (5, 20), (6, 24)):
            e(f"ldr w8, [x2, #{off}]")
            e(f"dup z{zi}.s, w8")
        for i in (0, 1, 2):
            e(f"mov w8, #{IV[i] & 0xffff}")
            e(f"movk w8, #{IV[i] >> 16}, lsl #16")
            e(f"dup z{8 + i}.s, w8")
        e("mov z12.s, #0")
        e("mov z13.s, #0")
        e("mov z14.s, #24")
    emit_scalar_col_hoist(L, 3, "x2", ["and w10, w3, #0xff"], dst_z_base=0)
    e("mov za3h.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za3h.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za2h.s[w12, 0:3], { z8.s - z11.s }")
    e("mov za2h.s[w13, 0:3], { z12.s - z15.s }")

    e("mov z22.s, #1")
    e("mov z23.s, #0")
    e("lsr x6, x3, #32")  # steps_total

    grp_lbl = f"L_{name}_grp"
    step_lbl = f"L_{name}_step"
    L.append(f"{grp_lbl}:")

    e("ld1w { z0.s }, p0/z, [x0]")
    e("add x8, x0, #64")
    e("ld1w { z1.s }, p0/z, [x8]")
    e("add x8, x0, #128")
    e("ld1w { z2.s }, p0/z, [x8]")
    e("add x8, x0, #192")
    e("ld1w { z3.s }, p0/z, [x8]")
    e("add x0, x0, #256")
    e("uzp1 z4.s, z0.s, z1.s")
    e("uzp2 z5.s, z0.s, z1.s")
    e("uzp1 z6.s, z2.s, z3.s")
    e("uzp2 z7.s, z2.s, z3.s")
    e("uzp1 z16.s, z4.s, z6.s")
    e("uzp2 z18.s, z4.s, z6.s")
    e("uzp1 z17.s, z5.s, z7.s")
    e("uzp2 z19.s, z5.s, z7.s")

    e("ld1w { z0.s }, p0/z, [x5]")
    e("add x8, x5, #64")
    e("ld1w { z1.s }, p0/z, [x8]")
    e("add x5, x5, #128")
    e("uzp1 z20.s, z0.s, z1.s")
    e("uzp2 z21.s, z0.s, z1.s")

    e("mov w7, w6")
    L.append(f"{step_lbl}:")
    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    e("mov { z12.s - z15.s }, za2h.s[w13, 0:3]")
    if not addr8:
        e("mov z12.d, z20.d")
        e("mov z13.d, z21.d")
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            active = (quads[:3] if addr8 else quads[:2]) if (r == 0 and base == 0) else quads
            cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(active, range(0, 2 * len(active), 2))]
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, mx, _ in cols:
                if mx < nwords:
                    e(f"add z{a}.s, z{a}.s, z{16 + mx}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, _, my in cols:
                if my < nwords:
                    e(f"add z{a}.s, z{a}.s, z{16 + my}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #7")
    for i in range(4):
        e(f"eor z{16 + i}.d, z{i}.d, z{8 + i}.d")
    e("add z20.s, z20.s, z22.s")
    e("cmpeq p2.s, p0/z, z20.s, z23.s")
    e("add z21.s, p2/m, z21.s, z22.s")
    e("subs w7, w7, #1")
    e(f"b.ne {step_lbl}")

    e("zip1 z4.s, z16.s, z17.s")
    e("zip2 z5.s, z16.s, z17.s")
    e("zip1 z6.s, z18.s, z19.s")
    e("zip2 z7.s, z18.s, z19.s")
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
    e("add x4, x4, #256")

    e("subs x1, x1, #1")
    e(f"b.ne {grp_lbl}")

    e("mov x0, #16")
    e("smstop za")
    e("smstop sm")
    e("ldp d8, d9, [sp, #0]")
    e("ldp d10, d11, [sp, #16]")
    e("ldp d12, d13, [sp, #32]")
    e("ldp d14, d15, [sp, #48]")
    e("add sp, sp, #64")
    e("ret")

    L.append(f"L_{name}_early:")
    e("mov x0, x8")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def emit_sme2_tweak_chain16_strided(name):
    """Pure 16-lane SME2 fused multi-step 16-byte counter-tweak chain with arithmetic-strided
    initial counters (`start_ctr + lane * stride`, constant `t_hi`, zero counter array, zero carry!).
    ABI: fn(inputs: *const u8, groups: u64, key: *const u32, flags_steps_stride: u64, out: *mut u8, start_ctr: u64) -> u64
    flags_steps_stride = flags_u8 | (steps_u24 << 8) | (stride_u32 << 32)."""
    L = [f".globl _{name}", f".globl {name}", ".p2align 4", f"_{name}:", f"{name}:"]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x1, L_{name}_early")
    e("lsr w9, w3, #8")
    e(f"cbz w9, L_{name}_early")

    emit_tpidr2_and_za_save(L, name, f"L_{name}_early", 0, save_x19_off=None, save_d8_off=0, frame=64)

    e("smstart sm")
    e("smstart za")
    e("ptrue p0.s")
    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")

    # Hoisted S0[0..15]: Col 0 & Col 1 initial (incl. constant t_hi in z13!), Cols 2 & 3 finished!
    for zi, off in ((0, 0), (1, 4), (4, 16), (5, 20)):
        e(f"ldr w8, [x2, #{off}]")
        e(f"dup z{zi}.s, w8")
    for i in (0, 1):
        e(f"mov w8, #{IV[i] & 0xffff}")
        e(f"movk w8, #{IV[i] >> 16}, lsl #16")
        e(f"dup z{8 + i}.s, w8")
    e("mov z12.s, #0")
    e("lsr x8, x5, #32")
    e("dup z13.s, w8")
    emit_scalar_col_hoist(L, 2, "x2", ["mov w10, #16"], dst_z_base=0)
    emit_scalar_col_hoist(L, 3, "x2", ["and w10, w3, #0xff"], dst_z_base=0)
    e("mov za3h.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za3h.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za2h.s[w12, 0:3], { z8.s - z11.s }")
    e("mov za2h.s[w13, 0:3], { z12.s - z15.s }")

    e("lsr x10, x3, #32")         # stride_u32 in w10
    e("index z24.s, w5, w10")     # group base t_lo = start_lo + i * stride
    e("lsl w11, w10, #4")         # 16 * stride
    e("dup z25.s, w11")
    e("mov z22.s, #1")
    e("lsr w6, w3, #8")           # steps_u24

    grp_lbl = f"L_{name}_grp"
    step_lbl = f"L_{name}_step"
    L.append(f"{grp_lbl}:")

    e("ld1w { z0.s }, p0/z, [x0]")
    e("add x8, x0, #64")
    e("ld1w { z1.s }, p0/z, [x8]")
    e("add x8, x0, #128")
    e("ld1w { z2.s }, p0/z, [x8]")
    e("add x8, x0, #192")
    e("ld1w { z3.s }, p0/z, [x8]")
    e("add x0, x0, #256")
    e("uzp1 z4.s, z0.s, z1.s")
    e("uzp2 z5.s, z0.s, z1.s")
    e("uzp1 z6.s, z2.s, z3.s")
    e("uzp2 z7.s, z2.s, z3.s")
    e("uzp1 z16.s, z4.s, z6.s")
    e("uzp2 z18.s, z4.s, z6.s")
    e("uzp1 z17.s, z5.s, z7.s")
    e("uzp2 z19.s, z5.s, z7.s")

    e("mov z20.d, z24.d")
    e("add z24.s, z24.s, z25.s")
    e("mov w7, w6")

    L.append(f"{step_lbl}:")
    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    e("mov { z12.s - z15.s }, za2h.s[w13, 0:3]")
    e("mov z12.d, z20.d")
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            active = quads[:2] if (r == 0 and base == 0) else quads
            cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(active, range(0, 2 * len(active), 2))]
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, mx, _ in cols:
                if mx < 4:
                    e(f"add z{a}.s, z{a}.s, z{16 + mx}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, _, my in cols:
                if my < 4:
                    e(f"add z{a}.s, z{a}.s, z{16 + my}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #7")
    for i in range(4):
        e(f"eor z{16 + i}.d, z{i}.d, z{8 + i}.d")
    e("add z20.s, z20.s, z22.s")
    e("subs w7, w7, #1")
    e(f"b.ne {step_lbl}")

    e("zip1 z4.s, z16.s, z17.s")
    e("zip2 z5.s, z16.s, z17.s")
    e("zip1 z6.s, z18.s, z19.s")
    e("zip2 z7.s, z18.s, z19.s")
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
    e("add x4, x4, #256")

    e("subs x1, x1, #1")
    e(f"b.ne {grp_lbl}")

    e("mov x0, #16")
    e("smstop za")
    e("smstop sm")
    e("ldp d8, d9, [sp, #0]")
    e("ldp d10, d11, [sp, #16]")
    e("ldp d12, d13, [sp, #32]")
    e("ldp d14, d15, [sp, #48]")
    e("add sp, sp, #64")
    e("ret")

    L.append(f"L_{name}_early:")
    e("mov x0, x8")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def emit_sme2_tweak_range16(name):
    """Pure 16-lane SME2 constant-16B-input sequential counter-range kernel (Round-0 Cols 1, 2, AND 3
    all hoisted, input16[0..3] live in z16..z19, zero loads inside all 7 rounds, zero tile copy).
    ABI: fn(input16: *const u32, start_ctr: u64, groups: u64, key: *const u32, flags: u32, out: *mut u8) -> u64
    Bit 8 of flags selects 16-byte truncated output (256 B/group vs 512 B/group)."""
    L = [f".globl _{name}", f".globl {name}", ".p2align 4", f"_{name}:", f"{name}:"]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x2, L_{name}_early")

    emit_tpidr2_and_za_save(L, name, f"L_{name}_early", 0, save_x19_off=None, save_d8_off=0, frame=64)

    e("smstart sm")
    e("smstart za")
    e("ptrue p0.s")
    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")

    # Build hoisted S0[0..15] (Col 0 initial, Cols 1, 2, 3 finished!) directly in z0..z15 -> ZA3/ZA2.
    e("ldr w8, [x3, #0]")
    e("dup z0.s, w8")
    e("ldr w8, [x3, #16]")
    e("dup z4.s, w8")
    e(f"mov w8, #{IV[0] & 0xffff}")
    e(f"movk w8, #{IV[0] >> 16}, lsl #16")
    e("dup z8.s, w8")
    e("mov z12.s, #0")
    emit_scalar_col_hoist(L, 1, "x3", ["lsr x10, x1, #32"], mx_insn="ldr w11, [x0, #8]", my_insn="ldr w7, [x0, #12]", dst_z_base=0)
    emit_scalar_col_hoist(L, 2, "x3", ["mov w10, #16"], dst_z_base=0)
    emit_scalar_col_hoist(L, 3, "x3", ["and w10, w4, #0xff"], dst_z_base=0)
    e("mov za3h.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za3h.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za2h.s[w12, 0:3], { z8.s - z11.s }")
    e("mov za2h.s[w13, 0:3], { z12.s - z15.s }")

    for i in range(4):
        e(f"ldr w8, [x0, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("index z20.s, w1, #1")
    e("mov z21.s, #16")

    loop_lbl = f"L_{name}_loop"
    L.append(f"{loop_lbl}:")
    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    e("mov { z12.s - z15.s }, za2h.s[w13, 0:3]")
    e("mov z12.d, z20.d")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            active = quads[:1] if (r == 0 and base == 0) else quads
            cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(active, range(0, 2 * len(active), 2))]
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, mx, _ in cols:
                if mx < 4:
                    e(f"add z{a}.s, z{a}.s, z{16 + mx}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, _, my in cols:
                if my < 4:
                    e(f"add z{a}.s, z{a}.s, z{16 + my}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #7")

    for i in range(4):
        e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
    e(f"tbnz w4, #8, L_{name}_t16")
    for i in range(4, 8):
        e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")

    e("mov za1v.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za1v.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za1v.s[w14, 0:3], { z0.s - z3.s }")
    e("mov za1v.s[w15, 0:3], { z4.s - z7.s }")
    for q, sel in enumerate(ZA_SELS):
        e(f"mov {{ z0.s - z3.s }}, za1h.s[{sel}, 0:3]")
        e("ext z0.b, z0.b, z1.b, #32")
        e("ext z2.b, z2.b, z3.b, #32")
        off0 = 128 * q
        if off0 == 0:
            e("st1w { z0.s }, p0, [x5]")
        else:
            e(f"add x8, x5, #{off0}")
            e("st1w { z0.s }, p0, [x8]")
        e(f"add x8, x5, #{off0 + 64}")
        e("st1w { z2.s }, p0, [x8]")
    e("add x5, x5, #512")
    e(f"b L_{name}_next")

    L.append(f"L_{name}_t16:")
    e("zip1 z4.s, z0.s, z1.s")
    e("zip2 z5.s, z0.s, z1.s")
    e("zip1 z6.s, z2.s, z3.s")
    e("zip2 z7.s, z2.s, z3.s")
    e("zip1 z0.d, z4.d, z6.d")
    e("zip2 z1.d, z4.d, z6.d")
    e("zip1 z2.d, z5.d, z7.d")
    e("zip2 z3.d, z5.d, z7.d")
    e("st1w { z0.s }, p0, [x5]")
    e("add x8, x5, #64")
    e("st1w { z1.s }, p0, [x8]")
    e("add x8, x5, #128")
    e("st1w { z2.s }, p0, [x8]")
    e("add x8, x5, #192")
    e("st1w { z3.s }, p0, [x8]")
    e("add x5, x5, #256")

    L.append(f"L_{name}_next:")
    e("add z20.s, z20.s, z21.s")
    e("subs x2, x2, #1")
    e(f"b.ne {loop_lbl}")

    e("mov x0, #16")
    e("smstop za")
    e("smstop sm")
    e("ldp d8, d9, [sp, #0]")
    e("ldp d10, d11, [sp, #16]")
    e("ldp d12, d13, [sp, #32]")
    e("ldp d14, d15, [sp, #48]")
    e("add sp, sp, #64")
    e("ret")

    L.append(f"L_{name}_early:")
    e("mov x0, x8")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def emit_sme2_xof0(name, range0=False):
    """Pure 16-lane SME2 sequential 0-byte kernel (64-byte XOF blocks when range0=False, or
    32-byte/16-byte folded outputs when range0=True; zero scalar lanes -> zero Apple M6
    coprocessor memory-ordering drains, Round-0 Cols 1, 2, AND 3 all hoisted, zero msg adds).
    ABI: fn(start_ctr: u64, groups: u64, key: *const u32, flags: u32, out: *mut u8) -> u64"""
    L = [f".globl _{name}", f".globl {name}", ".p2align 4", f"_{name}:", f"{name}:"]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x1, L_{name}_early")

    emit_tpidr2_and_za_save(L, name, f"L_{name}_early", 0, save_x19_off=None, save_d8_off=0, frame=64)

    e("smstart sm")
    e("smstart za")
    e("ptrue p0.s")
    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")

    # Build hoisted S0[0..15] directly in z0..z15 (Col 0 initial, Cols 1, 2, 3 finished!).
    e("ldr w8, [x2, #0]")
    e("dup z0.s, w8")
    e("ldr w8, [x2, #16]")
    e("dup z4.s, w8")
    e(f"mov w8, #{IV[0] & 0xffff}")
    e(f"movk w8, #{IV[0] >> 16}, lsl #16")
    e("dup z8.s, w8")
    e("mov z12.s, #0")
    emit_scalar_col_hoist(L, 1, "x2", ["lsr x10, x0, #32"], dst_z_base=0)
    emit_scalar_col_hoist(L, 2, "x2", ["mov w10, #0"], dst_z_base=0)
    emit_scalar_col_hoist(L, 3, "x2", ["and w10, w3, #0xff"], dst_z_base=0)

    e("mov za3h.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za3h.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za2h.s[w12, 0:3], { z8.s - z11.s }")
    e("mov za2h.s[w13, 0:3], { z12.s - z15.s }")

    e("index z16.s, w0, #1")
    e("mov z17.s, #16")

    loop_lbl = f"L_{name}_loop"
    L.append(f"{loop_lbl}:")
    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    e("mov { z12.s - z15.s }, za2h.s[w13, 0:3]")
    e("mov z12.d, z16.d")

    # Round 0: ONLY Col 0 (8 insns, zero msg adds) + Diags; Rounds 1..6: zero msg adds!
    for r in range(7):
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            active = quads[:1] if (r == 0 and base == 0) else quads
            for a, b, _, _ in active:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, d in active:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d in active:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _ in active:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _ in active:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, d in active:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d in active:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _ in active:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #7")

    if not range0:
        for i in range(8):
            e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
        for i in range(8):
            e(f"ldr w8, [x2, #{4 * i}]")
            e("dup z18.s, w8")
            e(f"eor z{8 + i}.d, z{8 + i}.d, z18.d")
        e("mov za1v.s[w12, 0:3], { z0.s - z3.s }")
        e("mov za1v.s[w13, 0:3], { z4.s - z7.s }")
        e("mov za1v.s[w14, 0:3], { z8.s - z11.s }")
        e("mov za1v.s[w15, 0:3], { z12.s - z15.s }")
        for q, sel in enumerate(ZA_SELS):
            e(f"mov {{ z0.s - z3.s }}, za1h.s[{sel}, 0:3]")
            for lane in range(4):
                off = 256 * q + 64 * lane
                if off == 0:
                    e(f"st1w {{ z{lane}.s }}, p0, [x4]")
                else:
                    e(f"add x8, x4, #{off}")
                    e(f"st1w {{ z{lane}.s }}, p0, [x8]")
        e("add x4, x4, #1024")
    else:
        for i in range(4):
            e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
        e(f"tbnz w3, #8, L_{name}_t16")
        for i in range(4, 8):
            e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
        e("mov za1v.s[w12, 0:3], { z0.s - z3.s }")
        e("mov za1v.s[w13, 0:3], { z4.s - z7.s }")
        e("mov za1v.s[w14, 0:3], { z0.s - z3.s }")
        e("mov za1v.s[w15, 0:3], { z4.s - z7.s }")
        for q, sel in enumerate(ZA_SELS):
            e(f"mov {{ z0.s - z3.s }}, za1h.s[{sel}, 0:3]")
            e("ext z0.b, z0.b, z1.b, #32")
            e("ext z2.b, z2.b, z3.b, #32")
            off0 = 128 * q
            if off0 == 0:
                e("st1w { z0.s }, p0, [x4]")
            else:
                e(f"add x8, x4, #{off0}")
                e("st1w { z0.s }, p0, [x8]")
            e(f"add x8, x4, #{off0 + 64}")
            e("st1w { z2.s }, p0, [x8]")
        e("add x4, x4, #512")
        e(f"b L_{name}_next")

        L.append(f"L_{name}_t16:")
        e("zip1 z4.s, z0.s, z1.s")
        e("zip2 z5.s, z0.s, z1.s")
        e("zip1 z6.s, z2.s, z3.s")
        e("zip2 z7.s, z2.s, z3.s")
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
        e("add x4, x4, #256")
        L.append(f"L_{name}_next:")
    e("add z16.s, z16.s, z17.s")
    e("subs x1, x1, #1")
    e(f"b.ne {loop_lbl}")

    e("mov x0, #16")
    e("smstop za")
    e("smstop sm")
    e("ldp d8, d9, [sp, #0]")
    e("ldp d10, d11, [sp, #16]")
    e("ldp d12, d13, [sp, #32]")
    e("ldp d14, d15, [sp, #48]")
    e("add sp, sp, #64")
    e("ret")

    L.append(f"L_{name}_early:")
    e("mov x0, x8")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def emit_sme2_tweak_find32(name):
    """Pure 16-lane SME2 early-exit search for constant 32 B input over sequential 64-bit counters
    (Round-0 Cols 1, 2, AND 3 all hoisted, zero scalar lanes, zero memory loads/stores inside loop!).
    ABI: fn(input32: *const u32, start_ctr: u64, key: *const u32, flags: u32, masks_01: u64, groups: u64) -> u64
    Returns u64::MAX if declined, 0 if groups==0, else (groups_done << 16) | hit_mask_16."""
    F_W0 = 0    # 64 B: 16 SME2 diff words on cold hit path
    F_D8 = 64   # 64 B: d8..d15
    FRAME = 128

    L = [f".globl _{name}", f".globl {name}", ".p2align 4", f"_{name}:", f"{name}:"]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_decline")
    e(f"cbz x5, L_{name}_zero")

    emit_tpidr2_and_za_save(L, name, f"L_{name}_decline", None, save_x19_off=None, save_d8_off=F_D8, frame=FRAME)

    e("smstart sm")
    e("smstart za")
    e("ptrue p0.s")
    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")

    # Hoisted S0[0..15] (Cols 1, 2, 3 finished!) directly in z0..z15 -> ZA3/ZA2.
    e("ldr w8, [x2, #0]")
    e("dup z0.s, w8")
    e("ldr w8, [x2, #16]")
    e("dup z4.s, w8")
    e(f"mov w8, #{IV[0] & 0xffff}")
    e(f"movk w8, #{IV[0] >> 16}, lsl #16")
    e("dup z8.s, w8")
    e("mov z12.s, #0")
    emit_scalar_col_hoist(L, 1, "x2", ["lsr x10, x1, #32"], mx_insn="ldr w11, [x0, #8]", my_insn="ldr w7, [x0, #12]", dst_z_base=0)
    emit_scalar_col_hoist(L, 2, "x2", ["mov w10, #32"], mx_insn="ldr w11, [x0, #16]", my_insn="ldr w7, [x0, #20]", dst_z_base=0)
    emit_scalar_col_hoist(L, 3, "x2", ["and w10, w3, #0xff"], mx_insn="ldr w11, [x0, #24]", my_insn="ldr w7, [x0, #28]", dst_z_base=0)
    e("mov za3h.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za3h.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za2h.s[w12, 0:3], { z8.s - z11.s }")
    e("mov za2h.s[w13, 0:3], { z12.s - z15.s }")

    for i in range(8):
        e(f"ldr w8, [x0, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("index z24.s, w1, #1")  # t_lo
    e("mov z25.s, #16")
    e("dup z26.s, w4")        # mask0
    e("lsr x8, x4, #32")
    e("dup z27.s, w8")        # mask1
    e("mov z28.s, #0")
    e("mov x6, #0")           # grp_done

    loop_lbl = f"L_{name}_loop"
    L.append(f"{loop_lbl}:")
    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    e("mov { z12.s - z15.s }, za2h.s[w13, 0:3]")
    e("mov z12.d, z24.d")
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            active = quads[:1] if (r == 0 and base == 0) else quads
            cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(active, range(0, 2 * len(active), 2))]
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, mx, _ in cols:
                if mx < 8:
                    e(f"add z{a}.s, z{a}.s, z{16 + mx}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, _, my in cols:
                if my < 8:
                    e(f"add z{a}.s, z{a}.s, z{16 + my}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #7")

    e("eor z0.d, z0.d, z8.d")
    e("eor z1.d, z1.d, z9.d")
    e("and z0.d, z0.d, z26.d")
    e("and z1.d, z1.d, z27.d")
    e("orr z0.d, z0.d, z1.d")
    e("cmpeq p1.s, p0/z, z0.s, z28.s")
    e(f"b.ne L_{name}_hit")

    e("add z24.s, z24.s, z25.s")
    e("add x6, x6, #1")
    e("cmp x6, x5")
    e(f"b.lo {loop_lbl}")

    e("smstop za")
    e("smstop sm")
    e("lsl x0, x6, #16")
    e(f"b L_{name}_restore")

    L.append(f"L_{name}_hit:")
    e("mov za1h.s[w12, 0], p0/m, z0.s")
    e(f"add x8, sp, #{F_W0}")
    e("st1w { za1h.s[w12, 0] }, p0, [x8]")
    e("smstop za")
    e("smstop sm")
    e("mov x10, #0")
    for lane in range(16):
        e(f"ldr w8, [sp, #{F_W0 + 4 * lane}]")
        e("sub w9, wzr, w8")
        e("orr w8, w8, w9")
        e("lsr w8, w8, #31")
        e("eor w8, w8, #1")
        if lane == 0:
            e("orr x10, x10, x8")
        else:
            e(f"orr x10, x10, x8, lsl #{lane}")
    e("orr x0, x10, x6, lsl #16")

    L.append(f"L_{name}_restore:")
    for n in range(8, 16, 2):
        e(f"ldp d{n}, d{n + 1}, [sp, #{F_D8 + 8 * (n - 8)}]")
    e(f"add sp, sp, #{FRAME}")
    e("ret")

    L.append(f"L_{name}_zero:")
    e("mov x0, #0")
    e("ret")
    L.append(f"L_{name}_decline:")
    e("mov x0, #-1")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def emit_sme2_tweak_seq32(name):
    """Pure 16-lane SME2 sequential-counter 32-byte message kernel (zero counter array,
    constant t_hi, bit 8 of flags -> trunc16, 64-byte d8..d15-only frame).
    ABI: fn(inputs: *const u8, start_ctr: u64, groups: u64, key: *const u32, flags: u32, out: *mut u8) -> u64"""
    L = [f".globl _{name}", f".globl {name}", ".p2align 4", f"_{name}:", f"{name}:"]
    e = lambda s: L.append(f"    {s}")

    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x2, L_{name}_early")

    emit_tpidr2_and_za_save(L, name, f"L_{name}_early", 0, frame=64)

    e("smstart sm")
    e("smstart za")
    e("ptrue p0.s")
    e("mov x8, #8")
    e("whilelo p1.s, xzr, x8")
    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")

    for i in range(8):
        e(f"ldr w8, [x3, #{4 * i}]")
        e(f"dup z{i}.s, w8")
    for i in range(4):
        e(f"mov w8, #{IV[i] & 0xffff}")
        e(f"movk w8, #{IV[i] >> 16}, lsl #16")
        e(f"dup z{8 + i}.s, w8")
    e("mov z12.s, #0")
    e("lsr x8, x1, #32")
    e("dup z13.s, w8")
    e("mov z14.s, #32")
    e("and w8, w4, #0xff")
    e("dup z15.s, w8")
    e("mov za3h.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za3h.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za2h.s[w12, 0:3], { z8.s - z11.s }")
    e("mov za2h.s[w13, 0:3], { z12.s - z15.s }")

    e("index z24.s, w1, #1")
    e("mov z25.s, #16")

    loop_lbl = f"L_{name}_loop"
    L.append(f"{loop_lbl}:")
    for r_idx in range(16):
        L.extend(emit_load_row(r_idx, 32))
    e("add x0, x0, #512")

    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    e("mov { z12.s - z15.s }, za2h.s[w13, 0:3]")
    e("mov z12.d, z24.d")
    e("mov { z16.s - z19.s }, za0v.s[w12, 0:3]")
    e("mov { z20.s - z23.s }, za0v.s[w13, 0:3]")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, mx, _ in cols:
                if mx < 8:
                    e(f"add z{a}.s, z{a}.s, z{16 + mx}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _, _, _ in cols:
                e(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, _, my in cols:
                if my < 8:
                    e(f"add z{a}.s, z{a}.s, z{16 + my}.s")
            for a, _, _, d, _, _ in cols:
                e(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d, _, _ in cols:
                e(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                e(f"xar z{b}.s, z{b}.s, z{c}.s, #7")

    for i in range(4):
        e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
    e(f"tbnz w4, #8, L_{name}_t16")
    for i in range(4, 8):
        e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")

    e("mov za1v.s[w12, 0:3], { z0.s - z3.s }")
    e("mov za1v.s[w13, 0:3], { z4.s - z7.s }")
    e("mov za1v.s[w14, 0:3], { z0.s - z3.s }")
    e("mov za1v.s[w15, 0:3], { z4.s - z7.s }")
    for q, sel in enumerate(ZA_SELS):
        e(f"mov {{ z0.s - z3.s }}, za1h.s[{sel}, 0:3]")
        e("ext z0.b, z0.b, z1.b, #32")
        e("ext z2.b, z2.b, z3.b, #32")
        off0 = 128 * q
        if off0 == 0:
            e("st1w { z0.s }, p0, [x5]")
        else:
            e(f"add x8, x5, #{off0}")
            e("st1w { z0.s }, p0, [x8]")
        e(f"add x8, x5, #{off0 + 64}")
        e("st1w { z2.s }, p0, [x8]")
    e("add x5, x5, #512")
    e(f"b L_{name}_next")

    L.append(f"L_{name}_t16:")
    e("zip1 z4.s, z0.s, z1.s")
    e("zip2 z5.s, z0.s, z1.s")
    e("zip1 z6.s, z2.s, z3.s")
    e("zip2 z7.s, z2.s, z3.s")
    e("zip1 z0.d, z4.d, z6.d")
    e("zip2 z1.d, z4.d, z6.d")
    e("zip1 z2.d, z5.d, z7.d")
    e("zip2 z3.d, z5.d, z7.d")
    e("st1w { z0.s }, p0, [x5]")
    e("add x8, x5, #64")
    e("st1w { z1.s }, p0, [x8]")
    e("add x8, x5, #128")
    e("st1w { z2.s }, p0, [x8]")
    e("add x8, x5, #192")
    e("st1w { z3.s }, p0, [x8]")
    e("add x5, x5, #256")

    L.append(f"L_{name}_next:")
    e("add z24.s, z24.s, z25.s")
    e("subs x2, x2, #1")
    e(f"b.ne {loop_lbl}")

    e("mov x0, #16")
    e("smstop za")
    e("smstop sm")
    e("ldp d8, d9, [sp, #0]")
    e("ldp d10, d11, [sp, #16]")
    e("ldp d12, d13, [sp, #32]")
    e("ldp d14, d15, [sp, #48]")
    e("add sp, sp, #64")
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
        "// Generated by tools/gen_packed_sme2.py; direct-load SME2 Packed<16/32/48/64>, PackedTweak<16/32/64>, xof0, and tweak_{chain16,chain16_strided,range16,seq32,find32} contracts in its header.",
        ".arch armv9-a+sme2\n.text",
    ]
    for n in (8, 16, 24, 32, 40, 48, 64):
        parts.append(emit_kernel(f"blake3_servil_sme2_packed{n}", n))
    for n in (16, 32, 64):
        parts.append(emit_kernel(f"blake3_servil_sme2_packed_tweak{n}", n, tweak=True))
    parts.append(emit_sme2_tweak_chain16("blake3_servil_sme2_tweak_chain16"))
    parts.append(emit_sme2_tweak_chain16("blake3_servil_sme2_chain24_addr8", addr8=True))
    parts.append(emit_sme2_tweak_chain16_strided("blake3_servil_sme2_tweak_chain16_strided"))
    parts.append(emit_sme2_xof0("blake3_servil_sme2_xof0"))
    parts.append(emit_sme2_xof0("blake3_servil_sme2_tweak_range0", range0=True))
    parts.append(emit_sme2_tweak_range16("blake3_servil_sme2_tweak_range16"))
    parts.append(emit_sme2_tweak_seq32("blake3_servil_sme2_tweak_seq32"))
    parts.append(emit_sme2_tweak_find32("blake3_servil_sme2_tweak_find32"))
    parts.append('#if defined(__ELF__) && defined(__linux__)\n.section .note.GNU-stack,"",@progbits\n#endif')
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
