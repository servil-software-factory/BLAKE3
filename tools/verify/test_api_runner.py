"""Unit and planted-fault tests for tools/verify/api/run.py."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from hashlib import sha256
from importlib import import_module
from io import StringIO
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
API = REPO / "tools" / "verify" / "api"
sys.path.insert(0, str(API))
import run as api_run  # noqa: E402


class ApiRunnerTests(unittest.TestCase):
    def test_pinned_versions_match_check_drivers(self):
        drivers = sorted(p.name for p in API.glob("*check.py"))
        self.assertIn("stdio_check.py", drivers)
        for drv_name in drivers:
            src = (API / drv_name).read_text(encoding="utf-8")
            self.assertIn(f"RUST = '{api_run.RUST_COMMIT}'", src, f"RUST commit drift in {drv_name}")
            self.assertIn(f"LEAN = '{api_run.LEAN_COMMIT}'", src, f"LEAN commit drift in {drv_name}")
            self.assertIn(f"AENEAS = '{api_run.AENEAS_TAG}'", src, f"AENEAS tag drift in {drv_name}")

    def test_default_runs_each_driver_once(self):
        default = api_run.resolve_suites("all")
        self.assertIn("stdio", default)
        self.assertCountEqual(
            [api_run.SUITES[s][0] for s in default],
            [p.name for p in API.glob("*check.py")],
        )
        self.assertCountEqual(api_run.resolve_suites("all-targets"), default)
        for s in api_run.SUITES:
            self.assertEqual(api_run.resolve_suites(s), [s])

    def test_chunk_checks_run_on_each_selected_release_and_propagate_failures(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            # The driver resolves its output directory. macOS's default temporary
            # directory is a symbolic link, so compare resolved paths.
            root = Path(td).resolve()
            for name, value in (("host_key", ("Linux", "x86_64")), ("ensure_rust_toolchain", None),
                                ("ensure_lean", root), ("ensure_aeneas", root), ("ensure_cargo_cache", None),
                                ("ensure_gnu_timeout", None), ("run_suite", ("proof", 0, {"dev": "d", "release": "r"}))):
                stack.enter_context(patch.object(api_run, name, return_value=value))
            run = stack.enter_context(patch.object(api_run.subprocess, 'run'))
            stack.enter_context(redirect_stdout(StringIO()))
            stack.enter_context(redirect_stderr(StringIO()))
            args = ['--toolchain-dir', td, '--jobs', '1', '--arm-chunk']
            for choice in ('aarch64', 'all', 'all-targets'):
                out = root / choice
                run.reset_mock()
                self.assertEqual(api_run.main([*args, '--suite', choice, '--out-dir', str(out)]), 0)
                self.assertEqual([tuple(c.args[0][-4:]) for c in run.call_args_list],
                                 [(API/'chunk_call.py', out/'aarch64'/'release', '1', 'aarch64-apple-darwin')])
                self.assertTrue(all(c.kwargs['check'] for c in run.call_args_list))
            for invalid in (['--suite', 'hasher'], ['--bootstrap-only']):
                with self.assertRaises(SystemExit):
                    api_run.main([*args, *invalid])
            run.side_effect = subprocess.CalledProcessError(1, 'chunk_call.py')
            with self.assertRaises(subprocess.CalledProcessError):
                api_run.main([*args, '--suite', 'aarch64'])

    def test_bootstrap_installs_all_missing_proof_targets_on_each_host(self):
        wanted = {"aarch64-apple-darwin", "x86_64-unknown-linux-gnu"}
        version = "commit-hash: " + api_run.RUST_COMMIT
        components = "\n".join(api_run.RUST_COMPONENTS)
        for installed in ({"aarch64-unknown-linux-gnu"}, {"x86_64-unknown-linux-gnu"}, wanted):
            responses = [components, "\n".join(sorted(installed)), version]
            with self.subTest(installed=installed), patch.object(api_run.shutil, "which", return_value="rustup"), \
                    patch.object(subprocess, "check_output", side_effect=responses), \
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, version)) as invoke:
                api_run.ensure_rust_toolchain()
                calls = [call.args[0] for call in invoke.call_args_list if call.args[0][0] == "rustup"]
                if installed == wanted:
                    self.assertEqual(calls, [])
                else:
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][:5], ["rustup", "target", "add", "--toolchain", api_run.RUST_TOOLCHAIN])
                    self.assertCountEqual(calls[0][5:], wanted - installed)

    def test_every_control_is_scheduled_once_in_its_own_directory(self):
        expected = []
        for p in API.glob("*controls.py"):
            mod = import_module(p.stem)
            self.assertTrue(mod.CASES, p.name)
            expected.extend((mod.reject, case) for case in mod.CASES)
        with tempfile.TemporaryDirectory() as td:
            tasks = api_run.control_tasks(Path(td))
            self.assertCountEqual([(fn, case) for _, fn, _, case in tasks], expected)
            self.assertEqual(len({folder for _, _, folder, _ in tasks}), len(expected))
            for label, _, folder, case in tasks:
                self.assertEqual(folder, Path(td) / f"controls-{label}")
                self.assertEqual(folder.name, case[0])
                self.assertTrue(folder.parent.is_dir())
                self.assertFalse(folder.exists())

    def test_stdio_drivers_refuse_existing_output_before_starting_work(self):
        for driver in ("stdio_check.py", "stdio_controls.py", "x86_scalar_check.py", "x86_scalar_controls.py"):
            with self.subTest(driver=driver), tempfile.TemporaryDirectory() as td:
                out = Path(td) / "previous"
                out.mkdir()
                sentinel = out / "keep"
                sentinel.write_text("old result")
                result = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("FileExistsError", result.stderr)
                self.assertEqual(sentinel.read_text(), "old result")
        for driver in ("x86_scalar_check.py", "x86_scalar_controls.py"):
            with self.subTest(in_repo=driver):
                result = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(REPO / "target" / "in-repo-forbidden")],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("must be outside repository root", result.stderr)

    def test_reported_totals_match_the_manifests(self):
        manual = (API / "README.md").read_text()
        for driver in API.glob("*check.py"):
            count = len(import_module(driver.stem).CLAIMS)
            faults = len(import_module(driver.stem.removesuffix("check") + "controls").CASES)
            self.assertRegex(manual, rf"\({count} statements(?: each)?, {faults} fault controls\):\n"
                                     rf"python3 -I -B tools/verify/api/{re.escape(driver.name)} ")
        audit = import_module("certificate")
        paths = [sum(map(len, getattr(audit, name).values())) for name in (
            "PROOF_PATHS", "CODE_PATHS", "ARM_PATHS", "ARM_CODE_PATHS")]
        self.assertIn("checks {} proof paths and, separately, {} execution paths. Arm adds {} proof paths and {} "
                      "execution paths for the startup sequence and checked chunk programs.".format(*paths), " ".join(manual.split()))

    def test_range_model_rejects_unbound_step_calls_and_unknown_warnings(self):
        from block import iterator_models
        warnings = "\n".join(
            f"[Warn ] trait decl 'core::iter::{trait}', could not find the information for item '{item}'"
            for trait, item in (("traits::iterator::Iterator", "zip"), ("range::Step", "forward_overflowing"),
                                ("range::Step", "backward_overflowing"))
        )
        step = b"core.iter.range.IteratorRange.next core.iter.range.StepUsize"
        colored = warnings.replace("[Warn ]", "[\x1b[93mWarn\x1b[39m ]")
        for text in (warnings, colored):
            self.assertEqual(iterator_models(text, step), ["zip", "forward_overflowing", "backward_overflowing"])
        for used in (b"forward_overflowing", b"backward_overflowing"):
            with self.assertRaises(AssertionError):
                iterator_models(warnings, step + b"\n" + used)
        for bad in (warnings.replace("forward_overflowing", "forward_checked"),
                    warnings.replace("range::Step", "range::Other"),
                    warnings + "\n[Warn ] unexpected", warnings + "\n[Error] failed"):
            with self.assertRaises(AssertionError):
                iterator_models(bad, step)
        for calls in (b"", step + b"\n" + step):
            with self.assertRaises(AssertionError):
                iterator_models(warnings, calls)

    def test_dispatch_binding_is_local_and_preserves_callback_calls(self):
        from block import bind_dispatch
        before = b"| platform.Platform.NEON => ok 16#usize\n"
        after = b"\n\n| platform.Platform.SME2 => ok 128#usize\n"
        callback = b"core.ops.function.FnMut T\n"
        signature = b"def ffi_packed.run_packed_aarch64\n" + callback * 3 + b"  := do\n"
        body = b"| platform.Platform.NEON => ok false\n| platform.Platform.SME2 => ok true\n" + b"cb.call_mut\n" * 5
        raw = before + signature + body + b"ok row" + after
        bound = bind_dispatch(raw)
        self.assertTrue(bound.startswith(before) and bound.endswith(after))
        self.assertEqual(bound.count(b"FnMutWithRow OUT T"), 3)
        self.assertEqual(bound.count(b"| actual_api.platform.Platform."), 2)
        self.assertEqual(bound.count(b"cb.call_mut\n"), 5)
        misplaced = raw.replace(callback, b"", 1).replace(body, callback + body)
        duplicate = raw + b"def ffi_packed.run_packed_aarch64\n  (other : Unit) := other"
        for broken in (misplaced, raw + callback, duplicate,
                       raw.replace(callback, callback * 2, 1),
                       raw.replace(b"cb.call_mut", b"skip", 1),
                       raw.replace(body, body + b"cb.call_mut\n"),
                       raw.replace(body, body.replace(b"| platform.Platform.", b"| Platform.", 1)),
                       raw.replace(body, body + b"| platform.Platform.Other => ok false\n"),
                       raw.replace(body, b"FnMutWithRow OUT T\n" + body)):
            with self.subTest(broken=broken), self.assertRaises(AssertionError):
                bind_dispatch(broken)

    def test_tweak_closure_binding_is_exact_and_rejects_unexpected_fnonce(self):
        from block import bind_tweak_closures
        def mk_pair(clo, suf, ret_ty):
            base = f"ffi_packed.hash_packed_tweak_after.{clo}.Insts."
            once = base + f"CoreOpsFunctionFnOnce{suf}"
            mut = base + f"CoreOpsFunctionFnMut{suf}"
            return (
                f"@[reducible]\ndef\n  {once}\n"
                f"  (N : Std.Usize) (OUT : Std.Usize) : core.ops.function.FnOnce\n"
                f"  (T N OUT) Args {ret_ty} := {{\n  call_once :=\n    {once}.call_once\n}}\n\n"
                f"@[reducible]\ndef\n  {mut}\n"
                f"  (N : Std.Usize) (OUT : Std.Usize) : core.ops.function.FnMut\n"
                f"  (T N OUT) Args {ret_ty} := {{\n  FnOnceInst :=\n    {once}\n    N OUT\n"
                f"  call_mut :=\n    {mut}.call_mut\n}}\n\n"
            ).encode()
        raw = (
            mk_pair("closure", "TupleMut8SliceArrayU8OUTUsizeUsizeBool", "Bool")
            + mk_pair("closure_1", "TupleMut8SliceArrayU8OUTUsizeUsizeTuple", "Unit")
            + mk_pair("closure_2", "TupleMut8SliceArrayU8OUTTuple", "Unit")
        )
        bound = bind_tweak_closures(raw)
        self.assertEqual(bound.count(b"FnMutWithRow OUT\n"), 3)
        self.assertEqual(bound.count(b"FnOnceWithRow OUT\n"), 1)
        self.assertEqual(bound.count(b"FnOnceWithRowUnit OUT\n"), 2)
        self.assertNotIn(b"core.ops.function.FnOnce", bound)
        self.assertNotIn(b"core.ops.function.FnMut", bound)
        with self.assertRaises(AssertionError):
            bind_tweak_closures(raw + b"core.ops.function.FnOnce extra")

    def test_dispatch_controls_require_the_disputed_operand_in_the_proof_error(self):
        import controls
        # Excerpts from the four actual failures. Exercise the entry point so
        # accidentally skipping the operand check can't leave this test green.
        mismatch = "Application type mismatch: The argument"
        fixtures = {
            "dispatch-platform": ("dev", mismatch, "| platform.Platform.SME2 => ok false) ="),
            "dispatch-stride": ("dev", "unsolved goals", "let i ← q * 10#usize"),
            "dispatch-overlap": ("dev", mismatch, "let i ← Slice.len row - 10#usize"),
            "dispatch-threshold": ("release", mismatch, "rem2 > threshold"),
            "dispatch-sme2-overlap": ("dev", "unsolved goals", "let i1 ← Slice.len row - 15#usize"),
            "dispatch-sme2-threshold": ("release", "unsolved goals", "if rem > overlap then"),
        }
        cases = {c[0]: c for c in controls.CASES if c[-1] == "Dispatch"}
        for name, (profile, kind, operand) in fixtures.items():
            self.assertEqual(cases[name][-2], profile)
            line = "Dispatch.lean:1:1: error: " + kind
            other = "Dispatch.lean:1:1: error: Type mismatch"
            with self.subTest(name=name), patch.object(controls, "check_mutation") as check, redirect_stdout(StringIO()):
                check.return_value = (line, line + "\n" + operand)
                controls.reject(None, *cases[name])
                for bad in ((line, line), (other, other + "\n" + operand)):
                    check.return_value = bad
                    with self.assertRaises(AssertionError):
                        controls.reject(None, *cases[name])

    def test_control_lifetime_and_failure_propagation(self):
        # Exercise the CLI choice of output lifetime without provisioning any tools.
        for keep, fail in ((False, False), (True, False), (True, True)):
            with self.subTest(keep=keep, fail=fail), ExitStack() as stack:
                root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
                seen = []

                def reject(folder):
                    self.assertEqual(os.environ.get("AEB"), str(root / "backends/lean"))
                    folder.mkdir()
                    seen.append(folder)
                    if fail:
                        raise RuntimeError("fault survived")

                def tasks(out):
                    return [("probe/case", reject, out / "case", ())]

                for name, value in (("host_key", ("Linux", "x86_64")),
                                    ("ensure_rust_toolchain", None), ("ensure_lean", root),
                                    ("ensure_aeneas", root), ("ensure_cargo_cache", None),
                                    ("ensure_gnu_timeout", None), ("run_suite", ("stdio", 0, {"dev": "d", "release": "r"}))):
                    stack.enter_context(patch.object(api_run, name, return_value=value))
                run = stack.enter_context(patch.object(api_run, "run_controls", wraps=api_run.run_controls))
                stack.enter_context(patch.object(api_run, "control_tasks", tasks))
                stack.enter_context(patch.dict(os.environ, AEB="before"))
                stack.enter_context(redirect_stdout(StringIO()))
                err = stack.enter_context(redirect_stderr(StringIO()))
                args = ["--toolchain-dir", str(root), "--suite", "stdio", "--jobs", "1", "--controls"]
                if keep:
                    args += ["--out-dir", str(root / "results")]
                if fail:
                    with self.assertRaisesRegex(RuntimeError, "fault survived"):
                        api_run.main(args)
                    self.assertIn("probe/case", err.getvalue())
                else:
                    self.assertEqual(api_run.main(args), 0)
                self.assertEqual(run.call_args.kwargs["discard"], not keep)
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0].exists(), keep)
                self.assertEqual(os.environ["AEB"], "before")

    def test_serial_controls_release_space_before_next_and_stop_on_failure(self):
        # A single worker is the weekly CI configuration. Neither the global
        # TemporaryDirectory cleanup nor a race with a second worker can help.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            started = []

            def control(folder):
                started.append(folder.name)
                if folder.name == "second":
                    self.assertFalse((root / "first").exists(), "retained first control workspace")
                    raise RuntimeError("survived")
                folder.mkdir()

            tasks = [(name, control, root / name, ()) for name in ("first", "second", "third")]
            with patch.object(api_run, "control_tasks", return_value=tasks), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                with self.assertRaisesRegex(RuntimeError, "survived"):
                    api_run.run_controls(root, {"AEB": "fixture"}, jobs=1, discard=True)
            self.assertEqual(started, ["first", "second"])

    def test_parallel_controls_refill_only_vacant_slots(self):
        # Report one completion at a time, regardless of real thread timing.
        # Submitting three more after reaping one would leave five outstanding.
        sizes = []

        def finish_one(active, *, return_when):
            sizes.append(len(active))
            first = next(iter(active))
            first.result(timeout=5)
            return {first}, set(active) - {first}

        with tempfile.TemporaryDirectory() as td, redirect_stdout(StringIO()):
            root = Path(td)
            tasks = [(str(i), Path.mkdir, root / str(i), ()) for i in range(7)]
            with patch.object(api_run, "control_tasks", return_value=tasks), patch.object(api_run, "wait", finish_one):
                api_run.run_controls(root, {"AEB": "fixture"}, jobs=3, discard=True)
            self.assertEqual(sizes, [3, 3, 3, 3, 3, 2, 1])
            self.assertEqual(list(root.iterdir()), [])

    def test_weekly_coverage_keeps_control_discard_and_passes_live_exports(self):
        # Weekly CI invokes `--suite all --jobs 1 --arm-chunk --guarantee --coverage --controls`
        # without `--out-dir`: controls MUST discard each workspace (`discard=True`) while
        # `check_public_coverage.py` receives the live temporary `--proof-out` BEFORE cleanup.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seen_ctrl = []
            cov_calls = []

            def reject(folder):
                folder.mkdir()
                seen_ctrl.append(folder)

            def fake_subproc(cmd, **kwargs):
                if any("check_public_coverage.py" in str(a) for a in cmd):
                    po = Path(cmd[cmd.index("--proof-out") + 1])
                    cov_calls.append((list(cmd), po.is_dir(), [p.exists() for p in seen_ctrl]))
                return subprocess.CompletedProcess(cmd, 0)

            with ExitStack() as stack:
                for name, value in (
                    ("host_key", ("Linux", "x86_64")),
                    ("ensure_rust_toolchain", None),
                    ("ensure_lean", root),
                    ("ensure_aeneas", root),
                    ("ensure_cargo_cache", None),
                    ("ensure_gnu_timeout", None),
                    ("run_suite", ("aarch64", 0.0, {"dev": "d", "release": "r"})),
                ):
                    stack.enter_context(patch.object(api_run, name, return_value=value))
                run_ctrl = stack.enter_context(patch.object(api_run, "run_controls", wraps=api_run.run_controls))
                stack.enter_context(
                    patch.object(api_run, "control_tasks", lambda out: [("probe/case", reject, out / "case", ())])
                )
                stack.enter_context(patch.object(api_run.subprocess, "run", side_effect=fake_subproc))
                stack.enter_context(patch.dict(sys.modules, {"guarantee": type("G", (), {"main": staticmethod(lambda *a, **k: None)})()}))
                stack.enter_context(redirect_stdout(StringIO()))
                rc = api_run.main([
                    "--toolchain-dir", str(root),
                    "--suite", "all",
                    "--jobs", "1",
                    "--arm-chunk",
                    "--guarantee",
                    "--coverage",
                    "--controls",
                ])
                self.assertEqual(rc, 0)
                self.assertTrue(run_ctrl.call_args.kwargs["discard"])
                self.assertEqual(len(seen_ctrl), 1)
                self.assertFalse(seen_ctrl[0].exists())
                self.assertEqual(len(cov_calls), 1)
                cmd, out_existed, ctrl_existed = cov_calls[0]
                self.assertIn("--run-rustdoc", cmd)
                self.assertTrue(out_existed)
                self.assertEqual(ctrl_existed, [False])
                # After main() returns, temporary out_dir has been cleaned up.
                po_after = Path(cmd[cmd.index("--proof-out") + 1])
                self.assertFalse(po_after.exists())

    def test_coverage_rejects_partial_suites_bootstrap_only_and_subprocess_failure(self):
        from contextlib import redirect_stderr
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as cm1:
            api_run.main(["--coverage", "--bootstrap-only"])
        self.assertEqual(cm1.exception.code, 2)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as cm2:
            api_run.main(["--coverage", "--suite", "hex"])
        self.assertEqual(cm2.exception.code, 2)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with ExitStack() as stack:
                for name, value in (
                    ("host_key", ("Linux", "x86_64")),
                    ("ensure_rust_toolchain", None),
                    ("ensure_lean", root),
                    ("ensure_aeneas", root),
                    ("ensure_cargo_cache", None),
                    ("ensure_gnu_timeout", None),
                    ("run_suite", ("aarch64", 0.0, {"dev": "d", "release": "r"})),
                ):
                    stack.enter_context(patch.object(api_run, name, return_value=value))
                stack.enter_context(
                    patch.object(
                        api_run.subprocess,
                        "run",
                        side_effect=subprocess.CalledProcessError(1, ["check_public_coverage.py"]),
                    )
                )
                stack.enter_context(redirect_stdout(StringIO()))
                with self.assertRaises(subprocess.CalledProcessError):
                    api_run.main(["--toolchain-dir", str(root), "--suite", "all", "--jobs", "1", "--coverage"])

    def test_stdio_refuses_other_targets_before_creating_output(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "new"
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(API / "stdio_check.py"), str(out), "x86_64-unknown-linux-gnu"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("aarch64-apple-darwin", result.stderr)
            self.assertFalse(out.exists())

    def test_driver_failure_requires_the_lean_exit_code_and_correct_profile(self):
        from control_result import driver_failure
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            stage = folder / "check/release"
            (stage / "obj/Api").mkdir(parents=True)
            (stage / "obj/Api/Funs.olean").touch()
            (stage / "obj/Signatures.olean").touch()
            (stage / "log").mkdir()
            error = "Walk/Wide.lean:3:4: error: unsolved goals"
            (stage / "log/Walk-Wide.log").write_text(error)
            log = folder / "run.log"
            log.write_text("Walk/Wide: exit 1\n")
            args = (folder, "fixture", "release", "Walk-Wide", 1)
            with self.assertRaisesRegex(AssertionError, "dev should still pass"):
                driver_failure(*args)
            (folder / "check/dev").mkdir()
            (folder / "check/dev/checked.json").touch()
            self.assertEqual(driver_failure(*args), (error, error))
            passed = folder / "check/passed.json"
            passed.touch()
            with self.assertRaises(AssertionError):
                driver_failure(*args)
            passed.unlink()
            for file in (stage / "obj/Api/Funs.olean", stage / "obj/Signatures.olean"):
                file.unlink()
                with self.assertRaises(AssertionError):
                    driver_failure(*args)
                file.touch()
            # A release log is no evidence for a dev failure, or vice versa.
            with self.assertRaises(AssertionError):
                driver_failure(folder, "fixture", "dev", "Walk-Wide", 1)
            for status in ("Walk/Wide: exit 124", "Walk/Wide: exit 137", "Walk/Children: exit 1"):
                log.write_text(status + "\n")
                with self.assertRaises(AssertionError):
                    driver_failure(*args)

    def test_rejections_must_be_proof_errors_in_the_expected_module(self):
        from control_result import require_rejection

        def check(output, rc=1, module="WrappersAndIo"):
            return require_rejection("fixture", module, rc, output)

        error = "path/WrappersAndIo.lean:4:3: error: unsolved goals"
        self.assertEqual(check(error), error)
        for note in ("This simp argument is unused:", "unused termination hints, function is not recursive",
                     "`simp` made no progress"):
            lint = error.replace("unsolved goals", note)
            with self.assertRaisesRegex(AssertionError, "expected a proof error"):
                check(lint)
            for pair in ((lint, error), (error, lint)):
                self.assertEqual(check("\n".join(pair)), error)
            with self.assertRaises(AssertionError):
                check(error + "\n" + lint.replace("WrappersAndIo", "Other"))
        for rc in (0, 124, 137, -9):
            with self.assertRaises(AssertionError):
                check(error, rc)
        with self.assertRaises(AssertionError):
            check(error, module="OwnedAndPacked")
        for msg in ("Tactic `rewrite` failed: no match", "Type mismatch", "Application type mismatch: The argument",
                    "Not a definitional equality: the left-hand side", "omega could not prove the goal:"):
            diagnostic = error.replace("error: unsolved goals", "error(example): " + msg)
            self.assertEqual(check(diagnostic), diagnostic)
        with self.assertRaises(AssertionError):
            check(error.replace("unsolved goals", "unexpected text: unsolved goals"))
        self.assertTrue(check("timeout-lab/" + error))
        self.assertTrue(check(error.replace("WrappersAndIo", "Walk/Wide"), module="Walk/Wide"))
        with self.assertRaises(AssertionError):
            check(error.replace("WrappersAndIo", "Walk/NotWide"), module="Walk/Wide")

    def test_proof_failure_cannot_mask_another_error(self):
        from control_result import require_rejection
        prefix = "M.lean:9:2: error: "
        proof = prefix + "unsolved goals"
        # The reason for refusal may come after several pages of goal context.
        with self.subTest("late error"), self.assertRaisesRegex(AssertionError, "unrecognized diagnostic"):
            require_rejection("fixture", "M", 1, proof + "\n" + "x" * 2000 + "\n" + prefix + "unrecognized diagnostic")
        for bad in ("Not" + proof, "Other.lean:1:1: error: unsolved goals", "error: object file Foo.olean does not exist",
                    prefix + "Unknown constant `Foo`", prefix + "unexpected token `.`", prefix + "failed to synthesize",
                    prefix + "Insufficient number of fields for `⟨...⟩` constructor: Constructor `Iter.mk`",
                    prefix + "unsupported diagnostic", prefix + "unknown identifier `update`",
                    prefix + "(deterministic) timeout at `whnf`"):
            for pair in ((proof, bad), (bad, proof)):
                with self.subTest(pair=pair), self.assertRaises(AssertionError):
                    require_rejection("fixture", "M", 1, "\n".join(pair))
        for cause in ("maximum recursion depth has been reached", "deep recursion was detected at 'replace'",
                      "(kernel) deep recursion detected", "excessive memory consumption detected at 'whnf'",
                      "INTERNAL PANIC: out of memory", "Stack overflow detected", "The SAT solver timed out",
                      "`simp` failed: maximum number of steps exceeded", "(deterministic) timeout at `whnf`",
                      "unknown identifier `f`", "Unknown constant `f`"):
            for first in (proof, prefix + "Tactic `simp` failed with a nested error:"):
                with self.subTest(cause=cause, first=first), self.assertRaises(AssertionError):
                    require_rejection("fixture", "M", 1, first + "\n" + cause)

    def test_update_reader_residual_binding_requires_an_unused_field(self):
        from stdio_check import bind_reader_residual
        op = "core.result.Result.Insts.CoreOpsTry_traitFromResidualResult.from_residual"
        start1 = "def wrappers.Hasher.update_reader\n"
        start2 = "def wrappers.Hasher.update_reader_with_buf\n"
        call = (f"    let (r1, _) ←\n      {op}\n"
                "        wrappers.Hasher (core.convert.FromSame core.io.error.Error) residual\n")
        before = f"def other := {op} Unit conv residual\n\n"
        mid = "    ok (r1, back)\n\n"
        after = "    ok (r1, back, buf1)\n\n" + before
        raw = before + start1 + call + mid + start2 + call + after
        want = (before + start1 + call.replace(op, "fromResidualBorrow") + mid
                + start2 + call.replace(op, "fromResidualBorrow") + after)
        self.assertEqual(bind_reader_residual(raw), want)
        for broken in (raw.replace("r1, _", "r1, used", 1), raw.replace("FromSame", "Other", 1),
                       raw.replace(call, call * 2, 1), raw + start1, raw.replace(start1, ""),
                       raw.replace(start2, ""), raw.replace(call, "", 1) + call,
                       raw.replace(call, call + "    let _ := fromResidualBorrow\n", 1)):
            with self.subTest(broken=broken), self.assertRaises(AssertionError):
                bind_reader_residual(broken)

    def test_update_reader_controls_require_the_affected_branch(self):
        from stdio_controls import CASES, reader_evidence
        pre = "update_reader_skips_precheck"
        expected = "ok (core.result.Result.Err e, fun x => saved)"
        fixtures = {
            pre: ("release", "⊢ (do let (r, self1) ← io.copy_wide inst r h; ...) =\n    fail e"),
            "update_reader_swallows_error": ("dev", "core.result.Result.is_err (core.result.Result.Err e)\n" + expected),
            "update_reader_rolls_back_on_error": ("dev", "ok (r1, fun r2 => h)\n" + expected),
        }
        for name, (profile, log) in fixtures.items():
            self.assertIn((name, "WrappersAndIo", profile), [(c[0], c[-2], c[-1]) for c in CASES])
            reader_evidence(name, "stop : update = fail e\n" + log)
            for partial in log.splitlines():
                with self.subTest(name=name, partial=partial), self.assertRaises(AssertionError):
                    reader_evidence(name, "stop : update = fail e\n" + partial)

    def test_stdio_profile_delta_catches_missing_checks_and_changed_operands(self):
        from stdio_check import check_profile_delta
        common = 'massert a\nmassert b\nmassert c\n'
        checked = common + ('i1 - filled\ni3 - filled\nfilled + n\nstart + filled\n'
                            'i3 * 4#usize\ni4 - 1#usize\ni8 + 1#usize\ni9 * 4096#usize\n'
                            'core.num.U64.MAX - i\ni1 + i2\n')
        wrapping = common + ('lift (Std.Usize.wrapping_sub i1 filled)\n'
                             'lift (Std.Usize.wrapping_sub i3 filled)\n'
                             'lift (Std.Usize.wrapping_add filled n)\n'
                             'lift (Std.Usize.wrapping_add start filled)\n'
                             'lift (Std.Usize.wrapping_mul i3 4#usize)\n'
                             'lift (Std.Usize.wrapping_sub i4 1#usize)\n'
                             'lift (Std.Usize.wrapping_add i8 1#usize)\n'
                             'lift (Std.Usize.wrapping_mul i9 4096#usize)\n'
                             'ok (Std.U64.wrapping_sub core.num.U64.MAX i)\n'
                             'lift (Std.I128.wrapping_add i1 i2)\n')
        with tempfile.TemporaryDirectory() as td:
            dev, rel = Path(td) / 'dev', Path(td) / 'release'
            for d, body in ((dev, checked), (rel, wrapping)):
                folder = d / 'gen/Api'
                folder.mkdir(parents=True)
                (folder / 'Types.lean').write_text('same')
                (folder / 'Funs.lean').write_text(body)
            self.assertEqual(check_profile_delta(dev, rel)['release_wrapping_ops'], 10)
            for stage, old, new in ((rel, 'massert a', ''), (dev, 'massert a', ''),
                                    (rel, 'wrapping_add', 'wrapping_sub'), (dev, 'i2', 'i1'),
                                    (rel, 'I128', 'U128'), (rel, 'i1 i2', 'i2 i1'),
                                    (rel, 'massert a', 'massert b'), (rel, '4#usize', '3#usize'),
                                    (dev, 'i1 + i2', 'wrapping_add i1 i2'), (rel, 'wrapping_add', 'add'),
                                    (rel, 'i1 i2', 'i1 i2 wrapping_add')):
                file = stage / 'gen/Api/Funs.lean'
                original = file.read_text()
                file.write_text(original.replace(old, new, 1))
                with self.subTest(old=old, new=new), self.assertRaises(AssertionError):
                    check_profile_delta(dev, rel)
                file.write_text(original)

    def test_archive_manifest_has_valid_sha256_and_hosts(self):
        hex64 = re.compile(r"^[0-9a-f]{64}$")
        self.assertEqual(
            set(api_run.ARCHIVES.keys()),
            {("Linux", "x86_64"), ("Linux", "aarch64"), ("Darwin", "arm64")},
        )
        for host, entries in api_run.ARCHIVES.items():
            self.assertEqual(set(entries.keys()), {"aeneas", "lean"}, host)
            for kind, (url, digest) in entries.items():
                self.assertTrue(url.startswith("https://"), (host, kind, url))
                self.assertRegex(digest, hex64, f"bad SHA-256 for {host}/{kind}")

    def test_host_key_normalization_and_fail_closed(self):
        self.assertEqual(api_run.host_key("Linux", "amd64"), ("Linux", "x86_64"))
        self.assertEqual(api_run.host_key("Linux", "arm64"), ("Linux", "aarch64"))
        self.assertEqual(api_run.host_key("Darwin", "aarch64"), ("Darwin", "arm64"))
        with self.assertRaises(RuntimeError):
            api_run.host_key("Windows", "x86_64")

    def test_verify_sha256_accepts_good_and_rejects_corrupted(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "blob.tar.gz"
            payload = b"blake3-servil pinned archive bytes"
            p.write_bytes(payload)
            good = sha256(payload).hexdigest()
            api_run.verify_sha256(p, good, "blob")
            bad = ("0" if good[0] != "0" else "1") + good[1:]
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                api_run.verify_sha256(p, bad, "blob")

    def test_proof_env_strips_compiler_overrides_and_isolates_cargo_home(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            aeneas = root / "aeneas"
            lean_bin = root / "lean" / "bin"
            cargo_home = root / "cargo-home"
            dirty = {
                "PATH": "/usr/bin:/bin",
                "RUSTFLAGS": "-D warnings",
                "RUSTC_WRAPPER": "sccache",
                "RUSTC_BOOTSTRAP": "1",
                "CARGO_PROFILE_RELEASE_LTO": "true",
                "CARGO_BUILD_RUSTFLAGS": "-C target-cpu=native",
                "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS": "-C lto",
                "LEAN_PATH": "/stale/lean",
                "HOME": "/home/tester",
            }
            clean = api_run.proof_env(dirty, aeneas, lean_bin, cargo_home)
            for forbidden in (
                "RUSTFLAGS",
                "RUSTC_WRAPPER",
                "RUSTC_BOOTSTRAP",
                "CARGO_PROFILE_RELEASE_LTO",
                "CARGO_BUILD_RUSTFLAGS",
                "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS",
                "LEAN_PATH",
            ):
                self.assertNotIn(forbidden, clean)
            self.assertEqual(clean["RUSTUP_TOOLCHAIN"], api_run.RUST_TOOLCHAIN)
            self.assertEqual(clean["AEB"], str((aeneas / "backends" / "lean").resolve()))
            self.assertEqual(clean["LEANBIN"], str(lean_bin.resolve()))
            self.assertEqual(clean["CARGO_HOME"], str(cargo_home.resolve()))
            self.assertTrue(clean["PATH"].startswith(f"{aeneas.resolve()}:"))

    def test_all_control_patterns_match_uniquely(self):
        """Every planted-fault control snippet across tools/verify/api/*controls.py
        must match its target source file exactly once so refactors cannot silently
        break weekly --controls CI (caught live on tree_controls.py)."""
        total = 0
        for driver in sorted(API.glob("*controls.py")):
            mod = import_module(driver.stem)
            for case in mod.CASES:
                name, rel, old = case[0], case[1], case[2]
                # `controls.py` names files relative to `src/`; every other `*controls.py` uses repo-relative paths.
                target = (REPO / "src" / rel) if driver.name == "controls.py" else (REPO / rel)
                self.assertTrue(target.is_file(), f"{driver.name}:{name} missing target {target}")
                count = target.read_text(encoding="utf-8").count(old)
                self.assertEqual(
                    count,
                    1,
                    f"{driver.name}:{name} expected 1 match in {target.relative_to(REPO)}, got {count}",
                )
                total += 1
        self.assertGreater(total, 150)

    def test_range_drivers_fail_closed_on_optimized_python_existing_or_overlapping_dirs(self):
        range_check = import_module("range_check")
        # Reject repository root, parent, descendant, and alternate-case alias on case-insensitive FS.
        for bad in (REPO, REPO.parent, REPO / "target" / "range-out"):
            with self.assertRaises(SystemExit):
                range_check.ensure_disjoint_from_root(bad)
        alt = Path(str(REPO).swapcase())
        if alt.exists() and alt.samefile(REPO):
            with self.assertRaises(SystemExit):
                range_check.ensure_disjoint_from_root(alt / "nested-out")
        # Verify `bind_range` checks exact import/trait/pattern counts and reversibility against raw Funs.lean.
        sample_raw = (
            "public import Api.Types\n"
            "public import Api.FunsExternal\n"
            "namespace range_api\n"
            + ("core.ops.function.FnMut x\n" * 6)
            + ("| platform.Platform.NEON => 0\n" * 8)
        )
        bound = range_check.bind_range(sample_raw)
        self.assertIn("public import Api.Types\n", bound)
        self.assertIn("public import Api.FunsExternal\n", bound)
        for broken in (
            sample_raw.replace("public import Api.Types\n", "", 1),
            sample_raw.replace("public import Api.Types\n", "-- public import Api.Types\n", 1),
            sample_raw + "public import Api.Types\n",
            sample_raw.replace("public import Api.FunsExternal\n", "", 1),
            sample_raw.replace("public import Api.FunsExternal\n", "-- public import Api.FunsExternal\n", 1),
            sample_raw + "public import Api.FunsExternal\n",
        ):
            with self.assertRaises(RuntimeError):
                range_check.bind_range(broken)
        for driver in ("range_check.py", "range_controls.py"):
            with self.subTest(driver=driver, mode="-O"):
                r = subprocess.run(
                    [sys.executable, "-O", "-I", "-B", str(API / driver)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("do not use -O", r.stderr)
            with self.subTest(driver=driver, mode="existing"), tempfile.TemporaryDirectory() as td:
                out = Path(td) / "previous"
                out.mkdir()
                sentinel = out / "keep"
                sentinel.write_text("old result")
                r = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("FileExistsError", r.stderr)
                self.assertEqual(sentinel.read_text(), "old result")

    def test_merkle_drivers_fail_closed_on_optimized_python_existing_or_overlapping_dirs(self):
        merkle_check = import_module("merkle_check")
        # Reject repository root, parent, descendant, and alternate-case alias on case-insensitive FS.
        for bad in (REPO, REPO.parent, REPO / "target" / "merkle-out"):
            with self.assertRaises(SystemExit):
                merkle_check.ensure_disjoint_from_root(bad)
        alt = Path(str(REPO).swapcase())
        if alt.exists() and alt.samefile(REPO):
            with self.assertRaises(SystemExit):
                merkle_check.ensure_disjoint_from_root(alt / "nested-out")
        # Verify `bind_merkle` checks exact-line imports, pattern/constructor counts,
        # release shift cast, and reversibility against raw Funs.lean.
        sample_dev = (
            "public import Api.Types\n"
            "public import Api.FunsExternal\n"
            "namespace merkle_api\n"
            + ("| platform.Platform.NEON => 0\n" * 6)
            + ("=> ok platform.Platform.NEON\n" * 2)
        )
        bound_dev = merkle_check.bind_merkle(sample_dev, "dev")
        self.assertIn("variable [MerkleHost]\n", bound_dev)
        sample_rel = (
            sample_dev
            + "\ndef throughput.parent_place\n  (place : Std.U64) : Result Std.U64 := do\n"
            + "  let i6 ← lift (Std.U64.wrapping_shr i5 1#i32)\n"
            + "  ok i6\n\n"
        )
        bound_rel = merkle_check.bind_merkle(sample_rel, "release")
        self.assertIn("IScalar.hcast .U32 1#i32", bound_rel)
        # Release cast must reject shifts outside `throughput.parent_place`
        # (including an immediately adjacent top-level def with no blank line).
        rel_wrong_fn = sample_rel.replace("def throughput.parent_place\n", "def throughput.other_fn\n", 1)
        rel_dup_outside = sample_rel + "def throughput.other_fn := do\n  let i6 ← lift (Std.U64.wrapping_shr i5 1#i32)\n"
        rel_adjacent_fn = (
            sample_dev
            + "\ndef throughput.parent_place\n  (place : Std.U64) : Result Std.U64 := do\n"
            + "  let i6 ← i5 >>> 1#i32\n"
            + "  ok i6\n"
            + "def throughput.other_fn (place : Std.U64) : Result Std.U64 := do\n"
            + "  let i6 ← lift (Std.U64.wrapping_shr i5 1#i32)\n"
            + "  ok i6\n"
        )
        for bad_rel in (sample_dev, rel_wrong_fn, rel_dup_outside, rel_adjacent_fn):
            with self.assertRaises(RuntimeError):
                merkle_check.bind_merkle(bad_rel, "release")
        for broken in (
            sample_dev.replace("public import Api.Types\n", "", 1),
            sample_dev.replace("public import Api.Types\n", "-- public import Api.Types\n", 1),
            sample_dev + "public import Api.Types\n",
            sample_dev.replace("public import Api.FunsExternal\n", "", 1),
            sample_dev.replace("public import Api.FunsExternal\n", "-- public import Api.FunsExternal\n", 1),
            sample_dev + "public import Api.FunsExternal\n",
        ):
            with self.assertRaises(RuntimeError):
                merkle_check.bind_merkle(broken, "dev")
        for driver in ("merkle_check.py", "merkle_controls.py"):
            with self.subTest(driver=driver, mode="-O"):
                r = subprocess.run(
                    [sys.executable, "-O", "-I", "-B", str(API / driver)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("do not use -O", r.stderr)
            with self.subTest(driver=driver, mode="existing"), tempfile.TemporaryDirectory() as td:
                out = Path(td) / "previous"
                out.mkdir()
                sentinel = out / "keep"
                sentinel.write_text("old result")
                r = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("FileExistsError", r.stderr)
                self.assertEqual(sentinel.read_text(), "old result")

    def test_hex_drivers_fail_closed_on_optimized_python_existing_or_overlapping_dirs(self):
        hex_check = import_module("hex_check")
        # Reject repository root, parent, descendant, and alternate-case alias on case-insensitive FS.
        for bad in (REPO, REPO.parent, REPO / "target" / "hex-out"):
            with self.assertRaises(SystemExit):
                hex_check.ensure_disjoint_from_root(bad)
        alt = Path(str(REPO).swapcase())
        if alt.exists() and alt.samefile(REPO):
            with self.assertRaises(SystemExit):
                hex_check.ensure_disjoint_from_root(alt / "nested-out")
        # Verify `bind_hex` keeps both `dev` and `release` byte-for-byte unchanged,
        # enforces exact-line imports, and `_apply_scoped_shift` rejects wrong-fn,
        # duplicated, or adjacent-def shifts.
        sample_dev = (
            "public import Api.Types\n"
            "public import Api.FunsExternal\n"
            "namespace hex_api\n"
        )
        self.assertEqual(hex_check.bind_hex(sample_dev, "dev"), sample_dev)
        self.assertEqual(hex_check.bind_hex(sample_dev, "release"), sample_dev)
        sample_shift_fn = (
            sample_dev
            + "\ndef Sample.fn\n"
            + "  (a : Std.U8) : Result Std.U8 := do\n"
            + "  let i2 ← lift (Std.U8.wrapping_shr i1 4#i32)\n"
            + "  ok i2\n\n"
        )
        bound_shift = hex_check._apply_scoped_shift(
            sample_shift_fn,
            "def Sample.fn",
            "  let i2 ← lift (Std.U8.wrapping_shr i1 4#i32)",
            "  let i2 ← lift (Std.U8.wrapping_shr i1 (IScalar.hcast .U32 4#i32))",
        )
        self.assertEqual(bound_shift.count("IScalar.hcast .U32 4#i32"), 1)
        rel_wrong_fn = sample_shift_fn.replace("def Sample.fn", "def Sample.other", 1)
        rel_dup_outside = sample_shift_fn + "def Sample.other := do\n  let i2 ← lift (Std.U8.wrapping_shr i1 4#i32)\n"
        rel_adjacent_fn = (
            sample_dev
            + "\ndef Sample.fn\n"
            + "  (a : Std.U8) : Result Std.U8 := do\n"
            + "  let i2 ← i1 >>> 4#i32\n"
            + "  ok i2\n"
            + "def Sample.other := do\n"
            + "  let i2 ← lift (Std.U8.wrapping_shr i1 4#i32)\n"
            + "  ok i2\n"
        )
        for bad_rel in (sample_dev, rel_wrong_fn, rel_dup_outside, rel_adjacent_fn):
            with self.assertRaises(RuntimeError):
                hex_check._apply_scoped_shift(
                    bad_rel,
                    "def Sample.fn",
                    "  let i2 ← lift (Std.U8.wrapping_shr i1 4#i32)",
                    "  let i2 ← lift (Std.U8.wrapping_shr i1 (IScalar.hcast .U32 4#i32))",
                )
        for broken in (
            sample_dev.replace("public import Api.Types\n", "", 1),
            sample_dev.replace("public import Api.Types\n", "-- public import Api.Types\n", 1),
            sample_dev + "public import Api.Types\n",
            sample_dev.replace("public import Api.FunsExternal\n", "", 1),
            sample_dev.replace("public import Api.FunsExternal\n", "-- public import Api.FunsExternal\n", 1),
            sample_dev + "public import Api.FunsExternal\n",
        ):
            with self.assertRaises(RuntimeError):
                hex_check.bind_hex(broken, "dev")
        for driver in ("hex_check.py", "hex_controls.py"):
            with self.subTest(driver=driver, mode="-O"):
                r = subprocess.run(
                    [sys.executable, "-O", "-I", "-B", str(API / driver)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("do not use -O", r.stderr)
            with self.subTest(driver=driver, mode="existing"), tempfile.TemporaryDirectory() as td:
                out = Path(td) / "previous"
                out.mkdir()
                sentinel = out / "keep"
                sentinel.write_text("old result")
                r = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("FileExistsError", r.stderr)
                self.assertEqual(sentinel.read_text(), "old result")

    def test_hex_hardening_and_control_coverage(self):
        hex_check = import_module("hex_check")
        hex_controls = import_module("hex_controls")
        # 1. Unsupported/32-bit target is refused before creating output directory.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "should-not-exist"
            r = subprocess.run(
                [sys.executable, "-I", "-B", str(API / "hex_check.py"), str(out), "wasm32-unknown-unknown"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("unsupported target", r.stderr)
            self.assertFalse(out.exists())
        # 2. Duplicate #print axioms records (even if later record is clean) must fail closed.
        clean_axioms = "\n".join(
            f"'{c}' depends on axioms: [propext, Classical.choice, Quot.sound]"
            for c in hex_check.CLAIMS
        )
        self.assertEqual(len(hex_check.check_axioms(clean_axioms)), len(hex_check.CLAIMS))
        poisoned_dup = (
            f"'{hex_check.CLAIMS[0]}' depends on axioms: [sorryAx]\n" + clean_axioms
        )
        with self.assertRaises(AssertionError):
            hex_check.check_axioms(poisoned_dup)
        # 3. Indented adjacent declarations, block-commented imports/namespaces,
        # and broken TypesExternal imports must fail closed.
        sample_dev = (
            "public import Api.Types\n"
            "public import Api.FunsExternal\n"
            "namespace hex_api\n"
        )
        rel_indented_adj = (
            sample_dev
            + "\ndef Hash.as_bytes (self : Hash) : Result (Array Std.U8 32#usize) := do\n"
            + "  ok self\n"
            + "  def Hash.inner := do\n"
            + "  ok self\n"
        )
        rel_private_adj = rel_indented_adj.replace("  def Hash.inner := do\n", "  private def Hash.other := do\n", 1)
        rel_public_adj = rel_indented_adj.replace("  def Hash.inner := do\n", "  public def Hash.other := do\n", 1)
        rel_opaque_adj = rel_indented_adj.replace("  def Hash.inner := do\n", "  opaque Hash.other : Result Std.U8 := do\n", 1)
        rel_attr_adj = rel_indented_adj.replace("  def Hash.inner := do\n", "  @[inline] def Hash.other := do\n", 1)
        rel_multiline_adj = rel_indented_adj.replace("  def Hash.inner := do\n", "  def\n    Hash.other := do\n", 1)
        for bad_rel in (
            rel_indented_adj,
            rel_private_adj,
            rel_public_adj,
            rel_opaque_adj,
            rel_attr_adj,
            rel_multiline_adj,
        ):
            with self.assertRaises(RuntimeError):
                hex_check.bind_hex(bad_rel, "release")
        # `_apply_scoped_shift` still rejects non-canonical/out-of-scope shifts and unknown decls.
        shift_hdr = "def Sample.fn"
        shift_old = "  let i2 ← lift (Std.U8.wrapping_shr i1 4#i32)"
        shift_new = "  let i2 ← lift (Std.U8.wrapping_shr i1 (IScalar.hcast .U32 4#i32))"
        for bad_shift_src in (
            f"{shift_hdr} : Result Std.U8 := do\n{shift_old}\n    {shift_old.strip()}\n  ok i2\n",
            f"{shift_hdr} : Result Std.U8 := do\n  ok 0#u8\n  futuredecl Other {{T : Type}} : Result Std.U8 := do\n{shift_old}\n",
            f"{shift_hdr} : Result Std.U8 := do\n  ok 0#u8\n  futuredecl Other {{T : Type}} : Result Std.U8 :=\n{shift_old}\n",
        ):
            with self.assertRaises(RuntimeError):
                hex_check._apply_scoped_shift(bad_shift_src, shift_hdr, shift_old, shift_new)
        for bad_comm in (
            "/-\npublic import Api.Types\n-/\npublic import Api.FunsExternal\nnamespace hex_api\n",
            "public import Api.Types\npublic import Api.FunsExternal\n/- namespace hex_api -/\n",
        ):
            with self.assertRaises(RuntimeError):
                hex_check.bind_hex(bad_comm, "dev")
        self.assertEqual(hex_check.validate_types("public import Api.TypesExternal\n"), "public import Api.TypesExternal\n")
        for bad_t in (
            "",
            "-- public import Api.TypesExternal\n",
            "/- public import Api.TypesExternal -/\n",
            "public import Api.TypesExternal\npublic import Api.TypesExternal\n",
        ):
            with self.assertRaises(RuntimeError):
                hex_check.validate_types(bad_t)
        # 4. Profile-delta validation parses attributed & multiline defs, rejects commented
        # wrapping ops, unrelated massert drift, and hidden changes in attributed/multiline defs.
        dev_funs = "\n".join([
            "@[global_simps, irreducible] def BLOCK_LEN : Std.Usize := 64#usize",
            "def\n  block.Batch.closure_1.call\n  (a : Std.Usize) : Result Bool := do\n  ok (a <= 1#usize)",
            "def block.Blocks.from_mut : Result Unit := do\n  let a ← b - 1#usize\n  ok ()",
            "def block.Blocks.from_zero_padded : Result Unit := do\n  let a ← b - 1#usize\n  ok ()",
            "def hasher.subtree_len : Result Unit := do\n  let a ← b - 1#u32\n  ok ()",
            "def Hash.as_bytes : Result Unit := do\n  massert ok0\n  ok ()",
        ]) + "\n"
        rel_funs = (
            dev_funs
            .replace("let a ← b - 1#usize", "let a ← lift (Std.Usize.wrapping_sub b 1#usize)")
            .replace("let a ← b - 1#u32", "let a ← lift (Std.U32.wrapping_sub b 1#u32)")
        )
        delta = hex_check.check_profile_delta_texts("T", "T", dev_funs, rel_funs)
        self.assertEqual(delta["total_defs"], 6)
        self.assertEqual(delta["dev_massert"], 1)
        self.assertEqual(delta["release_massert"], 1)
        for bad_rel in (
            dev_funs.replace("  massert ok0\n", "  -- wrapping_add\n"),
            rel_funs.replace("  massert ok0\n", ""),
            rel_funs.replace("64#usize", "32#usize", 1),
            rel_funs.replace("ok (a <= 1#usize)", "ok (a < 1#usize)", 1),
            rel_funs.replace("ok (a <= 1#usize)", "massert true\n  ok (a <= 1#usize)", 1),
            rel_funs.replace(
                "def hasher.subtree_len : Result Unit := do\n",
                "def hasher.subtree_len : Result Unit := do\n  public def Hash.injected := do\n",
                1,
            ),
            rel_funs.replace(
                "def hasher.subtree_len : Result Unit := do\n",
                "def hasher.subtree_len : Result Unit := do\n  opaque Hash.injected : Nat\n",
                1,
            ),
            rel_funs.replace(
                "def hasher.subtree_len : Result Unit := do\n",
                "def hasher.subtree_len : Result Unit := do\n  futuredecl Hash.injected (x : Nat) : Nat := do\n",
                1,
            ),
            rel_funs.replace(
                "def hasher.subtree_len : Result Unit := do\n",
                "def hasher.subtree_len : Result Unit := do\n  futuredecl Hash.injected {T : Type} (x : Nat) : Nat := x\n",
                1,
            ),
        ):
            with self.assertRaises(AssertionError):
                hex_check.check_profile_delta_texts("T", "T", dev_funs, bad_rel)
        # 5. All 13 START_FROM roots are directly covered by hex_controls.CASES, CASE_EVIDENCE, and hex_witnesses.
        hex_witnesses = import_module("hex_witnesses")
        case_names = [c[0] for c in hex_controls.CASES]
        self.assertEqual(set(case_names), set(hex_controls.CONTROL_ROOTS))
        self.assertEqual(set(case_names), set(hex_controls.CASE_EVIDENCE))
        self.assertEqual(set(case_names), set(hex_witnesses.WITNESSES))
        self.assertTrue(all(hex_controls.CASE_EVIDENCE[n] for n in case_names))
        missing_roots = set(hex_check.START_FROM) - set(hex_controls.CONTROL_ROOTS.values())
        self.assertEqual(missing_roots, set(), f"roots missing direct fault controls: {missing_roots}")
        # 6. Neutral diagnostic rejection + witness axiom enforcement.
        neutral_diag = (
            "HexAndHash.lean:394:6: error: Tactic `rewrite` failed: Did not find an occurrence\n"
            "⊢ (do let (s, _) ← core.slice.Slice.split_at (Array.to_slice h) 32#usize\n"
            "      Hash.from_slice s) = ok (core.result.Result.Ok h)\n"
        )
        with self.assertRaisesRegex(AssertionError, "missing expected evidence"):
            hex_controls.verify_rejection("hash_as_slice_return_empty", "HexAndHash", 1, neutral_diag)
        genuine_diag = (
            "HexAndHash.lean:399:6: error: Tactic `rewrite` failed: Did not find an occurrence\n"
            "⊢ Hash.from_slice (Std.Array.empty U8).to_slice = ok (core.result.Result.Ok h)\n"
        )
        self.assertIn(
            "HexAndHash.lean:399:6",
            hex_controls.verify_rejection("hash_as_slice_return_empty", "HexAndHash", 1, genuine_diag),
        )
        self.assertEqual(
            hex_controls.verify_witness_axioms(
                "fixture", "'HexWitness.refutes' depends on axioms: [propext, Classical.choice, Quot.sound]\n"
            ),
            ["Classical.choice", "Quot.sound", "propext"],
        )
        for bad_ax in (
            "",
            "'HexWitness.refutes' depends on axioms: [propext, sorryAx]\n",
            "'HexWitness.refutes' depends on axioms: [propext, Lean.ofReduceBool]\n",
            "'HexWitness.refutes' depends on axioms: [sorryAx]\n'HexWitness.refutes' depends on axioms: [propext]\n",
        ):
            with self.assertRaises(AssertionError):
                hex_controls.verify_witness_axioms("fixture", bad_ax)

    def test_output_drivers_fail_closed_and_hardening(self):
        output_check = import_module("output_check")
        output_controls = import_module("output_controls")
        output_witnesses = import_module("output_witnesses")
        # 1. Disjoint work directory guard (including case-insensitive alias if present).
        for bad in (REPO, REPO.parent, REPO / "target" / "output-out"):
            with self.assertRaises(SystemExit):
                output_check.ensure_disjoint_from_root(bad)
        alt = Path(str(REPO).swapcase())
        if alt.exists() and alt.samefile(REPO):
            with self.assertRaises(SystemExit):
                output_check.ensure_disjoint_from_root(alt / "nested-out")
        # 2. Unsupported target refused before creating output directory.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "should-not-exist"
            r = subprocess.run(
                [sys.executable, "-I", "-B", str(API / "output_check.py"), str(out), "x86_64-unknown-linux-gnu"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("unsupported target", r.stderr)
            self.assertFalse(out.exists())
        # 3. `-O` and existing output directory refused for both check and controls drivers.
        for driver in ("output_check.py", "output_controls.py"):
            with self.subTest(driver=driver, mode="-O"):
                r = subprocess.run(
                    [sys.executable, "-O", "-I", "-B", str(API / driver)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("do not use -O", r.stderr)
            with self.subTest(driver=driver, mode="existing"), tempfile.TemporaryDirectory() as td:
                out = Path(td) / "previous"
                out.mkdir()
                sentinel = out / "keep"
                sentinel.write_text("old result")
                r = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("FileExistsError", r.stderr)
                self.assertEqual(sentinel.read_text(), "old result")
        # 4. `bind_output`: exact imports, scoped release casts, and adversarial boundary rejection.
        base_dev = (
            "public import Aeneas\n"
            "public import Api.Types\n"
            "public import Api.FunsExternal\n"
            "namespace output_api\n"
            "def hasher.CvStack.is_row (self : hasher.CvStack) (i : Std.Usize) : Result Bool := do\n"
            "  let i1 ← self.wide >>> i\n"
            "  let i2 ← lift (i1 &&& 1#u64)\n"
            "  ok (i2 = 1#u64)\n"
            "def hasher.CvStack.push (self : hasher.CvStack) (cv : Array Std.U8 32#usize) : Result hasher.CvStack := do\n"
            "  let self1 ← hasher.CvStack.set self self.len cv\n"
            "  let i ← 1#u64 <<< self1.len\n"
            "  let i1 ← lift (~~~ i)\n"
            "  let i2 ← lift (self1.wide &&& i1)\n"
            "  let i3 ← self1.len + 1#usize\n"
            "  ok { self1 with len := i3, wide := i2 }\n"
            "def hasher.Output.root_hash (self : hasher.Output) : Result Hash := do\n"
            "  massert (self.counter = 0#u64)\n"
            "  let a ← hasher.Output.root_bytes self\n"
            "  ok a\n"
            'def msg_lit : String := "one -- digest"\n'
            "end output_api\n"
        )
        base_rel = (
            base_dev
            .replace("  let i1 ← self.wide >>> i\n", "  let i1 ← lift (Std.U64.wrapping_shr self.wide i)\n", 1)
            .replace("  let i ← 1#u64 <<< self1.len\n", "  let i ← lift (Std.U64.wrapping_shl 1#u64 self1.len)\n", 1)
            .replace("  let i3 ← self1.len + 1#usize\n", "  let i3 ← lift (Std.Usize.wrapping_add self1.len 1#usize)\n", 1)
            .replace("  massert (self.counter = 0#u64)\n", "", 1)
        )
        bound_dev = output_check.bind_output(base_dev, "dev")
        bound_rel = output_check.bind_output(base_rel, "release")
        self.assertIn("variable [OutputHost]\n", bound_dev)
        self.assertEqual(bound_rel.count("UScalar.cast .U32 "), 2)
        # Single-line ASCII quoted identifiers such as `«end»` are permitted.
        self.assertIn("«end»", output_check.bind_output(base_dev.replace("def msg_lit", "def «end»"), "dev"))
        for bad_funs, prof in (
            (base_dev.replace("public import Api.Types\n", "", 1), "dev"),
            (base_dev.replace("public import Api.FunsExternal\n", "", 1), "dev"),
            ("public import Extra\n" + base_dev, "dev"),
            (base_dev + "\tdef tab_sneak : Nat := 0\n", "dev"),
            (base_dev + "axiom bad_top : False\n", "dev"),
            (base_dev + "#eval 1\n", "dev"),
            (base_dev.replace('"one -- digest"', 'r#"raw"#'), "dev"),
            (base_dev.replace('"one -- digest"', '"line1\n  massert (self.counter = 0#u64)\n"'), "dev"),
            (base_dev.replace('def msg_lit', 'def «multi\n  massert (self.counter = 0#u64)\n»'), "dev"),
            (base_dev.replace('def msg_lit', 'def «π»'), "dev"),
            (base_dev.replace('def msg_lit', '@[reducible,\n  inline] axiom bad_attr : False\ndef msg_lit'), "dev"),
            (base_dev.replace('def msg_lit', '@[reducible,\n  axiom inside_attr : True\n]\ndef msg_lit'), "dev"),
            (base_dev.replace('def msg_lit', '@[reducible,\n  axiom close_attr : True]\ndef msg_lit'), "dev"),
            (base_dev.replace('ok a\n', 'ok a #check Nat\n'), "dev"),
            (base_dev.replace('ok a\n', 'let x1 := 1; x1#u8\n'), "dev"),
            (base_rel.replace("def hasher.CvStack.is_row ", "def hasher.CvStack.is_row' ", 1), "release"),
            (base_rel.replace("def hasher.CvStack.push ", "def hasher.CvStack.other ", 1), "release"),
            (base_rel + "\ndef extra := do\n  let i ← lift (Std.U64.wrapping_shl 1#u64 self1.len)\n", "release"),
        ):
            with self.assertRaises(RuntimeError):
                output_check.bind_output(bad_funs, prof)
        # Strict validate_types rejects extra imports, multiline attr tails, same-line #check, constructor tails, and axioms (B2).
        valid_types = "module\npublic import Aeneas\npublic import Api.TypesExternal\nnamespace output_api\ninductive P where\n| A : P\nend output_api\n"
        self.assertEqual(output_check.validate_types(valid_types), valid_types)
        for bad_types in (
            "public import Api.TypesExternal\n",
            valid_types + "axiom extra : Nat\n",
            "public import Extra\n" + valid_types,
            valid_types + "#eval 1\n",
            valid_types.replace("| A : P\n", "| A : P axiom sneak : True\n"),
            valid_types.replace("end output_api\n", "@[reducible,\n  inline] axiom sneak : False\nend output_api\n"),
            valid_types.replace("end output_api\n", "@[reducible,\n  axiom inside : True\n]\nend output_api\n"),
            valid_types.replace("end output_api\n", "@[reducible,\n  axiom close : True]\nend output_api\n"),
            valid_types.replace("end output_api\n", "def T := Unit #check Unit\nend output_api\n"),
            valid_types.replace("end output_api\n", "def T := x1#u8\nend output_api\n"),
        ):
            with self.assertRaises(RuntimeError):
                output_check.validate_types(bad_types)
        # 5. Ordered profile delta + live-code counting + B1/B2/B3/B4/B5 regressions.
        delta = output_check.check_profile_delta_texts("T", "T", bound_dev, bound_rel)
        self.assertEqual(delta["total_defs"], 4)
        self.assertEqual(delta["release_wrapping_ops"], 3)
        relocated = bound_rel.replace(
            'def msg_lit : String := "one -- digest"\nend output_api\n',
            'end output_api\ndef msg_lit : String := "one -- digest"\n',
            1,
        )
        for bad_rel in (
            bound_rel.replace("wrapping_add self1.len 1#usize", "wrapping_add self1.len 2#usize", 1),
            relocated,
        ):
            with self.assertRaises(AssertionError):
                output_check.check_profile_delta_texts("T", "T", bound_dev, bad_rel)
        # String-only wrapping/massert tokens do not inflate live-code counts (B1).
        str_dev = bound_dev.replace('"one -- digest"', '"wrapping_add massert "')
        str_rel = bound_rel.replace('"one -- digest"', '"wrapping_add massert "')
        str_delta = output_check.check_profile_delta_texts("T", "T", str_dev, str_rel)
        self.assertEqual((str_delta["dev_wrapping_ops"], str_delta["release_wrapping_ops"]), (0, 3))
        # B3: Lean --json structured records reject split error+info, path-only, wrong-file, and plain-text.
        import json as _json
        good_json = _json.dumps({
            "severity": "error", "fileName": "tools/verify/api/output/KeyedAndCompressor.lean",
            "pos": {"line": 49, "column": 6},
            "data": "Tactic `rewrite` failed\n  OutputHost.compress_one_at 32#usize input 0#u64\n  OutputHost.compress_one_at 32#usize input counter",
        }) + "\n"
        self.assertIn(
            "KeyedAndCompressor.lean:49:6",
            output_controls.verify_rejection("compressor_compress_at_zero_counter", "KeyedAndCompressor", 1, good_json),
        )
        split_json = (
            _json.dumps({
                "severity": "error", "fileName": "tools/verify/api/output/KeyedAndCompressor.lean",
                "pos": {"line": 49, "column": 6},
                "data": "Tactic `rewrite` failed\n  OutputHost.compress_one_at 32#usize input 0#u64",
            }) + "\n"
            + _json.dumps({
                "severity": "information", "fileName": "tools/verify/api/output/KeyedAndCompressor.lean",
                "pos": {"line": 50, "column": 2},
                "data": "OutputHost.compress_one_at 32#usize input counter",
            }) + "\n"
        )
        path_only_json = _json.dumps({
            "severity": "error",
            "fileName": "/tmp/OutputHost.compress_one_at 32#usize input 0#u64/OutputHost.compress_one_at 32#usize input counter/KeyedAndCompressor.lean",
            "pos": {"line": 1, "column": 1},
            "data": "Type mismatch\n  unrelated goal",
        }) + "\n"
        for bad_diag in (split_json, path_only_json, "plain text error without json\n"):
            with self.assertRaises(AssertionError):
                output_controls.verify_rejection("compressor_compress_at_zero_counter", "KeyedAndCompressor", 1, bad_diag)
        # B4: strict witness and check axiom grammar (no empty/malformed brackets or unknown targets).
        for bad_wit in (
            "'OutputWitness.refutes' depends on axioms: [sorryAx]\n",
            "'OutputWitness.refutes' depends on axioms: []\n",
            "'OutputWitness.refutes' depends on axioms: [,,]\n",
            "'OutputWitness.refutes' depends on axioms: [propext,,propext,]\n",
            "'Other.thm' depends on axioms: [propext]\n",
        ):
            with self.assertRaises(AssertionError):
                output_controls.verify_witness_axioms("fixture", bad_wit)
        clean_ax = "\n".join(
            f"'{c}' depends on axioms: [propext, Classical.choice, Quot.sound]"
            for c in output_check.CLAIMS
        )
        with self.assertRaises(AssertionError):
            output_check.check_axioms(clean_ax + "\n'Extra.thm' depends on axioms: [propext]\n")
        # B5: verify_profile refuses existing profile directory and preserves sentinel (no rmtree).
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td) / "dev"
            prof_dir.mkdir()
            sentinel = prof_dir / "keep"
            sentinel.write_text("intact")
            with self.assertRaises(FileExistsError):
                output_check.verify_profile("dev", "aarch64-apple-darwin", Path(td), Path(td), {}, Path(td), Path(td))
            self.assertEqual(sentinel.read_text(), "intact")
        # Full 15/15 START_FROM coverage + witness completeness.
        case_names = {c[0] for c in output_controls.CASES}
        self.assertEqual(set(output_controls.CASE_ROOTS), case_names)
        self.assertEqual(set(output_controls.CASE_EVIDENCE), case_names)
        self.assertEqual(set(output_witnesses.WITNESS_BODIES), case_names)
        for root in output_check.START_FROM:
            self.assertIn(root, set(output_controls.CASE_ROOTS.values()), f"missing control for {root}")
        self.assertEqual(
            output_controls.verify_witness_axioms(
                "fixture", "'OutputWitness.refutes' depends on axioms: [propext, Classical.choice, Quot.sound]\n"
            ),
            ["Classical.choice", "Quot.sound", "propext"],
        )

    def test_core_complete_suite_integrity(self):
        import json as _json
        cc = import_module("core_complete_check")
        ctrl = import_module("core_complete_controls")
        # 1. Signatures inventory matches CLAIMS 1:1.
        cc.check_signatures_inventory(cc.SIGNATURES)
        with self.assertRaises(RuntimeError):
            cc.check_signatures_inventory("import Claims\n")
        # 2. Target validation, existing-dir refusal, and in-repo refusal (no rmtree).
        for bad in ("x86_64-unknown-linux-gnu", "riscv64gc-unknown-linux-gnu"):
            with self.assertRaises(SystemExit):
                cc.validate_target(bad)
        for driver in ("core_complete_check.py", "core_complete_controls.py"):
            with self.subTest(driver=driver), tempfile.TemporaryDirectory() as td:
                out = Path(td) / "existing"
                out.mkdir()
                sentinel = out / "keep"
                sentinel.write_text("intact")
                res = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(out)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("FileExistsError", res.stderr)
                self.assertEqual(sentinel.read_text(), "intact")
                res_repo = subprocess.run(
                    [sys.executable, "-I", "-B", str(API / driver), str(REPO / "target" / "in-repo-forbidden")],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(res_repo.returncode, 0)
                self.assertIn("disjoint from repository root", res_repo.stderr)
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td) / "dev"
            prof_dir.mkdir()
            sentinel = prof_dir / "keep"
            sentinel.write_text("intact")
            with self.assertRaises(FileExistsError):
                cc.verify_profile("dev", "aarch64-apple-darwin", Path(td), Path(td), {}, Path(td), Path(td))
            self.assertEqual(sentinel.read_text(), "intact")
        # 3. Strict bind_core + validate_types adversarial rejection.
        valid_types, valid_funs_dev = self._core_complete_sample_sources(cc)
        valid_funs_rel = valid_funs_dev.replace(
            "  let i6 ← i5 >>> 1#i32\n",
            "  let i6 ← lift (Std.U64.wrapping_shr i5 1#i32)\n",
            1,
        )
        _, b_dev = cc.bind_core(valid_types, valid_funs_dev, "dev")
        _, b_rel = cc.bind_core(valid_types, valid_funs_rel, "release")
        self.assertIn("variable [CoreHost]\n", b_dev)
        self.assertIn("IScalar.hcast .U32 1#i32", b_rel)
        for bad_funs in (
            valid_funs_dev + "axiom sneak : False\n",
            valid_funs_dev + "#eval 1\n",
            valid_funs_dev + "partial_fixpoint axiom sneak : False\n",
            "public import Extra\n" + valid_funs_dev,
            valid_funs_dev + "\tdef tab_sneak : Nat := 0\n",
        ):
            with self.assertRaises(RuntimeError):
                cc.bind_core(valid_types, bad_funs, "dev")
        for bad_types in (
            valid_types + "axiom sneak : False\n",
            valid_types + "#check Nat\n",
            "public import Extra\n" + valid_types,
        ):
            with self.assertRaises(RuntimeError):
                cc.validate_types(bad_types)
        # 4. Strict check_axioms rejects extra/missing/non-standard axioms.
        clean_ax = "\n".join(
            f"'{c}' depends on axioms: [propext, Classical.choice, Quot.sound]"
            for c in cc.CLAIMS
        )
        self.assertEqual(len(cc.check_axioms(clean_ax)), len(cc.CLAIMS))
        for bad_ax in (
            clean_ax + "\n'Extra.thm' depends on axioms: [propext]\n",
            clean_ax.replace("Classical.choice", "sorryAx", 1),
            "\n".join(clean_ax.splitlines()[1:]),
        ):
            with self.assertRaises(RuntimeError):
                cc.check_axioms(bad_ax)
        # 5. Full START_FROM control + witness parity.
        cw = import_module("core_complete_witnesses")
        case_names = {c[0] for c in ctrl.CASES}
        self.assertEqual(len(ctrl.CASES), len(case_names))
        self.assertEqual(set(ctrl.CASE_ROOTS), case_names)
        self.assertEqual(set(ctrl.CASE_EVIDENCE), case_names)
        self.assertEqual(set(cw.WITNESSES), case_names)
        for root in cc.START_FROM:
            self.assertIn(root, set(ctrl.CASE_ROOTS.values()), f"missing control for {root}")

    @staticmethod
    def _core_complete_sample_sources(cc):
        nz_struct = (
            "structure core.num.nonzero.ZeroablePrimitive (Self : Type) where\n"
            + cc._NONZERO_TYPES_OLD
        )
        nz_impl = (
            "def U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner : "
            "core.num.nonzero.ZeroablePrimitive Std.U64 := {\n"
            + cc._NONZERO_FUNS_OLD
            + "}\n"
        )
        types_src = (
            "module\npublic import Aeneas\npublic import Api.TypesExternal\n"
            "namespace core_api\n" + nz_struct + "end core_api\n"
        )
        funs_src = (
            "module\npublic import Aeneas\npublic import Api.Types\npublic import Api.FunsExternal\n"
            "namespace core_api\n"
            "def Mode.key_and_flags (m : Mode) : Result Unit := do\n"
            "  let a ← domain.Domain.impl.key domain\n"
            "  let i ← domain.Domain.impl.flags domain\n"
            "  ok ()\n"
            "def incremental.Hasher.new (m : Mode) : Result Unit := do\n"
            "  let a ← domain.Domain.impl.key domain\n"
            "  let i ← domain.Domain.impl.flags domain\n"
            "  ok ()\n"
            "def hash_many_serial_from (b : Bool) : Result Unit := do\n"
            "  let turn ← platform.Sme2Turn.take platform b\n"
            "  let p ← platform.Sme2Turn.impl.platform turn\n"
            "  ok ()\n"
            "def block.Batch.from_blocks_with\n"
            "  {T1 : Type _} (coreopsfunctionFnMutT1PairUsizeMutASliceU8TupleInst :\n"
            "  Unit) : Result Unit := ok ()\n"
            "@[reducible]\n"
            "impl_def block.Batch.Insts.Blake3_servil_coreBlockPrepared : block.Prepared\n"
            "  block.Batch := {\n"
            "  as_batch := block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch\n"
            "}\n"
            "def throughput.parent_place (p : U64) : Result U64 := do\n"
            "  let i6 ← i5 >>> 1#i32\n"
            "  ok i6\n"
            + nz_impl + "end core_api\n"
        )
        return types_src, funs_src

    def test_core_complete_lexical_and_binding_hardening(self):
        cc = import_module("core_complete_check")
        valid_types, valid_funs = self._core_complete_sample_sources(cc)
        # Char literal containing '"' cannot mask live Lean syntax or splice declarations.
        char_probe = "def probeChar : Char := '\"' #check Nat def probeChar2 : Char := '\"'\n"
        splice_funs = valid_funs.replace(
            "def incremental.Hasher.new (m : Mode) : Result Unit := do\n",
            "def incremental.Hasher.new : Char := '\"' def sibling (_c : Char := '\"') : Result Unit := do\n",
            1,
        )
        for bad_types in (
            valid_types.replace("end core_api\n", char_probe + "end core_api\n"),
            valid_types.replace("end core_api\n", "  run_cmd pure ()\nend core_api\n"),
            valid_types.replace("\n", "\r\n"),
        ):
            with self.assertRaises(RuntimeError):
                cc.validate_types(bad_types)
        for bad_funs in (
            valid_funs.replace("end core_api\n", char_probe + "end core_api\n"),
            splice_funs,
            valid_funs.replace("end core_api\n", "  run_cmd pure ()\nend core_api\n"),
            valid_funs.replace("end core_api\n", "partial_fixpoint\nend core_api\n"),
            valid_funs.replace("\n", "\r\n"),
        ):
            with self.assertRaises(RuntimeError):
                cc.bind_core(valid_types, bad_funs, "dev")
        # Noncanonical #check in Signatures.lean is rejected.
        with self.assertRaises(RuntimeError):
            cc.check_signatures_inventory(cc.SIGNATURES + "#check CoreVerify.hasher_new_exact\n")
        # Nested attributes partition cleanly without dropping declarations.
        nested_funs = valid_funs.replace(
            "@[reducible]\n",
            "@[reducible, inline [nested]]\n",
            1,
        )
        chunks = cc._partition_funs_ordered(nested_funs, allow_host_var=False)
        names = [n for _, n, _ in chunks if n is not None]
        self.assertIn("block.Batch.Insts.Blake3_servil_coreBlockPrepared", names)

    def test_core_complete_nonzero_live_span_and_raw_reversibility(self):
        cc = import_module("core_complete_check")
        nz_struct = (
            "structure core.num.nonzero.ZeroablePrimitive (Self : Type) where\n"
            + cc._NONZERO_TYPES_OLD
        )
        base_types, base_funs = self._core_complete_sample_sources(cc)
        t_out, f_out = cc.bind_core(base_types, base_funs, "dev")
        self.assertIn("markerCopyInstInner", t_out)
        self.assertIn("markerCopyInstInner", f_out)
        # Comment-hidden duplicate fields with already-disambiguated live code must be rejected.
        comment_types = (
            "module\npublic import Aeneas\npublic import Api.TypesExternal\n"
            "namespace core_api\n/- " + nz_struct + " -/\n"
            "structure core.num.nonzero.ZeroablePrimitive (Self : Type) where\n"
            + cc._NONZERO_TYPES_NEW
            + "end core_api\n"
        )
        with self.assertRaises(RuntimeError):
            cc.bind_core(comment_types, base_funs, "dev")
        # Live NonZero.new guard rejects zero even if original guard appears in a comment.
        good_ext = "def core.num.nonzero.NonZero.new (x : T) := if iz.isZero x then ok none else ok (some x)\n"
        cc._verify_nonzero_new_guard(good_ext)
        bad_ext = (
            "def core.num.nonzero.NonZero.new (x : T) :=\n"
            "  /- if iz.isZero x then ok none else ok (some x) -/\n"
            "  ok (some x)\n"
        )
        with self.assertRaises(RuntimeError):
            cc._verify_nonzero_new_guard(bad_ext)

    def test_core_complete_profile_delta_strictness(self):
        cc = import_module("core_complete_check")
        types_src = (
            "module\npublic import Aeneas\npublic import Api.TypesExternal\n"
            "namespace core_api\nend core_api\n"
        )
        hdr = (
            "module\npublic import Aeneas\npublic import Api.Types\npublic import Api.FunsExternal\n"
            "namespace core_api\n"
        )
        dev_defs = []
        rel_defs = []
        for dn, rules in cc.EXPECTED_DELTA_RULES.items():
            dev_body = "\n".join(d for d, _ in rules)
            rel_body = "\n".join(r for _, r in rules if r is not None)
            dev_defs.append(f"def {dn} : Result Unit := do\n{dev_body}\n  ok ()\n")
            rel_defs.append(f"def {dn} : Result Unit := do\n{rel_body}\n  ok ()\n")
        # 4 unconditional `massert` statements shared by both profiles (11 dev, 4 release).
        shared_asserts = "def shared_guard : Result Unit := do\n" + "  massert True\n" * 4 + "  ok ()\n"
        dev_funs = hdr + shared_asserts + "".join(dev_defs) + "end core_api\n"
        rel_funs = hdr + shared_asserts + "".join(rel_defs) + "end core_api\n"
        res = cc.check_profile_delta_texts(types_src, types_src, dev_funs, rel_funs)
        self.assertEqual(res["release_wrapping_ops"], 34)
        self.assertEqual(res["dev_massert"], 11)
        self.assertEqual(res["release_massert"], 4)
        # Suffix appended to delta line must be rejected (complete-line match required).
        dev_suffix = dev_funs.replace("  i1 + i2\n", "  i1 + i2 >>= fun x => ok x\n", 1)
        rel_suffix = rel_funs.replace(
            "  ok (Std.U64.wrapping_add i1 i2)\n",
            "  ok (Std.U64.wrapping_add i1 i2) >>= fun x => ok x\n",
            1,
        )
        with self.assertRaises(RuntimeError):
            cc.check_profile_delta_texts(types_src, types_src, dev_suffix, rel_suffix)
        # Mutated OutputReader.fill block must be rejected.
        bad_fill = rel_funs.replace("self1.inner.flags ||| i4", "self1.inner.flags &&& i4", 1)
        self.assertNotEqual(bad_fill, rel_funs)
        with self.assertRaises(RuntimeError):
            cc.check_profile_delta_texts(types_src, types_src, dev_funs, bad_fill)
        # Extra multiline `massert\n  True` is counted and rejected as unexpected massert count.
        extra_dev = dev_funs.replace("  i1 + i2\n", "  massert\n    True\n  i1 + i2\n", 1)
        extra_rel = rel_funs.replace(
            "  ok (Std.U64.wrapping_add i1 i2)\n",
            "  massert\n    True\n  ok (Std.U64.wrapping_add i1 i2)\n",
            1,
        )
        with self.assertRaisesRegex(RuntimeError, r"dev=12, release=5"):
            cc.check_profile_delta_texts(types_src, types_src, extra_dev, extra_rel)
        # Identifier lookalike `my_wrapping_add` is NOT counted as a wrapping op.
        lookalike_dev = dev_funs.replace("  i1 + i2\n", "  let my_wrapping_add := i1\n  i1 + i2\n", 1)
        lookalike_rel = rel_funs.replace(
            "  ok (Std.U64.wrapping_add i1 i2)\n",
            "  let my_wrapping_add := i1\n  ok (Std.U64.wrapping_add i1 i2)\n",
            1,
        )
        res_look = cc.check_profile_delta_texts(types_src, types_src, lookalike_dev, lookalike_rel)
        self.assertEqual(res_look["release_wrapping_ops"], 34)

    def test_core_complete_controls_json_and_witness_hardening(self):
        import json as _json
        ctrl = import_module("core_complete_controls")
        ctrl.validate_case_inventory()
        xof_path = (ctrl.CORE_DIR / "XofAndHasher.lean").resolve()
        blk_path = (ctrl.CORE_DIR / "BlockAndBatch.lean").resolve()
        xof_file = str(xof_path)
        blk_file = str(blk_path)
        xof_lines = xof_path.read_text(encoding="utf-8").splitlines()
        blk_lines = blk_path.read_text(encoding="utf-8").splitlines()
        hasher_line = next(i for i, l in enumerate(xof_lines, 1) if l.startswith("theorem hasher_new_exact"))
        s16_line = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem prepared_slice16_as_batch_exact"))
        s32_line = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem prepared_slice32_as_batch_exact"))
        s64_line = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem prepared_slice64_as_batch_exact"))
        good_xof = _json.dumps({
            "severity": "error", "fileName": xof_file,
            "pos": {"line": hasher_line, "column": 2},
            "data": "Tactic `rfl` failed\nchunk_counter := 1#u64\nchunk_counter := 0#u64",
        }) + "\n"
        loc, _ = ctrl.verify_rejection("hasher_new_nonzero_counter", "XofAndHasher", 1, good_xof)
        self.assertIn(f"XofAndHasher.lean:{hasher_line}:2", loc)
        # Plain text, wrong file, non-canonical path with same stem, bad severity, split evidence,
        # and unrelated elaboration error alongside matched evidence must all be rejected.
        bad_plain = "XofAndHasher.lean:1:1: error: Type mismatch\n"
        bad_wrong_file = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": 1, "column": 1}, "data": "Tactic `rfl` failed\nchunk_counter := 1#u64\nchunk_counter := 0#u64",
        }) + "\n"
        bad_noncanon = _json.dumps({
            "severity": "error", "fileName": "/tmp/XofAndHasher.lean",
            "pos": {"line": 1, "column": 1}, "data": "Tactic `rfl` failed\nchunk_counter := 1#u64\nchunk_counter := 0#u64",
        }) + "\n"
        bad_sev = _json.dumps({
            "severity": "errror", "fileName": xof_file,
            "pos": {"line": 1, "column": 1}, "data": "anything",
        }) + "\n" + good_xof
        split_ev = (
            _json.dumps({"severity": "error", "fileName": xof_file, "pos": {"line": hasher_line, "column": 0}, "data": "Tactic `rfl` failed\nchunk_counter := 1#u64"}) + "\n"
            + _json.dumps({"severity": "error", "fileName": xof_file, "pos": {"line": hasher_line + 1, "column": 0}, "data": "Tactic `rfl` failed\nchunk_counter := 0#u64"}) + "\n"
        )
        unrelated_elab = (
            _json.dumps({
                "severity": "error", "fileName": xof_file, "pos": {"line": hasher_line, "column": 0},
                "data": "Type mismatch\n  true\nhas type\n  Bool\nbut is expected to have type\n  Nat",
            }) + "\n" + good_xof
        )
        for bad_diag in (bad_plain, bad_wrong_file, bad_noncanon, bad_sev, split_ev, unrelated_elab):
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("hasher_new_nonzero_counter", "XofAndHasher", 1, bad_diag)
        # Slice macro control requires ALL THREE separate records in their 3 concrete theorems (16, 32, 64 bytes).
        slice_recs = [
            _json.dumps({
                "severity": "error", "fileName": blk_file, "pos": {"line": lno, "column": 2},
                "data": f"Tactic `rfl` failed\nlet i ← {w}#usize + 1#usize\nmessage_len := {w}#usize, slot := i",
            })
            for w, lno in ((16, s16_line), (32, s32_line), (64, s64_line))
        ]
        ctrl.verify_rejection("prepared_slice_as_batch_wrong_slot", "BlockAndBatch", 1, "\n".join(slice_recs) + "\n")
        for drop_idx in range(3):
            partial = "\n".join(r for idx, r in enumerate(slice_recs) if idx != drop_idx) + "\n"
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("prepared_slice_as_batch_wrong_slot", "BlockAndBatch", 1, partial)
        # Witness axiom checker strictly enforces CoreCompleteWitness.refutes + standard axioms.
        self.assertEqual(
            ctrl._check_witness_axioms(
                "fixture",
                "'CoreCompleteWitness.refutes' depends on axioms: [propext, Classical.choice, Quot.sound]\n",
            ),
            ["Classical.choice", "Quot.sound", "propext"],
        )
        for bad_ax in (
            "'CoreCompleteWitness.refutes' depends on axioms: [sorryAx]\n",
            "'Other.thm' depends on axioms: [propext]\n",
            "",
        ):
            with self.assertRaises(RuntimeError):
                ctrl._check_witness_axioms("fixture", bad_ax)

    def test_core_complete_r2_grammar_guard_delta_and_diag_regressions(self):
        import json as _json
        cc = import_module("core_complete_check")
        ctrl = import_module("core_complete_controls")
        # R2-B1: zero-hash raw strings, mid-line commands, indented standalone partial_fixpoint.
        with self.assertRaises(RuntimeError):
            cc.mask_lean_code_strict('def probe : String := r"\\" #check Nat -- "\n')
        with self.assertRaises(RuntimeError):
            cc.mask_lean_code_strict('def probeWrap (x : Std.Usize) : Std.Usize := Std.Usize.«wrapping_add» x 0#usize\n')
        midline_cmd = (
            "module\npublic import Aeneas\npublic import Api.Types\npublic import Api.FunsExternal\n"
            "namespace core_api\ndef probeCmd : Nat :=\n  0 run_cmd pure ()\nend core_api\n"
        )
        with self.assertRaises(RuntimeError):
            cc._validate_funs_lexical_structure(midline_cmd, cc.mask_lean_code_strict(midline_cmd), allow_host_var=False)
        indented_pf = (
            "module\npublic import Aeneas\npublic import Api.Types\npublic import Api.FunsExternal\n"
            "namespace core_api\n  partial_fixpoint\nend core_api\n"
        )
        with self.assertRaises(RuntimeError):
            cc._validate_funs_lexical_structure(indented_pf, cc.mask_lean_code_strict(indented_pf), allow_host_var=False)
        # R2-B2: neighboring decoy separated by one newline cannot satisfy NonZero.new guard.
        decoy_ext = (
            "def core.num.nonzero.NonZero.new (x : U64) : Result (Option U64) :=\n"
            "  if iz.isZero x then ok (some x) else ok (some x)\n"
            "def core.num.nonzero.NonZero.decoy (x : U64) : Result (Option U64) :=\n"
            "  if iz.isZero x then ok none else ok (some x)\n"
        )
        with self.assertRaises(RuntimeError):
            cc._verify_nonzero_new_guard(decoy_ext)
        # R2-B3: string-only live lines are preserved (not discarded as blank) and `massert'` is not counted.
        masked_str = cc.mask_lean_code_strict('def probeString : String :=\n  "dev"\n')
        self.assertTrue(masked_str.splitlines()[1].strip())
        self.assertEqual(cc._count_ops_tokens(["let massert' := True"]), (0, 0))
        self.assertEqual(cc._count_ops_tokens(["massert b1"]), (0, 1))
        # N1: same-line second #check and placeholder-only signature type must be rejected.
        sig_text = (cc.CORE_DIR / "Signatures.lean").read_text(encoding="utf-8")
        cc.check_signatures_inventory(sig_text)
        bad_placeholder = sig_text.replace(
            "#check (@CoreVerify.nonzero_u64_new_spec :\n"
            "    core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner 0#u64 = ok none ∧\n"
            "    ∀ x : U64, x ≠ 0#u64 →\n"
            "      core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner x = ok (some x))",
            "#check (@CoreVerify.nonzero_u64_new_spec : _)",
            1,
        )
        self.assertNotEqual(bad_placeholder, sig_text)
        with self.assertRaises(RuntimeError):
            cc.check_signatures_inventory(bad_placeholder)
        bad_sameline = sig_text.replace(
            "      core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner x = ok (some x))",
            "      core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner x = ok (some x)) #check Nat",
            1,
        )
        with self.assertRaises(RuntimeError):
            cc.check_signatures_inventory(bad_sameline)
        # R2-B5: reject bool pos, out-of-range pos, missingDir/.. path, failed to synthesize,
        # orphan rfl mismatch in a different declaration, and standalone companion rfl.
        blk_path = (ctrl.CORE_DIR / "BlockAndBatch.lean").resolve()
        blk_file = str(blk_path)
        blk_lines = blk_path.read_text(encoding="utf-8").splitlines()
        len_line = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem blocks_len_exact"))
        other_line = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem prepared_batch_as_batch_exact"))
        good_defeq = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": len_line, "column": 0},
            "endPos": {"line": len_line + 1, "column": len(blk_lines[len_line])},
            "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
        })
        same_span_rfl = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": len_line + 1, "column": 4},
            "endPos": {"line": len_line + 1, "column": len(blk_lines[len_line])},
            "data": "Type mismatch\n  rfl\nhas type\n  ?m.1 = ?m.1\nbut is expected to have type\n  x = y",
        })
        ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, good_defeq + "\n" + same_span_rfl + "\n")
        orphan_rfl = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": other_line, "column": 4},
            "data": "Type mismatch\n  rfl\nhas type\n  ?m.2 = ?m.2\nbut is expected to have type\n  Nat",
        })
        synth_err = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": other_line, "column": 4},
            "data": "failed to synthesize\n  Inhabited Empty",
        })
        bool_pos = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": True, "column": 0},
            "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
        })
        oob_pos = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": len(blk_lines) + 50, "column": 0},
            "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
        })
        traversal_path = _json.dumps({
            "severity": "error", "fileName": str(blk_path.parent / "missingDir" / ".." / "BlockAndBatch.lean"),
            "pos": {"line": len_line, "column": 0},
            "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
        })
        companion_only = _json.dumps({
            "severity": "error", "fileName": blk_file,
            "pos": {"line": len_line, "column": 4},
            "data": "Type mismatch\n  rfl\nhas type\n  ?m.1 = ?m.1\nblock.Blocks.impl.len b\nok b.len",
        })
        for bad_out in (
            good_defeq + "\n" + orphan_rfl + "\n",
            good_defeq + "\n" + synth_err + "\n",
            bool_pos + "\n",
            oob_pos + "\n",
            traversal_path + "\n",
            companion_only + "\n",
        ):
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, bad_out)

    def test_core_complete_r3_token_delta_sig_and_diag_regressions(self):
        import json as _json
        cc = import_module("core_complete_check")
        ctrl = import_module("core_complete_controls")
        cw = import_module("core_complete_witnesses")
        # R3-B1: numeral- and projection-adjacent declaration/command tokens (`0def`, `0run_cmd`, `hd.1def`).
        funs_hdr = (
            "module\npublic import Aeneas\npublic import Api.Types\npublic import Api.FunsExternal\n"
            "namespace core_api\n"
        )
        for bad_funs in (
            funs_hdr + "def incremental.Hasher.new : Nat :=\n  0def sibling : Nat := 1\nend core_api\n",
            funs_hdr + "def probe : Nat :=\n  0run_cmd pure ()\nend core_api\n",
            funs_hdr + "def probe (hd : Nat × Nat) : Nat :=\n  hd.1def sibling : Nat := 1\nend core_api\n",
            funs_hdr + "def probe : Nat :=\n  0#eval 1\nend core_api\n",
        ):
            with self.assertRaises(RuntimeError):
                cc._partition_funs_ordered(bad_funs, allow_host_var=False)
        # R3-B3(A): identical retained raw lines with differing block-comment state must be rejected.
        types_src = (
            "module\npublic import Aeneas\npublic import Api.TypesExternal\n"
            "namespace core_api\nstructure Dummy where\n  x : Usize\nend core_api\n"
        )
        base_dev = (
            funs_hdr + "variable [CoreHost]\n"
            "def each.Item.ZERO_PADDED.default (Self : Type _) : Bool :=\n"
            "  false -- -/ true\n"
        )
        base_rel = (
            funs_hdr + "variable [CoreHost]\n"
            "def each.Item.ZERO_PADDED.default (Self : Type _) : Bool :=\n"
            "  /-\n"
            "  false -- -/ true\n"
        )
        for dname, rules in cc.EXPECTED_DELTA_RULES.items():
            d_body = "\n".join(db for db, _ in rules)
            r_body = "\n".join(rb for _, rb in rules if rb is not None)
            base_dev += f"def {dname} : Nat :=\n{d_body}\n"
            base_rel += f"def {dname} : Nat :=\n{r_body}\n"
        base_dev += "def extra_masserts : Nat :=\n" + ("  massert b\n" * 4) + "end core_api\n"
        base_rel += "def extra_masserts : Nat :=\n" + ("  massert b\n" * 4) + "end core_api\n"
        with self.assertRaisesRegex(RuntimeError, r"unexpected dev/release delta def: each\.Item\.ZERO_PADDED\.default"):
            cc.check_profile_delta_texts(types_src, types_src, base_dev, base_rel)
        # R3-B3(B): Unicode `massert₁` is not counted as `massert`, and unqualified `Usize.wrapping_add` IS counted.
        self.assertEqual(cc._count_ops_tokens(["let massert₁ := (used <= i)"]), (0, 0))
        self.assertEqual(cc._count_ops_tokens(["def f (x : Usize) : Usize := Usize.wrapping_add x 1#usize"]), (1, 0))
        # N1: parenthesized placeholders, depth-0 wildcard, glued `#check`, and same-line `#print` rejected.
        sig_text = (cc.CORE_DIR / "Signatures.lean").read_text(encoding="utf-8")
        target_sig = (
            "#check (@CoreVerify.nonzero_u64_new_spec :\n"
            "    core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner 0#u64 = ok none ∧\n"
            "    ∀ x : U64, x ≠ 0#u64 →\n"
            "      core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner x = ok (some x))"
        )
        for bad_sig in (
            sig_text.replace(target_sig, "#check (@CoreVerify.nonzero_u64_new_spec : (_))", 1),
            sig_text.replace(target_sig, "#check (@CoreVerify.nonzero_u64_new_spec : (( _ )))", 1),
            sig_text.replace(target_sig, "#check (@CoreVerify.nonzero_u64_new_spec : ∀ _ : CoreHost, _)", 1),
            "open Nat (succ)#check Nat\n" + sig_text,
            "open Nat #print Nat\n" + sig_text,
        ):
            with self.assertRaises(RuntimeError):
                cc.check_signatures_inventory(bad_sig)
        # R3-B5: `abbrev`/`example` contamination, out-of-range column, reversed range, line-1 outside decl,
        # orphan `rfl` outside `[pos, endPos]`, and evidence attributed to unrelated declarations rejected.
        blk_src = (ctrl.CORE_DIR / "BlockAndBatch.lean").read_text(encoding="utf-8")
        tree_path = (ctrl.CORE_DIR / "TreeAndEach.lean").resolve()
        tree_lines = tree_path.read_text(encoding="utf-8").splitlines()
        comp_line = next(i for i, l in enumerate(tree_lines, 1) if l.startswith("theorem compressor_new_exact"))
        slices_line = next(i for i, l in enumerate(tree_lines, 1) if l.startswith("theorem tree_hasher_hash_slices_exact"))
        xof_path = (ctrl.CORE_DIR / "XofAndHasher.lean").resolve()
        xof_lines = xof_path.read_text(encoding="utf-8").splitlines()
        uscalar_line = next(i for i, l in enumerate(xof_lines, 1) if l.startswith("theorem uscalar_add_ok"))
        with tempfile.TemporaryDirectory() as tmp:
            contam = Path(tmp) / "BlockAndBatch.lean"
            lines = blk_src.splitlines()
            len_idx = next(i for i, l in enumerate(lines) if l.startswith("theorem blocks_len_exact"))
            end_idx = next(i for i in range(len_idx + 1, len(lines)) if lines[i].startswith("theorem "))
            contam_lines = lines[:end_idx] + ["abbrev extraneous : Nat := (rfl)", "example : False := by trivial"] + lines[end_idx:]
            contam.write_text("\n".join(contam_lines) + "\n", encoding="utf-8")
            cfile = str(contam.resolve())
            c_defeq = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": len_idx + 1, "column": 0},
                "endPos": {"line": end_idx, "column": len(contam_lines[end_idx - 1])},
                "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            c_abbrev_rfl = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": end_idx + 1, "column": 27},
                "data": "Type mismatch\n  rfl\nhas type\n  ?m.2 = ?m.2\nbut is expected to have type\n  Nat",
            })
            c_example_err = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": end_idx + 2, "column": 22},
                "data": "Tactic `assumption` failed",
            })
            for bad_c in (c_defeq + "\n" + c_abbrev_rfl + "\n", c_defeq + "\n" + c_example_err + "\n"):
                with self.assertRaises(RuntimeError):
                    ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, bad_c, expected_file=contam)
            # Out-of-range column, reversed same-line range, and line-1 outside declaration rejected.
            for bad_pos in (
                {"pos": {"line": len_idx + 1, "column": 999999}},
                {"pos": {"line": len_idx + 1, "column": 5}, "endPos": {"line": len_idx + 1, "column": 0}},
                {"pos": {"line": 1, "column": 0}},
            ):
                rec = {
                    "severity": "error", "fileName": cfile,
                    "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
                    **bad_pos,
                }
                with self.assertRaises(RuntimeError):
                    ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, _json.dumps(rec) + "\n", expected_file=contam)
        # Unrelated declaration evidence for hash_slices and hasher_new rejected.
        bad_slices_wrong_decl = _json.dumps({
            "severity": "error", "fileName": str(tree_path),
            "pos": {"line": comp_line, "column": 0},
            "data": "Type mismatch\n  rfl\nhas type\n  ?m.1 = ?m.1\n{ «end» := 0#usize }\n{ «end» := UScalar.ofNatCore (concatSlices ↑slices).length",
        }) + "\n"
        bad_slices_rfl_in_decl = _json.dumps({
            "severity": "error", "fileName": str(tree_path),
            "pos": {"line": slices_line, "column": 0},
            "data": "Type mismatch\n  rfl\nhas type\n  ?m.1 = ?m.1\n{ «end» := 0#usize }\n{ «end» := UScalar.ofNatCore (concatSlices ↑slices).length",
        }) + "\n"
        bad_hasher_wrong_decl = _json.dumps({
            "severity": "error", "fileName": str(xof_path),
            "pos": {"line": uscalar_line, "column": 0},
            "data": "Tactic `rfl` failed\nchunk_counter := 1#u64\nchunk_counter := 0#u64",
        }) + "\n"
        with self.assertRaises(RuntimeError):
            ctrl.verify_rejection("tree_hasher_hash_slices_drop_tail", "TreeAndEach", 1, bad_slices_wrong_decl)
        with self.assertRaises(RuntimeError):
            ctrl.verify_rejection("tree_hasher_hash_slices_drop_tail", "TreeAndEach", 1, bad_slices_rfl_in_decl)
        with self.assertRaises(RuntimeError):
            ctrl.verify_rejection("hasher_new_nonzero_counter", "XofAndHasher", 1, bad_hasher_wrong_decl)
        # Witness-host compatibility proof renders cleanly and axiom checker enforces all 6 theorems.
        compat_lean = cw.render_witness_host_compat_proof()
        compat_thms = ("xofCompat", "sliceCompat", "bareCompat", "thresholdCompat", "resetCompat", "windowCompat")
        for thm in compat_thms:
            self.assertIn(f"theorem {thm}", compat_lean)
            self.assertIn(f"#print axioms CoreCompleteWitness.{thm}", compat_lean)
        ctrl._check_compat_axioms(
            "\n".join(
                f"'CoreCompleteWitness.{t}' depends on axioms: [propext, Classical.choice, Quot.sound]"
                for t in compat_thms
            )
            + "\n"
        )

    def test_core_complete_r4_interp_unicode_sig_and_diag_regressions(self):
        import json as _json
        cc = import_module("core_complete_check")
        ctrl = import_module("core_complete_controls")
        funs_hdr = (
            "module\npublic import Aeneas\npublic import Api.Types\npublic import Api.FunsExternal\n"
            "namespace core_api\n"
        )
        # B2: whitespace/comment-separated interpolation rejected before string masking.
        for bad_interp in (
            'def p : String := s! "{0 /- \\" -/}"\n',
            'def p : String := s! /- c -/ "{1}"\n',
            'def p : String := m! "{1}"\n',
        ):
            with self.assertRaises(RuntimeError):
                cc.mask_lean_code_strict(bad_interp)
        # B3a: French-quoted identifier immediately followed by command (`«end»run_cmd`).
        with self.assertRaises(RuntimeError):
            cc._partition_funs_ordered(
                funs_hdr + "def p («end» : Nat) := «end»run_cmd pure ()\nend core_api\n",
                allow_host_var=False,
            )
        # B3b: Unicode-suffixed structure target (`ZeroablePrimitive₁`) rejected in validate_types & partitioner.
        bad_types = (
            "module\npublic import Aeneas\npublic import Api.TypesExternal\n"
            "namespace core_api\nstructure core.num.nonzero.ZeroablePrimitive₁ where\n  x : Usize\nend core_api\n"
        )
        with self.assertRaises(RuntimeError):
            cc.validate_types(bad_types)
        chunks_u = cc._partition_types_structures(bad_types)
        self.assertTrue(any(k == "structure" and n == "core.num.nonzero.ZeroablePrimitive₁" for k, n, _ in chunks_u))
        self.assertFalse(any(k == "structure" and n == "core.num.nonzero.ZeroablePrimitive" for k, n, _ in chunks_u))
        # B4: Lean 4.36 Letterlike Symbols (`massert℀`) treated as identifier continuation & rejected in live code.
        self.assertEqual(cc._count_ops_tokens(["let massert℀ := (used <= i)"]), (0, 0))
        with self.assertRaises(RuntimeError):
            cc._partition_funs_ordered(
                funs_hdr + "def p (used i : Usize) : Result Unit := do\n  let massert℀ := (used <= i)\n  ok ()\nend core_api\n",
                allow_host_var=False,
            )
        # B5: Disguised inference-only signature annotations rejected.
        sig_text = (cc.CORE_DIR / "Signatures.lean").read_text(encoding="utf-8")
        target_sig = (
            "#check (@CoreVerify.nonzero_u64_new_spec :\n"
            "    core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner 0#u64 = ok none ∧\n"
            "    ∀ x : U64, x ≠ 0#u64 →\n"
            "      core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner x = ok (some x))"
        )
        for bad_sig in (
            sig_text.replace(target_sig, "#check (@CoreVerify.nonzero_u64_new_spec : (fun t => t) (_))", 1),
            sig_text.replace(target_sig, "#check (@CoreVerify.nonzero_u64_new_spec : let ignored := 0; (_))", 1),
            sig_text.replace(target_sig, "#check (@CoreVerify.nonzero_u64_new_spec : ∀ x : Nat, x = x → (by exact _))", 1),
            sig_text.replace(target_sig, "#check (@CoreVerify.nonzero_u64_new_spec : ∀ x : Nat, x = ?_)", 1),
        ):
            with self.assertRaises(RuntimeError):
                cc.check_signatures_inventory(bad_sig)
        # B6/B7/B8: Indented example, Unicode-suffixed theorem, secondary `simp` error outside decl,
        # and companion `rfl` endPos extending past primary `endPos` are ALL rejected.
        blk_src = (ctrl.CORE_DIR / "BlockAndBatch.lean").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            contam = Path(tmp) / "BlockAndBatch.lean"
            lines = blk_src.splitlines()
            len_idx = next(i for i, l in enumerate(lines) if l.startswith("theorem blocks_len_exact"))
            end_idx = next(i for i in range(len_idx + 1, len(lines)) if lines[i].startswith("theorem "))
            contam_lines = (
                lines[:end_idx]
                + [
                    "  example : False := by trivial",
                    "theorem blocks_len_exact₁ : False := by trivial",
                    "example : False := by simp",
                ]
                + lines[end_idx:]
            )
            contam.write_text("\n".join(contam_lines) + "\n", encoding="utf-8")
            cfile = str(contam.resolve())
            c_defeq = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": len_idx + 1, "column": 0},
                "endPos": {"line": end_idx, "column": len(contam_lines[end_idx - 1])},
                "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            c_indented_ex = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": end_idx + 1, "column": 24},
                "data": "Tactic `assumption` failed",
            })
            c_unicode_thm = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": end_idx + 2, "column": 40},
                "data": "Tactic `assumption` failed",
            })
            c_secondary_simp = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": end_idx + 3, "column": 22},
                "data": "`simp` made no progress",
            })
            c_overflow_companion = _json.dumps({
                "severity": "error", "fileName": cfile,
                "pos": {"line": end_idx, "column": 0},
                "endPos": {"line": end_idx + 1, "column": 0},
                "data": "Type mismatch\n  rfl\nhas type\n  ?m.1 = ?m.1\nbut is expected to have type\n  x = y",
            })
            for bad_c in (
                c_defeq + "\n" + c_indented_ex + "\n",
                c_defeq + "\n" + c_unicode_thm + "\n",
                c_defeq + "\n" + c_secondary_simp + "\n",
                c_defeq + "\n" + c_overflow_companion + "\n",
            ):
                with self.assertRaises(RuntimeError):
                    ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, bad_c, expected_file=contam)
        # B9: Unrelated `not_hbuf_tier` Type mismatch inside `tree_hasher_hash_slices_exact` is rejected.
        tree_path = (ctrl.CORE_DIR / "TreeAndEach.lean").resolve()
        tree_lines = tree_path.read_text(encoding="utf-8").splitlines()
        slices_line = next(i for i, l in enumerate(tree_lines, 1) if l.startswith("theorem tree_hasher_hash_slices_exact"))
        genuine_slices_err = _json.dumps({
            "severity": "error", "fileName": str(tree_path),
            "pos": {"line": slices_line + 10, "column": 0},
            "data": (
                "Type mismatch\n  hbuf_tier 64#usize (by decide) hle64'\n"
                "has type\n  { «end» := UScalar.ofNatCore (concatSlices ↑slices).length }\n"
                "but is expected to have type\n  { «end» := 0#usize }"
            ),
        })
        unrelated_not_hbuf = _json.dumps({
            "severity": "error", "fileName": str(tree_path),
            "pos": {"line": slices_line + 5, "column": 0},
            "data": "Type mismatch\n  not_hbuf_tier\nhas type\n  ℕ\nbut is expected to have type\n  Bool",
        })
        ctrl.verify_rejection("tree_hasher_hash_slices_drop_tail", "TreeAndEach", 1, genuine_slices_err + "\n")
        with self.assertRaises(RuntimeError):
            ctrl.verify_rejection("tree_hasher_hash_slices_drop_tail", "TreeAndEach", 1, unrelated_not_hbuf + "\n" + genuine_slices_err + "\n")

    def test_core_complete_r5_standalone_sig_and_col_span_regressions(self):
        import json as _json
        cc = import_module("core_complete_check")
        ctrl = import_module("core_complete_controls")
        # B1: `id ..` ellipsis and locally shadowed `parentPlaceNat_lt _` rejected; standalone renderer works.
        sig_text = (cc.CORE_DIR / "Signatures.lean").read_text(encoding="utf-8")
        sa_text = cc.render_standalone_signatures(sig_text)
        self.assertIn("set_option autoImplicit false", sa_text)
        self.assertIn("def _sig_blocks_len_exact : Prop :=", sa_text)
        self.assertIn("theorem _sig_match_blocks_len_exact : _sig_blocks_len_exact :=", sa_text)
        blocks_sig = (
            "#check (@CoreVerify.blocks_len_exact : ∀ (b : block.Blocks),\n"
            "    block.Blocks.impl.len b = ok b.len)"
        )
        self.assertIn(blocks_sig, sig_text)
        for bad_sig in (
            sig_text.replace(blocks_sig, "#check (@CoreVerify.blocks_len_exact : ∀ b, let ignored := 0 = 0; id ..)", 1),
            sig_text.replace(
                blocks_sig,
                "#check (@CoreVerify.blocks_len_exact : ∀ (b : block.Blocks),\n"
                "    let h := b = b\n"
                "    let parentPlaceNat_lt := fun t : Prop => t\n"
                "    parentPlaceNat_lt _)",
                1,
            ),
        ):
            with self.assertRaises(RuntimeError):
                cc.check_signatures_inventory(bad_sig)
        # B2(a/b/c) & N2: same-line unrelated `example`, trailing-comment command before doc comment,
        # indented `@[simp] theorem blocks_len_exact₁`, and same-declaration 1-column companion overflow.
        blk_src = (ctrl.CORE_DIR / "BlockAndBatch.lean").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            lines = blk_src.splitlines()
            len_idx = next(i for i, l in enumerate(lines) if l.startswith("theorem blocks_len_exact"))
            rfl_idx = next(i for i in range(len_idx, len_idx + 5) if ":= rfl" in lines[i])
            doc_idx = len_idx - 1
            # B2(a): Same-line `example` appended after `:= rfl` rejected (both alongside and in isolation).
            same_line_lines = list(lines)
            appended = " example (b : block.Blocks) : block.Blocks.impl.len b = ok b.len := by rfl"
            orig_len = len(same_line_lines[rfl_idx])
            same_line_lines[rfl_idx] = same_line_lines[rfl_idx] + appended
            p_a = Path(tmp) / "BlockAndBatch.lean"
            p_a.write_text("\n".join(same_line_lines) + "\n", encoding="utf-8")
            fa = str(p_a.resolve())
            primary_a = _json.dumps({
                "severity": "error", "fileName": fa,
                "pos": {"line": doc_idx + 1, "column": 0},
                "endPos": {"line": rfl_idx + 1, "column": orig_len},
                "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            same_line_ex = _json.dumps({
                "severity": "error", "fileName": fa,
                "pos": {"line": rfl_idx + 1, "column": orig_len + len(appended) - 3},
                "endPos": {"line": rfl_idx + 1, "column": orig_len + len(appended)},
                "data": "Tactic `rfl` failed: The left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, primary_a + "\n" + same_line_ex + "\n", expected_file=p_a)
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, same_line_ex + "\n", expected_file=p_a)
            # N2: Same-declaration 1-column companion overflow rejected even when both endpoints stay inside `blocks_len_exact`.
            prim_short = _json.dumps({
                "severity": "error", "fileName": fa,
                "pos": {"line": doc_idx + 1, "column": 0},
                "endPos": {"line": rfl_idx + 1, "column": orig_len - 1},
                "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            comp_1col_over = _json.dumps({
                "severity": "error", "fileName": fa,
                "pos": {"line": rfl_idx + 1, "column": orig_len - 3},
                "endPos": {"line": rfl_idx + 1, "column": orig_len},
                "data": "Type mismatch\n  rfl\nhas type\n  ?m.1 = ?m.1\nbut is expected to have type\n  x = y",
            })
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, prim_short + "\n" + comp_1col_over + "\n", expected_file=p_a)
            # B2(b) & B2(c): Trailing-comment `example` above doc comment & indented `@[simp] theorem blocks_len_exact₁`.
            bc_lines = (
                lines[:doc_idx]
                + ["  example : False := by simp /- note -/"]
                + lines[doc_idx:rfl_idx + 1]
                + ["  @[simp] theorem blocks_len_exact₁ : (9876 : Nat) = 9877 := by assumption"]
                + lines[rfl_idx + 1:]
            )
            p_bc = Path(tmp) / "BlockAndBatchBC.lean"
            p_bc.write_text("\n".join(bc_lines) + "\n", encoding="utf-8")
            fbc = str(p_bc.resolve())
            primary_bc = _json.dumps({
                "severity": "error", "fileName": fbc,
                "pos": {"line": doc_idx + 2, "column": 0},
                "endPos": {"line": rfl_idx + 2, "column": len(lines[rfl_idx])},
                "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            sec_above = _json.dumps({
                "severity": "error", "fileName": fbc,
                "pos": {"line": doc_idx + 1, "column": 24},
                "endPos": {"line": doc_idx + 1, "column": 28},
                "data": "`simp` made no progress",
            })
            attr_below = _json.dumps({
                "severity": "error", "fileName": fbc,
                "pos": {"line": rfl_idx + 3, "column": 64},
                "endPos": {"line": rfl_idx + 3, "column": 74},
                "data": "Tactic `assumption` failed",
            })
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, primary_bc + "\n" + sec_above + "\n", expected_file=p_bc)
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, primary_bc + "\n" + attr_below + "\n", expected_file=p_bc)

    def test_core_complete_r6_selfref_sig_impl_def_and_namespace_regressions(self):
        import json as _json
        cc = import_module("core_complete_check")
        ctrl = import_module("core_complete_controls")
        # 1. Self-referential signatures referencing `CoreVerify`, `@`, or any claim name rejected.
        sig_text = (cc.CORE_DIR / "Signatures.lean").read_text(encoding="utf-8")
        blocks_sig = (
            "#check (@CoreVerify.blocks_len_exact : ∀ (b : block.Blocks),\n"
            "    block.Blocks.impl.len b = ok b.len)"
        )
        for bad_sig in (
            sig_text.replace(blocks_sig, "#check (@CoreVerify.blocks_len_exact : ∀ (_ : 0 = 0), (fun {α : Prop} (_ : α) => α) CoreVerify.blocks_len_exact)", 1),
            sig_text.replace(blocks_sig, "#check (@CoreVerify.blocks_len_exact : ∀ (_ : 0 = 0), (fun {α : Prop} (_ : α) => α) blocks_len_exact)", 1),
            sig_text.replace(blocks_sig, "#check (@CoreVerify.blocks_len_exact : ∀ (_ : 0 = 0), (fun {α : Prop} (_ : α) => α) (@blocks_len_exact))", 1),
            sig_text.replace(blocks_sig, "#check (@CoreVerify.blocks_len_exact : ∀ (_ : 0 = 0), _sig_blocks_len_exact)", 1),
        ):
            with self.assertRaises(RuntimeError):
                cc.check_signatures_inventory(bad_sig)
        # 2. Same-line `impl_def` and 3. namespace-collision / qualified / duplicate declaration spans rejected.
        blk_src = (ctrl.CORE_DIR / "BlockAndBatch.lean").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            lines = blk_src.splitlines()
            len_idx = next(i for i, l in enumerate(lines) if l.startswith("theorem blocks_len_exact"))
            rfl_idx = next(i for i in range(len_idx, len_idx + 5) if ":= rfl" in lines[i])
            doc_idx = len_idx - 1
            # Same-line `impl_def` after `:= rfl`.
            impl_lines = list(lines)
            orig_len = len(impl_lines[rfl_idx])
            extra_impl = " impl_def evil : Nat := by rfl"
            impl_lines[rfl_idx] = impl_lines[rfl_idx] + extra_impl
            p_impl = Path(tmp) / "BlockAndBatchImpl.lean"
            p_impl.write_text("\n".join(impl_lines) + "\n", encoding="utf-8")
            fi = str(p_impl.resolve())
            prim_i = _json.dumps({
                "severity": "error", "fileName": fi,
                "pos": {"line": doc_idx + 1, "column": 0},
                "endPos": {"line": rfl_idx + 1, "column": orig_len},
                "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            err_impl = _json.dumps({
                "severity": "error", "fileName": fi,
                "pos": {"line": rfl_idx + 1, "column": orig_len + len(extra_impl) - 3},
                "endPos": {"line": rfl_idx + 1, "column": orig_len + len(extra_impl)},
                "data": "Tactic `rfl` failed",
            })
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, prim_i + "\n" + err_impl + "\n", expected_file=p_impl)
            # Namespace collision: `namespace Foo; theorem blocks_len_exact : False := by trivial; end Foo`.
            ns_lines = (
                lines[:rfl_idx + 1]
                + [
                    "namespace Foo",
                    "theorem blocks_len_exact : False := by trivial",
                    "end Foo",
                    "theorem Bar.blocks_len_exact : False := by trivial",
                ]
                + lines[rfl_idx + 1:]
            )
            p_ns = Path(tmp) / "BlockAndBatchNS.lean"
            p_ns.write_text("\n".join(ns_lines) + "\n", encoding="utf-8")
            fns = str(p_ns.resolve())
            prim_ns = _json.dumps({
                "severity": "error", "fileName": fns,
                "pos": {"line": doc_idx + 1, "column": 0},
                "endPos": {"line": rfl_idx + 1, "column": len(lines[rfl_idx])},
                "data": "Not a definitional equality: the left-hand side\nblock.Blocks.impl.len b\nok b.len",
            })
            err_ns = _json.dumps({
                "severity": "error", "fileName": fns,
                "pos": {"line": rfl_idx + 3, "column": 39},
                "endPos": {"line": rfl_idx + 3, "column": 46},
                "data": "Tactic `assumption` failed",
            })
            err_qual = _json.dumps({
                "severity": "error", "fileName": fns,
                "pos": {"line": rfl_idx + 5, "column": 43},
                "endPos": {"line": rfl_idx + 5, "column": 50},
                "data": "Tactic `assumption` failed",
            })
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, prim_ns + "\n" + err_ns + "\n", expected_file=p_ns)
            with self.assertRaises(RuntimeError):
                ctrl.verify_rejection("blocks_len_plus_one", "BlockAndBatch", 1, prim_ns + "\n" + err_qual + "\n", expected_file=p_ns)
            # Duplicate unqualified `theorem blocks_len_exact` inside `namespace CoreVerify` fails closed.
            dup_lines = lines[:rfl_idx + 1] + ["theorem blocks_len_exact : False := by trivial"] + lines[rfl_idx + 1:]
            p_dup = Path(tmp) / "BlockAndBatchDup.lean"
            p_dup.write_text("\n".join(dup_lines) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, r"duplicate CoreVerify declaration"):
                ctrl._declaration_spans(p_dup)
        # 4. Round-7 probes: projected self-ref (`nonzero_u64_new_spec.2`), `recall` after `:= rfl`,
        # `namespace Foo / mutual ... end`, and `section namespace Foo`.
        nz_sig = (
            "#check (@CoreVerify.nonzero_u64_new_spec :\n"
            "    core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner 0#u64 = ok none ∧\n"
            "    ∀ x : U64, x ≠ 0#u64 →\n"
            "      core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner x = ok (some x))"
        )
        proj_sig = sig_text.replace(
            nz_sig,
            "#check (@CoreVerify.nonzero_u64_new_spec :\n"
            "    core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner 0#u64 = ok none ∧\n"
            "    (fun {p : Prop} (h : p) => p) nonzero_u64_new_spec.2)",
            1,
        )
        self.assertNotEqual(proj_sig, sig_text)
        with self.assertRaises(RuntimeError):
            cc.check_signatures_inventory(proj_sig)
        with tempfile.TemporaryDirectory() as tmp:
            base = "namespace CoreVerify\n"
            thm = "theorem blocks_len_exact (b : block.Blocks) :\n    block.Blocks.impl.len b = ok b.len := rfl"
            # Forbidden metaprogramming/scope commands (`recall`, `mutual`, `macro`, `with_weak_namespace`) fail closed.
            for stem, body in (
                ("Recall", base + "theorem aux : True := True.intro\n" + thm + " recall aux : True := by\n  rfl\nend CoreVerify\n"),
                ("MutualNested", base + "namespace Foo\nmutual\ndef idN (a : Nat) : Nat := a\nend\n" + thm + "\nend Foo\nend CoreVerify\n"),
                ("MacroCmd", base + 'macro "extra_check" t:term : command => `(example : (0 : Nat) = 1 := $t)\n' + thm + "\nend CoreVerify\n"),
                ("WeakNs", base + "with_weak_namespace Foo\n" + thm + "\nend CoreVerify\n"),
            ):
                p = Path(tmp) / f"{stem}.lean"
                p.write_text(body, encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, r"forbidden metaprogramming/scope command"):
                    ctrl._declaration_spans(p)
            # Unknown command after `:= rfl` (even after `let _h : True := by trivial`) and `section namespace Foo`.
            for stem, body in (
                ("UnknownAfterRfl", base + thm + " custom_cmd : True := by\n  rfl\nend CoreVerify\n"),
                ("LetBeforeRfl", base + "theorem blocks_len_exact (b : block.Blocks) :\n    let _h : True := by trivial\n    block.Blocks.impl.len b = ok b.len := rfl custom_cmd : True := by\n  rfl\nend CoreVerify\n"),
                ("SectionNs", base + "section namespace Foo\n" + thm + "\nend Foo\nend\nend CoreVerify\n"),
            ):
                p = Path(tmp) / f"{stem}.lean"
                p.write_text(body, encoding="utf-8")
                _, spans = ctrl._declaration_spans(p)
                if stem == "SectionNs":
                    self.assertFalse(any(d == "blocks_len_exact" for d, _, _ in spans), f"{stem}: {spans}")
                else:
                    rfl_after_ln = len(body.splitlines()) - 1
                    self.assertIsNone(ctrl._decl_for_pos((rfl_after_ln, 2), spans), f"{stem}: {spans}")
        # Verify `(by have ... := rfl; ...)` inside `output_reader_position_exact` does NOT prematurely end its span.
        _, xof_spans = ctrl._declaration_spans(ctrl.CORE_DIR / "XofAndHasher.lean")
        self.assertEqual(ctrl._decl_for_pos((192, 76), xof_spans), "output_reader_position_exact")
        # Unicode, ASCII, indented, and qualified theorem aliases added in proof modules are all rejected in `Signatures.lean`.
        with tempfile.TemporaryDirectory() as tmp:
            orig_dir = cc.CORE_DIR
            try:
                tdir = Path(tmp)
                for m in cc.MODULES:
                    (tdir / f"{m}.lean").write_text((orig_dir / f"{m}.lean").read_text(encoding="utf-8"), encoding="utf-8")
                tree_p = tdir / "TreeAndEach.lean"
                tree_p.write_text(
                    tree_p.read_text(encoding="utf-8").replace(
                        "end CoreVerify",
                        "theorem nzMirror : True := True.intro\n"
                        "theorem nzMirror₁ : True := True.intro\n"
                        "  theorem nzIndented : True := True.intro\n"
                        "theorem Alt.nzQualified : True := True.intro\n"
                        "end CoreVerify",
                        1,
                    ),
                    encoding="utf-8",
                )
                cc.CORE_DIR = tdir
                decls = cc._collect_proof_module_decls()
                for expected_d in ("nzMirror", "nzMirror₁", "nzIndented", "Alt.nzQualified", "nzQualified"):
                    self.assertIn(expected_d, decls)
                for alias_name in ("nzMirror", "nzMirror₁", "nzIndented", "Alt.nzQualified"):
                    bad_alias_sig = sig_text.replace(
                        nz_sig,
                        "#check (@CoreVerify.nonzero_u64_new_spec :\n"
                        "    core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner 0#u64 = ok none ∧\n"
                        f"    (fun {{p : Prop}} (h : p) => p) {alias_name}.2)",
                        1,
                    )
                    with self.assertRaises(RuntimeError):
                        cc.check_signatures_inventory(bad_alias_sig)
                # Content-hashed cache invalidates even on same-size timestamp-preserving overwrite.
                st_before = tree_p.stat()
                txt_before = tree_p.read_text(encoding="utf-8")
                txt_after = txt_before.replace("nzIndented", "nzRenamed!", 1).replace("nzRenamed!", "nzRenamedX", 1)
                self.assertEqual(len(txt_before), len(txt_after))
                tree_p.write_text(txt_after, encoding="utf-8")
                os.utime(tree_p, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
                self.assertIn("nzRenamedX", cc._collect_proof_module_decls())
            finally:
                cc.CORE_DIR = orig_dir
        # Round-9 regressions: `reprove`, `binder_predicate`, `letI` before `:= rfl`,
        # multi-line `end\n  A.B`, and permuted slice width-to-theorem evidence.
        with tempfile.TemporaryDirectory() as tmp:
            base = "namespace CoreVerify\n"
            thm = "theorem blocks_len_exact (b : block.Blocks) :\n    block.Blocks.impl.len b = ok b.len := rfl"
            for stem, body in (
                ("Reprove", base + thm + " reprove blocks_len_exact by intro b; assumption\nend CoreVerify\n"),
                ("BinderPred", base + 'binder_predicate x " foo " y => `($x = $y)\n' + thm + "\nend CoreVerify\n"),
            ):
                p = Path(tmp) / f"{stem}.lean"
                p.write_text(body, encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, r"forbidden metaprogramming/scope command"):
                    ctrl._declaration_spans(p)
            p_leti = Path(tmp) / "LetI.lean"
            p_leti.write_text(
                base
                + "theorem blocks_len_exact (b : block.Blocks) :\n"
                + "    letI : Inhabited Nat := by exact ⟨0⟩\n"
                + "    block.Blocks.impl.len b = ok b.len := rfl custom_cmd : True := by\n  rfl\nend CoreVerify\n",
                encoding="utf-8",
            )
            _, sp_leti = ctrl._declaration_spans(p_leti)
            self.assertIsNone(ctrl._decl_for_pos((5, 2), sp_leti))
            p_ml = Path(tmp) / "MultiEnd.lean"
            p_ml.write_text(base + "namespace A.B\nend\n  A.B\n" + thm + "\nend CoreVerify\n", encoding="utf-8")
            _, sp_ml = ctrl._declaration_spans(p_ml)
            self.assertTrue(any(d == "blocks_len_exact" for d, _, _ in sp_ml))
        # Permuted slice widths (32, 64, 16 on 16, 32, 64 theorems) must be rejected.
        blk_path = (ctrl.CORE_DIR / "BlockAndBatch.lean").resolve()
        blk_lines = blk_path.read_text(encoding="utf-8").splitlines()
        s16 = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem prepared_slice16_as_batch_exact"))
        s32 = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem prepared_slice32_as_batch_exact"))
        s64 = next(i for i, l in enumerate(blk_lines, 1) if l.startswith("theorem prepared_slice64_as_batch_exact"))
        permuted_slices = "\n".join(
            _json.dumps({
                "severity": "error", "fileName": str(blk_path), "pos": {"line": lno, "column": 2},
                "data": f"Tactic `rfl` failed\nlet i ← {w}#usize + 1#usize\nmessage_len := {w}#usize, slot := i",
            })
            for w, lno in ((32, s16), (64, s32), (16, s64))
        ) + "\n"
        with self.assertRaisesRegex(RuntimeError, r"paired 16/32/64"):
            ctrl.verify_rejection("prepared_slice_as_batch_wrong_slot", "BlockAndBatch", 1, permuted_slices)
        # Standalone signatures renderer includes the Lean kernel constant-audit `#eval`.
        self.assertIn("allowOpaque := true", cc.render_standalone_signatures(sig_text))

    def test_pure_rust_helpers_are_not_opaque_in_extra_and_core_complete(self):
        extra = import_module("extra_check")
        cc = import_module("core_complete_check")
        out = import_module("output_check")
        self.assertNotIn("crate::platform::words_from_le_bytes_32", extra.OPAQUE)
        self.assertIn("extra_api.platform.words_from_le_bytes_32", extra.DEFINITIONS)
        self.assertIn("ExtraVerify.words_from_le_bytes_32_c2sp", extra.CLAIMS)
        self.assertNotIn("crate::platform::_::to_own_core", cc.OPAQUE)
        self.assertIn("core_api.platform.Platform.to_own_core", cc.DEFINITIONS)
        self.assertNotIn("crate::_::key", out.OPAQUE)
        self.assertIn("output_api.Mode.key", out.DEFINITIONS)
        self.assertIn("output_api.domain.Domain.from_mode", out.DEFINITIONS)
        self.assertIn("OutputVerify.mode_key_exact", out.CLAIMS)


if __name__ == "__main__":
    unittest.main()
