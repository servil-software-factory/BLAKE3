#!/usr/bin/env python3
"""Generate c/blake3_chain_sme2_aarch64.S: AArch64 SME2 + integer hybrid fused
multi-step 32-byte hash-chain kernels (#584, #607).

Exports two kernels:
1. `blake3_servil_sme2_chain32_trunc16` — fixed-step multi-group 19-lane
   (16 SME2 + 3 integer) kernel.
2. `blake3_servil_sme2_chain32_varlen_trunc16` — single-entry zero-copy
   streaming 18-lane variable-length kernel with in-assembly pure-integer
   counting sort (`order == NULL`, `n <= 128`, `steps[i] <= 64`), Phase 1
   in-ZA0 refilling, Phase 2 zero-ZA0-spill predicated drain (`cmphi p2` +
   `sel z20..z23`), and lone-outlier (>20 steps) pure-scalar integer drain.

Each 32-byte chain slot holds `[prefix12 || start_step_u32_le || state16]`.
For each step `s in 0..steps`, every chain advances in registers without
exiting SME2 or touching memory:

    state_{s+1} = BLAKE3_compress(key, [prefix12, start_step + s, state_s],
                                  len=32, counter=0, flags)[..16]

16 chains run in SME2 streaming vectors (`z16..z18` = prefix, `z19` = step,
`z20..z23` = state, `z28` = 1; words 8..15 omitted at generation time) while
3 additional chains (fixed kernel) or 2 additional chains (varlen kernel) run
on the P-core integer units interleaved inside the SME2 dependency shadow.

Fixed-step ABI (AArch64 AAPCS64):
  fn(
      init: *const u8,   // x0: 19 * groups * 32 bytes
      key: *const u32,   // x1: 8 x u32 key words
      flags: u32,        // w2: root block flags (domain | CHUNK_START | CHUNK_END | ROOT)
      steps: u32,        // w3: number of chain iterations (0 returns early without writing out)
      out: *mut u8,      // x4: 19 * groups * 16 bytes
      groups: u64,       // x5: number of 19-chain groups (0 returns early without writing out)
  ) -> u64               // SVL in 32-bit lanes (16 when work ran; 0 if TPIDR2 reserved != 0)

Variable-length ABI (AArch64 AAPCS64):
  fn(
      init:  *const u8,    // x0: base pointer to [u8; 32] slice
      steps: *const u32,   // x1: base pointer to u32 slice
      order: *const usize, // x2: n LPT-ordered nonzero indices, or NULL (n <= 128, steps[i] <= 64)
      n:     u64,          // x3: entries in `order` (or total chains when order == NULL)
      key:   *const u32,   // x4: 8 x u32 key words
      flags: u32,          // w5: root block flags
      out:   *mut u8,      // x6: base pointer to [u8; 16] output slice
  ) -> u64                 // 16 when work ran; 0 if TPIDR2 reserved != 0; !=16 otherwise

x18 untouched; d8-d15 and x19-x30 preserved.

    python3 tools/gen_chain_sme2.py > c/blake3_chain_sme2_aarch64.S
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

# Integer-lane registers (all disjoint from ZA selectors w12..w15, x18, x25..x28):
# 16 BLAKE3 state words + 1 message temp.
INT_STATE = ["w0", "w1", "w2", "w3", "w4", "w5", "w6", "w7", "w8", "w9", "w10", "w11", "w16", "w17", "w19", "w20"]
INT_M = "w21"
KEY_REG = "x25"
FLAGS_REG = "w26"
STEP_REG = "w27"

# Stack frame (288 B, 16-byte aligned). Place the 3 integer-lane scratch
# buffers at [0..96) so every 32-bit `stp w, w, [sp, #off]` fits well within
# AArch64's 252-byte signed 7-bit scaled offset limit.
F_INT0 = 0       # lane 16 32-byte working buffer [prefix12 || step || state16]
F_INT1 = 32      # lane 17 32-byte working buffer [prefix12 || step || state16]
F_INT2 = 64      # lane 18 32-byte working buffer [prefix12 || step || state16]
F_D8 = 96        # d8..d15 (64 B)
F_X19 = 160      # x19..x30 (96 B)
F_INIT = 256     # running init pointer (8 B)
F_OUT = 264      # running out pointer (8 B)
F_GROUPS = 272   # remaining groups (8 B)
F_STEPS = 280    # steps per group (4 B)
FRAME = 288


def interleave(a, b):
    """Merge two instruction lists keeping each one's order, b spread evenly through a."""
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


def sme2_step_insns(pred_sel=None):
    """One full 7-round SME2 compression + in-register 16-byte feedback + step+=1
    for 16 chains (`z16..z18` = prefix, `z19` = step, `z20..z23` = state, `z28` = 1).

    When `pred_sel` is set (e.g. `"p2"`), computes active lanes `z24 > z25 (0)`,
    decrements `z24` on active lanes (`z26 = -1`), and freezes both `z20..z23`
    and `z19` on inactive lanes so finished lanes keep their final digest in
    registers without spilling ZA0.
    """
    L = []
    if pred_sel is not None:
        L.extend([
            f"cmphi {pred_sel}.s, p0/z, z24.s, z25.s",
            f"add z24.s, {pred_sel}/m, z24.s, z26.s",
        ])
    L.extend([
        "mov { z0.s - z3.s }, za3h.s[w12, 0:3]",
        "mov { z4.s - z7.s }, za3h.s[w13, 0:3]",
        "mov { z8.s - z11.s }, za2h.s[w12, 0:3]",
        "mov z12.s, #0",
        "mov z13.s, #0",
        "mov z14.s, #32",
        f"dup z15.s, {FLAGS_REG}",
    ])
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            cols = [(ai, bi, ci, di, sched[base + k], sched[base + k + 1])
                    for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
            for a, b, _, _, _, _ in cols:
                L.append(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, mx, _ in cols:
                if mx < 8:
                    L.append(f"add z{a}.s, z{a}.s, z{16 + mx}.s")
            for a, _, _, d, _, _ in cols:
                L.append(f"xar z{d}.s, z{d}.s, z{a}.s, #16")
            for _, _, c, d, _, _ in cols:
                L.append(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                L.append(f"xar z{b}.s, z{b}.s, z{c}.s, #12")
            for a, b, _, _, _, _ in cols:
                L.append(f"add z{a}.s, z{a}.s, z{b}.s")
            for a, _, _, _, _, my in cols:
                if my < 8:
                    L.append(f"add z{a}.s, z{a}.s, z{16 + my}.s")
            for a, _, _, d, _, _ in cols:
                L.append(f"xar z{d}.s, z{d}.s, z{a}.s, #8")
            for _, _, c, d, _, _ in cols:
                L.append(f"add z{c}.s, z{c}.s, z{d}.s")
            for _, b, c, _, _, _ in cols:
                L.append(f"xar z{b}.s, z{b}.s, z{c}.s, #7")
    # 16-byte truncated feedback directly into z20..z23 and increment step in z19.
    if pred_sel is None:
        for i in range(4):
            L.append(f"eor z{20 + i}.d, z{i}.d, z{8 + i}.d")
        L.append("add z19.s, z19.s, z28.s")
    else:
        for i in range(4):
            L.append(f"eor z{i}.d, z{i}.d, z{8 + i}.d")
        for i in range(4):
            L.append(f"sel z{20 + i}.s, {pred_sel}, z{i}.s, z{20 + i}.s")
        L.append(f"add z19.s, {pred_sel}/m, z19.s, z28.s")
    return L


def int_lane_step_insns(buf_off):
    """One full 7-round zero-word-pruned (8-word) scalar compression on the
    32-byte stack buffer at `[sp, #buf_off]`, updating `state[0..3]` at
    `buf_off + 16..32` and incrementing `step` at `buf_off + 12`."""
    s = INT_STATE
    L = []
    # Load key[0..7] into s[0..7].
    for i in range(0, 8, 2):
        L.append(f"ldp {s[i]}, {s[i + 1]}, [{KEY_REG}, #{4 * i}]")
    # Load IV[0..3] into s[8..11].
    for i in range(4):
        L.append(f"mov {s[8 + i]}, #{IV[i] & 0xffff}")
        L.append(f"movk {s[8 + i]}, #{IV[i] >> 16}, lsl #16")
    # counter = 0, block_len = 32, flags = FLAGS_REG.
    L.append(f"mov {s[12]}, #0")
    L.append(f"mov {s[13]}, #0")
    L.append(f"mov {s[14]}, #32")
    L.append(f"mov {s[15]}, {FLAGS_REG}")
    # 7 zero-word-pruned rounds (words 8..15 are 0 and omitted).
    for r in range(7):
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            for half in (0, 1):
                rot1, rot2 = (16, 12) if half == 0 else (8, 7)
                for (ai, bi, ci, di), q in zip(quads, range(4)):
                    a, b, c, d = s[ai], s[bi], s[ci], s[di]
                    word = SCHEDULE[r][base + 2 * q + half]
                    if word < 8:
                        L.append(f"ldr {INT_M}, [sp, #{buf_off + 4 * word}]")
                        L.append(f"add {a}, {a}, {INT_M}")
                    L.append(f"add {a}, {a}, {b}")
                    L.append(f"eor {d}, {d}, {a}")
                    L.append(f"ror {d}, {d}, #{rot1}")
                    L.append(f"add {c}, {c}, {d}")
                    L.append(f"eor {b}, {b}, {c}")
                    L.append(f"ror {b}, {b}, #{rot2}")
    # 16-byte truncated feedback + wrapping u32 step increment.
    for i in range(4):
        L.append(f"eor {s[i]}, {s[i]}, {s[8 + i]}")
    L.append(f"stp {s[0]}, {s[1]}, [sp, #{buf_off + 16}]")
    L.append(f"stp {s[2]}, {s[3]}, [sp, #{buf_off + 24}]")
    L.append(f"ldr {INT_M}, [sp, #{buf_off + 12}]")
    L.append(f"add {INT_M}, {INT_M}, #1")
    L.append(f"str {INT_M}, [sp, #{buf_off + 12}]")
    return L


def emit_kernel(name):
    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda s: L.append(f"    {s}")

    # Check SVL == 16 lanes (64 B), groups > 0, and steps > 0 before touching SME state.
    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x5, L_{name}_early")
    e(f"cbz w3, L_{name}_early")

    # Respect AAPCS64 TPIDR2_EL0 reserved bytes [10..15]: if nonzero, decline
    # with 0 without touching stack, TPIDR2_EL0, or ZA so Rust falls back to NEON.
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
    # Keep x29 pointing at the saved (FP, LR) frame record (Apple arm64 ABI).
    e(f"add x29, sp, #{F_X19 + 80}")

    e(f"str x0, [sp, #{F_INIT}]")
    e(f"mov {KEY_REG}, x1")
    e(f"mov {FLAGS_REG}, w2")
    e(f"str w3, [sp, #{F_STEPS}]")
    e(f"str x4, [sp, #{F_OUT}]")
    e(f"str x5, [sp, #{F_GROUPS}]")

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
    e("mov x8, #8")
    e("whilelo p1.s, xzr, x8")

    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")
    e("mov z28.s, #1")

    # Persistent IV[0..3] in ZA2 rows 0..3.
    for i in range(4):
        e(f"mov w8, #{IV[i] & 0xffff}")
        e(f"movk w8, #{IV[i] >> 16}, lsl #16")
        e(f"dup z{16 + i}.s, w8")
    e("mov za2h.s[w12, 0:3], { z16.s - z19.s }")

    # Persistent key[0..7] in ZA3 rows 0..7.
    for i in range(8):
        e(f"ldr w8, [{KEY_REG}, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("mov za3h.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za3h.s[w13, 0:3], { z20.s - z23.s }")

    group_lbl = f"L_{name}_group"
    step_lbl = f"L_{name}_step"
    L.append(f"{group_lbl}:")

    # Load 16 SME2 chains (16 x 32 B = 512 B) into ZA0 rows 0..15 and transpose.
    e(f"ldr x0, [sp, #{F_INIT}]")
    for r_idx in range(16):
        sel = ZA_SELS[r_idx // 4]
        sl = r_idx % 4
        off = 32 * r_idx
        if off == 0:
            e(f"ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x0]")
        else:
            e(f"add x8, x0, #{off}")
            e(f"ld1w {{ za0h.s[{sel}, {sl}] }}, p1/z, [x8]")
    e("mov { z16.s - z19.s }, za0v.s[w12, 0:3]")
    e("mov { z20.s - z23.s }, za0v.s[w13, 0:3]")

    # Copy integer lanes 16, 17, 18 (bytes 512..608) into stack scratch [F_INT0..2].
    e("add x8, x0, #512")
    e(f"ldp x1, x2, [x8, #0]")
    e(f"stp x1, x2, [sp, #{F_INT0}]")
    e(f"ldp x1, x2, [x8, #16]")
    e(f"stp x1, x2, [sp, #{F_INT0 + 16}]")
    e(f"ldp x1, x2, [x8, #32]")
    e(f"stp x1, x2, [sp, #{F_INT1}]")
    e(f"ldp x1, x2, [x8, #48]")
    e(f"stp x1, x2, [sp, #{F_INT1 + 16}]")
    e(f"ldp x1, x2, [x8, #64]")
    e(f"stp x1, x2, [sp, #{F_INT2}]")
    e(f"ldp x1, x2, [x8, #80]")
    e(f"stp x1, x2, [sp, #{F_INT2 + 16}]")
    e("add x0, x0, #608")
    e(f"str x0, [sp, #{F_INIT}]")

    e(f"ldr {STEP_REG}, [sp, #{F_STEPS}]")

    # Fused step loop: 16 SME2 chains interleaved with 3 integer chains.
    L.append(f"{step_lbl}:")
    sme_insns = sme2_step_insns()
    int_insns = int_lane_step_insns(F_INT0) + int_lane_step_insns(F_INT1) + int_lane_step_insns(F_INT2)
    for ins in interleave(sme_insns, int_insns):
        e(ins)
    e(f"subs {STEP_REG}, {STEP_REG}, #1")
    e(f"b.ne {step_lbl}")

    # Transpose and store 16-byte final states for all 19 chains (304 B):
    # transpose z20..z23 in registers into 4 full 64-byte vectors (4 lanes x
    # 16 B each) and emit 4 full-line unmasked `st1w p0` stores (eliminating
    # 16 partial 16-byte ZA-tile `st1w p2` stores).
    e(f"ldr x4, [sp, #{F_OUT}]")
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
    e("add x4, x4, #304")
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
    """Transpose 4 vertical SVE vectors `z_src[0..4]` (16 lanes x 4 words) in
    registers into 4 horizontal 64-byte vectors (4 lanes x 16 B each) and emit
    4 unmasked full-line `st1w p0` stores to `[sp, #dst_off..dst_off+256]`.
    Eliminates slow partial predicated ZA-tile `st1w` stores on Apple M6.
    Clobbers `z0..z7` and `x_base`."""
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


def emit_varlen_kernel(name):
    """Single-entry zero-copy streaming 18-lane (16 SME2 + 2 integer)
    variable-length 32-byte hash-chain kernel (#607).

    Reads directly from caller's `init[order[k]]` / `steps[order[k]]` and writes
    directly to caller's `out[order[k]]` (zero Rust pack/scatter buffers, zero
    NEON mode-switch overhead), using two-phase execution:

    - Phase 1 (`next < n`): full 18-lane bursts; transposes `z20..z23` via
      4 unmasked full-line `st1w p0` to `V_DUMP_ST`, stores finished digests to
      `out[orig_idx * 16]`, and refills finished lanes in `ZA0h`.
    - Phase 2 (`next == n`): loads `rem[0..16]` into `z24` and runs continuous
      predicated (`cmphi p2` + `sel z20..z23`) bursts with ZERO `ZA0` spills as
      SME2 lanes finish in registers. Finishes the wave in SME2 unless a lone
      outlier has `> 20` steps left beyond the runner-up, in which case it exits
      streaming mode once and drains that lone outlier in pure scalar integer
      (~25 ns/step).

    AArch64 ABI:
      fn(
          init:  *const u8,    // x0: base pointer to [u8; 32] slice
          steps: *const u32,   // x1: base pointer to u32 slice
          order: *const usize, // x2: n LPT-ordered indices (steps[idx] > 0), OR NULL when n <= 128
                               //     and every steps[i] <= 64 (kernel handles st == 0 copies and
                               //     performs an in-assembly pure-integer counting sort so zero
                               //     NEON instructions execute adjacent to smstart/smstop).
          n:     u64,          // x3: entries in `order` (or total chains <= 128 when order == NULL)
          key:   *const u32,   // x4: 8 x u32 key words
          flags: u32,          // w5: root block flags
          out:   *mut u8,      // x6: base pointer to [u8; 16] output slice
      ) -> u64                 // 16 when work ran; 0 if TPIDR2 reserved != 0; !=16 if SVL != 16
    """
    V_INT0 = 0          # 32 B: lane 16 buffer (stp w max off 24 <= 252)
    V_INT1 = 32         # 32 B: lane 17 buffer (stp w max off 56 <= 252)
    V_ORDER = 64        # 8 B: `order: *const usize` (caller pointer or sp + V_LOCAL_ORDER)
    V_NEXT = 72         # 8 B: next index into `order` (0..=n)
    V_D = 80            # 4 B: current burst step count d
    V_D8 = 96           # 64 B: d8..d15 (96..160)
    V_X19 = 160         # 96 B: x19..x30 (160..256; x29 frame record at 240)
    V_REM = 256         # 72 B: 18 x u32 remaining steps (256..328; 16-byte aligned for ld1w z24)
    V_IDX = 336         # 144 B: 18 x u64 original chain indices (336..480; u64::MAX = idle)
    V_DUMP_ST = 512     # 256 B: 16 x 16 B transposed z20..z23 states (64-byte aligned)
    V_DUMP_PFX = 768    # 256 B: 16 x 16 B transposed z16..z19 prefix+step (64-byte aligned)
    V_COUNTS = 1024     # 72 B: 65 x u8 counting-sort buckets (1024..1096; used when order == NULL)
    V_LOCAL_ORD = 1104  # 1024 B: 128 x u64 local LPT order (1104..2128; used when order == NULL)
    V_FRAME = 2176      # 64-byte aligned (34 * 64)
    OUTLIER_GAP = 20    # lone-tail threshold to exit SME2 for ~25 ns/step pure scalar drain

    L = [
        f".globl _{name}",
        f".globl {name}",
        ".p2align 4",
        f"_{name}:",
        f"{name}:",
    ]
    e = lambda s: L.append(f"    {s}")

    # Check SVL == 16 lanes (64 B) and n > 0 before touching SME state.
    e("rdsvl x8, #1")
    e("lsr x8, x8, #2")
    e("cmp x8, #16")
    e(f"b.ne L_{name}_early")
    e(f"cbz x3, L_{name}_early")

    # Respect AAPCS64 TPIDR2_EL0 reserved bytes [10..15].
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

    # Persistent callee-saved registers (all untouched by sme2_step_insns & int_lane_step_insns):
    # x22 = init, x23 = steps, x24 = out, x25 = key, w26 = flags, w27 = STEP_REG, x28 = n.
    e("mov x22, x0")
    e("mov x23, x1")
    e(f"str x2, [sp, #{V_ORDER}]")
    e("mov x28, x3")
    e(f"mov {KEY_REG}, x4")
    e(f"mov {FLAGS_REG}, w5")
    e("mov x24, x6")

    # When order == NULL (x2 == 0): copy any st == 0 chains directly to `out`
    # and build descending LPT `V_LOCAL_ORD` via pure-integer counting sort
    # (0..=64) BEFORE entering streaming mode (zero NEON instructions!).
    e(f"cbnz x2, L_{name}_order_ready")
    e(f"add x9, sp, #{V_COUNTS}")
    for off in range(0, 64, 16):
        e(f"stp xzr, xzr, [x9, #{off}]")
    e("str xzr, [x9, #64]")

    # Pass 1: handle st == 0 copies, tally counts[1..=64], track max_step (w7).
    e("mov x0, #0")
    e("mov w7, #0")
    L.append(f"L_{name}_csort_p1:")
    e("ldr w4, [x23, x0, lsl #2]")
    e(f"cbnz w4, L_{name}_csort_nz")
    e("add x8, x22, x0, lsl #5")
    e("ldp x2, x3, [x8, #16]")
    e("add x8, x24, x0, lsl #4")
    e("stp x2, x3, [x8, #0]")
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

    # If all chains had steps == 0 (max_step == 0), return 16 without touching SME!
    e(f"cbz w7, L_{name}_epilogue")

    # Descending prefix sum over counts[max_step..=1] -> starting bucket offsets;
    # final `w6` is `nz` (number of nonzero chains).
    e("mov w6, #0")
    e("mov x1, x7")
    L.append(f"L_{name}_csort_pfx:")
    e("ldrb w5, [x9, x1]")
    e("strb w6, [x9, x1]")
    e("add w6, w6, w5")
    e("subs x1, x1, #1")
    e(f"b.ne L_{name}_csort_pfx")

    # Pass 2: scatter nonzero indices into V_LOCAL_ORD[dst] (u64 entries).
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
    e("mov x28, x6")  # x28 = nz (count of scheduled nonzero chains)
    L.append(f"L_{name}_order_ready:")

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
    e("mov x8, #8")
    e("whilelo p1.s, xzr, x8")   # 8 words (32 B) for ZA0h input loads

    e("mov w12, #0")
    e("mov w13, #4")
    e("mov w14, #8")
    e("mov w15, #12")
    e("mov z28.s, #1")

    # Persistent IV[0..3] in ZA2 rows 0..3.
    for i in range(4):
        e(f"mov w8, #{IV[i] & 0xffff}")
        e(f"movk w8, #{IV[i] >> 16}, lsl #16")
        e(f"dup z{16 + i}.s, w8")
    e("mov za2h.s[w12, 0:3], { z16.s - z19.s }")

    # Persistent key[0..7] in ZA3 rows 0..7.
    for i in range(8):
        e(f"ldr w8, [{KEY_REG}, #{4 * i}]")
        e(f"dup z{16 + i}.s, w8")
    e("mov za3h.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za3h.s[w13, 0:3], { z20.s - z23.s }")

    # Zero V_INT0/V_INT1 (64 B), zero V_REM[0..18] (72 B), and set
    # V_IDX[0..18] = u64::MAX (idle sentinel).
    for off in range(0, 64, 16):
        e(f"stp xzr, xzr, [sp, #{off}]")
    e(f"add x9, sp, #{V_REM}")
    for off in range(0, 64, 16):
        e(f"stp xzr, xzr, [x9, #{off}]")
    e("str xzr, [x9, #64]")
    e(f"add x10, sp, #{V_IDX}")
    e("mov x8, #-1")
    for off in range(0, 144, 16):
        e(f"stp x8, x8, [x10, #{off}]")

    # Initial fill: load lanes 0..min(n, 16) into ZA0h[0..16], lanes 16..min(n, 18) into V_INT0/V_INT1.
    e(f"ldr x7, [sp, #{V_ORDER}]")  # x7 = order
    e("mov x0, #0")                 # next = 0
    e("mov w12, #0")
    L.append(f"L_{name}_init_sme:")
    e("cmp x0, x28")
    e(f"b.hs L_{name}_init_sme_done")
    e("cmp w12, #16")
    e(f"b.hs L_{name}_init_sme_done")
    e("ldr x11, [x7, x0, lsl #3]")  # orig_idx = order[next]
    e("add x8, x22, x11, lsl #5")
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

    # Lane 16 (V_INT0) and lane 17 (V_INT1) if next < n.
    for lane_idx, buf_off in ((16, V_INT0), (17, V_INT1)):
        e("cmp x0, x28")
        e(f"b.hs L_{name}_init_int_done")
        e("ldr x11, [x7, x0, lsl #3]")
        e("add x8, x22, x11, lsl #5")
        e("ldp x1, x2, [x8, #0]")
        e(f"stp x1, x2, [sp, #{buf_off}]")
        e("ldp x1, x2, [x8, #16]")
        e(f"stp x1, x2, [sp, #{buf_off + 16}]")
        e("ldr w1, [x23, x11, lsl #2]")
        e(f"str w1, [x9, #{4 * lane_idx}]")
        e(f"str x11, [x10, #{8 * lane_idx}]")
        e("add x0, x0, #1")

    L.append(f"L_{name}_init_int_done:")
    e(f"str x0, [sp, #{V_NEXT}]")

    # =========================================================================
    # PHASE 1 (`next < n`): full 18-lane bursts; uses in-register zip1/zip2 +
    # 4 unmasked `st1w p0` to V_DUMP_ST + direct out[orig_idx] stores + ZA0h refills.
    # =========================================================================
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
    sme_p1 = sme2_step_insns(pred_sel=None)
    int_insns = int_lane_step_insns(V_INT0) + int_lane_step_insns(V_INT1)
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
    e("mov w12, #0")
    e("mov za0v.s[w12, 0:3], { z16.s - z19.s }")
    e("mov za0v.s[w13, 0:3], { z20.s - z23.s }")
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
    e("add x8, x24, x5, lsl #4")
    e("stp x2, x3, [x8, #0]")
    e("cmp x0, x28")
    e(f"b.hs L_{name}_p1_sme_idle")
    e("ldr x5, [x7, x0, lsl #3]")   # orig_idx = order[next]
    e("add x8, x22, x5, lsl #5")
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
        e("add x8, x24, x5, lsl #4")
        e("stp x2, x3, [x8, #0]")
        e("cmp x0, x28")
        e(f"b.hs {idle_l}")
        e("ldr x5, [x7, x0, lsl #3]")
        e("add x8, x22, x5, lsl #5")
        e("ldp x2, x3, [x8, #0]")
        e(f"stp x2, x3, [sp, #{buf_off}]")
        e("ldp x2, x3, [x8, #16]")
        e(f"stp x2, x3, [sp, #{buf_off + 16}]")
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

    # =========================================================================
    # PHASE 2 (`next == n`): zero-ZA0-spill predicated drain!
    # Finishes all remaining chains inside SME2 unless a lone outlier exceeds
    # the runner-up by > OUTLIER_GAP steps (avoids ~1.1 us Apple M6 SME2->CPU
    # synchronization stall on normal <= 63-step signature verification waves).
    # =========================================================================
    L.append(f"L_{name}_phase2_enter:")
    e(f"add x9, sp, #{V_REM}")
    e("ld1w { z24.s }, p0/z, [x9]")
    e("mov z25.s, #0")
    e("mov z26.s, #-1")

    L.append(f"L_{name}_phase2:")
    e(f"add x9, sp, #{V_REM}")
    e("mov x1, #0")
    e("mov w2, #0")   # active_count
    e("mov w3, #0")   # top1
    e("mov w4, #0")   # top2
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

    # All chains done: flush finished digests via 4 unmasked `st1w p0` and exit!
    e(f"cbz w2, L_{name}_phase3_flush")

    # Decide target burst d (in w5):
    # - If active_count == 1 and top1 > OUTLIER_GAP: exit SME2 for ~25 ns/step scalar drain.
    # - Else if active_count >= 2 and (top1 - top2) > OUTLIER_GAP: run d = top2 first so
    #   next iteration hits the lone-outlier scalar exit.
    # - Else: run d = top1 (finishes every remaining chain in SME2 with ZERO sync stall!).
    e("mov w5, w3")   # default d = top1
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
    sme_p2 = sme2_step_insns(pred_sel="p2")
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
        e("add x8, x24, x5, lsl #4")
        e("stp x2, x3, [x8, #0]")
        e("mov x8, #-1")
        e(f"str x8, [x10, #{8 * lane_idx}]")
        L.append(f"{done_l}:")

    e(f"b L_{name}_phase2")

    # =========================================================================
    # PHASE 3: 4 unmasked `st1w p0` for z20..z23 (+ z16..z19 only if a lone
    # >20-step outlier remains), `smstop`, direct scatter to out[orig_idx * 16],
    # and pure scalar finish for any lone outlier.
    # =========================================================================
    L.append(f"L_{name}_phase3_flush:")
    emit_transpose_store_4vecs(e, ("z20", "z21", "z22", "z23"), V_DUMP_ST)
    e(f"cbz w2, L_{name}_p3_smstop")
    emit_transpose_store_4vecs(e, ("z16", "z17", "z18", "z19"), V_DUMP_PFX)
    L.append(f"L_{name}_p3_smstop:")
    e("smstop za")
    e("smstop sm")

    # Pure scalar scatter of all Phase-2 finished SME2 lanes + optional lone outlier.
    # First check if a lone outlier is in integer lane 16 or 17 (active_count <= 1).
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
        e(f"add x10, sp, #{V_IDX}")
        e(f"ldr x22, [x10, #{8 * lane_idx}]")   # save orig_idx across int_lane_step_insns
        e(f"b L_{name}_p3_run_outlier")
        L.append(f"{skip_l}:")

    L.append(f"L_{name}_p3_scatter:")
    # Scatter all finished SME2 lanes (`idx != u64::MAX && rem == 0`), and remember
    # at most one active SME2 outlier (`rem > 0`) in x22 (orig_idx) + STEP_REG (rem).
    e("mov x22, #-1")   # outlier orig_idx sentinel (none)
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
    e("add x8, x24, x5, lsl #4")
    e("stp x2, x3, [x8, #0]")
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
    L.append(f"L_{name}_p3_sme_next:")
    e("add x1, x1, #1")
    e("cmp x1, #16")
    e(f"b.lo L_{name}_p3_sme")

    e(f"cbz {STEP_REG}, L_{name}_epilogue")
    # Single shared scalar tail loop (saves ~8 KiB of duplicate code!).
    L.append(f"L_{name}_p3_run_outlier:")
    for ins in int_lane_step_insns(V_INT0):
        e(ins)
    e(f"subs {STEP_REG}, {STEP_REG}, #1")
    e(f"b.ne L_{name}_p3_run_outlier")
    e(f"ldp x2, x3, [sp, #{V_INT0 + 16}]")
    e("add x8, x24, x22, lsl #4")
    e("stp x2, x3, [x8, #0]")
    # If we jumped here from int lane 16/17 before scattering finished SME2 lanes,
    # scatter finished SME2 lanes now (with w2 cleared via STEP_REG == 0).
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
        "// Generated by tools/gen_chain_sme2.py; 18-lane SME2+int hybrid fused hash-chain contract in its header.",
        ".arch armv9-a+sme2\n.text",
        emit_kernel("blake3_servil_sme2_chain32_trunc16"),
        emit_varlen_kernel("blake3_servil_sme2_chain32_varlen_trunc16"),
        '#if defined(__ELF__) && defined(__linux__)\n.section .note.GNU-stack,"",@progbits\n#endif',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
