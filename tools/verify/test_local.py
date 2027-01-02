#!/usr/bin/env python3
"""Unit tests for tools/verify/local.py (local formal-verification CLI & doctor)."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

VERIFY_DIR = Path(__file__).resolve().parent
if str(VERIFY_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFY_DIR))
import local as verify_local


def _fake_env(
    *,
    os_name: str = 'Linux',
    arch: str = 'x86_64',
    ram_gib: float = 32.0,
    z3_ok: bool = True,
    z3_iso: bool = True,
    z3_ver: str | None = '5.4.1',
    lean_ok: bool = True,
    replay_ok: bool = True,
    rustup_ok: bool = True,
    missing_mir_targets: list[str] | None = None,
    curl_ok: bool = True,
    clang_ok: bool = True,
    clang_lean: bool = False,
    clang_targets: dict[str, bool] | None = None,
    aarch64_cc: str | None = '/usr/bin/aarch64-linux-gnu-gcc',
    objdump: str | None = '/usr/bin/llvm-objdump',
    ld_lld: str | None = '/usr/bin/ld.lld',
) -> dict:
    return {
        'host': {
            'os': os_name,
            'arch': arch,
            'api_host_supported': verify_local._norm_host_key(os_name, arch) in verify_local.SUPPORTED_API_HOSTS,
            'cpus': 12,
            'ram_gib': ram_gib,
        },
        'python': {'executable': sys.executable, 'version': '3.14.10', 'ok': True},
        'z3': {'version': z3_ver, 'ok': z3_ok, 'isolated_ok': z3_iso, 'min_required': '4.15.0'},
        'lean': {
            'bin_dir': '/opt/lean/bin' if lean_ok else None,
            'replay_bin_dir': '/opt/lean-replay/bin' if replay_ok else None,
            'version': 'Lean 4.36.0' if lean_ok else None,
            'ok': lean_ok,
            'replay_ok': replay_ok,
        },
        'rust': {
            'rustup_ok': rustup_ok,
            'cargo_ok': rustup_ok,
            'pinned_nightly': verify_local.PINNED_NIGHTLY,
            'pinned_nightly_installed': rustup_ok,
            'missing_mir_targets': list(missing_mir_targets or ()),
        },
        'api_tools': {'curl': '/usr/bin/curl' if curl_ok else None, 'zstd': '/usr/bin/zstd'},
        'llvm': {
            'clang': '/opt/lean/bin/clang' if clang_lean else ('/usr/bin/clang' if clang_ok else None),
            'clang_version': 'clang 21.0.0' if (clang_ok or clang_lean) else None,
            'clang_ok': clang_ok and not clang_lean,
            'clang_is_lean_bundled': clang_lean,
            'clang_targets': clang_targets if clang_targets is not None else {'aarch64': True, 'x86': True, 'riscv': True, 'thumb': True},
            'aarch64_cc': aarch64_cc,
            'llvm_objdump': objdump,
            'ld_lld': ld_lld,
            'prepend_dirs': ['/opt/homebrew/opt/llvm/bin'],
            'extra_dirs': ['/opt/llvm/bin'],
        },
        'optional': {'qemu_riscv64': '/usr/bin/qemu-riscv64', 'qemu_system_arm': None},
    }


class LocalFormalVerifyTests(unittest.TestCase):
    def test_doctor_fail_closed_checks_and_ram_guidance(self) -> None:
        ok, errs, warns = verify_local.evaluate_doctor(_fake_env(ram_gib=32.0), profile='full')
        self.assertTrue(ok, errs)
        self.assertEqual(warns, [])

        # 16 GiB RAM warns on BOTH full AND --x86-representative (which still runs all 55 wide cases),
        # and clears ONLY under --x86-no-wide.
        ok16, errs16, warns16 = verify_local.evaluate_doctor(_fake_env(ram_gib=16.0), profile='kernels', x86_representative=True)
        self.assertTrue(ok16, errs16)
        self.assertTrue(any('--x86-no-wide' in w for w in warns16))
        _, _, warns_nw = verify_local.evaluate_doctor(_fake_env(ram_gib=16.0), profile='kernels', x86_no_wide=True)
        self.assertEqual(warns_nw, [])

        # Bare elan without leanexport/leanchecker-paranoid fails closed on `fast`.
        ok_rep, errs_rep, _ = verify_local.evaluate_doctor(_fake_env(replay_ok=False), profile='fast')
        self.assertFalse(ok_rep)
        self.assertTrue(any('leanexport' in e for e in errs_rep))

        # Missing MIR rustup targets fails closed unless --install-targets or --no-mir is passed.
        ok_mir, errs_mir, _ = verify_local.evaluate_doctor(_fake_env(missing_mir_targets=['riscv64gc-unknown-none-elf']), profile='fast')
        self.assertFalse(ok_mir)
        self.assertTrue(any('--install-targets' in e for e in errs_mir))
        self.assertTrue(verify_local.evaluate_doctor(_fake_env(missing_mir_targets=['riscv64gc-unknown-none-elf']), profile='fast', install_targets=True)[0])
        self.assertTrue(verify_local.evaluate_doctor(_fake_env(rustup_ok=False), profile='fast', include_mir=False)[0])

        # Non-isolated Z3 fails closed on `api` unless --no-arm-chunk is explicitly passed (zero silent skips).
        ok_iso, errs_iso, _ = verify_local.evaluate_doctor(_fake_env(z3_ok=True, z3_iso=False), profile='api')
        self.assertFalse(ok_iso)
        self.assertTrue(any('--no-arm-chunk' in e for e in errs_iso))
        self.assertTrue(verify_local.evaluate_doctor(_fake_env(z3_ok=True, z3_iso=False), profile='api', no_arm_chunk=True)[0])

        # Unsupported API host (Intel macOS) and missing curl fail closed on `api`.
        ok_ih, errs_ih, _ = verify_local.evaluate_doctor(_fake_env(os_name='Darwin', arch='x86_64'), profile='api')
        self.assertFalse(ok_ih)
        self.assertTrue(any('no pinned Aeneas/Lean' in e for e in errs_ih))
        ok_cu, errs_cu, _ = verify_local.evaluate_doctor(_fake_env(curl_ok=False), profile='api')
        self.assertFalse(ok_cu)
        self.assertTrue(any('`curl`' in e for e in errs_cu))

        # Lean-bundled clang and Apple Clang missing RISC-V backend fail closed.
        self.assertFalse(verify_local.evaluate_doctor(_fake_env(clang_lean=True), profile='kernels')[0])
        apple_targets = {'aarch64': True, 'x86': True, 'riscv': False, 'thumb': True}
        self.assertFalse(verify_local.evaluate_doctor(_fake_env(clang_targets=apple_targets), profile='kernels', isa='riscv')[0])
        self.assertTrue(verify_local.evaluate_doctor(_fake_env(clang_targets=apple_targets), profile='kernels', isa='aarch64')[0])

        # --darwin-kernels is rejected on Linux; required on macOS for AArch64/x86; mutants/cross-check rejected on macOS.
        self.assertFalse(verify_local.evaluate_doctor(_fake_env(os_name='Linux'), profile='kernels', darwin_kernels=True)[0])
        self.assertFalse(verify_local.evaluate_doctor(_fake_env(os_name='Darwin', arch='arm64'), profile='kernels', isa='aarch64')[0])
        self.assertTrue(verify_local.evaluate_doctor(_fake_env(os_name='Darwin', arch='arm64'), profile='kernels', isa='aarch64', darwin_kernels=True)[0])
        self.assertFalse(verify_local.evaluate_doctor(_fake_env(os_name='Darwin', arch='arm64'), profile='kernels', isa='aarch64', darwin_kernels=True, mutants=True)[0])
        self.assertFalse(verify_local.evaluate_doctor(_fake_env(os_name='Darwin', arch='arm64'), profile='kernels', isa='aarch64', darwin_kernels=True, cross_check=True)[0])

    def test_build_plan_profiles_darwin_sme2_and_non_wide_x86(self) -> None:
        env = _fake_env()
        full_steps, _ = verify_local.build_plan(env, profile='full', mutants=True, cross_check=True)
        # Strictly formal verification: every step is under c2sp/, spec/lean/, tools/unsafe_reasons.py, or tools/verify/.
        for s in full_steps:
            self.assertEqual(s.cmd[0], sys.executable)
            joined = ' '.join(s.cmd)
            self.assertNotIn('nextest', joined)
            self.assertNotIn('cargo', joined)
            self.assertNotIn('release', joined)
            self.assertNotIn('long-proofs.sh', joined)

        # On macOS, --darwin-kernels keeps SME2 (all 11 targets) and runs all 442 non-wide x86 cases (`sse41 avx2 avx512 partial`).
        dk_arm, arm_skips = verify_local.build_plan(_fake_env(os_name='Darwin', arch='arm64'), profile='kernels', isa='aarch64', darwin_kernels=True)
        self.assertEqual([s.step_id for s in dk_arm], ['z3-aarch64-packed', 'z3-aarch64-output', 'z3-aarch64-sme2'])
        self.assertIn('x2_every', dk_arm[2].cmd)
        self.assertTrue(any('z3-aarch64-hybrid' in sk for sk in arm_skips))

        dk_x86, x86_skips = verify_local.build_plan(_fake_env(os_name='Darwin', arch='arm64'), profile='kernels', isa='x86', darwin_kernels=True)
        # Explicitly assert all 4 non-wide x86 tokens (covers zen5_scalar, root32, xof, compress, hash_many, xof_many, chunk_root, partial = 442 cases).
        self.assertEqual(dk_x86[0].cmd[2:], ('sse41', 'avx2', 'avx512', 'partial'))
        self.assertTrue(any('55 wide' in sk for sk in x86_skips))
        _, rep_skips = verify_local.build_plan(env, profile='kernels', isa='x86', x86_representative=True)
        self.assertTrue(any('--x86-representative' in sk for sk in rep_skips))

        # `--mutants` on x86-64 Linux without an AArch64 assembler fails closed even under `--isa x86`.
        self.assertFalse(verify_local.evaluate_doctor(_fake_env(aarch64_cc=None), profile='kernels', isa='x86', mutants=True)[0])

        # --cross-check emits explicit skip notices for missing QEMU rather than silently dropping them.
        rv_steps, rv_skips = verify_local.build_plan(env, profile='kernels', isa='thumb', cross_check=True)
        self.assertEqual([s.step_id for s in rv_steps], ['z3-thumb'])
        self.assertTrue(any('cross-check-thumb skipped' in sk for sk in rv_skips))

    def test_step_env_isolates_lean_and_prepends_homebrew_llvm(self) -> None:
        env = _fake_env()
        lean_env = verify_local._step_env(env, 'lean')
        llvm_env = verify_local._step_env(env, 'llvm')
        self.assertIn('/opt/lean/bin', lean_env['PATH'])
        self.assertIn('/opt/lean-replay/bin', lean_env['PATH'])
        self.assertNotIn('/opt/lean/bin', llvm_env['PATH'])
        self.assertTrue(llvm_env['PATH'].startswith('/opt/homebrew/opt/llvm/bin'))

    def test_log_dir_safety_main_cli_and_emit_drift(self) -> None:
        env = _fake_env()
        step = verify_local.Step('ok-step', 'fast', 'ok', ('true',))
        # Rejects paths inside checkout (including REAL case-mismatched paths on case-insensitive volumes
        # such as macOS APFS, without mocking os.path.normcase).
        self.assertTrue(verify_local._is_within_root(verify_local.ROOT / 'tmp-bad', verify_local.ROOT))
        upper_root = Path(str(verify_local.ROOT).upper())
        if upper_root.exists():
            self.assertTrue(verify_local._is_within_root(upper_root / 'tmp-case' / 'nested', verify_local.ROOT))
            self.assertFalse(verify_local._is_within_root(upper_root.parent / (upper_root.name + '-sibling') / 'logs', verify_local.ROOT))

        # `main()` rejects mismatched & conflicting flags cleanly with exit 2 (including under `--list`).
        with patch.object(verify_local, 'probe_environment', return_value=env):
            for bad_argv in (
                ['--profile', 'fast', '--isa', 'x86'],
                ['--profile', 'kernels', '--list', '--x86-representative', '--x86-no-wide'],
                ['--profile', 'kernels', '--list', '--darwin-kernels'],
            ):
                buf_err = StringIO()
                with redirect_stderr(buf_err):
                    self.assertEqual(verify_local.main(bad_argv), 2, bad_argv)
                self.assertTrue(buf_err.getvalue().strip())

            # `_check_emit_clean` detects git-dirty tracked spec files even when before==after hashes match.
            emit_files = (verify_local.VERIFY_DIR / 'lean' / 'compress.json', verify_local.VERIFY_DIR / 'lean' / 'Generic.lean')
            with patch.object(verify_local.subprocess, 'run', return_value=subprocess.CompletedProcess(('git',), 0, stdout='tools/verify/lean/compress.json\n', stderr='')):
                self.assertEqual(
                    verify_local._check_emit_clean(emit_files, {str(p): 'same' for p in emit_files}),
                    ['tools/verify/lean/compress.json'],
                )

            buf_out = StringIO()
            with redirect_stdout(buf_out):
                rc_list = verify_local.main(['--profile', 'fast', '--list'])
            self.assertEqual(rc_list, 0)
            self.assertIn("'test_*.py'", buf_out.getvalue())

        # Emit drift check catches mutated tracked output even when subprocess exits 0 (silently captured).
        emit_step = verify_local.Step('lean-emit-sync', 'fast', 'emit', ('true',), check_emit_unchanged=True)
        with patch.object(verify_local, '_sha256_file', return_value='aaa'), \
                patch.object(verify_local, '_check_emit_clean', return_value=['tools/verify/lean/Generic.lean']), \
                patch.object(verify_local.subprocess, 'run', return_value=subprocess.CompletedProcess(('true',), 0)), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            rc = verify_local.run_plan([emit_step], env)
        self.assertEqual(rc, 1)

        # Fresh log-dir writes summary.json with planned/executed/passed/skips.
        with tempfile.TemporaryDirectory() as td:
            fresh = Path(td) / 'fresh-logs'
            with patch.object(verify_local.subprocess, 'run', return_value=subprocess.CompletedProcess(('true',), 0)), redirect_stdout(StringIO()):
                rc_ok = verify_local.run_plan([step], env, skips=['note'], log_dir=fresh)
            self.assertEqual(rc_ok, 0)
            summary = json.loads((fresh / 'summary.json').read_text(encoding='utf-8'))
            self.assertEqual((summary['planned'], summary['executed'], summary['passed'], summary['skips']), (1, 1, 1, ['note']))


    def test_find_lean_bins_prefers_cache_over_elan_respects_custom_path_and_progress(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td).resolve()
            elan_bin = fake_home / '.elan' / 'bin'
            custom_bin = fake_home / 'custom-lean' / 'bin'
            cache_old = fake_home / '.cache' / 'blake3-servil-api-verify' / 'lean-4.9.0' / 'bin'
            cache_new = fake_home / '.cache' / 'blake3-servil-api-verify' / 'lean-4.36.0' / 'bin'
            for d in (elan_bin, custom_bin, cache_old, cache_new):
                d.mkdir(parents=True)
                (d / 'lean').write_text('#!/bin/sh\n', encoding='utf-8')
                (d / 'lake').write_text('#!/bin/sh\n', encoding='utf-8')
            (elan_bin / 'elan').write_text('#!/bin/sh\n', encoding='utf-8')
            (cache_new / 'leanexport').write_text('#!/bin/sh\n', encoding='utf-8')
            (cache_new / 'leanchecker-paranoid').write_text('#!/bin/sh\n', encoding='utf-8')

            # 1. When PATH points to an `elan` proxy, prefer our offline cached bundle (and version-sort 4.36.0 > 4.9.0).
            with patch.object(verify_local.Path, 'home', return_value=fake_home), \
                    patch.dict(os.environ, {'ELAN_HOME': str(fake_home / '.elan')}), \
                    patch.object(verify_local.shutil, 'which', side_effect=lambda name, **kw: str(elan_bin / 'lean') if name == 'lean' else None):
                lean_dir, replay_dir = verify_local.find_lean_bins()
            self.assertEqual(lean_dir, cache_new)
            self.assertEqual(replay_dir, cache_new)

            # 2. When PATH points to an explicit custom non-`elan` Lean toolchain, respect it ahead of the cache.
            with patch.object(verify_local.Path, 'home', return_value=fake_home), \
                    patch.dict(os.environ, {'ELAN_HOME': str(fake_home / '.elan')}), \
                    patch.object(verify_local.shutil, 'which', side_effect=lambda name, **kw: str(custom_bin / 'lean') if name == 'lean' else None):
                lean_custom, replay_custom = verify_local.find_lean_bins()
            self.assertEqual(lean_custom, custom_bin)
            self.assertEqual(replay_custom, cache_new)

            # 3. An `elan` proxy with no installed toolchains must not invoke `lean --version` (avoids network stall).
            calls: list[list[str]] = []
            def fake_probe_empty(cmd: list[str], **_kw) -> tuple[int, str]:
                calls.append(cmd)
                if cmd[0].endswith('elan'):
                    return 0, 'no installed toolchains'
                raise AssertionError(f'unexpected proxy lean invocation: {cmd}')
            with patch.object(verify_local, '_run_probe', side_effect=fake_probe_empty):
                self.assertIsNone(verify_local._probe_lean_version(elan_bin))
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0][0].endswith('elan'))

            # 4. An `elan` proxy WITH an installed default toolchain invokes `lean --version` and returns its version.
            def fake_probe_installed(cmd: list[str], **_kw) -> tuple[int, str]:
                if cmd[0].endswith('elan'):
                    return 0, 'leanprover/lean4:v4.36.0 (default)\n'
                if cmd[0].endswith('lean'):
                    return 0, 'Lean (version 4.36.0, arm64)\n'
                raise AssertionError(f'unexpected cmd: {cmd}')
            with patch.object(verify_local, '_run_probe', side_effect=fake_probe_installed):
                self.assertEqual(verify_local._probe_lean_version(elan_bin), 'Lean (version 4.36.0, arm64)')
                self.assertEqual(verify_local._probe_lean_version(custom_bin), 'Lean (version 4.36.0, arm64)')

        # 5. Progress dots appear on stderr when progress=True, stay silent when progress=False,
        #    and `main(['--doctor'/'--list', '--json'])` keeps stdout valid JSON and stderr completely empty.
        with patch.object(verify_local, 'find_rustup_llvm_bins', return_value=[]), \
                patch.object(verify_local, 'find_lean_bins', return_value=(None, None)), \
                patch.object(verify_local, '_find_tool', return_value=None), \
                patch.object(verify_local, '_run_probe', return_value=(1, '')):
            err_on = StringIO()
            with redirect_stderr(err_on):
                verify_local.probe_environment(progress=True)
            self.assertIn('Checking local environment', err_on.getvalue())
            self.assertIn('...', err_on.getvalue())
            self.assertIn('done.', err_on.getvalue())

            err_off = StringIO()
            with redirect_stderr(err_off):
                verify_local.probe_environment(progress=False)
            self.assertEqual(err_off.getvalue(), '')

            for argv in (['--doctor', '--json'], ['--list', '--json']):
                out_j, err_j = StringIO(), StringIO()
                with redirect_stdout(out_j), redirect_stderr(err_j):
                    verify_local.main(argv)
                self.assertEqual(err_j.getvalue(), '', argv)
                parsed = json.loads(out_j.getvalue())
                self.assertEqual(parsed['profile'], 'fast')

    def test_hexproof_profile_zero_z3_zero_clang_doctor_and_plan(self) -> None:
        # Hexproof profile needs ZERO Z3 and ZERO clang/llvm-objdump/ld.lld!
        env_min = _fake_env(z3_ok=False, z3_iso=False, z3_ver=None, clang_ok=False, objdump=None, ld_lld=None)
        ok, errs, warns = verify_local.evaluate_doctor(env_min, profile='hexproof')
        self.assertTrue(ok, errs)
        self.assertEqual(warns, [])

        # Missing curl fails closed (deduplicated to a single error even when Lean replay also missing).
        env_nocurl = _fake_env(
            z3_ok=False, z3_iso=False, clang_ok=False, objdump=None, ld_lld=None,
            curl_ok=False, replay_ok=False,
        )
        ok_nc, errs_nc, _ = verify_local.evaluate_doctor(env_nocurl, profile='hexproof')
        self.assertFalse(ok_nc)
        self.assertEqual(sum(1 for e in errs_nc if '`curl` not found' in e), 1)
        env_offline_ok = _fake_env(
            z3_ok=False, z3_iso=False, clang_ok=False, objdump=None, ld_lld=None,
            curl_ok=False, replay_ok=True,
        )
        self.assertTrue(
            verify_local.evaluate_doctor(env_offline_ok, profile='hexproof', hexproof_dir=Path('/tmp/hp'))[0]
        )

        # Missing pinned nightly or missing Rust cross target fails closed in --doctor.
        env_miss_tgt = _fake_env(z3_ok=False, z3_iso=False, clang_ok=False, objdump=None, ld_lld=None)
        env_miss_tgt['rust']['missing_hexproof_targets'] = ['x86_64-unknown-linux-gnu']
        ok_mt, errs_mt, _ = verify_local.evaluate_doctor(env_miss_tgt, profile='hexproof')
        self.assertFalse(ok_mt)
        self.assertTrue(any('x86_64-unknown-linux-gnu' in e for e in errs_mt))

        env_no_nightly = _fake_env(z3_ok=False, z3_iso=False, clang_ok=False, objdump=None, ld_lld=None)
        env_no_nightly['rust']['pinned_nightly_installed'] = False
        ok_nn, errs_nn, _ = verify_local.evaluate_doctor(env_no_nightly, profile='hexproof')
        self.assertFalse(ok_nn)
        self.assertTrue(any('Pinned Rust toolchain' in e for e in errs_nn))

        # Plan invokes tools/verify/hexproof.py with --controls and --hexproof-dir when given.
        steps, skips = verify_local.build_plan(
            env_min, profile='hexproof', controls=True, hexproof_dir=Path('/tmp/hp')
        )
        self.assertEqual(skips, [])
        self.assertEqual([s.step_id for s in steps], ['hexproof-rlib'])
        self.assertIn('tools/verify/hexproof.py', steps[0].cmd)
        self.assertIn('--controls', steps[0].cmd)
        self.assertIn('--hexproof-dir', steps[0].cmd)


if __name__ == '__main__':
    unittest.main()
