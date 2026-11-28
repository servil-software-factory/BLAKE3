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

            def fake_run(cmd, **kwargs):
                seen.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="",
                    stderr="     Summary [   0.010s] 1 test run: 1 passed, 0 skipped\n",
                )

            with mock.patch.object(cc.subprocess, "run", side_effect=fake_run):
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


if __name__ == "__main__":
    unittest.main()
