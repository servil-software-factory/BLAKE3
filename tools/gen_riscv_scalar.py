#!/usr/bin/env python3
"""Generate c/blake3_scalar_riscv64.S: the RISC-V Tier 2 scalar BLAKE3
compression cores (#598, #597).

Two straight-line functions (no branches):
  void blake3_servil_compress16_riscv64(const uint32_t cv[8],
      const uint8_t block[64], uint8_t block_len, uint64_t counter,
      uint8_t flags, uint32_t out[16]);
  void blake3_servil_compress16_riscv64_zbb(const uint32_t cv[8],
      const uint8_t block[64], uint8_t block_len, uint64_t counter,
      uint8_t flags, uint32_t out[16]);

State words are held as sign-extended 32-bit values (every operation used —
`addw`, `xor`, `srliw`, `slliw`, `or`, and Zbb `roriw` — preserves that
representation). Message words are assembled from bytes once into stack slots,
then loaded in each round's permuted order. The baseline variant uses pure
RV64I; the `_zbb` variant replaces each 3-instruction 32-bit rotate with a
single Zbb `roriw` instruction (-448 instructions / -41.8% per compression).
"""

PERM = [2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8]
IV = [0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19]

# State registers v0..v15.
V = ["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11", "t0", "t1", "t2", "t3", "t4"]
MX, MY, ROT = "t5", "t6", "a6"
MSG_OFF = 96  # stack offset of the 16 message words (frame is 160 bytes)


def emit_const32(out, reg, val):
    """Emit concrete RV64I `lui` + `addiw` loading sign-extended 32-bit `val`
    into `reg`, avoiding assembler-dependent `li` pseudo-op expansion (#633).
    Using `addiw` (rather than `addi`) is sound for all 2^32 values including
    the `0x7ffff800..=0x7fffffff` carry-into-bit-31 boundary."""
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


def emit_rotr32(out, dst, n, use_zbb):
    if use_zbb:
        out.append(f"        roriw {dst}, {dst}, {n}")
    else:
        out.append(f"        srliw {ROT}, {dst}, {n}")
        out.append(f"        slliw {dst}, {dst}, {32 - n}")
        out.append(f"        or {dst}, {dst}, {ROT}")


def g(out, a, b, c, d, mx_word, my_word, use_zbb):
    va, vb, vc, vd = V[a], V[b], V[c], V[d]
    out.append(f"        lw {MX}, {MSG_OFF + 4 * mx_word}(sp)")
    out.append(f"        lw {MY}, {MSG_OFF + 4 * my_word}(sp)")
    out.append(f"        addw {va}, {va}, {vb}")
    out.append(f"        addw {va}, {va}, {MX}")
    out.append(f"        xor {vd}, {vd}, {va}")
    emit_rotr32(out, vd, 16, use_zbb)
    out.append(f"        addw {vc}, {vc}, {vd}")
    out.append(f"        xor {vb}, {vb}, {vc}")
    emit_rotr32(out, vb, 12, use_zbb)
    out.append(f"        addw {va}, {va}, {vb}")
    out.append(f"        addw {va}, {va}, {MY}")
    out.append(f"        xor {vd}, {vd}, {va}")
    emit_rotr32(out, vd, 8, use_zbb)
    out.append(f"        addw {vc}, {vc}, {vd}")
    out.append(f"        xor {vb}, {vb}, {vc}")
    emit_rotr32(out, vb, 7, use_zbb)


def emit_compress16(out, sym_name, use_zbb):
    if use_zbb:
        out.append("")
        out.append(".option push")
        out.append(".option arch, +zbb")
    out.append(f".global {sym_name}")
    out.append(f".global _{sym_name}")
    out.append(f".global {sym_name}_end")
    out.append(f".global _{sym_name}_end")
    out.append(f"{sym_name}:")
    out.append(f"_{sym_name}:")
    out.append("        addi sp, sp, -160")
    for i, r in enumerate(["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11"]):
        out.append(f"        sd {r}, {8 * i}(sp)")
    # Assemble the 16 message words from bytes into stack slots.
    for i in range(16):
        base = 4 * i
        out.append(f"        lbu {MX}, {base}(a1)")
        out.append(f"        lbu {MY}, {base + 1}(a1)")
        out.append(f"        slli {MY}, {MY}, 8")
        out.append(f"        or {MX}, {MX}, {MY}")
        out.append(f"        lbu {MY}, {base + 2}(a1)")
        out.append(f"        slli {MY}, {MY}, 16")
        out.append(f"        or {MX}, {MX}, {MY}")
        out.append(f"        lbu {MY}, {base + 3}(a1)")
        out.append(f"        slli {MY}, {MY}, 24")
        out.append(f"        or {MX}, {MX}, {MY}")
        out.append(f"        sw {MX}, {MSG_OFF + 4 * i}(sp)")
    # Load the chaining value into v0..v7.
    for i in range(8):
        out.append(f"        lw {V[i]}, {4 * i}(a0)")
    # v8..v11 = IV[0..4] (concrete lui+addiw so proved bytes do not vary by LLVM version, #633).
    for i in range(4):
        emit_const32(out, V[8 + i], IV[i])
    # v12 = counter low, v13 = counter high (sign-extended 32-bit words).
    out.append(f"        slliw {V[12]}, a3, 0")
    out.append(f"        srli {V[13]}, a3, 32")
    out.append(f"        slliw {V[13]}, {V[13]}, 0")
    # v14 = block_len, v15 = flags.
    out.append(f"        andi {V[14]}, a2, 0xff")
    out.append(f"        andi {V[15]}, a4, 0xff")
    # Seven rounds.
    sched = schedules()
    cols = [(0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15)]
    diags = [(0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14)]
    for r in range(7):
        s = sched[r]
        for (a, b, c, d), (mx, my) in zip(cols, [(s[0], s[1]), (s[2], s[3]), (s[4], s[5]), (s[6], s[7])]):
            g(out, a, b, c, d, mx, my, use_zbb)
        for (a, b, c, d), (mx, my) in zip(diags, [(s[8], s[9]), (s[10], s[11]), (s[12], s[13]), (s[14], s[15])]):
            g(out, a, b, c, d, mx, my, use_zbb)
    # Output: out[i] = v[i] ^ v[i+8]; out[i+8] = v[i+8] ^ cv[i].
    for i in range(8):
        out.append(f"        xor {V[i]}, {V[i]}, {V[8 + i]}")
        out.append(f"        sw {V[i]}, {4 * i}(a5)")
    for i in range(8):
        out.append(f"        lw {MX}, {4 * i}(a0)")
        out.append(f"        xor {V[8 + i]}, {V[8 + i]}, {MX}")
        out.append(f"        sw {V[8 + i]}, {32 + 4 * i}(a5)")
    for i, r in enumerate(["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11"]):
        out.append(f"        ld {r}, {8 * i}(sp)")
    out.append("        addi sp, sp, 160")
    out.append("        ret")
    out.append(f"{sym_name}_end:")
    out.append(f"_{sym_name}_end:")
    if use_zbb:
        out.append(".option pop")


def main():
    out = []
    out.append("// RISC-V Tier 2 scalar BLAKE3 compression cores (#598, #597).")
    out.append("// Generated by tools/gen_riscv_scalar.py; edit the generator, not this file.")
    out.append("//")
    out.append("// void blake3_servil_compress16_riscv64(const uint32_t cv[8],")
    out.append("//     const uint8_t block[64], uint8_t block_len, uint64_t counter,")
    out.append("//     uint8_t flags, uint32_t out[16]);")
    out.append("// void blake3_servil_compress16_riscv64_zbb(...); // Zbb roriw rotates")
    out.append("// Straight-line RV64I / RV64I+Zbb: state in registers as sign-extended")
    out.append("// 32-bit words; message assembled from bytes into stack slots once.")
    out.append("")
    out.append(".option norvc")
    out.append(".option norelax")
    out.append(".text")
    out.append("")
    emit_compress16(out, "blake3_servil_compress16_riscv64", use_zbb=False)
    emit_compress16(out, "blake3_servil_compress16_riscv64_zbb", use_zbb=True)
    print("\n".join(out))


if __name__ == "__main__":
    main()
