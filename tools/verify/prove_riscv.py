"""Prove the RISC-V Tier 2 scalar kernel c/blake3_scalar_riscv64.S
equal to BLAKE3's compression function, for every input, counter,
block length, and flags (tools/verify/README.md, #598 Phase 2).

    python3 tools/verify/prove_riscv.py

Assembles the file, disassembles the kernel, and runs it symbolically
(riscv64.py). It checks that the 16 output words equal the Lean
specification's (lean_spec.py), that every access stays inside the
contracted buffers and the kernel's own stack frame, and that the
RISC-V calling convention is preserved (sp restored; s0-s11 and ra
unchanged; writes only to `out` and the stack frame).
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from z3 import BitVec, ZeroExt, Solver, sat, unsat

import riscv64
from riscv64 import Machine, Ptr, Region, Unproved
import lean_spec as spec

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STACK = 1 << 16


def same(a, b, timeout_ms=120_000):
    """Whether two terms are equal for all inputs (normal form, then solver).
    Raises `Unproved` on Z3 `unknown`/timeout instead of conflating solver
    inconclusiveness with a semantic counterexample (`sat`)."""
    import canon
    import terms
    if a.eq(b):
        return True
    if canon.canon(a) == canon.canon(b):
        return True
    s = Solver()
    s.set("timeout", timeout_ms)
    s.add(a != b)
    res = s.check()
    if res == unsat:
        return True
    if res == sat:
        return False
    raise Unproved(f"Z3 returned {res} (timeout/inconclusive at {timeout_ms} ms)")


def prove_compress16(obj, timeout_ms=120_000):
    syms = riscv64.symbols(obj)
    for name in ("blake3_servil_compress16_riscv64", "blake3_servil_compress16_riscv64_end"):
        if name not in syms:
            raise Unproved(f"symbol {name} not found in the assembled kernel")
    entry = syms["blake3_servil_compress16_riscv64"]
    stop = syms["blake3_servil_compress16_riscv64_end"]
    if not entry < stop:
        raise Unproved(f"kernel end ({stop:#x}) is not after its entry ({entry:#x})")
    code = riscv64.disassemble(obj, entry, stop)
    if not code:
        raise Unproved("no instructions disassembled for the kernel")

    cv_bytes = [BitVec(f"cv{i}", 8) for i in range(32)]
    block_bytes = [BitVec(f"in{i}", 8) for i in range(64)]
    counter = BitVec("counter", 64)
    block_len = BitVec("block_len", 8)
    flags = BitVec("flags", 8)

    regions = {
        "cv": Region("cv", 32, False, lambda o: cv_bytes[o]),
        "block": Region("block", 64, False, lambda o: block_bytes[o]),
        "out": Region("out", 64, True, None),
        "stack": Region("stack", STACK, True, None),
        "return": Region("return", 0, False, None),
    }
    m = Machine(code, regions)
    for i in range(12):
        m.x[f"s{i}"] = BitVec(f"s{i}_in", 64)
    # gp/tp are preserved by the ABI convention; model them as symbolic
    # junk too so any touch is caught by the same unchanged check.
    m.x["gp"] = BitVec("gp_in", 64)
    m.x["tp"] = BitVec("tp_in", 64)
    saved = {f"s{i}": m.x[f"s{i}"] for i in range(12)}
    saved["gp"] = m.x["gp"]
    saved["tp"] = m.x["tp"]
    sp0 = m.x["sp"]
    m.x["a0"] = Ptr("cv", 0)
    m.x["a1"] = Ptr("block", 0)
    m.x["a2"] = ZeroExt(56, block_len)
    m.x["a3"] = counter
    m.x["a4"] = ZeroExt(56, flags)
    m.x["a5"] = Ptr("out", 0)
    # Symbolic junk in the remaining caller-saved registers.
    for r in ("a6", "a7", "t0", "t1", "t2", "t3", "t4", "t5", "t6"):
        m.x[r] = BitVec(f"{r}_in", 64)

    riscv64.run(m, entry)

    # Calling convention: sp restored, ra points back to the caller,
    # and every callee-saved register is unchanged.
    if not (isinstance(m.x["sp"], Ptr) and m.x["sp"].region == "stack" and m.x["sp"].offset == sp0.offset):
        raise Unproved(f"sp not restored: {m.x['sp']!r} vs {sp0!r}")
    if not (isinstance(m.x["ra"], Ptr) and m.x["ra"].region == "return" and m.x["ra"].offset == 0):
        raise Unproved("ra changed")
    for name, val in saved.items():
        if not same(m.x[name], val, timeout_ms=timeout_ms):
            raise Unproved(f"callee-saved {name} changed")

    # The 16 output words equal the specification's.
    got = spec.words([regions["out"].read_byte(i) for i in range(64)])
    want = spec.compress(spec.words(cv_bytes), spec.words(block_bytes),
                         counter, ZeroExt(24, block_len), ZeroExt(24, flags))
    for i, (g, w) in enumerate(zip(got, want)):
        if not same(g, w, timeout_ms=timeout_ms):
            raise Unproved(f"output word {i} differs from the specification")
    return len(code)


def main():
    t0 = time.time()
    obj = riscv64.assemble(os.path.join(ROOT_DIR, "c/blake3_scalar_riscv64.S"))
    n = prove_compress16(obj)
    print(f"prove_riscv: compress16 proved ({n} instructions, {time.time() - t0:.1f}s)")


if __name__ == "__main__":
    main()
