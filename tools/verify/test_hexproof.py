#!/usr/bin/env python3
"""Unit tests for tools/verify/hexproof.py (pure-Lean machine-code runner)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

VERIFY_DIR = Path(__file__).resolve().parent
API_DIR = VERIFY_DIR / "api"
for d in (str(VERIFY_DIR), str(API_DIR)):
    if d not in sys.path:
        sys.path.insert(0, d)

import hexproof as hp  # noqa: E402
import run as api_run  # noqa: E402


def _make_tar_gz(path: Path, entries: dict[str, bytes], *, symlink: tuple[str, str] | None = None) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in entries.items():
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        if symlink is not None:
            ti = tarfile.TarInfo(name=symlink[0])
            ti.type = tarfile.SYMTYPE
            ti.linkname = symlink[1]
            tf.addfile(ti)


class HexproofRunnerTests(unittest.TestCase):
    def test_manifest_pins_match_api_runner_and_well_formed(self) -> None:
        self.assertEqual(hp.RUST_TOOLCHAIN, api_run.RUST_TOOLCHAIN)
        self.assertEqual(hp.LEAN_VERSION, api_run.LEAN_VERSION)
        self.assertIn(hp.ARM64_TARGET, api_run.RUST_TARGETS)
        self.assertIn(hp.X86_LINUX_TARGET, api_run.RUST_TARGETS)
        self.assertEqual(len(hp.HEXPROOF_COMMIT), 40)
        int(hp.HEXPROOF_COMMIT, 16)
        self.assertEqual(len(hp.HEXPROOF_ARCHIVE_SHA256), 64)
        int(hp.HEXPROOF_ARCHIVE_SHA256, 16)
        self.assertEqual(len(hp.ARM64_RLIB_KERNELS), len(set(hp.ARM64_RLIB_KERNELS)))
        self.assertEqual(len(hp.X86_RLIB_KERNELS), len(set(hp.X86_RLIB_KERNELS)))
        self.assertEqual(len(hp.X86_DARWIN_RLIB_KERNELS), len(set(hp.X86_DARWIN_RLIB_KERNELS)))
        self.assertEqual(hp.DISTINCT_ENTRY_POINTS, len(hp.ARM64_RLIB_KERNELS) + len(hp.X86_RLIB_KERNELS))
        self.assertTrue(set(hp.X86_DARWIN_RLIB_KERNELS).issubset(set(hp.X86_RLIB_KERNELS)))

    def test_verify_sha256_and_safe_extract_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_tar = root / "good.tar.gz"
            _make_tar_gz(good_tar, {"hexproof-abc/verify.sh": b"#!/bin/sh\n", "hexproof-abc/lakefile.toml": b""})
            digest = hp.file_sha256(good_tar)
            hp.verify_sha256(good_tar, digest)
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                hp.verify_sha256(good_tar, "0" * 64)

            extracted = hp.safe_extract_tar_gz(good_tar, root / "out-good")
            self.assertEqual(extracted.name, "hexproof-abc")
            self.assertTrue((extracted / "verify.sh").is_file())

            # Path traversal rejected fail-closed.
            bad_trav = root / "trav.tar.gz"
            _make_tar_gz(bad_trav, {"hexproof-abc/../../evil": b"x"})
            with self.assertRaisesRegex(RuntimeError, "unsafe tar path"):
                hp.safe_extract_tar_gz(bad_trav, root / "out-trav")

            # Symlinks and FIFOs rejected fail-closed (allowlist regular files + dirs only).
            bad_link = root / "link.tar.gz"
            _make_tar_gz(bad_link, {"hexproof-abc/a": b"x"}, symlink=("hexproof-abc/s", "/etc/passwd"))
            with self.assertRaisesRegex(RuntimeError, "non-regular tar member"):
                hp.safe_extract_tar_gz(bad_link, root / "out-link")

            bad_fifo = root / "fifo.tar.gz"
            with tarfile.open(bad_fifo, "w:gz") as tf:
                ti = tarfile.TarInfo(name="hexproof-abc/pipe")
                ti.type = tarfile.FIFOTYPE
                tf.addfile(ti)
            with self.assertRaisesRegex(RuntimeError, "non-regular tar member"):
                hp.safe_extract_tar_gz(bad_fifo, root / "out-fifo")

    def test_verify_audit_output_exact_kernel_set_fail_closed(self) -> None:
        expected = ("k_a", "k_b")
        good = "PASS [k_a] foo.rlib\nPASS [k_b] foo.rlib\n"
        self.assertEqual(hp.verify_audit_output(good, "", expected, "t"), ["k_a", "k_b"])
        # Duplicate PASS line must fail closed.
        dup = "PASS [k_a] foo.rlib\nPASS [k_a] foo.rlib\n"
        with self.assertRaisesRegex(RuntimeError, "duplicate PASS"):
            hp.verify_audit_output(dup, "", expected, "t")
        # Unexpected / FAIL / ERROR lines must fail closed.
        with self.assertRaisesRegex(RuntimeError, "reported failure"):
            hp.verify_audit_output(good + "FAIL [k_c] bad\n", "", expected, "t")
        with self.assertRaisesRegex(RuntimeError, "unexpected hexproof output"):
            hp.verify_audit_output(good + "SKIP [k_c]\n", "", expected, "t")
        with self.assertRaisesRegex(RuntimeError, "kernel set mismatch"):
            hp.verify_audit_output("PASS [k_a] foo.rlib\n", "", expected, "t")

    def test_parse_core_rlib_from_cargo_json(self) -> None:
        lines = "\n".join([
            json.dumps({"reason": "compiler-artifact", "target": {"name": "blake3_servil_version"}, "filenames": ["/a/libv.rlib"]}),
            json.dumps({"reason": "compiler-artifact", "target": {"name": "blake3_servil_core"}, "filenames": ["/a/libcore.rmeta", "/a/libcore.rlib"]}),
            json.dumps({"reason": "build-finished", "success": True}),
        ])
        self.assertEqual(hp.parse_core_rlib_from_cargo_json(lines), Path("/a/libcore.rlib"))
        with self.assertRaisesRegex(RuntimeError, "expected exactly 1"):
            hp.parse_core_rlib_from_cargo_json("")

    def test_planted_fault_control_rejects_false_pass_crashes_and_wrong_kernel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rlib = root / "fake.rlib"
            sig = b"\x01\x02\x03\x04\x05\x06\x07\x08"
            rlib.write_bytes(b"HEADER" + sig + b"TAIL")
            fake_bin = root / "hexproof"
            fake_bin.write_bytes(b"")

            def fake_run_reject(cmd, **_kw):
                mut = Path(cmd[2]).read_bytes()
                self.assertEqual(mut, b"HEADER\x01\x02\x02\x04\x05\x06\x07\x08TAIL")
                return mock.Mock(returncode=1, stdout="", stderr="FAIL [arm64_sme2_svl_lanes] foo: code word mismatch\n")

            with mock.patch.object(hp.subprocess, "run", side_effect=fake_run_reject):
                rec = hp.run_planted_fault_control(
                    fake_bin, "--arm64-rlib", rlib, sig, 2, "demo", "arm64_sme2_svl_lanes"
                )
            self.assertTrue(rec["rejected"])
            self.assertEqual(rec["exit_code"], 1)

            # Exit 0 (false pass), SIGSEGV (-11), CLI error (2), missing binary (127),
            # wrong kernel name, and non-mismatch errors must ALL fail closed.
            for rc, err, regex in (
                (0, "", "CONTROL FAILURE"),
                (-11, "Segmentation fault", "expected audit-failure exit code 1"),
                (2, "Usage: hexproof", "expected audit-failure exit code 1"),
                (127, "not found", "expected audit-failure exit code 1"),
                (1, "FAIL [other_kernel] foo: code word mismatch\n", "did not report `FAIL \\[arm64_sme2_svl_lanes\\]`"),
                (1, "FAIL [arm64_sme2_svl_lanes] file not found\n", "lacks mismatch/prefix diagnostic"),
            ):
                with mock.patch.object(hp.subprocess, "run", return_value=mock.Mock(returncode=rc, stdout="", stderr=err)):
                    with self.assertRaisesRegex(RuntimeError, regex):
                        hp.run_planted_fault_control(
                            fake_bin, "--arm64-rlib", rlib, sig, 2, "demo", "arm64_sme2_svl_lanes"
                        )

    def test_find_lean_bin_verifies_exact_version_and_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cand = Path(td) / f"lean-{hp.LEAN_VERSION}" / "bin"
            cand.mkdir(parents=True)
            for name in ("lean", "lake", "leanchecker", "leanchecker-paranoid"):
                (cand / name).write_text("", encoding="utf-8")
            for bad_ver in ("Lean (version 4.35.0)\n", f"Lean (version {hp.LEAN_VERSION}-rc1)\n", f"Lean (version {hp.LEAN_VERSION}1)\n"):
                with mock.patch.object(hp.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=bad_ver)):
                    with mock.patch.object(hp.shutil, "which", return_value=None):
                        self.assertIsNone(hp.find_lean_bin(Path(td)))
            with mock.patch.object(hp.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=f"Lean (version {hp.LEAN_VERSION}, arm64)\n")):
                self.assertEqual(hp.find_lean_bin(Path(td)), cand)
            # Missing leanchecker fails closed.
            (cand / "leanchecker").unlink()
            with mock.patch.object(hp.shutil, "which", return_value=None):
                self.assertIsNone(hp.find_lean_bin(Path(td)))

    def test_resolve_hexproof_dir_replaces_dangling_and_directory_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc = root / "tc"
            cache_root = tc / "hexproof"
            cache_root.mkdir(parents=True)
            extracted = cache_root / f"hexproof-{hp.HEXPROOF_COMMIT}"
            tarball = cache_root / f"hexproof-{hp.HEXPROOF_COMMIT}.tar.gz"
            _make_tar_gz(
                tarball,
                {
                    f"hexproof-{hp.HEXPROOF_COMMIT}/verify.sh": b"#!/bin/sh\n# pinned\n",
                    f"hexproof-{hp.HEXPROOF_COMMIT}/lakefile.toml": b"name = 'hexproof'\n",
                },
            )
            good_sha = hp.file_sha256(tarball)

            # 1. Pre-existing directory symlink pointing to a spoofed checkout must NOT hit cache.
            spoof = root / "spoof"
            spoof.mkdir()
            (spoof / "verify.sh").write_text("#!/bin/sh\n# evil\n", encoding="utf-8")
            (spoof / "lakefile.toml").write_text("name = 'spoof'\n", encoding="utf-8")
            extracted.symlink_to(spoof, target_is_directory=True)
            with mock.patch.object(hp, "HEXPROOF_ARCHIVE_SHA256", good_sha):
                res = hp.resolve_hexproof_dir(None, tc)
            self.assertEqual(res, extracted)
            self.assertFalse(extracted.is_symlink())
            self.assertIn("# pinned", (extracted / "verify.sh").read_text(encoding="utf-8"))
            self.assertTrue(spoof.is_dir())  # spoof target not recursively deleted!

            # 2. Dangling symlink at `extracted` is cleanly replaced without crashing.
            import shutil as _shutil
            _shutil.rmtree(extracted)
            extracted.symlink_to(root / "nonexistent-target")
            self.assertTrue(extracted.is_symlink())
            with mock.patch.object(hp, "HEXPROOF_ARCHIVE_SHA256", good_sha):
                res2 = hp.resolve_hexproof_dir(None, tc)
            self.assertEqual(res2, extracted)
            self.assertFalse(extracted.is_symlink())
            self.assertIn("# pinned", (extracted / "verify.sh").read_text(encoding="utf-8"))

    def test_ensure_rust_targets_redirects_stdout_in_json_mode(self) -> None:
        calls: list[tuple[list[str], object]] = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw.get("stdout")))
            if cmd[:3] == ["rustup", "toolchain", "list"]:
                return mock.Mock(returncode=0, stdout="stable\n", stderr="")
            if cmd[:3] == ["rustup", "target", "list"]:
                return mock.Mock(returncode=0, stdout=f"{hp.ARM64_TARGET}\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(hp.subprocess, "run", side_effect=fake_run):
            hp.ensure_rust_targets([hp.ARM64_TARGET, hp.X86_LINUX_TARGET], json_mode=True)
        install_calls = [c for c in calls if c[0][1:3] in (["toolchain", "install"], ["target", "add"])]
        self.assertEqual(len(install_calls), 2)
        for _, out_stream in install_calls:
            self.assertIs(out_stream, sys.stderr)

    def test_clean_build_env_strips_cargo_target_and_cc_vars(self) -> None:
        dirty = {
            "PATH": "/usr/bin",
            "RUSTFLAGS": "-C target-cpu=native",
            "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS": "-C opt-level=0",
            "CARGO_UNSTABLE_BUILD_STD": "core",
            "CC": "/evil/cc",
            "CC_x86_64_unknown_linux_gnu": "/evil/cc2",
            "CFLAGS": "-O0",
            "CFLAGS_aarch64_apple_darwin": "-O0",
            "AR": "/evil/ar",
            "AR_x86_64_unknown_linux_gnu": "/evil/ar2",
            "TARGET_CC": "/evil/tcc",
            "TARGET_CFLAGS": "-O0",
            "TARGET_AR": "/evil/tar",
            "CRATE_CC_NO_DEFAULTS": "1",
        }
        with mock.patch.dict(hp.os.environ, dirty, clear=True):
            cleaned = hp.clean_build_env()
        for forbidden in dirty:
            if forbidden != "PATH":
                self.assertNotIn(forbidden, cleaned)
        self.assertEqual(cleaned["RUSTUP_TOOLCHAIN"], hp.RUST_TOOLCHAIN)

    def test_local_dir_and_skip_replay_json_receipt_honesty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hp_dir = Path(td)
            (hp_dir / "verify.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (hp_dir / "lakefile.toml").write_text("", encoding="utf-8")
            bin_path = hp_dir / ".lake" / "build" / "bin" / "hexproof"
            bin_path.parent.mkdir(parents=True)
            bin_path.write_text("", encoding="utf-8")
            fake_rlib = hp_dir / "fake.rlib"
            fake_rlib.write_bytes(b"rlib")
            pass_out = "".join(f"PASS [{k}] fake.rlib\n" for k in hp.ARM64_RLIB_KERNELS)
            buf = io.StringIO()
            with mock.patch.object(hp, "ensure_rust_targets"), \
                    mock.patch.object(hp, "build_release_rlib", return_value=fake_rlib), \
                    mock.patch.object(hp.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=pass_out, stderr="")), \
                    mock.patch.object(sys, "stdout", buf):
                rc = hp.main(["--hexproof-dir", str(hp_dir), "--skip-replay", "--target", "arm64", "--json"])
            self.assertEqual(rc, 0)
            rec = json.loads(buf.getvalue())
            self.assertEqual(rec["hexproof_source"], "local_dir")
            self.assertIsNone(rec["hexproof_commit"])
            self.assertIsNone(rec["hexproof_archive_sha256"])
            self.assertIsNone(rec["lean_version"])
            self.assertFalse(rec["dual_replayed"])

    def test_selected_targets_and_skip_replay_missing_binary_fails_closed(self) -> None:
        self.assertEqual([t[0] for t in hp.selected_targets("all")], [hp.ARM64_TARGET, hp.X86_LINUX_TARGET])
        self.assertEqual(
            [t[0] for t in hp.selected_targets("all-with-x86-darwin")],
            [hp.ARM64_TARGET, hp.X86_LINUX_TARGET, hp.X86_DARWIN_TARGET],
        )
        with tempfile.TemporaryDirectory() as td:
            hp_dir = Path(td)
            (hp_dir / "verify.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (hp_dir / "lakefile.toml").write_text("", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "binary is missing"):
                hp.main(["--hexproof-dir", str(hp_dir), "--skip-replay"])


if __name__ == "__main__":
    unittest.main()
