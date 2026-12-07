#!/usr/bin/env python3
"""Generate the Armv8.1-M Helium MVE 4-lane BLAKE3 compression kernel
(`c/blake3_mve_thumbv8m.S`).

Architecture & ABI:
  Target: Armv8.1-M Mainline with Integer Helium MVE (Cortex-M55 / M85 / M52).
  Signature (AAPCS32, identical on soft-float and hard-float targets):
      void blake3_servil_compress4_mve(
          uint32_t *cv4,         // r0: 8 x 4 u32 words (128 B, 4B-aligned, in/out)
          const uint32_t *msg4,  // r1: 16 x 4 u32 words (256 B, 4B-aligned, in)
          const uint32_t *meta4  // r2: 4 x 4 u32 words (64 B, 4B-aligned, in):
                                 //     [counter_lo[4], counter_hi[4],
                                 //      block_len[4],  flags[4]]
      );

  Computes four independent BLAKE3 32-byte chaining values in parallel (one per
  32-bit lane of each 128-bit Q register) and stores `v[i] ^ v[i + 8]` back
  into `cv4[i]` for `i = 0..7`.

  All inputs/outputs pass in `r0..r2` (zero VFP argument registers), no
  literal pools or `.rodata` loads are emitted (execute-only flash safe), only
  `q0..q5` and `r3` are modified (`vpush {d8-d11}` / `vpop {d8-d11}` preserves
  callee-saved `q4..q5`, leaving `r4..r11` and `q6..q7` untouched), and the
  256-byte state frame keeps `sp` 8-byte aligned throughout.

  Byte-exact against `c/blake3_mve_thumbv8m.S` (checked by CI and
  `tools/verify/long-proofs.sh`) and formally proved against BLAKE3's Lean spec
  by `tools/verify/prove_thumb.py`.
"""

IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A)
MSG_PERM = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
SCHEDULE = []
_s = list(range(16))
for _ in range(7):
    SCHEDULE.append(tuple(_s))
    _s = [_s[i] for i in MSG_PERM]

COLS = ((0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15))
DIAGS = ((0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14))


def _state_off(idx):
    return 16 * idx


def _g_pruned(out, a, b, c, d, mx, my, nwords, read_off=None):
    """Emit one 4-lane vertical BLAKE3 quarter-round with zero-word pruning
    (`mx >= nwords` or `my >= nwords` skipped) and optional custom read offsets."""
    roff = read_off if read_off is not None else _state_off
    out.append(f"    vldrw.u32 q0, [sp, #{roff(a)}]")
    out.append(f"    vldrw.u32 q1, [sp, #{roff(b)}]")
    out.append(f"    vldrw.u32 q2, [sp, #{roff(c)}]")
    out.append(f"    vldrw.u32 q3, [sp, #{roff(d)}]")
    out.append("    vadd.i32 q0, q0, q1")
    if mx < nwords:
        out.append(f"    vldrw.u32 q4, [r1, #{16 * mx}]")
        out.append("    vadd.i32 q0, q0, q4")
    out.append("    veor q3, q3, q0")
    out.append("    vrev32.16 q3, q3")
    out.append("    vadd.i32 q2, q2, q3")
    out.append("    veor q1, q1, q2")
    out.append("    vshr.u32 q5, q1, #12")
    out.append("    vsli.32 q5, q1, #20")
    out.append("    vadd.i32 q0, q0, q5")
    if my < nwords:
        out.append(f"    vldrw.u32 q4, [r1, #{16 * my}]")
        out.append("    vadd.i32 q0, q0, q4")
    out.append("    veor q3, q3, q0")
    out.append("    vshr.u32 q1, q3, #8")
    out.append("    vsli.32 q1, q3, #24")
    out.append("    vadd.i32 q2, q2, q1")
    out.append("    veor q5, q5, q2")
    out.append("    vshr.u32 q3, q5, #7")
    out.append("    vsli.32 q3, q5, #25")
    out.append(f"    vstrw.32 q0, [sp, #{_state_off(a)}]")
    out.append(f"    vstrw.32 q3, [sp, #{_state_off(b)}]")
    out.append(f"    vstrw.32 q2, [sp, #{_state_off(c)}]")
    out.append(f"    vstrw.32 q1, [sp, #{_state_off(d)}]")


def _emit_mov32(out, reg, val):
    out.append(f"    movw {reg}, #{val & 0xFFFF:#06x}")
    if (val >> 16) != 0:
        out.append(f"    movt {reg}, #{(val >> 16) & 0xFFFF:#06x}")


def _emit_chain_mve(out, name, nwords, out_words):
    """Emit a 4-lane Helium MVE in-loop hash-chain kernel with zero-word
    pruning and Round-0 constant-prefix hoisting (`R0_C0`, `R0_C1`, `K26`, `K37`).

    Signature (AAPCS32, soft-float & hard-float identical):
        void <name>(const uint32_t *key, uint32_t *msg4, uint32_t root_flags, uint32_t steps);
      - r0: key[8] (4B aligned)
      - r1: msg4[nwords][4] transposed word-major (4B aligned, updated in-place)
      - r2: root_flags (zero-extended u8)
      - r3: steps (>= 1)
    """
    in_bytes = 4 * nwords
    # 512-byte stack frame (all VLDRW/VSTRW offsets <= 496 <= 508):
    #   0..240:   state[0..15]
    #   256..304: R0_C0 = [v0, v4, v8, v12] after Round-0 Col 0 (constant across steps)
    #   320..368: R0_C1 = [a1, b1, c1, d1] after Round-0 Col 1 half 1 (constant across steps)
    #   384..400: K26 = dup(key[2] + key[6]), K37 = dup(key[3] + key[7])
    #   416..432: K6 = dup(key[6]), K7 = dup(key[7])
    #   448..496: IV2, IV3, dup(in_bytes), dup(root_flags)
    F_R0_C0 = 256
    F_R0_C1 = 320
    F_K26 = 384
    F_K37 = 400
    F_K6 = 416
    F_K7 = 432
    F_IV2 = 448
    F_IV3 = 464
    F_LEN = 480
    F_FLAGS = 496
    loop_lbl = f".L_{name}_loop"

    out.extend([
        f'.section .text.{name},"ax",%progbits',
        ".balign 4",
        f".global {name}",
        f".type {name}, %function",
        ".thumb_func",
        f"{name}:",
        "    vpush {d8-d13}",
        "    sub.w sp, sp, #512",
    ])

    # Hoist Round-0 Column 0: G(key[0], key[4], IV[0], 0, msg4[0], msg4[1]) -> F_R0_C0[0..3].
    out.extend([
        "    ldr.w r12, [r0, #0]",
        "    vdup.32 q0, r12",
        "    ldr.w r12, [r0, #16]",
        "    vdup.32 q1, r12",
    ])
    _emit_mov32(out, "r12", IV[0])
    out.extend([
        "    vdup.32 q2, r12",
        "    movw r12, #0",
        "    vdup.32 q3, r12",
        "    vldrw.u32 q4, [r1, #0]",
        "    vadd.i32 q0, q0, q1",
        "    vadd.i32 q0, q0, q4",
        "    veor q3, q3, q0",
        "    vrev32.16 q3, q3",
        "    vadd.i32 q2, q2, q3",
        "    veor q1, q1, q2",
        "    vshr.u32 q5, q1, #12",
        "    vsli.32 q5, q1, #20",
        "    vldrw.u32 q4, [r1, #16]",
        "    vadd.i32 q0, q0, q5",
        "    vadd.i32 q0, q0, q4",
        "    veor q3, q3, q0",
        "    vshr.u32 q1, q3, #8",
        "    vsli.32 q1, q3, #24",
        "    vadd.i32 q2, q2, q1",
        "    veor q5, q5, q2",
        "    vshr.u32 q3, q5, #7",
        "    vsli.32 q3, q5, #25",
        f"    vstrw.32 q0, [sp, #{F_R0_C0 + 0}]",
        f"    vstrw.32 q3, [sp, #{F_R0_C0 + 16}]",
        f"    vstrw.32 q2, [sp, #{F_R0_C0 + 32}]",
        f"    vstrw.32 q1, [sp, #{F_R0_C0 + 48}]",
    ])

    # Hoist Round-0 Column 1 half 1: (key[1], key[5], IV[1], 0, msg4[2]) -> F_R0_C1[0..3].
    out.extend([
        "    ldr.w r12, [r0, #4]",
        "    vdup.32 q0, r12",
        "    ldr.w r12, [r0, #20]",
        "    vdup.32 q1, r12",
    ])
    _emit_mov32(out, "r12", IV[1])
    out.extend([
        "    vdup.32 q2, r12",
        "    movw r12, #0",
        "    vdup.32 q3, r12",
        "    vldrw.u32 q4, [r1, #32]",
        "    vadd.i32 q0, q0, q1",
        "    vadd.i32 q0, q0, q4",
        "    veor q3, q3, q0",
        "    vrev32.16 q3, q3",
        "    vadd.i32 q2, q2, q3",
        "    veor q1, q1, q2",
        "    vshr.u32 q5, q1, #12",
        "    vsli.32 q5, q1, #20",
        f"    vstrw.32 q0, [sp, #{F_R0_C1 + 0}]",
        f"    vstrw.32 q5, [sp, #{F_R0_C1 + 16}]",
        f"    vstrw.32 q2, [sp, #{F_R0_C1 + 32}]",
        f"    vstrw.32 q3, [sp, #{F_R0_C1 + 48}]",
    ])

    # Precompute K26, K6, K37, K7, IV2, IV3, V_LEN, V_FLAGS, and q6 = [1, 1, 1, 1].
    out.extend([
        "    ldr.w r12, [r0, #8]",
        "    vdup.32 q0, r12",
        "    ldr.w r12, [r0, #24]",
        "    vdup.32 q1, r12",
        "    vadd.i32 q0, q0, q1",
        f"    vstrw.32 q0, [sp, #{F_K26}]",
        f"    vstrw.32 q1, [sp, #{F_K6}]",
        "    ldr.w r12, [r0, #12]",
        "    vdup.32 q0, r12",
        "    ldr.w r12, [r0, #28]",
        "    vdup.32 q1, r12",
        "    vadd.i32 q0, q0, q1",
        f"    vstrw.32 q0, [sp, #{F_K37}]",
        f"    vstrw.32 q1, [sp, #{F_K7}]",
    ])
    _emit_mov32(out, "r12", IV[2])
    out.extend([
        "    vdup.32 q0, r12",
        f"    vstrw.32 q0, [sp, #{F_IV2}]",
    ])
    _emit_mov32(out, "r12", IV[3])
    out.extend([
        "    vdup.32 q0, r12",
        f"    vstrw.32 q0, [sp, #{F_IV3}]",
        f"    movw r12, #{in_bytes}",
        "    vdup.32 q0, r12",
        f"    vstrw.32 q0, [sp, #{F_LEN}]",
        "    vdup.32 q0, r2",
        f"    vstrw.32 q0, [sp, #{F_FLAGS}]",
        "    movw r12, #1",
        "    vdup.32 q6, r12",
        f"{loop_lbl}:",
    ])

    # Round 0 Col 0 skipped (precomputed in F_R0_C0).
    # Round 0 Col 1 half 2 (uses dynamic step counter msg4[3]):
    out.extend([
        f"    vldrw.u32 q0, [sp, #{F_R0_C1 + 0}]",
        f"    vldrw.u32 q5, [sp, #{F_R0_C1 + 16}]",
        f"    vldrw.u32 q2, [sp, #{F_R0_C1 + 32}]",
        f"    vldrw.u32 q3, [sp, #{F_R0_C1 + 48}]",
        "    vldrw.u32 q4, [r1, #48]",
        "    vadd.i32 q0, q0, q5",
        "    vadd.i32 q0, q0, q4",
        "    veor q3, q3, q0",
        "    vshr.u32 q1, q3, #8",
        "    vsli.32 q1, q3, #24",
        "    vadd.i32 q2, q2, q1",
        "    veor q5, q5, q2",
        "    vshr.u32 q3, q5, #7",
        "    vsli.32 q3, q5, #25",
        f"    vstrw.32 q0, [sp, #{_state_off(1)}]",
        f"    vstrw.32 q3, [sp, #{_state_off(5)}]",
        f"    vstrw.32 q2, [sp, #{_state_off(9)}]",
        f"    vstrw.32 q1, [sp, #{_state_off(13)}]",
    ])

    # Round 0 Col 2 (K26 = key[2]+key[6], K6, IV2, V_LEN, m4, m5) &
    # Round 0 Col 3 (K37 = key[3]+key[7], K7, IV3, V_FLAGS, m6, m7):
    for (k_sum, k_b, iv_off, d_off, mx, my, a, b, c, d) in (
        (F_K26, F_K6, F_IV2, F_LEN, 4, 5, 2, 6, 10, 14),
        (F_K37, F_K7, F_IV3, F_FLAGS, 6, 7, 3, 7, 11, 15),
    ):
        out.extend([
            f"    vldrw.u32 q0, [sp, #{k_sum}]",
            f"    vldrw.u32 q1, [sp, #{k_b}]",
            f"    vldrw.u32 q2, [sp, #{iv_off}]",
            f"    vldrw.u32 q3, [sp, #{d_off}]",
            f"    vldrw.u32 q4, [r1, #{16 * mx}]",
            "    vadd.i32 q0, q0, q4",
            "    veor q3, q3, q0",
            "    vrev32.16 q3, q3",
            "    vadd.i32 q2, q2, q3",
            "    veor q1, q1, q2",
            "    vshr.u32 q5, q1, #12",
            "    vsli.32 q5, q1, #20",
            f"    vldrw.u32 q4, [r1, #{16 * my}]",
            "    vadd.i32 q0, q0, q5",
            "    vadd.i32 q0, q0, q4",
            "    veor q3, q3, q0",
            "    vshr.u32 q1, q3, #8",
            "    vsli.32 q1, q3, #24",
            "    vadd.i32 q2, q2, q1",
            "    veor q5, q5, q2",
            "    vshr.u32 q3, q5, #7",
            "    vsli.32 q3, q5, #25",
            f"    vstrw.32 q0, [sp, #{_state_off(a)}]",
            f"    vstrw.32 q3, [sp, #{_state_off(b)}]",
            f"    vstrw.32 q2, [sp, #{_state_off(c)}]",
            f"    vstrw.32 q1, [sp, #{_state_off(d)}]",
        ])

    # Round 0 Diagonals: read v0, v4, v8, v12 directly from F_R0_C0, write all back to state[0..15].
    r0_c0_map = {0: F_R0_C0 + 0, 4: F_R0_C0 + 16, 8: F_R0_C0 + 32, 12: F_R0_C0 + 48}
    r0_roff = lambda idx: r0_c0_map.get(idx, _state_off(idx))
    sched0 = SCHEDULE[0]
    for g_idx, (a, b, c, d) in enumerate(DIAGS):
        _g_pruned(out, a, b, c, d, sched0[8 + 2 * g_idx], sched0[8 + 2 * g_idx + 1], nwords, read_off=r0_roff)

    # Rounds 1..6: full zero-word-pruned column + diagonal quarter-rounds.
    for r in range(1, 7):
        sched = SCHEDULE[r]
        out.append(f"    /* Round {r} */")
        for g_idx, (a, b, c, d) in enumerate(COLS):
            _g_pruned(out, a, b, c, d, sched[2 * g_idx], sched[2 * g_idx + 1], nwords)
        for g_idx, (a, b, c, d) in enumerate(DIAGS):
            _g_pruned(out, a, b, c, d, sched[8 + 2 * g_idx], sched[8 + 2 * g_idx + 1], nwords)

    # Feedback out_words directly into msg4[4..4+out_words], increment msg4[3], and loop.
    for w in range(out_words):
        out.extend([
            f"    vldrw.u32 q0, [sp, #{_state_off(w)}]",
            f"    vldrw.u32 q1, [sp, #{_state_off(w + 8)}]",
            "    veor q0, q0, q1",
            f"    vstrw.32 q0, [r1, #{16 * (4 + w)}]",
        ])
    out.extend([
        "    vldrw.u32 q0, [r1, #48]",
        "    vadd.i32 q0, q0, q6",
        "    vstrw.32 q0, [r1, #48]",
        "    subs.w r3, r3, #1",
        f"    bne.w {loop_lbl}",
        "    add.w sp, sp, #512",
        "    vpop {d8-d13}",
        "    bx lr",
        f"{name}_end:",
        f".size {name}, .-{name}",
        "",
    ])


def _emit_compress4_mve(out, name, nwords=16, out_words=8):
    """Emit a 4-lane vertical Helium MVE BLAKE3 compression kernel with
    zero-word pruning (`nwords` in {4, 8, 12, 16}) and `out_words` in {8, 12}.

    ABI: fn(cv4: *mut u32, msg4: *const u32, meta4: *const u32)
      - cv4: 8 (or 12 when out_words == 12) transposed 4-lane words; input
        cv4[0..8] holds the 8 chaining-value words and is overwritten in place
        with output words 0..out_words (when out_words == 12, cv4[8..12] is
        written with state[8..12] ^ input_cv4[0..4] for 40/48 B single-block XOF).
      - msg4: at least `nwords` transposed 4-lane words (`msg4[nwords..16] == 0`).
      - meta4: [counter_lo[4], counter_hi[4], block_len[4], flags[4]].
    """
    assert out_words in (8, 12) and 1 <= nwords <= 16
    out.extend([
        f'.section .text.{name},"ax",%progbits',
        ".balign 4",
        f".global {name}",
        f".type {name}, %function",
        ".thumb_func",
        f".global {name}_end",
        f"{name}:",
        "    vpush {d8-d11}",
        "    sub.w sp, sp, #256",
    ])
    for i in range(8):
        out.append(f"    vldrw.u32 q0, [r0, #{16 * i}]")
        out.append(f"    vstrw.32 q0, [sp, #{_state_off(i)}]")
    for i, iv in enumerate(IV):
        out.append(f"    movw r3, #{iv & 0xFFFF:#06x}")
        out.append(f"    movt r3, #{(iv >> 16) & 0xFFFF:#06x}")
        out.append("    vdup.32 q0, r3")
        out.append(f"    vstrw.32 q0, [sp, #{_state_off(8 + i)}]")
    for i in range(4):
        out.append(f"    vldrw.u32 q0, [r2, #{16 * i}]")
        out.append(f"    vstrw.32 q0, [sp, #{_state_off(12 + i)}]")
    for r, sched in enumerate(SCHEDULE):
        out.append(f"    /* Round {r} */")
        for g_idx, (a, b, c, d) in enumerate(COLS):
            _g_pruned(out, a, b, c, d, sched[2 * g_idx], sched[2 * g_idx + 1], nwords)
        for g_idx, (a, b, c, d) in enumerate(DIAGS):
            _g_pruned(out, a, b, c, d, sched[8 + 2 * g_idx], sched[8 + 2 * g_idx + 1], nwords)
    # When out_words == 12 (single-block XOF <= 48 B), compute cv4[8..12] = state[8..12] ^ input_cv4[0..4]
    # BEFORE overwriting cv4[0..8]!
    if out_words == 12:
        for i in range(4):
            out.append(f"    vldrw.u32 q0, [r0, #{16 * i}]")
            out.append(f"    vldrw.u32 q1, [sp, #{_state_off(8 + i)}]")
            out.append("    veor q0, q0, q1")
            out.append(f"    vstrw.32 q0, [r0, #{16 * (8 + i)}]")
    for i in range(8):
        out.append(f"    vldrw.u32 q0, [sp, #{_state_off(i)}]")
        out.append(f"    vldrw.u32 q1, [sp, #{_state_off(i + 8)}]")
        out.append("    veor q0, q0, q1")
        out.append(f"    vstrw.32 q0, [r0, #{16 * i}]")
    out.extend([
        "    add.w sp, sp, #256",
        "    vpop {d8-d11}",
        "    bx lr",
        f"{name}_end:",
        f".size {name}, .-{name}",
        "",
    ])


def generate():
    out = [
        "/* Generated by tools/gen_mve.py — DO NOT EDIT.",
        " * Armv8.1-M Helium MVE 4-lane BLAKE3 compression & chain kernels (#616).",
        " * Formally proved by tools/verify/prove_thumb.py.",
        " */",
        ".syntax unified",
        ".cpu cortex-m55",
        ".thumb",
    ]
    _emit_compress4_mve(out, "blake3_servil_compress4_mve", nwords=16, out_words=8)
    _emit_compress4_mve(out, "blake3_servil_compress4_w4_mve", nwords=4, out_words=8)
    _emit_compress4_mve(out, "blake3_servil_compress4_w8_mve", nwords=8, out_words=8)
    _emit_compress4_mve(out, "blake3_servil_compress4_w12_mve", nwords=12, out_words=8)
    _emit_chain_mve(out, "blake3_servil_chain32_trunc16_mve", nwords=8, out_words=4)
    return "\n".join(out)


if __name__ == "__main__":
    print(generate(), end="")
