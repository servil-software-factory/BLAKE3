#!/usr/bin/env python3
"""Generate direct-load 16-lane AArch64 Apple/ARMv9 SME2 in-place Merkle
pair-folding kernels:
  - `blake3_servil_sme2_pairs16_trunc16` (16 B children -> 48 B input -> 16 B output)
  - `blake3_servil_sme2_pairs20_trunc20` (20 B children -> 56 B input -> 20 B output)

AArch64 ABI:
  fn(
      children: *const u8,  // x0: 16 * (2 * N) * groups bytes
      prefix: *const u32,   // x1: 3 x u32 (12-byte domain prefix)
      key: *const u32,      // x2: 8 x u32 key words
      start_and_flags: u64, // x3: (start_u as u32) | ((root_flags as u64) << 32)
      out: *mut u8,         // x4: 16 * N * groups bytes
      groups: u64,          // x5: number of 16-pair groups
  ) -> u64                  // 16 when work ran; != 16 if declined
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


def emit_load_row(row_idx, pair_bytes):
    sel = ZA_SELS[row_idx // 4]
    sl = row_idx % 4
    off = pair_bytes * row_idx
    if off == 0:
        return [f"    ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x0]"]
    return [
        f"    add x8, x0, #{off}",
        f"    ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x8]",
    ]


def emit_half_round(quads, sched, base, msg_words, pair_bytes, prefetch_rows=()):
    L = []
    e = lambda s: L.append(f"    {s}")
    cols = [(f"z{ai}", f"z{bi}", f"z{ci}", f"z{di}", sched[base + k], sched[base + k + 1])
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]

    for a, b, _, _, _, _ in cols:
        e(f"add {a}.s, {a}.s, {b}.s")
    for a, _, _, _, mx, _ in cols:
        if mx < msg_words:
            e(f"add {a}.s, {a}.s, z{16 + mx}.s")
    for a, _, _, d, _, _ in cols:
        e(f"xar {d}.s, {d}.s, {a}.s, #16")
    for _, _, c, d, _, _ in cols:
        e(f"add {c}.s, {c}.s, {d}.s")
    for _, b, c, _, _, _ in cols:
        e(f"xar {b}.s, {b}.s, {c}.s, #12")

    if prefetch_rows:
        L.extend(emit_load_row(prefetch_rows[0], pair_bytes))

    for a, b, _, _, _, _ in cols:
        e(f"add {a}.s, {a}.s, {b}.s")
    for a, _, _, _, _, my in cols:
        if my < msg_words:
            e(f"add {a}.s, {a}.s, z{16 + my}.s")
    for a, _, _, d, _, _ in cols:
        e(f"xar {d}.s, {d}.s, {a}.s, #8")
    for _, _, c, d, _, _ in cols:
        e(f"add {c}.s, {c}.s, {d}.s")
    for _, b, c, _, _, _ in cols:
        e(f"xar {b}.s, {b}.s, {c}.s, #7")

    if len(prefetch_rows) > 1:
        L.extend(emit_load_row(prefetch_rows[1], pair_bytes))

    return L


def emit_kernel(name, child_len):
    pair_bytes = 2 * child_len
    pair_words = pair_bytes // 4
    msg_bytes = 16 + pair_bytes
    msg_words = msg_bytes // 4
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

    # Respect AAPCS64 TPIDR2_EL0 reserved bytes [10..15]: decline cleanly if nonzero.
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
    e(f"mov x8, #{pair_words}")
    e("whilelo p1.s, xzr, x8")
    if child_len == 20:
        e("mov x8, #5")
        e("whilelo p2.s, xzr, x8")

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
        e(f"ldr w8, [x2, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("mov za3h.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za3h.s[w13, 0:3], { z20.s - z23.s }")

    # Persistent prefix[0..2] in z16..18 and u + [0..15] in z19!
    # Keep step constant 16 in z31 (free for both child_len=16 and child_len=20,
    # since child_len=20 loads child words 8..9 into z28..29 via z28..31 BEFORE
    # restoring z31 or simply adding #16 from w8 via dup!).
    for i in range(3):
        e(f"ldr w8, [x1, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("index z19.s, w3, #1")
    e("lsr x9, x3, #32")

    for r_idx in range(16):
        L.extend(emit_load_row(r_idx, pair_bytes))

    loop_lbl = f"L_{name}_loop"
    last_lbl = f"L_{name}_last"
    ff_lbl = f"L_{name}_ff"
    L.append(f"{loop_lbl}:")

    e("mov { z0.s - z3.s }, za3h.s[w12, 0:3]")
    e("mov { z4.s - z7.s }, za3h.s[w13, 0:3]")
    e("mov { z8.s - z11.s }, za2h.s[w12, 0:3]")
    e("mov z12.s, #0")
    e("mov z13.s, #0")
    e(f"mov z14.s, #{msg_bytes}")
    e("dup z15.s, w9")

    # Transpose child words from ZA0 into z20..27 (and z28..31 for child_len=20).
    e("mov { z20.s - z23.s }, za0v.s[w12, 0:3]")
    e("mov { z24.s - z27.s }, za0v.s[w13, 0:3]")
    if child_len == 20:
        e("mov { z28.s - z31.s }, za0v.s[w14, 0:3]")

    e(f"add x0, x0, #{16 * pair_bytes}")
    e("cmp x5, #1")
    e(f"b.eq {last_lbl}")

    row_cursor = 0
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            pf = []
            if row_cursor < 16:
                pf = [row_cursor, row_cursor + 1]
                row_cursor += 2
            L.extend(emit_half_round(quads, sched, base, msg_words, pair_bytes, pf))
    e(f"b {ff_lbl}")

    L.append(f"{last_lbl}:")
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            L.extend(emit_half_round(quads, sched, base, msg_words, pair_bytes))

    L.append(f"{ff_lbl}:")
    if child_len == 16:
        for i in range(4):
            e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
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
    else:
        for i in range(5):
            e(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
        e("mov za1v.s[w12, 0:3], { z0.s - z3.s }")
        e("mov za1v.s[w13, 0:3], { z4.s - z7.s }")
        for row_idx in range(16):
            sel = ZA_SELS[row_idx // 4]
            sl = row_idx % 4
            off = 20 * row_idx
            if off == 0:
                e(f"st1w {{ za1h.s[{sel}, {sl}] }}, p2, [x4]")
            else:
                e(f"add x8, x4, #{off}")
                e(f"st1w {{ za1h.s[{sel}, {sl}] }}, p2, [x8]")

    e("mov w8, #16")
    e("dup z28.s, w8")
    e("add z19.s, z19.s, z28.s")
    e(f"add x4, x4, #{16 * child_len}")
    e("subs x5, x5, #1")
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
        "// Generated by tools/gen_pairs_sme2.py; direct-load SME2 pairs{16,20}_trunc{16,20} contract in its header.",
        ".arch armv9-a+sme2\n.text",
        emit_kernel("blake3_servil_sme2_pairs16_trunc16", 16),
        emit_kernel("blake3_servil_sme2_pairs20_trunc20", 20),
        '#if defined(__ELF__) && defined(__linux__)\n.section .note.GNU-stack,"",@progbits\n#endif',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
