"""Tests for `tools/verify/scorecard.py` and `docs/verification-scorecard.md`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

VERIFY = Path(__file__).resolve().parent
ROOT = VERIFY.parents[1]
if str(VERIFY) not in sys.path:
    sys.path.insert(0, str(VERIFY))

import scorecard  # noqa: E402


class ScorecardTests(unittest.TestCase):
    def test_committed_scorecard_matches_live_repo(self) -> None:
        self.assertEqual(scorecard.main(['--check']), 0)

    def test_write_and_check_roundtrip_and_fail_closed_on_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / 'scorecard.md'
            # Missing output fails closed.
            self.assertEqual(scorecard.main(['--check', '--output', str(out)]), 1)
            # Writing creates an up-to-date scorecard that passes --check.
            self.assertEqual(scorecard.main(['--write', '--output', str(out)]), 0)
            self.assertEqual(scorecard.main(['--check', '--output', str(out)]), 0)
            # Even a single-character edit fails --check.
            out.write_text(out.read_text(encoding='utf-8') + '\n', encoding='utf-8')
            self.assertEqual(scorecard.main(['--check', '--output', str(out)]), 1)

    def test_cli_json_and_zero_z3_zero_clang_isolation(self) -> None:
        # Must succeed cleanly in isolated mode (`-I -B`) with truly empty PATH
        # (even on usrmerge Linux where `/bin -> /usr/bin` still contains `clang`).
        with tempfile.TemporaryDirectory() as empty_bin:
            iso_env = {'PATH': empty_bin}
            for k in ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH', 'SYSTEMROOT'):
                if k in os.environ:
                    iso_env[k] = os.environ[k]
            res = subprocess.run(
                [sys.executable, '-W', 'error', '-I', '-B', str(VERIFY / 'scorecard.py'), '--json'],
                cwd=ROOT,
                env=iso_env,
                capture_output=True,
                text=True,
                check=True,
            )
        data = json.loads(res.stdout)
        live = json.loads(json.dumps(scorecard.collect_scorecard(), sort_keys=True))
        self.assertEqual(data, live)
        # Reachable premises reflect only active guarantee.FAMILY drivers (not uncheckable x86 labels).
        self.assertEqual(data['layer2']['active_guarantee_families'], ['check.py (aarch64)'])
        with scorecard._with_isolated_import_env(stub_z3_if_missing=False):
            api_run = scorecard.import_module('run')
            run_flags = api_run.cli_flags()
        self.assertIn('--arm-chunk', run_flags)
        self.assertNotIn('--x86-chunk', run_flags)
        self.assertNotIn('-h', run_flags)
        self.assertNotIn('--help', run_flags)
        self.assertEqual(
            data['layer3']['drivers_total'],
            len(list(VERIFY.glob('prove_*.py'))),
        )
        self.assertGreater(len(data['layer3']['thumb_proved']), 0)
        self.assertEqual(len(data['layer3']['thumb_proved']), len(data['layer3']['thumb_exported']))
        self.assertEqual(data['layer4']['driver'], 'tools/verify/hexproof.py')
        self.assertEqual(
            data['layer4']['distinct_entry_points'],
            data['layer4']['arm64_rlib_kernels'] + data['layer4']['x86_linux_rlib_kernels'],
        )

    def test_fails_closed_on_unregistered_prove_driver(self) -> None:
        real_glob = Path.glob

        def fake_glob(self_path: Path, pattern: str):
            found = list(real_glob(self_path, pattern))
            if self_path == scorecard.VERIFY_DIR and pattern == 'prove_*.py':
                found.append(self_path / 'prove_mystery_isa.py')
            return found

        with mock.patch.object(Path, 'glob', fake_glob):
            with self.assertRaisesRegex(RuntimeError, 'unregistered.*prove_mystery_isa'):
                scorecard.collect_scorecard()

    def test_derived_collectors_detect_mutations(self) -> None:
        import types

        # 1. prove_output_aarch64 SME2, NEON, AND dropped induction changes
        mut_a64 = types.SimpleNamespace(
            TODO=(
                *(('sme2', g) for g in (7, 6, 5, 4, 3, 2, 1, 0)),
                *(('neon', g) for g in range(8, 0, -1)),
                ('controls', 0),
            )
        )
        tot, n_grps, s_grps, has_ind, has_ctrls = scorecard._collect_output_aarch64_spec(mut_a64)
        self.assertFalse(has_ind)
        self.assertTrue(has_ctrls)
        self.assertEqual(n_grps, [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(s_grps, [0, 1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(tot, 8 + 8)

        # 2. prove_riscv VLEN/vl change, VLEN gap (128 + 512 -> 256 open), parametric drop, and scalar removal
        mut_rv = types.SimpleNamespace(
            HAS_SCALAR=False,
            VLENB_VLENS=(128, 256, 512),
            HAS_SYMBOLIC_VLENB=True,
            RVV_KERNELS=('blake3_servil_compress_rvv_zve32x', 'blake3_servil_compress_rvv_zvkb'),
            RVV_CASES=((128, 3), (128, 4), (512, 16)),
            RVV_PARAMETRIC_VLS=(),
        )
        rv = scorecard._collect_riscv_spec(mut_rv)
        self.assertFalse(rv['has_scalar'])
        self.assertFalse(rv['parametric_vlen_ge512'])
        self.assertEqual(rv['proved_by_vlen'], {128: [3, 4], 512: [16]})
        self.assertIn(256, rv['open_by_vlen'])
        self.assertEqual(rv['open_by_vlen'][256], [2, 3, 4, 5, 6, 7, 8])

        # 3. prove_thumb detects dropped MVE symbol & control
        with scorecard._with_isolated_import_env(stub_z3_if_missing=True):
            live_thumb = scorecard.import_module('prove_thumb')
            all_syms = tuple(live_thumb.PROVED_SYMBOLS)
        for drop_sym in ('blake3_servil_compress4_mve', 'blake3_servil_compress4_w12_mve'):
            mut_th = types.SimpleNamespace(
                PROVED_SYMBOLS=tuple(s for s in all_syms if s != drop_sym),
                HAS_CONTROL=False,
            )
            proved, exported, has_ctrl = scorecard._collect_thumb_spec(mut_th)
            self.assertFalse(has_ctrl)
            self.assertEqual(len(proved), len(exported) - 1)
            self.assertIn(drop_sym, set(exported) - set(proved))

        # 4. prove_output8 control removal detected
        mut_o8 = types.SimpleNamespace(CASES=('positive', 'wrong flags', 'wrong CV word', 'block overread'))
        self.assertEqual(scorecard._count_output_x86_controls(mut_o8), 3)

        # 5. _MatchAll discovers newly added SME2 target names automatically
        fake_sme2 = [('chunks', 1, 0), ('new_target_a', 1, None), ('new_target_b', 2, None)]
        m = scorecard._MatchAll()
        self.assertTrue(bool(m))
        self.assertEqual([c for c in fake_sme2 if c[0] in m], fake_sme2)

    def test_in_process_isolation_preserves_path_reclimit_and_stdlib(self) -> None:
        # Repeat collect_scorecard() across calls; verify zero sys.path growth,
        # stable recursion limit across repeated calls, and full restoration under stub mode.
        before_path = list(sys.path)
        scorecard.collect_scorecard()
        after_first_rec = sys.getrecursionlimit()
        scorecard.collect_scorecard()
        self.assertEqual(sys.path, before_path)
        self.assertEqual(sys.getrecursionlimit(), after_first_rec)

        saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == 'z3' or k.startswith('z3.')}
        saved_local = {
            k: sys.modules.pop(k)
            for k in list(sys.modules)
            if k in ('prove_hybrid', 'prove_sme2', 'prove_x86', 'prove_x86_loop', 'prove_output_aarch64', 'aarch64', 'x86', 'terms', 'canon')
        }
        saved_fractions = sys.modules.pop('fractions', None)
        try:
            self.assertNotIn('fractions', sys.modules)
            stub_before_rec = sys.getrecursionlimit()
            real_import = scorecard.import_module

            def block_z3(name: str, *args, **kwargs):
                if name == 'z3' or name.startswith('z3.'):
                    raise ImportError('simulated missing z3')
                return real_import(name, *args, **kwargs)

            with mock.patch.object(scorecard, 'import_module', side_effect=block_z3):
                with scorecard._with_isolated_import_env(stub_z3_if_missing=True):
                    self.assertIn('z3', sys.modules)
                    import importlib
                    ph = importlib.import_module('prove_hybrid')
                    self.assertGreater(len(ph.cases(set())), 500)
                    # Stdlib module imported under stub must NOT be evicted.
                    importlib.import_module('fractions')
            self.assertNotIn('z3', sys.modules)
            self.assertNotIn('prove_hybrid', sys.modules)
            self.assertIn('fractions', sys.modules)
            self.assertEqual(sys.path, before_path)
            self.assertEqual(sys.getrecursionlimit(), stub_before_rec)
        finally:
            if saved_fractions is None:
                sys.modules.pop('fractions', None)
            else:
                sys.modules['fractions'] = saved_fractions
            sys.modules.update(saved)
            sys.modules.update(saved_local)

    def test_fail_closed_zero_match_and_data_validation_edge_cases(self) -> None:
        import types

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 1. _count_provers fails closed on missing/empty PROVERS, control entries, duplicates, or omitted provers.
            def prove_a():
                pass

            def prove_b():
                pass

            def prove_b_control():
                pass

            prove_a.__module__ = 'fake_driver'
            prove_b.__module__ = 'fake_driver'
            prove_b_control.__module__ = 'fake_driver'

            empty_mod = types.ModuleType('fake_driver')
            empty_mod.prove_a = prove_a
            empty_mod.PROVERS = ()
            with self.assertRaisesRegex(RuntimeError, 'missing non-empty PROVERS'):
                scorecard._count_provers(empty_mod)

            omitted_mod = types.ModuleType('fake_driver')
            omitted_mod.prove_a = prove_a
            omitted_mod.prove_b = prove_b
            omitted_mod.PROVERS = (prove_a,)
            with self.assertRaisesRegex(RuntimeError, 'omits defined prover'):
                scorecard._count_provers(omitted_mod)

            ctrl_mod = types.ModuleType('fake_driver')
            ctrl_mod.prove_b_control = prove_b_control
            ctrl_mod.PROVERS = (prove_b_control,)
            with self.assertRaisesRegex(RuntimeError, 'invalid prover entry'):
                scorecard._count_provers(ctrl_mod)

            dup_mod = types.ModuleType('fake_driver')
            dup_mod.prove_a = prove_a
            dup_mod.PROVERS = (prove_a, prove_a)
            with self.assertRaisesRegex(RuntimeError, 'duplicate prover'):
                scorecard._count_provers(dup_mod)

            good_mod = types.ModuleType('fake_driver')
            good_mod.prove_a = prove_a
            good_mod.prove_b = prove_b
            good_mod.prove_b_control = prove_b_control
            good_mod.PROVERS = (prove_a, prove_b)
            self.assertEqual(scorecard._count_provers(good_mod), 2)

            # 2. _collect_riscv_spec fails closed on empty VLENB_VLENS or missing RVV kernels/cases.
            with self.assertRaisesRegex(RuntimeError, 'VLENB_VLENS is empty'):
                scorecard._collect_riscv_spec(types.SimpleNamespace(VLENB_VLENS=(), RVV_KERNELS=('k',), RVV_CASES=((128, 4),)))
            with self.assertRaisesRegex(RuntimeError, 'RVV_KERNELS or RVV_CASES'):
                scorecard._collect_riscv_spec(types.SimpleNamespace(VLENB_VLENS=(128,), RVV_KERNELS=(), RVV_CASES=()))

            # 3. _collect_thumb_spec fails closed on empty PROVED_SYMBOLS or unexported symbol names.
            with self.assertRaisesRegex(RuntimeError, 'PROVED_SYMBOLS is missing or empty'):
                scorecard._collect_thumb_spec(types.SimpleNamespace(PROVED_SYMBOLS=(), HAS_CONTROL=True))
            with self.assertRaisesRegex(RuntimeError, 'unexported symbol'):
                scorecard._collect_thumb_spec(types.SimpleNamespace(PROVED_SYMBOLS=('blake3_servil_nonexistent_sym',), HAS_CONTROL=True))

            # 4. _collect_output_aarch64_spec & _count_output_x86_controls fail closed on missing/invalid/duplicate data.
            with self.assertRaisesRegex(RuntimeError, 'missing non-empty TODO'):
                scorecard._collect_output_aarch64_spec(types.SimpleNamespace(TODO=()))
            with self.assertRaisesRegex(RuntimeError, 'unknown kind'):
                scorecard._collect_output_aarch64_spec(
                    types.SimpleNamespace(TODO=(('sme2', 0), ('neon', 0), ('mystery', 1)))
                )
            with self.assertRaisesRegex(RuntimeError, 'duplicate group count'):
                scorecard._collect_output_aarch64_spec(
                    types.SimpleNamespace(TODO=(('sme2', 0), ('sme2', 0), ('neon', 0)))
                )
            with self.assertRaisesRegex(RuntimeError, 'missing CASES'):
                scorecard._count_output_x86_controls(types.SimpleNamespace(CASES=('only_fault',)))

            # 5. _count_asm_files ignores headers referencing nonexistent generator scripts and fails on empty dir;
            # _collect_c2sp_theorems fails closed on missing/empty/duplicate THEOREMS.
            fake_root = d / 'fake_repo'
            (fake_root / 'c').mkdir(parents=True)
            (fake_root / 'tools').mkdir()
            (fake_root / 'tools' / 'gen_real.py').write_text('# real\n', encoding='utf-8')
            (fake_root / 'c' / 'a.S').write_text('// Generated by tools/gen_real.py\n', encoding='utf-8')
            (fake_root / 'c' / 'b.S').write_text('// Generated by tools/gen_nonexistent.py\n', encoding='utf-8')
            with mock.patch.object(scorecard, 'ROOT', fake_root):
                self.assertEqual(scorecard._count_asm_files(), (2, 1))
                with self.assertRaisesRegex(RuntimeError, 'no exported Cortex-M symbols'):
                    scorecard._collect_thumb_spec(types.SimpleNamespace(PROVED_SYMBOLS=('x',), HAS_CONTROL=True))
            empty_root = d / 'empty_repo'
            (empty_root / 'c').mkdir(parents=True)
            (empty_root / 'c2sp' / 'BLAKE3').mkdir(parents=True)
            (empty_root / 'c2sp' / 'BLAKE3' / 'lean-toolchain').write_text('leanprover/lean4:v4.36.0\n', encoding='utf-8')
            (empty_root / 'c2sp' / 'BLAKE3' / 'check.py').write_text('THEOREMS = ()\n', encoding='utf-8')
            with mock.patch.object(scorecard, 'ROOT', empty_root):
                with self.assertRaisesRegex(RuntimeError, 'no assembly files'):
                    scorecard._count_asm_files()
                with self.assertRaisesRegex(RuntimeError, 'missing non-empty THEOREMS'):
                    scorecard._collect_c2sp_theorems()
            (empty_root / 'c2sp' / 'BLAKE3' / 'check.py').write_text('THEOREMS = ("a", "a")\n', encoding='utf-8')
            with mock.patch.object(scorecard, 'ROOT', empty_root):
                with self.assertRaisesRegex(RuntimeError, 'duplicate entries'):
                    scorecard._collect_c2sp_theorems()

            # 6. No `import ast` or `_strip_lean_comments` hand-rolled parsing remains in scorecard.py.
            sc_src = (VERIFY / 'scorecard.py').read_text(encoding='utf-8')
            self.assertNotIn('import ast', sc_src)
            self.assertNotIn('_strip_lean_comments', sc_src)

            # 7. Active guarantee.FAMILY empty-match fails closed.
            real_import = scorecard.import_module
            class _EmptyGuarantee:
                FAMILY = {'nonexistent_driver.py': 'aarch64'}
            def fake_import(name: str, *args, **kwargs):
                if name == 'guarantee':
                    return _EmptyGuarantee
                return real_import(name, *args, **kwargs)
            with mock.patch.object(scorecard, 'import_module', side_effect=fake_import):
                with self.assertRaisesRegex(RuntimeError, 'no active guarantee.FAMILY'):
                    scorecard.collect_scorecard()

    def test_rendered_scorecard_separates_guarantee_family_from_standalone_suites(self) -> None:
        data = scorecard.collect_scorecard()
        md = scorecard.render_markdown(data)
        l2 = data['layer2']
        family_claims = sum(
            row['claims']
            for row in l2['suites']
            if any(row['driver'].endswith('/' + f.split(' ')[0]) for f in l2['active_guarantee_families'])
        )
        other_suites = l2['total_suites'] - len(l2['active_guarantee_families'])
        other_claims = l2['total_claims'] - family_claims
        self.assertGreater(family_claims, 0)
        self.assertGreater(other_claims, 0)
        self.assertIn(f'**{family_claims}/{l2["total_claims"]}** claims', md)
        self.assertIn(f'remaining **{other_suites}** suites (**{other_claims}/{l2["total_claims"]}** claims)', md)
        self.assertIn('`tools/verify/api/run.py --suite all --arm-chunk`', md)
        self.assertIn('Standard-library hypotheses (`std`)', md)

        # Unmatched active guarantee family label must fail closed in render_markdown.
        bad = json.loads(json.dumps(data))
        bad['layer2']['active_guarantee_families'] = ['missing_driver.py (aarch64)']
        with self.assertRaisesRegex(RuntimeError, 'matched 0 Layer 2 suite rows'):
            scorecard.render_markdown(bad)

        # Duplicate active guarantee family match must fail closed too.
        dup = json.loads(json.dumps(data))
        dup['layer2']['active_guarantee_families'] = dup['layer2']['active_guarantee_families'] * 2
        with self.assertRaisesRegex(RuntimeError, 'duplicate active guarantee family match'):
            scorecard.render_markdown(dup)


if __name__ == '__main__':
    unittest.main()
