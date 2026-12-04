#!/usr/bin/env python3
"""Causal Testing — fast deterministic Red->Green commit check (M0 prototype of cargo-causal).

See Servil Software Factory Manual, Chapter 2: Causal Testing
(servil-software-factory/.github/manual/02-causal-testing.md).

Splits BASE..HEAD into test changes vs code changes, applies ONLY the test changes
onto a clean temporary worktree at BASE, runs ONLY the affected tests, and checks
whether the code change causally flips them from RED (on BASE) to GREEN (on HEAD).

Usage:
    python3 tools/causal_check.py [--base origin/next] [--head HEAD]
                                  [--mode auto|fix|api|perf|refactor]
                                  [--json] [--no-run]
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
FN_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\b")
VALID_MODES = frozenset(("auto", "fix", "api", "perf", "refactor"))
NEXTEST_SUMMARY_RE = re.compile(r"(\d+)\s+tests?\s+run:\s*(\d+)\s+passed(?:,\s*(\d+)\s+failed)?")
CARGO_TEST_SUMMARY_RE = re.compile(r"test result:\s*(ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;")
RUSTC_ERROR_RE = re.compile(r"\berror\[E\d+\]:|\berror:\s+aborting due to \d+ previous error")
TOOLCHAIN_ERROR_RE = re.compile(
    r"linker `[^`]+` not found|error:\s+linking with\b|failed to run custom build command|error:\s+no default toolchain"
)
PY_LOADER_ERROR_RE = re.compile(
    r"unittest\.loader\._FailedTest|Failed to import test module|ModuleNotFoundError|ImportError|SyntaxError|AttributeError:\s+module\b"
)


def git(cwd, *args, check=True, input_text=None):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=check,
        capture_output=True,
        text=True,
        input=input_text,
    )


def strip_rust_comments_and_strings(text):
    """Return a parallel character stream of the same length/newlines where string,
    raw-string, char-literal, and comment contents are blanked out (preserving '\n'),
    so brace depth and keyword scanning never get fooled by literals or comments."""
    out = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        # Line comment
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # Nested block comment
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            depth = 1
            out.extend("  ")
            i += 2
            while i < n and depth > 0:
                if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    out.extend("  ")
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    out.extend("  ")
                    i += 2
                else:
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
            continue
        # Raw string: r"...", r#"..."#, br"...", br#"..."#, cr"..."
        if ch in ("r", "b", "c"):
            j = i
            if ch in ("b", "c") and j + 1 < n and text[j + 1] == "r":
                j += 1
            if text[j] == "r" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
                k = j + 1
                hashes = 0
                while k < n and text[k] == "#":
                    hashes += 1
                    k += 1
                if k < n and text[k] == '"':
                    out.extend(" " * (k + 1 - i))
                    i = k + 1
                    end_seq = '"' + "#" * hashes
                    while i < n:
                        if text.startswith(end_seq, i):
                            out.extend(" " * len(end_seq))
                            i += len(end_seq)
                            break
                        out.append("\n" if text[i] == "\n" else " ")
                        i += 1
                    continue
        # Normal or byte string
        if ch == '"' or (ch == "b" and i + 1 < n and text[i + 1] == '"' and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"))):
            if ch == "b":
                out.append(" ")
                i += 1
            out.append(" ")
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    out.append("\n" if text[i] == "\n" else " ")
                    out.append("\n" if text[i + 1] == "\n" else " ")
                    i += 2
                elif text[i] == '"':
                    out.append(" ")
                    i += 1
                    break
                else:
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
            continue
        # Char literal (avoid lifetimes like `'a` or `'static`)
        if ch == "'":
            if i + 2 < n and text[i + 1] == "\\":
                end = text.find("'", i + 2)
                if end != -1 and end - i <= 10 and "\n" not in text[i:end]:
                    out.extend(" " * (end + 1 - i))
                    i = end + 1
                    continue
            elif i + 2 < n and text[i + 2] == "'" and text[i + 1] != "\n":
                out.extend("   ")
                i += 3
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def scan_rust_test_regions(text):
    """Scan Rust source text and return:
      - cfg_test_lines: set of 1-based line numbers inside #[cfg(test)] items
      - test_fns: list of (start_line, end_line, fn_name) for #[test] functions
      - doctest_lines: set of 1-based line numbers inside /// or //! code fences
    """
    lines = text.splitlines()
    clean = strip_rust_comments_and_strings(text)
    clean_lines = clean.splitlines()

    # 1. Doc-comment code fences (/// ```... or //! ```...)
    doctest_lines = set()
    in_fence = False
    for idx, line in enumerate(lines, 1):
        s = line.lstrip()
        if s.startswith("///") or s.startswith("//!"):
            body = s[3:].lstrip()
            if body.startswith("```"):
                doctest_lines.add(idx)
                in_fence = not in_fence
            elif in_fence:
                doctest_lines.add(idx)
        else:
            in_fence = False

    # Helper: given an item start line, find the end line of its `{ ... }` block or `;` statement.
    def find_item_end(start_idx):
        depth = 0
        seen_brace = False
        for j in range(start_idx, len(clean_lines)):
            for c in clean_lines[j]:
                if c == "{":
                    depth += 1
                    seen_brace = True
                elif c == "}":
                    depth -= 1
                    if seen_brace and depth == 0:
                        return j + 1
                elif c == ";" and not seen_brace:
                    return j + 1
        return len(clean_lines)

    cfg_test_lines = set()
    test_fns = []

    pending_cfg_test = None
    pending_test_attr = None
    i = 0
    while i < len(clean_lines):
        stripped = clean_lines[i].strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("#["):
            # Collect multi-line attribute
            attr_start = i
            attr_text = stripped
            while attr_text.count("[") > attr_text.count("]") and i + 1 < len(clean_lines):
                i += 1
                attr_text += " " + clean_lines[i].strip()
            compact = re.sub(r"\s+", "", attr_text)
            if re.search(r"#\[cfg\((?:all\([^)]*)?test\b", compact):
                if pending_cfg_test is None:
                    pending_cfg_test = attr_start
            if compact == "#[test]" or re.search(r"#\[cfg_attr\([^]]*,test\)\]", compact):
                if pending_test_attr is None:
                    pending_test_attr = attr_start
            i += 1
            continue

        # Reached the item attached to pending attributes
        if pending_cfg_test is not None:
            end_line = find_item_end(i)
            for ln in range(pending_cfg_test + 1, end_line + 1):
                cfg_test_lines.add(ln)
            pending_cfg_test = None

        if pending_test_attr is not None:
            m = FN_RE.match(clean_lines[i])
            if m:
                end_line = find_item_end(i)
                test_fns.append((pending_test_attr + 1, end_line, m.group(1)))
                for ln in range(pending_test_attr + 1, end_line + 1):
                    cfg_test_lines.add(ln)
            pending_test_attr = None
        i += 1

    return cfg_test_lines, test_fns, doctest_lines


def is_whole_test_file(path):
    p = path.replace("\\", "/")
    parts = p.split("/")
    if parts[0] in ("tests", "benches") or (len(parts) >= 2 and parts[1] in ("tests", "benches")):
        return True
    if p.endswith(".py") and Path(p).name.startswith("test_"):
        return True
    return False


def is_doc_or_noncode(path):
    p = path.replace("\\", "/")
    return p.endswith((".md", ".txt", ".yml", ".yaml", ".toml", ".json")) and not p.endswith("Cargo.toml")


def crate_of(path):
    p = path.replace("\\", "/")
    if p.startswith("threads/"):
        return "threads"
    if p.startswith("version/"):
        return "version"
    return "."


def parse_file_diffs(diff_text):
    """Parse `git diff -U0` output into a list of dicts:
    {old_path, new_path, header_lines, hunks: [(old_start, old_len, new_start, new_len, lines)]}"""
    files = []
    cur = None
    cur_hunk = None
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            cur = {"old_path": None, "new_path": None, "header": [line], "hunks": []}
            files.append(cur)
            cur_hunk = None
            m = re.match(r"^diff --git a/(.+) b/(.+)\n?$", line)
            if m:
                cur["old_path"], cur["new_path"] = m.group(1), m.group(2)
        elif cur is None:
            continue
        elif line.startswith("@@ "):
            m = HUNK_RE.match(line)
            if m:
                o_s = int(m.group(1))
                o_l = int(m.group(2)) if m.group(2) is not None else 1
                n_s = int(m.group(3))
                n_l = int(m.group(4)) if m.group(4) is not None else 1
                cur_hunk = [o_s, o_l, n_s, n_l, [line]]
                cur["hunks"].append(cur_hunk)
        elif cur_hunk is not None:
            cur_hunk[4].append(line)
        else:
            cur["header"].append(line)
    return files


def split_commit(repo, base, head):
    """Classify BASE..HEAD into test_patch, code_files, and affected test targets."""
    diff_text = git(repo, "diff", "-U0", "--no-color", "--no-ext-diff", base, head).stdout
    file_diffs = parse_file_diffs(diff_text)

    test_patches = {}     # path -> unified diff text for this file's test hunks
    code_files = set()
    doc_files = set()
    rust_tests = {}       # crate -> set of fn names
    rust_doctests = set() # crate dirs where doc code fences changed
    py_tests = set()      # repo-relative paths to changed python test files
    has_test_diff = False

    for fd in file_diffs:
        path = fd["new_path"] or fd["old_path"]
        if not path:
            continue
        if is_whole_test_file(path):
            has_test_diff = True
            test_patches[path] = "".join(fd["header"] + [l for h in fd["hunks"] for l in h[4]])
            if path.endswith(".py"):
                if (repo / path).exists():
                    py_tests.add(path)
            elif path.endswith(".rs"):
                crate = crate_of(path)
                head_src = git(repo, "show", f"{head}:{path}", check=False)
                if head_src.returncode == 0 and "#![cfg(shuttle)]" not in head_src.stdout:
                    _, test_fns, _ = scan_rust_test_regions(head_src.stdout)
                    touched = touched_new_lines(fd["hunks"])
                    matched = {name for s, e, name in test_fns if any(s <= ln <= e for ln in touched)}
                    if not matched and test_fns:
                        # Helper inside an integration test file changed -> run tests in that file.
                        matched = {name for _, _, name in test_fns}
                    if matched:
                        rust_tests.setdefault(crate, set()).update(matched)
            continue

        if path.endswith(".rs"):
            head_src = git(repo, "show", f"{head}:{path}", check=False)
            if head_src.returncode != 0:
                code_files.add(path)
                continue
            cfg_test_lines, test_fns, doctest_lines = scan_rust_test_regions(head_src.stdout)
            head_lines = head_src.stdout.splitlines()
            file_test_hunks = []
            file_has_code = False
            for h in fd["hunks"]:
                o_s, o_l, n_s, n_l, hlines = h
                n_range = list(range(n_s, n_s + max(n_l, 1)))
                in_test = all(ln in cfg_test_lines for ln in n_range) if n_l > 0 else (n_s in cfg_test_lines or (n_s + 1) in cfg_test_lines)
                all_doc_comment = n_l > 0 and all(
                    1 <= ln <= len(head_lines) and head_lines[ln - 1].lstrip().startswith(("///", "//!"))
                    for ln in n_range
                )
                in_doc = all_doc_comment and any(ln in doctest_lines for ln in n_range)
                if in_test or in_doc:
                    file_test_hunks.append(h)
                    if in_doc:
                        rust_doctests.add(crate_of(path))
                    if in_test:
                        matched = {name for s, e, name in test_fns if any(s <= ln <= e for ln in n_range)}
                        if matched:
                            rust_tests.setdefault(crate_of(path), set()).update(matched)
                else:
                    file_has_code = True
            if file_test_hunks:
                has_test_diff = True
                delta = 0
                rewritten = []
                for o_s, o_l, _n_s, n_l, hlines in file_test_hunks:
                    if o_l == 0 and n_l > 0:
                        adj_n_s = o_s + delta + 1
                    elif n_l == 0 and o_l > 0:
                        adj_n_s = o_s + delta - 1
                    else:
                        adj_n_s = o_s + delta
                    delta += n_l - o_l
                    old_rng = f"{o_s}" if o_l == 1 else f"{o_s},{o_l}"
                    new_rng = f"{adj_n_s}" if n_l == 1 else f"{adj_n_s},{n_l}"
                    tail = hlines[0].split("@@", 2)[2]
                    rewritten.append(f"@@ -{old_rng} +{new_rng} @@{tail}")
                    rewritten.extend(hlines[1:])
                test_patches[path] = "".join(fd["header"] + rewritten)
            if file_has_code:
                code_files.add(path)
            continue

        if is_doc_or_noncode(path):
            doc_files.add(path)
        else:
            code_files.add(path)

    return {
        "test_patch": "".join(test_patches.values()),
        "test_patches": test_patches,
        "has_test_diff": has_test_diff,
        "code_files": sorted(code_files),
        "doc_files": sorted(doc_files),
        "rust_tests": {k: sorted(v) for k, v in sorted(rust_tests.items())},
        "rust_doctests": sorted(rust_doctests),
        "py_tests": sorted(py_tests),
    }


def touched_new_lines(hunks):
    out = set()
    for _, _, n_s, n_l, _ in hunks:
        for ln in range(n_s, n_s + max(n_l, 1)):
            out.add(ln)
    return out


def parse_mode_from_commits(repo, base, head):
    """Read `Causal-Mode:` git trailer from the HEAD commit being checked.
    Uses git's native trailer parser so quoted examples in commit bodies cannot
    override the actual trailer."""
    raw = git(repo, "log", "-1", "--format=%(trailers:key=Causal-Mode,valueonly)", head).stdout
    vals = [line.strip().lower() for line in raw.splitlines() if line.strip()]
    for val in reversed(vals):
        if val in VALID_MODES:
            return val
    return None


def has_nextest(timeout=10):
    try:
        return subprocess.run(
            ["cargo", "nextest", "--version"],
            capture_output=True,
            timeout=timeout,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


RUN_TIMEOUT_SECS = 300


def run_with_timeout(cmd, cwd, env, timeout=RUN_TIMEOUT_SECS):
    """Run a command in its own process group so timeouts cleanly terminate and
    reap every descendant process without leaking or aborting JSON output.
    Returns (CompletedProcess-like SimpleNamespace, timed_out: bool)."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr), False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate()
        msg = f"timed out after {timeout}s running: {' '.join(map(str, cmd))}"
        stderr = ((stderr or "") + "\n" + msg).strip()
        return subprocess.CompletedProcess(cmd, -1, stdout or "", stderr), True


def classify_rust_run(proc):
    """Distinguish clean pass, runtime test failure (RED), compile error,
    zero-tests, and unrecognized runner/toolchain errors (never counted as RED)."""
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    # Nextest summary: require explicit failed > 0 (do not treat exit 110 with 0 failed as RED)
    m_nx = NEXTEST_SUMMARY_RE.findall(combined)
    if m_nx:
        ran = sum(int(a) for a, _, _ in m_nx)
        passed = sum(int(b) for _, b, _ in m_nx)
        failed = sum(int(c or 0) for _, _, c in m_nx)
        if proc.returncode == 0 and ran > 0 and failed == 0:
            return "green", ran, 0
        if failed > 0:
            return "red_runtime", ran, failed
        if ran == 0 and proc.returncode == 0:
            return "zero_tests", 0, 0
        # Non-zero exit with 0 failed tests (e.g. nextest reporting/setup error): runner_error
        return "runner_error", ran, 1
    # Standard cargo test / doctest summary
    m_ct = CARGO_TEST_SUMMARY_RE.findall(combined)
    if m_ct:
        passed = sum(int(p) for _, p, _ in m_ct)
        failed = sum(int(f) for _, _, f in m_ct)
        ran = passed + failed
        if proc.returncode == 0 and ran > 0 and failed == 0:
            return "green", ran, 0
        if failed > 0:
            return "red_runtime", ran, failed
        if ran == 0 and proc.returncode == 0:
            return "zero_tests", 0, 0
        return "runner_error", ran, 1
    if proc.returncode != 0:
        if TOOLCHAIN_ERROR_RE.search(combined):
            return "runner_error", 0, 1
        if RUSTC_ERROR_RE.search(combined):
            return "compile_error", 0, 0
        return "runner_error", 0, 1
    return "zero_tests", 0, 0


def classify_py_run(proc):
    """Classify a `python3 -m unittest` invocation, separating loader/import
    errors (`compile_error`) and `Ran 0 tests` (`zero_tests`) from genuine
    runtime assertion failures (`red_runtime`)."""
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    m = re.search(r"Ran (\d+) tests?", combined)
    ran = int(m.group(1)) if m else 0
    if proc.returncode == 0:
        if ran > 0:
            return "green", ran, 0
        return "zero_tests", 0, 0
    if ran == 0 and proc.returncode == 5 and "NO TESTS RAN" in combined:
        return "zero_tests", 0, 0
    if PY_LOADER_ERROR_RE.search(combined):
        return "compile_error", 0, 0
    if ran > 0:
        return "red_runtime", ran, 1
    return "runner_error", 0, 1


def run_targets(workdir, split, target_dir, use_nextest, timeout=None):
    """Run ONLY the affected Rust tests, Rust doctests, and Python unit tests in `workdir`.
    Returns dict: {outcome: green|red_runtime|compile_error|zero_tests|runner_error, ran, failed, details}."""
    if timeout is None:
        timeout = RUN_TIMEOUT_SECS
    env = dict(os.environ)
    if target_dir:
        env["CARGO_TARGET_DIR"] = str(target_dir)

    outcomes = []
    total_ran = 0
    total_failed = 0
    details = []

    # 1. Rust unit & integration tests
    for crate, names in split["rust_tests"].items():
        if not names:
            continue
        crate_dir = Path(workdir) / crate
        if not (crate_dir / "Cargo.toml").exists():
            continue
        if use_nextest:
            expr = " | ".join(f"test(/{re.escape(n)}$/)" for n in names)
            cmd = ["cargo", "nextest", "run", "--no-fail-fast", "--ignore-default-filter", "-E", expr]
        else:
            cmd = ["cargo", "test", "--no-fail-fast", "--", *names]
        proc, timed_out = run_with_timeout(cmd, cwd=crate_dir, env=env, timeout=timeout)
        oc, ran, failed = ("runner_error", 0, 1) if timed_out else classify_rust_run(proc)
        outcomes.append(oc)
        total_ran += ran
        total_failed += failed
        entry = {"kind": "rust_tests", "crate": crate, "tests": names, "outcome": oc, "ran": ran, "failed": failed}
        if timed_out:
            entry["timed_out"] = True
            entry["timeout_secs"] = timeout
        if oc != "green":
            tail = [ln for ln in (proc.stderr or "").splitlines() if ln.strip()][-8:]
            if tail:
                entry["stderr_tail"] = tail
        details.append(entry)

    # 2. Rust doctests (catches compile_fail API retirements!)
    for crate in split["rust_doctests"]:
        crate_dir = Path(workdir) / crate
        if not (crate_dir / "Cargo.toml").exists():
            continue
        cmd = ["cargo", "test", "--doc", "--all-features"]
        proc, timed_out = run_with_timeout(cmd, cwd=crate_dir, env=env, timeout=timeout)
        oc, ran, failed = ("runner_error", 0, 1) if timed_out else classify_rust_run(proc)
        outcomes.append(oc)
        total_ran += ran
        total_failed += failed
        entry = {"kind": "rust_doctests", "crate": crate, "outcome": oc, "ran": ran, "failed": failed}
        if timed_out:
            entry["timed_out"] = True
            entry["timeout_secs"] = timeout
        if oc != "green":
            tail = [ln for ln in (proc.stderr or "").splitlines() if ln.strip()][-8:]
            if tail:
                entry["stderr_tail"] = tail
        details.append(entry)

    # 3. Python unit tests
    for py_path in split["py_tests"]:
        full = Path(workdir) / py_path
        if not full.exists():
            outcomes.append("compile_error")
            details.append({"kind": "py_test", "file": py_path, "outcome": "compile_error", "ran": 0, "failed": 0})
            continue
        py_env = dict(env)
        extra_pp = os.pathsep.join([str(full.parent), str(Path(workdir) / "tools")])
        py_env["PYTHONPATH"] = extra_pp + (os.pathsep + py_env["PYTHONPATH"] if py_env.get("PYTHONPATH") else "")
        cmd = [sys.executable, "-m", "unittest", str(full.name)]
        proc, timed_out = run_with_timeout(cmd, cwd=full.parent, env=py_env, timeout=timeout)
        oc, ran, failed = ("runner_error", 0, 1) if timed_out else classify_py_run(proc)
        outcomes.append(oc)
        total_ran += ran
        total_failed += failed
        entry = {"kind": "py_test", "file": py_path, "outcome": oc, "ran": ran, "failed": failed}
        if timed_out:
            entry["timed_out"] = True
            entry["timeout_secs"] = timeout
        if oc != "green":
            tail = [ln for ln in (proc.stderr or "").splitlines() if ln.strip()][-8:]
            if tail:
                entry["stderr_tail"] = tail
        details.append(entry)

    if not outcomes:
        return {"outcome": "zero_tests", "ran": 0, "failed": 0, "details": details}
    if "runner_error" in outcomes:
        agg = "runner_error"
    elif "red_runtime" in outcomes:
        agg = "red_runtime"
    elif "compile_error" in outcomes:
        agg = "compile_error"
    elif all(o == "green" for o in outcomes) and total_ran > 0:
        agg = "green"
    else:
        agg = "zero_tests"
    return {"outcome": agg, "ran": total_ran, "failed": total_failed, "details": details}


def evaluate(repo, base_ref, head_ref, mode_arg="auto", no_run=False, target_dir=None):
    t0 = time.monotonic()
    base = git(repo, "rev-parse", f"{base_ref}^{{commit}}").stdout.strip()
    head = git(repo, "rev-parse", f"{head_ref}^{{commit}}").stdout.strip()
    trailer_mode = parse_mode_from_commits(repo, base, head)
    mode = mode_arg if mode_arg != "auto" else (trailer_mode or "auto")

    split = split_commit(repo, base, head)
    result = {
        "base": base,
        "head": head,
        "mode": mode,
        "code_files": split["code_files"],
        "doc_files": split["doc_files"],
        "rust_tests": split["rust_tests"],
        "rust_doctests": split["rust_doctests"],
        "py_tests": split["py_tests"],
        "has_test_diff": split["has_test_diff"],
        "base_run": None,
        "head_run": None,
        "ok": False,
        "verdict": "",
    }

    if not split["code_files"] and not split["has_test_diff"]:
        result["ok"] = True
        result["verdict"] = "skip: docs/comments only"
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return result

    if no_run:
        result["ok"] = True
        result["verdict"] = "dry-run: split complete"
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return result

    has_targets = bool(split["rust_tests"] or split["rust_doctests"] or split["py_tests"])
    if not split["has_test_diff"] or not has_targets:
        if mode in ("refactor", "perf"):
            result["ok"] = True
            if not split["has_test_diff"]:
                result["verdict"] = f"pass ({mode}): no test diff required; behavioral suite verified by normal tests"
            else:
                result["verdict"] = f"pass ({mode}): test helper/fixture diff only (no named test target); behavioral suite verified by normal tests"
        else:
            result["ok"] = False
            if not split["has_test_diff"]:
                result["verdict"] = "fail: code changed without any test diff (write a failing test first, or declare Causal-Mode: refactor|perf)"
            else:
                result["verdict"] = "fail: test diff matched no named test/doctest target (add/update a test or declare Causal-Mode: refactor|perf)"
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return result

    use_nextest = has_nextest() if (split["rust_tests"] or split["rust_doctests"]) else False
    tdir = target_dir or os.environ.get("CARGO_TARGET_DIR") or str(Path(repo) / "target")

    # 1. Run targeted tests on HEAD first (must be GREEN!)
    with tempfile.TemporaryDirectory(prefix="causal-head-") as tmp_head:
        wt_head = Path(tmp_head) / "wt"
        git(repo, "worktree", "add", "--quiet", "--detach", str(wt_head), head)
        try:
            head_run = run_targets(wt_head, split, tdir, use_nextest)
        finally:
            git(repo, "worktree", "remove", "--force", str(wt_head), check=False)
    result["head_run"] = head_run

    if head_run["outcome"] != "green":
        result["ok"] = False
        result["verdict"] = f"fail: affected tests did not pass on HEAD ({head_run['outcome']}, ran={head_run['ran']}, failed={head_run['failed']})"
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return result

    if not split["code_files"]:
        result["ok"] = True
        result["verdict"] = f"pass: test-only change ({head_run['ran']} affected test(s) green on HEAD)"
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return result

    # 2. Apply ONLY test_patches onto BASE (per-file so one shifted file never blocks another)
    #    and run the EXACT same affected tests.
    with tempfile.TemporaryDirectory(prefix="causal-base-") as tmp_base:
        wt_base = Path(tmp_base) / "wt"
        git(repo, "worktree", "add", "--quiet", "--detach", str(wt_base), base)
        try:
            applied_any = False
            apply_errors = []
            for p_file, patch_txt in split["test_patches"].items():
                ap = git(wt_base, "apply", "--unidiff-zero", check=False, input_text=patch_txt)
                if ap.returncode == 0:
                    applied_any = True
                else:
                    apply_errors.append(f"{p_file}: {ap.stderr.strip()}")
            if not applied_any:
                base_run = {"outcome": "compile_error", "ran": 0, "failed": 0, "details": [{"apply_errors": apply_errors}]}
            else:
                base_run = run_targets(wt_base, split, tdir, use_nextest)
                if apply_errors:
                    base_run["details"].append({"skipped_patches": apply_errors})
        finally:
            git(repo, "worktree", "remove", "--force", str(wt_base), check=False)
    result["base_run"] = base_run
    bo = base_run["outcome"]

    if bo == "red_runtime":
        result["ok"] = True
        result["verdict"] = f"pass ({mode}): causal witness verified — {base_run['failed']} test(s) RED on BASE -> {head_run['ran']} GREEN on HEAD"
    elif bo == "compile_error":
        if mode == "fix":
            result["ok"] = False
            result["verdict"] = "fail (fix): BASE + test_diff failed to compile (compile error is not a semantic kill; use Causal-Mode: api or test existing API)"
        else:
            result["ok"] = True
            result["verdict"] = f"pass ({mode}/api): new/changed symbol on BASE; {head_run['ran']} test(s) GREEN on HEAD (verify with Rule 2 semantic fault planting)"
    elif bo == "green":
        if mode in ("refactor", "perf"):
            result["ok"] = True
            result["verdict"] = f"pass ({mode}): behavior preserved ({head_run['ran']} test(s) GREEN on BASE and HEAD)"
        else:
            result["ok"] = False
            result["verdict"] = f"fail ({mode}): no causal witness — all {base_run['ran']} affected test(s) already PASSED on BASE (strengthen tests or declare Causal-Mode: refactor|perf)"
    elif bo == "runner_error":
        result["ok"] = False
        result["verdict"] = "fail: runner/environment error on BASE (unrecognized non-zero exit is never counted as RED)"
    else:
        result["ok"] = False
        result["verdict"] = f"fail: 0 affected tests ran on BASE ({bo})"

    result["elapsed_s"] = round(time.monotonic() - t0, 2)
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="Causal Testing — fast Red->Green split commit check")
    ap.add_argument("--repo", default=str(ROOT), help="Git repository root")
    ap.add_argument("--base", default="origin/next", help="Base commit/ref (default: origin/next)")
    ap.add_argument("--head", default="HEAD", help="Head commit/ref (default: HEAD)")
    ap.add_argument("--mode", choices=("auto", "fix", "api", "perf", "refactor"), default="auto")
    ap.add_argument("--target-dir", default=None, help="Shared CARGO_TARGET_DIR for fast incremental builds")
    ap.add_argument("--no-run", action="store_true", help="Only split the diff and print targets without running tests")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON verdict")
    args = ap.parse_args(argv)

    res = evaluate(Path(args.repo), args.base, args.head, mode_arg=args.mode, no_run=args.no_run, target_dir=args.target_dir)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"causal: {res['verdict']} ({res['elapsed_s']}s)")
        if res["rust_tests"] or res["rust_doctests"] or res["py_tests"]:
            parts = []
            for c, ts in res["rust_tests"].items():
                parts.append(f"rust[{c}]={','.join(ts)}")
            if res["rust_doctests"]:
                parts.append(f"doctests={','.join(res['rust_doctests'])}")
            if res["py_tests"]:
                parts.append(f"py={','.join(res['py_tests'])}")
            print(f"causal: targets: {' ; '.join(parts)}")
        if not res["ok"]:
            for key in ("head_run", "base_run"):
                run_info = res.get(key) or {}
                for det in run_info.get("details") or []:
                    for ln in det.get("stderr_tail") or []:
                        print(f"causal: {key} stderr: {ln}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
