#!/usr/bin/env python3
"""Generate c/blake3_rvv_riscv64.S: RISC-V Tier 2 RVV 1.0 (Zve32x + optional
Zvkb) multi-lane BLAKE3 compression and fused 32-byte hash-chain kernels (#631).

Pure 32-bit integer vectors (Zve32x, SEW=32, LMUL=1, zero floating-point
vector instructions) — vector-length agnostic across VLEN >= 128 (4 lanes at
VLEN=128, 8 lanes at VLEN=256, up to 16 lanes at VLEN>=512).

Seven functions (all zero-stack, zero-callee-saved, concrete instructions only,
no assembler-dependent `li` pseudo-op):

1. size_t blake3_servil_rvv_vlenb(void);
   Returns hardware VLEN in bytes (`csrr a0, vlenb`).

2. size_t blake3_servil_compress_rvv_zve32x(
       uint32_t *cv_soa, const uint32_t *msg_soa,
       const uint32_t *meta_soa, size_t vl);
3. size_t blake3_servil_compress_rvv_zvkb(...);
   Compresses `vl` independent 64-byte blocks in parallel. Each SoA buffer has
   fixed 64-byte (16 x u32) row stride: `cv_soa` is 8 rows (in/out), `msg_soa`
   is 16 rows (read-only), `meta_soa` is 4 rows (`[ctr_lo, ctr_hi, blen, flags]`,
   read-only). Fail-closed: if `vl == 0` or `vl > VLEN/32`, returns 0 without
   accessing memory; otherwise updates `cv_soa[0..8][0..vl]` and returns `vl`.

4. size_t blake3_servil_chain32_rvv_zve32x(
       const uint32_t key[8], uint32_t *msg_soa,
       uint32_t root_flags, size_t vl, uint32_t steps);
5. size_t blake3_servil_chain32_rvv_zvkb(...);
   Advances `vl` independent 32-byte BLINCS hash chains (`[prefix12 || step ||
   state16]`, 8 rows x 64-byte stride in `msg_soa`) for `steps` iterations
   entirely in vector registers (`m8..m15 == 0` pruned at codegen time), writing
   each lane's final 16-byte state back to `msg_soa[4..8][0..vl]`. Fail-closed:
   returns 0 without accessing memory if `vl == 0` or `vl > VLEN/32`; returns
   `vl` on success (touching no memory if `steps == 0`).

6. size_t blake3_servil_xof_rvv_zve32x(
       const uint32_t cv[8], const uint32_t msg[16],
       const uint32_t *meta_soa, uint32_t *out_soa, size_t vl);
7. size_t blake3_servil_xof_rvv_zvkb(...);
   Produces `vl` full 16-word (64-byte) extended-output blocks in parallel for
   one shared `(cv[8], msg[16])` and per-lane metadata `meta_soa[0..4]`
   (`[ctr_lo, ctr_hi, blen, flags]`), writing `out_soa[0..16][0..vl]` (16 rows x
   64-byte stride). Fail-closed: if `vl == 0` or `vl > VLEN/32`, returns 0
   without accessing memory; otherwise writes `out_soa[0..16][0..vl]` and
   returns `vl`.
"""

PERM = [2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8]
IV = [0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A]
COLS = [(0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15)]
DIAGS = [(0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14)]
ROW_STRIDE = 64  # 16 u32 lanes per SoA row


def emit_const32(out, reg, val):
    """Emit concrete RV64I `lui` + `addiw` loading sign-extended 32-bit `val`
    into `reg`, avoiding assembler-dependent `li` pseudo-op expansion (#633)."""
    lo = val & 0xFFF
    if lo >= 0x800:
        lo -= 0x1000
    hi = ((val - lo) >> 12) & 0xFFFFF
    out.append(f"        lui {reg}, 0x{hi:x}")
    if lo != 0:
        lo_s = f"-0x{-lo:x}" if lo < 0 else f"0x{lo:x}"
        out.append(f"        addiw {reg}, {reg}, {lo_s}")


def schedules():
    sched = [list(range(16))]
    for _ in range(6):
        prev = sched[-1]
        sched.append([prev[PERM[i]] for i in range(16)])
    return sched


def emit_rot32(out, vreg, n, zvkb):
    if zvkb:
        out.append(f"        vror.vi {vreg}, {vreg}, {n}")
    else:
        out.append(f"        vsrl.vi v31, {vreg}, {n}")
        out.append(f"        vsll.vi {vreg}, {vreg}, {32 - n}")
        out.append(f"        vor.vv {vreg}, {vreg}, v31")


def emit_add_msg(out, va, m_idx, zvkb, active_words, m15_ptr_reg=None, m15_val_reg=None):
    if m_idx >= active_words:
        return
    if m_idx == 15 and not zvkb:
        if m15_val_reg is not None:
            out.append(f"        vmv.v.x v31, {m15_val_reg}")
        else:
            assert m15_ptr_reg is not None
            out.append(f"        vle32.v v31, ({m15_ptr_reg})")
        out.append(f"        vadd.vv {va}, {va}, v31")
    else:
        out.append(f"        vadd.vv {va}, {va}, v{16 + m_idx}")


def emit_g(out, a, b, c, d, mx, my, zvkb, active_words, m15_ptr_reg=None, m15_val_reg=None):
    va, vb, vc, vd = f"v{a}", f"v{b}", f"v{c}", f"v{d}"
    out.append(f"        vadd.vv {va}, {va}, {vb}")
    emit_add_msg(out, va, mx, zvkb, active_words, m15_ptr_reg, m15_val_reg)
    out.append(f"        vxor.vv {vd}, {vd}, {va}")
    emit_rot32(out, vd, 16, zvkb)
    out.append(f"        vadd.vv {vc}, {vc}, {vd}")
    out.append(f"        vxor.vv {vb}, {vb}, {vc}")
    emit_rot32(out, vb, 12, zvkb)
    out.append(f"        vadd.vv {va}, {va}, {vb}")
    emit_add_msg(out, va, my, zvkb, active_words, m15_ptr_reg, m15_val_reg)
    out.append(f"        vxor.vv {vd}, {vd}, {va}")
    emit_rot32(out, vd, 8, zvkb)
    out.append(f"        vadd.vv {vc}, {vc}, {vd}")
    out.append(f"        vxor.vv {vb}, {vb}, {vc}")
    emit_rot32(out, vb, 7, zvkb)


def emit_vlenb(out):
    name = "blake3_servil_rvv_vlenb"
    out.append(".option push")
    out.append(".option norvc")
    out.append(".option norelax")
    out.append(".option arch, +zve32x")
    out.append(f".global {name}")
    out.append(f".global _{name}")
    out.append(f".global {name}_end")
    out.append(f".global _{name}_end")
    out.append(f"{name}:")
    out.append(f"_{name}:")
    out.append("        csrr a0, vlenb")
    out.append("        ret")
    out.append(f"{name}_end:")
    out.append(f"_{name}_end:")
    out.append(".option pop")
    out.append("")


def emit_compress(out, zvkb):
    suffix = "zvkb" if zvkb else "zve32x"
    name = f"blake3_servil_compress_rvv_{suffix}"
    arch = "+zve32x, +zvkb" if zvkb else "+zve32x"
    fail_lbl = f".L_{name}_fail"
    ok_lbl = f".L_{name}_ok"

    out.append(".option push")
    out.append(".option norvc")
    out.append(".option norelax")
    out.append(f".option arch, {arch}")
    out.append(f".global {name}")
    out.append(f".global _{name}")
    out.append(f".global {name}_end")
    out.append(f".global _{name}_end")
    out.append(f"{name}:")
    out.append(f"_{name}:")
    # Fail-closed VLA guard placed locally (< 16 B) so branches never relax
    # across LLVM versions: require 1 <= a3 <= VLMAX (VLEN/32).
    out.append("        vsetvli t0, a3, e32, m1, ta, ma")
    out.append(f"        beq t0, zero, {fail_lbl}")
    out.append(f"        beq t0, a3, {ok_lbl}")
    out.append(f"{fail_lbl}:")
    out.append("        addi a0, zero, 0")
    out.append("        ret")
    out.append(f"{ok_lbl}:")
    # Load chaining values cv_soa[0..8] -> v0..v7.
    out.append("        addi t1, a0, 0")
    for i in range(8):
        out.append(f"        vle32.v v{i}, (t1)")
        if i < 7:
            out.append(f"        addi t1, t1, {ROW_STRIDE}")
    # Load IV[0..4] -> v8..v11.
    for i in range(4):
        emit_const32(out, "t2", IV[i])
        out.append(f"        vmv.v.x v{8 + i}, t2")
    # Load meta_soa[0..4] -> v12..v15.
    out.append("        addi t1, a2, 0")
    for i in range(4):
        out.append(f"        vle32.v v{12 + i}, (t1)")
        if i < 3:
            out.append(f"        addi t1, t1, {ROW_STRIDE}")
    # Load msg_soa[0..15] -> v16..v30 (and v31 for Zvkb; for Zve32x t1 stays at &msg_soa[15]).
    out.append("        addi t1, a1, 0")
    for i in range(15):
        out.append(f"        vle32.v v{16 + i}, (t1)")
        out.append(f"        addi t1, t1, {ROW_STRIDE}")
    if zvkb:
        out.append("        vle32.v v31, (t1)")
    # Seven rounds.
    sched = schedules()
    for r in range(7):
        s = sched[r]
        for (a, b, c, d), (mx, my) in zip(COLS, [(s[0], s[1]), (s[2], s[3]), (s[4], s[5]), (s[6], s[7])]):
            emit_g(out, a, b, c, d, mx, my, zvkb=zvkb, active_words=16, m15_ptr_reg="t1")
        for (a, b, c, d), (mx, my) in zip(DIAGS, [(s[8], s[9]), (s[10], s[11]), (s[12], s[13]), (s[14], s[15])]):
            emit_g(out, a, b, c, d, mx, my, zvkb=zvkb, active_words=16, m15_ptr_reg="t1")
    # Output cv_soa[i] = v[i] ^ v[i+8] for i in 0..8.
    out.append("        addi t1, a0, 0")
    for i in range(8):
        out.append(f"        vxor.vv v{i}, v{i}, v{8 + i}")
        out.append(f"        vse32.v v{i}, (t1)")
        if i < 7:
            out.append(f"        addi t1, t1, {ROW_STRIDE}")
    out.append("        addi a0, t0, 0")
    out.append("        ret")
    out.append(f"{name}_end:")
    out.append(f"_{name}_end:")
    out.append(".option pop")
    out.append("")


def emit_chain32(out, zvkb):
    suffix = "zvkb" if zvkb else "zve32x"
    name = f"blake3_servil_chain32_rvv_{suffix}"
    arch = "+zve32x, +zvkb" if zvkb else "+zve32x"
    step_lbl = f".L_{name}_step"
    after_lbl = f".L_{name}_after"
    vl_ok_lbl = f".L_{name}_vl_ok"
    run_lbl = f".L_{name}_run"
    fail_lbl = f".L_{name}_fail"

    out.append(".option push")
    out.append(".option norvc")
    out.append(".option norelax")
    out.append(f".option arch, {arch}")
    out.append(f".global {name}")
    out.append(f".global _{name}")
    out.append(f".global {name}_end")
    out.append(f".global _{name}_end")
    out.append(f"{name}:")
    out.append(f"_{name}:")
    # Fail-closed VLA guard placed locally (< 16 B): require 1 <= a3 <= VLMAX.
    out.append("        vsetvli t0, a3, e32, m1, ta, ma")
    out.append(f"        beq t0, zero, {fail_lbl}")
    out.append(f"        beq t0, a3, {vl_ok_lbl}")
    out.append(f"{fail_lbl}:")
    out.append("        addi a0, zero, 0")
    out.append("        ret")
    out.append(f"{vl_ok_lbl}:")
    # Zero-extend 32-bit steps argument (RV64 ABI hygiene).
    out.append("        slli a4, a4, 32")
    out.append("        srli a4, a4, 32")
    out.append(f"        bne a4, zero, {run_lbl}")
    out.append("        addi a0, t0, 0")
    out.append("        ret")
    out.append(f"{run_lbl}:")
    # Load 8 active message rows msg_soa[0..8] -> v16..v23.
    out.append("        addi t1, a1, 0")
    for i in range(8):
        out.append(f"        vle32.v v{16 + i}, (t1)")
        if i < 7:
            out.append(f"        addi t1, t1, {ROW_STRIDE}")
    # Load and splat key[0..7] -> v24..v30; key[7] -> v31 (Zvkb) or t2 (Zve32x).
    for i in range(7):
        out.append(f"        lw t2, {4 * i}(a0)")
        out.append(f"        vmv.v.x v{24 + i}, t2")
    out.append("        lw t2, 28(a0)")
    if zvkb:
        out.append("        vmv.v.x v31, t2")
    # Preload IV[0..4] in t3..t6, block_len=32 in a5, flags in a6.
    for reg, iv_val in zip(("t3", "t4", "t5", "t6"), IV):
        emit_const32(out, reg, iv_val)
    out.append("        addi a5, zero, 32")
    out.append("        andi a6, a2, 0xff")

    out.append(f"{step_lbl}:")
    for i in range(7):
        out.append(f"        vmv.v.v v{i}, v{24 + i}")
    if zvkb:
        out.append("        vmv.v.v v7, v31")
    else:
        out.append("        vmv.v.x v7, t2")
    out.append("        vmv.v.x v8, t3")
    out.append("        vmv.v.x v9, t4")
    out.append("        vmv.v.x v10, t5")
    out.append("        vmv.v.x v11, t6")
    out.append("        vmv.v.x v12, zero")
    out.append("        vmv.v.x v13, zero")
    out.append("        vmv.v.x v14, a5")
    out.append("        vmv.v.x v15, a6")
    # Seven rounds with m8..m15 == 0 pruned at codegen time.
    sched = schedules()
    for r in range(7):
        s = sched[r]
        for (a, b, c, d), (mx, my) in zip(COLS, [(s[0], s[1]), (s[2], s[3]), (s[4], s[5]), (s[6], s[7])]):
            emit_g(out, a, b, c, d, mx, my, zvkb=zvkb, active_words=8)
        for (a, b, c, d), (mx, my) in zip(DIAGS, [(s[8], s[9]), (s[10], s[11]), (s[12], s[13]), (s[14], s[15])]):
            emit_g(out, a, b, c, d, mx, my, zvkb=zvkb, active_words=8)
    # Write next 16-byte state into v20..v23 and wrap-increment step counter v19.
    for i in range(4):
        out.append(f"        vxor.vv v{20 + i}, v{i}, v{8 + i}")
    out.append("        vadd.vi v19, v19, 1")
    out.append("        addi a4, a4, -1")
    # Local short exit + unconditional JAL back-edge (immune to +/-4 KiB branch
    # range relaxation across assembler versions).
    out.append(f"        beq a4, zero, {after_lbl}")
    out.append(f"        jal zero, {step_lbl}")

    out.append(f"{after_lbl}:")
    # Store final 16-byte state back to msg_soa[4..8].
    out.append(f"        addi t1, a1, {4 * ROW_STRIDE}")
    for i in range(4):
        out.append(f"        vse32.v v{20 + i}, (t1)")
        if i < 3:
            out.append(f"        addi t1, t1, {ROW_STRIDE}")
    out.append("        addi a0, t0, 0")
    out.append("        ret")
    out.append(f"{name}_end:")
    out.append(f"_{name}_end:")
    out.append(".option pop")
    out.append("")


def emit_xof(out, zvkb):
    suffix = "zvkb" if zvkb else "zve32x"
    name = f"blake3_servil_xof_rvv_{suffix}"
    arch = "+zve32x, +zvkb" if zvkb else "+zve32x"
    fail_lbl = f".L_{name}_fail"
    ok_lbl = f".L_{name}_ok"

    out.append(".option push")
    out.append(".option norvc")
    out.append(".option norelax")
    out.append(f".option arch, {arch}")
    out.append(f".global {name}")
    out.append(f".global _{name}")
    out.append(f".global {name}_end")
    out.append(f".global _{name}_end")
    out.append(f"{name}:")
    out.append(f"_{name}:")
    # Fail-closed VLA guard placed locally (< 16 B): require 1 <= a4 <= VLMAX.
    out.append("        vsetvli t0, a4, e32, m1, ta, ma")
    out.append(f"        beq t0, zero, {fail_lbl}")
    out.append(f"        beq t0, a4, {ok_lbl}")
    out.append(f"{fail_lbl}:")
    out.append("        addi a0, zero, 0")
    out.append("        ret")
    out.append(f"{ok_lbl}:")
    # Broadcast shared cv[0..8] -> v0..v7.
    for i in range(8):
        out.append(f"        lw t2, {4 * i}(a0)")
        out.append(f"        vmv.v.x v{i}, t2")
    # Broadcast IV[0..4] -> v8..v11.
    for i in range(4):
        emit_const32(out, "t2", IV[i])
        out.append(f"        vmv.v.x v{8 + i}, t2")
    # Load per-lane meta_soa[0..4] -> v12..v15.
    out.append("        addi t1, a2, 0")
    for i in range(4):
        out.append(f"        vle32.v v{12 + i}, (t1)")
        if i < 3:
            out.append(f"        addi t1, t1, {ROW_STRIDE}")
    # Broadcast shared msg[0..15] -> v16..v30 (and v31 for Zvkb, or scalar t3 for Zve32x).
    for i in range(15):
        out.append(f"        lw t2, {4 * i}(a1)")
        out.append(f"        vmv.v.x v{16 + i}, t2")
    if zvkb:
        out.append("        lw t2, 60(a1)")
        out.append("        vmv.v.x v31, t2")
    else:
        out.append("        lw t3, 60(a1)")
    # Seven rounds.
    sched = schedules()
    for r in range(7):
        s = sched[r]
        for (a, b, c, d), (mx, my) in zip(COLS, [(s[0], s[1]), (s[2], s[3]), (s[4], s[5]), (s[6], s[7])]):
            emit_g(out, a, b, c, d, mx, my, zvkb=zvkb, active_words=16, m15_val_reg="t3")
        for (a, b, c, d), (mx, my) in zip(DIAGS, [(s[8], s[9]), (s[10], s[11]), (s[12], s[13]), (s[14], s[15])]):
            emit_g(out, a, b, c, d, mx, my, zvkb=zvkb, active_words=16, m15_val_reg="t3")
    # Output rows 0..8: out_soa[i] = v[i] ^ v[i+8] (preserves v8..v15 for rows 8..16).
    out.append("        addi t1, a3, 0")
    for i in range(8):
        out.append(f"        vxor.vv v{i}, v{i}, v{8 + i}")
        out.append(f"        vse32.v v{i}, (t1)")
        out.append(f"        addi t1, t1, {ROW_STRIDE}")
    # Output rows 8..16: out_soa[i+8] = v[i+8] ^ cv[i] (reusing v0 as splat scratch).
    for i in range(8):
        out.append(f"        lw t2, {4 * i}(a0)")
        out.append("        vmv.v.x v0, t2")
        out.append(f"        vxor.vv v{8 + i}, v{8 + i}, v0")
        out.append(f"        vse32.v v{8 + i}, (t1)")
        if i < 7:
            out.append(f"        addi t1, t1, {ROW_STRIDE}")
    out.append("        addi a0, t0, 0")
    out.append("        ret")
    out.append(f"{name}_end:")
    out.append(f"_{name}_end:")
    out.append(".option pop")
    out.append("")


def main():
    out = [
        "// RISC-V Tier 2 RVV 1.0 (Zve32x + optional Zvkb) multi-lane BLAKE3",
        "// compression, fused 32-byte hash-chain, and XOF kernels (#631).",
        "// Generated by tools/gen_riscv_rvv.py; edit the generator, not this file.",
        "",
        ".text",
        "",
    ]
    emit_vlenb(out)
    emit_compress(out, zvkb=False)
    emit_compress(out, zvkb=True)
    emit_chain32(out, zvkb=False)
    emit_chain32(out, zvkb=True)
    emit_xof(out, zvkb=False)
    emit_xof(out, zvkb=True)
    print("\n".join(out))


if __name__ == "__main__":
    main()
