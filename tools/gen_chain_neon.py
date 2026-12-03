#!/usr/bin/env python3
"""Generate c/blake3_chain_neon_aarch64.S: 11-lane AArch64 NEON dual-quad +
3 sequential scalar (8+3) fused multi-step 32-byte hash-chain kernels (#584,
#607):

- `blake3_servil_neon_p11_chain32_trunc16`: fixed-step groups of 11 chains.
- `blake3_servil_neon_p11_chain32_varlen_trunc16`: single-entry continuous-
  refill variable-length wave kernel with zero-transpose in-slot refills,
  optional pure-integer in-assembly counting sort (`order == NULL`), and
  interleaved 2-scalar / 1-scalar tail draining (zero SME2 transition stall).

Each 32-byte chain slot holds `[prefix12 || start_step_u32_le || state16]`.
For each step `s in 0..steps`:

    state_{s+1} = BLAKE3_compress(key, [prefix12, start_step + s, state_s],
                                  len=32, counter=0, flags)[..16]

All 11 chains stay in L1 stack slots across all `steps` iterations with zero
caller RAM traffic, zero zero-word (8..15) adds, and only 16 bytes written per
chain at the end.

AArch64 ABI (fixed):
  fn(
      init: *const u8,   // x0: 11 * groups * 32 bytes
      groups: u64,       // x1: number of 11-chain groups (0 returns early)
      key: *const u32,   // x2: 8 x u32 key words
      flags: u32,        // w3: root block flags
      out: *mut u8,      // x4: 11 * groups * 16 bytes
      steps: u32,        // w5: number of chain iterations (0 returns early)
  )

AArch64 ABI (varlen):
  fn(
      init: *const u8,   // x0: N * 32 bytes
      steps: *const u32, // x1: N * 4 bytes
      order: *const u64, // x2: optional LPT order[0..count]; NULL => in-asm csort (N <= 128, steps <= 64)
      count: u64,        // x3: chain count (0 returns early)
      key: *const u32,   // x4: 8 x u32 key words
      flags: u32,        // w5: root block flags
      out: *mut u8,      // x6: N * 16 bytes
  )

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

# Stack frame (640 B, 16-byte aligned; F_SC and F_IVT sit below 252 for `stp w`).
F_SC = 0         # 3 scalar chain 32-byte buffers (96 B: slots 0, 1, 2)
F_IVT = 96       # IV[0..4] (16 B)
F_ROT8 = 112     # ROT8_TABLE (16 B)
F_ONE = 128      # [1u32; 4] (16 B)
F_X19 = 144      # x19..x30 (96 B)
F_D8 = 240       # d8..d15 (64 B)
F_DSPILL = 304   # unit 1 spilled d row (64 B)
F_MSG0 = 368     # unit 0 transposed 8 x 16 B msg words (128 B)
F_MSG1 = 496     # unit 1 transposed 8 x 16 B msg words (128 B)
F_GROUPS = 624   # remaining groups (8 B)
F_STEPS = 632    # steps per group (4 B)
FRAME = 640

# Varlen stack frame (2,064 B, 16-byte aligned, < 4,096 B for single sub/add sp).
# Lower 624 B shares the exact offsets of F_SC..F_MSG1 so scalar_one_step and
# neon_quad_half_step reuse identically without duplicating helpers.
V_REM = 624      # 12 x u32 remaining steps for slots 0..10 (48 B)
V_IDX = 672      # 12 x u64 caller indices for slots 0..10 (96 B)
V_CNT = 768      # 65 x u32 counting-sort buckets when order == NULL (272 B aligned)
V_ORD = 1040     # 128 x u64 stack LPT order when order == NULL (1,024 B)
V_FRAME = 2064   # 16-byte aligned (< 4096)

assert F_SC == 0, "compaction uses sp + 32*dst_idx directly"
assert F_MSG1 == F_MSG0 + 128, "nz < 11 zero loop spans F_MSG0..F_MSG1 contiguously"
assert V_FRAME % 16 == 0 and V_FRAME < 4096

SC_REGS = [f"w{i}" for i in list(range(6, 18)) + list(range(19, 23))]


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


def scalar_one_step(slot):
    """One 7-round zero-word-pruned step for scalar slot in {0, 1, 2}, reading
    from `[sp, #F_SC + 32*slot]`, updating 16-byte state at `+16..+32`, and
    incrementing `step` at `+12`."""
    s = SC_REGS
    base_off = F_SC + 32 * slot
    L = []
    e = lambda inst: L.append(f"    {inst}")
    for i in range(0, 8, 2):
        e(f"ldp {s[i]}, {s[i + 1]}, [x26, #{4 * i}]")
    e(f"ldp {s[8]}, {s[9]}, [sp, #{F_IVT}]")
    e(f"ldp {s[10]}, {s[11]}, [sp, #{F_IVT + 8}]")
    e(f"mov {s[12]}, wzr")
    e(f"mov {s[13]}, wzr")
    e(f"mov {s[14]}, #32")
    e(f"mov {s[15]}, w28")

    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            for half, (r1, r2) in ((0, (16, 12)), (1, (8, 7))):
                for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
                    a, b, c, d = s[ai], s[bi], s[ci], s[di]
                    word = sched[base + k + half]
                    if word < 8:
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
    e(f"ldr w23, [sp, #{base_off + 12}]")
    e("add w23, w23, #1")
    e(f"str w23, [sp, #{base_off + 12}]")
    return L


def neon_transpose_quad(slots, msg_base):
    L = []
    e = lambda inst: L.append(f"    {inst}")
    for q in range(2):
        for j in range(4):
            off = 32 * slots[j] + 16 * q
            e(f"ldr q{j}, [x30, #{off}]")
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
    return L


def neon_quad_g(base_reg, ai, bi, ci, di, msg_base, mx, my):
    a = f"v{base_reg + ai}"
    b = f"v{base_reg + bi}"
    c = f"v{base_reg + ci}"
    t = "v30"
    L = []
    e = lambda inst: L.append(f"    {inst}")
    doff = F_DSPILL + 16 * (di - 12)
    e(f"ldr q29, [sp, #{doff}]")
    if mx < 8:
        e(f"ldr q28, [sp, #{msg_base + 16 * mx}]")
        e(f"add {a}.4s, {a}.4s, v28.4s")
    e(f"add {a}.4s, {a}.4s, {b}.4s")
    e(f"eor v29.16b, v29.16b, {a}.16b")
    e("rev32 v29.8h, v29.8h")
    e(f"add {c}.4s, {c}.4s, v29.4s")
    e(f"eor {b}.16b, {b}.16b, {c}.16b")
    e(f"shl {t}.4s, {b}.4s, #20")
    e(f"sri {t}.4s, {b}.4s, #12")
    if my < 8:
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


def neon_quad_half_step(base_reg, spill_d, quads, sched, base, msg_base):
    if spill_d:
        out = []
        for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2)):
            out.extend(neon_quad_g(base_reg, ai, bi, ci, di, msg_base, sched[base + k], sched[base + k + 1]))
        return out
    cols = [(f"v{base_reg + ai}", f"v{base_reg + bi}", f"v{base_reg + ci}", f"v{base_reg + di}", sched[base + k], sched[base + k + 1])
            for (ai, bi, ci, di), k in zip(quads, range(0, 8, 2))]
    home = [b for _, b, _, _, _, _ in cols]
    at, spare = list(home), "v30"
    out = []
    e = lambda inst: out.append(f"    {inst}")
    for a, _, _, _, mx, _ in cols:
        if mx < 8:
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
        if my < 8:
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


def neon_store_quad16(msg_base, slots):
    """Load the 4 transposed final state vectors from `[sp, #msg_base + 64]`,
    transpose 4x4, and store 16 bytes per lane to `[x25, #16 * slot]`."""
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
        e(f"str q{8 + j}, [x25, #{16 * slots[j]}]")
    return L


def emit_kernel(name):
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

    e(f"sub sp, sp, #{FRAME}")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"stp x{r}, x{r + 1}, [sp, #{F_X19 + 16 * i}]")
    # Keep x29 pointing at the saved (FP, LR) frame record (Apple arm64 ABI).
    e(f"add x29, sp, #{F_X19 + 16 * 5}")
    for i, r in enumerate(range(8, 16, 2)):
        e(f"stp d{r}, d{r + 1}, [sp, #{F_D8 + 16 * i}]")

    # x30 = init, [sp + F_GROUPS] = groups, x26 = key, w28 = flags, x25 = out, [sp + F_STEPS] = steps
    e("mov x30, x0")
    e(f"str x1, [sp, #{F_GROUPS}]")
    e("mov x26, x2")
    e("mov w28, w3")
    e("mov x25, x4")
    e(f"str w5, [sp, #{F_STEPS}]")

    for i in range(0, 4, 2):
        e(f"mov w6, #{IV[i] & 0xffff}")
        e(f"movk w6, #{IV[i] >> 16}, lsl #16")
        e(f"mov w7, #{IV[i + 1] & 0xffff}")
        e(f"movk w7, #{IV[i + 1] >> 16}, lsl #16")
        e(f"stp w6, w7, [sp, #{F_IVT + 4 * i}]")
    lo = sum(ROT8_TABLE[i] << (8 * i) for i in range(8))
    hi = sum(ROT8_TABLE[8 + i] << (8 * i) for i in range(8))
    for reg, val in (("x6", lo), ("x7", hi)):
        e(f"mov {reg}, #{val & 0xffff}")
        for sh in range(1, 4):
            e(f"movk {reg}, #{(val >> (16 * sh)) & 0xffff}, lsl #{16 * sh}")
    e(f"stp x6, x7, [sp, #{F_ROT8}]")
    e(f"ldr q31, [sp, #{F_ROT8}]")
    e("mov w6, #1")
    e("dup v0.4s, w6")
    e(f"str q0, [sp, #{F_ONE}]")

    u0_slots = [3, 4, 5, 6]
    u1_slots = [7, 8, 9, 10]

    L.append(f"{group_lbl}:")

    # Copy scalar slots 0, 1, 2 (96 B) into [sp, #F_SC].
    for slot in range(3):
        e(f"ldp x6, x7, [x30, #{32 * slot}]")
        e(f"stp x6, x7, [sp, #{F_SC + 32 * slot}]")
        e(f"ldp x6, x7, [x30, #{32 * slot + 16}]")
        e(f"stp x6, x7, [sp, #{F_SC + 32 * slot + 16}]")

    # Transpose NEON units 0 & 1 once per group.
    L.extend(neon_transpose_quad(u0_slots, F_MSG0))
    L.extend(neon_transpose_quad(u1_slots, F_MSG1))

    # w27 = remaining steps (untouched by scalar_one_step, which uses w6..w17, w19..w23).
    e(f"ldr w27, [sp, #{F_STEPS}]")

    L.append(f"{step_lbl}:")
    L.extend(emit_p11_step_body())
    e("subs w27, w27, #1")
    e(f"b.ne {step_lbl}")

    # Store 16-byte final states for scalar slots 0..2 and NEON slots 3..10 (176 B).
    for slot in range(3):
        e(f"ldp x6, x7, [sp, #{F_SC + 32 * slot + 16}]")
        e(f"stp x6, x7, [x25, #{16 * slot}]")
    L.extend(neon_store_quad16(F_MSG0, u0_slots))
    L.extend(neon_store_quad16(F_MSG1, u1_slots))

    e("add x30, x30, #352")
    e("add x25, x25, #176")
    e(f"ldr x6, [sp, #{F_GROUPS}]")
    e("subs x6, x6, #1")
    e(f"str x6, [sp, #{F_GROUPS}]")
    e(f"b.ne {group_lbl}")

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


def emit_load_slot(k, src_reg):
    """Load 32-byte chain slot from `[src_reg]` directly into lane `k` (0..2 scalar,
    3..6 NEON unit 0, 7..10 NEON unit 1) without touching any other lane."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if k < 3:
        off = F_SC + 32 * k
        e(f"ldp x9, x10, [{src_reg}, #0]")
        e(f"stp x9, x10, [sp, #{off}]")
        e(f"ldp x9, x10, [{src_reg}, #16]")
        e(f"stp x9, x10, [sp, #{off + 16}]")
    else:
        msg_base = F_MSG0 if k < 7 else F_MSG1
        j = (k - 3) if k < 7 else (k - 7)
        for w in range(0, 8, 2):
            e(f"ldp w9, w10, [{src_reg}, #{4 * w}]")
            e(f"str w9, [sp, #{msg_base + 16 * w + 4 * j}]")
            e(f"str w10, [sp, #{msg_base + 16 * (w + 1) + 4 * j}]")
    return L


def emit_store_slot16(k, dst_reg):
    """Store 16-byte final state of lane `k` directly to `[dst_reg]` without
    transposing or touching any other lane."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if k < 3:
        off = F_SC + 32 * k + 16
        e(f"ldp x9, x10, [sp, #{off}]")
        e(f"stp x9, x10, [{dst_reg}, #0]")
    else:
        msg_base = F_MSG0 if k < 7 else F_MSG1
        j = (k - 3) if k < 7 else (k - 7)
        e(f"ldr w9, [sp, #{msg_base + 64 + 4 * j}]")
        e(f"ldr w10, [sp, #{msg_base + 80 + 4 * j}]")
        e(f"stp w9, w10, [{dst_reg}, #0]")
        e(f"ldr w9, [sp, #{msg_base + 96 + 4 * j}]")
        e(f"ldr w10, [sp, #{msg_base + 112 + 4 * j}]")
        e(f"stp w9, w10, [{dst_reg}, #8]")
    return L


def emit_extract_slot_to_sc(k, dst_ptr_reg):
    """Copy full 32-byte state `[prefix12 || cur_step || state16]` of lane `k`
    into scalar slot at `[dst_ptr_reg]` for Phase 2/3 tail draining."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    if k < 3:
        off = F_SC + 32 * k
        for w in range(0, 8, 2):
            e(f"ldp w9, w10, [sp, #{off + 4 * w}]")
            e(f"stp w9, w10, [{dst_ptr_reg}, #{4 * w}]")
    else:
        msg_base = F_MSG0 if k < 7 else F_MSG1
        j = (k - 3) if k < 7 else (k - 7)
        for w in range(0, 8, 2):
            e(f"ldr w9, [sp, #{msg_base + 16 * w + 4 * j}]")
            e(f"ldr w10, [sp, #{msg_base + 16 * (w + 1) + 4 * j}]")
            e(f"stp w9, w10, [{dst_ptr_reg}, #{4 * w}]")
    return L


def emit_p11_step_body():
    """Emit one 11-lane (8 NEON + 3 scalar) fused step updating F_SC[0..3],
    F_MSG0, and F_MSG1 in place. Uses v0..v30, w6..w17, w19..w23; leaves
    x0..x5, x24..x30 and q31 untouched."""
    L = []
    e = lambda inst: L.append(f"    {inst}")
    for i in range(8):
        e(f"ldr w6, [x26, #{4 * i}]")
        e(f"dup v{i}.4s, w6")
        e(f"mov v{16 + i}.16b, v{i}.16b")
    for i in range(4):
        e(f"ldr w6, [sp, #{F_IVT + 4 * i}]")
        e(f"dup v{8 + i}.4s, w6")
        e(f"mov v{24 + i}.16b, v{8 + i}.16b")
    e("movi v12.4s, #0")
    e("movi v13.4s, #0")
    e("mov w6, #32")
    e("dup v14.4s, w6")
    e("dup v15.4s, w28")
    e(f"stp q12, q13, [sp, #{F_DSPILL}]")
    e(f"stp q14, q15, [sp, #{F_DSPILL + 32}]")

    neon_stream = []
    for r in range(7):
        sched = SCHEDULE[r]
        for quads, base in ((COLS, 0), (DIAGS, 8)):
            neon_stream.extend(neon_quad_half_step(0, False, quads, sched, base, F_MSG0))
            neon_stream.extend(neon_quad_half_step(16, True, quads, sched, base, F_MSG1))

    scalar_stream = []
    for s in range(3):
        scalar_stream.extend(scalar_one_step(s))

    L.extend(interleave(neon_stream, scalar_stream))

    for i in range(4):
        e(f"eor v{i}.16b, v{i}.16b, v{8 + i}.16b")
    e(f"stp q0, q1, [sp, #{F_MSG0 + 64}]")
    e(f"stp q2, q3, [sp, #{F_MSG0 + 96}]")
    e(f"ldr q28, [sp, #{F_MSG0 + 48}]")
    e(f"ldr q29, [sp, #{F_ONE}]")
    e("add v28.4s, v28.4s, v29.4s")
    e(f"str q28, [sp, #{F_MSG0 + 48}]")

    for i in range(4):
        e(f"eor v{16 + i}.16b, v{16 + i}.16b, v{24 + i}.16b")
    e(f"stp q16, q17, [sp, #{F_MSG1 + 64}]")
    e(f"stp q18, q19, [sp, #{F_MSG1 + 96}]")
    e(f"ldr q28, [sp, #{F_MSG1 + 48}]")
    e("add v28.4s, v28.4s, v29.4s")
    e(f"str q28, [sp, #{F_MSG1 + 48}]")

    # Guard the varlen kernel's load-bearing register contract: emit_p11_step_body
    # must never write x0..x5 / w0..w5, x18 / w18, x24..x30 / w24..w30, or v31/q31.
    forbidden = {f"{p}{r}" for p in ("x", "w") for r in (*range(6), 18, *range(24, 31))} | {"v31", "q31", "d31"}
    for line in L:
        parts = line.strip().split(None, 1)
        if not parts or parts[0] in ("stp", "str"):
            continue
        dst = parts[1].split(",")[0].strip().split(".")[0]
        assert dst not in forbidden, f"emit_p11_step_body clobbered pinned register {dst}: {line}"
    return L


def emit_varlen_kernel(name):
    """Single-entry continuous-refill 11-lane NEON+scalar varlen chain kernel."""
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

    e(f"sub sp, sp, #{V_FRAME}")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"stp x{r}, x{r + 1}, [sp, #{F_X19 + 16 * i}]")
    e(f"add x29, sp, #{F_X19 + 16 * 5}")
    for i, r in enumerate(range(8, 16, 2)):
        e(f"stp d{r}, d{r + 1}, [sp, #{F_D8 + 16 * i}]")

    # Pinned across the entire kernel:
    #   x0 = init, x1 = steps, x2 = order_ptr, x3 = nz,
    #   x4 = next_cur, x5 = active_cnt, x25 = out, x26 = key, w28 = flags.
    e("mov x26, x4")
    e("mov w28, w5")
    e("mov x25, x6")

    for i in range(0, 4, 2):
        e(f"mov w6, #{IV[i] & 0xffff}")
        e(f"movk w6, #{IV[i] >> 16}, lsl #16")
        e(f"mov w7, #{IV[i + 1] & 0xffff}")
        e(f"movk w7, #{IV[i + 1] >> 16}, lsl #16")
        e(f"stp w6, w7, [sp, #{F_IVT + 4 * i}]")

    # Optional in-assembly pure-integer counting sort when order == NULL
    # (N <= 128, every steps[i] <= 64). Copies st == 0 directly to out and
    # builds descending LPT order in [sp, #V_ORD].
    e(f"cbnz x2, {p}_have_order")
    e(f"add x14, sp, #{V_CNT}")
    e("mov x7, #0")
    L.append(f"{p}_zcnt:")
    e("str wzr, [x14, x7, lsl #2]")
    e("add x7, x7, #1")
    e("cmp x7, #65")
    e(f"b.lo {p}_zcnt")

    # Pass 1: copy st == 0 outputs and histogram nonzeros into V_CNT[1..=64].
    e("mov x7, #0")
    L.append(f"{p}_c1:")
    e("ldr w8, [x1, x7, lsl #2]")
    e(f"cbnz w8, {p}_c1_nz")
    e("add x9, x0, x7, lsl #5")
    e("ldp x10, x11, [x9, #16]")
    e("add x12, x25, x7, lsl #4")
    e("stp x10, x11, [x12, #0]")
    e(f"b {p}_c1_next")
    L.append(f"{p}_c1_nz:")
    e("ldr w9, [x14, x8, lsl #2]")
    e("add w9, w9, #1")
    e("str w9, [x14, x8, lsl #2]")
    L.append(f"{p}_c1_next:")
    e("add x7, x7, #1")
    e("cmp x7, x3")
    e(f"b.lo {p}_c1")

    # Pass 2: descending prefix sums (s = 64 down to 1) -> x13 = nz.
    e("mov w13, #0")
    e("mov x7, #64")
    L.append(f"{p}_c2:")
    e("ldr w8, [x14, x7, lsl #2]")
    e("str w13, [x14, x7, lsl #2]")
    e("add w13, w13, w8")
    e("subs x7, x7, #1")
    e(f"b.ne {p}_c2")
    e(f"cbz w13, {p}_epilogue")

    # Pass 3: scatter indices into descending LPT order at [sp, #V_ORD].
    e(f"add x15, sp, #{V_ORD}")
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
    # Direct scalar fast paths when nz == 1 or nz == 2 (skip NEON setup).
    e("cmp x3, #2")
    e(f"b.hi {p}_init_p11")
    e("ldr x7, [x2, #0]")
    e(f"str x7, [sp, #{V_IDX}]")
    e("ldr w6, [x1, x7, lsl #2]")
    e(f"str w6, [sp, #{V_REM}]")
    e("add x8, x0, x7, lsl #5")
    L.extend(emit_load_slot(0, "x8"))
    e("cmp x3, #1")
    e(f"b.eq {p}_phase3")
    e("ldr x7, [x2, #8]")
    e(f"str x7, [sp, #{V_IDX + 8}]")
    e("ldr w6, [x1, x7, lsl #2]")
    e(f"str w6, [sp, #{V_REM + 4}]")
    e("add x8, x0, x7, lsl #5")
    L.extend(emit_load_slot(1, "x8"))
    e(f"b {p}_phase2")

    # Set up NEON constants and fill initial min(nz, 11) lanes directly in place.
    L.append(f"{p}_init_p11:")
    lo = sum(ROT8_TABLE[i] << (8 * i) for i in range(8))
    hi = sum(ROT8_TABLE[8 + i] << (8 * i) for i in range(8))
    for reg, val in (("x6", lo), ("x7", hi)):
        e(f"mov {reg}, #{val & 0xffff}")
        for sh in range(1, 4):
            e(f"movk {reg}, #{(val >> (16 * sh)) & 0xffff}, lsl #{16 * sh}")
    e(f"stp x6, x7, [sp, #{F_ROT8}]")
    e(f"ldr q31, [sp, #{F_ROT8}]")
    e("mov w6, #1")
    e("dup v0.4s, w6")
    e(f"str q0, [sp, #{F_ONE}]")

    # Zero V_REM[0..12] (48 B). When nz < 11, also zero F_MSG0..F_MSG1 (256 B)
    # so inactive NEON lanes hold deterministic zeros (never uninitialized stack).
    e(f"add x14, sp, #{V_REM}")
    for off in (0, 16, 32):
        e(f"stp xzr, xzr, [x14, #{off}]")
    e("cmp x3, #11")
    e(f"b.hs {p}_load_init")
    e("movi v0.4s, #0")
    for off in range(0, 256, 32):
        e(f"stp q0, q0, [sp, #{F_MSG0 + off}]")
    L.append(f"{p}_load_init:")

    e("mov x4, #0")
    for k in range(11):
        if k >= 3:
            e("cmp x4, x3")
            e(f"b.hs {p}_init_done")
        e("ldr x7, [x2, x4, lsl #3]")
        e("add x4, x4, #1")
        e(f"str x7, [sp, #{V_IDX + 8 * k}]")
        e("ldr w6, [x1, x7, lsl #2]")
        e(f"str w6, [sp, #{V_REM + 4 * k}]")
        e("add x8, x0, x7, lsl #5")
        L.extend(emit_load_slot(k, "x8"))
    L.append(f"{p}_init_done:")
    e("mov x5, x4")

    # Phase 1: continuous-refill 11-lane loop while active_cnt >= 3.
    L.append(f"{p}_phase1:")
    e("mov w27, #-1")
    for k in range(11):
        e(f"ldr w6, [sp, #{V_REM + 4 * k}]")
        e("cmp w6, #0")
        e("csel w7, w27, w6, eq")
        e("cmp w7, w27")
        e("csel w27, w7, w27, lo")
    e("mov w24, w27")

    L.append(f"{p}_p1_step:")
    L.extend(emit_p11_step_body())
    e("subs w27, w27, #1")
    e(f"b.ne {p}_p1_step")

    # Subtract burst length w24 from each active lane; store finished outputs
    # and refill in place without touching still-active lanes.
    for k in range(11):
        e(f"ldr w6, [sp, #{V_REM + 4 * k}]")
        e(f"cbz w6, {p}_refill_{k}_done")
        e("subs w6, w6, w24")
        e(f"str w6, [sp, #{V_REM + 4 * k}]")
        e(f"b.ne {p}_refill_{k}_done")
        e(f"ldr x7, [sp, #{V_IDX + 8 * k}]")
        e("add x8, x25, x7, lsl #4")
        L.extend(emit_store_slot16(k, "x8"))
        e("cmp x4, x3")
        e(f"b.hs {p}_refill_{k}_idle")
        e("ldr x7, [x2, x4, lsl #3]")
        e("add x4, x4, #1")
        e(f"str x7, [sp, #{V_IDX + 8 * k}]")
        e("ldr w6, [x1, x7, lsl #2]")
        e(f"str w6, [sp, #{V_REM + 4 * k}]")
        e("add x8, x0, x7, lsl #5")
        L.extend(emit_load_slot(k, "x8"))
        e(f"b {p}_refill_{k}_done")
        L.append(f"{p}_refill_{k}_idle:")
        e("sub x5, x5, #1")
        L.append(f"{p}_refill_{k}_done:")

    e("cmp x5, #3")
    e(f"b.hs {p}_phase1")
    e(f"cbz x5, {p}_epilogue")

    # Compact the 1 or 2 remaining active chains into scalar slots 0..(active-1).
    # Scanning k = 0..11 in ascending order maintains dst <= k so no unread active
    # slot is ever overwritten.
    e("mov x12, sp")
    e("mov x13, #0")
    e(f"add x14, sp, #{V_REM}")
    e(f"add x15, sp, #{V_IDX}")
    for k in range(11):
        e(f"ldr w6, [sp, #{V_REM + 4 * k}]")
        e(f"cbz w6, {p}_cmp_{k}_done")
        e(f"ldr x7, [sp, #{V_IDX + 8 * k}]")
        e("str w6, [x14, x13, lsl #2]")
        e("str x7, [x15, x13, lsl #3]")
        e("add x8, x12, x13, lsl #5")
        L.extend(emit_extract_slot_to_sc(k, "x8"))
        e("add x13, x13, #1")
        L.append(f"{p}_cmp_{k}_done:")

    e("cmp x5, #1")
    e(f"b.eq {p}_phase3")

    # Phase 2: 2-chain interleaved scalar drain (74.9 ns/step on M6, 147 ns on AmpereOne).
    L.append(f"{p}_phase2:")
    e(f"ldr w6, [sp, #{V_REM}]")
    e(f"ldr w7, [sp, #{V_REM + 4}]")
    e("cmp w6, w7")
    e("csel w27, w6, w7, lo")
    e("mov w24, w27")
    L.append(f"{p}_p2_step:")
    L.extend(scalar_one_step(0))
    L.extend(scalar_one_step(1))
    e("subs w27, w27, #1")
    e(f"b.ne {p}_p2_step")

    e(f"ldr w6, [sp, #{V_REM}]")
    e("subs w6, w6, w24")
    e(f"str w6, [sp, #{V_REM}]")
    e(f"b.ne {p}_p2_chk1")
    e(f"ldr x7, [sp, #{V_IDX}]")
    e("add x8, x25, x7, lsl #4")
    L.extend(emit_store_slot16(0, "x8"))

    L.append(f"{p}_p2_chk1:")
    e(f"ldr w7, [sp, #{V_REM + 4}]")
    e("subs w7, w7, w24")
    e(f"str w7, [sp, #{V_REM + 4}]")
    e(f"b.ne {p}_p2_keep1")
    e(f"ldr x8, [sp, #{V_IDX + 8}]")
    e("add x8, x25, x8, lsl #4")
    L.extend(emit_store_slot16(1, "x8"))
    # Slot 1 finished: if slot 0 also finished we are done; otherwise slot 0 drains in phase 3.
    e(f"cbz w6, {p}_epilogue")
    e(f"b {p}_phase3")

    L.append(f"{p}_p2_keep1:")
    # Slot 0 finished (w6 == 0) while slot 1 remains (w7 > 0): move slot 1 -> slot 0.
    e(f"str w7, [sp, #{V_REM}]")
    e(f"ldr x8, [sp, #{V_IDX + 8}]")
    e(f"str x8, [sp, #{V_IDX}]")
    for w in range(0, 8, 2):
        e(f"ldp w9, w10, [sp, #{F_SC + 32 + 4 * w}]")
        e(f"stp w9, w10, [sp, #{F_SC + 4 * w}]")

    # Phase 3: 1-chain scalar drain.
    L.append(f"{p}_phase3:")
    e(f"ldr w27, [sp, #{V_REM}]")
    L.append(f"{p}_p3_step:")
    L.extend(scalar_one_step(0))
    e("subs w27, w27, #1")
    e(f"b.ne {p}_p3_step")
    e(f"ldr x7, [sp, #{V_IDX}]")
    e("add x8, x25, x7, lsl #4")
    L.extend(emit_store_slot16(0, "x8"))

    L.append(f"{p}_epilogue:")
    for i, r in enumerate(range(8, 16, 2)):
        e(f"ldp d{r}, d{r + 1}, [sp, #{F_D8 + 16 * i}]")
    for i, r in enumerate(range(19, 31, 2)):
        e(f"ldp x{r}, x{r + 1}, [sp, #{F_X19 + 16 * i}]")
    e(f"add sp, sp, #{V_FRAME}")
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
        emit_kernel("blake3_servil_neon_p11_chain32_trunc16"),
        emit_varlen_kernel("blake3_servil_neon_p11_chain32_varlen_trunc16"),
        '#if defined(__ELF__) && defined(__linux__)\n.section .note.GNU-stack,"",@progbits\n#endif',
    ]
    print("\n\n".join(parts))


if __name__ == "__main__":
    main()
