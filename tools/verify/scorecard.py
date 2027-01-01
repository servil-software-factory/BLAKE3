#!/usr/bin/env python3
"""Generate and verify `docs/verification-scorecard.md` from live repository code.

Reads every count, pinned toolchain version, suite inventory, premise classification,
and MIR/unsafe invariant directly from the repository's proof drivers and harnesses
(Python 3.12+ standard library only; works with or without `z3-solver` installed).

Usage:
    python3 -I -B tools/verify/scorecard.py --write   # regenerate docs/verification-scorecard.md
    python3 -I -B tools/verify/scorecard.py --check   # fail closed (exit 1) if out of date
    python3 -I -B tools/verify/scorecard.py --json    # emit machine-readable JSON snapshot
"""
from __future__ import annotations

import argparse
import ast
import contextlib
from importlib import import_module
import importlib.util
import json
from pathlib import Path
import re
import shutil
import sys
import types

ROOT = Path(__file__).resolve().parents[2]
VERIFY_DIR = ROOT / 'tools' / 'verify'
API_DIR = VERIFY_DIR / 'api'
DEFAULT_OUT = ROOT / 'docs' / 'verification-scorecard.md'


class _MatchAll:
    """Catch-all membership probe for `prove_sme2.cases(only)` so every target name
    defined in `prove_sme2.py` is discovered live with zero hardcoded target list."""

    def __bool__(self) -> bool:
        return True

    def __contains__(self, item: object) -> bool:
        return True


class _Z3StubObj:
    def __call__(self, *args, **kwargs):
        return self

    def __getattr__(self, name: str):
        return self

    def __getitem__(self, key):
        return self

    def __iter__(self):
        return iter(())

    def __or__(self, other):
        return self

    def __ror__(self, other):
        return self


class _Z3StubModule(types.ModuleType):
    __path__: list[str] = []

    def __getattr__(self, name: str):
        if name.endswith('Ref') or name in ('Context', 'Solver', 'ExprRef', 'BitVecRef', 'BoolRef'):
            return type(name, (), {})
        return _Z3StubObj()


def _is_repo_module(mod: object) -> bool:
    f = getattr(mod, '__file__', None)
    if isinstance(f, str):
        try:
            Path(f).resolve().relative_to(ROOT)
            return True
        except ValueError:
            return False
    return False


@contextlib.contextmanager
def _with_isolated_import_env(*, stub_z3_if_missing: bool = False):
    """Preserve `sys.path`, `shutil.which`, and (when repo modules are evicted)
    `sys.getrecursionlimit()`; if `z3-solver` is absent, stub `z3` temporarily
    and evict ONLY fake `z3*` and repo-local modules imported under stub/fallback."""
    saved_path = list(sys.path)
    saved_reclimit = sys.getrecursionlimit()
    saved_which = shutil.which
    used_z3_stub = False
    used_tool_fallback = False
    before_mods = set(sys.modules)

    for p in (str(API_DIR), str(VERIFY_DIR), str(ROOT / 'tools')):
        if p not in sys.path:
            sys.path.insert(0, p)

    if stub_z3_if_missing:
        if 'z3' not in sys.modules:
            try:
                import_module('z3')
            except ImportError:
                used_z3_stub = True
                sys.modules['z3'] = _Z3StubModule('z3')
                sys.modules['z3.z3'] = _Z3StubModule('z3.z3')
                sys.modules['z3.z3core'] = _Z3StubModule('z3.z3core')
        # `prove_sme2.py` and `x86.tool()` probe for clang/LLVM via `shutil.which`
        # at import time (never executed by `cases()`). Supply a non-executed existing
        # placeholder path when LLVM binaries are absent from PATH, and evict newly
        # loaded repo modules on exit so cached tool paths never leak in-process.
        if not all(saved_which(c) for c in ('clang', 'llvm-objdump', 'ld.lld')):
            used_tool_fallback = True
            def _fallback_which(cmd, *args, **kwargs):
                res = saved_which(cmd, *args, **kwargs)
                if res is None and str(cmd).startswith(('clang', 'llvm-', 'ld.lld')):
                    return sys.executable
                return res
            shutil.which = _fallback_which  # type: ignore[assignment]

    try:
        yield
    finally:
        shutil.which = saved_which
        sys.path[:] = saved_path
        evicted_canon = False
        if used_z3_stub or (stub_z3_if_missing and used_tool_fallback):
            for k in list(sys.modules):
                if k in before_mods:
                    continue
                is_fake_z3 = used_z3_stub and (k == 'z3' or k.startswith('z3.'))
                if is_fake_z3 or _is_repo_module(sys.modules.get(k)):
                    if k == 'canon':
                        evicted_canon = True
                    sys.modules.pop(k, None)
        if evicted_canon or 'canon' not in sys.modules:
            sys.setrecursionlimit(saved_reclimit)


def _load_module_from_path(mod_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'unable to load module `{mod_name}` from {path}')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _count_called_provers(path: Path) -> int:
    """Count distinct `prove` / `prove_*` routines (excluding `prove_case` and
    `*_control*` fault tests) actually invoked or dispatched by `main()` or top-level code."""
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    defined = {
        n.name for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and (n.name == 'prove' or n.name.startswith('prove_'))
        and n.name != 'prove_case'
        and 'control' not in n.name
    }
    if not defined:
        raise RuntimeError(f'scorecard: no prove routines found in {path.name}')
    # Collect names referenced inside `def main` (or top-level `if __name__` / statements if no `main`).
    roots = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main']
    if not roots:
        roots = [n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.ClassDef))]
    # Also follow dispatchers called from `main` (e.g., `prove_case` or `run_job`).
    called: set[str] = set()
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    seen_fns: set[str] = set()
    stack: list[ast.AST] = list(roots)
    while stack:
        cur = stack.pop()
        for sub in ast.walk(cur):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if sub.id in defined:
                    called.add(sub.id)
                if sub.id in fns and sub.id not in seen_fns:
                    seen_fns.add(sub.id)
                    stack.append(fns[sub.id])
    if not called:
        raise RuntimeError(f'scorecard: no prove routines called from {path.name}')
    return len(called)


def _extract_run_cli_flags(path: Path) -> set[str]:
    """Parse `add_argument('--flag', ...)` calls from `tools/verify/api/run.py` AST
    so docstring mentions cannot masquerade as supported CLI flags."""
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    flags: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'add_argument':
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith('-'):
                    flags.add(arg.value)
    if not flags:
        raise RuntimeError(f'scorecard: no CLI flags parsed from {path.name}')
    return flags


def _eval_int_expr(node: ast.AST, env: dict[str, int]) -> int:
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_eval_int_expr(node.operand, env)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _eval_int_expr(node.left, env) + _eval_int_expr(node.right, env)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
        return _eval_int_expr(node.left, env) - _eval_int_expr(node.right, env)
    raise RuntimeError(f'scorecard: unsupported integer AST expression: {ast.dump(node)}')


def _eval_group_iter(it: ast.AST, env: dict[str, int]) -> list[int]:
    if isinstance(it, (ast.Tuple, ast.List)):
        return sorted(_eval_int_expr(e, env) for e in it.elts)
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == 'range':
        return sorted(range(*[_eval_int_expr(a, env) for a in it.args]))
    raise RuntimeError(f'scorecard: unsupported group iterator AST: {ast.dump(it)}')


def _extract_output_aarch64_spec(path: Path, max_neon_groups: int) -> tuple[int, list[int], list[int], bool, bool]:
    """Parse `prove_output_aarch64.main()` AST for NEON & SME2 group counts, induction, and controls."""
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    main_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main'), None)
    if main_fn is None:
        raise RuntimeError(f'scorecard: missing main() in {path.name}')
    env = {'MAX_NEON_GROUPS': max_neon_groups}
    sme2_groups: list[int] | None = None
    neon_groups: list[int] | None = None
    has_sme2_every = False
    has_controls = False
    todo_node = None
    for stmt in main_fn.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == 'todo':
                    todo_node = stmt.value
    if todo_node is None:
        raise RuntimeError(f'scorecard: missing `todo = ...` assignment in {path.name}')
    for node in ast.walk(todo_node):
        if isinstance(node, ast.Tuple) and len(node.elts) == 2 and isinstance(node.elts[0], ast.Constant):
            if node.elts[0].value == 'sme2_every':
                has_sme2_every = True
            elif node.elts[0].value == 'controls':
                has_controls = True
        elif isinstance(node, ast.ListComp) and isinstance(node.elt, ast.Tuple) and len(node.elt.elts) == 2:
            k0 = node.elt.elts[0]
            if isinstance(k0, ast.Constant) and len(node.generators) == 1:
                if k0.value == 'sme2':
                    sme2_groups = _eval_group_iter(node.generators[0].iter, env)
                elif k0.value == 'neon':
                    neon_groups = _eval_group_iter(node.generators[0].iter, env)
    if sme2_groups is None or neon_groups is None:
        raise RuntimeError(f'scorecard: could not derive NEON/SME2 group counts from {path.name}')
    total = (1 if has_sme2_every else 0) + len(sme2_groups) + len(neon_groups)
    return total, neon_groups, sme2_groups, has_sme2_every, has_controls


def _extract_output_x86_controls(path: Path) -> int:
    """Count planted fault controls in `prove_output.py` / `prove_output8.py` from their case lists."""
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.List) and node.elts:
            vals = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            if len(vals) == len(node.elts) and 'positive' in vals:
                return sum(1 for v in vals if v != 'positive')
    raise RuntimeError(f'scorecard: could not derive fault-control list from {path.name}')


def _extract_riscv_spec(path: Path) -> dict:
    """Parse `prove_riscv.main()` AST for scalar proof, `rvv_vlenb` VLENs, RVV kernels, and `(vlen, vl)` pairs."""
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    main_fn = fns.get('main')
    if main_fn is None:
        raise RuntimeError(f'scorecard: missing main() in {path.name}')
    has_scalar = any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'prove_compress16'
        for n in ast.walk(main_fn)
    )
    has_rvv_call = False
    rvv_kernels: list[str] = []
    rvv_pairs: list[tuple[int, int]] = []
    parametric_vls: list[int] = []
    vlenb_vlens: list[int] = []
    has_symbolic_vlenb = False

    def _helper_calls_rvv(fn_name: str) -> bool:
        fn_node = fns.get(fn_name)
        if fn_node is None:
            return False
        return any(
            isinstance(s, ast.Call) and isinstance(s.func, ast.Name) and s.func.id == 'prove_compress_rvv'
            for s in ast.walk(fn_node)
        )

    for node in ast.walk(main_fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'prove_rvv_vlenb':
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value is None:
                has_symbolic_vlenb = True
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            if node.target.id == 'vlen' and isinstance(node.iter, (ast.Tuple, ast.List)):
                calls_vlenb = any(
                    isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == 'prove_rvv_vlenb'
                    for stmt in node.body for sub in ast.walk(stmt)
                )
                if calls_vlenb:
                    vlenb_vlens = sorted(int(x) for x in ast.literal_eval(node.iter))
            elif node.target.id == 'name' and isinstance(node.iter, (ast.Tuple, ast.List)):
                loop_has_rvv = False
                loop_pairs: list[tuple[int, int]] = []
                loop_param_vls: list[int] = []
                for sub_stmt in node.body:
                    if isinstance(sub_stmt, ast.Assign):
                        for tgt in sub_stmt.targets:
                            if isinstance(tgt, ast.Name) and tgt.id == 'cases':
                                loop_pairs = [(int(v), int(l)) for v, l in ast.literal_eval(sub_stmt.value)]
                            elif isinstance(tgt, ast.Name) and tgt.id == 'parametric_vls':
                                loop_param_vls = sorted(int(x) for x in ast.literal_eval(sub_stmt.value))
                    elif isinstance(sub_stmt, ast.For):
                        for s in ast.walk(sub_stmt):
                            if isinstance(s, ast.Call) and isinstance(s.func, ast.Name) and s.func.id == 'prove_compress_rvv':
                                loop_has_rvv = True
                            elif (
                                isinstance(s, ast.Call)
                                and isinstance(s.func, ast.Attribute)
                                and s.func.attr == 'each'
                                and s.args
                                and isinstance(s.args[0], ast.Name)
                                and _helper_calls_rvv(s.args[0].id)
                            ):
                                loop_has_rvv = True
                if loop_has_rvv:
                    has_rvv_call = True
                    rvv_kernels = [str(x) for x in ast.literal_eval(node.iter)]
                    rvv_pairs = loop_pairs
                    parametric_vls = loop_param_vls
    if not vlenb_vlens:
        raise RuntimeError(f'scorecard: could not derive rvv_vlenb VLENs from {path.name}')
    if not has_rvv_call or not rvv_kernels or not rvv_pairs:
        raise RuntimeError(f'scorecard: could not derive RISC-V RVV cases from {path.name}')
    proved_by_vlen: dict[int, list[int]] = {}
    open_by_vlen: dict[int, list[int]] = {}
    max_vlen = max(v for v, _ in rvv_pairs)
    v = 128
    while v <= max_vlen:
        lanes = v // 32
        valid_proved = sorted({vl for vv, vl in rvv_pairs if vv == v and 1 <= vl <= lanes})
        if valid_proved:
            proved_by_vlen[v] = valid_proved
        missing_vls = sorted(set(range(2, lanes + 1)) - set(valid_proved))
        if missing_vls:
            open_by_vlen[v] = missing_vls
        v *= 2
    parametric_vlen_ge512 = set(range(1, 17)).issubset(set(parametric_vls))
    return {
        'has_scalar': has_scalar,
        'vlenb_vlens': vlenb_vlens,
        'has_symbolic_vlenb': has_symbolic_vlenb,
        'rvv_kernels': rvv_kernels,
        'cases_per_kernel': len(rvv_pairs),
        'parametric_cases_per_kernel': len(parametric_vls),
        'parametric_vlen_ge512': parametric_vlen_ge512,
        'proved_by_vlen': proved_by_vlen,
        'open_by_vlen': open_by_vlen,
        'max_vlen': max_vlen,
    }


def _extract_thumb_spec(path: Path) -> tuple[list[str], list[str], bool]:
    """Derive exported Cortex-M `.global`/`.globl` entry symbols from `c/*thumbv8m.S`
    and compare them against symbols actually proved by `prove_thumb.main()` (walking
    only non-control `prove_*` calls and their bodies, never default argument values
    or unrelated helper/print string literals)."""
    exported: set[str] = set()
    for sf in sorted((ROOT / 'c').glob('*thumbv8m.S')):
        for sym in re.findall(r'^\s*\.glob(?:al|l)\s+([A-Za-z0-9_]+)', sf.read_text(encoding='utf-8'), re.M):
            if not sym.endswith('_end'):
                exported.add(sym)
    if not exported:
        raise RuntimeError('scorecard: no exported Cortex-M symbols found in c/*thumbv8m.S')
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    main_fn = fns.get('main')
    if main_fn is None:
        raise RuntimeError(f'scorecard: missing main() in {path.name}')
    proved: set[str] = set()
    has_control = False

    def _collect_from_nodes(nodes: list[ast.AST]) -> None:
        for nd in nodes:
            for sub in ast.walk(nd):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in exported:
                    proved.add(sub.value)

    def _scan_prove_calls(root: ast.AST) -> bool:
        nonlocal has_control
        saw_prover = False
        for node in ast.walk(root):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id.startswith('prove_'):
                if 'control' in node.func.id:
                    has_control = True
                    continue
                saw_prover = True
                _collect_from_nodes([*node.args, *(kw.value for kw in node.keywords)])
                callee = fns.get(node.func.id)
                if callee is not None:
                    _collect_from_nodes(callee.body)
        return saw_prover

    for stmt in main_fn.body:
        if isinstance(stmt, ast.For):
            # Only collect loop-iterable symbols when the loop body invokes a non-control `prove_*` routine.
            if any([_scan_prove_calls(b) for b in stmt.body]):
                _collect_from_nodes([stmt.iter])
        else:
            _scan_prove_calls(stmt)
    if not proved:
        raise RuntimeError(f'scorecard: no proved Cortex-M symbols found in {path.name}')
    return sorted(proved), sorted(exported), has_control


def _count_asm_files() -> tuple[int, int]:
    asm_files = sorted((ROOT / 'c').glob('*.S'))
    if not asm_files:
        raise RuntimeError('scorecard: no assembly files found in c/*.S')
    gen_re = re.compile(r'tools/gen_[A-Za-z0-9_]+\.py')
    generated = 0
    for af in asm_files:
        head = '\n'.join(af.read_text(encoding='utf-8').splitlines()[:10])
        m = gen_re.search(head)
        if m and (ROOT / m.group(0)).is_file():
            generated += 1
    return len(asm_files), generated


def _strip_lean_comments(src: str) -> str:
    """Remove Lean 4 nested `/- ... -/` block comments and `-- ...` line comments."""
    out: list[str] = []
    i = 0
    n = len(src)
    depth = 0
    in_str = False
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ''
        if depth > 0:
            if ch == '/' and nxt == '-':
                depth += 1
                i += 2
            elif ch == '-' and nxt == '/':
                depth -= 1
                i += 2
            else:
                if ch == '\n':
                    out.append('\n')
                i += 1
            continue
        if in_str:
            out.append(ch)
            if ch == '\\' and i + 1 < n:
                out.append(nxt)
                i += 2
            else:
                if ch == '"':
                    in_str = False
                i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == '/' and nxt == '-':
            depth = 1
            i += 2
        elif ch == '-' and nxt == '-':
            while i < n and src[i] != '\n':
                i += 1
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _count_lean_theorems(src: str) -> int:
    clean = _strip_lean_comments(src)
    return len(re.findall(
        r'^[ \t]*(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable|local|scoped)\s+)*(?:theorem|lemma)\s+',
        clean,
        re.M,
    ))


def _collect_c2sp_theorems() -> tuple[str, int]:
    tc = (ROOT / 'c2sp' / 'BLAKE3' / 'lean-toolchain').read_text(encoding='utf-8').strip()
    lean_files = sorted((ROOT / 'c2sp' / 'BLAKE3').glob('*.lean'))
    if not lean_files:
        raise RuntimeError('scorecard: no Lean files found in c2sp/BLAKE3/*.lean')
    thms = sum(_count_lean_theorems(lf.read_text(encoding='utf-8')) for lf in lean_files)
    if thms == 0:
        raise RuntimeError('scorecard: no theorems/lemmas found in c2sp/BLAKE3/*.lean')
    return tc, thms


def collect_scorecard() -> dict:
    """Collect all live formal-verification metrics directly from repository sources."""
    with _with_isolated_import_env(stub_z3_if_missing=False):
        api_run = import_module('run')
        guarantee = import_module('guarantee')
        check_mir_drops = import_module('check_mir_drops')
        unsafe_reasons = import_module('unsafe_reasons')
        spec_check = _load_module_from_path('standalone_spec_check', ROOT / 'spec' / 'lean' / 'check.py')

        # Layer 1: Specs & static invariants
        c2sp_tc, c2sp_thms = _collect_c2sp_theorems()
        spec_claims = spec_check.parse_expected_claims(ROOT / 'spec' / 'lean' / 'AxiomCheck.lean')
        shipped_rust = sorted(unsafe_reasons.shipped_files())
        mir_standard = len(check_mir_drops.STANDARD_SPECS)
        mir_build_std = len(check_mir_drops.BUILD_STD_SPECS)
        mir_allowed = [f'`{p}` (`{ty}`)' for p, ty in check_mir_drops.ALLOWED_MIR_DROPS]

        # Layer 2: Rust-to-C2SP Lean 4 API proof suites
        suites_rows: list[dict] = []
        driver_mods: dict[str, object] = {}
        total_claims = 0
        total_controls = 0
        for suite_name in api_run.resolve_suites('all'):
            driver = api_run.SUITES[suite_name][0]
            dmod = _load_module_from_path(f'api_driver_{suite_name}', API_DIR / driver)
            driver_mods[driver] = dmod
            prefix = driver.removesuffix('check.py')
            cmod = _load_module_from_path(f'api_controls_{suite_name}', API_DIR / f'{prefix}controls.py')
            claims_obj = getattr(dmod, 'CLAIMS', None)
            if claims_obj is None:
                raise RuntimeError(f'scorecard: suite `{suite_name}` driver `{driver}` is missing CLAIMS')
            roots_obj = getattr(dmod, 'START_FROM', None) or getattr(dmod, 'ROOTS', None)
            if roots_obj is None:
                raise RuntimeError(f'scorecard: suite `{suite_name}` driver `{driver}` is missing START_FROM/ROOTS')
            n_claims = len(claims_obj)
            n_roots = len(roots_obj)
            n_controls = len(cmod.CASES)
            total_claims += n_claims
            total_controls += n_controls
            suites_rows.append({
                'suite': suite_name,
                'driver': f'tools/verify/api/{driver}',
                'roots': n_roots,
                'claims': n_claims,
                'controls': n_controls,
            })

        # Premise ledger reachable from active `guarantee.FAMILY` drivers under supported
        # release machine-code checks (never counts uncheckable x86 labels as checked).
        run_cli_flags = _extract_run_cli_flags(API_DIR / 'run.py')
        checked_set: set[str] = set()
        assumed_set: set[str] = set()
        caller_set: set[str] = set()
        std_set: set[str] = set()
        active_families: list[str] = []
        for drv, fam in guarantee.FAMILY.items():
            dmod = driver_mods.get(drv)
            if dmod is None:
                continue
            active_families.append(f'{drv} ({fam})')
            ran: set[str] = set()
            if fam == 'aarch64' and '--arm-chunk' in run_cli_flags:
                ran.add(guarantee.ARM)
            if fam == 'x86' and '--x86-chunk' in run_cli_flags:
                ran.add(guarantee.X86)
            all_declared = [p for ps in getattr(dmod, 'CLAIMS').values() for p in ps]
            c_call: dict[str, str] = {}
            c_std: dict[str, str] = {}
            c_chk, c_asm = guarantee.classify(all_declared, fam, ran, caller=c_call, library=c_std)
            checked_set.update(c_chk)
            assumed_set.update(c_asm)
            caller_set.update(c_call)
            std_set.update(c_std)
        if not active_families:
            raise RuntimeError('scorecard: no active guarantee.FAMILY drivers matched run.py suites')

        toolchains = {
            'c2sp_lean_toolchain': c2sp_tc,
            'api_rust_toolchain': api_run.RUST_TOOLCHAIN,
            'api_rust_commit': api_run.RUST_COMMIT,
            'api_lean_version': api_run.LEAN_VERSION,
            'api_lean_commit': api_run.LEAN_COMMIT,
            'api_aeneas_tag': api_run.AENEAS_TAG,
            'api_rust_targets': list(api_run.RUST_TARGETS),
        }

    # Layer 3: Z3 symbolic assembly & machine-code kernel provers (zero-Z3 & zero-clang safe)
    with _with_isolated_import_env(stub_z3_if_missing=True):
        prove_hybrid = import_module('prove_hybrid')
        prove_sme2 = import_module('prove_sme2')
        prove_x86 = import_module('prove_x86')
        prove_x86_loop = import_module('prove_x86_loop')
        prove_output_a64 = import_module('prove_output_aarch64')

        n_hybrid = len(prove_hybrid.cases(set()))
        sme2_all = prove_sme2.cases(_MatchAll())
        n_sme2 = len(sme2_all)
        sme2_targets = sorted({c[0] for c in sme2_all})
        x86_all = prove_x86.cases(set())
        n_x86_all = len(x86_all)
        n_x86_rep = len(prove_x86.representative_cases())
        n_x86_wide = sum(1 for c in x86_all if c[1] == 'wide')
        n_x86_non_wide = n_x86_all - n_x86_wide
        x86_wide_gb = int(prove_x86.WIDE_GB)
        n_x86_loop = len(prove_x86_loop.cases())
        max_neon_groups = int(prove_output_a64.MAX_NEON_GROUPS)

    n_output_a64, neon_out_groups, sme2_out_groups, has_sme2_ind, has_out_ctrls = _extract_output_aarch64_spec(
        VERIFY_DIR / 'prove_output_aarch64.py', max_neon_groups
    )
    n_out16_ctrls = _extract_output_x86_controls(VERIFY_DIR / 'prove_output.py')
    n_out8_ctrls = _extract_output_x86_controls(VERIFY_DIR / 'prove_output8.py')
    riscv_spec = _extract_riscv_spec(VERIFY_DIR / 'prove_riscv.py')
    thumb_proved, thumb_exported, thumb_has_ctrl = _extract_thumb_spec(VERIFY_DIR / 'prove_thumb.py')
    asm_total, asm_generated = _count_asm_files()

    def _fmt_group_range(gs: list[int]) -> str:
        return (
            f'{gs[0]}..{gs[-1]}'
            if gs and gs == list(range(gs[0], gs[-1] + 1))
            else ','.join(str(g) for g in gs)
        )

    neon_grp_lbl = _fmt_group_range(neon_out_groups)
    sme2_grp_lbl = _fmt_group_range(sme2_out_groups)
    rv_proved_parts = [
        f'VLEN {v} (`vl` {_fmt_group_range(vls)})'
        for v, vls in sorted(riscv_spec['proved_by_vlen'].items())
    ]
    if riscv_spec['parametric_vlen_ge512']:
        rv_proved_parts.append('parametric VLEN >= 512 (`vl` 1..16)')
    rv_open_parts = [
        f'VLEN {v} `vl` {_fmt_group_range(vls)}'
        for v, vls in sorted(riscv_spec['open_by_vlen'].items())
        if vls
    ]
    if not riscv_spec['parametric_vlen_ge512']:
        rv_open_parts.append(f'VLEN >= {riscv_spec["max_vlen"] * 2}')
    rv_scalar_metric = 'scalar + ' if riscv_spec['has_scalar'] else ''
    rv_scalar_scope = 'Scalar complete; ' if riscv_spec['has_scalar'] else 'Scalar unproved; '
    rv_vlenb_lbl = ','.join(str(v) for v in riscv_spec['vlenb_vlens']) + (
        '+symbolic' if riscv_spec['has_symbolic_vlenb'] else ''
    )
    rv_param_metric = (
        f' + {riscv_spec["parametric_cases_per_kernel"]} parametric `VLEN>=512`'
        if riscv_spec['parametric_cases_per_kernel']
        else ''
    )
    rv_scope_tail = (
        '; complete for all crate-callable shapes (`vl <= min(VLEN/32, 16)`)'
        if not rv_open_parts
        else f'; open: {"; ".join(rv_open_parts)}'
    )
    thumb_unproved = sorted(set(thumb_exported) - set(thumb_proved))
    thumb_scope = (
        f'{len(thumb_proved)}/{len(thumb_exported)} exported Cortex-M entry points proved'
        if not thumb_unproved
        else f'{len(thumb_proved)}/{len(thumb_exported)} exported Cortex-M entry points proved (unproved: {", ".join(thumb_unproved)})'
    )

    kernel_rows = [
        {
            'isa': 'AArch64 (NEON/hybrid)',
            'drivers': ['prove_hybrid.py'],
            'metric': f'{n_hybrid} live cases (`cases()`)',
            'scope': 'Complete for all crate calls (Linux ELF harness)',
        },
        {
            'isa': 'AArch64 (SME2)',
            'drivers': ['prove_sme2.py', 'prove_block_loop.py', 'prove_hybrid_loop.py'],
            'metric': (
                f'{n_sme2} live cases across {len(sme2_targets)} targets (`prove_sme2.cases()`) '
                f'+ {_count_called_provers(VERIFY_DIR / "prove_block_loop.py") + _count_called_provers(VERIFY_DIR / "prove_hybrid_loop.py")} called block-loop induction routines'
            ),
            'scope': 'Complete at 512-bit SVL for all crate calls (plain SME2 + SME2/integer hybrid)',
        },
        {
            'isa': 'AArch64 (packed/tweak/compress_at)',
            'drivers': ['prove_packed_aarch64.py'],
            'metric': f'{_count_called_provers(VERIFY_DIR / "prove_packed_aarch64.py")} called `prove_*` kernel/tweak/Merkle routines',
            'scope': 'NEON + SME2 packed, tweak, `compress_at16/32`, `xof0`, Merkle',
        },
        {
            'isa': 'AArch64 (output/chunks_keyed)',
            'drivers': ['prove_output_aarch64.py'],
            'metric': (
                f'{n_output_a64} live cases (NEON {neon_grp_lbl} + SME2 {sme2_grp_lbl}'
                f'{" + induction" if has_sme2_ind else ""})'
                f'{" + planted controls" if has_out_ctrls else ""}'
            ),
            'scope': 'Complete for all crate calls',
        },
        {
            'isa': 'x86-64 (SSE4.1/AVX2/AVX-512/Zen 5)',
            'drivers': ['prove_x86.py'],
            'metric': f'{n_x86_all} live cases ({n_x86_non_wide} non-wide + {n_x86_wide} wide; `--representative`: {n_x86_rep})',
            'scope': f'Complete for all crate calls (`wide` requires Linux + >={x86_wide_gb} GiB RAM)',
        },
        {
            'isa': 'x86-64 (`hash_many` induction)',
            'drivers': ['prove_x86_loop.py'],
            'metric': f'{n_x86_loop} live arbitrary-count induction cases (`cases()`)',
            'scope': 'Arbitrary input counts within 64-bit address space',
        },
        {
            'isa': 'x86-64 (AVX-512 / AVX2 output)',
            'drivers': ['prove_output.py', 'prove_output8.py'],
            'metric': (
                f'{_count_called_provers(VERIFY_DIR / "prove_output.py")} + '
                f'{_count_called_provers(VERIFY_DIR / "prove_output8.py")} called output provers '
                f'({n_out16_ctrls} + {n_out8_ctrls} planted fault controls)'
            ),
            'scope': '16-way AVX-512 & 8-way AVX2 independent per-lane output compression',
        },
        {
            'isa': 'x86-64 (packed/tweak/xof0)',
            'drivers': ['prove_packed_x86.py'],
            'metric': f'{_count_called_provers(VERIFY_DIR / "prove_packed_x86.py")} called `prove_*` kernel/tweak/Merkle/`xof_many` routines',
            'scope': 'AVX2 + AVX-512 packed, tweak, Merkle, `xof0`/`xof_many`',
        },
        {
            'isa': 'RISC-V 64 (RV64I + RVV)',
            'drivers': ['prove_riscv.py'],
            'metric': (
                f'{rv_scalar_metric}`rvv_vlenb` ({rv_vlenb_lbl}) '
                f'+ {len(riscv_spec["rvv_kernels"])} RVV kernels x ({riscv_spec["cases_per_kernel"]} concrete{rv_param_metric}) cases'
            ),
            'scope': f'{rv_scalar_scope}RVV proved at {", ".join(rv_proved_parts)}{rv_scope_tail}',
        },
        {
            'isa': 'Arm Cortex-M (Thumb-2 + MVE)',
            'drivers': ['prove_thumb.py'],
            'metric': (
                f'{len(thumb_proved)}/{len(thumb_exported)} exported `.global` entries proved'
                f'{" + planted fault control" if thumb_has_ctrl else ""}'
            ),
            'scope': thumb_scope,
        },
    ]

    # Fail closed if any `tools/verify/prove_*.py` file is unaccounted for.
    listed_drivers = {d for row in kernel_rows for d in row['drivers']}
    actual_drivers = {p.name for p in VERIFY_DIR.glob('prove_*.py')}
    missing = sorted(actual_drivers - listed_drivers)
    extra = sorted(listed_drivers - actual_drivers)
    if missing or extra:
        raise RuntimeError(
            f'scorecard driver mismatch: unregistered={missing}, nonexistent={extra}'
        )

    return {
        'toolchains': toolchains,
        'layer1': {
            'c2sp_theorems': c2sp_thms,
            'standalone_api_spec_claims': len(spec_claims),
            'shipped_rust_files_audited': len(shipped_rust),
            'mir_standard_configs': mir_standard,
            'mir_build_std_configs': mir_build_std,
            'mir_allowed_drops': mir_allowed,
            'asm_files_total': asm_total,
            'asm_files_generated': asm_generated,
        },
        'layer2': {
            'suites': suites_rows,
            'total_suites': len(suites_rows),
            'total_claims': total_claims,
            'total_controls': total_controls,
            'active_guarantee_families': active_families,
            'premises': {
                'checked': sorted(checked_set),
                'assumed': sorted(assumed_set),
                'caller': sorted(caller_set),
                'std': sorted(std_set),
            },
        },
        'layer3': {
            'drivers_total': len(actual_drivers),
            'sme2_targets': sme2_targets,
            'thumb_proved': thumb_proved,
            'thumb_exported': thumb_exported,
            'riscv': riscv_spec,
            'kernels': kernel_rows,
        },
    }


def render_markdown(data: dict) -> str:
    """Render deterministic Markdown for `docs/verification-scorecard.md`."""
    tc = data['toolchains']
    l1 = data['layer1']
    l2 = data['layer2']
    l3 = data['layer3']
    prem = l2['premises']

    lines: list[str] = [
        '<!-- Auto-generated by `python3 -I -B tools/verify/scorecard.py --write`.',
        '     Do not edit by hand; verified in CI via `--check`. -->',
        '',
        '# Formal Verification Scorecard',
        '',
        'Quantitative snapshot of `blake3-servil-core` formal verification coverage,',
        'derived directly from the repository proof drivers, specification checks,',
        'and assumption ledger.',
        '',
        '## Pinned Proof Toolchains',
        '',
        '| Component | Pinned Version | Source |',
        '| --- | --- | --- |',
        f'| C2SP Lean 4 specification | `{tc["c2sp_lean_toolchain"]}` | `c2sp/BLAKE3/lean-toolchain` |',
        f'| Rust API proof compiler | `{tc["api_rust_toolchain"]}` (`{tc["api_rust_commit"][:12]}`) | `tools/verify/api/run.py` |',
        f'| Rust API Lean 4 prover | `v{tc["api_lean_version"]}` (`{tc["api_lean_commit"][:12]}`) | `tools/verify/api/run.py` |',
        f'| Charon + Aeneas bundle | `{tc["api_aeneas_tag"]}` | `tools/verify/api/run.py` |',
        f'| API proof Rust targets | {", ".join(f"`{t}`" for t in tc["api_rust_targets"])} | `tools/verify/api/run.py` |',
        '',
        '## Layer 1 — Specifications & Static Invariants',
        '',
        '| Gate | Current Count | Source |',
        '| --- | --- | --- |',
        f'| C2SP BLAKE3 Lean 4 specification lemmas/theorems | **{l1["c2sp_theorems"]}** | `c2sp/BLAKE3/*.lean` |',
        f'| Standalone Rust API specification claims | **{l1["standalone_api_spec_claims"]}** | `spec/lean/AxiomCheck.lean` |',
        f'| Shipped Rust files audited for `Sound:` / `Debug-only:` | **{l1["shipped_rust_files_audited"]}** | `tools/unsafe_reasons.py` |',
        f'| Crash-only MIR Drop configs (`standard` / `build-std`) | **{l1["mir_standard_configs"]}** / **{l1["mir_build_std_configs"]}** | `tools/verify/check_mir_drops.py` |',
        f'| Allowlisted MIR `Drop` impls | **{len(l1["mir_allowed_drops"])}** ({", ".join(l1["mir_allowed_drops"])}) | `tools/verify/check_mir_drops.py` |',
        f'| Assembly files in `c/*.S` (generated by `tools/gen_*.py`) | **{l1["asm_files_total"]}** (**{l1["asm_files_generated"]}** generated) | `c/*.S`, `tools/gen_*.py` |',
        '',
        '## Layer 2 — Rust-to-C2SP Lean 4 API Proof Suites',
        '',
        '| Suite | Driver | Entry Roots | Proved Claims | Planted Controls |',
        '| --- | --- | ---: | ---: | ---: |',
    ]
    for row in l2['suites']:
        lines.append(
            f'| `{row["suite"]}` | `{row["driver"]}` | {row["roots"]} | {row["claims"]} | {row["controls"]} |'
        )
    fams_lbl = ', '.join(f'`{f}`' for f in l2['active_guarantee_families'])
    matched_suites = set()
    matched_rows = []
    for fam in l2['active_guarantee_families']:
        driver_name = fam.split(' ')[0]
        hits = [row for row in l2['suites'] if row['driver'].endswith('/' + driver_name)]
        if len(hits) != 1:
            raise RuntimeError(f'active guarantee family {fam!r} matched {len(hits)} Layer 2 suite rows (expected 1)')
        suite_name = hits[0]['suite']
        if suite_name in matched_suites:
            raise RuntimeError(f'duplicate active guarantee family match for suite {suite_name!r}')
        matched_suites.add(suite_name)
        matched_rows.append(hits[0])
    family_claims = sum(row['claims'] for row in matched_rows)
    if family_claims <= 0:
        raise RuntimeError('active guarantee families matched zero claims')
    other_suites = l2['total_suites'] - len(matched_rows)
    other_claims = l2['total_claims'] - family_claims
    lines.extend([
        f'| **Total ({l2["total_suites"]} suites)** | `tools/verify/api/run.py --suite all --arm-chunk` | — | **{l2["total_claims"]}** | **{l2["total_controls"]}** |',
        '',
        '### Reachable Guarantee Premise Ledger (`tools/verify/api/guarantee.py`)',
        '',
        (
            f'Expanded from active `guarantee.FAMILY` drivers ({fams_lbl}, '
            f'**{family_claims}/{l2["total_claims"]}** claims) under release machine-code checks '
            f'(`--arm-chunk`, enabled in CI). The remaining **{other_suites}** suites '
            f'(**{other_claims}/{l2["total_claims"]}** claims) carry suite-local `Runtime`/`Host` '
            'contracts not aggregated in `guarantee.FAMILY`:'
        ),
        '',
        '| Classification | Count | Premises |',
        '| --- | ---: | --- |',
        f'| Checkable against release machine code (`--arm-chunk`, CI) | **{len(prem.get("checked", []))}** | {", ".join(f"`{p}`" for p in prem.get("checked", [])) or "—"} |',
        f'| Open assumptions (`assumed`) | **{len(prem.get("assumed", []))}** | {", ".join(f"`{p}`" for p in prem.get("assumed", [])) or "—"} |',
        f'| Caller obligations (`caller`) | **{len(prem.get("caller", []))}** | {", ".join(f"`{p}`" for p in prem.get("caller", [])) or "—"} |',
        f'| Standard-library hypotheses (`std`) | **{len(prem.get("std", []))}** | {", ".join(f"`{p}`" for p in prem.get("std", [])) or "—"} |',
        '',
        '## Layer 3 — Z3 Assembly & Machine-Code Kernel Proofs',
        '',
        f'All **{l3["drivers_total"]}** `tools/verify/prove_*.py` drivers are accounted for below:',
        '',
        '| ISA / Family | Driver(s) | Live Prover Inventory | Scope |',
        '| --- | --- | --- | --- |',
    ])
    for row in l3['kernels']:
        drvs = ', '.join(f'`{d}`' for d in row['drivers'])
        lines.append(f'| {row["isa"]} | {drvs} | {row["metric"]} | {row["scope"]} |')

    lines.extend([
        '',
        '---',
        '',
        'Regenerate after modifying proof suites, kernel provers, MIR Drop allowlists, or `guarantee.py` premises:',
        '',
        '```sh',
        'python3 -I -B tools/verify/scorecard.py --write',
        'python3 -I -B tools/verify/scorecard.py --check',
        '```',
        '',
    ])
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Generate or check docs/verification-scorecard.md.')
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--write', action='store_true', help='Write docs/verification-scorecard.md.')
    mode.add_argument('--check', action='store_true', help='Fail closed if docs/verification-scorecard.md is stale.')
    mode.add_argument('--json', action='store_true', help='Print JSON metrics snapshot to stdout.')
    ap.add_argument('--output', type=Path, default=DEFAULT_OUT, help='Override target Markdown path.')
    args = ap.parse_args(argv)

    data = collect_scorecard()
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0

    rendered = render_markdown(data)
    out = args.output
    if args.write:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding='utf-8')
        print(f'scorecard: wrote {out} ({len(rendered)} bytes)')
        return 0

    if not out.is_file():
        print(
            f'scorecard: missing {out}; run `python3 -I -B tools/verify/scorecard.py --write`',
            file=sys.stderr,
        )
        return 1
    actual = out.read_text(encoding='utf-8')
    if actual != rendered:
        print(
            f'scorecard: {out} is out of date; run `python3 -I -B tools/verify/scorecard.py --write`',
            file=sys.stderr,
        )
        return 1
    print(f'scorecard: {out} is up to date ({data["layer2"]["total_suites"]} API suites, {data["layer3"]["drivers_total"]} kernel drivers)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
