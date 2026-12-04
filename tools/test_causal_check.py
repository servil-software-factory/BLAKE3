"""Planted-fault self-tests for tools/causal_check.py (Causal Testing).

Verifies that causal_check.py:
  1. Accepts a real bug fix whose test fails (RED) on BASE and flips GREEN on HEAD.
  2. Rejects a bug fix whose new test already passes on BASE (no causal witness).
  3. Rejects a broken fix whose test stays RED on HEAD.
  4. Rejects a code change with zero tests unless Causal-Mode: refactor|perf is declared.
  5. Accurately splits Rust #[cfg(test)] hunks & doc-comment code fences inside src/*.rs,
     ignoring braces in raw strings, char literals, and nested block comments.
  6. Distinguishes compile/import errors from semantic runtime failures in --mode fix vs api.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import causal_check as cc


def init_repo(root: Path):
    def run(*args):
        return subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=t@example.org", *args],
            check=True,
            capture_output=True,
            text=True,
        )

    run("init", "-q")
    return run


class RustScannerTests(unittest.TestCase):
    def test_splits_cfg_test_and_doctests_ignoring_tricky_literals(self):
        src = '''/// Example:
/// ```compile_fail
/// let _ = retired();
/// ```
pub fn prod() -> &'static str {
    let _c = '}';
    let _raw = r#"not a brace } { #[cfg(test)]"#;
    /* nested /* comment } */ */
    "ok"
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn checks_prod() {
        assert_eq!(prod(), "ok");
    }
}
'''
        cfg_lines, test_fns, doc_lines = cc.scan_rust_test_regions(src)
        self.assertEqual(doc_lines, {2, 3, 4})
        self.assertEqual(test_fns, [(16, 19, "checks_prod")])
        self.assertNotIn(5, cfg_lines)
        self.assertNotIn(9, cfg_lines)
        self.assertIn(12, cfg_lines)
        self.assertIn(18, cfg_lines)
        self.assertIn(20, cfg_lines)


class CausalCheckControls(unittest.TestCase):
    def make_py_repo(self, root: Path):
        run = init_repo(root)
        (root / "tools").mkdir()
        (root / "tools" / "calc.py").write_text("def add(a, b):\n    return a - b  # bug\n")
        (root / "tools" / "test_calc.py").write_text(
            "import unittest\nimport calc\nclass T(unittest.TestCase):\n    def test_zero(self):\n        self.assertEqual(calc.add(0, 0), 0)\n"
        )
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        return run

    def test_real_bug_fix_red_on_base_green_on_head_passes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = self.make_py_repo(root)
            (root / "tools" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            (root / "tools" / "test_calc.py").write_text(
                "import unittest\nimport calc\nclass T(unittest.TestCase):\n"
                "    def test_zero(self):\n        self.assertEqual(calc.add(0, 0), 0)\n"
                "    def test_nonzero(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
            )
            run("add", "-A")
            run("commit", "-q", "-m", "fix add")
            res = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg="fix")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["base_run"]["outcome"], "red_runtime")
            self.assertEqual(res["head_run"]["outcome"], "green")

    def test_weak_test_already_green_on_base_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = self.make_py_repo(root)
            (root / "tools" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            # Weak test: add(5, 0) is 5 under both a-b and a+b!
            (root / "tools" / "test_calc.py").write_text(
                "import unittest\nimport calc\nclass T(unittest.TestCase):\n"
                "    def test_zero(self):\n        self.assertEqual(calc.add(0, 0), 0)\n"
                "    def test_weak(self):\n        self.assertEqual(calc.add(5, 0), 5)\n"
            )
            run("add", "-A")
            run("commit", "-q", "-m", "weak test fix")
            res = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg="auto")
            self.assertFalse(res["ok"], res)
            self.assertEqual(res["base_run"]["outcome"], "green")
            self.assertIn("no causal witness", res["verdict"])

    def test_broken_fix_still_red_on_head_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = self.make_py_repo(root)
            (root / "tools" / "calc.py").write_text("def add(a, b):\n    return a * b  # still wrong\n")
            (root / "tools" / "test_calc.py").write_text(
                "import unittest\nimport calc\nclass T(unittest.TestCase):\n"
                "    def test_nonzero(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
            )
            run("add", "-A")
            run("commit", "-q", "-m", "broken fix")
            res = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg="fix")
            self.assertFalse(res["ok"], res)
            self.assertEqual(res["head_run"]["outcome"], "red_runtime")

    def test_code_without_tests_rejected_unless_refactor_trailer(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = self.make_py_repo(root)
            (root / "tools" / "calc.py").write_text("def add(a, b):\n    # comment\n    return a - b\n")
            run("add", "-A")
            run("commit", "-q", "-m", "untested edit")
            res_auto = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg="auto")
            self.assertFalse(res_auto["ok"], res_auto)

            run("commit", "--amend", "-q", "-m", "pure cleanup\n\nCausal-Mode: refactor")
            res_ref = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg="auto")
            self.assertTrue(res_ref["ok"], res_ref)
            self.assertEqual(res_ref["mode"], "refactor")

    def test_rust_split_detects_in_file_cfg_test_and_doctest(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = init_repo(root)
            (root / "src").mkdir()
            (root / "src" / "lib.rs").write_text(
                "/// ```no_run\n/// let _ = 1;\n/// ```\npub fn double(x: u32) -> u32 {\n    x + 1\n}\n\n"
                "#[cfg(test)]\nmod test {\n    #[test]\n    fn one() { assert_eq!(super::double(1), 2); }\n}\n"
            )
            run("add", "-A")
            run("commit", "-q", "-m", "base")

            (root / "src" / "lib.rs").write_text(
                "/// ```compile_fail\n/// let _ = secret();\n/// ```\npub fn double(x: u32) -> u32 {\n    x * 2\n}\n\n"
                "#[cfg(test)]\nmod test {\n    #[test]\n    fn one() { assert_eq!(super::double(1), 2); }\n    #[test]\n    fn three() { assert_eq!(super::double(3), 6); }\n}\n"
            )
            run("add", "-A")
            run("commit", "-q", "-m", "fix double")

            split = cc.split_commit(root, "HEAD~1", "HEAD")
            self.assertEqual(split["code_files"], ["src/lib.rs"])
            self.assertEqual(split["rust_tests"], {".": ["three"]})
            self.assertEqual(split["rust_doctests"], ["."])
            self.assertIn("fn three()", split["test_patch"])
            self.assertNotIn("x * 2", split["test_patch"])

    def test_nextest_invocation_uses_ignore_default_filter(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "Cargo.toml").write_text('[package]\nname = "dummy"\nversion = "0.1.0"\n')
            split = {"rust_tests": {".": ["test_alpha"]}, "rust_doctests": [], "py_tests": []}
            seen = []

            def fake_run(cmd, cwd=None, env=None, timeout=None, **kwargs):
                seen.append(cmd)
                return (
                    subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="",
                        stderr="     Summary [   0.010s] 1 test run: 1 passed, 0 skipped\n",
                    ),
                    False,
                )

            if hasattr(cc, "run_with_timeout"):
                patcher = mock.patch.object(cc, "run_with_timeout", side_effect=fake_run)
            else:
                patcher = mock.patch.object(
                    cc.subprocess, "run", side_effect=lambda cmd, **kw: fake_run(cmd, **kw)[0]
                )
            with patcher:
                res = cc.run_targets(root, split, target_dir=None, use_nextest=True)
            self.assertEqual(res["outcome"], "green", res)
            self.assertEqual(len(seen), 1)
            self.assertIn("--ignore-default-filter", seen[0])
            self.assertNotIn("--no-default-filter", seen[0])
            if cc.has_nextest():
                help_out = subprocess.run(["cargo", "nextest", "run", "--help"], capture_output=True, text=True, check=True)
                self.assertIn("--ignore-default-filter", help_out.stdout)

    def test_unrecognized_nonzero_exit_is_runner_error_not_red(self):
        for stderr in [
            "error: failed to parse manifest at Cargo.toml\n",
            "error: failed to get `foo` as a dependency\n",
            "error: unexpected argument '--bogus'\n",
            "",
        ]:
            proc = subprocess.CompletedProcess(["cargo"], 101, stdout="", stderr=stderr)
            oc, ran, failed = cc.classify_rust_run(proc)
            self.assertEqual(oc, "runner_error", f"stderr={stderr!r} got {oc}")
            self.assertEqual((ran, failed), (0, 1))

    def test_nextest_exit_110_with_zero_failed_is_runner_error(self):
        # Nextest reporting/setup error (exit 110) with 1 passed and 0 failed
        # must NEVER classify as red_runtime.
        proc = subprocess.CompletedProcess(
            ["cargo", "nextest", "run"],
            110,
            stdout="",
            stderr="     Summary [   0.012s] 1 test run: 1 passed, 0 skipped\n",
        )
        oc, _, _ = cc.classify_rust_run(proc)
        self.assertEqual(oc, "runner_error")

    def test_linker_not_found_is_runner_error_not_compile_error(self):
        stderr = (
            "error: linker `cc` not found\n"
            "  |\n"
            "  = note: No such file or directory (os error 2)\n"
            "error: could not compile `blake3-servil` (lib test) due to 1 previous error\n"
        )
        proc = subprocess.CompletedProcess(["cargo", "test"], 101, stdout="", stderr=stderr)
        oc, _, _ = cc.classify_rust_run(proc)
        self.assertEqual(oc, "runner_error")

    def test_unittest_loader_failed_test_rejected_in_fix_mode(self):
        # When BASE lacks a newly added module, `python3 -m unittest` reports
        # `unittest.loader._FailedTest` with `Ran 1 test`. In --mode fix that
        # import failure is a compile_error, NOT a runtime behavioral witness.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = self.make_py_repo(root)
            (root / "tools" / "brand_new.py").write_text("VAL = 42\n")
            (root / "tools" / "test_calc.py").write_text(
                "import unittest\nimport brand_new\nclass T(unittest.TestCase):\n"
                "    def test_val(self):\n        self.assertEqual(brand_new.VAL, 42)\n"
            )
            run("add", "-A")
            run("commit", "-q", "-m", "add new module")
            res = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg="fix")
            self.assertFalse(res["ok"], res)
            self.assertEqual(res["base_run"]["outcome"], "compile_error", res)

    def test_unittest_zero_tests_ok_is_zero_tests(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "tools").mkdir()
            (root / "tools" / "test_empty.py").write_text("import unittest\n")
            split = {"rust_tests": {}, "rust_doctests": [], "py_tests": ["tools/test_empty.py"]}
            res = cc.run_targets(root, split, target_dir=None, use_nextest=False)
            self.assertEqual(res["outcome"], "zero_tests", res)

    def test_timeout_reaps_process_group_and_returns_runner_error(self):
        from unittest import mock
        import time as _time

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "tools").mkdir()
            pid_file = root / "grandchild.pid"
            (root / "tools" / "test_hang.py").write_text(
                "import subprocess, sys, time, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_hang(self):\n"
                f"        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"        with open({str(pid_file)!r}, 'w') as f:\n"
                "            f.write(str(p.pid))\n"
                "            f.flush()\n"
                "        time.sleep(30)\n"
            )
            split = {"rust_tests": {}, "rust_doctests": [], "py_tests": ["tools/test_hang.py"]}
            with mock.patch.object(cc, "RUN_TIMEOUT_SECS", 1.0):
                res = cc.run_targets(root, split, target_dir=None, use_nextest=False)
            self.assertEqual(res["outcome"], "runner_error", res)
            self.assertTrue(res["details"][0].get("timed_out"), res)
            raw_pid = pid_file.read_text().strip() if pid_file.exists() else ""
            if raw_pid:
                gpid = int(raw_pid)
                # Give the OS a moment to reap the killed grandchild.
                alive = True
                for _ in range(20):
                    try:
                        os.kill(gpid, 0)
                    except ProcessLookupError:
                        alive = False
                        break
                    _time.sleep(0.05)
                if alive:
                    os.kill(gpid, 9)
                self.assertFalse(alive, f"grandchild pid {gpid} survived timeout")

    def test_parse_mode_reads_head_commit_only(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = init_repo(root)
            (root / "a.txt").write_text("0\n")
            run("add", "-A")
            run("commit", "-q", "-m", "base")
            (root / "a.txt").write_text("1\n")
            run("add", "-A")
            run("commit", "-q", "-m", "earlier\n\nCausal-Mode: refactor")
            (root / "a.txt").write_text("2\n")
            run("add", "-A")
            run("commit", "-q", "-m", "latest without trailer")
            self.assertIsNone(cc.parse_mode_from_commits(root, "HEAD~2", "HEAD"))
            run("commit", "--amend", "-q", "-m", "latest\n\nCausal-Mode: fix")
            self.assertEqual(cc.parse_mode_from_commits(root, "HEAD~2", "HEAD"), "fix")

    def test_quoted_causal_mode_in_commit_body_does_not_override_trailer(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = init_repo(root)
            (root / "a.txt").write_text("0\n")
            run("add", "-A")
            run("commit", "-q", "-m", "base")
            (root / "a.txt").write_text("1\n")
            run("add", "-A")
            msg = (
                "fix: explain trailers in body\n\n"
                "Example quoted in the body:\n"
                "Causal-Mode: refactor\n\n"
                "This paragraph follows the quote so it is NOT a git trailer.\n"
            )
            run("commit", "-q", "-m", msg)
            self.assertIsNone(cc.parse_mode_from_commits(root, "HEAD~1", "HEAD"))

    def test_split_test_hunks_recomputes_new_start_when_prod_lines_added_above(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = init_repo(root)
            base_rs = (
                "pub fn f(x: u32) -> u32 {\n"
                "    x + 1\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use super::*;\n\n"
                "    #[test]\n"
                "    fn check_f() {\n"
                "        assert_eq!(f(1), 2);\n"
                "    }\n"
                "}\n"
            )
            (root / "lib.rs").write_text(base_rs)
            run("add", "-A")
            run("commit", "-q", "-m", "base")

            # Add 30 production lines above mod tests AND a pure-insertion test hunk
            # inside check_f(), so the raw diff's +new_start exceeds BASE's line count.
            pad = "".join(f"#[allow(dead_code)] fn helper_{i}() -> u32 {{ {i} }}\n" for i in range(30))
            head_rs = (
                pad
                + "pub fn f(x: u32) -> u32 {\n"
                "    x + 1\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use super::*;\n\n"
                "    #[test]\n"
                "    fn check_f() {\n"
                "        assert_eq!(f(1), 2);\n"
                "        let extra = f(2);\n"
                "        assert_eq!(extra, 3);\n"
                "    }\n"
                "}\n"
            )
            (root / "lib.rs").write_text(head_rs)
            run("add", "-A")
            run("commit", "-q", "-m", "head")

            split = cc.split_commit(root, "HEAD~1", "HEAD")
            self.assertIn("lib.rs", split["test_patches"])
            # Apply the extracted test patch onto BASE and verify `let extra` stays inside check_f!
            run("checkout", "-q", "HEAD~1")
            ap = subprocess.run(
                ["git", "-C", str(root), "apply", "--unidiff-zero"],
                input=split["test_patches"]["lib.rs"],
                text=True,
                capture_output=True,
            )
            self.assertEqual(ap.returncode, 0, ap.stderr)
            patched = (root / "lib.rs").read_text()
            self.assertIn("        let extra = f(2);\n        assert_eq!(extra, 3);\n    }\n}\n", patched)

    def test_refactor_helper_only_test_diff_passes_and_fix_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = init_repo(root)
            base_rs = (
                "pub fn old_helper(x: u32) -> u32 {\n"
                "    x + 1\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use super::*;\n\n"
                "    fn fixture() -> u32 {\n"
                "        old_helper(1)\n"
                "    }\n\n"
                "    #[test]\n"
                "    fn check_fixture() {\n"
                "        assert_eq!(fixture(), 2);\n"
                "    }\n"
                "}\n"
            )
            (root / "lib.rs").write_text(base_rs)
            run("add", "-A")
            run("commit", "-q", "-m", "base")

            head_rs = base_rs.replace("old_helper", "new_helper")
            (root / "lib.rs").write_text(head_rs)
            run("add", "-A")
            run("commit", "-q", "-m", "refactor helper name\n\nCausal-Mode: refactor")

            for mode in ("auto", "refactor", "perf"):
                res = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg=mode)
                self.assertTrue(res["ok"], f"mode={mode}: {res}")
                self.assertTrue(res["has_test_diff"], res)
                self.assertEqual(res["rust_tests"], {}, res)
                self.assertIsNone(res["head_run"], res)

            for mode in ("fix", "api"):
                res = cc.evaluate(root, "HEAD~1", "HEAD", mode_arg=mode)
                self.assertFalse(res["ok"], f"mode={mode} must fail closed: {res}")
                self.assertIn("no named test/doctest target", res["verdict"], res)


if __name__ == "__main__":
    unittest.main()
