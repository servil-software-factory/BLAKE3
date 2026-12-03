"""Cross-check the riscv64.py symbolic machine against real execution
(#598 Phase 2): for random concrete inputs, the machine's final output
words and callee-saved registers must equal what the assembled kernel
does under QEMU. This validates the instruction semantics the proof
relies on (the proof itself is prove_riscv.py).

    python3 tools/verify/cross_check_riscv.py [CASES]
"""

import os
import random
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(__file__))
from z3 import BitVecVal

import riscv64
from riscv64 import Machine, Ptr, Region

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STACK = 1 << 16

HARNESS = r"""
    .global _start
_start:
    la t0, saved_sp
    sd sp, 0(t0)
    li s0, 0x1111111111111111
    li s1, 0x2222222222222222
    li s2, 0x3333333333333333
    li s3, 0x4444444444444444
    li s4, 0x5555555555555555
    li s5, 0x6666666666666666
    li s6, 0x7777777777777777
    li s7, 0x1818181818181818
    li s8, 0x2929292929292929
    li s9, 0x3a3a3a3a3a3a3a3a
    li s10, 0x4b4b4b4b4b4b4b4b
    li s11, 0x5c5c5c5c5c5c5c5c
    la a0, cv
    la a1, block
    lbu a2, blen
    ld a3, counter
    lbu a4, flags
    la a5, out
    call blake3_servil_compress16_riscv64
    # t6 (mask) bit i set if si changed; also compare sp against the backup.
    li t6, 0
    li t0, 0x1111111111111111
    beq s0, t0, 1f
    ori t6, t6, 1
1:  li t0, 0x2222222222222222
    beq s1, t0, 1f
    ori t6, t6, 2
1:  li t0, 0x3333333333333333
    beq s2, t0, 1f
    ori t6, t6, 4
1:  li t0, 0x4444444444444444
    beq s3, t0, 1f
    ori t6, t6, 8
1:  li t0, 0x5555555555555555
    beq s4, t0, 1f
    ori t6, t6, 16
1:  li t0, 0x6666666666666666
    beq s5, t0, 1f
    ori t6, t6, 32
1:  li t0, 0x7777777777777777
    beq s6, t0, 1f
    ori t6, t6, 64
1:  li t0, 0x1818181818181818
    beq s7, t0, 1f
    ori t6, t6, 128
1:  li t0, 0x2929292929292929
    beq s8, t0, 1f
    ori t6, t6, 256
1:  li t0, 0x3a3a3a3a3a3a3a3a
    beq s9, t0, 1f
    ori t6, t6, 512
1:  li t0, 0x4b4b4b4b4b4b4b4b
    beq s10, t0, 1f
    ori t6, t6, 1024
1:  li t0, 0x5c5c5c5c5c5c5c5c
    beq s11, t0, 1f
    li t0, 2048
    or t6, t6, t0
1:  la t0, saved_sp
    ld t0, 0(t0)
    beq sp, t0, 1f
    li t0, 4096
    or t6, t6, t0
1:  la t0, status
    sd t6, 0(t0)
    li a0, 1
    la a1, out
    li a2, 72
    li a7, 64
    ecall
    li a0, 0
    li a7, 93
    ecall
    .section .data
out: .space 64
status: .space 8
saved_sp: .space 8
"""


def case_include(cv, block, counter, block_len, flags):
    def fmt(name, data):
        return f".global {name}\n{name}: .byte " + ",".join(str(b) for b in data) + "\n"
    out = fmt("cv", cv) + fmt("block", block)
    out += ".balign 8\n.global counter\ncounter: .byte " + ",".join(str(b) for b in struct.pack("<Q", counter)) + "\n"
    out += fmt("blen", [block_len]) + fmt("flags", [flags])
    return out


def concrete_run(code, entry, cv, block, counter, block_len, flags):
    regions = {
        "cv": Region("cv", 32, False, lambda o: BitVecVal(cv[o], 8)),
        "block": Region("block", 64, False, lambda o: BitVecVal(block[o], 8)),
        "out": Region("out", 64, True, None),
        "stack": Region("stack", STACK, True, None),
        "return": Region("return", 0, False, None),
    }
    m = Machine(code, regions)
    m.x["a0"] = Ptr("cv", 0)
    m.x["a1"] = Ptr("block", 0)
    m.x["a2"] = BitVecVal(block_len, 64)
    m.x["a3"] = BitVecVal(counter, 64)
    m.x["a4"] = BitVecVal(flags, 64)
    m.x["a5"] = Ptr("out", 0)
    riscv64.run(m, entry)
    from z3 import simplify, is_bv_value
    words = []
    for i in range(16):
        w = 0
        for j in range(4):
            b = simplify(regions["out"].read_byte(4 * i + j))
            if not is_bv_value(b):
                raise ValueError(f"output byte {4*i+j} not concrete: {b}")
            w |= b.as_long() << (8 * j)
        words.append(w)
    return words


def main():
    cases = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    tmp = tempfile.mkdtemp()
    obj = riscv64.assemble(os.path.join(ROOT_DIR, "c/blake3_scalar_riscv64.S"))
    syms = riscv64.symbols(obj)
    entry = syms["blake3_servil_compress16_riscv64"]
    code = riscv64.disassemble(obj, entry, syms["blake3_servil_compress16_riscv64_end"])

    harness_s = os.path.join(tmp, "harness.S")
    harness_o = os.path.join(tmp, "harness.o")
    exe = os.path.join(tmp, "harness")
    with open(harness_s, "w") as f:
        f.write(HARNESS)
    subprocess.run([riscv64.CC, "--target=riscv64-linux-gnu", "-march=rv64i", "-nostdlib", "-c", harness_s, "-o", harness_o], check=True)

    rng = random.Random(0xB3A5EED)
    for case in range(cases):
        cv = bytes(rng.randrange(256) for _ in range(32))
        block = bytes(rng.randrange(256) for _ in range(64))
        counter = rng.randrange(1 << 64)
        block_len = rng.randrange(0, 65)
        flags = rng.randrange(256)
        case_s = os.path.join(tmp, "case.S")
        case_o = os.path.join(tmp, "case.o")
        with open(case_s, "w") as f:
            f.write(case_include(cv, block, counter, block_len, flags))
        subprocess.run([riscv64.CC, "--target=riscv64-linux-gnu", "-march=rv64i", "-nostdlib", "-c", case_s, "-o", case_o], check=True)
        subprocess.run([riscv64.CC, "--target=riscv64-linux-gnu", "-march=rv64i", "-nostdlib", "-static", "-fuse-ld=lld", harness_o, case_o, obj, "-o", exe], check=True)
        raw = subprocess.run([os.environ.get("RISCV_QEMU", "qemu-riscv64"), exe], capture_output=True, check=True).stdout
        if len(raw) != 72:
            print(f"case {case}: qemu wrote {len(raw)} bytes, expected 72")
            return 1
        qemu_words = list(struct.unpack("<16I", raw[:64]))
        (status,) = struct.unpack("<Q", raw[64:])
        if status != 0:
            print(f"case {case}: kernel changed callee-saved registers or sp (mask {status:#x})")
            return 1
        try:
            machine_words = concrete_run(code, entry, cv, block, counter, block_len, flags)
        except riscv64.Unproved as e:
            print(f"case {case}: symbolic machine refused a concrete input: {e}")
            return 1
        if qemu_words != machine_words:
            print(f"case {case}: MISMATCH\n qemu:   {qemu_words}\n machine:{machine_words}")
            return 1
    print(f"cross_check_riscv: {cases} concrete cases match QEMU")
    return 0


if __name__ == "__main__":
    sys.exit(main())
