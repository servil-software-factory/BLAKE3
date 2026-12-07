#!/usr/bin/env python3
"""Formally prove c/blake3_packed_x86-64_unix.S (all eleven direct-load
Packed<16/32/48/64> kernels: AVX-512 x32/x16 and AVX2) equal to BLAKE3's Lean spec
for ALL inputs, keys, and flags across groups in {0, 1, 2} under the
System V x86-64 ABI.
"""
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)

import lean_spec as spec
import prove_x86
import x86
from aarch64 import Ptr, Region, Unproved
from prove_hybrid import byte_symbols, same
from z3 import BitVec, BitVecVal, ZeroExt, simplify


def assemble_so():
    obj = os.path.join(tempfile.mkdtemp(), "blake3_packed_x86.o")
    src = os.path.join(ROOT, "c", "blake3_packed_x86-64_unix.S")
    clang = x86.tool("clang")
    subprocess.run([clang, "--target=x86_64-linux-gnu", "-c", src, "-o", obj], check=True)
    return x86.link(obj)


def prove_kernel(so, name, lanes_per_group, nbytes, groups, trunc16=False):
    n = lanes_per_group * groups
    out_stride = 16 if trunc16 else 32
    out_words = 4 if trunc16 else 8
    raw = byte_symbols("in_", max(n * nbytes, 1))
    key = byte_symbols("key", 32)
    regions = {
        "input": Region("input", max(n * nbytes, 1), False, lambda o: raw[o]),
        "key": Region("key", 32, False, lambda o: key[o]),
        "out": Region("out", max(out_stride * n, 1), True, None),
    }
    flags = BitVec("flags", 8)
    flags_arg = ZeroExt(56, flags) | BitVecVal(0x100 if trunc16 else 0, 64)
    args = [
        Ptr("input", 0),
        BitVecVal(groups, 64),
        Ptr("key", 0),
        flags_arg,
        Ptr("out", 0),
    ]
    s = prove_x86.Setup(so, name, regions, args)
    m = s.run()

    out = m.regions["out"]
    if groups == 0:
        if out.bytes:
            raise Unproved(f"{name}: groups=0 wrote output bytes")
        return m.steps

    if any(i not in out.bytes for i in range(out_stride * n)):
        raise Unproved(f"{name}: output not wholly written")

    key_words = [simplify(w) for w in spec.words(key)]
    zero = BitVecVal(0, 8)
    ctr0 = BitVecVal(0, 64)
    bl = BitVecVal(nbytes, 32)
    f32 = ZeroExt(24, flags)

    for lane in range(n):
        padded = raw[lane * nbytes:(lane + 1) * nbytes] + [zero] * (64 - nbytes)
        want = spec.compress(key_words, spec.words(padded), ctr0, bl, f32)[:out_words]
        got = spec.words([out.bytes[out_stride * lane + j] for j in range(out_stride)])
        for wi in range(out_words):
            if not same(got[wi], want[wi]):
                raise Unproved(f"{name} (trunc16={trunc16}): lane {lane} word {wi} differs!")
    return m.steps


def main():
    t0 = time.monotonic()
    so = assemble_so()
    specs = [
        ("blake3_servil_avx512_packed", 32, "_x32", (16, 32, 48, 64)),
        ("blake3_servil_avx512_packed", 16, "", (16, 32, 48, 64)),
        ("blake3_servil_avx2_packed", 8, "", (16, 32, 48)),
    ]
    cases = 0
    for prefix, lpg, suffix, widths in specs:
        for nbytes in widths:
            name = f"{prefix}{nbytes}{suffix}"
            for trunc16 in (False, True):
                for groups in (0, 1, 2):
                    tk = time.monotonic()
                    steps = prove_kernel(so, name, lpg, nbytes, groups, trunc16=trunc16)
                    cases += 1
                    mode = "t16" if trunc16 else "f32"
                    print(
                        f"PROVED {name:30s} {mode} groups={groups} ({lpg * groups:2d} symbolic lanes, "
                        f"{steps:4d} steps) in {time.monotonic() - tk:.2f}s"
                    )
    print(f"prove_packed_x86: all {cases} cases proved in {time.monotonic() - t0:.2f}s")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
