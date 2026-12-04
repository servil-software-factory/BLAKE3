#!/usr/bin/env python3
"""Formally prove c/blake3_chain_sme2_aarch64.S (18-lane AArch64 SME2 + 2-integer
hybrid fused 32-byte hash-chain kernel, #584) equal to iterated BLAKE3's Lean
spec for ALL 32-byte chain inputs, keys, wrapping u32 start steps, and flags
under AAPCS64.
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


def prove_kernel(obj, name, lanes_per_group, steps, groups, is_sme2, in_bytes=32, out_bytes=16):
    n = lanes_per_group * groups
    in_words = in_bytes // 4
    out_words = out_bytes // 4
    raw_init = byte_symbols("i_", max(in_bytes * n, 1))
    key = byte_symbols("key", 32)
    regions = {
        "init": Region("init", max(in_bytes * n, 1), False, lambda o: raw_init[o]),
        "key": Region("key", 32, False, lambda o: key[o]),
        "out": Region("out", max(out_bytes * n, 1), True, None),
    }
    real = aarch64.disassemble
    aarch64.disassemble = lambda o, a, b: real(o, a, b, llvm=True)
    try:
        s = Setup(obj, name, name + "_end", regions)
    finally:
        aarch64.disassemble = real

    flags = BitVec("flags", 8)
    junk_flags = BitVec("junk_flags", 32)
    junk_steps = BitVec("junk_steps", 32)
    flags_arg = Concat(junk_flags, ZeroExt(24, flags))
    steps_arg = Concat(junk_steps, BitVecVal(steps, 32))
    m = s.m
    if is_sme2:
        m.x[0] = Ptr("init", 0)
        m.x[1] = Ptr("key", 0)
        m.x[2] = flags_arg
        m.x[3] = steps_arg
        m.x[4] = Ptr("out", 0)
        m.x[5] = BitVecVal(groups, 64)
    else:
        m.x[0] = Ptr("init", 0)
        m.x[1] = BitVecVal(groups, 64)
        m.x[2] = Ptr("key", 0)
        m.x[3] = flags_arg
        m.x[4] = Ptr("out", 0)
        m.x[5] = steps_arg
    s.run_and_check_abi()

    if is_sme2:
        if not same(m.x[0], BitVecVal(16, 64)):
            raise Unproved(f"{name}: expected return 16, got {m.x[0]}")
        if getattr(m, "streaming", False) or getattr(m, "za", None) is not None:
            raise Unproved(f"{name}: SME streaming/ZA left enabled")

    out = m.regions["out"]
    if groups == 0 or steps == 0:
        if out.bytes:
            raise Unproved(f"{name}: groups={groups} steps={steps} wrote output bytes")
        return m.steps

    if any(i not in out.bytes for i in range(out_bytes * n)):
        raise Unproved(f"{name}: output not wholly written")

    key_words = [simplify(w) for w in spec.words(key)]
    ctr0 = BitVecVal(0, 64)
    bl = BitVecVal(in_bytes, 32)
    f32 = ZeroExt(24, flags)
    zeros_tail = [BitVecVal(0, 32)] * (16 - in_words)

    for lane in range(n):
        lane_words = [simplify(w) for w in spec.words(raw_init[in_bytes * lane : in_bytes * (lane + 1)])]
        prefix = lane_words[0:3]
        step_w = lane_words[3]
        state = lane_words[4:in_words]
        for st in range(steps):
            msg = prefix + [step_w + BitVecVal(st, 32)] + state + zeros_tail
            state = spec.compress(key_words, msg, ctr0, bl, f32)[:out_words]
        got = spec.words([out.bytes[out_bytes * lane + j] for j in range(out_bytes)])
        for wi in range(out_words):
            if not same(got[wi], state[wi]):
                raise Unproved(f"{name} steps={steps} groups={groups}: lane {lane} word {wi} differs!")
    return m.steps


def prove_varlen_kernel(obj, name, step_list, order=None, null_order=False, is_sme2=True, in_bytes=32, out_bytes=16):
    total = len(step_list)
    in_words = in_bytes // 4
    out_words = out_bytes // 4
    if null_order:
        order = list(range(total))
        n = total
    else:
        if order is None:
            order = [i for i, st in enumerate(step_list) if st > 0]
        n = len(order)
    raw_init = byte_symbols("i_", max(in_bytes * total, 1))
    key = byte_symbols("key", 32)
    step_bytes = b"".join(int(st).to_bytes(4, "little") for st in step_list) if total else b"\x00\x00\x00\x00"
    order_bytes = b"".join(int(idx).to_bytes(8, "little") for idx in order) if (n and not null_order) else b"\x00" * 8
    regions = {
        "init": Region("init", max(in_bytes * total, 1), False, lambda o: raw_init[o]),
        "steps": Region("steps", len(step_bytes), False, lambda o: BitVecVal(step_bytes[o], 8)),
        "order": Region("order", len(order_bytes), False, lambda o: BitVecVal(order_bytes[o], 8)),
        "key": Region("key", 32, False, lambda o: key[o]),
        "out": Region("out", max(out_bytes * total, 1), True, None),
    }
    real = aarch64.disassemble
    aarch64.disassemble = lambda o, a, b: real(o, a, b, llvm=True)
    try:
        s = Setup(obj, name, name + "_end", regions)
    finally:
        aarch64.disassemble = real

    flags = BitVec("flags", 8)
    junk_flags = BitVec("junk_flags", 32)
    m = s.m
    m.x[0] = Ptr("init", 0)
    m.x[1] = Ptr("steps", 0)
    m.x[2] = BitVecVal(0, 64) if null_order else Ptr("order", 0)
    m.x[3] = BitVecVal(n, 64)
    m.x[4] = Ptr("key", 0)
    m.x[5] = Concat(junk_flags, ZeroExt(24, flags))
    m.x[6] = Ptr("out", 0)
    s.run_and_check_abi()

    if is_sme2:
        if not same(m.x[0], BitVecVal(16, 64)):
            raise Unproved(f"{name}: expected return 16, got {m.x[0]}")
        if getattr(m, "streaming", False) or getattr(m, "za", None) is not None:
            raise Unproved(f"{name}: SME streaming/ZA left enabled")

    out = m.regions["out"]
    if n == 0:
        if out.bytes:
            raise Unproved(f"{name}: n=0 wrote output bytes")
        return m.steps

    scheduled = set(order)
    for idx in range(total):
        if idx in scheduled:
            if any(out_bytes * idx + j not in out.bytes for j in range(out_bytes)):
                raise Unproved(f"{name}: scheduled output slot {idx} not wholly written")
        else:
            if any(out_bytes * idx + j in out.bytes for j in range(out_bytes)):
                raise Unproved(f"{name}: unscheduled zero-step slot {idx} was overwritten")

    key_words = [simplify(w) for w in spec.words(key)]
    ctr0 = BitVecVal(0, 64)
    bl = BitVecVal(in_bytes, 32)
    f32 = ZeroExt(24, flags)
    zeros_tail = [BitVecVal(0, 32)] * (16 - in_words)

    for idx in order:
        st_cnt = step_list[idx]
        lane_words = [simplify(w) for w in spec.words(raw_init[in_bytes * idx : in_bytes * (idx + 1)])]
        prefix = lane_words[0:3]
        step_w = lane_words[3]
        state = lane_words[4:in_words]
        for st in range(st_cnt):
            msg = prefix + [step_w + BitVecVal(st, 32)] + state + zeros_tail
            state = spec.compress(key_words, msg, ctr0, bl, f32)[:out_words]
        got = spec.words([out.bytes[out_bytes * idx + j] for j in range(out_bytes)])
        for wi in range(out_words):
            if not same(got[wi], state[wi]):
                raise Unproved(f"{name} steps={step_list} order={order} null={null_order}: idx {idx} word {wi} differs!")
    return m.steps


def main():
    t0 = time.monotonic()
    sme2_obj = assemble("blake3_chain_sme2_aarch64.S", march="armv9-a+sme2")
    neon_obj = assemble("blake3_chain_neon_aarch64.S")
    cases = 0
    for kname, ib, ob in [
        ("blake3_servil_sme2_chain32_trunc16", 32, 16),
        ("blake3_servil_sme2_chain36_trunc20", 36, 20),
    ]:
        for steps, groups in [(0, 1), (1, 0), (1, 1), (2, 1), (3, 1), (2, 2)]:
            tk = time.monotonic()
            nsteps = prove_kernel(sme2_obj, kname, 19, steps, groups, True, in_bytes=ib, out_bytes=ob)
            cases += 1
            print(
                f"PROVED {kname:42s} steps={steps} groups={groups} "
                f"({19 * groups:2d} symbolic lanes, {nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
            )
    varlen_cases = [
        ([], None, False),
        ([2], None, False),
        ([3, 1], None, False),
        ([3, 2, 1], None, False),
        ([0, 3, 2, 0, 3, 2, 2, 2, 1, 1, 1, 1, 1, 1], [1, 4, 2, 5, 6, 7, 8, 9, 10, 11, 12, 13], False),
        ([2] * 18, None, False),
        ([3, 3, 2, 2, 2, 2, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 2, 1], None, False),
        ([4] * 16 + [1, 2, 2, 1], None, False),
        ([4, 4, 3, 3, 3, 3, 2, 2, 2, 2, 2, 2, 2, 2, 1, 1, 2, 1, 2, 1], None, False),
        ([4, 3, 3, 3, 3, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 1, 1, 1, 2, 2, 1, 1, 1, 1], None, False),
        ([22] + [1] * 17, None, False),
        ([1] * 16 + [22, 1], None, False),
        ([1] * 17 + [22], None, False),
        ([5] * 17 + [3, 24], None, False),
        ([2] * 16 + [5, 5, 25], None, False),
        ([2] * 16 + [3, 3, 2], None, False),
        ([25] + [1] * 15 + [2, 2], None, False),
        ([0, 0, 0, 0], None, True),
        ([1, 0, 4, 2, 3, 1, 2, 0, 3, 2, 1, 4, 2, 1, 3, 2, 1, 2, 3, 1, 2, 1, 3, 2], None, True),
        ([64] + [1] * 126 + [0], None, True),
        ([1] * 128, None, True),
    ]
    for kname, ib, ob in [
        ("blake3_servil_sme2_chain32_varlen_trunc16", 32, 16),
        ("blake3_servil_sme2_chain36_varlen_trunc20", 36, 20),
    ]:
        for sched, order, null_ord in varlen_cases:
            tk = time.monotonic()
            nsteps = prove_varlen_kernel(sme2_obj, kname, sched, order, null_ord, is_sme2=True, in_bytes=ib, out_bytes=ob)
            cases += 1
            n_eff = len(sched) if null_ord else (len(order) if order is not None else sum(1 for x in sched if x > 0))
            tag = "csort" if null_ord else "order"
            print(
                f"PROVED {kname:42s} {tag} n={n_eff:3d} sum={sum(sched):3d} "
                f"({nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
            )
    for kname, ib, ob in [
        ("blake3_servil_neon_p11_chain32_trunc16", 32, 16),
        ("blake3_servil_neon_p11_chain36_trunc20", 36, 20),
    ]:
        for steps, groups in [(0, 1), (1, 0), (1, 1), (2, 1), (3, 1), (2, 2)]:
            tk = time.monotonic()
            nsteps = prove_kernel(neon_obj, kname, 11, steps, groups, False, in_bytes=ib, out_bytes=ob)
            cases += 1
            print(
                f"PROVED {kname:42s} steps={steps} groups={groups} "
                f"({11 * groups:2d} symbolic lanes, {nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
            )
    neon_varlen_cases = [
        ([], None, False),
        ([2], None, False),
        ([3, 1], None, False),
        ([1, 3], None, False),
        ([2, 2], None, False),
        ([3, 2, 1], None, False),
        ([1, 3, 2], None, False),
        ([1, 1, 3], None, False),
        ([5, 2, 2], None, False),
        ([0, 3, 2, 0, 3, 2, 2, 2, 1, 1, 1, 1], [1, 4, 2, 5, 6, 7, 8, 9, 10, 11], False),
        ([2] * 11, None, False),
        ([2] + [1] * 9 + [2], None, False),
        ([1] * 9 + [4, 2], None, False),
        ([1] * 10 + [4], None, False),
        ([65, 2, 1], None, False),
        ([3] * 11 + [2], None, False),
        ([4, 4, 3, 3, 3, 2, 2, 2, 2, 1, 1, 2, 2, 1, 1], None, False),
        ([4, 3, 3, 3, 2, 2, 2, 2, 2, 2, 1, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1], None, False),
        ([0, 0, 0, 0], None, True),
        ([1, 0, 4, 2, 3, 1, 2, 0, 3, 2, 1, 4, 2, 1, 3, 2, 1, 2, 3, 1, 2, 1, 3, 2], None, True),
        ([64] + [1] * 126 + [0], None, True),
        ([1] * 128, None, True),
    ]
    for kname, ib, ob in [
        ("blake3_servil_neon_p11_chain32_varlen_trunc16", 32, 16),
        ("blake3_servil_neon_p11_chain36_varlen_trunc20", 36, 20),
    ]:
        for sched, order, null_ord in neon_varlen_cases:
            tk = time.monotonic()
            nsteps = prove_varlen_kernel(neon_obj, kname, sched, order, null_ord, is_sme2=False, in_bytes=ib, out_bytes=ob)
            cases += 1
            n_eff = len(sched) if null_ord else (len(order) if order is not None else sum(1 for x in sched if x > 0))
            tag = "csort" if null_ord else "order"
            print(
                f"PROVED {kname:42s} {tag} n={n_eff:3d} sum={sum(sched):3d} "
                f"({nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
            )
    print(f"prove_chain_aarch64: all {cases} cases proved in {time.monotonic() - t0:.2f}s")


if __name__ == "__main__":
    main()
