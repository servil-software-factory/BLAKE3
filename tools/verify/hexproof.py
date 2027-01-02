#!/usr/bin/env python3
"""Hash-pinned, zero-Z3, zero-clang runner for Hexproof pure-Lean 4
machine-code verification of shipped `blake3-servil-core` Cargo `--release`
`.rlib` archives.

Hexproof verifies assembled machine code directly inside mainline Lean 4.36.0
(dual-replayed by `leanchecker` and `leanchecker-paranoid` under strictly
`[propext, Classical.choice, Quot.sound]`):
  - `aarch64-apple-darwin` release `.rlib`: 18 Arm64 kernels (scalar, NEON,
    and 6/6 = 100% of `c/blake3_sme2_aarch64.S`).
  - `x86_64-unknown-linux-gnu` release `.rlib`: 10 x86-64 kernels (SSE4.1,
    AVX2, AVX-512, 6/6 = 100% of `c/blake3_chunk_root_x86-64_unix.S`, and
    Intel CET `endbr64` landing pads emitted by `build/asm.rs`), all lifted
    directly onto Anthropic's `X86.instructionCycle`.
  - `x86_64-apple-darwin` release `.rlib` (optional): 8 macOS x86-64 kernels
    lifted directly onto `X86.instructionCycle`.

Usage:
    python3 -I -B tools/verify/hexproof.py                       # full build + dual replay + 28/28 .rlib audit
    python3 -I -B tools/verify/hexproof.py --controls            # also run 1-bit planted-fault .rlib controls
    python3 -I -B tools/verify/hexproof.py --hexproof-dir PATH   # offline run against a local Hexproof checkout
    python3 -I -B tools/verify/hexproof.py --skip-replay         # reuse already-built hexproof binary
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
API_DIR = ROOT / "tools" / "verify" / "api"

# Pinned Hexproof revision and release-archive SHA-256 (verified fail-closed).
HEXPROOF_REPO = "https://github.com/jasonhadler25/hexproof"
HEXPROOF_COMMIT = "c19b25ab211bcc7b5ffd2a56e493c3ff6aaa85f7"
HEXPROOF_ARCHIVE_URL = f"{HEXPROOF_REPO}/archive/{HEXPROOF_COMMIT}.tar.gz"
HEXPROOF_ARCHIVE_SHA256 = "415f11716c684ec808f68ec1dc801b165bb116c4ca7e42085079a95b6c98a9a6"

# Matches tools/verify/api/run.py so both runners share the cached Lean 4.36.0
# and Rust nightly toolchains under ~/.cache/blake3-servil-api-verify.
RUST_TOOLCHAIN = "nightly-2026-11-25"
LEAN_VERSION = "4.36.0"

ARM64_TARGET = "aarch64-apple-darwin"
X86_LINUX_TARGET = "x86_64-unknown-linux-gnu"
X86_DARWIN_TARGET = "x86_64-apple-darwin"

ARM64_RLIB_KERNELS: tuple[str, ...] = (
    "arm64_hybrid_b1",
    "arm64_hybrid_b1_32",
    "arm64_compress_at16",
    "arm64_compress_at32",
    "arm64_hybrid_k1u",
    "arm64_hybrid_c1u",
    "arm64_hybrid_k1",
    "arm64_hybrid_c1",
    "arm64_hybrid_x1",
    "arm64_merkle_path",
    "arm64_neon_output8",
    "arm64_sme2_chunks_keyed",
    "arm64_sme2_hash16_chunks_512",
    "arm64_sme2_hash16_chunks_at_512",
    "arm64_sme2_hash16_messages_512",
    "arm64_sme2_hash16_parents_512",
    "arm64_sme2_svl_lanes",
    "arm64_sme2_xof16_512",
)

X86_RLIB_KERNELS: tuple[str, ...] = (
    "x86_64_sse41_compress_in_place_cet",
    "x86_64_avx512_compress_in_place_cet",
    "x86_64_avx2_output8",
    "x86_64_avx512_output16",
    "x86_64_sse41_root32_cet",
    "x86_64_avx2_root32_cet",
    "x86_64_avx512_root32_cet",
    "x86_64_sse41_chunk_root_cet",
    "x86_64_avx2_chunk_root_cet",
    "x86_64_avx512_chunk_root_cet",
)

X86_DARWIN_RLIB_KERNELS: tuple[str, ...] = (
    "x86_64_sse41_compress_in_place_cet",
    "x86_64_avx512_compress_in_place_cet",
    "x86_64_sse41_root32_cet",
    "x86_64_avx2_root32_cet",
    "x86_64_avx512_root32_cet",
    "x86_64_sse41_chunk_root_cet",
    "x86_64_avx2_chunk_root_cet",
    "x86_64_avx512_chunk_root_cet",
)

DISTINCT_ENTRY_POINTS = len(ARM64_RLIB_KERNELS) + len(X86_RLIB_KERNELS)

# Distinct byte signatures used solely for 1-bit planted-fault negative controls.
# Each signature uniquely locates a verified instruction inside the built `.rlib`
# so mutating a single bit must cause `hexproof` to reject the archive (exit != 0).
_ARM64_SVL_LANES_SIG = bytes.fromhex("2058bf0400fc42d3c0035fd6")  # rdsvl x0, #1; lsr x0, x0, #2; ret
_X86_AVX512_CR_CET_SIG = bytes.fromhex(
    "f30f1efac5f81006c5f8104e104989c949c1e9104181e1ff000000"
    "4989ca49c1ea084181e2ff00000049bb67e6096a"
)

ENV_STRIP_EXACT = frozenset({
    "RUSTFLAGS",
    "RUSTC",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "RUSTC_BOOTSTRAP",
    "CC",
    "CFLAGS",
    "AR",
    "CRATE_CC_NO_DEFAULTS",
    "LEAN_PATH",
    "LEAN_SRC_PATH",
    "LEAN_SYSROOT",
})
ENV_STRIP_PREFIXES = (
    "CARGO_PROFILE_",
    "CARGO_BUILD_RUST",
    "CARGO_ENCODED_RUST",
    "CARGO_TARGET_",
    "CARGO_UNSTABLE_",
    "CC_",
    "CFLAGS_",
    "AR_",
    "TARGET_CC",
    "TARGET_CFLAGS",
    "TARGET_AR",
)

_PASS_LINE_RE = re.compile(r"^PASS \[([A-Za-z0-9_]+)\] ")
_FAIL_LINE_RE = re.compile(r"^FAIL \[([A-Za-z0-9_]+)\]")


def default_toolchain_dir() -> Path:
    return Path.home() / ".cache" / "blake3-servil-api-verify"


def file_sha256(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def verify_sha256(path: Path, expected: str, label: str = "") -> None:
    got = file_sha256(path)
    if got != expected:
        raise RuntimeError(
            f"SHA-256 mismatch for {label or path.name}: expected {expected}, got {got}"
        )


def download_verified(url: str, dest: Path, expected_sha256: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        try:
            verify_sha256(dest, expected_sha256, dest.name)
            return dest
        except RuntimeError:
            dest.unlink()
    part = dest.with_name(f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.part")
    try:
        subprocess.run(
            [
                "curl",
                "-fsSL",
                "--proto",
                "=https",
                "--tlsv1.2",
                "--connect-timeout",
                "30",
                "--max-time",
                "600",
                "--retry",
                "3",
                "-o",
                str(part),
                url,
            ],
            check=True,
        )
        verify_sha256(part, expected_sha256, url)
        part.replace(dest)
        return dest
    except BaseException:
        if part.exists():
            part.unlink()
        raise


def safe_extract_tar_gz(archive: Path, dest_dir: Path) -> Path:
    """Extract a GitHub source tarball safely: allowlist regular files and dirs only."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_real = dest_dir.resolve()
    top_dirs: set[str] = set()
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            if not (m.isreg() or m.isdir()):
                raise RuntimeError(f"refusing non-regular tar member in {archive.name}: {m.name}")
            parts = Path(m.name).parts
            if not parts or parts[0] in ("/", "\\") or ".." in parts:
                raise RuntimeError(f"refusing unsafe tar path in {archive.name}: {m.name}")
            target = (dest_real / m.name).resolve()
            if target != dest_real and dest_real not in target.parents:
                raise RuntimeError(f"tar member escapes destination: {m.name}")
            top_dirs.add(parts[0])
        if len(top_dirs) != 1:
            raise RuntimeError(f"expected single top-level directory in {archive.name}, found {sorted(top_dirs)}")
        extract_kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tf.extractall(dest_real, members=members, **extract_kw)
    top = dest_real / next(iter(top_dirs))
    if not top.is_dir():
        raise RuntimeError(f"expected top-level directory in {archive.name}, got non-directory: {top}")
    return top


def resolve_hexproof_dir(hexproof_dir: Path | None, toolchain_dir: Path) -> Path:
    if hexproof_dir is not None:
        resolved = hexproof_dir.resolve()
        if not (resolved / "verify.sh").is_file() or not (resolved / "lakefile.toml").is_file():
            raise RuntimeError(f"--hexproof-dir does not look like a Hexproof checkout: {resolved}")
        return resolved
    cache_root = toolchain_dir / "hexproof"
    extracted = cache_root / f"hexproof-{HEXPROOF_COMMIT}"
    if (
        not extracted.is_symlink()
        and extracted.is_dir()
        and (extracted / "verify.sh").is_file()
        and (extracted / "lakefile.toml").is_file()
    ):
        return extracted
    tarball = cache_root / f"hexproof-{HEXPROOF_COMMIT}.tar.gz"
    download_verified(HEXPROOF_ARCHIVE_URL, tarball, HEXPROOF_ARCHIVE_SHA256)
    stage = cache_root / f".stage-{HEXPROOF_COMMIT}-{os.getpid()}-{secrets.token_hex(4)}"
    if stage.exists():
        shutil.rmtree(stage)
    try:
        unpacked = safe_extract_tar_gz(tarball, stage)
        if not (unpacked / "verify.sh").is_file() or not (unpacked / "lakefile.toml").is_file():
            raise RuntimeError(f"extracted archive missing verify.sh or lakefile.toml: {unpacked}")
        if extracted.is_symlink() or extracted.is_file():
            extracted.unlink()
        elif extracted.is_dir():
            shutil.rmtree(extracted)
        unpacked.replace(extracted)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return extracted


def _is_pinned_lean_bin(cand: Path) -> bool:
    for tool in ("lean", "lake", "leanchecker", "leanchecker-paranoid"):
        if not (cand / tool).is_file():
            return False
    try:
        proc = subprocess.run(
            [str(cand / "lean"), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return (
        proc.returncode == 0
        and re.search(rf"\bversion {re.escape(LEAN_VERSION)}(?=[,\s)])", proc.stdout) is not None
    )


def find_lean_bin(toolchain_dir: Path) -> Path | None:
    cached = toolchain_dir / f"lean-{LEAN_VERSION}" / "bin"
    if _is_pinned_lean_bin(cached):
        return cached
    lake = shutil.which("lake")
    if lake:
        cand = Path(lake).resolve().parent
        if _is_pinned_lean_bin(cand):
            return cand
    return None


def ensure_rust_targets(targets: list[str], *, json_mode: bool = False) -> None:
    """Verify pinned Rust nightly and required cross targets are installed (install via rustup if absent)."""
    out_stream = sys.stderr if json_mode else None
    tc_proc = subprocess.run(["rustup", "toolchain", "list"], capture_output=True, text=True)
    if tc_proc.returncode != 0:
        raise RuntimeError(f"`rustup toolchain list` failed: {tc_proc.stderr.strip()}")
    if RUST_TOOLCHAIN not in tc_proc.stdout:
        subprocess.run(
            ["rustup", "toolchain", "install", RUST_TOOLCHAIN, "--profile", "minimal"],
            stdout=out_stream,
            check=True,
        )
    tgt_proc = subprocess.run(
        ["rustup", "target", "list", "--toolchain", RUST_TOOLCHAIN, "--installed"],
        capture_output=True,
        text=True,
    )
    if tgt_proc.returncode != 0:
        raise RuntimeError(f"`rustup target list` failed: {tgt_proc.stderr.strip()}")
    installed = {ln.strip() for ln in tgt_proc.stdout.splitlines() if ln.strip()}
    missing = [t for t in targets if t not in installed]
    if missing:
        subprocess.run(
            ["rustup", "target", "add", "--toolchain", RUST_TOOLCHAIN, *missing],
            stdout=out_stream,
            check=True,
        )


def ensure_lean_bin(toolchain_dir: Path, *, json_mode: bool = False) -> Path:
    found = find_lean_bin(toolchain_dir)
    if found is not None:
        return found
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(API_DIR / "run.py"),
            "--bootstrap-only",
            "--toolchain-dir",
            str(toolchain_dir),
        ],
        cwd=ROOT,
        stdout=sys.stderr if json_mode else None,
        check=True,
    )
    found = find_lean_bin(toolchain_dir)
    if found is None:
        raise RuntimeError(
            f"Lean {LEAN_VERSION} with leanchecker/leanchecker-paranoid not found in {toolchain_dir}"
        )
    return found


def clean_build_env(lean_bin: Path | None = None, *, target_dir: Path | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ENV_STRIP_EXACT and not any(k.startswith(p) for p in ENV_STRIP_PREFIXES)
    }
    env["RUSTUP_TOOLCHAIN"] = RUST_TOOLCHAIN
    env["CARGO_INCREMENTAL"] = "0"
    if target_dir is not None:
        env["CARGO_TARGET_DIR"] = str(target_dir)
    if lean_bin is not None:
        env["PATH"] = f"{lean_bin}{os.pathsep}{env.get('PATH', '')}"
    return env


def parse_core_rlib_from_cargo_json(stdout: str) -> Path:
    rlibs: list[Path] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if rec.get("reason") != "compiler-artifact":
            continue
        if rec.get("target", {}).get("name") != "blake3_servil_core":
            continue
        for fn in rec.get("filenames", ()):
            if fn.endswith(".rlib"):
                rlibs.append(Path(fn))
    if len(rlibs) != 1:
        raise RuntimeError(
            f"expected exactly 1 blake3_servil_core .rlib from cargo --message-format=json, found {len(rlibs)}: {rlibs}"
        )
    return rlibs[0]


def build_release_rlib(repo_root: Path, target: str, target_dir: Path) -> Path:
    cmd = [
        "cargo",
        "build",
        "--lib",
        "--target",
        target,
        "--offline",
        "--locked",
        "--release",
        "--message-format=json",
    ]
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        env=clean_build_env(target_dir=target_dir),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"`{' '.join(cmd)}` failed (rc={proc.returncode}):\n{proc.stderr.strip()}"
        )
    rlib = parse_core_rlib_from_cargo_json(proc.stdout)
    if not rlib.is_file():
        raise RuntimeError(f"built .rlib missing on disk: {rlib}")
    return rlib


def verify_audit_output(
    stdout: str,
    stderr: str,
    expected_kernels: tuple[str, ...],
    triple: str,
) -> list[str]:
    """Fail-closed validation of `hexproof` CLI stdout/stderr against expected kernel IDs."""
    for stream_name, text in (("stdout", stdout), ("stderr", stderr)):
        for raw in text.splitlines():
            ln = raw.strip()
            if not ln:
                continue
            if ln.startswith("FAIL") or "ERROR" in ln:
                raise RuntimeError(f"hexproof reported failure on {triple} ({stream_name}): {ln}")
    if stderr.strip():
        raise RuntimeError(f"hexproof produced unexpected stderr on {triple}: {stderr.strip()}")
    verified: list[str] = []
    seen: set[str] = set()
    for raw in stdout.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        m = _PASS_LINE_RE.match(ln)
        if not m:
            raise RuntimeError(f"unexpected hexproof output line on {triple}: {ln}")
        kid = m.group(1)
        if kid in seen:
            raise RuntimeError(f"duplicate PASS line for kernel '{kid}' on {triple}")
        seen.add(kid)
        verified.append(kid)
    expected_set = set(expected_kernels)
    if seen != expected_set or len(verified) != len(expected_kernels):
        missing = sorted(expected_set - seen)
        extra = sorted(seen - expected_set)
        raise RuntimeError(
            f"verified kernel set mismatch for {triple}: missing={missing}, unexpected={extra}"
        )
    return verified


def run_planted_fault_control(
    hexproof_bin: Path,
    flag: str,
    rlib_path: Path,
    signature: bytes,
    flip_offset: int,
    label: str,
    expected_kernel: str,
) -> dict[str, object]:
    raw = rlib_path.read_bytes()
    idx = raw.find(signature)
    if idx < 0:
        raise RuntimeError(f"control `{label}`: expected byte signature not found in {rlib_path}")
    if raw.find(signature, idx + 1) >= 0:
        raise RuntimeError(f"control `{label}`: ambiguous signature match in {rlib_path}")
    pos = idx + flip_offset
    if not (0 <= pos < len(raw)):
        raise RuntimeError(f"control `{label}`: flip offset {flip_offset} out of range")
    mutated = bytearray(raw)
    mutated[pos] ^= 0x01
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".rlib", delete=False) as tf:
            tmp_path = Path(tf.name)
            tf.write(mutated)
        proc = subprocess.run(
            [str(hexproof_bin), flag, str(tmp_path)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            raise RuntimeError(
                f"CONTROL FAILURE `{label}`: hexproof unexpectedly accepted 1-bit mutated archive!"
            )
        if proc.returncode != 1:
            raise RuntimeError(
                f"CONTROL ERROR `{label}`: expected audit-failure exit code 1, got {proc.returncode} "
                f"(signal/crash or CLI failure): {(proc.stderr or proc.stdout).strip()}"
            )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        matching_fails = [
            ln.strip()
            for ln in combined.splitlines()
            if (m := _FAIL_LINE_RE.match(ln.strip())) is not None and m.group(1) == expected_kernel
        ]
        if not matching_fails:
            raise RuntimeError(
                f"CONTROL ERROR `{label}`: exit 1 did not report `FAIL [{expected_kernel}]`: {combined.strip()}"
            )
        diag = matching_fails[0]
        if "mismatch" not in diag.lower() and "missing expected" not in diag.lower():
            raise RuntimeError(
                f"CONTROL ERROR `{label}`: failure line lacks mismatch/prefix diagnostic: {diag}"
            )
        return {
            "control": label,
            "expected_kernel": expected_kernel,
            "flag": flag,
            "byte_offset": pos,
            "rejected": True,
            "exit_code": proc.returncode,
            "diagnostic": diag,
        }
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def selected_targets(target_arg: str) -> list[tuple[str, str, tuple[str, ...]]]:
    mapping = {
        "arm64": (ARM64_TARGET, "--arm64-rlib", ARM64_RLIB_KERNELS),
        "x86-linux": (X86_LINUX_TARGET, "--x86-rlib", X86_RLIB_KERNELS),
        "x86-darwin": (X86_DARWIN_TARGET, "--x86-darwin-rlib", X86_DARWIN_RLIB_KERNELS),
    }
    if target_arg == "all":
        return [mapping["arm64"], mapping["x86-linux"]]
    if target_arg == "all-with-x86-darwin":
        return [mapping["arm64"], mapping["x86-linux"], mapping["x86-darwin"]]
    return [mapping[target_arg]]


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Run Hexproof pure-Lean 4 machine-code verification on blake3-servil-core release .rlib archives."
    )
    p.add_argument(
        "--hexproof-dir",
        type=Path,
        default=None,
        help="Use a local Hexproof checkout instead of downloading the SHA-256-pinned GitHub archive.",
    )
    p.add_argument(
        "--toolchain-dir",
        type=Path,
        default=default_toolchain_dir(),
        help="Toolchain/archive cache directory (default: ~/.cache/blake3-servil-api-verify).",
    )
    p.add_argument(
        "--target",
        choices=("all", "all-with-x86-darwin", "arm64", "x86-linux", "x86-darwin"),
        default="all",
        help="Release .rlib target(s) to build and audit (default: all = arm64 + x86-linux = 28 distinct kernels).",
    )
    p.add_argument(
        "--skip-replay",
        action="store_true",
        help="Reuse an already-built `hexproof` binary instead of re-running `./verify.sh` (hygiene + build + dual replay).",
    )
    p.add_argument(
        "--controls",
        action="store_true",
        help="Also run genuine 1-bit planted-fault negative controls on copies of the built .rlib archives.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON verification receipt to stdout.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    t0 = time.monotonic()

    using_local_dir = args.hexproof_dir is not None
    hp_dir = resolve_hexproof_dir(args.hexproof_dir, args.toolchain_dir)
    hp_bin = hp_dir / ".lake" / "build" / "bin" / "hexproof"

    replayed = False
    if args.skip_replay:
        if not hp_bin.is_file():
            raise RuntimeError(
                f"--skip-replay passed but binary is missing: {hp_bin} (run once without --skip-replay)"
            )
    else:
        lean_bin = ensure_lean_bin(args.toolchain_dir, json_mode=args.json)
        subprocess.run(
            ["bash", str(hp_dir / "verify.sh")],
            cwd=hp_dir,
            env=clean_build_env(lean_bin=lean_bin),
            stdout=sys.stderr if args.json else None,
            check=True,
        )
        if not hp_bin.is_file():
            raise RuntimeError(f"verify.sh completed but hexproof binary is missing: {hp_bin}")
        replayed = True

    targets = selected_targets(args.target)
    ensure_rust_targets([triple for triple, _, _ in targets], json_mode=args.json)

    audits: list[dict[str, object]] = []
    controls: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="blake3-hexproof-") as td:
        td_path = Path(td)
        for triple, flag, kernels in targets:
            rlib = build_release_rlib(ROOT, triple, td_path / triple)
            proc = subprocess.run(
                [str(hp_bin), flag, str(rlib)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"hexproof {flag} failed on {triple} ({rlib}):\n{proc.stdout}\n{proc.stderr}"
                )
            verified_kernels = verify_audit_output(proc.stdout, proc.stderr, kernels, triple)
            audits.append({
                "target": triple,
                "flag": flag,
                "rlib_sha256": file_sha256(rlib),
                "kernels_verified": len(verified_kernels),
                "kernels": verified_kernels,
            })
            if not args.json:
                print(f"PASS [hexproof {triple}] {len(verified_kernels)}/{len(kernels)} kernels verified bit-for-bit")
            if args.controls:
                if triple == ARM64_TARGET:
                    ctrl = run_planted_fault_control(
                        hp_bin,
                        flag,
                        rlib,
                        _ARM64_SVL_LANES_SIG,
                        4,
                        "arm64_sme2_svl_lanes_1bit",
                        "arm64_sme2_svl_lanes",
                    )
                    controls.append(ctrl)
                    if not args.json:
                        print(f"PASS [control {ctrl['control']}] 1-bit mutation rejected (rc={ctrl['exit_code']})")
                elif triple in (X86_LINUX_TARGET, X86_DARWIN_TARGET):
                    for lbl, off in (
                        (f"{triple}_endbr64_1bit", 0),
                        (f"{triple}_avx512_body_1bit", 104),
                    ):
                        ctrl = run_planted_fault_control(
                            hp_bin,
                            flag,
                            rlib,
                            _X86_AVX512_CR_CET_SIG,
                            off,
                            lbl,
                            "x86_64_avx512_chunk_root_cet",
                        )
                        controls.append(ctrl)
                        if not args.json:
                            print(f"PASS [control {ctrl['control']}] 1-bit mutation rejected (rc={ctrl['exit_code']})")

    receipt = {
        "hexproof_source": "local_dir" if using_local_dir else "pinned_archive",
        "hexproof_dir": str(hp_dir),
        "hexproof_commit": None if using_local_dir else HEXPROOF_COMMIT,
        "hexproof_archive_sha256": None if using_local_dir else HEXPROOF_ARCHIVE_SHA256,
        "lean_version": LEAN_VERSION if replayed else None,
        "rust_toolchain": RUST_TOOLCHAIN,
        "dual_replayed": replayed,
        "audits": audits,
        "controls": controls,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }
    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
