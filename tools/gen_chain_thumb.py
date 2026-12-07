#!/usr/bin/env python3
"""Generate c/blake3_chain_thumbv8m.S: Arm Cortex-M Thumb-2 in-loop hash
chain kernel (`chain32_trunc16`, 32 B -> 16 B).

Reuses the deferred-rotation barrel-shifter fusion and r12
column<->diagonal handoff from `tools/gen_thumb_scalar.py`, keeping
`prefix12`, `step`, and `state` on the stack across all `steps >= 1` iterations:

  void blake3_servil_chain32_trunc16_thumbv8m(
      const uint32_t key[8],    // r0: 8-word key/IV (4-byte aligned)
      uint32_t msg8[8],         // r1: [prefix0..2, step, state0..3] (updated in place)
      uint32_t root_flags,      // r2: flags | CHUNK_START | CHUNK_END | ROOT
      uint32_t steps            // r3: number of chain steps (>= 1)
  );

  void blake3_servil_chain36_trunc20_thumbv8m(
      const uint32_t key[8],    // r0: 8-word key/IV (4-byte aligned)
      uint32_t msg9[9],         // r1: [prefix0..2, step, state0..4] (updated in place)
      uint32_t root_flags,      // r2: flags | CHUNK_START | CHUNK_END | ROOT
      uint32_t steps            // r3: number of chain steps (>= 1)
  );

Per-step cost:
  - chain32_trunc16: 0 standalone `ror.w` instructions, all 56 `m[8..15]==0`
    loads/adds pruned, writes only `out[0..3]` directly into `m[4..7]`.
  - chain36_trunc20: 1 standalone `ror.w` instruction, all 49 `m[9..15]==0`
    loads/adds pruned, writes only `out[0..4]` directly into `m[4..8]`.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen_thumb_scalar import IV, V, emit_rounds, emit_word_copy


def emit_chain_kernel(out, name, active_words, out_words):
    """Emit one in-loop Thumb-2 chain kernel (`active_words` in {8, 9, 10}, `out_words` in {4, 5, 6})."""
    assert (active_words, out_words) in ((8, 4), (9, 5), (10, 6))
    block_len = 4 * active_words
    # Frame: push {r4-r11, lr} = 36 B + local (68 B for 8/9 words, 76 B for 10 words) = 104 / 112 B (8-byte AAPCS aligned).
    # [sp, #0..v12_off-4]    : message words (36 B for 8/9 words, 40 B for 10 words)
    # [sp, #v12_off..+12]    : v12..v15 (16 B)
    # [sp, #v12_off+16]      : saved key pointer (r0)
    # [sp, #v12_off+20]      : saved msg pointer (r1)
    # [sp, #v12_off+24]      : saved root_flags (r2)
    # [sp, #v12_off+28]      : remaining steps counter (r3)
    v12_off = 36 if active_words <= 9 else 40
    key_off = v12_off + 16
    msg_off = v12_off + 20
    flags_off = v12_off + 24
    steps_off = v12_off + 28
    local_bytes = 68 if active_words <= 9 else 76
    loop_lbl = f".L{name}_loop"

    out.append("")
    out.append(f'.section .text.{name},"ax",%progbits')
    out.append(".align 2")
    out.append(f".global {name}")
    out.append(f".type {name}, %function")
    out.append(".thumb_func")
    out.append(f".global {name}_end")
    out.append(f"{name}:")
    out.append("        push.w {r4-r11, lr}")
    out.append(f"        sub.w sp, sp, #{local_bytes}")
    out.append(f"        str.w r0, [sp, #{key_off}]")
    out.append(f"        str.w r1, [sp, #{msg_off}]")
    out.append(f"        str.w r2, [sp, #{flags_off}]")
    out.append(f"        str.w r3, [sp, #{steps_off}]")

    # Copy [prefix0..2, start_step, state0..out_words-1] once into [sp, #0..].
    emit_word_copy(out, active_words)

    out.append(f"{loop_lbl}:")
    # Initialize v12..v15 = [0, 0, block_len, root_flags].
    out.append("        movw r4, #0")
    out.append(f"        str.w r4, [sp, #{v12_off}]")
    out.append(f"        str.w r4, [sp, #{v12_off + 4}]")
    out.append(f"        movw r4, #{block_len}")
    out.append(f"        str.w r4, [sp, #{v12_off + 8}]")
    out.append(f"        ldr.w r4, [sp, #{flags_off}]")
    out.append(f"        str.w r4, [sp, #{v12_off + 12}]")

    # Load key[0..7] into r0..r7 (r0 last).
    out.append(f"        ldr.w r0, [sp, #{key_off}]")
    for i in range(4, 8):
        out.append(f"        ldr.w r{i}, [r0, #{4 * i}]")
    for i in range(1, 4):
        out.append(f"        ldr.w r{i}, [r0, #{4 * i}]")
    out.append("        ldr.w r0, [r0, #0]")

    # Load IV[0..3] into r8..r11 via movw/movt (zero literal pools).
    for i, val in enumerate(IV):
        out.append(f"        movw r{8 + i}, #0x{val & 0xFFFF:04x}")
        out.append(f"        movt r{8 + i}, #0x{(val >> 16) & 0xFFFF:04x}")

    emit_rounds(out, v12_off, active_words=active_words)

    # Write truncated output words directly into message state words [sp, #16..].
    for i in range(4):
        out.append(f"        eor.w {V[i]}, {V[i]}, {V[8 + i]}")
        out.append(f"        str.w {V[i]}, [sp, #{16 + 4 * i}]")
    if out_words >= 5:
        out.append("        ror.w r4, r4, #7")
        out.append(f"        ldr.w r12, [sp, #{v12_off}]")
        out.append("        eor.w r4, r4, r12, ror #8")
        out.append("        str.w r4, [sp, #32]")
    if out_words == 6:
        out.append("        ror.w r5, r5, #7")
        out.append(f"        ldr.w r12, [sp, #{v12_off + 4}]")
        out.append("        eor.w r5, r5, r12, ror #8")
        out.append("        str.w r5, [sp, #36]")

    # Advance step counter m[3] = m[3].wrapping_add(1).
    out.append("        ldr.w r0, [sp, #12]")
    out.append("        add.w r0, r0, #1")
    out.append("        str.w r0, [sp, #12]")

    # Decrement remaining step count and branch back while nonzero.
    out.append(f"        ldr.w r0, [sp, #{steps_off}]")
    out.append("        subs.w r0, r0, #1")
    out.append(f"        str.w r0, [sp, #{steps_off}]")
    out.append(f"        bne.w {loop_lbl}")

    # Copy updated [step, state0..out_words-1] back to caller's msg buffer.
    out.append(f"        ldr.w r1, [sp, #{msg_off}]")
    for w in range(3, active_words):
        out.append(f"        ldr.w r0, [sp, #{4 * w}]")
        out.append(f"        str.w r0, [r1, #{4 * w}]")

    out.append(f"        add.w sp, sp, #{local_bytes}")
    out.append("        pop.w {r4-r11, pc}")
    out.append(f"{name}_end:")
    out.append(f".size {name}, . - {name}")


def main():
    out = [
        "// Arm Cortex-M Thumb-2 in-loop hash-chain kernel (#607, #616).",
        "// Generated by tools/gen_chain_thumb.py; edit the generator, not this file.",
        "//",
        "// void blake3_servil_chain32_trunc16_thumbv8m(",
        "//     const uint32_t key[8], uint32_t msg8[8], uint32_t root_flags, uint32_t steps);",
        "// Strictly 4-byte aligned word accesses (CCR.UNALIGN_TRP = 1 safe), zero literal pools.",
        "",
        ".syntax unified",
        ".arch armv8-m.main",
        ".thumb",
    ]
    emit_chain_kernel(out, "blake3_servil_chain32_trunc16_thumbv8m", active_words=8, out_words=4)
    print("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
