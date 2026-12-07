#!/usr/bin/env python3
"""Generate direct-load AArch64 NEON dual-quad + 3 zero-spill sequential scalar
(8+3 = 11 pairs/group) in-place Merkle pair-folding kernel:
  - `blake3_servil_neon_p11_pairs16_trunc16` (16 B children -> 48 B input -> 16 B output)

AArch64 ABI:
  fn(
      children: *const u8,  // x0: 11 * (2 * N) * groups bytes
      groups: u64,          // x1: number of 11-pair groups
      prefix: *const u32,   // x2: 3 x u32 (12-byte domain prefix)
      start_and_flags: u64, // x3: (start_u as u32) | ((root_flags as u64) << 32)
      key: *const u32,      // x4: 8 x u32 key words
      out: *mut u8,         // x5: 11 * N * groups bytes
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
ROT8_TABLE = [1, 2, 3, 0, 5, 6, 7, 4, 9, 10, 11, 8, 13, 14, 15, 12]

F_R0 = 0        # hoisted S0[0..15] (64 B; <= 252 for ldp/stp w)
F_PFX = 64      # scalar prefix[0..2] (12 B) + pad (4 B) = 16 B
F_ROT8 = 80     # ROT8_TABLE (16 B)
F_X19 = 96      # x19..x30 (96 B)
F_D8 = 192      # d8..d15 (64 B)
F_DSPILL = 256  # unit 1 spilled d row (64 B)
F_PFXV = 320    # 3 * 16 = 48 B broadcast NEON prefix[0..2]
F_MSG0 = 368    # unit 0 m[3..msg_words-1]: up to 13 * 16 = 208 B
F_MSG1 = 576    # unit 1 m[3..msg_words-1]: up to 13 * 16 = 208 B
F_GROUPS = 784  # remaining groups counter (u64)
FRAME = 800

SC_REGS = [f"w{i}" for i in list(range(6, 18)) + list(range(19, 23))]


def emit_q_mem(L, op, qreg, base, off, tmp="x6"):
    if off % 16 == 0 or off <= 255:
        L.append(f"    {op} {qreg}, [{base}, #{off}]")
    else:
        L.append(f"    add {tmp}, {base}, #{off}")
        L.append(f"    {op} {qreg}, [{tmp}]")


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


def scalar_one(slot, child_len):
    pair_bytes = 2 * child_len
    msg_bytes = 16 + pair_bytes
    msg_words = msg_bytes // 4
    s = SC_REGS
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if slot == 0:
        e("mov x24, x30")
    else:
        e(f"add x24, x30, #{pair_bytes * slot}")
    for i in range(0, 16, 2):
        e(f"ldp {s[i]}, {s[i + 1]}, [sp, #{F_R0 + 4 * i}]")

    # Round 0 Columns: Col 0 and Col 1 half-1 + k2+k6/k3+k7 are precomputed in F_R0.
    for ai, bi, ci, di, word in ((2, 6, 10, 14, 4), (3, 7, 11, 15, 6)):
        a, b, c, d = s[ai], s[bi], s[ci], s[di]
        e(f"ldr w23, [x24, #{4 * (word - 4)}]")
        e(f"add {a}, {a}, w23")
        e(f"eor {d}, {d}, {a}")
        e(f"ror {d}, {d}, #16")
        e(f"add {c}, {c}, {d}")
        e(f"eor {b}, {b}, {c}")
        e(f"ror {b}, {b}, #12")
    for ai, bi, ci, di, word in ((1, 5, 9, 13, 3), (2, 6, 10, 14, 5), (3, 7, 11, 15, 7)):
        a, b, c, d = s[ai], s[bi], s[ci], s[di]
        if word == 3:
            if slot == 0:
                e(f"add {a}, {a}, w27")
            else:
                e(f"add w23, w27, #{slot}")
                e(f"add {a}, {a}, w23")
        else:
            e(f"ldr w23, [x24, #{4 * (word - 4)}]")
            e(f"add {a}, {a}, w23")
        e(f"add {a}, {a}, {b}")
        e(f"eor {d}, {d}, {a}")
        e(f"ror {d}, {d}, #8")
        e(f"add {c}, {c}, {d}")
        e(f"eor {b}, {b}, {c}")
        e(f"ror {b}, {b}, #7")

    for r in range(7):
        sched = SCHEDULE[r]
        steps = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in steps:
            for half, (r1, r2) in ((0, (16, 12)), (1, (8, 7))):
                for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                    a, b, c, d = s[ai], s[bi], s[ci], s[di]
                    word = sched[base + k + half]
                    if word < 3:
                        e(f"ldr w23, [sp, #{F_PFX + 4 * word}]")
                        e(f"add {a}, {a}, w23")
                    elif word == 3:
                        if slot == 0:
                            e(f"add {a}, {a}, w27")
                        else:
                            e(f"add w23, w27, #{slot}")
                            e(f"add {a}, {a}, w23")
                    elif word < msg_words:
                        e(f"ldr w23, [x24, #{4 * (word - 4)}]")
                        e(f"add {a}, {a}, w23")
                    e(f"add {a}, {a}, {b}")
                    e(f"eor {d}, {d}, {a}")
                    e(f"ror {d}, {d}, #{r1}")
                    e(f"add {c}, {c}, {d}")
                    e(f"eor {b}, {b}, {c}")
                    e(f"ror {b}, {b}, #{r2}")

    out_words = child_len // 4
    for i in range(out_words):
        e(f"eor {s[i]}, {s[i]}, {s[i + 8]}")
    off = child_len * slot
    e(f"stp {s[0]}, {s[1]}, [x25, #{off}]")
    e(f"stp {s[2]}, {s[3]}, [x25, #{off + 8}]")
    if child_len == 20:
        e(f"str {s[4]}, [x25, #{off + 16}]")
    elif child_len == 24:
        e(f"stp {s[4]}, {s[5]}, [x25, #{off + 16}]")
    return L


def neon_transpose_quad(slots, msg_base, child_len):
    pair_bytes = 2 * child_len
    L = []
    e = lambda inst: L.append(f"    {inst}")
    for q in range(3 if child_len == 24 else 2):
        for j in range(4):
            off = pair_bytes * slots[j] + 16 * q
            emit_q_mem(L, "ldr", f"q{j}", "x30", off)
        e("trn1 v4.4s, v0.4s, v1.4s")
        e("trn2 v5.4s, v0.4s, v1.4s")
        e("trn1 v6.4s, v2.4s, v3.4s")
        e("trn2 v7.4s, v2.4s, v3.4s")
        e("trn1 v0.2d, v4.2d, v6.2d")
        e("trn1 v1.2d, v5.2d, v7.2d")
        e("trn2 v2.2d, v4.2d, v6.2d")
        e("trn2 v3.2d, v5.2d, v7.2d")
        e(f"stp q0, q1, [sp, #{msg_base + 16 + 64 * q}]")
        e(f"stp q2, q3, [sp, #{msg_base + 16 + 64 * q + 32}]")
    if child_len == 20:
        for j in range(4):
            off = pair_bytes * slots[j] + 32
            if off % 8 == 0 or off <= 255:
                e(f"ldr d{j}, [x30, #{off}]")
            else:
                e(f"add x6, x30, #{off}")
                e(f"ldr d{j}, [x6]")
        e("trn1 v4.4s, v0.4s, v1.4s")
        e("trn2 v5.4s, v0.4s, v1.4s")
        e("trn1 v6.4s, v2.4s, v3.4s")
        e("trn2 v7.4s, v2.4s, v3.4s")
        e("trn1 v0.2d, v4.2d, v6.2d")
        e("trn1 v1.2d, v5.2d, v7.2d")
        e(f"stp q0, q1, [sp, #{msg_base + 16 + 128}]")
    return L


def msg_stack_off(msg_base, word):
    if word < 3:
        return F_PFXV + 16 * word
    return msg_base + 16 * (word - 3)


def neon_quad_g(base_reg, ai, bi, ci, di, msg_base, mx, my, msg_words):
    a = f"v{base_reg + ai}"
    b = f"v{base_reg + bi}"
    c = f"v{base_reg + ci}"
    t = "v30"
    L = []
    e = lambda inst: L.append(f"    {inst}")
    doff = F_DSPILL + 16 * (di - 12)
    e(f"ldr q29, [sp, #{doff}]")
    if mx < msg_words:
        e(f"ldr q28, [sp, #{msg_stack_off(msg_base, mx)}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
    e(f"add {a}.4s, {a}.4s, {b}.4s")
    e(f"eor v29.16b, v29.16b, {a}.16b")
    e("rev32 v29.8h, v29.8h")
    e(f"add {c}.4s, {c}.4s, v29.4s")
    e(f"eor {b}.16b, {b}.16b, {c}.16b")
    e(f"ushr {t}.4s, {b}.4s, #12")
    e(f"sli {t}.4s, {b}.4s, #20")
    e(f"mov {b}.16b, {t}.16b")
    if my < msg_words:
        e(f"ldr q28, [sp, #{msg_stack_off(msg_base, my)}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
    e(f"add {a}.4s, {a}.4s, {b}.4s")
    e(f"eor v29.16b, v29.16b, {a}.16b")
    e("tbl v29.16b, {v29.16b}, v31.16b")
    e(f"add {c}.4s, {c}.4s, v29.4s")
    e(f"str q29, [sp, #{doff}]")
    e(f"eor {b}.16b, {b}.16b, {c}.16b")
    e(f"ushr {t}.4s, {b}.4s, #7")
    e(f"sli {t}.4s, {b}.4s, #25")
    e(f"mov {b}.16b, {t}.16b")
    return L


def neon_quad_half_step(base_reg, spilled_d, quads, sched, base, msg_base, msg_words):
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if spilled_d:
        for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
            L.extend(neon_quad_g(base_reg, ai, bi, ci, di, msg_base, sched[base + k], sched[base + k + 1], msg_words))
        return L
    cols = [(f"v{base_reg + ai}", f"v{base_reg + bi}", f"v{base_reg + ci}", f"v{base_reg + di}",
             sched[base + k], sched[base + k + 1])
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
    for a, _, _, _, mx, _ in cols:
        if mx < msg_words:
            e(f"ldr q28, [sp, #{msg_stack_off(msg_base, mx)}]")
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
    for _, b, _, _, _, _ in cols:
        e(f"ushr v30.4s, {b}.4s, #12")
        e(f"sli v30.4s, {b}.4s, #20")
        e(f"mov {b}.16b, v30.16b")
    for a, _, _, _, _, my in cols:
        if my < msg_words:
            e(f"ldr q28, [sp, #{msg_stack_off(msg_base, my)}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
    for a, b, _, _, _, _ in cols:
        e(f"add {a}.4s, {a}.4s, {b}.4s")
    for a, _, _, d, _, _ in cols:
        e(f"eor {d}.16b, {d}.16b, {a}.16b")
    for _, _, _, d, _, _ in cols:
        e(f"tbl {d}.16b, {{{d}.16b}}, v31.16b")
    for _, _, c, d, _, _ in cols:
        e(f"add {c}.4s, {c}.4s, {d}.4s")
    for _, b, c, _, _, _ in cols:
        e(f"eor {b}.16b, {b}.16b, {c}.16b")
    for _, b, _, _, _, _ in cols:
        e(f"ushr v30.4s, {b}.4s, #7")
        e(f"sli v30.4s, {b}.4s, #25")
        e(f"mov {b}.16b, v30.16b")
    return L


def neon_quad_r0_cols(base_reg, spilled_d, msg_base):
    """Round-0 Column step starting from hoisted S0[0..15]."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    t = "v30"
    if spilled_d:
        # Col 1 half-2:
        a, b, c = f"v{base_reg + 1}", f"v{base_reg + 5}", f"v{base_reg + 9}"
        doff = F_DSPILL + 16
        e(f"ldr q29, [sp, #{doff}]")
        e(f"ldr q28, [sp, #{msg_stack_off(msg_base, 3)}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
        e(f"add {a}.4s, {a}.4s, {b}.4s")
        e(f"eor v29.16b, v29.16b, {a}.16b")
        e("tbl v29.16b, {v29.16b}, v31.16b")
        e(f"add {c}.4s, {c}.4s, v29.4s")
        e(f"str q29, [sp, #{doff}]")
        e(f"eor {b}.16b, {b}.16b, {c}.16b")
        e(f"ushr {t}.4s, {b}.4s, #7")
        e(f"sli {t}.4s, {b}.4s, #25")
        e(f"mov {b}.16b, {t}.16b")
        # Cols 2 & 3 (k2+k6, k3+k7 pre-added):
        for ai, bi, ci, di, mx, my in ((2, 6, 10, 14, 4, 5), (3, 7, 11, 15, 6, 7)):
            a, b, c = f"v{base_reg + ai}", f"v{base_reg + bi}", f"v{base_reg + ci}"
            doff = F_DSPILL + 16 * (di - 12)
            e(f"ldr q29, [sp, #{doff}]")
            e(f"ldr q28, [sp, #{msg_stack_off(msg_base, mx)}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
            e(f"eor v29.16b, v29.16b, {a}.16b")
            e("rev32 v29.8h, v29.8h")
            e(f"add {c}.4s, {c}.4s, v29.4s")
            e(f"eor {b}.16b, {b}.16b, {c}.16b")
            e(f"ushr {t}.4s, {b}.4s, #12")
            e(f"sli {t}.4s, {b}.4s, #20")
            e(f"mov {b}.16b, {t}.16b")
            e(f"ldr q28, [sp, #{msg_stack_off(msg_base, my)}]")
            e(f"add {a}.4s, {a}.4s, v28.4s")
            e(f"add {a}.4s, {a}.4s, {b}.4s")
            e(f"eor v29.16b, v29.16b, {a}.16b")
            e("tbl v29.16b, {v29.16b}, v31.16b")
            e(f"add {c}.4s, {c}.4s, v29.4s")
            e(f"str q29, [sp, #{doff}]")
            e(f"eor {b}.16b, {b}.16b, {c}.16b")
            e(f"ushr {t}.4s, {b}.4s, #7")
            e(f"sli {t}.4s, {b}.4s, #25")
            e(f"mov {b}.16b, {t}.16b")
        return L
    h1 = [(f"v{base_reg + ai}", f"v{base_reg + bi}", f"v{base_reg + ci}", f"v{base_reg + di}", mx)
          for ai, bi, ci, di, mx in ((2, 6, 10, 14, 4), (3, 7, 11, 15, 6))]
    for a, _, _, _, mx in h1:
        e(f"ldr q28, [sp, #{msg_stack_off(msg_base, mx)}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
    for a, _, _, d, _ in h1:
        e(f"eor {d}.16b, {d}.16b, {a}.16b")
    for _, _, _, d, _ in h1:
        e(f"rev32 {d}.8h, {d}.8h")
    for _, _, c, d, _ in h1:
        e(f"add {c}.4s, {c}.4s, {d}.4s")
    for _, b, c, _, _ in h1:
        e(f"eor {b}.16b, {b}.16b, {c}.16b")
    for _, b, _, _, _ in h1:
        e(f"ushr v30.4s, {b}.4s, #12")
        e(f"sli v30.4s, {b}.4s, #20")
        e(f"mov {b}.16b, v30.16b")
    h2 = [(f"v{base_reg + ai}", f"v{base_reg + bi}", f"v{base_reg + ci}", f"v{base_reg + di}", my)
          for ai, bi, ci, di, my in ((1, 5, 9, 13, 3), (2, 6, 10, 14, 5), (3, 7, 11, 15, 7))]
    for a, _, _, _, my in h2:
        e(f"ldr q28, [sp, #{msg_stack_off(msg_base, my)}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
    for a, b, _, _, _ in h2:
        e(f"add {a}.4s, {a}.4s, {b}.4s")
    for a, _, _, d, _ in h2:
        e(f"eor {d}.16b, {d}.16b, {a}.16b")
    for _, _, _, d, _ in h2:
        e(f"tbl {d}.16b, {{{d}.16b}}, v31.16b")
    for _, _, c, d, _ in h2:
        e(f"add {c}.4s, {c}.4s, {d}.4s")
    for _, b, c, _, _ in h2:
        e(f"eor {b}.16b, {b}.16b, {c}.16b")
    for _, b, _, _, _ in h2:
        e(f"ushr v30.4s, {b}.4s, #7")
        e(f"sli v30.4s, {b}.4s, #25")
        e(f"mov {b}.16b, v30.16b")
    return L


def emit_kernel(name, child_len):
    pair_bytes = 2 * child_len
    msg_bytes = 16 + pair_bytes
    msg_words = msg_bytes // 4
    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda inst: L.append(f"    {inst}")

    done_lbl = f"L_{name}_done"
    loop_lbl = f"L_{name}_loop"

    e(f"cbz x1, {done_lbl}")

    e(f"sub sp, sp, #{FRAME}")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"stp x{r}, x{r + 1}, [sp, #{F_X19 + 16 * i}]")
    for i, r in enumerate(range(8, 16, 2)):
        e(f"stp d{r}, d{r + 1}, [sp, #{F_D8 + 16 * i}]")

    e("mov x30, x0")
    e(f"str x1, [sp, #{F_GROUPS}]")
    e("mov w27, w3")
    e("lsr x6, x3, #32")
    e("mov w28, w6")
    e("mov x26, x4")
    e("mov x25, x5")

    for i in range(3):
        e(f"ldr w6, [x2, #{4 * i}]")
        e(f"str w6, [sp, #{F_PFX + 4 * i}]")
        e("dup v0.4s, w6")
        e(f"str q0, [sp, #{F_PFXV + 16 * i}]")

    # Precompute hoisted S0[0..15] ONCE in scalar GPRs into [sp, #F_R0 + 0..63].
    # Col 0 (0, 4, 8, 12) with prefix[0..1].
    e("ldr w6, [x26, #0]")
    e("ldr w7, [x26, #16]")
    e("ldr w8, [sp, #" + str(F_PFX) + "]")
    e("add w6, w6, w7")
    e("add w6, w6, w8")
    e("ror w9, w6, #16")
    e(f"mov w10, #{IV[0] & 0xffff}")
    e(f"movk w10, #{IV[0] >> 16}, lsl #16")
    e("add w10, w10, w9")
    e("eor w7, w7, w10")
    e("ror w7, w7, #12")
    e(f"ldr w8, [sp, #{F_PFX + 4}]")
    e("add w6, w6, w7")
    e("add w6, w6, w8")
    e("eor w9, w9, w6")
    e("ror w9, w9, #8")
    e("add w10, w10, w9")
    e("eor w7, w7, w10")
    e("ror w7, w7, #7")
    e(f"str w6, [sp, #{F_R0 + 0}]")
    e(f"str w7, [sp, #{F_R0 + 16}]")
    e(f"str w10, [sp, #{F_R0 + 32}]")
    e(f"str w9, [sp, #{F_R0 + 48}]")
    # Col 1 half-1 (1, 5, 9, 13) with prefix[2].
    e("ldr w6, [x26, #4]")
    e("ldr w7, [x26, #20]")
    e(f"ldr w8, [sp, #{F_PFX + 8}]")
    e("add w6, w6, w7")
    e("add w6, w6, w8")
    e("ror w9, w6, #16")
    e(f"mov w10, #{IV[1] & 0xffff}")
    e(f"movk w10, #{IV[1] >> 16}, lsl #16")
    e("add w10, w10, w9")
    e("eor w7, w7, w10")
    e("ror w7, w7, #12")
    e(f"str w6, [sp, #{F_R0 + 4}]")
    e(f"str w7, [sp, #{F_R0 + 20}]")
    e(f"str w10, [sp, #{F_R0 + 36}]")
    e(f"str w9, [sp, #{F_R0 + 52}]")
    # Cols 2 & 3 pre-adds + k6, k7, IV[2..3], msg_bytes, flags.
    e("ldr w6, [x26, #8]")
    e("ldr w7, [x26, #24]")
    e("add w6, w6, w7")
    e("ldr w8, [x26, #12]")
    e("ldr w9, [x26, #28]")
    e("add w8, w8, w9")
    e(f"stp w6, w8, [sp, #{F_R0 + 8}]")
    e(f"stp w7, w9, [sp, #{F_R0 + 24}]")
    e(f"mov w6, #{IV[2] & 0xffff}")
    e(f"movk w6, #{IV[2] >> 16}, lsl #16")
    e(f"mov w7, #{IV[3] & 0xffff}")
    e(f"movk w7, #{IV[3] >> 16}, lsl #16")
    e(f"stp w6, w7, [sp, #{F_R0 + 40}]")
    e(f"mov w6, #{msg_bytes}")
    e(f"stp w6, w28, [sp, #{F_R0 + 56}]")

    lo = sum(ROT8_TABLE[i] << (8 * i) for i in range(8))
    hi = sum(ROT8_TABLE[8 + i] << (8 * i) for i in range(8))
    for reg, val in (("x6", lo), ("x7", hi)):
        e(f"mov {reg}, #{val & 0xffff}")
        for sh in range(1, 4):
            e(f"movk {reg}, #{(val >> (16 * sh)) & 0xffff}, lsl #{16 * sh}")
    e(f"stp x6, x7, [sp, #{F_ROT8}]")
    e(f"ldr q31, [sp, #{F_ROT8}]")

    u0_slots = [3, 4, 5, 6]
    u1_slots = [7, 8, 9, 10]

    L.append(f"{loop_lbl}:")

    for slots, msg_base in ((u0_slots, F_MSG0), (u1_slots, F_MSG1)):
        for j, sl in enumerate(slots):
            e(f"add w6, w27, #{sl}")
            e(f"mov v0.s[{j}], w6")
        e(f"str q0, [sp, #{msg_base}]")

    L.extend(neon_transpose_quad(u0_slots, F_MSG0, child_len))
    L.extend(neon_transpose_quad(u1_slots, F_MSG1, child_len))

    for i in range(12):
        e(f"ldr w6, [sp, #{F_R0 + 4 * i}]")
        e(f"dup v{i}.4s, w6")
        e(f"mov v{16 + i}.16b, v{i}.16b")
    for i in range(4):
        e(f"ldr w6, [sp, #{F_R0 + 4 * (12 + i)}]")
        e(f"dup v{12 + i}.4s, w6")
    e(f"stp q12, q13, [sp, #{F_DSPILL}]")
    e(f"stp q14, q15, [sp, #{F_DSPILL + 32}]")

    neon_stream = []
    neon_stream.extend(neon_quad_r0_cols(0, False, F_MSG0))
    neon_stream.extend(neon_quad_r0_cols(16, True, F_MSG1))
    for r in range(7):
        sched = SCHEDULE[r]
        steps = ((DIAGS, 8),) if r == 0 else ((COLS, 0), (DIAGS, 8))
        for quads, base in steps:
            neon_stream.extend(neon_quad_half_step(0, False, quads, sched, base, F_MSG0, msg_words))
            neon_stream.extend(neon_quad_half_step(16, True, quads, sched, base, F_MSG1, msg_words))

    scalar_stream = []
    for s in range(3):
        scalar_stream.extend(scalar_one(s, child_len))

    L.extend(interleave(neon_stream, scalar_stream))

    for i in range(4):
        e(f"eor v{i}.16b, v{i}.16b, v{8 + i}.16b")
        e(f"eor v{16 + i}.16b, v{16 + i}.16b, v{24 + i}.16b")

    if child_len == 20:
        e("eor v4.16b, v4.16b, v12.16b")
        e(f"ldr q28, [sp, #{F_DSPILL}]")
        e("eor v20.16b, v20.16b, v28.16b")
        e(f"stp q4, q20, [sp, #{F_MSG0}]")
        for unit_idx, slots in ((0, u0_slots), (1, u1_slots)):
            base_off = F_MSG0 + 16 * unit_idx
            for j in range(4):
                e(f"ldr w6, [sp, #{base_off + 4 * j}]")
                e(f"str w6, [x25, #{20 * slots[j] + 16}]")
    elif child_len == 24:
        e("eor v4.16b, v4.16b, v12.16b")
        e("eor v5.16b, v5.16b, v13.16b")
        e(f"ldp q28, q29, [sp, #{F_DSPILL}]")
        e("eor v20.16b, v20.16b, v28.16b")
        e("eor v21.16b, v21.16b, v29.16b")
        for base_reg, slots in ((0, u0_slots), (16, u1_slots)):
            e(f"trn1 v30.4s, v{base_reg + 4}.4s, v{base_reg + 5}.4s")
            e(f"str q30, [sp, #{F_MSG0}]")
            e(f"ldr x6, [sp, #{F_MSG0}]")
            e(f"ldr x7, [sp, #{F_MSG0 + 8}]")
            e(f"str x6, [x25, #{24 * slots[0] + 16}]")
            e(f"str x7, [x25, #{24 * slots[2] + 16}]")
            e(f"trn2 v30.4s, v{base_reg + 4}.4s, v{base_reg + 5}.4s")
            e(f"str q30, [sp, #{F_MSG0}]")
            e(f"ldr x6, [sp, #{F_MSG0}]")
            e(f"ldr x7, [sp, #{F_MSG0 + 8}]")
            e(f"str x6, [x25, #{24 * slots[1] + 16}]")
            e(f"str x7, [x25, #{24 * slots[3] + 16}]")

    for base_reg, slots in ((0, u0_slots), (16, u1_slots)):
        h = [base_reg + i for i in range(4)]
        t = [8, 9, 10, 11, 12, 13, 14, 15] if base_reg == 0 else [0, 1, 2, 3, 4, 5, 6, 7]
        e(f"trn1 v{t[0]}.4s, v{h[0]}.4s, v{h[1]}.4s")
        e(f"trn2 v{t[1]}.4s, v{h[0]}.4s, v{h[1]}.4s")
        e(f"trn1 v{t[2]}.4s, v{h[2]}.4s, v{h[3]}.4s")
        e(f"trn2 v{t[3]}.4s, v{h[2]}.4s, v{h[3]}.4s")
        e(f"trn1 v{t[4]}.2d, v{t[0]}.2d, v{t[2]}.2d")
        e(f"trn1 v{t[5]}.2d, v{t[1]}.2d, v{t[3]}.2d")
        e(f"trn2 v{t[6]}.2d, v{t[0]}.2d, v{t[2]}.2d")
        e(f"trn2 v{t[7]}.2d, v{t[1]}.2d, v{t[3]}.2d")
        for j in range(4):
            emit_q_mem(L, "str", f"q{t[4 + j]}", "x25", child_len * slots[j])

    e("add w27, w27, #11")
    e(f"add x30, x30, #{11 * pair_bytes}")
    e(f"add x25, x25, #{11 * child_len}")
    e(f"ldr x6, [sp, #{F_GROUPS}]")
    e("subs x6, x6, #1")
    e(f"str x6, [sp, #{F_GROUPS}]")
    e(f"b.ne {loop_lbl}")

    for i, r in enumerate(range(8, 16, 2)):
        e(f"ldp d{r}, d{r + 1}, [sp, #{F_D8 + 16 * i}]")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"ldp x{r}, x{r + 1}, [sp, #{F_X19 + 16 * i}]")
    e(f"add sp, sp, #{FRAME}")
    L.append(f"{done_lbl}:")
    e("ret")
    L.append(f".globl _{name}_end")
    L.append(f".globl {name}_end")
    L.append(f"_{name}_end:")
    L.append(f"{name}_end:")
    return "\n".join(L)


def main():
    parts = [
        "// Generated by tools/gen_pairs_neon.py; direct-load NEON 8+3 pairs16_trunc16 contract in its header.",
        ".text",
        emit_kernel("blake3_servil_neon_p11_pairs16_trunc16", 16),
        '#if defined(__ELF__) && defined(__linux__)\n.section .note.GNU-stack,"",@progbits\n#endif',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
