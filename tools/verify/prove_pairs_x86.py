#!/usr/bin/env python3
"""Formally prove c/blake3_pairs_x86-64_unix.S (all six direct-load
pairs{16,20}_trunc{16,20} kernels: AVX-512 x32, AVX-512 x16, AVX2 x8) equal to
BLAKE3's Lean spec for ALL children, prefixes, keys, flags, and start_u
(including symbolic start_u across 32-bit wraparound and in-place folding)
across groups in {0, 1, 2}.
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
from z3 import BitVec, BitVecVal, Concat, ZeroExt, simplify


def assemble_so():
    obj = os.path.join(tempfile.mkdtemp(), "blake3_pairs_x86.o")
    src = os.path.join(ROOT, "c", "blake3_pairs_x86-64_unix.S")
    clang = x86.tool("clang")
    subprocess.run([clang, "--target=x86_64-linux-gnu", "-c", src, "-o", obj], check=True)
    return x86.link(obj)


def prove_kernel(so, name, lanes_per_group, child_len, groups, in_place=False):
    n = lanes_per_group * groups
    pair_bytes = 2 * child_len
    msg_bytes = 16 + pair_bytes
    out_words = child_len // 4
    pad_words = 16 - (msg_bytes // 4)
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
    start_u = BitVec("start_u", 32)
    flags = BitVec("flags", 8)
    start_and_flags = Concat(ZeroExt(24, flags), start_u)
    args = [
        in_ptr,
        BitVecVal(groups, 64),
        Ptr("prefix", 0),
        start_and_flags,
        Ptr("key", 0),
        out_ptr,
    ]
    s = prove_x86.Setup(so, name, regions, args)
    m = s.run()

    out = m.regions[out_name]
    if groups == 0:
        if out.bytes:
            raise Unproved(f"{name}: groups=0 wrote output bytes")
        return m.steps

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
    return m.steps


def main():
    t0 = time.monotonic()
    so = assemble_so()
    specs = []
    for child_len in (16, 20):
        specs.extend([
            (f"blake3_servil_avx512_pairs{child_len}_x32_trunc{child_len}", 32, child_len),
            (f"blake3_servil_avx512_pairs{child_len}_trunc{child_len}", 16, child_len),
            (f"blake3_servil_avx2_pairs{child_len}_trunc{child_len}", 8, child_len),
        ])
    cases = 0
    for name, lpg, child_len in specs:
        for groups, in_place in [(0, False), (1, False), (2, False), (2, True)]:
            tk = time.monotonic()
            steps = prove_kernel(so, name, lpg, child_len, groups, in_place=in_place)
            cases += 1
            mode = "in-place" if in_place else "disjoint"
            print(
                f"PROVED {name:42s} groups={groups} {mode:8s} ({lpg * groups:2d} symbolic pairs, "
                f"{steps:4d} steps) in {time.monotonic() - tk:.2f}s"
            )
    print(f"prove_pairs_x86: all {cases} cases proved in {time.monotonic() - t0:.2f}s")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
