#!/usr/bin/env python3
"""Unit tests for tools/gen_output_neon.py rolled 7-round NEON output8 kernel."""
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_output_neon as gen


class TestGenOutputNeon(unittest.TestCase):
    def test_neon_output8_uses_rolled_7_round_loop_and_rodata_schedule(self):
        asm = gen.emit_kernel("blake3_servil_neon_output8")
        self.assertIn("adrp x4, L_blake3_servil_neon_output8_sched", asm)
        self.assertIn(".section .rodata", asm)
        self.assertNotIn("adr x4,", asm)
        self.assertIn("mov w3, #7", asm)
        self.assertIn("subs w3, w3, #1", asm)
        self.assertIn("L_blake3_servil_neon_output8_sched:", asm)
        self.assertEqual(gen.FRAME, 704)
        self.assertLess(len(asm.splitlines()), 800, "rolled neon_output8 should stay compact (<800 lines)")

    def test_checked_in_asm_matches_generator(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            gen.main()
        asm = Path(__file__).resolve().parent.parent / "c" / "blake3_output_neon_aarch64.S"
        self.assertEqual(buf.getvalue(), asm.read_text())

    def test_all_aarch64_asm_files_are_execute_only_text_safe(self):
        """OpenBSD/arm64 maps `.text` execute-only (XOM): no AArch64 assembly
        file may emit data directives inside `.text` or read `.text` via `adr`
        or PC-relative literal `ldr`."""
        data_directives = {
            ".byte", ".2byte", ".4byte", ".8byte", ".hword", ".short",
            ".word", ".long", ".quad", ".ascii", ".asciz", ".string",
            ".zero", ".space",
        }
        c_dir = Path(__file__).resolve().parent.parent / "c"
        aarch64_files = sorted(c_dir.glob("*aarch64*.S"))
        self.assertTrue(aarch64_files, "expected AArch64 assembly files in c/")
        for path in aarch64_files:
            in_rodata = False
            for lineno, raw in enumerate(path.read_text().splitlines(), 1):
                line = raw.split("//", 1)[0].strip()
                if not line or line.startswith("#"):
                    continue
                if line == ".section .rodata":
                    in_rodata = True
                    continue
                if line in (".text", ".section .text"):
                    in_rodata = False
                    continue
                if in_rodata:
                    continue
                # Strip any leading label prefix (`lbl: insn`).
                while ":" in line:
                    head, rest = line.split(":", 1)
                    if head and all(c.isalnum() or c in "_.$" for c in head):
                        line = rest.strip()
                    else:
                        break
                if not line:
                    continue
                toks = line.split()
                mnem = toks[0].lower()
                self.assertNotEqual(
                    mnem, "adr",
                    f"{path.name}:{lineno}: `adr` in .text breaks execute-only `.text` (XOM): {line}",
                )
                self.assertNotIn(
                    mnem, data_directives,
                    f"{path.name}:{lineno}: inline data directive in .text breaks XOM: {line}",
                )
                if mnem in ("ldr", "ldrsw") and "[" not in line:
                    self.fail(
                        f"{path.name}:{lineno}: PC-relative literal `{mnem}` in .text breaks XOM: {line}"
                    )


if __name__ == "__main__":
    unittest.main()
