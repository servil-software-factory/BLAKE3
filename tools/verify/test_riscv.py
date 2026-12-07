"""Unit and planted-fault tests for the RISC-V Tier 2 symbolic verifier
(tools/verify/riscv64.py) and shared memory-contract invariants across
every ISA verifier (aarch64, x86, riscv64, thumb) (#633, #634).

    python3 -m unittest discover -s tools/verify -t tools/verify -p test_riscv.py
"""

from pathlib import Path
import unittest

from z3 import BitVec, BitVecVal, simplify

import aarch64
import riscv64
import thumb
import x86


def _rv_machine(code):
    regions = {
        "cv": riscv64.Region("cv", 32, False, lambda o: BitVecVal(o, 8)),
        "out": riscv64.Region("out", 64, True, None),
        "stack": riscv64.Region("stack", 4096, True, None),
        "return": riscv64.Region("return", 0, False, None),
    }
    return riscv64.Machine(code, regions)


class RiscvModelTests(unittest.TestCase):
    def test_addiw_sign_extends_and_wraps_32bit(self):
        # LLVM 18/19 expands `li` for 32-bit IV constants into `lui` + `addiw` (#633).
        code = {
            0: ("lui", ["s10", "0xbb67b"]),
            4: ("addiw", ["s10", "s10", "-0x17b"]),
            8: ("lui", ["s9", "0x6a09e"]),
            12: ("addiw", ["s9", "s9", "0x667"]),
            16: ("ret", []),
        }
        m = _rv_machine(code)
        riscv64.run(m, 0)
        self.assertEqual(simplify(m.x["s10"]).as_long(), 0xFFFFFFFFBB67AE85)
        self.assertEqual(simplify(m.x["s9"]).as_long(), 0x000000006A09E667)

    def test_addiw_overflow_wraps_low_32_and_sign_extends(self):
        # 0x7fffffff + 1 == 0x80000000 -> sign-extended 0xffffffff80000000.
        code = {
            0: ("lui", ["t0", "0x80000"]),
            4: ("addiw", ["t0", "t0", "-1"]),
            8: ("addiw", ["t0", "t0", "1"]),
            12: ("ret", []),
        }
        m = _rv_machine(code)
        riscv64.run(m, 0)
        self.assertEqual(simplify(m.x["t0"]).as_long(), 0xFFFFFFFF80000000)

    def test_emit_const32_loads_exact_iv_and_boundary_values(self):
        import sys
        tools_dir = str(Path(__file__).resolve().parents[1])
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import gen_riscv_scalar

        cases = [0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x00001000, 0x7FFFF800, 0x00000800, 0xFFFFF800, 0x00000000]
        for val in cases:
            lines = []
            gen_riscv_scalar.emit_const32(lines, "t0", val)
            code = {}
            pc = 0
            for line in lines:
                parts = line.strip().split(None, 1)
                mnem = parts[0]
                ops = [o.strip() for o in parts[1].split(",")]
                code[pc] = (mnem, ops)
                pc += 4
            code[pc] = ("ret", [])
            m = _rv_machine(code)
            riscv64.run(m, 0)
            want = val | 0xFFFFFFFF00000000 if (val & 0x80000000) else val
            self.assertEqual(simplify(m.x["t0"]).as_long(), want, f"emit_const32 failed for {val:#010x}")

    def test_shipped_riscv_kernel_avoids_li_pseudo_instruction(self):
        asm = (Path(__file__).resolve().parents[2] / "c" / "blake3_scalar_riscv64.S").read_text()
        for lineno, line in enumerate(asm.splitlines(), 1):
            stripped = line.split("//", 1)[0].strip()
            if not stripped:
                continue
            self.assertFalse(
                stripped.startswith("li ") or stripped.startswith("li\t"),
                f"c/blake3_scalar_riscv64.S:{lineno} uses assembler-dependent pseudo-op `li`: {line}",
            )

    def test_rejects_store_and_load_below_live_sp(self):
        # RISC-V has no red zone; any access below live sp must fail (#634).
        bad_store = {
            0: ("addi", ["sp", "sp", "-160"]),
            4: ("sd", ["s1", "-8(sp)"]),
            8: ("addi", ["sp", "sp", "160"]),
            12: ("ret", []),
        }
        with self.assertRaisesRegex(riscv64.Unproved, "below live stack pointer"):
            riscv64.run(_rv_machine(bad_store), 0)

        bad_load = {
            0: ("addi", ["sp", "sp", "-160"]),
            4: ("sd", ["s1", "0(sp)"]),
            8: ("addi", ["sp", "sp", "160"]),
            12: ("ld", ["s1", "-160(sp)"]),
            16: ("ret", []),
        }
        with self.assertRaisesRegex(riscv64.Unproved, "below live stack pointer"):
            riscv64.run(_rv_machine(bad_load), 0)

    def test_rejects_non_stack_sp_and_readonly_and_oob_and_symbolic_offset(self):
        m = _rv_machine({0: ("ret", [])})
        m.x["sp"] = riscv64.Ptr("out", 32)
        with self.assertRaisesRegex(riscv64.Unproved, "non-stack sp"):
            m.access(riscv64.Ptr("stack", 64), 8, True)

        m2 = _rv_machine({0: ("ret", [])})
        with self.assertRaisesRegex(riscv64.Unproved, "read-only"):
            m2.access(riscv64.Ptr("cv", 0), 4, True)

        with self.assertRaisesRegex(riscv64.Unproved, "outside"):
            m2.access(riscv64.Ptr("out", 61), 4, True)

        with self.assertRaisesRegex(riscv64.Unproved, "symbolic offset"):
            m2.access(riscv64.Ptr("out", BitVec("off", 64)), 4, True)


class UniversalMemoryContractTests(unittest.TestCase):
    """Every ISA verifier Machine in tools/verify must enforce the same core
    memory-safety invariants: no stack access below live sp/rsp (red_zone=0),
    no writes to read-only regions, and no out-of-bounds accesses."""

    def test_all_four_isa_machines_reject_stack_access_below_live_sp(self):
        # 1. AArch64: accepts access at sp, rejects below sp with exact reason.
        m_arm = aarch64.Machine(
            {},
            {"stack": aarch64.Region("stack", 4096, True, None)},
        )
        m_arm.x["sp"] = aarch64.Ptr("stack", 2048)
        self.assertIs(m_arm.access(aarch64.Ptr("stack", 2048), 8, True), m_arm.regions["stack"])
        with self.assertRaisesRegex(aarch64.Unproved, "below live stack pointer"):
            m_arm.access(aarch64.Ptr("stack", 2040), 8, True)

        # 2. x86-64: accepts access at rsp, rejects below rsp (red_zone=0),
        #    and honors configured red_zone (accepts inside, rejects below).
        m_x86 = x86.Machine(
            {},
            {"stack": aarch64.Region("stack", 4096, True, None)},
        )
        m_x86.x["rsp"] = aarch64.Ptr("stack", 2048)
        self.assertIs(m_x86.access(aarch64.Ptr("stack", 2048), 8, True), m_x86.regions["stack"])
        with self.assertRaisesRegex(aarch64.Unproved, "below live stack pointer"):
            m_x86.access(aarch64.Ptr("stack", 2040), 8, True)
        m_x86.red_zone = 128
        self.assertIs(m_x86.access(aarch64.Ptr("stack", 2040), 8, True), m_x86.regions["stack"])
        with self.assertRaisesRegex(aarch64.Unproved, "below live stack pointer"):
            m_x86.access(aarch64.Ptr("stack", 2048 - 136), 8, True)

        # 3. RISC-V (RV64I): accepts access at sp, rejects below sp with exact reason.
        m_rv = _rv_machine({})
        m_rv.x["sp"] = riscv64.Ptr("stack", 2048)
        self.assertIs(m_rv.access(riscv64.Ptr("stack", 2048), 8, True), m_rv.regions["stack"])
        with self.assertRaisesRegex(riscv64.Unproved, "below live stack pointer"):
            m_rv.access(riscv64.Ptr("stack", 2040), 8, True)

        # 4. Arm Cortex-M (Thumb-2 / MVE): accepts access at sp, rejects below sp.
        m_th = thumb.Machine(
            {},
            {
                "stack": thumb.Region("stack", 4096, True, None, align=8),
                "return": thumb.Region("return", 0, False, None, align=4),
            },
        )
        m_th.r["sp"] = thumb.Ptr("stack", 2048)
        self.assertIs(m_th.access(thumb.Ptr("stack", 2048), 4, True), m_th.regions["stack"])
        with self.assertRaisesRegex(thumb.Unproved, "below live stack pointer"):
            m_th.access(thumb.Ptr("stack", 2040), 4, True)

    def test_all_four_isa_machines_reject_readonly_write_and_oob(self):
        # Direct contract tests for shared mem_contract.check_memory_access.
        import mem_contract

        class _P:
            def __init__(self, r, o):
                self.region, self.offset = r, o

        class _R:
            def __init__(self, name, size, writable, lo=0, align=1):
                self.name, self.size, self.writable, self.lo, self.align = name, size, writable, lo, align

        class _E(Exception):
            pass

        regs = {"stack": _R("stack", 64, True, align=8), "ro": _R("ro", 32, False, lo=4, align=4), "rw": _R("rw", 32, True, lo=4, align=4)}
        sp = _P("stack", 32)
        self.assertIs(mem_contract.check_memory_access(regs, sp, _P("stack", 32), 8, True, ptr_cls=_P, err_cls=_E, req_align=8), regs["stack"])
        for bad_call in (
            lambda: mem_contract.check_memory_access(regs, sp, _P("stack", 24), 8, True, ptr_cls=_P, err_cls=_E),
            lambda: mem_contract.check_memory_access(regs, _P("rw", 0), _P("stack", 32), 8, True, ptr_cls=_P, err_cls=_E),
            lambda: mem_contract.check_memory_access(regs, sp, _P("ro", 4), 4, True, ptr_cls=_P, err_cls=_E),
            lambda: mem_contract.check_memory_access(regs, sp, _P("rw", 0), 4, False, ptr_cls=_P, err_cls=_E),
            lambda: mem_contract.check_memory_access(regs, sp, _P("rw", 30), 4, False, ptr_cls=_P, err_cls=_E),
            lambda: mem_contract.check_memory_access(regs, sp, _P("rw", 6), 4, False, ptr_cls=_P, err_cls=_E, req_align=4),
            lambda: mem_contract.check_memory_access(regs, sp, _P("rw", "sym"), 4, False, ptr_cls=_P, err_cls=_E, require_concrete_offset=False, req_align=4),
        ):
            with self.assertRaises(_E):
                bad_call()

        m_arm = aarch64.Machine({}, {"ro": aarch64.Region("ro", 32, False, None), "stack": aarch64.Region("stack", 64, True, None)})
        with self.assertRaises(aarch64.Unproved):
            m_arm.access(aarch64.Ptr("ro", 0), 4, True)
        with self.assertRaises(aarch64.Unproved):
            m_arm.access(aarch64.Ptr("ro", 30), 4, False)

        m_x86 = x86.Machine({}, {"ro": aarch64.Region("ro", 32, False, None), "stack": aarch64.Region("stack", 64, True, None)})
        m_x86.x["rsp"] = aarch64.Ptr("stack", 64)
        with self.assertRaises(aarch64.Unproved):
            m_x86.access(aarch64.Ptr("ro", 0), 4, True)
        with self.assertRaises(aarch64.Unproved):
            m_x86.access(aarch64.Ptr("ro", 30), 4, False)

        m_rv = _rv_machine({})
        with self.assertRaises(riscv64.Unproved):
            m_rv.access(riscv64.Ptr("cv", 0), 4, True)
        with self.assertRaises(riscv64.Unproved):
            m_rv.access(riscv64.Ptr("cv", 30), 4, False)

        m_th = thumb.Machine(
            {},
            {
                "ro": thumb.Region("ro", 32, False, None, align=4),
                "stack": thumb.Region("stack", 64, True, None, align=8),
                "return": thumb.Region("return", 0, False, None, align=4),
            },
        )
        with self.assertRaises(thumb.Unproved):
            m_th.access(thumb.Ptr("ro", 0), 4, True)
        with self.assertRaises(thumb.Unproved):
            m_th.access(thumb.Ptr("ro", 30), 4, False)


if __name__ == "__main__":
    unittest.main()
