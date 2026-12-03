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


def prove_kernel(obj, name, lanes_per_group, steps, groups, is_sme2):
    n = lanes_per_group * groups
    raw_init = byte_symbols("i_", max(32 * n, 1))
    key = byte_symbols("key", 32)
    regions = {
        "init": Region("init", max(32 * n, 1), False, lambda o: raw_init[o]),
        "key": Region("key", 32, False, lambda o: key[o]),
        "out": Region("out", max(16 * n, 1), True, None),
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


def prove_varlen_kernel(obj, name, step_list, order=None, null_order=False, is_sme2=True):
    # `step_list` is indexed by original slot index (may include 0-step skipped slots);
    # when `null_order=True`, pass `order = NULL` (`x2 = 0`, `n = len(step_list)`) to
    # formally verify the in-assembly pure-integer counting sort & `st == 0` copy!
    total = len(step_list)
    if null_order:
        order = list(range(total))
        n = total
    else:
        if order is None:
            order = [i for i, st in enumerate(step_list) if st > 0]
        n = len(order)
    raw_init = byte_symbols("i_", max(32 * total, 1))
    key = byte_symbols("key", 32)
    step_bytes = b"".join(int(st).to_bytes(4, "little") for st in step_list) if total else b"\x00\x00\x00\x00"
    order_bytes = b"".join(int(idx).to_bytes(8, "little") for idx in order) if (n and not null_order) else b"\x00" * 8
    regions = {
        "init": Region("init", max(32 * total, 1), False, lambda o: raw_init[o]),
        "steps": Region("steps", len(step_bytes), False, lambda o: BitVecVal(step_bytes[o], 8)),
        "order": Region("order", len(order_bytes), False, lambda o: BitVecVal(order_bytes[o], 8)),
        "key": Region("key", 32, False, lambda o: key[o]),
        "out": Region("out", max(16 * total, 1), True, None),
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
            if any(16 * idx + j not in out.bytes for j in range(16)):
                raise Unproved(f"{name}: scheduled output slot {idx} not wholly written")
        else:
            if any(16 * idx + j in out.bytes for j in range(16)):
                raise Unproved(f"{name}: unscheduled zero-step slot {idx} was overwritten")

    key_words = [simplify(w) for w in spec.words(key)]
    ctr0 = BitVecVal(0, 64)
    bl32 = BitVecVal(32, 32)
    f32 = ZeroExt(24, flags)
    zeros8 = [BitVecVal(0, 32)] * 8

    for idx in order:
        st_cnt = step_list[idx]
        lane_words = [simplify(w) for w in spec.words(raw_init[32 * idx : 32 * (idx + 1)])]
        prefix = lane_words[0:3]
        step_w = lane_words[3]
        state = lane_words[4:8]
        for st in range(st_cnt):
            msg = prefix + [step_w + BitVecVal(st, 32)] + state + zeros8
            state = spec.compress(key_words, msg, ctr0, bl32, f32)[:4]
        got = spec.words([out.bytes[16 * idx + j] for j in range(16)])
        for wi in range(4):
            if not same(got[wi], state[wi]):
                raise Unproved(f"{name} steps={step_list} order={order} null={null_order}: idx {idx} word {wi} differs!")
    return m.steps


def main():
    t0 = time.monotonic()
    sme2_obj = assemble("blake3_chain_sme2_aarch64.S", march="armv9-a+sme2")
    neon_obj = assemble("blake3_chain_neon_aarch64.S")
    cases = 0
    for steps, groups in [(0, 1), (1, 0), (1, 1), (2, 1), (3, 1), (2, 2)]:
        tk = time.monotonic()
        nsteps = prove_kernel(sme2_obj, "blake3_servil_sme2_chain32_trunc16", 18, steps, groups, True)
        cases += 1
        print(
            f"PROVED blake3_servil_sme2_chain32_trunc16     steps={steps} groups={groups} "
            f"({18 * groups:2d} symbolic lanes, {nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
        )
    # Prove single-entry zero-copy streaming varlen kernel across empty, small,
    # non-identity LPT order with skipped 0-step slots (proving unscheduled slots
    # are untouched!), exact simultaneous drain ([2]*18), integer-lane-only finish
    # ([4]*16 + [1,2,2,1]), multi-refill (20, 24), and lone >20-step outlier scalar
    # drain on BOTH an SME2 lane and an integer lane!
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
        # Lone SME2 outlier (>20 gap -> exits SME2 after 1 step, drains 21 steps scalar)
        ([22] + [1] * 17, None, False),
        # Lone integer-lane outliers (>20 gap on lane 16 AND lane 17 -> V_INT1->V_INT0 copy!)
        ([1] * 16 + [22, 1], None, False),
        ([1] * 17 + [22], None, False),
        # Phase-1 refills leading to lone outliers (both lane-17 and SME lane-0!)
        ([5] * 17 + [3, 24], None, False),
        ([2] * 16 + [5, 5, 25], None, False),
        # Phase-1 SME idle refill (`next == n` reached mid-refill -> L_p1_sme_idle on lanes 1..15)
        ([2] * 16 + [3, 3, 2], None, False),
        # Phase-2 burst clamped by integer lanes (d=2) while SME gap > 20, then lone SME outlier
        ([25] + [1] * 15 + [2, 2], None, False),
        # In-assembly pure-integer counting sort (order == NULL): all zeros (skips SME2!),
        # unsorted 24-chain wave with st == 0 gaps & ties, plus exact upper bounds
        # (n == 128, step == 64, and all 128 entries in one u8 bucket)!
        ([0, 0, 0, 0], None, True),
        ([1, 0, 4, 2, 3, 1, 2, 0, 3, 2, 1, 4, 2, 1, 3, 2, 1, 2, 3, 1, 2, 1, 3, 2], None, True),
        ([64] + [1] * 126 + [0], None, True),
        ([1] * 128, None, True),
    ]
    for sched, order, null_ord in varlen_cases:
        tk = time.monotonic()
        nsteps = prove_varlen_kernel(sme2_obj, "blake3_servil_sme2_chain32_varlen_trunc16", sched, order, null_ord)
        cases += 1
        n_eff = len(sched) if null_ord else (len(order) if order is not None else sum(1 for x in sched if x > 0))
        tag = "csort" if null_ord else "order"
        print(
            f"PROVED blake3_servil_sme2_chain32_varlen      {tag} n={n_eff:2d} sum={sum(sched):2d} "
            f"({nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
        )
    for steps, groups in [(0, 1), (1, 0), (1, 1), (2, 1), (3, 1), (2, 2)]:
        tk = time.monotonic()
        nsteps = prove_kernel(neon_obj, "blake3_servil_neon_p11_chain32_trunc16", 11, steps, groups, False)
        cases += 1
        print(
            f"PROVED blake3_servil_neon_p11_chain32_trunc16 steps={steps} groups={groups} "
            f"({11 * groups:2d} symbolic lanes, {nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
        )
    # Prove single-entry 11-lane NEON varlen kernel across empty, 1- and 2-chain
    # direct scalar fast paths (including rem0>rem1, rem0<rem1, rem0==rem1),
    # 3-chain Phase-1 -> Phase-2/Phase-3 compaction from both scalar and NEON
    # lanes, non-identity order with skipped 0-step slots, exact 11-lane tie,
    # multi-refill waves (15, 24), and pure-integer counting sort (order == NULL)
    # at upper bounds (n=128, step=64, all-zero, all-128 ties).
    neon_varlen_cases = [
        ([], None, False),
        ([2], None, False),
        ([3, 1], None, False),
        ([1, 3], None, False),
        ([2, 2], None, False),
        ([3, 2, 1], None, False),
        ([1, 3, 2], None, False),         # Scalar compaction moves 1->0 and 2->1!
        ([1, 1, 3], None, False),         # Scalar compaction moves 2->0!
        ([5, 2, 2], None, False),
        ([0, 3, 2, 0, 3, 2, 2, 2, 1, 1, 1, 1], [1, 4, 2, 5, 6, 7, 8, 9, 10, 11], False),
        ([2] * 11, None, False),
        ([2] + [1] * 9 + [2], None, False),  # Mixed scalar lane-0 + NEON lane-10 -> Phase 2!
        ([1] * 9 + [4, 2], None, False),
        ([1] * 10 + [4], None, False),
        ([65, 2, 1], None, False),        # External order with step > 64!
        ([3] * 11 + [2], None, False),    # Exact nz == 12 single-refill!
        ([4, 4, 3, 3, 3, 2, 2, 2, 2, 1, 1, 2, 2, 1, 1], None, False),
        ([4, 3, 3, 3, 2, 2, 2, 2, 2, 2, 1, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1], None, False),
        ([0, 0, 0, 0], None, True),
        ([1, 0, 4, 2, 3, 1, 2, 0, 3, 2, 1, 4, 2, 1, 3, 2, 1, 2, 3, 1, 2, 1, 3, 2], None, True),
        ([64] + [1] * 126 + [0], None, True),
        ([1] * 128, None, True),
    ]
    for sched, order, null_ord in neon_varlen_cases:
        tk = time.monotonic()
        nsteps = prove_varlen_kernel(neon_obj, "blake3_servil_neon_p11_chain32_varlen_trunc16", sched, order, null_ord, is_sme2=False)
        cases += 1
        n_eff = len(sched) if null_ord else (len(order) if order is not None else sum(1 for x in sched if x > 0))
        tag = "csort" if null_ord else "order"
        print(
            f"PROVED blake3_servil_neon_p11_chain32_varlen  {tag} n={n_eff:2d} sum={sum(sched):2d} "
            f"({nsteps:5d} steps) in {time.monotonic() - tk:.2f}s"
        )
    print(f"prove_chain_aarch64: all {cases} cases proved in {time.monotonic() - t0:.2f}s")


if __name__ == "__main__":
    main()
