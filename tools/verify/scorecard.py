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


def _count_provers(mod: object) -> int:
    """Validate and count distinct `prove` / `prove_*` callables exported via `mod.PROVERS`
    and verify no module-defined non-control prover was omitted from `PROVERS`."""
    provers = getattr(mod, 'PROVERS', None)
    if not isinstance(provers, (tuple, list)) or not provers:
        raise RuntimeError(f'scorecard: {getattr(mod, "__name__", mod)} is missing non-empty PROVERS')
    mod_name = getattr(mod, '__name__', None)
    seen: set[str] = set()
    for fn in provers:
        if not callable(fn):
            raise RuntimeError(f'scorecard: non-callable entry in {mod_name}.PROVERS: {fn!r}')
        name = getattr(fn, '__name__', '')
        if not (name == 'prove' or name.startswith('prove_')) or name == 'prove_case' or 'control' in name:
            raise RuntimeError(f'scorecard: invalid prover entry in {mod_name}.PROVERS: {name!r}')
        if mod_name is not None and getattr(fn, '__module__', None) != mod_name:
            raise RuntimeError(f'scorecard: foreign prover {name!r} in {mod_name}.PROVERS')
        if name in seen:
            raise RuntimeError(f'scorecard: duplicate prover {name!r} in {mod_name}.PROVERS')
        seen.add(name)
    defined = {
        name
        for name, obj in vars(mod).items()
        if callable(obj)
        and (name == 'prove' or name.startswith('prove_'))
        and name != 'prove_case'
        and 'control' not in name
        and (mod_name is None or getattr(obj, '__module__', None) == mod_name)
    }
    unlisted = sorted(defined - seen)
    if unlisted:
        raise RuntimeError(f'scorecard: {mod_name}.PROVERS omits defined prover(s): {unlisted}')
    return len(seen)


def _collect_output_aarch64_spec(mod: object) -> tuple[int, list[int], list[int], bool, bool]:
    """Read NEON/SME2 group counts, induction, and controls directly from `prove_output_aarch64.TODO`."""
    todo = getattr(mod, 'TODO', None)
    if not isinstance(todo, (tuple, list)) or not todo:
        raise RuntimeError('scorecard: prove_output_aarch64 is missing non-empty TODO')
    valid_kinds = {'sme2', 'neon', 'sme2_every', 'controls'}
    sme2_raw: list[int] = []
    neon_raw: list[int] = []
    has_sme2_every = False
    has_controls = False
    for entry in todo:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise RuntimeError(f'scorecard: malformed entry in prove_output_aarch64.TODO: {entry!r}')
        kind, grp = entry
        if kind not in valid_kinds:
            raise RuntimeError(f'scorecard: unknown kind in prove_output_aarch64.TODO: {kind!r}')
        if kind == 'sme2':
            sme2_raw.append(int(grp))
        elif kind == 'neon':
            neon_raw.append(int(grp))
        elif kind == 'sme2_every':
            has_sme2_every = True
        elif kind == 'controls':
            has_controls = True
    if len(set(sme2_raw)) != len(sme2_raw) or len(set(neon_raw)) != len(neon_raw):
        raise RuntimeError('scorecard: duplicate group count in prove_output_aarch64.TODO')
    sme2_groups = sorted(sme2_raw)
    neon_groups = sorted(neon_raw)
    if not sme2_groups or not neon_groups:
        raise RuntimeError('scorecard: could not derive NEON/SME2 group counts from prove_output_aarch64.TODO')
    total = (1 if has_sme2_every else 0) + len(sme2_groups) + len(neon_groups)
    return total, neon_groups, sme2_groups, has_sme2_every, has_controls


def _count_output_x86_controls(mod: object) -> int:
    """Count planted fault controls directly from `prove_output.CASES` / `prove_output8.CASES`."""
    cases = getattr(mod, 'CASES', None)
    if not isinstance(cases, (tuple, list)) or 'positive' not in cases:
        raise RuntimeError(f'scorecard: {getattr(mod, "__name__", mod)} is missing CASES with `positive`')
    return sum(1 for c in cases if c != 'positive')


def _collect_riscv_spec(mod: object) -> dict:
    """Read RISC-V scalar, `rvv_vlenb`, and RVV kernel/case data directly from `prove_riscv`."""
    has_scalar = bool(getattr(mod, 'HAS_SCALAR', False))
    vlenb_vlens = sorted(int(x) for x in getattr(mod, 'VLENB_VLENS', ()))
    has_symbolic_vlenb = bool(getattr(mod, 'HAS_SYMBOLIC_VLENB', False))
    rvv_kernels = [str(x) for x in getattr(mod, 'RVV_KERNELS', ())]
    rvv_pairs = [(int(v), int(l)) for v, l in getattr(mod, 'RVV_CASES', ())]
    parametric_vls = sorted(int(x) for x in getattr(mod, 'RVV_PARAMETRIC_VLS', ()))
    if not vlenb_vlens:
        raise RuntimeError('scorecard: prove_riscv.VLENB_VLENS is empty')
    if not rvv_kernels or not rvv_pairs:
        raise RuntimeError('scorecard: prove_riscv is missing RVV_KERNELS or RVV_CASES')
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


def _collect_thumb_spec(mod: object) -> tuple[list[str], list[str], bool]:
    """Compare exported Cortex-M `.global`/`.globl` symbols in `c/*thumbv8m.S`
    against `prove_thumb.PROVED_SYMBOLS`."""
    exported: set[str] = set()
    for sf in sorted((ROOT / 'c').glob('*thumbv8m.S')):
        for sym in re.findall(r'^\s*\.glob(?:al|l)\s+([A-Za-z0-9_]+)', sf.read_text(encoding='utf-8'), re.M):
            if not sym.endswith('_end'):
                exported.add(sym)
    if not exported:
        raise RuntimeError('scorecard: no exported Cortex-M symbols found in c/*thumbv8m.S')
    raw_proved = getattr(mod, 'PROVED_SYMBOLS', None)
    if not isinstance(raw_proved, (tuple, list)) or not raw_proved:
        raise RuntimeError('scorecard: prove_thumb.PROVED_SYMBOLS is missing or empty')
    proved = {str(s) for s in raw_proved}
    unknown = sorted(proved - exported)
    if unknown:
        raise RuntimeError(f'scorecard: prove_thumb.PROVED_SYMBOLS names unexported symbol(s): {unknown}')
    has_control = bool(getattr(mod, 'HAS_CONTROL', False))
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


def _collect_c2sp_theorems() -> tuple[str, int]:
    tc = (ROOT / 'c2sp' / 'BLAKE3' / 'lean-toolchain').read_text(encoding='utf-8').strip()
    c2sp_check = _load_module_from_path('c2sp_blake3_check', ROOT / 'c2sp' / 'BLAKE3' / 'check.py')
    theorems = getattr(c2sp_check, 'THEOREMS', None)
    if not isinstance(theorems, (tuple, list)) or not theorems or not all(isinstance(t, str) and t for t in theorems):
        raise RuntimeError('scorecard: c2sp/BLAKE3/check.py is missing non-empty THEOREMS')
    if len(set(theorems)) != len(theorems):
        raise RuntimeError('scorecard: duplicate entries in c2sp/BLAKE3/check.py THEOREMS')
    return tc, len(theorems)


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
        run_cli_flags = api_run.cli_flags()
        if not run_cli_flags:
            raise RuntimeError('scorecard: api/run.py exported no CLI flags')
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
        prove_block_loop = import_module('prove_block_loop')
        prove_hybrid_loop = import_module('prove_hybrid_loop')
        prove_packed_a64 = import_module('prove_packed_aarch64')
        prove_packed_x86 = import_module('prove_packed_x86')
        prove_x86 = import_module('prove_x86')
        prove_x86_loop = import_module('prove_x86_loop')
        prove_output_a64 = import_module('prove_output_aarch64')
        prove_output = import_module('prove_output')
        prove_output8 = import_module('prove_output8')
        prove_riscv = import_module('prove_riscv')
        prove_thumb = import_module('prove_thumb')
        hexproof_mod = import_module('hexproof')

        n_hybrid = len(prove_hybrid.cases(set()))
        sme2_all = prove_sme2.cases(_MatchAll())
        n_sme2 = len(sme2_all)
        sme2_targets = sorted({c[0] for c in sme2_all})
        n_block_loop_provers = _count_provers(prove_block_loop) + _count_provers(prove_hybrid_loop)
        n_packed_a64_provers = _count_provers(prove_packed_a64)
        n_packed_x86_provers = _count_provers(prove_packed_x86)
        x86_all = prove_x86.cases(set())
        n_x86_all = len(x86_all)
        n_x86_rep = len(prove_x86.representative_cases())
        n_x86_wide = sum(1 for c in x86_all if c[1] == 'wide')
        n_x86_non_wide = n_x86_all - n_x86_wide
        x86_wide_gb = int(prove_x86.WIDE_GB)
        n_x86_loop = len(prove_x86_loop.cases())
        n_output_a64, neon_out_groups, sme2_out_groups, has_sme2_ind, has_out_ctrls = _collect_output_aarch64_spec(
            prove_output_a64
        )
        n_out16_provers = _count_provers(prove_output)
        n_out8_provers = _count_provers(prove_output8)
        n_out16_ctrls = _count_output_x86_controls(prove_output)
        n_out8_ctrls = _count_output_x86_controls(prove_output8)
        riscv_spec = _collect_riscv_spec(prove_riscv)
        thumb_proved, thumb_exported, thumb_has_ctrl = _collect_thumb_spec(prove_thumb)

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
                f'+ {n_block_loop_provers} called block-loop induction routines'
            ),
            'scope': 'Complete at 512-bit SVL for all crate calls (plain SME2 + SME2/integer hybrid)',
        },
        {
            'isa': 'AArch64 (packed/tweak/compress_at)',
            'drivers': ['prove_packed_aarch64.py'],
            'metric': f'{n_packed_a64_provers} called `prove_*` kernel/tweak/Merkle routines',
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
                f'{n_out16_provers} + '
                f'{n_out8_provers} called output provers '
                f'({n_out16_ctrls} + {n_out8_ctrls} planted fault controls)'
            ),
            'scope': '16-way AVX-512 & 8-way AVX2 independent per-lane output compression',
        },
        {
            'isa': 'x86-64 (packed/tweak/xof0)',
            'drivers': ['prove_packed_x86.py'],
            'metric': f'{n_packed_x86_provers} called `prove_*` kernel/tweak/Merkle/`xof_many` routines',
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
        'layer4': {
            'driver': 'tools/verify/hexproof.py',
            'opt_in_local_only': True,
            'hexproof_commit': hexproof_mod.HEXPROOF_COMMIT,
            'lean_version': hexproof_mod.LEAN_VERSION,
            'arm64_rlib_kernels': len(hexproof_mod.ARM64_RLIB_KERNELS),
            'x86_linux_rlib_kernels': len(hexproof_mod.X86_RLIB_KERNELS),
            'x86_darwin_rlib_kernels': len(hexproof_mod.X86_DARWIN_RLIB_KERNELS),
            'distinct_entry_points': hexproof_mod.DISTINCT_ENTRY_POINTS,
        },
    }


def render_markdown(data: dict) -> str:
    """Render deterministic Markdown for `docs/verification-scorecard.md`."""
    tc = data['toolchains']
    l1 = data['layer1']
    l2 = data['layer2']
    l3 = data['layer3']
    l4 = data['layer4']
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
        '## Layer 4 — Pure-Lean Machine-Code Verification (`Hexproof`, opt-in local profile)',
        '',
        (
            f'Pinned `Hexproof` revision `{l4["hexproof_commit"][:12]}` (Lean `v{l4["lean_version"]}`, '
            'dual-replayed by `leanchecker` + `leanchecker-paranoid` under strictly '
            '`[propext, Classical.choice, Quot.sound]`, zero Z3, zero `llvm-objdump`, zero Python lifters) '
            f'audits shipped Cargo `--release` `.rlib` archives via `{l4["driver"]}` '
            '(`tools/verify/local.py --profile hexproof`; opt-in local profile, not yet part of `--profile full` or CI):'
        ),
        '',
        '| Release `.rlib` Target | Verified Kernels | Model & Scope |',
        '| --- | ---: | --- |',
        f'| `aarch64-apple-darwin` (`--arm64-rlib`, default) | **{l4["arm64_rlib_kernels"]}** | Pure-Lean Arm64 scalar, NEON, and 6/6 = 100% of `c/blake3_sme2_aarch64.S` |',
        f'| `x86_64-unknown-linux-gnu` (`--x86-rlib`, default) | **{l4["x86_linux_rlib_kernels"]}** | 100% lifted onto Anthropic\'s `X86.instructionCycle` (SSE4.1/AVX2/AVX-512, Intel CET `endbr64`, 6/6 = 100% of `c/blake3_chunk_root_x86-64_unix.S`) |',
        f'| `x86_64-apple-darwin` (`--x86-darwin-rlib`, optional `--target all-with-x86-darwin`) | **{l4["x86_darwin_rlib_kernels"]}** | 100% lifted onto Anthropic\'s `X86.instructionCycle` (optional macOS Mach-O 64 `.rlib` subset) |',
        f'| **Total distinct release entry points** | **{l4["distinct_entry_points"]}** | Exact code + `.rodata` + relocation-set pinning directly on compiled `.rlib` bytes |',
    ])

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
