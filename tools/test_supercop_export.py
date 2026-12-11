#!/usr/bin/env python3
"""Causal / planted-fault self-tests for tools/supercop_export.py."""
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import supercop_export as se


class TestSupercopExport(unittest.TestCase):
    def test_deterministic_export_and_reproducible_tarball(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            se.export_all(td_p / "a")
            se.export_all(td_p / "b")
            self.assertEqual((td_p / "a" / "SHA256SUMS").read_text(), (td_p / "b" / "SHA256SUMS").read_text())
            se.write_reproducible_tarball(td_p / "a", td_p / "a.tar.gz")
            se.write_reproducible_tarball(td_p / "b", td_p / "b.tar.gz")
            self.assertEqual((td_p / "a.tar.gz").read_bytes(), (td_p / "b.tar.gz").read_bytes())

    def test_host_verify_passes_and_planted_faults_fail(self):
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            self.skipTest("no C compiler available")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            se.export_all(out, ["servil_ref"])
            # 1. Clean baseline passes
            se.verify_impl(out, "servil_ref", cc)

            hash_c = out / "crypto_hash" / "blake3" / "servil_ref" / "hash.c"
            orig = hash_c.read_text()

            # 2. Planted digest bug must fail vector verification
            hash_c.write_text(orig.replace("return 0;\n}", "out[0] ^= 1u;\n    return 0;\n}"))
            with self.assertRaises(RuntimeError):
                se.verify_impl(out, "servil_ref", cc)

            # 3. Planted constructor (.init_array) must fail readelf hygiene check on Linux
            if platform.system() == "Linux" and shutil.which("readelf"):
                hash_c.write_text(orig + "\nstatic volatile int bad_x; __attribute__((constructor)) static void bad_ctor(void) { bad_x = 1; }\n")
                with self.assertRaises(RuntimeError):
                    se.verify_impl(out, "servil_ref", cc)

            # 4. Planted syscall (getpid) must fail under SECCOMP_MODE_STRICT on Linux
            if platform.system() == "Linux":
                hash_c.write_text(
                    "#include <unistd.h>\n"
                    + orig.replace(
                        "if (inlen <= B3_CHUNK_LEN) {",
                        "if (getpid() < 0) return -1;\n    if (inlen <= B3_CHUNK_LEN) {",
                    )
                )
                with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
                    se.verify_impl(out, "servil_ref", cc)


if __name__ == "__main__":
    unittest.main()
