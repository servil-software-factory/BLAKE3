"""Tests for `tools/verify/scorecard.py` and `docs/verification-scorecard.md`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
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
        self.assertIn('--arm-chunk', scorecard._extract_run_cli_flags(VERIFY / 'api' / 'run.py'))
        self.assertNotIn('--x86-chunk', scorecard._extract_run_cli_flags(VERIFY / 'api' / 'run.py'))
        self.assertEqual(
            data['layer3']['drivers_total'],
            len(list(VERIFY.glob('prove_*.py'))),
        )
        self.assertGreater(len(data['layer3']['thumb_proved']), 0)
        self.assertEqual(len(data['layer3']['thumb_proved']), len(data['layer3']['thumb_exported']))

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

    def test_derived_extractors_detect_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 1. prove_output_aarch64 SME2, NEON, AND dropped induction changes
            out_a64 = (VERIFY / 'prove_output_aarch64.py').read_text(encoding='utf-8')
            mut_a64 = d / 'prove_output_aarch64.py'
            mut_a64.write_text(
                out_a64
                .replace('[("sme2_every", 0)]', '[]')
                .replace('(4, 3, 2, 1, 0)', '(7, 6, 5, 4, 3, 2, 1, 0)')
                .replace('range(MAX_NEON_GROUPS, -1, -1)', 'range(8, 0, -1)'),
                encoding='utf-8',
            )
            tot, n_grps, s_grps, has_ind, has_ctrls = scorecard._extract_output_aarch64_spec(mut_a64, 16)
            self.assertFalse(has_ind)
            self.assertTrue(has_ctrls)
            self.assertEqual(n_grps, [1, 2, 3, 4, 5, 6, 7, 8])
            self.assertEqual(s_grps, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(tot, 8 + 8)

            # 2. prove_riscv VLEN/vl change, VLEN gap (128 + 512 -> 256 open), parametric drop, and scalar removal
            rv_src = (VERIFY / 'prove_riscv.py').read_text(encoding='utf-8')
            mut_rv = d / 'prove_riscv.py'
            mut_rv.write_text(
                re.sub(
                    r'cases = \[[\s\S]*?\]',
                    'cases = [(128, 3), (128, 4), (512, 16)]',
                    rv_src.replace('n = prove_compress16(obj)', 'n = 0').replace(
                        'parametric_vls = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]',
                        'parametric_vls = []',
                    ),
                    count=1,
                ),
                encoding='utf-8',
            )
            rv = scorecard._extract_riscv_spec(mut_rv)
            self.assertFalse(rv['has_scalar'])
            self.assertFalse(rv['parametric_vlen_ge512'])
            self.assertEqual(rv['proved_by_vlen'], {128: [3, 4], 512: [16]})
            self.assertIn(256, rv['open_by_vlen'])
            self.assertEqual(rv['open_by_vlen'][256], [2, 3, 4, 5, 6, 7, 8])

            # 3. prove_thumb detects dropped base MVE kernel (despite default arg in signature!) & control
            th_src = (VERIFY / 'prove_thumb.py').read_text(encoding='utf-8')
            for drop_rows, sym in [
                (
                    ('("blake3_servil_compress4_mve", 16, 8),', '("blake3_servil_compress4_mve", 16, 16),'),
                    'blake3_servil_compress4_mve',
                ),
                (('("blake3_servil_compress4_w12_mve", 12, 8),',), 'blake3_servil_compress4_w12_mve'),
            ]:
                mut_th = d / f'prove_thumb_{sym}.py'
                mut_txt = th_src.replace('    prove_mve_xof_control()\n', '    pass\n')
                for drop_row in drop_rows:
                    mut_txt = mut_txt.replace(drop_row, '')
                mut_th.write_text(mut_txt, encoding='utf-8')
                proved, exported, has_ctrl = scorecard._extract_thumb_spec(mut_th)
                self.assertFalse(has_ctrl)
                self.assertEqual(len(proved), len(exported) - 1)
                self.assertIn(sym, set(exported) - set(proved))

            # 4. prove_output8 control removal detected
            o8_src = (VERIFY / 'prove_output8.py').read_text(encoding='utf-8')
            mut_o8 = d / 'prove_output8.py'
            mut_o8.write_text(o8_src.replace(",'missing final output'", ''), encoding='utf-8')
            self.assertEqual(scorecard._extract_output_x86_controls(mut_o8), 3)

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

    def test_fail_closed_zero_match_and_parser_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 1. _count_called_provers fails closed if defined provers are never called from main().
            uncalled = d / 'prove_uncalled.py'
            uncalled.write_text('def prove_foo(): pass\ndef main(): pass\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'no prove routines called'):
                scorecard._count_called_provers(uncalled)

            # 2. _extract_run_cli_flags fails closed on empty CLI flags.
            no_flags = d / 'run_empty.py'
            no_flags.write_text('def main(): pass\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'no CLI flags parsed'):
                scorecard._extract_run_cli_flags(no_flags)

            # 3. _extract_riscv_spec fails closed if vlenb loop missing, and ignores unrelated `for name` loops.
            rv_src = (VERIFY / 'prove_riscv.py').read_text(encoding='utf-8')
            rv_no_vlenb = d / 'prove_riscv_no_vlenb.py'
            rv_no_vlenb.write_text(rv_src.replace('prove_rvv_vlenb', 'noop_vlenb'), encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'rvv_vlenb'):
                scorecard._extract_riscv_spec(rv_no_vlenb)
            rv_no_call = d / 'prove_riscv_no_call.py'
            rv_no_call.write_text(rv_src.replace('prove_compress_rvv', 'noop_rvv'), encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'RISC-V RVV'):
                scorecard._extract_riscv_spec(rv_no_call)
            rv_extra_loop = d / 'prove_riscv_extra.py'
            rv_extra_loop.write_text(
                rv_src.replace('if __name__ == "__main__":', '    for name in ("decoy",):\n        print(name)\n\nif __name__ == "__main__":'),
                encoding='utf-8',
            )
            self.assertEqual(
                scorecard._extract_riscv_spec(rv_extra_loop)['rvv_kernels'],
                scorecard._extract_riscv_spec(VERIFY / 'prove_riscv.py')['rvv_kernels'],
            )

            # 4. _extract_thumb_spec ignores non-prover/control calls and gates loop iterables on prove_* calls.
            th_non_prover = d / 'prove_thumb_decoy.py'
            th_non_prover.write_text(
                'def helper(): return "blake3_servil_compress16a_thumbv8m"\n'
                'def prove_x_control(sym): return sym\n'
                'def main():\n'
                '    print("blake3_servil_compress4_mve")\n'
                '    helper()\n'
                '    prove_x_control("blake3_servil_unpack16_thumbv8m")\n',
                encoding='utf-8',
            )
            with self.assertRaisesRegex(RuntimeError, 'no proved Cortex-M symbols'):
                scorecard._extract_thumb_spec(th_non_prover)
            th_src = (VERIFY / 'prove_thumb.py').read_text(encoding='utf-8')
            th_no_mve_call = d / 'prove_thumb_no_mve_call.py'
            th_no_mve_call.write_text(
                th_src.replace(
                    'n_m = prove_compress4_mve(obj_mve, name, active_words=nw, out_words=ow)',
                    'n_m = 0',
                ),
                encoding='utf-8',
            )
            proved_nomve, exported_nomve, _ = scorecard._extract_thumb_spec(th_no_mve_call)
            self.assertEqual(len(proved_nomve), len(exported_nomve) - 4)

            # 5. _count_lean_theorems skips line-start theorems inside nested block/line comments
            # and matches Lean attributes/modifiers.
            lean_sample = (
                '/-\n'
                'theorem commented_at_line_start : True := trivial\n'
                '/- nested comment -/\n'
                'lemma still_commented_after_nested : True := trivial\n'
                '-/\n'
                '-- line comment\n'
                '@[simp] protected noncomputable theorem real_a : True := trivial\n'
                'private lemma real_b : True := trivial\n'
                'local theorem real_c : True := trivial\n'
            )
            self.assertEqual(scorecard._count_lean_theorems(lean_sample), 3)

            # 6. _count_asm_files ignores headers referencing nonexistent generator scripts and fails on empty dir.
            fake_root = d / 'fake_repo'
            (fake_root / 'c').mkdir(parents=True)
            (fake_root / 'tools').mkdir()
            (fake_root / 'tools' / 'gen_real.py').write_text('# real\n', encoding='utf-8')
            (fake_root / 'c' / 'a.S').write_text('// Generated by tools/gen_real.py\n', encoding='utf-8')
            (fake_root / 'c' / 'b.S').write_text('// Generated by tools/gen_nonexistent.py\n', encoding='utf-8')
            with mock.patch.object(scorecard, 'ROOT', fake_root):
                self.assertEqual(scorecard._count_asm_files(), (2, 1))
                with self.assertRaisesRegex(RuntimeError, 'no exported Cortex-M symbols'):
                    scorecard._extract_thumb_spec(VERIFY / 'prove_thumb.py')
            empty_root = d / 'empty_repo'
            (empty_root / 'c').mkdir(parents=True)
            (empty_root / 'c2sp' / 'BLAKE3').mkdir(parents=True)
            (empty_root / 'c2sp' / 'BLAKE3' / 'lean-toolchain').write_text('leanprover/lean4:v4.36.0\n', encoding='utf-8')
            with mock.patch.object(scorecard, 'ROOT', empty_root):
                with self.assertRaisesRegex(RuntimeError, 'no assembly files'):
                    scorecard._count_asm_files()
                with self.assertRaisesRegex(RuntimeError, 'no Lean files'):
                    scorecard._collect_c2sp_theorems()
            (empty_root / 'c2sp' / 'BLAKE3' / 'OnlyComments.lean').write_text(
                '/-\ntheorem ignored : True := trivial\n-/\n', encoding='utf-8'
            )
            with mock.patch.object(scorecard, 'ROOT', empty_root):
                with self.assertRaisesRegex(RuntimeError, 'no theorems/lemmas'):
                    scorecard._collect_c2sp_theorems()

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
