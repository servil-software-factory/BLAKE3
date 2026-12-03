#!/usr/bin/env python3
"""Formally prove c/blake3_chain_x86-64_unix.S (AVX-512 32-lane double-pumped,
16-lane, and single-entry 16-lane varlen; AVX2 8-lane and single-entry 8-lane
varlen fused multi-step 32-byte hash-chain kernels, #584) equal to iterated
BLAKE3's Lean spec for ALL 32-byte chain inputs, keys, wrapping u32 start
steps, and flags under the System V x86-64 ABI.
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
    obj = os.path.join(tempfile.mkdtemp(), "blake3_chain_x86.o")
    src = os.path.join(ROOT, "c", "blake3_chain_x86-64_unix.S")
    clang = x86.tool("clang")
    subprocess.run([clang, "--target=x86_64-linux-gnu", "-c", src, "-o", obj], check=True)
    return x86.link(obj)


def prove_fixed(so, name, lanes_per_group, steps, groups):
    n = lanes_per_group * groups
    raw_init = byte_symbols("i_", max(32 * n, 1))
    key = byte_symbols("key", 32)
    regions = {
        "init": Region("init", max(32 * n, 1), False, lambda o: raw_init[o]),
        "key": Region("key", 32, False, lambda o: key[o]),
        "out": Region("out", max(16 * n, 1), True, None),
    }
    flags = BitVec("flags", 8)
    junk_flags = BitVec("junk_flags", 32)
    junk_steps = BitVec("junk_steps", 32)
    args = [
        Ptr("init", 0),
        BitVecVal(groups, 64),
        Ptr("key", 0),
        Concat(junk_flags, ZeroExt(24, flags)),
        Ptr("out", 0),
        Concat(junk_steps, BitVecVal(steps, 32)),
    ]
    s = prove_x86.Setup(so, name, regions, args)
    m = s.run()

    out = m.regions["out"]
    if groups == 0 or steps == 0:
        if out.bytes:
            raise Unproved(f"{name}: groups={groups} steps={steps} wrote output bytes")
        return m.steps

    if any(i not in out.bytes for i in range(16 * n)):
        raise Unproved(f"{name}: output not wholly written")

    key_words = [simplify(w) for w in spec.words(key)]
    ctr0 = BitVecVal(0, 64)
    bl32 = BitVecVal(32, 32)
    f32 = ZeroExt(24, flags)
    zeros8 = [BitVecVal(0, 32)] * 8

    for lane in range(n):
        lane_words = [simplify(w) for w in spec.words(raw_init[32 * lane : 32 * (lane + 1)])]
        prefix = lane_words[0:3]
        step_w = lane_words[3]
        state = lane_words[4:8]
        for st in range(steps):
            msg = prefix + [step_w + BitVecVal(st, 32)] + state + zeros8
            state = spec.compress(key_words, msg, ctr0, bl32, f32)[:4]
        got = spec.words([out.bytes[16 * lane + j] for j in range(16)])
        for wi in range(4):
            if not same(got[wi], state[wi]):
                raise Unproved(f"{name} steps={steps} groups={groups}: lane {lane} word {wi} differs!")
    return m.steps


def prove_varlen(so, name, steps_list, use_csort=False):
    n_total = len(steps_list)
    if use_csort:
        order_list = None
        arg_n = n_total
        expected_written = list(range(n_total))
    else:
        order_list = sorted([i for i, st in enumerate(steps_list) if st > 0], key=lambda i: -steps_list[i])
        arg_n = len(order_list)
        expected_written = order_list

    raw_init = byte_symbols("i_", max(32 * n_total, 1))
    key = byte_symbols("key", 32)
    steps_bytes = b"".join(int(st).to_bytes(4, "little") for st in steps_list) or b"\x00"
    regions = {
        "init": Region("init", max(32 * n_total, 1), False, lambda o: raw_init[o]),
        "steps": Region("steps", len(steps_bytes), False, lambda o: BitVecVal(steps_bytes[o], 8)),
        "key": Region("key", 32, False, lambda o: key[o]),
        "out": Region("out", max(16 * n_total, 1), True, None),
    }
    if order_list is not None:
        order_bytes = b"".join(int(i).to_bytes(8, "little") for i in order_list) or b"\x00"
        regions["order"] = Region("order", len(order_bytes), False, lambda o: BitVecVal(order_bytes[o], 8))
        order_arg = Ptr("order", 0)
    else:
        order_arg = BitVecVal(0, 64)

    flags = BitVec("flags", 8)
    n_and_flags = Concat(ZeroExt(24, flags), BitVecVal(arg_n, 32))
    args = [
        Ptr("init", 0),
        Ptr("steps", 0),
        order_arg,
        n_and_flags,
        Ptr("key", 0),
        Ptr("out", 0),
    ]
    s = prove_x86.Setup(so, name, regions, args)
    m = s.run()

    out = m.regions["out"]
    expected_byte_set = {16 * idx + j for idx in expected_written for j in range(16)}
    if set(out.bytes.keys()) != expected_byte_set:
        raise Unproved(f"{name} csort={use_csort} steps={steps_list}: written byte set mismatch")

    key_words = [simplify(w) for w in spec.words(key)]
    ctr0 = BitVecVal(0, 64)
    bl32 = BitVecVal(32, 32)
    f32 = ZeroExt(24, flags)
    zeros8 = [BitVecVal(0, 32)] * 8

    for idx in expected_written:
        lane_words = [simplify(w) for w in spec.words(raw_init[32 * idx : 32 * (idx + 1)])]
        prefix = lane_words[0:3]
        step_w = lane_words[3]
        state = lane_words[4:8]
        for st in range(steps_list[idx]):
            msg = prefix + [step_w + BitVecVal(st, 32)] + state + zeros8
            state = spec.compress(key_words, msg, ctr0, bl32, f32)[:4]
        got = spec.words([out.bytes[16 * idx + j] for j in range(16)])
        for wi in range(4):
            if not same(got[wi], state[wi]):
                raise Unproved(f"{name} csort={use_csort} idx={idx} st={steps_list[idx]}: word {wi} differs!")
    return m.steps


def main():
    t0 = time.monotonic()
    so = assemble_so()
    cases = 0
    for name, lpg in [
        ("blake3_servil_avx512_chain32_x32_trunc16", 32),
        ("blake3_servil_avx512_chain32_trunc16", 16),
        ("blake3_servil_avx2_chain32_trunc16", 8),
    ]:
        for steps, groups in [(0, 1), (1, 0), (1, 1), (2, 1), (3, 1), (2, 2)]:
            tk = time.monotonic()
            nsteps = prove_fixed(so, name, lpg, steps, groups)
            cases += 1
            print(
                f"PROVED {name:42s} steps={steps} groups={groups} "
                f"({lpg * groups:2d} symbolic lanes, {nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
            )

    # Varlen proofs: cover empty, all-zero, lone scalar, sub-width, tied
    # SIMD-terminated exit (fin_loop -> jz done), full-width + refill,
    # lone-outlier scalar tail drain, csort capacity bounds (n=128, step=64),
    # and external order != NULL with step > 64!
    varlen_cases = [
        ("blake3_servil_avx512_chain32_varlen_trunc16", [
            ([], False),
            ([], True),
            ([0, 0, 0], True),
            ([3], False),
            ([0, 2, 0], True),
            ([0, 2, 0], False),
            ([2, 2, 2], True),
            ([2, 2, 2], False),
            ([3, 1, 2], True),
            ([4, 2, 2, 1], False),
            ([65, 2, 1], False),
            ([2] * 17, True),
            # 18 chains (> 16 lanes): tests initial 16 fill + refill + lone-outlier scalar drain!
            ([0, 4, 1, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2], True),
            ([4, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2], False),
            # csort exact upper bounds: n=128 & step=64 (exercises V_CNT[64] and V_ORD[127]).
            ([64] + [1] * 126 + [0], True),
            ([1] * 128, True),
            # External-order path with arg_n=129 (> csort 128 cap) & skipped slot 0 (n_total=130).
            ([0] + [1] * 129, False),
        ]),
        ("blake3_servil_avx2_chain32_varlen_trunc16", [
            ([], False),
            ([], True),
            ([0, 0, 0], True),
            ([3], False),
            ([0, 2, 0], True),
            ([0, 2, 0], False),
            ([2, 2, 2], True),
            ([2, 2, 2], False),
            ([3, 1, 2], True),
            ([4, 2, 2, 1], False),
            ([65, 2, 1], False),
            ([2] * 9, True),
            # 10 chains (> 8 lanes): tests initial 8 fill + refill + lone-outlier scalar drain!
            ([0, 4, 1, 2, 1, 1, 1, 1, 1, 1, 2], True),
            ([4, 2, 1, 1, 1, 1, 1, 1, 1, 2], False),
            # csort exact upper bounds: n=128 & step=64 (exercises V_CNT[64] and V_ORD[127]).
            ([64] + [1] * 126 + [0], True),
            ([1] * 128, True),
            # External-order path with arg_n=129 (> csort 128 cap) & skipped slot 0 (n_total=130).
            ([0] + [1] * 129, False),
        ]),
    ]
    for name, clist in varlen_cases:
        for steps_list, use_csort in clist:
            tk = time.monotonic()
            nsteps = prove_varlen(so, name, steps_list, use_csort=use_csort)
            cases += 1
            print(
                f"PROVED {name:42s} csort={str(use_csort):5s} n={len(steps_list):2d} "
                f"({nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
            )

    print(f"prove_chain_x86: all {cases} cases proved in {time.monotonic() - t0:.2f}s")


if __name__ == "__main__":
    main()
    # Let the OS reclaim Z3's 65-step symbolic DAGs directly instead of
    # spending minutes tearing down C++ refcounts in AstRef.__del__.
    sys.stdout.flush()
    os._exit(0)
