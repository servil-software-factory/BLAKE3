"""Block and tree translation bindings."""
from hashlib import sha256
import re

ENTRY = ['ContextKey::new', 'convenience::hash', 'convenience::hash_with']
ROOTS = ['throughput::TreeHasher::new', 'throughput::TreeHasher::on_this_core',
         'throughput::TreeHasher::compressor',
         'throughput::Compressor::new', 'throughput::Compressor::on_this_core',
         'throughput::Compressor::compress_at', 'throughput::Compressor::compress_at_16', 'Hash::as_bytes',
         'throughput::Compressor::compress_many_at']
CUTS = {'self_test::run_checks': 'self_test.run_checks',
        'self_test::fail_stop': 'self_test.fail_stop',
        'prefetch_cold': 'prefetch_cold',
        'neon_hybrid::call_in_place': 'neon_hybrid.call_in_place',
        'ffi_packed::compress_one_at_le32': 'ffi_packed.compress_one_at_le32'}
PENDING = {f'tree::_::{n}':f'tree.PlatformKernels.Insts.Blake3_servil_coreTreeKernels.{n}'
           for n in ('chunks','parents','children','subtree')}
CUTS.update(PENDING)
TWEAK_LEAVES = {f'ffi_packed::{n}': f'ffi_packed.{n}'
                for n in ('call_sme2_tweak19', 'call_sme2_tweak', 'call_neon_tweak', 'call_neon_tweak_tail')}
CUTS.update(TWEAK_LEAVES)
HOT = {'neon_hybrid::hash_chunk_with': 'neon_hybrid.hash_chunk_with',
       'neon_hybrid::hash_two_chunks_unrolled': 'neon_hybrid.hash_two_chunks_unrolled'}
CUTS.update(HOT)
# No implicit cleanup call is translated. Check both signatures but supply no bodies.
DROP = 'platform.Sme2Turn.Insts.CoreOpsDropDrop.drop'
GUARD = 'self_test.Failed.Insts.CoreOpsDropDrop.drop'
DROPS = {DROP: 'platform.Sme2Turn', GUARD: 'self_test.Failed'}
# Rust's `FnMut : FnOnce` supertrait emits three `call_once` shims for the
# callbacks of `hash_packed_tweak_after`; `run_packed_aarch64` calls only `.call_mut`.
UNUSED_FNONCE = {
    f'actual_api.ffi_packed.hash_packed_tweak_after.{clo}.Insts.CoreOpsFunctionFnOnce{suf}.call_once'
    for clo, suf in (
        ('closure', 'TupleMut8SliceArrayU8OUTUsizeUsizeBool'),
        ('closure_1', 'TupleMut8SliceArrayU8OUTUsizeUsizeTuple'),
        ('closure_2', 'TupleMut8SliceArrayU8OUTTuple'),
    )
}
CUTS.update({'platform::_::drop': DROP, 'self_test::_::drop': GUARD})
CHUNKS = 'core.slice.iter.ChunksExactMut'
SLOT = 'core.mem.maybe_uninit.MaybeUninit'
ENTRY_MODELS = {SLOT + '.write', SLOT + '.uninit', 'core.str.Str.as_bytes'}
ATOMIC = 'core.sync.atomic.AtomicBoolAlign1U8.'
OBSERVATIONS = {ATOMIC + 'load', ATOMIC + 'store'}
WORD = 'core.sync.atomic.AtomicU16Align2U16.'
STARTUP = {WORD+'load', WORD+'compare_exchange_weak'}
MODELS = ENTRY_MODELS | OBSERVATIONS | STARTUP | {
          WORD+'new', 'core.mem.forget',
          ATOMIC+'new', 'core.ops.range.Range.contains',
          'core.num.niche_types.NonZeroU64Inner.Insts.CoreCloneClone.clone',
          'core.num.nonzero.NonZero.new', 'core.num.nonzero.NonZero.get',
          'core.slice.Slice.as_chunks', 'core.slice.Slice.chunks_exact_mut', 'core.slice.Slice.as_ptr',
          'core.slice.SliceArray.as_flattened', 'core.num.U64.trailing_zeros',
          CHUNKS+'.Insts.CoreIterTraitsIteratorIteratorMutASlice.next',
          'U8.Insts.CoreConvertTryFromUsizeTryFromIntError.try_from'}
CLAIMS = {'OneBlock.'+n: ['Ready','C1','OneBlock.Short'] for n in ('keyed','plain','derive')}
CLAIMS.update({
    'OneBlock.xof': ['Ready','C1','OneBlock.Short'], 'OneBlock.complete': ['Ready','C1','OneBlock.Short'],
    'OneBlock.xof_trunc16': ['Ready','C1','OneBlock.Short'], 'OneBlock.complete_trunc16': ['Ready','C1','OneBlock.Short'],
    'OneBlock.compress_at': ['C1','OneBlock.Short'], 'OneBlock.too_long': [],
    'OneBlock.compress_at_16': ['C1','OneBlock.Short'], 'OneBlock.trunc16_too_long': [],
    'OneBlock.selected': [], 'OneBlock.scalar': ['C1','OneBlock.Short'], 'OneBlock.rejected': [],
    'OneBlock.packed': [], 'OneBlock.Encode.invalid_width': [], 'OneBlock.instance_exists': [],
})

# Requiring the entry definitions keeps `ContextKey::new` and the serial worker
# in the export, even if a root is inadvertently dropped from the extraction.
ENTRY_DEFS = ['Entry.domainOf', 'Entry.prepare', 'Entry.output', 'OneBlock.call', 'OneBlock.call_trunc16'] + [
    'actual_api.' + n for n in ('ContextKey.new', 'throughput.TreeHasher.hash',
        'convenience.hash_with', 'convenience.hash', 'Mode.key', 'Mode.key_and_flags',
        'domain.Domain.from_mode', 'hash_serial', 'hash_serial_cold', 'hash_serial_from',
        'hash_serial_on', 'tree.hash', 'platform.Sme2Turn.take', 'platform.Sme2Turn.impl.platform',
        'tree.PlatformKernels.Insts.Blake3_servil_coreTreeKernels.chunk_root')]


def entry_claims(arm):
    regular = ['Serial.Lower']
    cold = regular + (['Serial.Prefetch'] if arm else [])
    # On x86 the hot and cold paths have identical external obligations.
    tree = ['HashAll.Inputs'] if arm else []
    return {'HashRoute.start': [], 'OneBlock.load': [], 'OneBlock.setup': ['Ready'],
            'OneBlock.scratch': [], 'Serial.realized': [], 'Serial.route': [],
            'Serial.from_platform': regular + (['Serial.Prefetch if cold'] if arm else []),
            'Entry.regular': regular, 'Entry.cold': cold, 'Entry.context': regular,
            'Entry.mode': [], 'Entry.hash_with': cold, 'Entry.plain': cold,
            'Entry.receiver': tree, 'Entry.equivalent': cold + tree,
            'Entry.derive': cold + tree, 'Entry.window': regular + (['OneBlock.Short'] if arm else [])}


# Changes require review of the evidence, NOT because Lean checks these
# files. The proofs are conditional on the stated service contracts.
COMMON = {
    'tools/verify/workers.py': '90b622407c166ea8a4610337cf66b9397671928d2eec9670cee46f35e41ea959',
    'tools/verify/prove_hybrid.py': '41e6226e071c7acfcc72f0be130ede62aeeeb2dc1d5d6e619105b324c20dfb0f',
    'tools/verify/c1.py': 'f0d9433ad4d007180528cbaca4197f50c9ef707f57ac9b1b6c787f3f4f02939c',
    'tools/verify/aarch64.py': 'cf641ea0268642b33a51166e7cc6076e21adbb072f9f2e159d0e61d3dcf0f7b1',
    'tools/verify/canon.py': '54eca59a839ee764baacc348cc973001169e43aef0d1348d6c7bad482c3b9d1a',
    'tools/verify/mem_contract.py': 'd15aa699cc54f20240873b398568972a580e9c89502010d7f526b64478795aff',
    'tools/verify/terms.py': 'a0c9c171163bfb4fc90aafe0d1d8b4a3d1cb778cc702959c69ce74e693d972eb',
    'tools/verify/vector.py': '1a32053c0f4d9ec0fad26f8dada52a948021bc740b357bcb22ccf3b61c03f642',
    'tools/verify/lean/compress.json': '09c3934abe97f15393d01bac8c0f258ed434b2ab9d5dd51af3d1e350f3f64aff',
    'tools/verify/lean_spec.py': '8d087d6bb314d3a97da89a6a168841b21c598526e8ab45e33812d7869402976d',
}


NATIVE = COMMON | {
    'c/blake3_neon_hybrid_aarch64.S': '67ec70d8506b9cb612333168e22b25b1415cfd59fa7bf08460ca9caf4c0a6453',
}


def boundary(text, start, digest):
    message = f'review native boundary: {start}'
    assert text.count(start) == 1, message
    i = text.index(start)
    body = text[i:text.index('\n}', i)+2]
    assert sha256(body.encode()).hexdigest() == digest, message


def review_calls(root, arm=True):
    assert arm, 'x86-64 Aeneas suites were retired per #748'
    src = root / 'src'
    boundary((src/'platform.rs').read_text(), 'impl Drop for Sme2Turn {',
             '464ec49d3b9b9565a615296fefa41f26935dfabd9cafabc60dc3eb8cae7637f4')
    boundary((src/'trace.rs').read_text(), 'pub(crate) fn ran_kernel(',
             '7e201abdd2e838ca0565cbec0a3445abb72659d82cda509ba8bb3c3c83f83959')
    boundary((src/'lib.rs').read_text(), 'fn prefetch_cold(',
             '454e2ff47613686ee52bac7523e4e0e398a964ff614845a189c61c9aa9e66684')


def reviewed(root, inputs, *, arm=True):
    review_calls(root, arm)
    for name, digest in NATIVE.items():
        assert inputs[name] == digest, f'review native evidence: {name}'
    startup = (root/'src/self_test.rs').read_text()
    boundary(startup, 'fn run_checks()', 'aa1a91642d21bd9f1b9f1b4c3b277880c7811c576d8903e36eb5bbd88a8d4efe')
    boundary(startup, 'impl Drop for Failed {', '9c0ba2d56ff5b79be2fb3a3deefdef94846e44b42700d3d076b4ee14243547ed')
    src = (root/'src/ffi_neon_hybrid.rs').read_text()
    boundary(src, 'unsafe fn hash_chunk_with<', '5ed71f566c26b1361955314aa0f2a55003625deacc48c49cb47b45894eec6b77')
    boundary(src, 'unsafe fn hash_whole_and_partial_k2<', '624bc20a92eadb7a056b9a9966a9f6b7af41c0c7b38e38c06690dd8dc9ba594b')
    boundary(src, 'pub fn hash_two_chunks_unrolled(', '078de1e5da74254cf7ebc1ffacb9310db50a4f153b008cf8918faa864db72cd9')
    boundary(src, 'fn call_in_place<', '9c277a5d2d453ad070503aaa5ed9c276a0fd56654f2506b0aa85501f452cbfc2')
    # Include the extern block's ABI, attributes and signatures of c1, c1u, b1, and b1_32.
    start, stop = 'mod asm {', '        pub fn blake3_servil_hybrid_k1('
    assert src.count(start) == src.count(stop) == 1
    externs = src[src.index(start):src.index(stop)]
    assert sha256(externs.encode()).hexdigest() == '553148ef7eb1bd764de6c82c7c8f4c8720aae8a5ccbca584fa1f2b0dddbf5b11'


def iterator_models(diagnostics, funs):
    """Allow the modeled zip and unused Step methods, but never calls to the latter."""
    clean = re.sub(r'\x1b\[[0-9;]*m', '', diagnostics)
    warnings = [s for s in clean.splitlines() if s.startswith('[Warn')]
    expected = [('core::iter::traits::iterator::Iterator', 'zip'),
                ('core::iter::range::Step', 'forward_overflowing'),
                ('core::iter::range::Step', 'backward_overflowing')]
    assert '[Error' not in clean and len(warnings) == len(expected), warnings
    for trait, item in expected:
        assert any(f"trait decl '{trait}', could not find the information for item '{item}'" in w for w in warnings), warnings
        if item != 'zip':
            assert item.encode() not in funs, item
    assert funs.count(b'core.iter.range.IteratorRange.next core.iter.range.StepUsize') == 1
    return [item for _, item in expected]


def bind_tweak_closures(funs):
    """Bind the three concrete closure FnOnce/FnMut impls of `hash_packed_tweak_after`
    to `FnOnceWithRow` / `FnOnceWithRowUnit` / `FnMutWithRow OUT`, retaining every
    generated `.call_mut` and `.call_once` body unchanged.
    """
    specs = [
        ('closure', 'TupleMut8SliceArrayU8OUTUsizeUsizeBool', False),
        ('closure_1', 'TupleMut8SliceArrayU8OUTUsizeUsizeTuple', True),
        ('closure_2', 'TupleMut8SliceArrayU8OUTTuple', True),
    ]
    out = funs
    for clo, suf, is_unit in specs:
        base = f'ffi_packed.hash_packed_tweak_after.{clo}.Insts.'
        once_name = (base + f'CoreOpsFunctionFnOnce{suf}').encode()
        mut_name = (base + f'CoreOpsFunctionFnMut{suf}').encode()
        # 1. Bind the FnOnce trait implementation block.
        once_hdr = b'@[reducible]\ndef\n  ' + once_name + b'\n'
        assert out.count(once_hdr) == 1, once_name
        before, sep, rest = out.partition(once_hdr)
        block, end, after = rest.partition(b'\n\n')
        assert block.count(b'core.ops.function.FnOnce\n') == 1, once_name
        if is_unit:
            assert block.count(b' Unit := {\n') == 1, once_name
            bound_once = block.replace(b'core.ops.function.FnOnce\n', b'FnOnceWithRowUnit OUT\n', 1)
            bound_once = bound_once.replace(b' Unit := {\n', b' := {\n', 1)
        else:
            bound_once = block.replace(b'core.ops.function.FnOnce\n', b'FnOnceWithRow OUT\n', 1)
        out = before + sep + bound_once + end + after
        # 2. Bind the FnMut trait implementation block.
        mut_hdr = b'@[reducible]\ndef\n  ' + mut_name + b'\n'
        assert out.count(mut_hdr) == 1, mut_name
        before, sep, rest = out.partition(mut_hdr)
        block, end, after = rest.partition(b'\n\n')
        assert block.count(b'core.ops.function.FnMut\n') == 1, mut_name
        fn_once_line = b'  FnOnceInst :=\n    ' + once_name + b'\n    N OUT\n'
        assert block.count(fn_once_line) == 1, mut_name
        call_mut_line = b'  call_mut :=\n    ' + mut_name + b'.call_mut\n'
        assert block.count(call_mut_line) == 1, mut_name
        bound_mut = block.replace(b'core.ops.function.FnMut\n', b'FnMutWithRow OUT\n', 1)
        bound_mut = bound_mut.replace(fn_once_line, b'', 1)
        if is_unit:
            wrapped = (b'  call_mut := fun c a => do\n'
                       b'    let (c1, s1) \xe2\x86\x90 ' + mut_name + b'.call_mut c a\n'
                       b'    ok ((), c1, s1)\n')
            bound_mut = bound_mut.replace(call_mut_line, wrapped, 1)
        out = before + sep + bound_mut + end + after
    assert b'core.ops.function.FnOnce' not in out
    for caller in (b'def ffi_packed.hash_packed_tweak_after\n', b'def ffi_packed.run_packed_aarch64\n'):
        if caller in out:
            body = out.partition(caller)[2].partition(b'\n\n')[0]
            assert b'CoreOpsFunctionFnOnce' not in body, caller
    return out


def bind_dispatch(funs):
    """Bind only the three callback types and two shadowed patterns; retain all calls."""
    start = b'def ffi_packed.run_packed_aarch64\n'
    assert funs.count(start) == 1
    before, sep, rest = funs.partition(start)
    dispatch, end, after = rest.partition(b'\n\n')
    signature, do, body = dispatch.partition(b'  := do\n')
    trait, model = b'core.ops.function.FnMut ', b'FnMutWithRow OUT '
    pattern, qualified = b'| platform.Platform.', b'| actual_api.platform.Platform.'
    assert funs.count(trait) == signature.count(trait) == 3
    assert body.count(pattern) == 2 and body.count(b'.call_mut\n') == 5
    bound = signature.replace(trait, model) + do + body.replace(pattern, qualified)
    assert bound.replace(model, trait).replace(qualified, pattern) == dispatch
    return before + sep + bound + end + after


def bind_prefix(funs):
    """Keep the slice backing both prefix pointers. The two chunk readers
    take the pointer from their slice and pass it to the opaque kernel
    call themselves; no declaration here names the raw-pointer type.
    """
    assert b'ConstRawPtr' not in funs and b'PrefixPtr' not in funs
    call = b'core.slice.Slice.as_ptr '
    assert funs.count(call) == 2
    for reader in (b'one_block_root', b'neon_hybrid.hash_chunk_tail'):
        header = b'def ' + reader + b'\n'
        assert funs.count(header) == 1 and funs.partition(header)[2].partition(b'\n\n')[0].count(call) == 1
    return funs


def source_files(crate, original, arm):
    """Match every local source Charon captured to the checkout snapshot."""
    seen = set()
    for f in crate['files']:
        if f and f['crate_name'] == 'blake3_servil_core':
            name = f['name']['Local']
            assert name not in seen and original.get(name) == sha256(f['contents'].encode()).hexdigest(), name
            seen.add(name)
    required = {'src/lib.rs', 'src/throughput.rs', 'src/ffi_packed.rs', 'src/convenience.rs',
                'src/tree.rs', 'src/platform.rs', 'src/hasher.rs', 'src/trace.rs'}
    required |= {'src/ffi_neon_hybrid.rs', 'src/self_test.rs'} if arm else {'src/ffi_chunk_root.rs', 'src/ffi_avx512.rs', 'src/ffi_sse41.rs'}
    assert required <= seen, required - seen
    return sorted(seen)


def storage(raw, tr, *, arm=False):
    # Arm64 also has the one-byte SME2 turn flag. Both families have DETECTED (u16) and NonZeroU64.
    names = [SLOT, 'core.num.niche_types.NonZeroU64Inner', 'core.num.nonzero.NonZero', CHUNKS]
    names += ['core.sync.atomic.private.Align' + n for n in (('1', '2') if arm else ('2',))] + ['core.sync.atomic.Atomic']
    assert sorted(names) == sorted(d['lean_name'] for d in tr['types'] if d['lean_file'] == 'TypesExternal_Template.lean'), (
        [d['lean_name'] for d in tr['types'] if d['lean_file'] == 'TypesExternal_Template.lean'])
    expected = {
        SLOT: SLOT + ' (T : Type _) : Type',
        'core.num.niche_types.NonZeroU64Inner': 'core.num.niche_types.NonZeroU64Inner : Type',
        'core.num.nonzero.NonZero': 'core.num.nonzero.NonZero (T : Type _) (Clause0_NonZeroInner : Type _) : Type',
        CHUNKS: CHUNKS + ' (T : Type _) : Type',
        'core.sync.atomic.private.Align1': 'core.sync.atomic.private.Align1 (T : Type _) : Type',
        'core.sync.atomic.private.Align2': 'core.sync.atomic.private.Align2 (T : Type _) : Type',
        'core.sync.atomic.Atomic': 'core.sync.atomic.Atomic (T : Type _) (Clause0_Storage : Type _) : Type',
    }
    template = (raw/'TypesExternal_Template.lean').read_text()
    actual = [' '.join(m.split()) for m in re.findall(r'^axiom (.*?)(?=\n\n|\Z)', template, re.M | re.S)]
    assert sorted(actual) == sorted(expected[n] for n in names), actual


def services(funs, arm):
    """Bind the service parameters and only qualify paths shadowed by
    local `platform` and `domain`. Do not rewrite any call arguments.
    """
    ns = b'namespace actual_api\n'
    args = b'variable [host : Runtime] [pending : Pending] '
    host = args + (b'[groups : TweakGroups] ' if arm else b'') + b'[hot : RootCalls]\n'
    use = b'platform.Platform.compress_in_place platform '
    assert args not in funs and funs.count(ns) == funs.count(use) == 1
    assert b'actual_api.' not in funs
    bound = funs.replace(ns, ns + host).replace(use, b'actual_api.' + use)
    # Both families translate the startup sequence; the self-test's result shadows `platform`.
    record = 'let (platform, checked) ← self_test.run_checks\n  platform.Platform.record platform'.encode()
    assert bound.count(record) == 1
    bound = bound.replace(record, record.replace(b'platform.Platform.', b'actual_api.platform.Platform.'))
    for name, prefix, count in ((b'hash_serial_from', b'platform.Sme2Turn.', 3 if arm else 2),
                                (b'Mode.key_and_flags', b'domain.Domain.impl.', 2)):
        header = b'def ' + name + b'\n'
        assert bound.count(header) == 1
        before, _, rest = bound.partition(header)
        body, sep, after = rest.partition(b'\n\n')
        start = '← '.encode()
        assert body.count(start + prefix) == count
        body = body.replace(start + prefix, start + b'actual_api.' + prefix)
        bound = before + header + body + sep + after
    # The parameter of take shadows platform in the result and, on Arm,
    # in the constructor patterns and the reference to the busy flag.
    header = b'def platform.Sme2Turn.take\n  (platform : platform.Platform) (sme2_sized : Bool) :\n  Result '
    assert bound.count(header) == 1
    before, _, rest = bound.partition(header)
    body, sep, after = rest.partition(b'\n\n')
    assert body.startswith(b'platform.Sme2Turn') and body.count(b'platform.SME2_BUSY') == int(arm)
    bound = before + header + body.replace(b'platform.', b'actual_api.platform.') + sep + after
    assert bound.replace(host, b'').replace(b'actual_api.', b'') == funs
    return bound


def check_local(opaque, bodies):
    names = set(CUTS.values())
    assert set(opaque.values()) == names and len(opaque) == len(names)
    assert bodies == {i: 'Opaque' for i in opaque}


def bind(raw, gen, tr, crate, diagnostics, models):
    """Check Runtime, Pending, TweakGroups and RootCalls in LLBC and Aeneas."""
    import certificate
    opaque = {d['def_id']: d['lean_name'] for d in tr['functions'] if d['is_opaque'] and d['is_local']}
    check_local(opaque, {d['def_id']: d['body'] for d in crate['fun_decls']
                         if d and d['item_meta']['is_local'] and 'Structured' not in d['body']})
    assert {d['lean_name'] for d in tr['functions'] if d['is_opaque']} == models | set(CUTS.values())
    assert {p.name for p in raw.glob('*.lean')} == {
        'Funs.lean','Types.lean','FunsExternal_Template.lean','TypesExternal_Template.lean'}
    storage(raw, tr, arm=True)
    raw_types = (raw/'Types.lean').read_text()
    raw_funs = (raw/'Funs.lean').read_text()
    raw_types, raw_funs = certificate.fix_nonzero_trait(raw_types, raw_funs)
    funs = raw_funs.encode()
    warnings = iterator_models(diagnostics, funs)
    assert funs.count(b'Iterator.zip.trait_default') == 3
    assert funs.count(b'Zip.Insts.CoreIterTraitsIteratorIteratorPair.next') == 3
    bound = services(funs, arm=True)
    (gen/'Api').mkdir()
    (gen/'Api/Types.lean').write_text(raw_types)
    (gen/'Api/Funs.lean').write_bytes(bind_prefix(bind_dispatch(bind_tweak_closures(bound))))
    template = (raw/'FunsExternal_Template.lean').read_text()
    (gen/'Signatures.lean').write_text(signatures(template, funs, models))
    return warnings


def signatures(template, funs, models, cuts=CUTS, pending=PENDING, hot=HOT):
    """Type-check every supplied service under the same pointer model."""
    assert b'CoreOpsDropDrop' not in funs, 'review destructor invocation'
    examples = ['import Api.Funs', 'open Aeneas Aeneas.Std Result actual_api',
                'example (T : Type) : Type := actual_api.'+CHUNKS+' T',
                'example (T : Type) : Type := actual_api.'+SLOT+' T']
    seen = set()
    for name, sig in re.findall(r'^axiom\s+([\w.]+)(.*?)(?=\n\n|\Z)', template, re.M | re.S):
        assert name not in seen
        seen.add(name)
        if name in DROPS:
            ty = DROPS[name]
            assert ' '.join(sig.split()) == f': {ty} → Result {ty}'
            continue
        pointer = name in ('core.slice.Slice.as_ptr', 'neon_hybrid.hash_chunk_with')
        assert sig.count('ConstRawPtr') == int(pointer) and 'PrefixPtr' not in sig
        sig = sig.replace('ConstRawPtr', 'PrefixPtr')
        ext = name in cuts.values() or name in OBSERVATIONS or name in STARTUP
        slot = ('RootCalls' if name in hot.values() or name in OBSERVATIONS else 'TweakGroups' if name in TWEAK_LEAVES.values()
                else 'Pending' if name in pending.values() else 'Runtime')
        args = (' r' if ext else '') + ''.join(' '+v for v in re.findall(r'[({](\w+)\s*:\s+', sig))
        examples.append('example' + (f' (r : {slot})' if ext else '') + sig.rstrip() +
                        ' := @actual_api.' + name + args)
    assert seen == models | set(cuts.values()) and len(seen) == template.count('axiom')
    return '\n'.join(examples)+'\n'
