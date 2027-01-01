"""Thin machine-code checks for the four leaf FFI wrappers and ten release-archive
packed-tweak kernels beneath `Tweak.Groups`.

All Rust dispatch logic (`hash_packed_tweak_groups`, `hash_packed_tweak_neon`,
`hash_packed_tweak_after`, and `run_packed_aarch64`) is extracted by Charon/Aeneas
and proved inside Lean 4 (`TweakDispatch.lean`, checked by `leanchecker` +
`leanchecker-paranoid`). This module checks ONLY the thin native boundary:

1. Straight-line ABI forwarding for the 3 direct leaf wrappers (`call_sme2_tweak19`,
   `call_sme2_tweak`, `call_neon_tweak`) across symbolic `(len, start, groups)` and
   arbitrary upper 32 bits of `root_flags`, including SME2 accept (`svl == 16`) and
   unconstrained decline (`svl_dec != 16`).
2. Concrete-length straight-line stack-padding checks for `call_neon_tweak_tail`
   across every `rem` in `1..W` (`W` in `{4, 11}`).
3. Inductive loop proofs (`induction.py` + `prove_hybrid.py`) for all 10
   packed-tweak kernels extracted from `libblake3_servil_core.rlib` at both
   `OUT = 16` and `OUT = 32`, plus `groups == 0` and SME2 `SVL != 16` refusal.
"""
from z3 import (
    And, Array, BitVec, BitVecSort, BitVecVal, Concat, Extract, Lambda, Or,
    Select, Solver, UGE, ULE, ULT, ZeroExt, simplify, substitute, unsat,
)

import aarch64 as arm
import induction
import lean_spec as spec
import prove_hybrid as hybrid
import sme


def probe_source():
    """Rust probe shims exposing the four private `#[inline(always)]` leaf wrappers."""
    parts = []
    for out_w in (16, 32):
        parts.append(f'''
#[cfg(target_arch = "aarch64")]
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_sme2_tweak19_{out_w}(
    inputs: *const [u8; 64], counters: *const u64, key: &CVWords,
    root_flags: u32, outputs: *mut [u8; {out_w}], len: usize, groups: usize,
) -> bool {{
    // Sound: probe caller supplies `len` lanes with `19 * groups <= len`.
    call_sme2_tweak19::<64, {out_w}>(
        unsafe {{ core::slice::from_raw_parts(inputs, len) }},
        unsafe {{ core::slice::from_raw_parts(counters, len) }},
        key, root_flags,
        unsafe {{ core::slice::from_raw_parts_mut(outputs, len) }},
        groups,
    )
}}''')
    for n in (16, 32, 64):
        for out_w in (16, 32):
            parts.append(f'''
#[cfg(target_arch = "aarch64")]
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_sme2_tweak_{n}_{out_w}(
    inputs: *const [u8; {n}], counters: *const u64, key: &CVWords,
    root_flags: u32, outputs: *mut [u8; {out_w}], len: usize, start: usize, groups: usize,
) -> bool {{
    // Sound: probe caller supplies `len` lanes with `start + 16 * groups <= len`.
    call_sme2_tweak::<{n}, {out_w}>(
        unsafe {{ core::slice::from_raw_parts(inputs, len) }},
        unsafe {{ core::slice::from_raw_parts(counters, len) }},
        key, root_flags,
        unsafe {{ core::slice::from_raw_parts_mut(outputs, len) }},
        start, groups,
    )
}}''')
            for w in (4, 11):
                parts.append(f'''
#[cfg(target_arch = "aarch64")]
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_neon_tweak_{n}_{out_w}_{w}(
    inputs: *const [u8; {n}], counters: *const u64, key: &CVWords,
    root_flags: u32, outputs: *mut [u8; {out_w}], len: usize, start: usize, groups: usize,
) {{
    // Sound: probe caller supplies `len` lanes with `start + {w} * groups <= len`.
    call_neon_tweak::<{n}, {out_w}, {w}>(
        unsafe {{ core::slice::from_raw_parts(inputs, len) }},
        unsafe {{ core::slice::from_raw_parts(counters, len) }},
        key, root_flags,
        unsafe {{ core::slice::from_raw_parts_mut(outputs, len) }},
        start, groups,
    )
}}
#[cfg(target_arch = "aarch64")]
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_neon_tweak_tail_{n}_{out_w}_{w}(
    inputs: *const [u8; {n}], counters: *const u64, key: &CVWords,
    root_flags: u32, outputs: *mut [u8; {out_w}], rem: usize,
) {{
    // Sound: probe caller supplies `rem` lanes with `0 < rem < {w}`.
    call_neon_tweak_tail::<{n}, {out_w}, {w}>(
        unsafe {{ core::slice::from_raw_parts(inputs, rem) }},
        unsafe {{ core::slice::from_raw_parts(counters, rem) }},
        key, root_flags,
        unsafe {{ core::slice::from_raw_parts_mut(outputs, rem) }},
    )
}}''')
    return ''.join(parts) + '\n'


def _assert_same(a, b, assms, msg):
    s = Solver()
    s.set(timeout=5000)
    s.add(*assms, a != b)
    assert s.check() == unsat, (msg, a, b)


def _assert_ptr(got, region, want_off, assms, msg):
    assert isinstance(got, arm.Ptr) and got.region == region, (msg, got, region)
    goff = BitVecVal(got.offset, 64) if isinstance(got.offset, int) else got.offset
    woff = BitVecVal(want_off, 64) if isinstance(want_off, int) else want_off
    _assert_same(goff, woff, assms, f'{msg} offset')


def _check_abi_preserved(m, saved_x, saved_v, sp_top, tag):
    assert isinstance(m.x['sp'], arm.Ptr) and m.x['sp'].region == 'stack' and m.x['sp'].offset == sp_top, (tag, 'SP', m.x['sp'])
    assert isinstance(m.x[30], arm.Ptr) and m.x[30].region == 'return' and m.x[30].offset == 0, (tag, 'LR', m.x[30])
    for r, v in saved_x.items():
        assert not isinstance(m.x[r], arm.Ptr) and m.x[r].eq(v), (tag, f'x{r} clobbered')
    for r, lanes in saved_v.items():
        for j in range(2):
            assert m.v[r][j].eq(lanes[j]), (tag, f'd{r} lane {j} clobbered')


def _fresh_machine(code, regions, sp_top=8192):
    m = arm.Machine(code, regions)
    saved_x = {r: BitVec(f'save_x{r}', 64) for r in (*range(18, 30),)}
    saved_v = {r: [BitVec(f'save_v{r}_{j}', 32) for j in range(4)] for r in range(8, 16)}
    m.x = {r: BitVec(f'init_x{r}', 64) for r in range(18)}
    m.x.update(saved_x)
    m.x[30] = arm.Ptr('return', 0)
    m.x['sp'] = arm.Ptr('stack', sp_top)
    m.v = {r: [BitVec(f'init_v{r}_{j}', 32) for j in range(4)] for r in range(32)}
    m.v.update({r: list(v) for r, v in saved_v.items()})
    return m, saved_x, saved_v


def _concrete_offset(off):
    return off if isinstance(off, int) else arm.concrete(off)


def _check_call_sp(m, tag, *stack_ptrs):
    """Verify 16-byte SP alignment and that no stack pointer argument addresses
    below `sp` (AArch64 AAPCS64/Darwin has no red zone preserved across calls)."""
    sp = m.x['sp']
    assert isinstance(sp, arm.Ptr) and sp.region == 'stack', (tag, 'non-stack SP', sp)
    sp_off = _concrete_offset(sp.offset)
    assert sp_off is not None and sp_off % 16 == 0, (tag, 'SP misaligned', sp)
    for ptr, label in stack_ptrs:
        if isinstance(ptr, arm.Ptr) and ptr.region == 'stack':
            p_off = _concrete_offset(ptr.offset)
            assert p_off is not None and p_off >= sp_off, (tag, f'{label} below SP ({p_off} < {sp_off})')
    return sp_off


def _clobber_below_sp(m, sp_off):
    """Invalidate every stack byte at offset `< sp_off` upon callee return
    (AArch64 has no red zone; callees may overwrite anything below `sp`)."""
    stack = m.regions['stack']
    for off in list(stack.bytes):
        assert isinstance(off, int), ('symbolic stack offset across call', off)
        if off < sp_off:
            del stack.bytes[off]


def _check_direct_leaf(obj, sym, kernel, n, out_w, width, is_sme2, has_start):
    """Straight-line symbolic ABI check for `call_sme2_tweak19`, `call_sme2_tweak`,
    or `call_neon_tweak` (no loops, no branching on Rust dispatch)."""
    start_pc, code, rels = obj._load_func(sym)
    max_len = ((1 << 63) - 1) // max(n, out_w, 8)
    for ret_mode in (('accept', 'decline') if is_sme2 else ('neon',)):
        tag = f'{sym} [{ret_mode}]'
        rf32 = BitVec('rf32', 32)
        hi_rf = BitVec('hi_rf', 32)
        length = BitVec('len', 64)
        groups = BitVec('groups', 64)
        start = BitVec('start', 64) if has_start else BitVecVal(0, 64)
        assms = [
            UGE(groups, 1),
            ULE(length, max_len),
            ULE(groups, max_len // width),
            ULE(start, length),
            ULE(start + BitVecVal(width, 64) * groups, length),
        ]
        if ret_mode == 'decline':
            svl_ret = BitVec('svl_dec', 64)
            assms.append(svl_ret != BitVecVal(16, 64))
        elif ret_mode == 'accept':
            svl_ret = BitVecVal(16, 64)
        else:
            svl_ret = None

        stack = arm.Region('stack', 8192, True, None, alignment=16)
        m, saved_x, saved_v = _fresh_machine(code, {'stack': stack})
        m.assumptions.extend(assms)
        m.lengths.update({'len', 'groups', 'start', 'svl_dec'})
        m.x[0] = arm.Ptr('inputs', 0)
        m.x[1] = arm.Ptr('counters', 0)
        m.x[2] = arm.Ptr('key', 0)
        m.x[3] = Concat(hi_rf, rf32)
        m.x[4] = arm.Ptr('outputs', 0)
        m.x[5] = length
        if has_start:
            m.x[6] = start
            m.x[7] = groups
        else:
            m.x[6] = groups

        pc, called, returned = start_pc, False, False
        for _ in range(128):
            op, ops = code[pc]
            assert not any(re_tok == 'x18' or re_tok == 'w18' for tok in ops for re_tok in tok.replace('[', ' ').replace(']', ' ').replace(',', ' ').split()), (tag, 'x18 touched', pc, op, ops)
            rel = rels.get(pc)
            if rel is not None:
                rkind, target = rel
                assert rkind == 'ARM64_RELOC_BRANCH26' and op in ('bl', 'b') and target == kernel, (tag, pc, op, rel, kernel)
                assert not called, (tag, 'duplicate kernel call')
                sp_off = _check_call_sp(m, tag, (m.x[0], 'x0'), (m.x[1], 'x1'), (m.x[2], 'x2'),
                                        (m.x[3], 'x3'), (m.x[4], 'x4'), (m.x[5], 'x5'))
                assert m.x[18].eq(saved_x[18]), (tag, 'x18 modified before call')
                if is_sme2:
                    assert op == 'bl', (tag, 'SME2 leaf must check svl return')
                    _assert_ptr(m.x[0], 'inputs', start * n, m.assumptions, f'{tag} inputs')
                    _assert_ptr(m.x[1], 'key', 0, m.assumptions, f'{tag} key')
                    _assert_same(Extract(31, 0, m.x[2]), rf32, m.assumptions, f'{tag} root_flags')
                    _assert_ptr(m.x[3], 'outputs', start * out_w, m.assumptions, f'{tag} outputs')
                    _assert_same(m.x[4], groups, m.assumptions, f'{tag} groups')
                    _assert_ptr(m.x[5], 'counters', start * 8, m.assumptions, f'{tag} counters')
                    x18_keep = m.x[18]
                    arm.clobber(m, keep_x0=False)
                    _clobber_below_sp(m, sp_off)
                    m.x[0] = svl_ret
                    m.x[18] = x18_keep
                    m.x[30] = arm.Ptr('code', pc + 4)
                    called = True
                    pc += 4
                    continue
                else:
                    _assert_ptr(m.x[0], 'inputs', start * n, m.assumptions, f'{tag} inputs')
                    _assert_same(m.x[1], groups, m.assumptions, f'{tag} groups')
                    _assert_ptr(m.x[2], 'key', 0, m.assumptions, f'{tag} key')
                    _assert_same(Extract(31, 0, m.x[3]), rf32, m.assumptions, f'{tag} root_flags')
                    _assert_ptr(m.x[4], 'outputs', start * out_w, m.assumptions, f'{tag} outputs')
                    _assert_ptr(m.x[5], 'counters', start * 8, m.assumptions, f'{tag} counters')
                    called = True
                    if op == 'b':
                        _check_abi_preserved(m, saved_x, saved_v, 8192, tag)
                        returned = True
                        break
                    x18_keep = m.x[18]
                    arm.clobber(m, keep_x0=False)
                    _clobber_below_sp(m, sp_off)
                    m.x[18] = x18_keep
                    m.x[30] = arm.Ptr('code', pc + 4)
                    pc += 4
                    continue
            nxt = arm.step(m, pc, op, ops)
            if nxt == 'ret':
                returned = True
                break
            pc = pc + 4 if nxt is None else nxt
        assert called and returned, (tag, called, returned)
        _check_abi_preserved(m, saved_x, saved_v, 8192, tag)
        if is_sme2:
            want_b = BitVecVal(1 if ret_mode == 'accept' else 0, 8)
            _assert_same(Extract(7, 0, m.x[0]), want_b, m.assumptions, f'{tag} return bool')


def _disjoint_ranges(p1, sz1, p2, sz2, tag):
    if p1.region != p2.region:
        return
    assert p1.offset + sz1 <= p2.offset or p2.offset + sz2 <= p1.offset, (tag, p1, sz1, p2, sz2)


def _same_bytes(got, want, tag):
    assert len(got) == len(want), (tag, len(got), len(want))
    s = Solver()
    s.set(timeout=5000)
    s.add(Or(*(g != w for g, w in zip(got, want))))
    assert s.check() == unsat, tag


def _check_tail_leaf(obj, sym, kernel, n, out_w, width):
    """Concrete-length straight-line stack-padding check for `call_neon_tweak_tail`
    (`packed_tweak_tail`) across every `rem` in `1..width`."""
    start_pc, code, rels = obj._load_func(sym)
    code, rels = dict(code), dict(rels)
    symbols = getattr(obj, 'text_symbols', obj.symbols)
    loaded = {sym}

    def ensure_loaded(target):
        if target not in loaded:
            _, c2, r2 = obj._load_func(target)
            code.update(c2)
            rels.update(r2)
            loaded.add(target)

    for rem in range(1, width):
        tag = f'{sym} rem={rem}'
        in_bytes = [BitVec(f'in_{i}', 8) for i in range(rem * n)]
        ctr_bytes = [BitVec(f'ctr_{i}', 8) for i in range(rem * 8)]
        key_bytes = [BitVec(f'key_{i}', 8) for i in range(32)]
        kout_bytes = [BitVec(f'kout_{i}', 8) for i in range(width * out_w)]
        rf32 = BitVec('rf32', 32)
        hi_rf = BitVec('hi_rf', 32)

        regions = {
            'stack': arm.Region('stack', 8192, True, None, alignment=16),
            'inputs': arm.Region('inputs', rem * n, False, lambda o, b=in_bytes: b[o], alignment=1),
            'counters': arm.Region('counters', rem * 8, False, lambda o, b=ctr_bytes: b[o], alignment=8),
            'key': arm.Region('key', 32, False, lambda o, b=key_bytes: b[o], alignment=4),
            'outputs': arm.Region('outputs', rem * out_w, True, None, alignment=1),
        }
        m, saved_x, saved_v = _fresh_machine(code, regions)
        m.x[0] = arm.Ptr('inputs', 0)
        m.x[1] = arm.Ptr('counters', 0)
        m.x[2] = arm.Ptr('key', 0)
        m.x[3] = Concat(hi_rf, rf32)
        m.x[4] = arm.Ptr('outputs', 0)
        m.x[5] = BitVecVal(rem, 64)

        def handle_tail_kernel_call():
            nonlocal called
            assert not called, (tag, 'duplicate kernel call')
            k_in, k_grp, k_key, k_rf, k_out, k_ctr = (m.x[i] for i in range(6))
            sp_off = _check_call_sp(m, tag, (k_in, 'k_in'), (k_key, 'k_key'), (k_out, 'k_out'), (k_ctr, 'k_ctr'))
            assert m.x[18].eq(saved_x[18]), (tag, 'x18 modified before kernel call')
            assert arm.concrete(k_grp) == 1, (tag, 'groups != 1', k_grp)
            _assert_same(Extract(31, 0, k_rf), rf32, [], f'{tag} root_flags')
            assert isinstance(k_in, arm.Ptr) and isinstance(k_key, arm.Ptr) and isinstance(k_out, arm.Ptr) and isinstance(k_ctr, arm.Ptr), (tag, k_in, k_key, k_out, k_ctr)
            _disjoint_ranges(k_out, width * out_w, k_in, width * n, f'{tag} out/in')
            _disjoint_ranges(k_out, width * out_w, k_key, 32, f'{tag} out/key')
            _disjoint_ranges(k_out, width * out_w, k_ctr, width * 8, f'{tag} out/ctr')
            _disjoint_ranges(k_in, width * n, k_ctr, width * 8, f'{tag} in/ctr')
            want_in = in_bytes + [BitVecVal(0, 8)] * ((width - rem) * n)
            want_ctr = ctr_bytes + [BitVecVal(0, 8)] * ((width - rem) * 8)
            _same_bytes([m.load(k_in + i, 1) for i in range(width * n)], want_in, f'{tag} padded inputs')
            _same_bytes([m.load(k_ctr + i, 1) for i in range(width * 8)], want_ctr, f'{tag} padded counters')
            _same_bytes([m.load(k_key + i, 1) for i in range(32)], key_bytes, f'{tag} key')
            for i, b in enumerate(kout_bytes):
                m.store(k_out + i, b, 1)
            x18_keep = m.x[18]
            arm.clobber(m, keep_x0=False)
            _clobber_below_sp(m, sp_off)
            m.x[18] = x18_keep
            m.x[30] = arm.Ptr('code', pc + 4)
            called = True

        pc, called, returned = start_pc, False, False
        for _ in range(1024):
            op, ops = code[pc]
            assert not any(t in ('x18', 'w18') for tok in ops for t in tok.replace('[', ' ').replace(']', ' ').replace(',', ' ').split()), (tag, 'x18 touched', pc, op, ops)
            rel = rels.get(pc)
            if rel is not None:
                rkind, target = rel
                if rkind in ('ARM64_RELOC_GOT_LOAD_PAGE21', 'ARM64_RELOC_GOT_LOAD_PAGEOFF12'):
                    assert target == kernel, (tag, pc, op, rel, kernel)
                    if rkind == 'ARM64_RELOC_GOT_LOAD_PAGE21':
                        assert op == 'adrp', (tag, pc, op)
                        m.set(ops[0], arm.Ptr('got:' + target, 0))
                    else:
                        assert op == 'ldr', (tag, pc, op)
                        base_reg = ops[1].strip('[]').split(',')[0].strip()
                        base = m.reg(base_reg)
                        assert isinstance(base, arm.Ptr) and base.region == 'got:' + target and base.offset == 0, (tag, base)
                        m.set(ops[0], arm.Ptr('fn:' + target, 0))
                    pc += 4
                    continue
                if rkind in ('ARM64_RELOC_PAGE21', 'ARM64_RELOC_PAGEOFF12'):
                    assert target == kernel, (tag, pc, op, rel, kernel)
                    if rkind == 'ARM64_RELOC_PAGE21':
                        assert op == 'adrp', (tag, pc, op)
                        m.set(ops[0], arm.Ptr('fn:' + target, 0))
                    else:
                        assert op == 'add', (tag, pc, op)
                        base = m.reg(ops[1])
                        assert isinstance(base, arm.Ptr) and base.region == 'fn:' + target and base.offset == 0, (tag, base)
                        m.set(ops[0], arm.Ptr('fn:' + target, 0))
                    pc += 4
                    continue
                assert rkind == 'ARM64_RELOC_BRANCH26' and op in ('bl', 'b'), (tag, pc, op, rel)
                assert isinstance(m.x['sp'], arm.Ptr) and m.x['sp'].region == 'stack' and m.x['sp'].offset % 16 == 0, (tag, 'SP misaligned', target)
                assert m.x[18].eq(saved_x[18]), (tag, 'x18 modified before call', target)
                if target in symbols and target != kernel:
                    sp_off = _check_call_sp(
                        m, f'{tag} {target}', *((m.x[i], f'x{i}') for i in range(8)),
                    )
                    _clobber_below_sp(m, sp_off)
                    ensure_loaded(target)
                    if op == 'bl':
                        m.x[30] = arm.Ptr('code', pc + 4)
                    pc = symbols[target]
                    continue
                if target == '_memcpy':
                    assert op == 'bl', (tag, op, target)
                    dst, src, count = m.x[0], m.x[1], arm.concrete(m.x[2])
                    assert isinstance(dst, arm.Ptr) and isinstance(src, arm.Ptr) and count is not None and count >= 0, (tag, dst, src, m.x[2])
                    sp_off = _check_call_sp(m, f'{tag} memcpy', (dst, 'dst'), (src, 'src'))
                    _disjoint_ranges(dst, count, src, count, f'{tag} memcpy')
                    data = [m.load(src + i, 1) for i in range(count)]
                    for i, b in enumerate(data):
                        m.store(dst + i, b, 1)
                    x18_keep = m.x[18]
                    arm.clobber(m, keep_x0=True)
                    _clobber_below_sp(m, sp_off)
                    m.x[18] = x18_keep
                    m.x[30] = arm.Ptr('code', pc + 4)
                    pc += 4
                    continue
                if target in ('_bzero', '_memset'):
                    assert op == 'bl', (tag, op, target)
                    dst = m.x[0]
                    if target == '_bzero':
                        val_b, count = BitVecVal(0, 8), arm.concrete(m.x[1])
                    else:
                        val_b, count = Extract(7, 0, m.x[1]), arm.concrete(m.x[2])
                    assert isinstance(dst, arm.Ptr) and count is not None and count >= 0, (tag, dst, count)
                    sp_off = _check_call_sp(m, f'{tag} {target}', (dst, 'dst'))
                    for i in range(count):
                        m.store(dst + i, val_b, 1)
                    x18_keep = m.x[18]
                    arm.clobber(m, keep_x0=(target == '_memset'))
                    _clobber_below_sp(m, sp_off)
                    m.x[18] = x18_keep
                    m.x[30] = arm.Ptr('code', pc + 4)
                    pc += 4
                    continue
                assert target == kernel and op == 'bl', (tag, pc, op, rel, kernel)
                handle_tail_kernel_call()
                pc += 4
                continue
            if op == 'blr':
                fn = m.reg(ops[0])
                assert isinstance(fn, arm.Ptr) and fn.region == 'fn:' + kernel and fn.offset == 0, (tag, pc, fn, kernel)
                handle_tail_kernel_call()
                pc += 4
                continue
            if op == 'movi.2d' and len(ops) == 2 and ops[0].startswith('v') and ops[1] == '#0000000000000000':
                m.v[int(ops[0][1:])] = [BitVecVal(0, 32)] * 4
                pc += 4
                continue
            nxt = arm.step(m, pc, op, ops)
            if nxt == 'ret':
                ret_target = m.x[30]
                if isinstance(ret_target, arm.Ptr) and ret_target.region == 'code':
                    sp_off = _check_call_sp(m, f'{tag} ret')
                    _clobber_below_sp(m, sp_off)
                    pc = ret_target.offset
                    continue
                returned = True
                break
            pc = pc + 4 if nxt is None else nxt
        assert called and returned, (tag, called, returned)
        _check_abi_preserved(m, saved_x, saved_v, 8192, tag)
        out_reg = m.regions['outputs']
        assert set(out_reg.bytes) == set(range(rem * out_w)), (tag, 'output range mismatch')
        _same_bytes([out_reg.bytes[i] for i in range(rem * out_w)], kout_bytes[:rem * out_w], f'{tag} outputs')


def check_all_leaf_shims(obj):
    """Verify all 32 compiled leaf FFI probes for `Tweak.Groups`."""
    for out_w in (16, 32):
        _check_direct_leaf(obj, f'_probe_sme2_tweak19_{out_w}',
                           '_blake3_servil_sme2_packed_tweak64_h19', 64, out_w, 19, True, False)
    for n in (16, 32, 64):
        for out_w in (16, 32):
            _check_direct_leaf(obj, f'_probe_sme2_tweak_{n}_{out_w}',
                               f'_blake3_servil_sme2_packed_tweak{n}', n, out_w, 16, True, True)
            for w, prefix in ((4, 'x4'), (11, 'p11')):
                kernel = f'_blake3_servil_neon_{prefix}_packed_tweak{n}'
                _check_direct_leaf(obj, f'_probe_neon_tweak_{n}_{out_w}_{w}',
                                   kernel, n, out_w, w, False, True)
                _check_tail_leaf(obj, f'_probe_neon_tweak_tail_{n}_{out_w}_{w}',
                                 kernel, n, out_w, w)


# All 10 release-archive packed-tweak kernels: (entry, end, nbytes, lpg, is_sme2).
KERNEL_SPECS = (
    ('_blake3_servil_neon_x4_packed_tweak16', '_blake3_servil_neon_x4_end', 16, 4, False),
    ('_blake3_servil_neon_x4_packed_tweak32', '_blake3_servil_neon_x4_end', 32, 4, False),
    ('_blake3_servil_neon_x4_packed_tweak64', '_blake3_servil_neon_x4_end', 64, 4, False),
    ('_blake3_servil_neon_p11_packed_tweak16', '_blake3_servil_neon_p11_packed_tweak16_end', 16, 11, False),
    ('_blake3_servil_neon_p11_packed_tweak32', '_blake3_servil_neon_p11_packed_tweak32_end', 32, 11, False),
    ('_blake3_servil_neon_p11_packed_tweak64', '_blake3_servil_neon_p11_packed_tweak64_end', 64, 11, False),
    ('_blake3_servil_sme2_packed_tweak16', '_blake3_servil_sme2_packed_tweak16_end', 16, 16, True),
    ('_blake3_servil_sme2_packed_tweak32', '_blake3_servil_sme2_packed_tweak32_end', 32, 16, True),
    ('_blake3_servil_sme2_packed_tweak64', '_blake3_servil_sme2_packed_tweak64_end', 64, 16, True),
    ('_blake3_servil_sme2_packed_tweak64_h19', '_blake3_servil_sme2_packed_tweak64_h19_end', 64, 19, True),
)


def _find_group_head(image, entry):
    """Locate the group-loop head PC (unique backward branch target of the group loop)."""
    back_targets = []
    for pc, (op, ops) in image.code.items():
        if op in ('b', 'cbnz', 'cbz', 'tbnz', 'tbz') or op.startswith('b.'):
            try:
                dst = int(ops[-1].split()[0], 16)
            except ValueError:
                continue
            if dst < pc and dst in image.code:
                back_targets.append((pc, dst))
    unique_dsts = sorted({dst for _, dst in back_targets})
    assert unique_dsts, (entry, 'no backward loop branch found')
    # When a kernel has a single outer group loop, there is 1 target (or take the outermost
    # loop whose span `(pc - dst)` is largest, covering the entire group body).
    if len(unique_dsts) == 1:
        return unique_dsts[0]
    return max(back_targets, key=lambda pair: pair[0] - pair[1])[1]


def prove_packed_tweak_kernel(image, name, stop, nbytes, lpg, is_sme2, trunc16):
    """Inductively prove one release-archive packed-tweak kernel for ALL valid
    64-bit Rust slice group counts (`1 <= g <= isize::MAX // (lpg * max(N, OUT))`),
    plus `groups == 0`, symbolic upper 32 bits of `root_flags`, and (for SME2)
    zero-write refusal on non-512-bit SVL (`SVL in {4, 8, 32, 64}`)."""
    out_stride = 16 if trunc16 else 32
    out_words = 4 if trunc16 else 8
    in_stride = lpg * nbytes
    ctr_stride = lpg * 8
    out_g_stride = lpg * out_stride
    max_groups = ((1 << 63) - 1) // max(in_stride, out_g_stride, ctr_stride)
    key = hybrid.byte_symbols('key', 32)
    key_words = [simplify(w) for w in spec.words(key)]
    in_arr = Array('in_bytes', BitVecSort(64), BitVecSort(8))
    ctr_arr = Array('ctr_bytes', BitVecSort(64), BitVecSort(8))
    flags8 = BitVec('flags', 8)
    hi_rf = BitVec('hi_rf', 32)
    rf_reg = Concat(hi_rf, ZeroExt(24, flags8) | BitVecVal(0x100 if trunc16 else 0, 32))
    zero = BitVecVal(0, 8)
    bl = BitVecVal(nbytes, 32)
    f32 = ZeroExt(24, flags8)

    def make_setup(groups_bv, concrete_groups=None, svl=16):
        if concrete_groups == 0:
            def _forbid_read(o):
                raise arm.Unproved(f'{name}: read from empty region at offset {o} when groups == 0')
            in_reg = arm.Region('input', 0, False, _forbid_read)
            ctr_reg = arm.Region('counters', 0, False, _forbid_read)
            out_sz = 0
        else:
            if concrete_groups is not None:
                in_sz = concrete_groups * in_stride
                ctr_sz = concrete_groups * ctr_stride
                out_sz = concrete_groups * out_g_stride
            else:
                in_sz = groups_bv * in_stride
                ctr_sz = groups_bv * ctr_stride
                out_sz = groups_bv * out_g_stride
            in_reg = arm.Region('input', in_sz, False, lambda o: Select(in_arr, arm.as_bv(o)))
            ctr_reg = arm.Region('counters', ctr_sz, False, lambda o: Select(ctr_arr, arm.as_bv(o)))
            in_reg.symbolic_initial = True
            ctr_reg.symbolic_initial = True
        regions = {
            'input': in_reg,
            'counters': ctr_reg,
            'key': arm.Region('key', 32, False, lambda o: key[o]),
            'out': arm.Region('out', out_sz, True, None),
        }
        s = hybrid.Setup(image, name, stop, regions)
        m = s.m
        if is_sme2:
            m.svl = svl
            m.x[0] = arm.Ptr('input', 0)
            m.x[1] = arm.Ptr('key', 0)
            m.x[2] = rf_reg
            m.x[3] = arm.Ptr('out', 0)
            m.x[4] = groups_bv
            m.x[5] = arm.Ptr('counters', 0)
        else:
            m.x[0] = arm.Ptr('input', 0)
            m.x[1] = groups_bv
            m.x[2] = arm.Ptr('key', 0)
            m.x[3] = rf_reg
            m.x[4] = arm.Ptr('out', 0)
            m.x[5] = arm.Ptr('counters', 0)
        return s

    # 1. `groups == 0`: zero output bytes written, ABI & streaming state clean.
    s_zero = make_setup(BitVecVal(0, 64), concrete_groups=0)
    s_zero.run_and_check_abi()
    assert not s_zero.m.regions['out'].bytes, (name, 'groups=0 wrote output')
    if is_sme2:
        assert hybrid.same(s_zero.m.x[0], BitVecVal(16, 64)), (name, 'groups=0 svl', s_zero.m.x[0])
        assert not s_zero.m.streaming and s_zero.m.za is None, (name, 'groups=0 left SME active')

    # 2. SME2 `SVL != 16` decline check across every architectural non-512b SVL.
    if is_sme2:
        for bad_svl in (4, 8, 32, 64):
            g_sym = BitVec(f'g_svl{bad_svl}', 64)
            s_bad = make_setup(g_sym, svl=bad_svl)
            s_bad.m.lengths.add(f'g_svl{bad_svl}')
            s_bad.m.assumptions.append(ULE(g_sym, max_groups))
            old_lanes = sme.LANES
            sme.LANES = bad_svl
            try:
                s_bad.run_and_check_abi()
            finally:
                sme.LANES = old_lanes
            assert not s_bad.m.regions['out'].bytes, (name, f'SVL={bad_svl} wrote output')
            assert hybrid.same(s_bad.m.x[0], BitVecVal(bad_svl, 64)), (name, f'SVL={bad_svl} ret', s_bad.m.x[0])
            assert not s_bad.m.streaming and s_bad.m.za is None, (name, f'SVL={bad_svl} left SME active')

    # 3. Concrete `groups == 1` check (covers single-group non-looping path).
    def check_group(endm, kval, total_g):
        out = endm.regions['out']
        k_bv = BitVecVal(kval, 64) if isinstance(kval, int) else kval
        g_bv = BitVecVal(total_g, 64) if isinstance(total_g, int) else total_g
        keys = set()
        for lane in range(lpg):
            if lpg == 19:
                # `h19` partitions `19 * g` lanes into `16 * g` SME2 lanes (`[0..16*g)`)
                # plus `3 * g` scalar integer lanes (`[16*g..19*g)`), bijectively covering `[0..19*g)`.
                if lane < 16:
                    lane_idx = k_bv * 16 + lane
                    in_off = lane_idx * nbytes
                    ctr_off = lane_idx * 8
                    out_off = lane_idx * out_stride
                else:
                    sub = k_bv * 3 + (lane - 16)
                    lane_idx = g_bv * 16 + sub
                    in_off = (g_bv << 10) + sub * nbytes
                    ctr_off = (g_bv << 7) + sub * 8
                    out_off = (g_bv << (8 if trunc16 else 9)) + sub * out_stride
                    assert hybrid.same(in_off, lane_idx * nbytes)
                    assert hybrid.same(ctr_off, lane_idx * 8)
                    assert hybrid.same(out_off, lane_idx * out_stride)
            else:
                lane_idx = k_bv * lpg + lane
                in_off = lane_idx * nbytes
                ctr_off = lane_idx * 8
                out_off = lane_idx * out_stride
            raw_in = [Select(in_arr, in_off + j) for j in range(nbytes)]
            padded = raw_in + [zero] * (64 - nbytes)
            ctr_b = [Select(ctr_arr, ctr_off + j) for j in range(8)]
            ctr = Concat(*reversed(ctr_b))
            want = spec.compress(key_words, spec.words(padded), ctr, bl, f32)[:out_words]
            offs = [arm.key(out_off + j) for j in range(out_stride)]
            keys.update(offs)
            if any(o not in out.bytes for o in offs):
                raise arm.Unproved(f'{name} (trunc16={trunc16}): lane {lane} output not wholly written')
            got = spec.words([out.bytes[o] for o in offs])
            for wi in range(out_words):
                if not hybrid.same(got[wi], want[wi]):
                    raise arm.Unproved(f'{name} (trunc16={trunc16}): lane {lane} word {wi} differs')
        if set(out.bytes) != keys:
            raise arm.Unproved(f'{name} (trunc16={trunc16}): wrote output bytes outside group')

    s1_one = make_setup(BitVecVal(1, 64), concrete_groups=1)
    s1_one.run_and_check_abi()
    check_group(s1_one.m, 0, 1)
    if is_sme2:
        assert hybrid.same(s1_one.m.x[0], BitVecVal(16, 64)), (name, 'groups=1 svl', s1_one.m.x[0])
        assert not s1_one.m.streaming and s1_one.m.za is None, (name, 'groups=1 left SME active')

    # 4. Inductive loop proof for ALL `2 <= g <= max_groups`.
    g = BitVec('len_g', 64)
    k = BitVec('len_k', 64)
    s = make_setup(g)
    m = s.m
    m.lengths.update({'len_g', 'len_k'})
    m.assumptions.extend([UGE(g, 2), ULE(g, max_groups)])
    head = _find_group_head(image, name)

    s0 = induction.run_to(m, s.entry, head)
    assert not s0.regions['out'].bytes, (name, 'wrote output before group loop')
    s1 = induction.run_to(induction.snapshot(s0), head, head)
    check_group(s1, 0, g)
    gen = induction.Generalized(s0, s1, k)
    # Software-pipelined kernels preload group `k`'s inputs into ZA/vector tiles
    # before the loop head; shift the array references by `k * stride` (same
    # 6-line pattern as `prove_sme2.py:prove_parents_every`).
    pipe_lpg = 16 if lpg == 19 else lpg
    idx_bv = BitVec('pipe_idx', 64)
    shifted_in = Lambda([idx_bv], Select(in_arr, idx_bv + (pipe_lpg * nbytes) * k))
    shifted_ctr = Lambda([idx_bv], Select(ctr_arr, idx_bv + (pipe_lpg * 8) * k))
    in_name, ctr_name = in_arr.decl().name(), ctr_arr.decl().name()
    if getattr(gen, 'za', None) is not None:
        for tile, rows in enumerate(s0.za):
            for row, values in enumerate(rows):
                for lane, value in enumerate(values):
                    syms = arm.term_symbols(value)
                    if in_name in syms or ctr_name in syms:
                        gen.za[tile][row][lane] = simplify(substitute(value, (in_arr, shifted_in), (ctr_arr, shifted_ctr)))
    for reg, lanes in s0.v.items():
        for lane, value in enumerate(lanes):
            syms = arm.term_symbols(value)
            if in_name in syms or ctr_name in syms:
                gen.v[reg][lane] = simplify(substitute(value, (in_arr, shifted_in), (ctr_arr, shifted_ctr)))
    bad = induction.mismatches(s0, gen, BitVecVal(0, 64))
    assert not bad, (name, 'initial state differs from loop invariant', bad)

    def check_step(endm, how):
        check_group(endm, k, g)
        if how == 'return':
            if not arm.holds(endm, g == k + 1):
                raise arm.Unproved(f'{name}: exited group loop before last group')
            if is_sme2:
                if arm.concrete(endm.x[0]) != 16:
                    raise arm.Unproved(f'{name}: returned {endm.x[0]}, not 16')
                if endm.streaming or endm.za is not None:
                    raise arm.Unproved(f'{name}: SME streaming/ZA left enabled')
            hybrid.check_abi(endm)

    kinds = induction.loop_step(gen, s0, k, list(s0.assumptions) + [ULT(k, g)], head, check_step)
    assert kinds['head'] >= 1 and kinds['return'] >= 1, (name, kinds)
    return f"{kinds['head']} head, {kinds['return']} return (all 0..={max_groups} groups)"
