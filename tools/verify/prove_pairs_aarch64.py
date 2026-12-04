#!/usr/bin/env python3
"""Formally prove c/blake3_pairs_sme2_aarch64.S and c/blake3_pairs_neon_aarch64.S
(pairs16_trunc16 and pairs20_trunc20) equal to BLAKE3's Lean spec for ALL
children, prefixes, keys, flags, and symbolic start_u (covering 32-bit
wraparound and in-place folding) across groups in {0, 1, 2}.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)

import aarch64
import lean_spec as spec
from aarch64 import Ptr, Region, Unproved
from prove_hybrid import Setup, byte_symbols, same
from z3 import BitVec, BitVecVal, Concat, ZeroExt, simplify

CLANG = next(c for c in ("clang-19", "clang-18", "clang-17", "clang") if shutil.which(c))


def assemble(src_name, march=None):
    obj = os.path.join(tempfile.mkdtemp(), src_name + ".o")
    src = os.path.join(ROOT, "c", src_name)
    aarch64.OBJDUMP = aarch64.LLVM_OBJDUMP or "llvm-objdump"
    cmd = [CLANG, "-c", "--target=aarch64-linux-gnu"]
    if march:
        cmd.append(f"-march={march}")
    cmd += [src, "-o", obj]
    subprocess.run(cmd, check=True)
    return obj


def check_outputs(name, out, n, child_len, raw, pfx, key, start_u, flags, in_place=False):
    pair_bytes = 2 * child_len
    msg_bytes = 16 + pair_bytes
    out_words = child_len // 4
    pad_words = 16 - (msg_bytes // 4)
    if any(i not in out.bytes for i in range(child_len * n)):
        raise Unproved(f"{name}: output not wholly written")
    key_words = [simplify(w) for w in spec.words(key)]
    pfx_words = [simplify(w) for w in spec.words(pfx)]
    zero32 = BitVecVal(0, 32)
    ctr0 = BitVecVal(0, 64)
    bl = BitVecVal(msg_bytes, 32)
    f32 = ZeroExt(24, flags)
    for lane in range(n):
        ch_words = spec.words(raw[pair_bytes * lane:pair_bytes * (lane + 1)])
        m_words = pfx_words + [start_u + BitVecVal(lane, 32)] + ch_words + [zero32] * pad_words
        want = spec.compress(key_words, m_words, ctr0, bl, f32)[:out_words]
        got = spec.words([out.bytes[child_len * lane + j] for j in range(child_len)])
        for wi in range(out_words):
            if not same(got[wi], want[wi]):
                raise Unproved(f"{name}: lane {lane} word {wi} differs!")
    if in_place:
        for off in range(child_len * n, pair_bytes * n):
            if off in out.bytes and not same(out.bytes[off], raw[off]):
                raise Unproved(f"{name}: in-place fold clobbered suffix byte {off}")


def prove_sme2_kernel(obj, name, child_len, groups, in_place=False):
    n = 16 * groups
    pair_bytes = 2 * child_len
    raw = byte_symbols("ch_", max(pair_bytes * n, 1))
    pfx = byte_symbols("pfx", 12)
    key = byte_symbols("key", 32)
    if in_place:
        regions = {
            "buf": Region("buf", max(pair_bytes * n, 1), True, lambda o: raw[o]),
            "prefix": Region("prefix", 12, False, lambda o: pfx[o]),
            "key": Region("key", 32, False, lambda o: key[o]),
        }
        in_ptr, out_ptr, out_name = Ptr("buf", 0), Ptr("buf", 0), "buf"
    else:
        regions = {
            "children": Region("children", max(pair_bytes * n, 1), False, lambda o: raw[o]),
            "prefix": Region("prefix", 12, False, lambda o: pfx[o]),
            "key": Region("key", 32, False, lambda o: key[o]),
            "out": Region("out", max(child_len * n, 1), True, None),
        }
        in_ptr, out_ptr, out_name = Ptr("children", 0), Ptr("out", 0), "out"
    real = aarch64.disassemble
    aarch64.disassemble = lambda o, a, b: real(o, a, b, llvm=True)
    try:
        s = Setup(obj, name, name + "_end", regions)
    finally:
        aarch64.disassemble = real

    start_u = BitVec("start_u", 32)
    flags = BitVec("flags", 8)
    m = s.m
    m.x[0] = in_ptr
    m.x[1] = Ptr("prefix", 0)
    m.x[2] = Ptr("key", 0)
    m.x[3] = Concat(ZeroExt(24, flags), start_u)
    m.x[4] = out_ptr
    m.x[5] = BitVecVal(groups, 64)
    s.run_and_check_abi()

    if not same(m.x[0], BitVecVal(16, 64)):
        raise Unproved(f"{name}: expected return 16, got {m.x[0]}")
    if m.streaming or m.za is not None:
        raise Unproved(f"{name}: SME streaming/ZA left enabled")

    out = m.regions[out_name]
    if groups == 0:
        if out.bytes:
            raise Unproved(f"{name}: groups=0 wrote output bytes")
        return m.steps

    check_outputs(name, out, n, child_len, raw, pfx, key, start_u, flags, in_place=in_place)
    return m.steps


def prove_neon_kernel(obj, name, child_len, groups, in_place=False):
    n = 11 * groups
    pair_bytes = 2 * child_len
    raw = byte_symbols("ch_", max(pair_bytes * n, 1))
    pfx = byte_symbols("pfx", 12)
    key = byte_symbols("key", 32)
    if in_place:
        regions = {
            "buf": Region("buf", max(pair_bytes * n, 1), True, lambda o: raw[o]),
            "prefix": Region("prefix", 12, False, lambda o: pfx[o]),
            "key": Region("key", 32, False, lambda o: key[o]),
        }
        in_ptr, out_ptr, out_name = Ptr("buf", 0), Ptr("buf", 0), "buf"
    else:
        regions = {
            "children": Region("children", max(pair_bytes * n, 1), False, lambda o: raw[o]),
            "prefix": Region("prefix", 12, False, lambda o: pfx[o]),
            "key": Region("key", 32, False, lambda o: key[o]),
            "out": Region("out", max(child_len * n, 1), True, None),
        }
        in_ptr, out_ptr, out_name = Ptr("children", 0), Ptr("out", 0), "out"
    real = aarch64.disassemble
    aarch64.disassemble = lambda o, a, b: real(o, a, b, llvm=True)
    try:
        s = Setup(obj, name, name + "_end", regions)
    finally:
        aarch64.disassemble = real

    start_u = BitVec("start_u", 32)
    flags = BitVec("flags", 8)
    m = s.m
    m.x[0] = in_ptr
    m.x[1] = BitVecVal(groups, 64)
    m.x[2] = Ptr("prefix", 0)
    m.x[3] = Concat(ZeroExt(24, flags), start_u)
    m.x[4] = Ptr("key", 0)
    m.x[5] = out_ptr
    s.run_and_check_abi()

    out = m.regions[out_name]
    if groups == 0:
        if out.bytes:
            raise Unproved(f"{name}: groups=0 wrote output bytes")
        return m.steps

    check_outputs(name, out, n, child_len, raw, pfx, key, start_u, flags, in_place=in_place)
    return m.steps


def main():
    t0 = time.monotonic()
    sme2_obj = assemble("blake3_pairs_sme2_aarch64.S", march="armv9-a+sme2")
    neon_obj = assemble("blake3_pairs_neon_aarch64.S")

    cases = 0
    for child_len in (16, 20):
        name = f"blake3_servil_sme2_pairs{child_len}_trunc{child_len}"
        for groups, in_place in [(0, False), (1, False), (2, False), (2, True)]:
            tk = time.monotonic()
            steps = prove_sme2_kernel(sme2_obj, name, child_len, groups, in_place=in_place)
            cases += 1
            mode = "in-place" if in_place else "disjoint"
            print(
                f"PROVED {name:40s} groups={groups} {mode:8s} ({16 * groups:2d} symbolic pairs, "
                f"{steps:4d} steps) in {time.monotonic() - tk:.2f}s"
            )
    for child_len in (16, 20):
        name = f"blake3_servil_neon_p11_pairs{child_len}_trunc{child_len}"
        for groups, in_place in [(0, False), (1, False), (2, False), (2, True)]:
            tk = time.monotonic()
            steps = prove_neon_kernel(neon_obj, name, child_len, groups, in_place=in_place)
            cases += 1
            mode = "in-place" if in_place else "disjoint"
            print(
                f"PROVED {name:40s} groups={groups} {mode:8s} ({11 * groups:2d} symbolic pairs, "
                f"{steps:4d} steps) in {time.monotonic() - tk:.2f}s"
            )
    print(f"prove_pairs_aarch64: all {cases} cases proved in {time.monotonic() - t0:.2f}s")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
