#!/usr/bin/env python3
"""Local formal-verification runner and environment doctor for blake3-servil-core.

Runs formal proofs and supporting verification checks locally without containers;
excludes runtime test suites (`cargo nextest`) and release packaging scripts.

Profiles:
  fast     Quick specification and verification-infrastructure checks: C2SP Lean 4
           formalization, standalone blake3-servil-core Lean 4 API spec, Lean->Z3
           spec synchronization, unsafe/debug_assert! rationale audit, crash-only
           MIR Drop audit, and verifier self-tests. Does NOT replay Rust API or
           assembly-kernel implementation proofs.
  api      Dual-profile (dev + release) Rust-to-C2SP Lean 4 API proofs via
           tools/verify/api/run.py (leanchecker + leanchecker-paranoid, premise
           ledger via --guarantee, and Arm64 release machine-code handoff via
           --arm-chunk unless --no-arm-chunk is passed; optional --controls).
  kernels  Z3 symbolic proofs over assembled machine code across AArch64 (NEON/
           hybrid, SME2, packed, output), x86-64 (SSE4.1/AVX2/AVX-512/Zen 5, loop
           induction, packed, output), RISC-V 64 (RV64I, RVV Zve32x/Zvkb), and
           Arm Cortex-M (Thumb-2, Helium MVE); optional --mutants, --cross-check.
  hexproof Pure-Lean 4 machine-code verification via Hexproof (tools/verify/hexproof.py):
           dual-replays all proofs in Lean 4.36.0 (`leanchecker` + `leanchecker-paranoid`)
           and audits shipped Cargo `--release` `.rlib` archives (18 Arm64 + 10 x86-64
           lifted onto Anthropic's `X86.instructionCycle`), requiring zero Z3 and zero clang.
  full     fast -> api -> kernels in strict serial order.

Examples:
  python3 tools/verify/local.py --doctor --profile fast
  python3 tools/verify/local.py --profile fast
  python3 tools/verify/local.py --list --profile api
  python3 tools/verify/local.py --profile kernels --isa thumb
  python3 tools/verify/local.py --profile kernels --isa x86 --x86-no-wide
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
VERIFY_DIR = ROOT / 'tools' / 'verify'
API_DIR = VERIFY_DIR / 'api'
if str(VERIFY_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFY_DIR))
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

import check_mir_drops  # noqa: E402
import hexproof as hexproof_runner  # noqa: E402
import run as api_run  # noqa: E402

PINNED_NIGHTLY = api_run.RUST_TOOLCHAIN
SUPPORTED_API_HOSTS = set(api_run.ARCHIVES.keys())
STANDARD_MIR_TARGETS = sorted({spec[0] for spec in check_mir_drops.STANDARD_SPECS})
HEXPROOF_DEFAULT_TARGETS = (hexproof_runner.ARM64_TARGET, hexproof_runner.X86_LINUX_TARGET)
MIN_Z3_VERSION = (4, 15, 0)
MIN_CLANG_MAJOR = 17
MIN_FULL_X86_RAM_GIB = 24.0
X86_NON_WIDE_ARGS: tuple[str, ...] = ('sse41', 'avx2', 'avx512', 'partial')
_ISA_CLANG_PROBES: dict[str, tuple[str, ...]] = {
    'aarch64': ('--target=aarch64-linux-gnu',),
    'x86': ('--target=x86_64-linux-gnu',),
    'riscv': ('--target=riscv64-linux-gnu', '-march=rv64i'),
    'thumb': ('--target=thumbv8m.main-none-eabi', '-march=armv8.1-m.main+mve'),
}


@dataclass(frozen=True)
class Step:
    step_id: str
    layer: str
    description: str
    cmd: tuple[str, ...]
    env_mode: str = 'base'  # 'base' | 'lean' | 'llvm' | 'api'
    check_emit_unchanged: bool = False


def _run_probe(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None, timeout: int = 10) -> tuple[int, str]:
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            cwd=cwd,
            timeout=timeout,
        )
        return res.returncode, res.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)


def _parse_version_tuple(text: str) -> tuple[int, ...] | None:
    m = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?', text)
    if not m:
        return None
    parts = [int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) is not None else 0]
    return tuple(parts)


def _norm_host_key(os_name: str, arch: str) -> tuple[str, str]:
    a = arch.lower()
    if a in ('amd64', 'x86_64'):
        a = 'x86_64'
    elif a in ('arm64', 'aarch64'):
        a = 'arm64' if os_name == 'Darwin' else 'aarch64'
    return os_name, a


def detect_ram_gib() -> float | None:
    """Return total physical RAM in GiB when detectable via stdlib/OS probes."""
    if sys.platform == 'darwin':
        rc, out = _run_probe(['sysctl', '-n', 'hw.memsize'])
        if rc == 0 and out.isdigit():
            return int(out) / (1024 ** 3)
    if hasattr(os, 'sysconf'):
        try:
            pages = os.sysconf('SC_PHYS_PAGES')
            page_size = os.sysconf('SC_PAGE_SIZE')
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
                return (pages * page_size) / (1024 ** 3)
        except (OSError, ValueError):
            pass
    return None


def _is_elan_proxy_dir(d: Path) -> bool:
    if (d / 'elan').is_file():
        return True
    try:
        return (d / 'lean').resolve().name == 'elan'
    except OSError:
        return False


def _elan_binary_for(d: Path) -> Path | None:
    if (d / 'elan').is_file():
        return d / 'elan'
    try:
        resolved = (d / 'lean').resolve()
        if resolved.name == 'elan' and resolved.is_file():
            return resolved
    except OSError:
        pass
    return None


def find_lean_bins() -> tuple[Path | None, Path | None]:
    """Return `(lean_bin_dir, replay_bin_dir)` where `lean_bin_dir` has `lean`+`lake`
    and `replay_bin_dir` has `leanexport`+`leanchecker-paranoid` (needed by `spec/lean/check.py`)."""
    candidates: list[Path] = []
    elan_candidates: list[Path] = []
    which_lean = shutil.which('lean')
    if which_lean:
        which_dir = Path(which_lean).resolve().parent
        if _is_elan_proxy_dir(which_dir):
            elan_candidates.append(which_dir)
        else:
            # Respect explicit custom non-`elan` Lean toolchains prepended to PATH.
            candidates.append(which_dir)
    # Prefer our offline cached Lean 4.36.0 bundle ahead of `elan` proxies so `--doctor`
    # and proof runs never stall checking or downloading toolchains over the network.
    api_cache = Path.home() / '.cache' / 'blake3-servil-api-verify'
    if api_cache.is_dir():
        cached = sorted(
            api_cache.glob('lean-*/bin'),
            key=lambda p: (_parse_version_tuple(p.parent.name) or (), p.parent.name),
            reverse=True,
        )
        candidates.extend(cached)
    candidates.extend(elan_candidates)
    elan_home = Path(os.environ.get('ELAN_HOME', Path.home() / '.elan'))
    candidates.append(elan_home / 'bin')

    lean_dir = next((d for d in candidates if (d / 'lean').is_file() and (d / 'lake').is_file()), None)
    replay_candidates = list(candidates)
    for tool in ('leanexport', 'leanchecker-paranoid'):
        hit = shutil.which(tool)
        if hit:
            replay_candidates.insert(0, Path(hit).resolve().parent)
    replay_dir = next(
        (d for d in replay_candidates if (d / 'leanexport').is_file() and (d / 'leanchecker-paranoid').is_file()),
        None,
    )
    return lean_dir, replay_dir


def _find_homebrew_llvm_bins() -> list[Path]:
    return [p for p in (Path('/opt/homebrew/opt/llvm/bin'), Path('/usr/local/opt/llvm/bin')) if p.is_dir()]


def find_rustup_llvm_bins() -> list[Path]:
    """Locate rustup's bundled llvm-objdump / ld.lld directories and standard Linux LLVM dirs."""
    bins: list[Path] = []
    rc, sysroot = _run_probe(['rustc', f'+{PINNED_NIGHTLY}', '--print', 'sysroot'])
    if rc == 0 and sysroot:
        rc_v, vv = _run_probe(['rustc', f'+{PINNED_NIGHTLY}', '-vV'])
        if rc_v == 0:
            m_host = re.search(r'^host:\s*(\S+)', vv, re.M)
            if m_host:
                base = Path(sysroot) / 'lib' / 'rustlib' / m_host.group(1) / 'bin'
                if base.is_dir():
                    bins.append(base)
                gcc_ld = base / 'gcc-ld'
                if gcc_ld.is_dir():
                    bins.append(gcc_ld)
    for linux_llvm in (Path('/usr/lib/llvm-19/bin'), Path('/usr/lib/llvm-18/bin'), Path('/usr/lib/llvm-17/bin')):
        if linux_llvm.is_dir():
            bins.append(linux_llvm)
    return bins


def _path_with_appended(base_path: str, extra_dirs: list[Path]) -> str:
    entries = [p for p in base_path.split(os.pathsep) if p]
    for d in extra_dirs:
        ds = str(d)
        if ds not in entries:
            entries.append(ds)
    return os.pathsep.join(entries)


def _path_with_prepended(base_path: str, extra_dirs: list[Path]) -> str:
    entries = [str(d) for d in extra_dirs]
    for p in base_path.split(os.pathsep):
        if p and p not in entries:
            entries.append(p)
    return os.pathsep.join(entries)


def _probe_clang_targets(clang_path: Path) -> dict[str, bool]:
    out: dict[str, bool] = {}
    with tempfile.TemporaryDirectory() as td:
        for isa, flags in _ISA_CLANG_PROBES.items():
            obj = Path(td) / f'{isa}.o'
            rc, _ = _run_probe([str(clang_path), *flags, '-x', 'assembler', '-c', os.devnull, '-o', str(obj)])
            out[isa] = (rc == 0 and obj.is_file())
    return out


def _find_tool(names: tuple[str, ...], extra_dirs: list[Path] | None = None, *, prepend: bool = False) -> Path | None:
    base = os.environ.get('PATH', '')
    search_path = _path_with_prepended(base, extra_dirs or []) if prepend else _path_with_appended(base, extra_dirs or [])
    for name in names:
        hit = shutil.which(name, path=search_path)
        if hit:
            return Path(hit)
    return None


def _probe_lean_version(lean_dir: Path) -> str | None:
    """Return Lean's first `--version` line without triggering an `elan` download."""
    if _is_elan_proxy_dir(lean_dir):
        elan = _elan_binary_for(lean_dir)
        if elan is not None:
            rc_e, out_e = _run_probe([str(elan), 'toolchain', 'list'], timeout=5)
            if rc_e == 0:
                lines = [ln.strip() for ln in out_e.splitlines() if ln.strip()]
                if not lines or any('no installed toolchains' in ln.lower() for ln in lines):
                    return None
                has_active = bool(os.environ.get('ELAN_TOOLCHAIN')) or any('(default)' in ln or '(override)' in ln for ln in lines)
                if not has_active:
                    return None
    rc_l, out_l = _run_probe([str(lean_dir / 'lean'), '--version'], timeout=5)
    return out_l.splitlines()[0] if rc_l == 0 and out_l else None


def probe_environment(*, progress: bool = False) -> dict:
    """Inspect local toolchains, Python/Z3 versions, LLVM/Clang, QEMU, and RAM."""
    def tick() -> None:
        if progress:
            print('.', end='', file=sys.stderr, flush=True)

    if progress:
        print('Checking local environment', end='', file=sys.stderr, flush=True)

    os_name = platform.system()
    arch = platform.machine()
    hb_llvm = _find_homebrew_llvm_bins()
    tick()
    llvm_extra = find_rustup_llvm_bins()
    tick()
    lean_dir, replay_dir = find_lean_bins()

    rc_z3, out_z3 = _run_probe([sys.executable, '-c', 'import z3; print(z3.get_version_string())'])
    z3_ver = out_z3.splitlines()[-1].strip() if rc_z3 == 0 and out_z3 else None
    z3_tuple = _parse_version_tuple(z3_ver) if z3_ver else None
    z3_ok = bool(z3_tuple is not None and z3_tuple >= MIN_Z3_VERSION)
    tick()

    rc_z3_iso, out_z3_iso = _run_probe([sys.executable, '-I', '-c', 'import z3; print(z3.get_version_string())'])
    z3_iso_ver = out_z3_iso.splitlines()[-1].strip() if rc_z3_iso == 0 and out_z3_iso else None
    z3_iso_tuple = _parse_version_tuple(z3_iso_ver) if z3_iso_ver else None
    z3_isolated_ok = bool(z3_iso_tuple is not None and z3_iso_tuple >= MIN_Z3_VERSION)
    tick()

    lean_ver = _probe_lean_version(lean_dir) if lean_dir is not None else None
    tick()

    clang_path = _find_tool(('clang-21', 'clang-20', 'clang-19', 'clang-18', 'clang-17', 'clang'), hb_llvm, prepend=True)
    clang_ver = None
    clang_major = None
    clang_is_apple = False
    clang_is_lean_bundled = False
    clang_targets: dict[str, bool] = {}
    if clang_path is not None:
        clang_is_lean_bundled = (lean_dir is not None and clang_path.resolve().parent == lean_dir.resolve())
        rc_c, out_c = _run_probe([str(clang_path), '--version'])
        if rc_c == 0 and out_c:
            clang_ver = out_c.splitlines()[0]
            clang_is_apple = 'Apple clang' in clang_ver
            vt = _parse_version_tuple(clang_ver)
            if vt:
                clang_major = vt[0]
        if not clang_is_lean_bundled:
            clang_targets = _probe_clang_targets(clang_path)
    tick()

    objdump_path = _find_tool(('llvm-objdump-19', 'llvm-objdump-18', 'llvm-objdump-17', 'llvm-objdump'), hb_llvm + llvm_extra)
    # Match `x86.tool('ld.lld')`: versioned or unversioned `ld.lld` (never bare `lld`).
    lld_path = _find_tool(('ld.lld-19', 'ld.lld-18', 'ld.lld-17', 'ld.lld'), hb_llvm + llvm_extra)
    aarch64_cc = shutil.which('cc') if arch.lower() in ('arm64', 'aarch64') else shutil.which('aarch64-linux-gnu-gcc')

    rc_rustup, out_rustup = _run_probe(['rustup', 'toolchain', 'list'])
    has_rustup = (rc_rustup == 0)
    has_pinned_nightly = has_rustup and (PINNED_NIGHTLY in out_rustup)
    missing_mir_targets: list[str] = []
    missing_hexproof_targets: list[str] = list(HEXPROOF_DEFAULT_TARGETS)
    if has_rustup:
        rc_t, out_t = _run_probe(['rustup', 'target', 'list', '--installed'], cwd=ROOT)
        if rc_t == 0:
            installed_t = {ln.strip() for ln in out_t.splitlines() if ln.strip()}
            missing_mir_targets = [t for t in STANDARD_MIR_TARGETS if t not in installed_t]
        if has_pinned_nightly:
            rc_hp, out_hp = _run_probe(['rustup', 'target', 'list', '--toolchain', PINNED_NIGHTLY, '--installed'], cwd=ROOT)
            if rc_hp == 0:
                installed_hp = {ln.strip() for ln in out_hp.splitlines() if ln.strip()}
                missing_hexproof_targets = [t for t in HEXPROOF_DEFAULT_TARGETS if t not in installed_hp]
    tick()

    qemu_riscv = os.environ.get('RISCV_QEMU') or shutil.which('qemu-riscv64')
    qemu_arm = os.environ.get('THUMB_QEMU') or shutil.which('qemu-system-arm')
    tick()
    if progress:
        print(' done.', file=sys.stderr, flush=True)

    return {
        'host': {
            'os': os_name,
            'arch': arch,
            'api_host_supported': _norm_host_key(os_name, arch) in SUPPORTED_API_HOSTS,
            'cpus': os.cpu_count() or 1,
            'ram_gib': round(ram, 1) if (ram := detect_ram_gib()) is not None else None,
        },
        'python': {
            'executable': sys.executable,
            'version': platform.python_version(),
            'ok': sys.version_info >= (3, 12),
        },
        'z3': {
            'version': z3_ver,
            'ok': z3_ok,
            'isolated_ok': z3_isolated_ok,
            'min_required': '.'.join(str(x) for x in MIN_Z3_VERSION),
        },
        'lean': {
            'bin_dir': str(lean_dir) if lean_dir else None,
            'replay_bin_dir': str(replay_dir) if replay_dir else None,
            'version': lean_ver,
            'ok': lean_dir is not None and lean_ver is not None,
            'replay_ok': replay_dir is not None,
        },
        'rust': {
            'rustup_ok': has_rustup,
            'cargo_ok': shutil.which('cargo') is not None,
            'pinned_nightly': PINNED_NIGHTLY,
            'pinned_nightly_installed': has_pinned_nightly,
            'missing_mir_targets': missing_mir_targets,
            'missing_hexproof_targets': missing_hexproof_targets,
        },
        'api_tools': {
            'curl': shutil.which('curl'),
            'zstd': shutil.which('zstd'),
        },
        'llvm': {
            'clang': str(clang_path) if clang_path else None,
            'clang_version': clang_ver,
            'clang_ok': bool(
                clang_path
                and not clang_is_lean_bundled
                and (clang_is_apple or clang_major is None or clang_major >= MIN_CLANG_MAJOR)
            ),
            'clang_is_lean_bundled': clang_is_lean_bundled,
            'clang_targets': clang_targets,
            'aarch64_cc': aarch64_cc,
            'llvm_objdump': str(objdump_path) if objdump_path else None,
            'ld_lld': str(lld_path) if lld_path else None,
            'prepend_dirs': [str(p) for p in hb_llvm],
            'extra_dirs': [str(p) for p in llvm_extra],
        },
        'optional': {
            'qemu_riscv64': qemu_riscv,
            'qemu_system_arm': qemu_arm,
        },
    }


def evaluate_doctor(
    env_info: dict,
    *,
    profile: str,
    isa: str = 'all',
    x86_representative: bool = False,
    x86_no_wide: bool = False,
    include_mir: bool = True,
    install_targets: bool = False,
    no_arm_chunk: bool = False,
    darwin_kernels: bool = False,
    mutants: bool = False,
    cross_check: bool = False,
    hexproof_dir: Path | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Return `(ready, errors, warnings)` for the requested profile and flags."""
    errors: list[str] = []
    warnings: list[str] = []
    need_fast = profile in ('fast', 'full')
    need_api = profile in ('api', 'full')
    need_kernels = profile in ('kernels', 'full')
    need_hexproof = profile == 'hexproof'
    is_darwin = env_info['host']['os'] == 'Darwin'

    if darwin_kernels and not is_darwin:
        errors.append("`--darwin-kernels` is only valid on macOS hosts (on Linux, use `--x86-no-wide` to skip wide x86 cases).")
    if x86_representative and (x86_no_wide or darwin_kernels):
        errors.append("`--x86-representative` cannot be combined with `--x86-no-wide` or `--darwin-kernels`.")

    if not env_info['python']['ok']:
        errors.append(f"Python >= 3.12 required (found {env_info['python']['version']}).")

    if need_fast:
        if not env_info['lean']['ok']:
            errors.append(
                "Lean 4 (`lean` + `lake`) not found for Layer 1 spec checks. "
                "Install elan (`https://elan.lean-lang.org/`) or run `python3 tools/verify/api/run.py --bootstrap-only`."
            )
        if not env_info['lean']['replay_ok']:
            errors.append(
                "`leanexport` / `leanchecker-paranoid` not found (required by `spec/lean/check.py`; bare `elan` does not ship them). "
                "Provision the pinned Lean 4.36.0 toolchain via `python3 tools/verify/api/run.py --bootstrap-only`."
            )
        if not env_info['z3']['ok']:
            found = env_info['z3']['version'] or 'missing'
            errors.append(
                f"z3-solver >= {env_info['z3']['min_required']} required for verifier self-tests (found {found}). "
                "Install in a venv outside the checkout: `python3 -m venv \"$HOME/.venvs/blake3-verify\" && \"$HOME/.venvs/blake3-verify/bin/pip\" install 'z3-solver>=4.15'`."
            )
        if include_mir:
            if not env_info['rust']['rustup_ok']:
                errors.append("`rustup` not found (required for `check_mir_drops.py`; pass `--no-mir` to skip).")
            elif env_info['rust']['missing_mir_targets'] and not install_targets:
                miss = env_info['rust']['missing_mir_targets']
                errors.append(
                    f"`check_mir_drops.py --group standard` is missing {len(miss)} rustup target(s) "
                    f"(first: {', '.join(miss[:3])}). Pass `--install-targets` (or `--no-mir` to skip)."
                )

    if need_api:
        if not env_info['host']['api_host_supported']:
            errors.append(
                f"Host `{env_info['host']['os']} {env_info['host']['arch']}` has no pinned Aeneas/Lean release archive in `tools/verify/api/run.py` "
                "(supported: Linux x86_64, Linux aarch64, Darwin arm64)."
            )
        if not env_info['rust']['rustup_ok'] or not env_info['rust']['cargo_ok']:
            errors.append("`rustup` and `cargo` are required by `tools/verify/api/run.py`.")
        api_t = env_info['api_tools']
        for req_bin in ('curl', 'zstd'):
            if not api_t[req_bin]:
                errors.append(f"`{req_bin}` not found (required by `tools/verify/api/run.py` to fetch/unpack pinned toolchains).")
        if not no_arm_chunk and not env_info['z3']['isolated_ok']:
            if env_info['z3']['ok']:
                errors.append(
                    "Z3 is importable via PYTHONPATH/user-site but NOT under `python3 -I` (isolated mode). "
                    "`api/run.py --arm-chunk` runs `chunk_call.py` with `-I`. Run inside a venv with `z3-solver>=4.15` installed, "
                    "or pass `--no-arm-chunk` to explicitly skip Arm64 release machine-code handoff verification."
                )
            else:
                errors.append(
                    f"z3-solver >= {env_info['z3']['min_required']} in a Python venv is required for `--arm-chunk` "
                    "(or pass `--no-arm-chunk` to run Lean 4 API suites without machine-code handoff checks)."
                )

    if need_kernels:
        if not env_info['z3']['ok']:
            found = env_info['z3']['version'] or 'missing'
            errors.append(
                f"z3-solver >= {env_info['z3']['min_required']} required for Z3 kernel proofs (found {found}; 4.13.3 crashes on exit)."
            )
        if env_info['llvm']['clang_is_lean_bundled']:
            errors.append(
                f"System `clang` on PATH resolves to Lean's bundled clang ({env_info['llvm']['clang']}), which lacks cross-arch assembler targets. "
                "Put system/Homebrew `clang` ahead of Lean's `bin/` on PATH."
            )
        elif not env_info['llvm']['clang_ok']:
            errors.append(f"Clang >= {MIN_CLANG_MAJOR} not found on PATH (required to assemble kernels for Z3).")
        else:
            needed_isas = ('aarch64', 'x86', 'riscv', 'thumb') if isa == 'all' else (isa,)
            targets = env_info['llvm'].get('clang_targets') or {}
            missing_targets = [t for t in needed_isas if t in targets and not targets[t]]
            if missing_targets:
                errors.append(
                    f"Clang ({env_info['llvm']['clang']}) lacks assembler backend(s) for {', '.join(missing_targets)} "
                    "(e.g. Apple Clang omits RISC-V). Install upstream LLVM (`brew install llvm` on macOS) or filter with `--isa`."
                )
        if isa in ('all', 'aarch64'):
            if is_darwin and not darwin_kernels:
                errors.append(
                    "`prove_hybrid.py` (579 cases) uses ELF host tools in `aarch64.py` and requires Linux. "
                    "On macOS, pass `--darwin-kernels` to run the macOS-supported kernel subset (`prove_packed_aarch64.py`, "
                    "`prove_output_aarch64.py`, `prove_sme2.py`, non-wide x86, Thumb, and RISC-V with Homebrew LLVM)."
                )
            elif not is_darwin and not env_info['llvm'].get('aarch64_cc'):
                errors.append("AArch64 assembler (`cc` on arm64 Linux or `aarch64-linux-gnu-gcc` on x86-64 Linux) not found.")
        if not env_info['llvm']['llvm_objdump']:
            errors.append("`llvm-objdump` not found on PATH, Homebrew LLVM, or rustup sysroot.")
        if isa in ('all', 'x86'):
            if is_darwin and not darwin_kernels and not x86_no_wide:
                errors.append(
                    "`prove_x86.py` wide cases (55 cases, up to 22 GiB each) read Linux `/proc/meminfo`. "
                    "On macOS, pass `--darwin-kernels` or `--x86-no-wide` to run all 442 non-wide x86 cases."
                )
            if not env_info['llvm']['ld_lld']:
                errors.append("`ld.lld` not found on PATH, `/usr/lib/llvm-*/bin`, Homebrew LLVM, or rustup sysroot (required by `prove_x86.py`).")
        ram = env_info['host']['ram_gib']
        running_x86_wide = isa in ('all', 'x86') and not x86_no_wide and not darwin_kernels
        if running_x86_wide and ram is not None and ram < MIN_FULL_X86_RAM_GIB:
            warnings.append(
                f"Detected {ram:.1f} GiB RAM (< {MIN_FULL_X86_RAM_GIB:.0f} GiB): `prove_x86.py` wide cases "
                "(included in BOTH default and `--x86-representative`) can use up to 22 GiB each. "
                "Pass `--x86-no-wide` on 16 GiB hosts to skip the 55 wide cases."
            )
        if mutants:
            if is_darwin:
                errors.append("`tools/verify/mutants.py` invokes Linux-ELF `prove_hybrid.py` and requires Linux.")
            else:
                if not env_info['llvm'].get('aarch64_cc'):
                    errors.append("`tools/verify/mutants.py` requires an AArch64 assembler (`cc` on arm64 Linux or `aarch64-linux-gnu-gcc` on x86-64 Linux).")
                if not env_info['llvm'].get('ld_lld'):
                    errors.append("`tools/verify/mutants.py` requires `ld.lld` (for x86 mutants).")
        if cross_check and is_darwin and isa in ('all', 'aarch64'):
            errors.append("`tools/verify/cross_check.py` requires Linux ELF shared-library compilation (`cc -shared` fails on macOS).")

    if need_hexproof:
        if not env_info['rust']['rustup_ok'] or not env_info['rust']['cargo_ok']:
            errors.append("`rustup` and `cargo` are required by `tools/verify/hexproof.py`.")
        else:
            if not env_info['rust'].get('pinned_nightly_installed', False):
                errors.append(
                    f"Pinned Rust toolchain `{PINNED_NIGHTLY}` is not installed (required by `tools/verify/hexproof.py`; "
                    f"install via `rustup toolchain install {PINNED_NIGHTLY} --profile minimal` or `tools/verify/api/run.py --bootstrap-only`)."
                )
            else:
                miss_hp = env_info['rust'].get('missing_hexproof_targets') or []
                if miss_hp:
                    errors.append(
                        f"`tools/verify/hexproof.py` is missing Rust cross target(s) on `{PINNED_NIGHTLY}`: {', '.join(miss_hp)} "
                        f"(install via `rustup target add --toolchain {PINNED_NIGHTLY} {' '.join(miss_hp)}`)."
                    )
        api_t = env_info['api_tools']
        need_curl_archive = hexproof_dir is None
        need_lean_bootstrap = not env_info['lean']['replay_ok']
        if need_lean_bootstrap and not env_info['host']['api_host_supported']:
            errors.append(
                f"Host `{env_info['host']['os']} {env_info['host']['arch']}` lacks both local `leanchecker-paranoid` "
                "and a pinned Lean 4.36.0 archive in `tools/verify/api/run.py`."
            )
        if (need_curl_archive or need_lean_bootstrap) and not api_t['curl']:
            reasons = []
            if need_curl_archive:
                reasons.append("fetch pinned Hexproof archive unless `--hexproof-dir` is given")
            if need_lean_bootstrap:
                reasons.append("provision pinned Lean 4.36.0")
            errors.append(f"`curl` not found (required by `tools/verify/hexproof.py` to {' and '.join(reasons)}).")
        if need_lean_bootstrap and not api_t['zstd']:
            errors.append("`zstd` not found (required to provision pinned Lean 4.36.0 for `hexproof`).")

    return not errors, errors, warnings


def build_plan(
    env_info: dict,
    *,
    profile: str,
    isa: str = 'all',
    jobs: int = 2,
    include_mir: bool = True,
    install_targets: bool = False,
    no_arm_chunk: bool = False,
    controls: bool = False,
    x86_representative: bool = False,
    x86_no_wide: bool = False,
    sme2_fast: bool = False,
    mutants: bool = False,
    cross_check: bool = False,
    require_closed: bool = False,
    darwin_kernels: bool = False,
    hexproof_dir: Path | None = None,
) -> tuple[list[Step], list[str]]:
    """Build `(steps, skip_notices)` for the chosen profile and flags."""
    py = sys.executable
    steps: list[Step] = []
    skips: list[str] = []

    if profile in ('fast', 'full'):
        steps.append(Step(
            'c2sp-lean-spec', 'fast', 'C2SP BLAKE3 Lean 4 formalization and theorems',
            (py, 'c2sp/BLAKE3/check.py'), env_mode='lean',
        ))
        steps.append(Step(
            'standalone-api-spec', 'fast', 'Standalone blake3-servil-core Lean 4 API spec + paranoid replay',
            (py, '-B', 'spec/lean/check.py'), env_mode='lean',
        ))
        steps.append(Step(
            'standalone-api-spec-tests', 'fast', 'Standalone Lean 4 API spec self-tests',
            (py, '-B', '-m', 'unittest', '-v', 'spec/lean/test_check.py'), env_mode='lean',
        ))
        steps.append(Step(
            'lean-emit-sync', 'fast', 'Verify Z3 compress.json & Generic.lean match Lean C2SP spec',
            (py, 'tools/verify/lean/emit.py'), env_mode='lean', check_emit_unchanged=True,
        ))
        steps.append(Step(
            'unsafe-reasons', 'fast', 'Verify Sound:/Debug-only: rationale audit across all shipped Rust files',
            (py, '-W', 'default', 'tools/unsafe_reasons.py'), env_mode='base',
        ))
        if include_mir:
            mir_cmd = [py, '-I', '-B', 'tools/verify/check_mir_drops.py', '--group', 'standard']
            if install_targets:
                mir_cmd.append('--install-targets')
            steps.append(Step(
                'mir-drops', 'fast', 'Crash-only MIR Drop audit (verifies only Sme2Turn & Failed Drop impls)',
                tuple(mir_cmd), env_mode='base',
            ))
        else:
            skips.append('mir-drops skipped (`--no-mir`)')
        steps.append(Step(
            'verify-unit-tests', 'fast', 'Formal-verification harness & negative-control unit suites',
            (py, '-W', 'default', '-m', 'unittest', 'discover', '-s', 'tools/verify', '-t', 'tools/verify', '-p', 'test_*.py'),
            env_mode='llvm',
        ))

    if profile in ('api', 'full'):
        api_cmd = [py, '-I', '-B', 'tools/verify/api/run.py', '--suite', 'all', '--jobs', str(max(1, jobs)), '--guarantee']
        if not no_arm_chunk:
            api_cmd.append('--arm-chunk')
        else:
            skips.append('api --arm-chunk machine-code handoff skipped (`--no-arm-chunk`)')
        if require_closed:
            api_cmd.append('--require-closed')
        if controls:
            api_cmd.append('--controls')
        steps.append(Step(
            'api-proofs', 'api',
            'Rust-to-C2SP Lean 4 API proofs (dev + release, leanchecker + leanchecker-paranoid, premise ledger)',
            tuple(api_cmd), env_mode='api',
        ))

    if profile == 'hexproof':
        hp_cmd = [py, '-I', '-B', 'tools/verify/hexproof.py']
        if hexproof_dir is not None:
            hp_cmd.extend(['--hexproof-dir', str(hexproof_dir)])
        if controls:
            hp_cmd.append('--controls')
        steps.append(Step(
            'hexproof-rlib', 'hexproof',
            "Pure-Lean 4 machine-code verification of Arm64 (18) + x86-64 Anthropic X86.instructionCycle (10) release .rlib kernels",
            tuple(hp_cmd), env_mode='api',
        ))

    if profile in ('kernels', 'full'):
        if isa in ('all', 'aarch64'):
            if not darwin_kernels:
                steps.append(Step('z3-aarch64-hybrid', 'kernels', 'AArch64 NEON/hybrid assembly proofs (579 cases; Linux ELF)', (py, 'tools/verify/prove_hybrid.py'), env_mode='llvm'))
            else:
                skips.append('z3-aarch64-hybrid (579 cases, Linux ELF) omitted (`--darwin-kernels`)')
            steps.append(Step('z3-aarch64-packed', 'kernels', 'AArch64 NEON/SME2 packed, tweak & compress_at16/32 proofs (219 cases)', (py, 'tools/verify/prove_packed_aarch64.py'), env_mode='llvm'))
            steps.append(Step('z3-aarch64-output', 'kernels', 'AArch64 NEON/SME2 independent output & induction proofs (23 cases + 3 controls)', (py, 'tools/verify/prove_output_aarch64.py'), env_mode='llvm'))
            sme2_args = ['chunks', 'chunks_at', 'messages', 'parents', 'xof', 'chunks_x2', 'every', 'parents_every', 'xof_every', 'messages_every']
            if not sme2_fast:
                sme2_args.append('x2_every')
            else:
                skips.append('z3-aarch64-sme2 `x2_every` induction omitted (`--sme2-fast`)')
            steps.append(Step('z3-aarch64-sme2', 'kernels', f"AArch64 SME2 proofs ({'10 targets' if sme2_fast else 'all 11 targets, 41 cases'})", (py, 'tools/verify/prove_sme2.py', *sme2_args), env_mode='llvm'))
        if isa in ('all', 'x86'):
            if darwin_kernels or x86_no_wide:
                x86_cmd = [py, 'tools/verify/prove_x86.py', *X86_NON_WIDE_ARGS]
                x86_desc = 'x86-64 SSE4.1/AVX2/AVX-512/Zen5 non-wide proofs (442 cases; omits 55 wide cases)'
                skips.append('z3-x86 55 wide AVX-512 cases omitted (`--darwin-kernels` / `--x86-no-wide`)')
            elif x86_representative:
                x86_cmd = [py, 'tools/verify/prove_x86.py', '--representative']
                x86_desc = 'x86-64 representative proof subset (262 of 497 cases; includes all 55 wide cases)'
                skips.append('z3-x86 reduced to 262 of 497 representative cases (`--x86-representative`; 235 cases omitted)')
            else:
                x86_cmd = [py, 'tools/verify/prove_x86.py']
                x86_desc = 'x86-64 SSE4.1/AVX2/AVX-512/Zen5 proofs (all 497 cases)'
            steps.append(Step('z3-x86', 'kernels', x86_desc, tuple(x86_cmd), env_mode='llvm'))
            steps.append(Step('z3-x86-loop', 'kernels', 'x86-64 arbitrary-count hash_many induction proofs (51 cases)', (py, 'tools/verify/prove_x86_loop.py'), env_mode='llvm'))
            steps.append(Step('z3-x86-output16', 'kernels', 'x86-64 AVX-512 16-way output proof + 4 controls', (py, 'tools/verify/prove_output.py'), env_mode='llvm'))
            steps.append(Step('z3-x86-output8', 'kernels', 'x86-64 AVX2 8-way output proof + 4 controls', (py, 'tools/verify/prove_output8.py'), env_mode='llvm'))
            steps.append(Step('z3-x86-packed', 'kernels', 'x86-64 packed, tweak & xof0 proofs (251 cases)', (py, 'tools/verify/prove_packed_x86.py'), env_mode='llvm'))
        if isa in ('all', 'riscv'):
            steps.append(Step('z3-riscv', 'kernels', 'RISC-V 64 RV64I & RVV Zve32x/Zvkb proofs (VLEN 128/256/512 + parametric VLEN>=512)', (py, 'tools/verify/prove_riscv.py'), env_mode='llvm'))
        if isa in ('all', 'thumb'):
            steps.append(Step('z3-thumb', 'kernels', 'Arm Cortex-M Thumb-2 & Helium MVE proofs (11 cases + control)', (py, 'tools/verify/prove_thumb.py'), env_mode='llvm'))
        if mutants:
            steps.append(Step('z3-mutants', 'kernels', 'Planted assembly fault controls (mutants.py; Linux ELF)', (py, 'tools/verify/mutants.py'), env_mode='llvm'))
        if cross_check:
            arch = env_info['host']['arch'].lower()
            os_name = env_info['host']['os']
            if isa in ('all', 'aarch64'):
                if os_name != 'Darwin' and arch in ('arm64', 'aarch64'):
                    steps.append(Step('cross-check-aarch64', 'kernels', 'AArch64 NEON/integer model vs host CPU', (py, 'tools/verify/cross_check.py'), env_mode='llvm'))
                else:
                    skips.append('cross-check-aarch64 skipped (requires AArch64 Linux host)')
            if isa in ('all', 'x86'):
                if arch in ('x86_64', 'amd64'):
                    steps.append(Step('cross-check-x86', 'kernels', 'x86-64 model vs host CPU', (py, 'tools/verify/cross_check_x86.py'), env_mode='llvm'))
                else:
                    skips.append(f'cross-check-x86 skipped (host arch is {arch}, not x86_64)')
            if isa in ('all', 'riscv'):
                if env_info['optional']['qemu_riscv64']:
                    steps.append(Step('cross-check-riscv', 'kernels', 'RISC-V model vs qemu-riscv64', (py, 'tools/verify/cross_check_riscv.py'), env_mode='llvm'))
                else:
                    skips.append('cross-check-riscv skipped (`qemu-riscv64` / `RISCV_QEMU` not found)')
            if isa in ('all', 'thumb'):
                if env_info['optional']['qemu_system_arm']:
                    steps.append(Step('cross-check-thumb', 'kernels', 'Thumb-2 / MVE model vs qemu-system-arm', (py, 'tools/verify/cross_check_thumb.py'), env_mode='llvm'))
                else:
                    skips.append('cross-check-thumb skipped (`qemu-system-arm` / `THUMB_QEMU` not found)')

    return steps, skips


def _step_env(env_info: dict, mode: str) -> dict[str, str]:
    env = dict(os.environ)
    if mode == 'lean':
        lean_dirs: list[Path] = []
        if env_info['lean']['bin_dir']:
            lean_dirs.append(Path(env_info['lean']['bin_dir']))
        if env_info['lean'].get('replay_bin_dir'):
            lean_dirs.append(Path(env_info['lean']['replay_bin_dir']))
        if lean_dirs:
            env['PATH'] = _path_with_appended(env.get('PATH', ''), lean_dirs)
    elif mode == 'llvm':
        prepend = [Path(d) for d in env_info['llvm'].get('prepend_dirs', ())]
        if prepend:
            env['PATH'] = _path_with_prepended(env.get('PATH', ''), prepend)
        extra = [Path(d) for d in env_info['llvm']['extra_dirs']]
        if extra:
            env['PATH'] = _path_with_appended(env.get('PATH', ''), extra)
    return env


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_within_root(path: Path, root: Path = ROOT) -> bool:
    """Return True if `path` (even if non-existent, case-mismatched on macOS APFS,
    or via symlinks) resolves to `root` or any subdirectory inside `root`."""
    cur = Path(os.path.abspath(str(path.expanduser())))
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent
    while True:
        try:
            if os.path.samefile(cur, root):
                return True
        except OSError:
            pass
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def _check_emit_clean(emit_files: tuple[Path, ...], before_hashes: dict[str, str]) -> list[str]:
    if (ROOT / '.git').exists() and shutil.which('git'):
        rel_paths = [p.relative_to(ROOT).as_posix() for p in emit_files]
        res = subprocess.run(['git', 'diff', '--name-only', '--', *rel_paths], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode == 0:
            dirty = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            if dirty:
                return dirty
    return [p.relative_to(ROOT).as_posix() for p in emit_files if _sha256_file(p) != before_hashes[str(p)]]


def run_plan(
    steps: list[Step],
    env_info: dict,
    *,
    skips: list[str] = (),
    log_dir: Path | None = None,
    continue_on_error: bool = False,
) -> int:
    if log_dir is not None:
        resolved = log_dir.expanduser().resolve()
        if _is_within_root(resolved, ROOT):
            raise RuntimeError(f'--log-dir must be outside the repository checkout ({ROOT})')
        resolved.mkdir(parents=True, exist_ok=False)
        log_dir = resolved

    emit_files = (VERIFY_DIR / 'lean' / 'compress.json', VERIFY_DIR / 'lean' / 'Generic.lean')
    results: list[dict] = []
    any_failed = False
    t_total = time.monotonic()

    for idx, step in enumerate(steps, 1):
        print(f'[{idx}/{len(steps)}] {step.step_id}: {step.description}', flush=True)
        before_hashes = {str(p): _sha256_file(p) for p in emit_files} if step.check_emit_unchanged else {}
        t0 = time.monotonic()
        env = _step_env(env_info, step.env_mode)
        if log_dir is not None:
            log_path = log_dir / f'{idx:02d}-{step.step_id}.log'
            with log_path.open('w', encoding='utf-8') as fh:
                res = subprocess.run(step.cmd, cwd=ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT)
            rc = res.returncode
        else:
            res = subprocess.run(step.cmd, cwd=ROOT, env=env)
            rc = res.returncode
        elapsed = time.monotonic() - t0
        if rc == 0 and step.check_emit_unchanged:
            emit_drift = _check_emit_clean(emit_files, before_hashes)
            if emit_drift:
                rc = 1
                print(f'  FAIL {step.step_id}: tracked spec files out of sync with Lean C2SP: {emit_drift}', file=sys.stderr, flush=True)
        status = 'PASS' if rc == 0 else f'FAIL (rc={rc})'
        print(f'  -> {status} in {elapsed:.1f}s', flush=True)
        results.append({'step_id': step.step_id, 'layer': step.layer, 'rc': rc, 'elapsed_s': round(elapsed, 2)})
        if rc != 0:
            any_failed = True
            if not continue_on_error:
                break

    total_s = time.monotonic() - t_total
    passed = sum(1 for r in results if r['rc'] == 0)
    not_run = len(steps) - len(results)
    print('\n=== Local Formal Verification Summary ===')
    for row in results:
        tag = 'PASS' if row['rc'] == 0 else f"FAIL({row['rc']})"
        print(f"  {row['step_id']:28s}  {row['layer']:7s}  {tag:10s}  {row['elapsed_s']:7.1f}s")
    for s in skips:
        print(f'  OMITTED: {s}')
    extra = f' ({not_run} not run after failure)' if not_run else ''
    print(f'Total: {passed}/{len(results)} passed of {len(steps)} planned in {total_s:.1f}s{extra}')
    if log_dir is not None:
        (log_dir / 'summary.json').write_text(
            json.dumps({'planned': len(steps), 'executed': len(results), 'passed': passed, 'skips': list(skips), 'results': results, 'total_s': round(total_s, 2)}, indent=2) + '\n',
            encoding='utf-8',
        )
        print(f'Logs saved in: {log_dir}')
    return 1 if any_failed else 0


def _print_doctor(env_info: dict, profile: str, ready: bool, errors: list[str], warnings: list[str]) -> None:
    h = env_info['host']
    ram_s = f"{h['ram_gib']:.1f} GiB" if h['ram_gib'] is not None else 'unknown'
    print(f"Host:    {h['os']} {h['arch']} ({h['cpus']} CPUs, {ram_s} RAM; api-supported={'yes' if h['api_host_supported'] else 'no'})")
    print(f"Python:  {env_info['python']['version']} ({env_info['python']['executable']})")
    z3 = env_info['z3']
    print(f"Z3:      {z3['version'] or 'not installed'} (isolated `-I`: {'yes' if z3['isolated_ok'] else 'no'})")
    ln = env_info['lean']
    print(f"Lean 4:  {ln['version'] or 'not found'}" + (f" [{ln['bin_dir']}]" if ln['bin_dir'] else ''))
    print(f"Replay:  {'ok' if ln['replay_ok'] else 'missing'} (`leanexport` + `leanchecker-paranoid`" + (f" [{ln['replay_bin_dir']}]" if ln['replay_bin_dir'] else '') + ')')
    ru = env_info['rust']
    miss_n = len(ru['missing_mir_targets'])
    print(f"Rustup:  {'ok' if ru['rustup_ok'] else 'missing'} (pinned {ru['pinned_nightly']}: {'installed' if ru['pinned_nightly_installed'] else 'auto-installs on api run'}; MIR targets missing: {miss_n})")
    at = env_info['api_tools']
    print(f"API dep: curl={'ok' if at['curl'] else 'missing'}, zstd={'ok' if at['zstd'] else 'missing'}")
    lv = env_info['llvm']
    print(f"Clang:   {lv['clang_version'] or 'not found'}" + (f" [{lv['clang']}]" if lv['clang'] else ''))
    if lv.get('clang_targets'):
        t_str = ', '.join(f"{k}={'ok' if v else 'missing'}" for k, v in lv['clang_targets'].items())
        print(f"Targets: {t_str}")
    print(f"Objdump: {lv['llvm_objdump'] or 'not found'}")
    print(f"ld.lld:  {lv['ld_lld'] or 'not found'}")
    opt = env_info['optional']
    print(f"QEMU:    riscv64={'yes' if opt['qemu_riscv64'] else 'no'}, arm={'yes' if opt['qemu_system_arm'] else 'no'}")
    for w in warnings:
        print(f"WARNING: {w}")
    for e in errors:
        print(f"MISSING: {e}")
    print(f"Doctor verdict for --profile {profile}: {'READY' if ready else 'NOT READY'}")


def _validate_flag_combinations(args: argparse.Namespace, *, host_os: str | None = None) -> list[str]:
    errs: list[str] = []
    if args.json and not (args.doctor or args.list):
        errs.append('`--json` is only valid with `--doctor` or `--list`.')
    if args.profile not in ('kernels', 'full'):
        for flag, active in (
            ('--isa', args.isa != 'all'),
            ('--x86-representative', args.x86_representative),
            ('--x86-no-wide', args.x86_no_wide),
            ('--sme2-fast', args.sme2_fast),
            ('--darwin-kernels', args.darwin_kernels),
            ('--mutants', args.mutants),
            ('--cross-check', args.cross_check),
        ):
            if active:
                errs.append(f'`{flag}` only applies to `--profile kernels` or `--profile full` (selected: `{args.profile}`).')
    if args.x86_representative and (args.x86_no_wide or args.darwin_kernels):
        errs.append('`--x86-representative` cannot be combined with `--x86-no-wide` or `--darwin-kernels`.')
    if args.darwin_kernels and host_os is not None and host_os != 'Darwin':
        errs.append('`--darwin-kernels` is only valid on macOS hosts (on Linux, use `--x86-no-wide` to skip wide x86 cases).')
    if args.profile not in ('api', 'full', 'hexproof'):
        if args.controls:
            errs.append(f'`--controls` only applies to `--profile api`, `--profile hexproof`, or `--profile full` (selected: `{args.profile}`).')
    if args.profile not in ('api', 'full'):
        for flag, active in (('--require-closed', args.require_closed), ('--no-arm-chunk', args.no_arm_chunk)):
            if active:
                errs.append(f'`{flag}` only applies to `--profile api` or `--profile full` (selected: `{args.profile}`).')
    if args.profile != 'hexproof' and getattr(args, 'hexproof_dir', None) is not None:
        errs.append(f'`--hexproof-dir` only applies to `--profile hexproof` (selected: `{args.profile}`).')
    if args.profile not in ('fast', 'full'):
        for flag, active in (('--no-mir', args.no_mir), ('--install-targets', args.install_targets)):
            if active:
                errs.append(f'`{flag}` only applies to `--profile fast` or `--profile full` (selected: `{args.profile}`).')
    return errs


def main(argv: list[str] | None = None) -> int:
    default_jobs = min(4, os.cpu_count() or 1)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--profile', choices=('fast', 'api', 'kernels', 'hexproof', 'full'), default='fast',
                        help='formal verification profile to check or run (default: fast)')
    parser.add_argument('--isa', choices=('all', 'aarch64', 'x86', 'riscv', 'thumb'), default='all',
                        help='ISA filter for `--profile kernels`/`full` (default: all)')
    parser.add_argument('--doctor', action='store_true', help='inspect local toolchains, targets, and RAM without running proofs')
    parser.add_argument('--list', action='store_true', help='print the exact shell-quoted commands without running them')
    parser.add_argument('--json', action='store_true', help='emit JSON for `--doctor` or `--list`')
    parser.add_argument('--jobs', type=int, default=default_jobs,
                        help=f'parallel workers for `tools/verify/api/run.py` only (default: {default_jobs})')
    parser.add_argument('--no-mir', action='store_true',
                        help='[reduced coverage] skip the crash-only MIR Drop audit in `fast`/`full`')
    parser.add_argument('--install-targets', action='store_true',
                        help='pass `--install-targets` to `check_mir_drops.py` so missing rustup targets are installed automatically')
    parser.add_argument('--no-arm-chunk', action='store_true',
                        help='[reduced coverage] omit `--arm-chunk` release machine-code handoff verification in `api`/`full`')
    parser.add_argument('--controls', action='store_true',
                        help='run all 226 planted Rust semantic fault controls in `api`/`full` (takes hours)')
    parser.add_argument('--require-closed', action='store_true',
                        help='fail `--guarantee` unless every tracked theorem has zero remaining assumed premises (fails today while open premises remain)')
    parser.add_argument('--x86-representative', action='store_true',
                        help='[reduced coverage] run `prove_x86.py --representative` (262 of 497 cases; STILL includes all 55 wide cases requiring >=24 GiB RAM)')
    parser.add_argument('--x86-no-wide', action='store_true',
                        help='[reduced coverage] omit the 55 wide AVX-512 cases from `prove_x86.py` (runs all 442 non-wide x86 cases; fits 16 GiB RAM)')
    parser.add_argument('--sme2-fast', action='store_true',
                        help='[reduced coverage] omit the `x2_every` double-group induction target from `prove_sme2.py`')
    parser.add_argument('--darwin-kernels', action='store_true',
                        help='[reduced coverage, macOS only] omit Linux-only `prove_hybrid.py` (579 cases) and `prove_x86.py` wide cases (55 cases); runs all other kernels including SME2')
    parser.add_argument('--mutants', action='store_true', help='include `tools/verify/mutants.py` planted assembly fault controls (Linux only)')
    parser.add_argument('--cross-check', action='store_true', help='include matching host-CPU / QEMU instruction-model cross-checks')
    parser.add_argument('--hexproof-dir', type=Path, default=None, help='local Hexproof checkout for offline `--profile hexproof` runs')
    parser.add_argument('--log-dir', type=Path, default=None, help='fresh non-existent directory outside checkout for per-step logs and summary.json')
    parser.add_argument('--continue-on-error', action='store_true', help='run remaining steps after a failure and print full summary')
    args = parser.parse_args(argv)

    env_info = probe_environment(progress=not args.json)
    flag_errs = _validate_flag_combinations(args, host_os=env_info['host']['os'])
    if flag_errs:
        for e in flag_errs:
            print(f'error: {e}', file=sys.stderr)
        return 2
    ready, errors, warnings = evaluate_doctor(
        env_info,
        profile=args.profile,
        isa=args.isa,
        x86_representative=args.x86_representative,
        x86_no_wide=args.x86_no_wide,
        include_mir=not args.no_mir,
        install_targets=args.install_targets,
        no_arm_chunk=args.no_arm_chunk,
        darwin_kernels=args.darwin_kernels,
        mutants=args.mutants,
        cross_check=args.cross_check,
        hexproof_dir=args.hexproof_dir,
    )
    if args.doctor:
        if args.json:
            print(json.dumps({'profile': args.profile, 'ready': ready, 'errors': errors, 'warnings': warnings, 'env': env_info}, indent=2, sort_keys=True))
        else:
            _print_doctor(env_info, args.profile, ready, errors, warnings)
        return 0 if ready else 1

    steps, skips = build_plan(
        env_info,
        profile=args.profile,
        isa=args.isa,
        jobs=args.jobs,
        include_mir=not args.no_mir,
        install_targets=args.install_targets,
        no_arm_chunk=args.no_arm_chunk,
        controls=args.controls,
        x86_representative=args.x86_representative,
        x86_no_wide=args.x86_no_wide,
        sme2_fast=args.sme2_fast,
        mutants=args.mutants,
        cross_check=args.cross_check,
        require_closed=args.require_closed,
        darwin_kernels=args.darwin_kernels,
        hexproof_dir=args.hexproof_dir,
    )
    if args.list:
        if args.json:
            print(json.dumps({'profile': args.profile, 'skips': skips, 'steps': [{'id': s.step_id, 'layer': s.layer, 'description': s.description, 'cmd': list(s.cmd)} for s in steps]}, indent=2))
        else:
            for i, s in enumerate(steps, 1):
                print(f'{i:2d}. [{s.layer}] {s.step_id}: {shlex.join(s.cmd)}')
            for sk in skips:
                print(f'OMITTED: {sk}')
        return 0

    if not ready:
        _print_doctor(env_info, args.profile, ready, errors, warnings)
        return 1
    for w in warnings:
        print(f'WARNING: {w}', file=sys.stderr)
    try:
        return run_plan(steps, env_info, skips=skips, log_dir=args.log_dir, continue_on_error=args.continue_on_error)
    except (RuntimeError, OSError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
