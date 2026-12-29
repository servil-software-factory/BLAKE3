"""Planted semantic Rust fault controls for tools/verify/api/merkle_check.py (Rule #6).

Each control mutates one line of blake3-servil-core in a temporary copy and
verifies Lean rejects the proof cleanly at the exact intended module.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

if not __debug__:
    raise SystemExit('Proof controls require Python assertions; do not use -O')

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / 'tools' / 'verify' / 'api'
MERKLE_DIR = API / 'merkle'
sys.path.insert(0, str(API))
import merkle_check
from control_result import require_rejection

# (name, rel_path, old_text, new_text, expected_module, profile)
CASES: tuple[tuple[str, str, str, str, str, str], ...] = (
    (
        'merkle_paths_weaken_indices_len_check',
        'src/ffi_tweak.rs',
        '    assert_eq!(indices.len(), n, "indices length must match out length");',
        '    assert!(indices.len() == n || indices.len() == n.wrapping_add(1), "indices length must match out length");',
        'MerklePaths',
        'dev',
    ),
    (
        'merkle_paths_weaken_node_base_len_check',
        'src/ffi_tweak.rs',
        '    assert_eq!(node_base_counters.len(), n, "node_base_counters length must match out length");',
        '    assert!(node_base_counters.len() == n || node_base_counters.len() == n.wrapping_add(1), "node_base_counters length must match out length");',
        'MerklePaths',
        'release',
    ),
    (
        'merkle_paths_weaken_leaf_counters_len_check',
        'src/ffi_tweak.rs',
        '        assert_eq!(lc.len(), n, "leaf_counters length must match out length");',
        '        assert!(lc.len() == n || lc.len() == n.wrapping_add(1), "leaf_counters length must match out length");',
        'MerklePaths',
        'dev',
    ),
    (
        'merkle_paths_stride_off_by_one',
        'src/ffi_tweak.rs',
        '    assert!(record_stride >= min_stride, "record_stride {record_stride} must be >= height + 1 ({min_stride})");',
        '    assert!(record_stride.wrapping_add(1) >= min_stride, "record_stride {record_stride} must be >= height + 1 ({min_stride})");',
        'MerklePaths',
        'release',
    ),
    (
        'merkle_paths_records_len_off_by_one',
        'src/ffi_tweak.rs',
        '    assert!(records.len() >= needed, "records length {} < required {}", records.len(), needed);',
        '    assert!(records.len().wrapping_add(1) >= needed, "records length {} < required {}", records.len(), needed);',
        'MerklePaths',
        'dev',
    ),
    (
        'merkle_paths_tail_wrong_base_stride',
        'src/ffi_tweak.rs',
        '        let base = i * record_stride;',
        '        let base = i * record_stride.wrapping_add(1);',
        'MerklePaths',
        'release',
    ),
    (
        'merkle_paths_clear_root_flag',
        'src/ffi_tweak.rs',
        '    let root_flags = u64::from(flags | CHUNK_START | CHUNK_END | ROOT);',
        '    let root_flags = u64::from((flags | CHUNK_START | CHUNK_END | ROOT) ^ ROOT);',
        'MerklePaths',
        'dev',
    ),
    (
        'compressor_many_at_strict_sme2_threshold',
        'src/throughput.rs',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_packed::compress_many_at_on::<N, OUT>(inputs, counters, self.domain.key(), self.domain.flags(), out, turn.platform());',
        '        let turn = self.turn_if(out.len() > crate::SME2_SIZED_BATCH);\n        crate::ffi_packed::compress_many_at_on::<N, OUT>(inputs, counters, self.domain.key(), self.domain.flags(), out, turn.platform());',
        'MerklePaths',
        'dev',
    ),
    (
        'compressor_many_at_wrong_flags',
        'src/throughput.rs',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_packed::compress_many_at_on::<N, OUT>(inputs, counters, self.domain.key(), self.domain.flags(), out, turn.platform());',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_packed::compress_many_at_on::<N, OUT>(inputs, counters, self.domain.key(), 0, out, turn.platform());',
        'MerklePaths',
        'release',
    ),
    (
        'compressor_many_32_seq_strict_threshold',
        'src/throughput.rs',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_many_32_seq_on::<OUT>(inputs, start_counter, self.domain.key(), self.domain.flags(), out, turn.platform());',
        '        let turn = self.turn_if(out.len() > crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_many_32_seq_on::<OUT>(inputs, start_counter, self.domain.key(), self.domain.flags(), out, turn.platform());',
        'MerklePaths',
        'dev',
    ),
    (
        'compressor_many_32_seq_wrong_counter',
        'src/throughput.rs',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_many_32_seq_on::<OUT>(inputs, start_counter, self.domain.key(), self.domain.flags(), out, turn.platform());',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_many_32_seq_on::<OUT>(inputs, start_counter.wrapping_add(1), self.domain.key(), self.domain.flags(), out, turn.platform());',
        'MerklePaths',
        'release',
    ),
    (
        'compressor_chains_16_wrong_threshold',
        'src/throughput.rs',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_chains_16_on(init, base_counters, steps, self.domain.key(), self.domain.flags(), out, turn.platform());',
        '        let turn = self.turn_if(out.len() > crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_chains_16_on(init, base_counters, steps, self.domain.key(), self.domain.flags(), out, turn.platform());',
        'MerklePaths',
        'dev',
    ),
    (
        'compressor_chains_16_strided_wrong_counter',
        'src/throughput.rs',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_chains_16_strided_on(init, start_counter, lane_stride, steps, self.domain.key(), self.domain.flags(), out, turn.platform());',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_chains_16_strided_on(init, start_counter.wrapping_add(1), lane_stride, steps, self.domain.key(), self.domain.flags(), out, turn.platform());',
        'MerklePaths',
        'release',
    ),
    (
        'compressor_merkle_path_16_wrong_stride',
        'src/throughput.rs',
        '        crate::ffi_tweak::compress_merkle_path_on(\n            leaf,\n            auth_path,\n            leaf_index,\n            base_counter,\n            level_stride,',
        '        crate::ffi_tweak::compress_merkle_path_on(\n            leaf,\n            auth_path,\n            leaf_index,\n            base_counter,\n            level_stride.wrapping_add(1),',
        'MerklePaths',
        'dev',
    ),
    (
        'compressor_merkle_paths_16_wrong_threshold',
        'src/throughput.rs',
        '        let turn = self.turn_if(out.len() >= crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_merkle_paths_on(',
        '        let turn = self.turn_if(out.len() > crate::SME2_SIZED_BATCH);\n        crate::ffi_tweak::compress_merkle_paths_on(',
        'MerklePaths',
        'release',
    ),
    (
        'platform_to_own_core_keep_sme2',
        'src/platform.rs',
        '        if matches!(self, Platform::SME2) {\n            return Platform::NEON;\n        }',
        '        if matches!(self, Platform::SME2) {\n            return Platform::SME2;\n        }',
        'Parents',
        'dev',
    ),
    (
        'parent_cv_clear_parent_flag',
        'src/throughput.rs',
        '        return aarch64_parent_compress(self.domain.key(), self.domain.flags() | crate::PARENT, left, right);',
        '        return aarch64_parent_compress(self.domain.key(), (self.domain.flags() | crate::PARENT) ^ crate::PARENT, left, right);',
        'Parents',
        'release',
    ),
    (
        'parent_cv_skip_even_check',
        'src/throughput.rs',
        '        assert!(place & 1 == 0 && right.place.get() == place + 1, "the children are not siblings: {left:?} and {right:?}");',
        '        assert!(right.place.get() == place + 1, "the children are not siblings: {left:?} and {right:?}");',
        'Parents',
        'dev',
    ),
    (
        'parent_place_wrong_level_inc',
        'src/throughput.rs',
        '    nonzero_u64((p & !INDEX_MASK) + (1 << LEVEL_SHIFT) + ((p & INDEX_MASK) >> 1))',
        '    nonzero_u64((p & !INDEX_MASK) + (2 << LEVEL_SHIFT) + ((p & INDEX_MASK) >> 1))',
        'Parents',
        'release',
    ),
    (
        'last_parent_cv_skip_even_check',
        'src/throughput.rs',
        '        assert!(index & 1 == 0 && right.first_chunk == (index + 1) << level, "the children are not siblings: {left:?} and {right:?}");',
        '        assert!(right.first_chunk == (index + 1) << level, "the children are not siblings: {left:?} and {right:?}");',
        'Parents',
        'dev',
    ),
    (
        'last_parent_cv_wrong_first_chunk',
        'src/throughput.rs',
        '        LastCv { value: self.bare_parent_cv(&left.value, &right.value), first_chunk: index << level, len: (CHUNK << level) + right.len }',
        '        LastCv { value: self.bare_parent_cv(&left.value, &right.value), first_chunk: (index + 1) << level, len: (CHUNK << level) + right.len }',
        'Parents',
        'release',
    ),
)


def reject(folder: Path, name: str, rel_path: str, old_text: str, new_text: str, expected_mod: str, prof: str, target: str = 'aarch64-apple-darwin') -> dict:
    t0 = time.monotonic()
    folder = merkle_check.ensure_disjoint_from_root(folder)
    folder.mkdir(parents=True, exist_ok=False)
    src = merkle_check.stage_workspace(ROOT, folder / 'src')
    f = src / rel_path
    text = f.read_text()
    if text.count(old_text) != 1:
        raise AssertionError(f'{name}: expected 1 match in {rel_path}, found {text.count(old_text)}')
    f.write_text(text.replace(old_text, new_text, 1))

    aeb = Path(os.environ['AEB']).resolve()
    leanbin = Path(os.environ['LEANBIN']).resolve()
    env = dict(os.environ)
    w = folder / prof
    for d in ('raw', 'gen/Api', 'obj/Api'):
        (w / d).mkdir(parents=True, exist_ok=True)
    c_env = dict(env, CARGO_TARGET_DIR=str(folder / 'cargo-target'), CARGO_NET_OFFLINE='true')
    charon_cmd = [
        'charon', 'cargo', '--sysroot', 'default', '--preset=aeneas',
        '--dest-file', str(w / 'api.llbc'),
    ]
    for s in merkle_check.START_FROM:
        charon_cmd += ['--start-from', s]
    for o in merkle_check.OPAQUE:
        charon_cmd += ['--opaque', o]
    charon_cmd += ['--', '--lib', '--locked', '--target', target]
    if prof == 'release':
        charon_cmd.append('--release')
    p = subprocess.run(['timeout', '-k', '2s', '180s', *charon_cmd], cwd=src, env=c_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if p.returncode != 0:
        raise AssertionError(f'{name}: Charon failed unexpectedly:\n{p.stdout}')
    p = subprocess.run([
        'timeout', '-k', '2s', '120s', 'aeneas', '-backend', 'lean', '-namespace', merkle_check.NS, '-split-files',
        '-no-progress-bar', '-emit-json', '-max-heartbeats', '8000000',
        '-max-recdepth', '16000', '-print-error-emitters', '-filter-trait-methods',
        '-dest', str(w / 'raw'), str(w / 'api.llbc'),
    ], cwd=src, env=c_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if p.returncode != 0:
        raise AssertionError(f'{name}: Aeneas failed unexpectedly:\n{p.stdout}')

    merkle_check.prepare_generated(w / 'raw', w / 'gen' / 'Api', prof)

    libs = [str(w / 'obj'), str(aeb / '.lake/build/lib/lean')]
    for pkg in sorted((aeb / '.lake/packages').iterdir()):
        lib = pkg / '.lake/build/lib/lean'
        if lib.is_dir():
            libs.append(str(lib))
    l_env = dict(env, LEAN_PATH=':'.join(libs))

    def lean_try(lean_src: Path, obj: Path, root: Path):
        return subprocess.run([
            'timeout', '-k', '2s', '120s', str(leanbin / 'lean'), '-s', '192000', '-R', str(root),
            '-Dweak.linter.concreteInstances=false', '-Dweak.linter.style.nameCheck=false',
            '-DwarningAsError=true', '-o', str(obj), str(lean_src),
        ], env=l_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    for src_p, obj_p, root_p in (
        (API / 'Checked.lean', w / 'obj' / 'Checked.olean', API),
        (w / 'gen' / 'Api' / 'TypesExternal.lean', w / 'obj' / 'Api' / 'TypesExternal.olean', w / 'gen'),
        (w / 'gen' / 'Api' / 'Types.lean', w / 'obj' / 'Api' / 'Types.olean', w / 'gen'),
        (w / 'gen' / 'Api' / 'FunsExternal.lean', w / 'obj' / 'Api' / 'FunsExternal.olean', w / 'gen'),
        (w / 'gen' / 'Api' / 'Funs.lean', w / 'obj' / 'Api' / 'Funs.olean', w / 'gen'),
    ):
        r = lean_try(src_p, obj_p, root_p)
        if r.returncode != 0:
            raise AssertionError(f'{name}: generated module {src_p.name} failed unexpectedly:\n{r.stdout}')

    r = lean_try(MERKLE_DIR / f'{expected_mod}.lean', w / 'obj' / f'{expected_mod}.olean', MERKLE_DIR)
    diag = require_rejection(name, expected_mod, r.returncode, r.stdout)
    elapsed = round(time.monotonic() - t0, 2)
    print(f'[merkle-control] PASS {name} ({prof}) -> rejected in {expected_mod} ({elapsed}s)', flush=True)
    return {
        'name': name,
        'profile': prof,
        'rejected_in': expected_mod,
        'diagnostic': diag,
        'seconds': elapsed,
    }


def main():
    if len(sys.argv) > 1:
        out_dir = merkle_check.ensure_disjoint_from_root(Path(sys.argv[1]))
        out_dir.mkdir(parents=True, exist_ok=False)
    else:
        tmp = Path(tempfile.mkdtemp(prefix='blake3-merkle-controls-'))
        try:
            out_dir = merkle_check.ensure_disjoint_from_root(tmp)
        except SystemExit:
            tmp.rmdir()
            raise
    aeb = Path(os.environ['AEB']).resolve()
    leanbin = Path(os.environ['LEANBIN']).resolve()
    merkle_check.pinned(dict(os.environ), aeb, leanbin)
    jobs = int(sys.argv[2]) if len(sys.argv) > 2 else min(4, os.cpu_count() or 2)
    results = []
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futs = {pool.submit(reject, out_dir / c[0], *c): c[0] for c in CASES}
        for fut in as_completed(futs):
            results.append(fut.result())
    results.sort(key=lambda r: r['name'])
    summary = {'passed': len(results), 'total': len(CASES), 'seconds': round(time.monotonic() - t0, 2), 'controls': results}
    (out_dir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(f'[merkle-controls] PASS {len(results)}/{len(CASES)} controls in {summary["seconds"]}s')


if __name__ == '__main__':
    main()
