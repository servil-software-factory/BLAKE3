"""Check release kernels and shims against the programs from the corresponding Lean run.

Read the instructions from the unchanged crate's archive. Expose private
inline shims in a separate `-Ccodegen-units=1` build for the ABI proofs:
on Arm64 Darwin both `hash_chunk_with` shims; on x86-64 Linux and Darwin
`pad_block` (all 65 lengths 0..=64), all three `Platform` `call` shims and
the two `compress_in_place` shims. On x86-64 also prove the SSE4.1 and
AVX-512 one-block compression kernels as found in the archive.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

if not __debug__:
    raise SystemExit('chunk proof requires assertions')

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import check
import aarch64 as arm
import prove_hybrid as hybrid
import tweak_leaf
import workers
from z3 import BitVec, BitVecVal, Concat, Extract, Or, Solver, UGE, UGT, ULE, ULT, ZeroExt, unsat

PROBE = '''
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_CHOICE(input: *const u8, blocks: usize, last: &[u8; BLOCK_LEN],
    n: u8, key: &CVWords, counter: u64, flags: u8, start: u8, end: u8, out: &mut [u8; OUT_LEN]) {
    // Sound: the probe caller supplies the same extents as hash_chunk_with.
    unsafe { hash_chunk_with::<CHOICE>(input, blocks, last, n, key, counter, flags, start, end, out) }
}
'''

# The one-block shim: the Lean `Runtime.kernel` slot behind C1 and C1u.
PROBE_IN_PLACE = '''
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_in_place_CHOICE(cv: &mut CVWords, block: &[u8; BLOCK_LEN], counter: u64, packed: u64) {
    call_in_place::<CHOICE>(cv, block, counter, packed)
}
'''

# The <= 32 B one-block shim: the Lean `Runtime.short` slot behind `OneBlock.Short`.
PROBE_SHORT = '''
#[cfg(target_arch = "aarch64")]
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_short_OUT(
    input: *const u8,
    len: usize,
    counter: u64,
    key: &CVWords,
    flags: u8,
    out: &mut [u8; OUT],
) {
    // Sound: the probe caller supplies `len <= 32` readable bytes at `input`.
    *out = compress_one_at_le32::<OUT>(unsafe { core::slice::from_raw_parts(input, len) }, counter, key, flags);
}
'''

# The two-chunk (1025..=2048 B) shim: the Lean `RootCalls.pair` slot behind `HashAll.Pairs`.
PROBE_TWO_CHUNKS = '''
#[unsafe(no_mangle)]
pub unsafe extern "C" fn probe_two_chunks(
    input: *const u8,
    len: usize,
    key: &CVWords,
    counter: u64,
    flags: u8,
    out: &mut [[u8; OUT_LEN]; 2],
) {
    // Sound: the probe caller supplies `len` readable bytes at `input` with `1025 <= len <= 2048`.
    *out = hash_two_chunks_unrolled(unsafe { core::slice::from_raw_parts(input, len) }, key, counter, flags);
}
'''

# The cold prefetch shim: the Lean `Runtime.prefetch` slot behind `Serial.Prefetch`.
PROBE_PREFETCH_COLD = '''
#[cfg(target_arch = "aarch64")]
#[unsafe(no_mangle)]
pub extern "C" fn probe_prefetch_cold(len: usize, platform: u8) {
    let p = if platform == 0 { Platform::NEON } else { Platform::SME2 };
    prefetch_cold(len, p, false);
}
'''

X86_PROBE = '''
#[unsafe(no_mangle)]
pub unsafe extern "sysv64" fn probe_pad_block(
    dst: &mut [MaybeUninit<u8>; BLOCK_LEN],
    src: *const u8,
    len: usize,
) -> *const u8 {
    // Sound: the probe caller supplies `len` readable bytes at `src`.
    pad_block(dst, unsafe { core::slice::from_raw_parts(src, len) }).as_ptr()
}

#[unsafe(no_mangle)]
pub unsafe extern "sysv64" fn probe_call_sse41(
    prefix: *const [u8; BLOCK_LEN], prefix_len: usize, key: &CVWords,
    last: &[u8; BLOCK_LEN], last_len: u8, flags: u8, out: &mut [u8; OUT_LEN],
) {
    // Sound: the probe caller supplies `prefix_len` blocks at `prefix`.
    *out = call(Platform::SSE41, unsafe { core::slice::from_raw_parts(prefix, prefix_len) }, key, last, last_len, flags);
}

#[unsafe(no_mangle)]
pub unsafe extern "sysv64" fn probe_call_avx2(
    prefix: *const [u8; BLOCK_LEN], prefix_len: usize, key: &CVWords,
    last: &[u8; BLOCK_LEN], last_len: u8, flags: u8, out: &mut [u8; OUT_LEN],
) {
    // Sound: the probe caller supplies `prefix_len` blocks at `prefix`.
    *out = call(Platform::AVX2, unsafe { core::slice::from_raw_parts(prefix, prefix_len) }, key, last, last_len, flags);
}

#[unsafe(no_mangle)]
pub unsafe extern "sysv64" fn probe_call_avx512(
    prefix: *const [u8; BLOCK_LEN], prefix_len: usize, key: &CVWords,
    last: &[u8; BLOCK_LEN], last_len: u8, flags: u8, out: &mut [u8; OUT_LEN],
) {
    // Sound: the probe caller supplies `prefix_len` blocks at `prefix`.
    *out = call(Platform::AVX512, unsafe { core::slice::from_raw_parts(prefix, prefix_len) }, key, last, last_len, flags);
}

#[unsafe(no_mangle)]
pub unsafe extern "sysv64" fn probe_compress_sse41(
    cv: &mut CVWords, block: &[u8; BLOCK_LEN], block_len: u8, counter: u64, flags: u8,
) {
    // Sound: the probe is disassembled, never run; a caller would supply an SSE4.1 CPU.
    unsafe { crate::sse41::compress_in_place(cv, block, block_len, counter, flags) }
}

#[unsafe(no_mangle)]
pub unsafe extern "sysv64" fn probe_compress_avx512(
    cv: &mut CVWords, block: &[u8; BLOCK_LEN], block_len: u8, counter: u64, flags: u8,
) {
    // Sound: the probe is disassembled, never run; a caller would supply an AVX-512 CPU.
    unsafe { crate::avx512::compress_in_place(cv, block, block_len, counter, flags) }
}
'''
COMPRESS = {isa: f'blake3_servil_compress_in_place_{isa}' for isa in ('sse41', 'avx512')}
# Where the image places an ELF object's `.rodata`. A Mach-O object already has one address space.
RODATA = 0x10000000


def handoff(code, kernel=None, tail_targets=None):
    """Prove every execution path of `hash_chunk_with` reaches a valid proved
    kernel tail-branch with the exact ABI arguments, independently of data:
    - straight-line `c1`/`c1u` fixture (`tail_targets is None`), or
    - branching dispatch across `b1_32`, `b1`, and `c1`/`c1u` partitioned into
      six exhaustive disjoint guards covering 100% of all 10-argument inputs.

    Darwin extends a byte argument to 32 bits in a register. Keep the high
    32 bits arbitrary. The last two arguments are at sp and sp+8. No read
    from stack padding or from any caller buffer is licensed here.
    """
    args = [BitVec(f'arg{i}', 64) for i in range(10)]
    src, blocks, last, n, key, counter, flags, start, end, out = args

    def byte(x):
        return Extract(7, 0, x)

    want_c1 = hybrid.c1_args(src, blocks, last, byte(n), key, counter, byte(flags), byte(start), byte(end), out)
    want_b1 = [last, key, ZeroExt(56, byte(n)), ZeroExt(56, byte(flags)), out]
    want_b1_32 = [last, key, ZeroExt(56, byte(flags)), out]

    if tail_targets is None:
        stack = arm.Region('args', 16, True, None)
        m = arm.Machine(code, {'args': stack})
        m.x = dict(enumerate(args[:8]))
        for i in (3, 6, 7):
            m.x[i] = Concat(Extract(63, 32, args[i]), ZeroExt(24, byte(args[i])))
        sp = m.x['sp'] = arm.Ptr('args', 0)
        m.store(sp, byte(end), 1)
        m.store(sp + 8, out, 8)
        stack.writable = False
        for pc in sorted(code):
            op, operands = code[pc]
            assert op in ('mov', 'ldr', 'ldrb', 'orr', 'lsl', 'bfi', 'ubfiz'), (pc, op)
            assert re.fullmatch('[wx]([0-9]|1[0-7])', operands[0]), operands
            assert arm.step(m, pc, op, operands) is None and m.x['sp'] is sp
        solver = Solver()
        solver.set(timeout=5000)
        solver.add(Or(*(m.x[i] != v for i, v in enumerate(want_c1))))
        assert solver.check() == unsat, 'chunk arguments differ'
        return

    b1_name, b1_32_name = '_blake3_servil_hybrid_b1', '_blake3_servil_hybrid_b1_32'
    # Six mutually disjoint cases whose union is 100% of all (end, start, counter, blocks, n) tuples.
    n8, s8, e8 = byte(n), byte(start), byte(end)
    cases = [
        ('b1_32', [e8 == 10, s8 == 1, counter == 0, blocks == 1, n8 == 32], {b1_32_name, b1_name, kernel}),
        ('b1', [e8 == 10, s8 == 1, counter == 0, blocks == 1, n8 != 32], {b1_name, kernel}),
        ('c1_end', [e8 != 10], {kernel}),
        ('c1_start', [e8 == 10, s8 != 1], {kernel}),
        ('c1_counter', [e8 == 10, s8 == 1, counter != 0], {kernel}),
        ('c1_blocks', [e8 == 10, s8 == 1, counter == 0, blocks != 1], {kernel}),
    ]
    entry_pc = min(code)
    allowed_ops = ('mov', 'ldr', 'ldrb', 'orr', 'lsl', 'bfi', 'ubfiz', 'cmp', 'ccmp', 'tst', 'cbz', 'cbnz')
    for tag, conds, allowed_targets in cases:
        stack = arm.Region('args', 16, True, None)
        m = arm.Machine(code, {'args': stack})
        m.lengths.update({'arg1', 'arg3', 'arg5', 'arg7', 'arg8'})
        m.assumptions.extend(conds)
        m.x = dict(enumerate(args[:8]))
        for i in (3, 6, 7):
            m.x[i] = Concat(Extract(63, 32, args[i]), ZeroExt(24, byte(args[i])))
        sp = m.x['sp'] = arm.Ptr('args', 0)
        m.store(sp, byte(end), 1)
        m.store(sp + 8, out, 8)
        stack.writable = False
        pc, target = entry_pc, None
        for _ in range(128):
            if pc in tail_targets:
                target = tail_targets[pc]
                break
            op, operands = code[pc]
            assert op in allowed_ops or op.startswith('b.'), (tag, pc, op)
            if not (op.startswith('b.') or op in ('cmp', 'ccmp', 'tst', 'cbz', 'cbnz')):
                assert re.fullmatch('[wx]([0-9]|1[0-7])', operands[0]), (tag, operands)
            nxt = arm.step(m, pc, op, operands)
            assert m.x['sp'] is sp, (tag, 'sp changed')
            pc = pc + 4 if nxt is None else nxt
        assert target in allowed_targets, (tag, target, allowed_targets)
        want = want_b1_32 if target == b1_32_name else want_b1 if target == b1_name else want_c1
        solver = Solver()
        solver.set(timeout=5000)
        solver.add(*conds, Or(*(m.x[i] != v for i, v in enumerate(want))))
        assert solver.check() == unsat, f'chunk arguments differ on {tag} -> {target}'


def handoff_in_place(code):
    """`call_in_place(cv, block, counter, packed)` must enter the kernel with
    one block: the block as both input and last, the chaining value as both
    key and output, and the counter and packed word untouched. No memory is
    read or written on the way."""
    cv, block, counter, packed = (BitVec(n, 64) for n in ('cv', 'block', 'counter', 'packed'))
    want = [block, BitVecVal(1, 64), cv, counter, packed, cv, block]
    stack = arm.Region('args', 16, False, None)
    m = arm.Machine(code, {'args': stack})
    m.x = dict(enumerate([cv, block, counter, packed] + [BitVec(f'other{i}', 64) for i in range(4, 8)]))
    sp = m.x['sp'] = arm.Ptr('args', 0)
    for pc in sorted(code):
        op, operands = code[pc]
        assert op in ('mov', 'orr'), (pc, op)
        assert re.fullmatch('[wx]([0-9]|1[0-7])', operands[0]), operands
        assert arm.step(m, pc, op, operands) is None and m.x['sp'] is sp
    solver = Solver()
    solver.set(timeout=5000)
    solver.add(Or(*(m.x[i] != v for i, v in enumerate(want))))
    assert solver.check() == unsat, 'one-block arguments differ'


def _check_sp_aligned(m, where):
    """Enforce AArch64 16-byte stack-pointer alignment (`SCTLR_EL1.SA=1`)."""
    sp = m.x['sp']
    assert isinstance(sp, arm.Ptr) and sp.region == 'stack', (where, 'non-stack sp', sp)
    off = sp.offset if isinstance(sp.offset, int) else arm.concrete(sp.offset)
    assert off is not None and off % 16 == 0, (where, f'misaligned sp offset {sp.offset!r}')


def _check_ret_x30(op, operands, where):
    if op == 'ret':
        assert not operands or operands == ['x30'], (where, f'non-x30 return `{op} {", ".join(operands)}`')


_X18_RE = re.compile(r'\b[xw]18\b')


def _check_no_x18(op, operands, where):
    """Darwin reserves `x18` as a platform register that the OS may zero asynchronously;
    neither shims nor kernels may touch `x18`/`w18`, even with save/restore."""
    assert not _X18_RE.search(', '.join(operands)), (where, f'Darwin reserved register x18/w18 referenced by `{op} {", ".join(operands)}`')


def handoff_short(code, relocs, start, out_bytes):
    """Prove `compress_one_at_le32<OUT>` for every length `0..=32`: strict `[0, n)`
    source reads, zero padding to 16 (n <= 16) or 32 (17 <= n <= 32) bytes, exact
    dispatch to `_blake3_servil_aarch64_compress_at{16,32}` with disjoint input/output
    buffers and exact `(ptr, counter, key, flags | trunc16_bit | (n << 16), out)`
    arguments, real `bl` link-register overwrite (`x30`), `ret` through `x30` only,
    16-byte live SP alignment at every `[sp]` access and call boundary, Darwin `x18`
    preservation, exact `out_bytes` writeback, and full AAPCS64 callee-saved restoration."""
    assert out_bytes in (16, 32), out_bytes
    trunc_bit = 0x100 if out_bytes == 16 else 0
    for n in range(33):
        in_bytes = [BitVec(f'in_{i}', 8) for i in range(n)]
        key_bytes = [BitVec(f'key_{i}', 8) for i in range(32)]
        digest = [BitVec(f'dig_{i}', 8) for i in range(out_bytes)]
        counter = BitVec('counter', 64)
        flags8 = BitVec('flags', 8)
        stack = arm.Region('stack', 4096, True, None, alignment=16)
        inp = arm.Region('input', n, False, lambda o, ib=in_bytes: ib[o], alignment=1)
        key = arm.Region('key', 32, False, lambda o, kb=key_bytes: kb[o], alignment=4)
        out = arm.Region('out', out_bytes, True, None, alignment=1)
        m = arm.Machine(code, {'stack': stack, 'input': inp, 'key': key, 'out': out})
        m.x = {i: BitVec(f'caller_x{i}', 64) for i in range(18)}
        m.x[0] = arm.Ptr('input', 0)
        m.x[1] = BitVecVal(n, 64)
        m.x[2] = counter
        m.x[3] = arm.Ptr('key', 0)
        m.x[4] = Concat(BitVec('high_flags', 32), ZeroExt(24, flags8))
        m.x[5] = arm.Ptr('out', 0)
        saved_x = {r: BitVec(f'save_x{r}', 64) for r in range(18, 30)}
        m.x.update(saved_x)
        m.x[30] = arm.Ptr('return', 0)
        m.x['sp'] = arm.Ptr('stack', 4096)
        m.v = {i: [BitVec(f'v{i}_{j}', 32) for j in range(4)] for i in range(32)}
        saved_v = {r: list(m.v[r][:2]) for r in range(8, 16)}

        pc, called, returned = start, None, False
        for _ in range(256):
            op, operands = code[pc]
            _check_no_x18(op, operands, f'short shim out={out_bytes} n={n} pc={pc:#x}')
            if op == 'bl':
                rel = relocs.get(pc)
                assert rel is not None and rel[0] == 'ARM64_RELOC_BRANCH26', (n, pc, rel)
                target = rel[1]
                _check_sp_aligned(m, f'bl {target} at {pc:#x} n={n}')
                assert not isinstance(m.x[18], arm.Ptr) and hybrid.same(m.x[18], saved_x[18]), (n, 'Darwin x18 modified before call')
                # Hardware `bl` writes the return address into LR (`x30`).
                m.x[30] = arm.Ptr('code', pc + 4)
                if target == '_memcpy':
                    dst, src, length = m.x[0], m.x[1], m.x[2]
                    assert isinstance(dst, arm.Ptr) and dst.region == 'stack', (n, dst)
                    assert isinstance(src, arm.Ptr) and src.region == 'input' and src.offset == 0, (n, src)
                    s_len = Solver()
                    s_len.set(timeout=5000)
                    s_len.add(length != BitVecVal(n, 64))
                    assert s_len.check() == unsat, (n, 'memcpy length differs')
                    for j in range(n):
                        m.store(dst + j, m.load(src + j, 1), 1)
                    x18_before = m.x[18]
                    arm.clobber(m, keep_x0=True)
                    m.x[18] = x18_before
                    pc += 4
                    continue
                want_target = '_blake3_servil_aarch64_compress_at16' if n <= 16 else '_blake3_servil_aarch64_compress_at32'
                assert target == want_target and called is None, (n, target, want_target, called)
                width = 16 if n <= 16 else 32
                k_in, k_ctr, k_key, k_fl, k_out = m.x[0], m.x[1], m.x[2], m.x[3], m.x[4]
                assert isinstance(k_in, arm.Ptr) and isinstance(k_in.offset, int), (n, k_in)
                assert not isinstance(k_ctr, arm.Ptr) and not isinstance(k_fl, arm.Ptr), (n, k_ctr, k_fl)
                assert isinstance(k_key, arm.Ptr) and k_key.region == 'key' and k_key.offset == 0, (n, k_key)
                assert isinstance(k_out, arm.Ptr) and k_out.region in ('stack', 'out') and isinstance(k_out.offset, int), (n, k_out)
                # `prove_compress_at_image` proves the kernel under disjoint `input`/`key`/`out` regions;
                # require strict non-overlap between `k_out[0..out_bytes)` and `k_in[0..width)` (and `key`).
                if k_out.region == k_in.region:
                    assert k_out.offset + out_bytes <= k_in.offset or k_in.offset + width <= k_out.offset, (
                        f'short kernel input/output buffers overlap at out={out_bytes} n={n}: '
                        f'in=[{k_in.offset}, {k_in.offset + width}) out=[{k_out.offset}, {k_out.offset + out_bytes})'
                    )
                got_in = [m.load(k_in + j, 1) for j in range(width)]
                assert all(not isinstance(g, arm.Ptr) for g in got_in), (n, got_in)
                want_in = in_bytes + [BitVecVal(0, 8)] * (width - n)
                want_fl32 = ZeroExt(24, flags8) | BitVecVal(trunc_bit | (n << 16), 32)
                s_arg = Solver()
                s_arg.set(timeout=5000)
                s_arg.add(Or(
                    k_ctr != counter,
                    Extract(31, 0, k_fl) != want_fl32,
                    *(g != w for g, w in zip(got_in, want_in)),
                ))
                assert s_arg.check() == unsat, f'short kernel arguments differ at out={out_bytes} n={n}'
                for j in range(out_bytes):
                    m.store(k_out + j, digest[j], 1)
                x18_before = m.x[18]
                arm.clobber(m, keep_x0=False)
                m.x[18] = x18_before
                called = target
                pc += 4
                continue
            assert pc not in relocs, (n, pc, relocs[pc])
            _check_ret_x30(op, operands, f'short shim out={out_bytes} n={n} pc={pc:#x}')
            if re.search(r'\[\s*sp\b', ', '.join(operands)):
                _check_sp_aligned(m, f'short shim {op} at {pc:#x} n={n}')
            if op == 'movi.2d' and len(operands) == 2 and operands[1] in ('#0', '#0x0', '#0000000000000000'):
                op, operands = 'movi', [operands[0] + '.2d', '#0']
            nxt = arm.step(m, pc, op, operands)
            if nxt == 'ret':
                returned = True
                break
            pc = pc + 4 if nxt is None else nxt

        assert returned and called is not None, (n, returned, called)
        assert isinstance(m.x[30], arm.Ptr) and m.x[30].region == 'return' and m.x[30].offset == 0, (n, m.x[30])
        assert isinstance(m.x['sp'], arm.Ptr) and m.x['sp'].region == 'stack' and m.x['sp'].offset == 4096, (n, m.x['sp'])
        assert set(out.bytes) == set(range(out_bytes)), (n, sorted(out.bytes))
        assert all(not isinstance(out.bytes[j], arm.Ptr) for j in range(out_bytes)), (n, out.bytes)
        assert all(not isinstance(m.x[r], arm.Ptr) for r in saved_x), (n, {r: m.x[r] for r in saved_x})
        s_end = Solver()
        s_end.set(timeout=5000)
        diffs = [out.bytes[j] != digest[j] for j in range(out_bytes)]
        diffs.extend(m.x[r] != v for r, v in saved_x.items())
        diffs.extend(m.v[r][j] != saved_v[r][j] for r in range(8, 16) for j in range(2))
        s_end.add(Or(*diffs))
        assert s_end.check() == unsat, f'short shim output or callee-saved ABI differs at out={out_bytes} n={n}'


def _same_bytes(got, want, label):
    assert len(got) == len(want), (label, len(got), len(want))
    assert all(not isinstance(b, arm.Ptr) for b in got), (label, 'pointer in byte slice')
    diffs = [g != w for g, w in zip(got, want) if not g.eq(w)]
    if not diffs:
        return
    s = Solver()
    s.set(timeout=5000)
    s.add(Or(*diffs))
    assert s.check() == unsat, label


def _same_bv(got, want, label):
    assert not isinstance(got, arm.Ptr), (label, got)
    if got.eq(want):
        return
    s = Solver()
    s.set(timeout=5000)
    s.add(got != want)
    assert s.check() == unsat, label


def _disjoint_range(a, alen, b, blen, label):
    if a.region == b.region:
        assert a.offset + alen <= b.offset or b.offset + blen <= a.offset, (label, a, alen, b, blen)


def _two_chunks_one_case(code, rels, symbols, start, total_len, sha3, syms):
    """Symbolically prove `hash_two_chunks_unrolled` for one `(total_len, sha3)` pair
    across all symbolic input bytes, key, 64-bit counter, 8-bit flags, and all non-SHA3
    bits of `platform::DETECTED`."""
    in_bytes, key_bytes, counter, flags8, high_flags, det_other, mid0, mid1, cv0, cv1, saved_x, caller_x, init_v = syms
    rest = total_len - 1024
    rblocks = (rest + 63) // 64
    last_len = rest - 64 * (rblocks - 1)
    zero8 = BitVecVal(0, 8)
    c0_blocks = [in_bytes[64 * b:64 * b + 64] for b in range(16)]
    c1_blocks = [in_bytes[1024 + 64 * b:1024 + 64 * b + 64] for b in range(rblocks - 1)]
    c1_blocks.append(in_bytes[1024 + 64 * (rblocks - 1):total_len] + [zero8] * (64 - last_len))

    det_val = (det_other & BitVecVal(0xfbff, 16)) | BitVecVal(0x0400 if sha3 else 0, 16)
    det_bytes = [Extract(7, 0, det_val), Extract(15, 8, det_val)]

    stack = arm.Region('stack', 8192, True, None, alignment=16)
    inp = arm.Region('input', total_len, False, lambda o, ib=in_bytes: ib[o], alignment=1)
    key = arm.Region('key', 32, False, lambda o, kb=key_bytes: kb[o], alignment=4)
    out = arm.Region('out', 64, True, None, alignment=1)
    det = arm.Region('detected', 2, False, lambda o, db=det_bytes: db[o], alignment=2)
    m = arm.Machine(code, {'stack': stack, 'input': inp, 'key': key, 'out': out, 'detected': det})
    m.x = dict(caller_x)
    m.x[0] = arm.Ptr('input', 0)
    m.x[1] = BitVecVal(total_len, 64)
    m.x[2] = arm.Ptr('key', 0)
    m.x[3] = counter
    m.x[4] = Concat(high_flags, ZeroExt(24, flags8))
    m.x[5] = arm.Ptr('out', 0)
    m.x.update(saved_x)
    m.x[30] = arm.Ptr('return', 0)
    m.x['sp'] = arm.Ptr('stack', 8192)
    m.v = {i: list(v) for i, v in init_v.items()}

    # Abstract C2SP chunk-chain state produced by proved kernels.
    mid_blocks = None      # blocks already compressed into (mid0, mid1) by k2
    done = [False, False]  # whether cv0 / cv1 have been produced
    tag = f'two_chunks len={total_len} sha3={sha3}'

    def handle_kernel(target, is_tail, pc):
        nonlocal mid_blocks
        _check_sp_aligned(m, f'{tag} call {target} at {pc:#x}')
        assert not isinstance(m.x[18], arm.Ptr) and m.x[18].eq(saved_x[18]), (tag, 'Darwin x18 modified')
        if target in ('_blake3_servil_hybrid_k2', '_blake3_servil_hybrid_kn2'):
            assert not is_tail, (tag, target, 'unexpected tail branch')
            if target == '_blake3_servil_hybrid_k2':
                assert sha3, (tag, 'SHA-3 k2 called without FEAT_SHA3')
            tbl, blks_v, k_key, k_ctr, k_pack, k_out = (m.x[i] for i in range(6))
            blks = arm.concrete(blks_v)
            assert blks is not None and 1 <= blks <= 16, (tag, target, blks_v)
            if target == '_blake3_servil_hybrid_kn2':
                assert blks == 16, (tag, 'kn2 only proved at 16 blocks', blks)
            assert isinstance(tbl, arm.Ptr) and isinstance(tbl.offset, int), (tag, tbl)
            p0 = m.load(tbl, 8)
            p1 = m.load(tbl + 8, 8)
            assert isinstance(p0, arm.Ptr) and isinstance(p0.offset, int), (tag, p0)
            assert isinstance(p1, arm.Ptr) and isinstance(p1.offset, int), (tag, p1)
            assert isinstance(k_key, arm.Ptr) and isinstance(k_key.offset, int), (tag, k_key)
            assert isinstance(k_out, arm.Ptr) and isinstance(k_out.offset, int), (tag, k_out)
            _disjoint_range(k_out, 64, p0, 64 * blks, f'{tag} k2 out/p0')
            _disjoint_range(k_out, 64, p1, 64 * blks, f'{tag} k2 out/p1')
            _disjoint_range(k_out, 64, k_key, 32, f'{tag} k2 out/key')
            _disjoint_range(k_out, 64, tbl, 16, f'{tag} k2 out/tbl')
            _same_bytes([m.load(k_key + j, 1) for j in range(32)], key_bytes, f'{tag} {target} key')
            _same_bv(k_ctr, counter, f'{tag} {target} counter')
            if blks == 16:
                assert rest == 1024 and mid_blocks is None and not any(done), (tag, target, rest)
                want_pack = ZeroExt(32, Concat(BitVecVal(64, 8), BitVecVal(2, 8), BitVecVal(1, 8), flags8))
                _same_bv(k_pack, want_pack, f'{tag} {target} packed')
                want0 = [b for blk in c0_blocks for b in blk]
                want1 = [b for blk in c1_blocks for b in blk]
                _same_bytes([m.load(p0 + j, 1) for j in range(1024)], want0, f'{tag} {target} lane0')
                _same_bytes([m.load(p1 + j, 1) for j in range(1024)], want1, f'{tag} {target} lane1')
                for j in range(32):
                    m.store(k_out + j, cv0[j], 1)
                    m.store(k_out + 32 + j, cv1[j], 1)
                done[0] = done[1] = True
            else:
                assert blks <= rblocks - 1 and mid_blocks is None and not any(done), (tag, target, blks, rblocks)
                want_pack = ZeroExt(32, Concat(BitVecVal(64, 8), BitVecVal(0, 8), BitVecVal(1, 8), flags8))
                _same_bv(k_pack, want_pack, f'{tag} {target} packed')
                want0 = [b for blk in c0_blocks[:blks] for b in blk]
                want1 = [b for blk in c1_blocks[:blks] for b in blk]
                _same_bytes([m.load(p0 + j, 1) for j in range(64 * blks)], want0, f'{tag} {target} lane0')
                _same_bytes([m.load(p1 + j, 1) for j in range(64 * blks)], want1, f'{tag} {target} lane1')
                for j in range(32):
                    m.store(k_out + j, mid0[j], 1)
                    m.store(k_out + 32 + j, mid1[j], 1)
                mid_blocks = blks
        elif target == '_blake3_servil_hybrid_c1u':
            k_in, blks_v, k_key, k_ctr, k_pack, k_out, k_last = (m.x[i] for i in range(7))
            blks = arm.concrete(blks_v)
            assert blks is not None and 1 <= blks <= 16, (tag, target, blks_v)
            for ptr_name, ptr in (('in', k_in), ('key', k_key), ('out', k_out), ('last', k_last)):
                assert isinstance(ptr, arm.Ptr) and isinstance(ptr.offset, int), (tag, target, ptr_name, ptr)
            _disjoint_range(k_out, 32, k_key, 32, f'{tag} c1u out/key')
            _disjoint_range(k_out, 32, k_last, 64, f'{tag} c1u out/last')
            if blks > 1:
                _disjoint_range(k_out, 32, k_in, 64 * (blks - 1), f'{tag} c1u out/in')
            # Identify chunk 0 (`counter`) vs chunk 1 (`counter + 1`).
            s0 = Solver()
            s0.set(timeout=5000)
            s0.add(k_ctr != counter)
            if s0.check() == unsat:
                idx = 0
                all_blocks, t_last_len, out_sym = c0_blocks, 64, cv0
            else:
                _same_bv(k_ctr, counter + BitVecVal(1, 64), f'{tag} c1u counter')
                idx = 1
                all_blocks, t_last_len, out_sym = c1_blocks, last_len, cv1
            assert not done[idx], (tag, f'chunk {idx} hashed twice')
            got_key = [m.load(k_key + j, 1) for j in range(32)]
            if mid_blocks is not None:
                start_b = mid_blocks
                _same_bytes(got_key, mid0 if idx == 0 else mid1, f'{tag} c1u mid key chunk {idx}')
                want_start = 0
            else:
                start_b = 0
                _same_bytes(got_key, key_bytes, f'{tag} c1u key chunk {idx}')
                want_start = 1
            assert start_b + blks == len(all_blocks), (tag, idx, start_b, blks, len(all_blocks))
            want_pack = ZeroExt(32, Concat(BitVecVal(t_last_len, 8), BitVecVal(2, 8), BitVecVal(want_start, 8), flags8))
            _same_bv(k_pack, want_pack, f'{tag} c1u packed chunk {idx}')
            if blks > 1:
                want_pre = [b for blk in all_blocks[start_b:start_b + blks - 1] for b in blk]
                _same_bytes([m.load(k_in + j, 1) for j in range(64 * (blks - 1))], want_pre, f'{tag} c1u prefix chunk {idx}')
            # `prove_c1` at `blocks == 1` gives `input` size 0 (never read) and reads only `k_last`.
            _same_bytes([m.load(k_last + j, 1) for j in range(64)], all_blocks[-1], f'{tag} c1u last chunk {idx}')
            for j in range(32):
                m.store(k_out + j, out_sym[j], 1)
            done[idx] = True
        else:
            raise AssertionError((tag, 'unexpected kernel call', target))
        x18_before = m.x[18]
        ret_to = m.x[30] if is_tail else arm.Ptr('code', pc + 4)
        arm.clobber(m, keep_x0=False)
        m.x[18] = x18_before
        m.x[30] = ret_to
        return ret_to

    pc, returned = start, False
    for _ in range(512):
        op, operands = code[pc]
        _check_no_x18(op, operands, f'{tag} pc={pc:#x}')
        rel = rels.get(pc)
        if rel is not None:
            rkind, target = rel
            if rkind == 'ARM64_RELOC_PAGE21':
                assert op == 'adrp' and target.endswith('8platform8DETECTED'), (tag, pc, op, rel)
                m.set(operands[0], arm.Ptr('detected', 0))
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_PAGEOFF12':
                assert op == 'ldrh' and target.endswith('8platform8DETECTED'), (tag, pc, op, rel)
                base_reg = operands[1].strip('[]').split(',')[0].strip()
                base = m.reg(base_reg)
                assert isinstance(base, arm.Ptr) and base.region == 'detected' and base.offset == 0, (tag, pc, base)
                nxt = arm.step(m, pc, op, operands)
                assert nxt is None
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_GOT_LOAD_PAGE21':
                assert op == 'adrp' and target in ('_blake3_servil_hybrid_k2', '_blake3_servil_hybrid_kn2'), (tag, pc, op, rel)
                m.set(operands[0], arm.Ptr('got:' + target, 0))
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_GOT_LOAD_PAGEOFF12':
                assert op == 'ldr' and target in ('_blake3_servil_hybrid_k2', '_blake3_servil_hybrid_kn2'), (tag, pc, op, rel)
                base_reg = operands[1].strip('[]').split(',')[0].strip()
                base = m.reg(base_reg)
                assert isinstance(base, arm.Ptr) and base.region == 'got:' + target and base.offset == 0, (tag, pc, base)
                m.set(operands[0], arm.Ptr('fn:' + target, 0))
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_BRANCH26':
                assert op in ('bl', 'b'), (tag, pc, op, rel)
                if target in symbols:
                    _check_sp_aligned(m, f'{tag} {op} {target} at {pc:#x}')
                    assert not isinstance(m.x[18], arm.Ptr) and m.x[18].eq(saved_x[18]), (tag, 'Darwin x18 modified')
                    if op == 'bl':
                        m.x[30] = arm.Ptr('code', pc + 4)
                    pc = symbols[target]
                    continue
                if target == '_memcpy':
                    assert op == 'bl', (tag, pc, op, target)
                    _check_sp_aligned(m, f'{tag} bl _memcpy at {pc:#x}')
                    assert not isinstance(m.x[18], arm.Ptr) and m.x[18].eq(saved_x[18]), (tag, 'Darwin x18 modified')
                    dst, src, length = m.x[0], m.x[1], m.x[2]
                    n = arm.concrete(length)
                    assert isinstance(dst, arm.Ptr) and dst.region == 'stack', (tag, dst)
                    assert isinstance(src, arm.Ptr) and src.region == 'input', (tag, src)
                    assert n is not None and 0 <= n <= 64, (tag, length)
                    for j in range(n):
                        m.store(dst + j, m.load(src + j, 1), 1)
                    x18_before = m.x[18]
                    arm.clobber(m, keep_x0=True)
                    m.x[18] = x18_before
                    m.x[30] = arm.Ptr('code', pc + 4)
                    pc += 4
                    continue
                ret_to = handle_kernel(target, is_tail=(op == 'b'), pc=pc)
                if isinstance(ret_to, arm.Ptr) and ret_to.region == 'return' and ret_to.offset == 0:
                    returned = True
                    break
                assert isinstance(ret_to, arm.Ptr) and ret_to.region == 'code', (tag, ret_to)
                pc = ret_to.offset
                continue
            raise AssertionError((tag, pc, op, rel))
        if op == 'blr':
            fn = m.reg(operands[0])
            assert isinstance(fn, arm.Ptr) and fn.region.startswith('fn:') and fn.offset == 0, (tag, pc, fn)
            ret_to = handle_kernel(fn.region[3:], is_tail=False, pc=pc)
            assert isinstance(ret_to, arm.Ptr) and ret_to.region == 'code', (tag, ret_to)
            pc = ret_to.offset
            continue
        _check_ret_x30(op, operands, f'{tag} pc={pc:#x}')
        if re.search(r'\[\s*sp\b', ', '.join(operands)):
            _check_sp_aligned(m, f'{tag} {op} at {pc:#x}')
        if op == 'movi.2d' and len(operands) == 2 and operands[1] in ('#0', '#0x0', '#0000000000000000'):
            op, operands = 'movi', [operands[0] + '.2d', '#0']
        nxt = arm.step(m, pc, op, operands)
        if nxt == 'ret':
            to = m.x[30]
            if isinstance(to, arm.Ptr) and to.region == 'code':
                pc = to.offset
                continue
            assert isinstance(to, arm.Ptr) and to.region == 'return' and to.offset == 0, (tag, to)
            returned = True
            break
        pc = pc + 4 if nxt is None else nxt

    assert returned and done == [True, True], (tag, returned, done)
    assert isinstance(m.x['sp'], arm.Ptr) and m.x['sp'].region == 'stack' and m.x['sp'].offset == 8192, (tag, m.x['sp'])
    assert set(out.bytes) == set(range(64)), (tag, len(out.bytes))
    _same_bytes([out.bytes[j] for j in range(32)], cv0, f'{tag} out[0..32] differs')
    _same_bytes([out.bytes[32 + j] for j in range(32)], cv1, f'{tag} out[32..64] differs')
    for r, v in saved_x.items():
        _same_bv(m.x[r], v, f'{tag} callee-saved x{r} differs')
    for r in range(8, 16):
        for j in range(2):
            _same_bv(m.v[r][j], init_v[r][j], f'{tag} callee-saved d{r} differs')


def _two_chunks_slice_worker(item):
    code, rels, symbols, start, sha3, lo, hi = item
    syms = (
        [BitVec(f'in_{i}', 8) for i in range(2048)],
        [BitVec(f'key_{i}', 8) for i in range(32)],
        BitVec('counter', 64),
        BitVec('flags', 8),
        BitVec('high_flags', 32),
        BitVec('det_other', 16),
        [BitVec(f'mid0_{i}', 8) for i in range(32)],
        [BitVec(f'mid1_{i}', 8) for i in range(32)],
        [BitVec(f'cv0_{i}', 8) for i in range(32)],
        [BitVec(f'cv1_{i}', 8) for i in range(32)],
        {r: BitVec(f'save_x{r}', 64) for r in range(18, 30)},
        {i: BitVec(f'caller_x{i}', 64) for i in range(18)},
        {i: [BitVec(f'v{i}_{j}', 32) for j in range(4)] for i in range(32)},
    )
    for total_len in range(lo, hi):
        _two_chunks_one_case(code, rels, symbols, start, total_len, sha3, syms)
    return (sha3, lo, hi)


def handoff_two_chunks(code, rels, symbols, start, jobs=1):
    """Prove `hash_two_chunks_unrolled` across all 1,024 two-chunk lengths `1025..=2048`
    and both `sha3_detected() ∈ {false, true}` (2,048 exhaustive length×ISA cases) for
    symbolic input bytes, key, 64-bit counter, 8-bit flags, and arbitrary non-SHA3
    `DETECTED` bits."""
    step = 128
    slices = [(code, rels, symbols, start, sha3, lo, min(lo + step, 2049))
              for sha3 in (False, True) for lo in range(1025, 2049, step)]
    if jobs > 1:
        done = list(workers.each(_two_chunks_slice_worker, slices, jobs))
        assert len(done) == len(slices)
    else:
        for sl in slices:
            _two_chunks_slice_worker(sl)


def prove_compress_at_image(image, name, stop, nbytes, trunc16):
    """Prove release-archive `_blake3_servil_aarch64_compress_at{16,32}` equal to
    the C2SP BLAKE3 Lean specification for all symbolic `input`, `key`, 64-bit
    `counter`, 8-bit `flags`, and 8-bit `block_len` (arbitrary upper 32 bits of `x3`),
    enforcing 16-byte SP alignment at every `[sp]` access, `ret` through `x30` only,
    leaf-only execution (no calls), and full AAPCS64 + Darwin `x18` ABI preservation."""
    out_bytes = 16 if trunc16 else 32
    out_words = 4 if trunc16 else 8
    raw = hybrid.byte_symbols('in_', nbytes)
    key = hybrid.byte_symbols('key', 32)
    regions = {
        'input': arm.Region('input', nbytes, False, lambda o: raw[o]),
        'key': arm.Region('key', 32, False, lambda o: key[o]),
        'out': arm.Region('out', out_bytes, True, None),
    }
    s = hybrid.Setup(image, name, stop, regions)
    ctr = BitVec('ctr', 64)
    flags = BitVec('flags', 8)
    blen = BitVec('blen', 8)
    m = s.m
    m.x[0] = arm.Ptr('input', 0)
    m.x[1] = ctr
    m.x[2] = arm.Ptr('key', 0)
    fl32 = ZeroExt(24, flags) | BitVecVal(0x100 if trunc16 else 0, 32) | (ZeroExt(24, blen) << 16)
    m.x[3] = Concat(BitVec('high_fl', 32), fl32)
    m.x[4] = arm.Ptr('out', 0)
    pc = s.entry
    while True:
        m.steps += 1
        assert m.steps <= 100_000, (name, 'too many steps')
        assert pc in m.code, (name, f'pc {pc:#x} outside kernel')
        mnem, ops = m.code[pc]
        _check_no_x18(mnem, ops, f'{name} at {pc:#x}')
        assert mnem not in ('bl', 'blr'), (name, mnem, pc)
        _check_ret_x30(mnem, ops, f'{name} at {pc:#x}')
        if re.search(r'\[\s*sp\b', ', '.join(ops)):
            _check_sp_aligned(m, f'{name} {mnem} at {pc:#x}')
        nxt = arm.step(m, pc, mnem, ops)
        if nxt == 'ret':
            to = m.x[30]
            assert isinstance(to, arm.Ptr) and to.region == 'return' and to.offset == 0, (name, to)
            break
        pc = nxt if nxt is not None else pc + 4
    hybrid.check_abi(m)
    out = m.regions['out']
    assert set(out.bytes) == set(range(out_bytes)), (name, sorted(out.bytes))
    padded = raw + [BitVecVal(0, 8)] * (64 - nbytes)
    want = hybrid.spec.compress(hybrid.spec.words(key), hybrid.spec.words(padded), ctr, ZeroExt(24, blen), ZeroExt(24, flags))[:out_words]
    got = hybrid.spec.words([out.bytes[j] for j in range(out_bytes)])
    assert all(hybrid.same(got[wi], want[wi]) for wi in range(out_words)), (name, trunc16, 'compress_at word differs')
    return m.steps


def run(*cmd, **kw):
    return subprocess.check_output(cmd, timeout=120, **kw)


def _parse_macho_rodata_relocs(rel_dump, ro_sec_map, ro_base, ro_end, ro_raw, text_symbols, all_symbols, text_size, text_base):
    """Apply Mach-O `--macho -r` relocations per `(segname, sectname)` section, fail-closed.

    Returns `(ro_ptrs, ro_poisoned)` where `ro_poisoned` lists every byte offset inside
    `[0, ro_end - ro_base)` touched by an unsupported relocation kind (e.g.
    `ARM64_RELOC_SUBTRACTOR`, `pcrel=True`, non-8-byte, `extern=False`, `scattered=True`),
    an unresolved/out-of-range symbol, or a text relocation outside `[0, text_size]`.
    Once an offset is poisoned it is never un-poisoned by a paired relocation.
    """
    ro_size = ro_end - ro_base
    ro_ptrs = {}
    ro_poisoned = set()
    cur_sec = None
    in_table = False

    def poison_span(start_pos, width):
        lo = max(0, start_pos)
        hi = min(ro_size, start_pos + width)
        for j in range(lo, hi):
            ro_poisoned.add(j)
            ro_ptrs.pop(j, None)

    for raw_line in rel_dump.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_hdr = re.match(r'^Relocation information \(([^,]+),([^)]+)\)\s+(\d+)\s+entries$', line)
        if m_hdr:
            seg, sect = m_hdr.group(1).strip(), m_hdr.group(2).strip()
            cur_sec = ro_sec_map.get((seg, sect))
            in_table = False
            continue
        if cur_sec is None:
            continue
        if line.startswith('address '):
            in_table = True
            continue
        if not in_table:
            continue
        m_row = re.match(
            r'^([0-9a-fA-F]+)\s+(True|False)\s+(.+?)\s+(True|False)\s+(\S+)\s+(True|False)\s+(.+)$',
            line,
        )
        assert m_row is not None, f'unparsed Mach-O relocation row: {line!r}'
        off = int(m_row.group(1), 16)
        pcrel, length_s, extern, rtype, scattered, target = (
            m_row.group(2), m_row.group(3).strip(), m_row.group(4),
            m_row.group(5), m_row.group(6), m_row.group(7).strip(),
        )
        sec_addr, sec_size = cur_sec
        pos = (sec_addr - ro_base) + off
        is_u64 = (pcrel == 'False' and extern == 'True' and scattered == 'False'
                  and rtype == 'UNSIGND' and re.search(r'\b3\b', length_s) is not None)
        if not is_u64 or not (0 <= off <= sec_size - 8):
            poison_span(pos, 8)
            continue
        if any((pos + j) in ro_poisoned for j in range(8)):
            poison_span(pos, 8)
            continue
        addend = int.from_bytes(ro_raw[pos:pos + 8], 'little')
        if target in text_symbols:
            resolved = text_symbols[target] + addend
            if 0 <= resolved <= text_size:
                val = text_base + resolved
                ro_raw[pos:pos + 8] = val.to_bytes(8, 'little')
            else:
                poison_span(pos, 8)
        elif target in all_symbols and ro_base <= all_symbols[target] + addend < ro_end:
            ptr = arm.Ptr('rodata', all_symbols[target] + addend - ro_base)
            for j in range(8):
                ro_ptrs[pos + j] = (ptr, j)
        else:
            poison_span(pos, 8)
    return ro_ptrs, ro_poisoned


def _prefetch_one_case(code, rels, symbols, start, rodata_raw, rodata_ptrs, rodata_syms, rodata_base,
                       rodata_size, text_addrs, text_size, platform, sha3, whole, rem_lo, rem_hi, syms,
                       rodata_valid=None, rodata_poisoned=None):
    """Symbolically prove `prefetch_cold(len, platform, false)` returns cleanly with zero
    panics, zero non-stack writes, bounded `prfm` loops targeting valid text addresses
    (within `.text + 512 B` non-faulting stride overshoot), Darwin `x18` preservation,
    16-byte SP alignment, and full AAPCS64 callee-saved restoration for every
    `len ∈ [whole*1024 + rem_lo, whole*1024 + rem_hi]` and every non-SHA3 `DETECTED` bit."""
    TEXT_BASE = 0x1_0000_0000
    det_other, high_plat, saved_x, caller_x, init_v = syms
    rem = BitVec('rem', 10)
    length = Concat(BitVecVal(whole, 54), rem)
    det_val = (det_other & BitVecVal(0xfbff, 16)) | BitVecVal(0x0400 if sha3 else 0, 16)
    det_bytes = [Extract(7, 0, det_val), Extract(15, 8, det_val)]
    valid = set(range(rodata_size)) if rodata_valid is None else rodata_valid
    poisoned = set() if rodata_poisoned is None else rodata_poisoned

    def _ro_initial(o, raw=rodata_raw, v=valid, p=poisoned):
        if o not in v:
            raise arm.Unproved(f'read from unmapped rodata gap at offset {o:#x}')
        if o in p:
            raise arm.Unproved(f'read from unresolved/unsupported rodata relocation at offset {o:#x}')
        return BitVecVal(raw[o], 8)

    stack = arm.Region('stack', 8192, True, None, alignment=16)
    det = arm.Region('detected', 2, False, lambda o, db=det_bytes: db[o], alignment=2)
    ro = arm.Region('rodata', rodata_size, False, _ro_initial, alignment=8)
    ro.bytes.update({k: v for k, v in rodata_ptrs.items() if k in valid and k not in poisoned})
    m = arm.Machine(code, {'stack': stack, 'detected': det, 'rodata': ro})
    m.lengths.add('rem')
    m.assumptions.extend([UGE(rem, BitVecVal(rem_lo, 10)), ULE(rem, BitVecVal(rem_hi, 10))])
    m.x = dict(caller_x)
    m.x[0] = length
    m.x[1] = Concat(high_plat, BitVecVal(platform, 32))
    m.x.update(saved_x)
    m.x[30] = arm.Ptr('return', 0)
    m.x['sp'] = arm.Ptr('stack', 8192)
    m.v = {i: list(v) for i, v in init_v.items()}

    tag = f'prefetch plat={platform} sha3={sha3} whole={whole} rem=[{rem_lo},{rem_hi}]'
    pc, returned = start, False
    for _ in range(8192):
        op, operands = code[pc]
        _check_no_x18(op, operands, f'{tag} pc={pc:#x}')
        rel = rels.get(pc)
        if rel is not None:
            rkind, target = rel
            if rkind == 'ARM64_RELOC_PAGE21':
                assert op == 'adrp', (tag, pc, op, rel)
                if target.endswith('8platform8DETECTED'):
                    m.set(operands[0], arm.Ptr('detected', 0))
                else:
                    assert target in rodata_syms, (tag, pc, rel)
                    m.set(operands[0], arm.Ptr('rodata', rodata_syms[target] - rodata_base))
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_PAGEOFF12':
                if target.endswith('8platform8DETECTED'):
                    assert op == 'ldrh', (tag, pc, op, rel)
                    base_reg = operands[1].strip('[]').split(',')[0].strip()
                    base = m.reg(base_reg)
                    assert isinstance(base, arm.Ptr) and base.region == 'detected' and base.offset == 0, (tag, pc, base)
                    assert arm.step(m, pc, op, operands) is None
                elif op == 'add':
                    assert target in rodata_syms and operands[2] in ('#0x0', '#0'), (tag, pc, op, operands, rel)
                    base = m.reg(operands[1])
                    want_off = rodata_syms[target] - rodata_base
                    assert isinstance(base, arm.Ptr) and base.region == 'rodata' and base.offset == want_off, (tag, pc, base)
                    m.set(operands[0], base)
                else:
                    assert target in rodata_syms and op in ('ldr', 'ldrh', 'ldrb'), (tag, pc, op, rel)
                    base_reg = operands[1].strip('[]').split(',')[0].strip()
                    base = m.reg(base_reg)
                    want_off = rodata_syms[target] - rodata_base
                    assert isinstance(base, arm.Ptr) and base.region == 'rodata' and base.offset == want_off, (tag, pc, base)
                    assert arm.step(m, pc, op, operands) is None
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_GOT_LOAD_PAGE21':
                assert op == 'adrp' and target in text_addrs, (tag, pc, op, rel)
                m.set(operands[0], arm.Ptr('got:' + target, 0))
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_GOT_LOAD_PAGEOFF12':
                assert op == 'ldr' and target in text_addrs, (tag, pc, op, rel)
                base_reg = operands[1].strip('[]').split(',')[0].strip()
                base = m.reg(base_reg)
                assert isinstance(base, arm.Ptr) and base.region == 'got:' + target and base.offset == 0, (tag, pc, base)
                m.set(operands[0], BitVecVal(TEXT_BASE + text_addrs[target], 64))
                pc += 4
                continue
            if rkind == 'ARM64_RELOC_BRANCH26':
                assert op in ('bl', 'b') and target in symbols, (tag, pc, op, rel)
                _check_sp_aligned(m, f'{tag} {op} {target} at {pc:#x}')
                assert not isinstance(m.x[18], arm.Ptr) and m.x[18].eq(saved_x[18]), (tag, 'Darwin x18 modified')
                if op == 'bl':
                    m.x[30] = arm.Ptr('code', pc + 4)
                pc = symbols[target]
                continue
            raise AssertionError((tag, pc, op, rel))
        if op == 'prfm':
            # Verify every prefetch targets a valid concrete code address inside the object's text image
            # (allowing up to 512 B non-faulting stride overshoot on the final `prefetch_range` step).
            inner = operands[1].strip('[]').split(',')
            base = arm.concrete(m.reg(inner[0].strip()))
            off = int(inner[1].strip().lstrip('#'), 0) if len(inner) > 1 else 0
            assert base is not None and TEXT_BASE <= base + off < TEXT_BASE + text_size + 512, (tag, pc, base, off)
            pc += 4
            continue
        _check_ret_x30(op, operands, f'{tag} pc={pc:#x}')
        if re.search(r'\[\s*sp\b', ', '.join(operands)):
            _check_sp_aligned(m, f'{tag} {op} at {pc:#x}')
        if op == 'movi.2d' and len(operands) == 2 and operands[1] in ('#0', '#0x0', '#0000000000000000'):
            op, operands = 'movi', [operands[0] + '.2d', '#0']
        nxt = arm.step(m, pc, op, operands)
        if op in ('clz', 'lsr'):
            # Soundly concretize `clz`/`lsr` when `m.assumptions` uniquely determines the result.
            val = m.reg(operands[0])
            if not isinstance(val, arm.Ptr) and arm.concrete(val) is None:
                s_clz = Solver()
                s_clz.set(timeout=5000)
                s_clz.add(*m.assumptions)
                assert s_clz.check().r == 1, (tag, 'unsat assumptions')
                cand = s_clz.model().eval(val, model_completion=True).as_long()
                s_clz.add(val != BitVecVal(cand, val.size()))
                if s_clz.check() == unsat:
                    m.set(operands[0], BitVecVal(cand, val.size()))
        if nxt == 'ret':
            to = m.x[30]
            if isinstance(to, arm.Ptr) and to.region == 'code':
                pc = to.offset
                continue
            assert isinstance(to, arm.Ptr) and to.region == 'return' and to.offset == 0, (tag, to)
            returned = True
            break
        pc = pc + 4 if nxt is None else nxt

    assert returned, (tag, 'did not terminate within step bound')
    assert isinstance(m.x['sp'], arm.Ptr) and m.x['sp'].region == 'stack' and m.x['sp'].offset == 8192, (tag, m.x['sp'])
    for r, v in saved_x.items():
        _same_bv(m.x[r], v, f'{tag} callee-saved x{r} differs')
    for r in range(8, 16):
        for j in range(2):
            _same_bv(m.v[r][j], init_v[r][j], f'{tag} callee-saved d{r} differs')


def _prefetch_slice_worker(item):
    (code, rels, symbols, start, rodata_raw, rodata_ptrs, rodata_syms, rodata_base,
     rodata_size, rodata_valid, rodata_poisoned, text_addrs, text_size, cases) = item
    syms = (
        BitVec('det_other', 16),
        BitVec('high_plat', 32),
        {r: BitVec(f'save_x{r}', 64) for r in range(18, 30)},
        {i: BitVec(f'caller_x{i}', 64) for i in range(18)},
        {i: [BitVec(f'v{i}_{j}', 32) for j in range(4)] for i in range(32)},
    )
    for platform, sha3, whole, rem_lo, rem_hi in cases:
        _prefetch_one_case(code, rels, symbols, start, rodata_raw, rodata_ptrs, rodata_syms, rodata_base,
                           rodata_size, text_addrs, text_size, platform, sha3, whole, rem_lo, rem_hi, syms,
                           rodata_valid=rodata_valid, rodata_poisoned=rodata_poisoned)
    return len(cases)


def handoff_prefetch_cold(code, rels, symbols, start, rodata_raw, rodata_ptrs, rodata_syms,
                          rodata_base, rodata_size, text_addrs, text_size, jobs=1,
                          rodata_valid=None, rodata_poisoned=None):
    """Prove `prefetch_cold(len, platform, false)` terminates cleanly with zero panics and
    zero non-stack writes for ALL `len ∈ [1025, 65535]`, ALL AArch64 `Platform` variants
    (`NEON`, `SME2`), and ALL 16-bit `DETECTED` values."""
    intervals = []
    for whole in range(1, 64):
        if whole >= 2:
            intervals.append((whole, 0, 0))
        intervals.append((whole, 1, 64))
        intervals.append((whole, 65, 1023))
    # Verify exact partition of [1025, 65535].
    covered = sum(hi - lo + 1 for _, lo, hi in intervals)
    assert covered == 65536 - 1025 and min(w * 1024 + lo for w, lo, _ in intervals) == 1025
    assert max(w * 1024 + hi for w, _, hi in intervals) == 65535
    all_cases = [(p, sha3, w, lo, hi) for p in (0, 1) for sha3 in (False, True) for w, lo, hi in intervals]
    n_chunks = max(1, min(jobs, len(all_cases)))
    chunks = [all_cases[i::n_chunks] for i in range(n_chunks)]
    items = [(code, rels, symbols, start, rodata_raw, rodata_ptrs, rodata_syms, rodata_base,
              rodata_size, rodata_valid, rodata_poisoned, text_addrs, text_size, ch) for ch in chunks]
    if jobs > 1:
        assert sum(workers.each(_prefetch_slice_worker, items, jobs)) == len(all_cases)
    else:
        for it in items:
            _prefetch_slice_worker(it)


def _normalize_llvm_neon(code):
    """Rewrite LLVM Mach-O NEON mnemonics (`op.arr v0, v1`) to canonical Arm syntax
    (`op v0.arr, v1.arr`) expected by `vector.py`."""
    out = {}
    for pc, (mnem, ops) in code.items():
        if '.' in mnem and not mnem.startswith('b.'):
            base, arr = mnem.split('.', 1)
            lane = arr[-1]
            new_ops = []
            for o in ops:
                if re.fullmatch(r'v\d+', o):
                    new_ops.append(f'{o}.{arr}')
                elif re.fullmatch(r'v\d+\[\d+\]', o):
                    reg, idx = o.split('[', 1)
                    new_ops.append(f'{reg}.{lane}[{idx}')
                elif o.startswith('{') and o.endswith('}'):
                    inner = ', '.join(f'{r.strip()}.{arr}' if re.fullmatch(r'v\d+', r.strip()) else r.strip()
                                      for r in o[1:-1].split(','))
                    new_ops.append('{' + inner + '}')
                else:
                    new_ops.append(o)
            out[pc] = (base, new_ops)
        else:
            out[pc] = (mnem, ops)
    return out


class Object:
    def __init__(self, tools, path):
        self.path = path
        names = run(tools/'llvm-nm', '--defined-only', path).decode().splitlines()
        parsed_names = [line.split() for line in names]
        self.symbols = {n: int(pc, 16) for pc, kind, n in parsed_names if kind == 'T'}
        self.text_symbols = {n: int(pc, 16) for pc, kind, n in parsed_names if kind in ('T', 't')}
        self.all_symbols = {n: int(pc, 16) for pc, kind, n in parsed_names if kind in ('T', 't', 'S', 's', 'D', 'd')}
        self.tools = tools
        dump = run(tools/'llvm-objdump', '-r', '-j', '__text', path).decode()
        header, rows = dump.split('RELOCATION RECORDS FOR [__text]:\n')
        assert 'file format mach-o arm64' in header
        self.reloc = []
        for line in rows.strip().splitlines()[1:]:
            pc, kind, target = line.split(maxsplit=2)
            self.reloc.append((int(pc, 16), kind, target))
        text = path.with_suffix('.text')
        run(tools/'llvm-objcopy', '--dump-section', f'__TEXT,__text={text}', path, text.with_suffix('.copy'))
        self.text = text.read_bytes()
        # Locate `__TEXT,__const` unambiguously via Mach-O section headers
        # (`__DATA_CONST,__const` also has sectname `__const` and must not alias).
        self.const_base = 0
        self.const_size = 0
        self.const_sim_base = 0x1000_0100
        self.const = {}
        self.const_symbols = {}
        priv = run(tools/'llvm-objdump', '--macho', '--private-headers', path).decode().splitlines()
        text_const_sections = []
        cur = None
        for line in priv:
            s = line.strip()
            if s == 'Section':
                if cur is not None:
                    text_const_sections.append(cur)
                cur = {}
            elif cur is not None:
                parts = s.split(maxsplit=1)
                if len(parts) == 2 and parts[0] in ('sectname', 'segname', 'addr', 'size'):
                    cur[parts[0]] = parts[1].strip()
                elif s.startswith('Load command'):
                    text_const_sections.append(cur)
                    cur = None
        if cur is not None:
            text_const_sections.append(cur)
        matches = [sec for sec in text_const_sections if sec.get('segname') == '__TEXT' and sec.get('sectname') == '__const']
        assert len(matches) <= 1, f'unexpected multiple __TEXT,__const sections: {matches}'
        if matches:
            base = int(matches[0]['addr'], 16)
            size = int(matches[0]['size'], 16)
            if size > 0:
                const_p = path.with_suffix('.const')
                run(tools/'llvm-objcopy', '--dump-section', f'__TEXT,__const={const_p}', path, const_p.with_suffix('.copy'))
                raw = const_p.read_bytes()
                assert len(raw) == size, f'__TEXT,__const size mismatch: {len(raw)} != {size}'
                self.const_base = base
                self.const_size = size
                self.const = {self.const_sim_base + i: b for i, b in enumerate(raw)}
                self.const_symbols = {
                    n: int(pc, 16)
                    for pc, kind, n in parsed_names
                    if kind in ('s', 'S') and base <= int(pc, 16) < base + size
                }

    def shim(self, choice, kernel, arguments=None):
        start = self.symbols['_probe_' + choice]
        if arguments is not None:
            pc = min(pc for pc, _, _ in self.reloc if pc >= start)
            assert [(kind, dest) for p, kind, dest in self.reloc if p == pc] == [('ARM64_RELOC_BRANCH26', kernel)], kernel
            assert self.text[pc:pc+4] == bytes.fromhex('00000014'), 'tail branch with zero addend required'
            code = arm.disassemble(self.path, start, pc, llvm=True)
            assert set(code) == set(range(start, pc, 4))
            arguments(code)
            return
        next_syms = [pc for pc in self.symbols.values() if pc > start]
        sym_end = min(next_syms) if next_syms else len(self.text)
        rels = [(p, kind, dest) for p, kind, dest in self.reloc if start <= p < sym_end]
        assert rels, kernel
        last_rel = max(p for p, _, _ in rels)
        tail_targets = {}
        for p, kind, dest in rels:
            assert kind == 'ARM64_RELOC_BRANCH26', (p, kind, dest)
            assert p not in tail_targets, ('multiple relocs at same pc', p)
            assert self.text[p:p+4] == bytes.fromhex('00000014'), 'tail branch with zero addend required'
            tail_targets[p] = dest
        assert kernel in tail_targets.values(), (kernel, tail_targets)
        code = arm.disassemble(self.path, start, last_rel, llvm=True)
        # Allow tail-branch slots inside [start, last_rel) too; require contiguous 4-byte coverage up to last_rel.
        assert set(code) == set(range(start, last_rel, 4))
        handoff(code, kernel=kernel, tail_targets=tail_targets)

    def _load_func(self, sym):
        syms = getattr(self, 'text_symbols', self.symbols)
        start = syms[sym]
        next_syms = [pc for pc in syms.values() if pc > start]
        sym_end = min(next_syms) if next_syms else len(self.text)
        code = arm.disassemble(self.path, start, sym_end, llvm=True)
        assert set(code) == set(range(start, sym_end, 4))
        rels = {}
        for p, kind, dest in self.reloc:
            if start <= p < sym_end:
                assert p not in rels, ('multiple relocs at same pc', p)
                if kind == 'ARM64_RELOC_BRANCH26':
                    op = code[p][0]
                    if op == 'bl':
                        assert self.text[p:p+4] == bytes.fromhex('00000094'), ('bl with zero addend required', p, dest)
                    elif op == 'b':
                        assert self.text[p:p+4] == bytes.fromhex('00000014'), ('tail branch with zero addend required', p, dest)
                rels[p] = (kind, dest)
        return start, code, rels

    def short_shim(self, out_bytes):
        start, code, rels = self._load_func(f'_probe_short_{out_bytes}')
        handoff_short(code, rels, start, out_bytes)

    def two_chunks_shim(self, jobs=1):
        proved_kernels = {
            '_blake3_servil_hybrid_k2', '_blake3_servil_hybrid_kn2',
            '_blake3_servil_hybrid_c1u', '_blake3_servil_hybrid_b1', '_blake3_servil_hybrid_b1_32',
        }
        code, rels, loaded = {}, {}, {}
        queue = ['_probe_two_chunks']
        while queue:
            sym = queue.pop(0)
            if sym in loaded:
                continue
            start, fn_code, fn_rels = self._load_func(sym)
            loaded[sym] = start
            code.update(fn_code)
            rels.update(fn_rels)
            for _, (kind, dest) in fn_rels.items():
                if (kind == 'ARM64_RELOC_BRANCH26' and dest in self.text_symbols
                        and dest not in proved_kernels and dest not in loaded):
                    queue.append(dest)
        handoff_two_chunks(code, rels, loaded, loaded['_probe_two_chunks'], jobs=jobs)

    def _load_rodata(self):
        """Load Mach-O read-only sections with per-section fail-closed 64-bit relocations."""
        TEXT_BASE = 0x1_0000_0000
        priv = run(self.tools/'llvm-objdump', '--macho', '--private-headers', self.path).decode().splitlines()
        secs, cur = [], None
        for line in priv:
            s = line.strip()
            if s == 'Section':
                if cur is not None:
                    secs.append(cur)
                cur = {}
            elif cur is not None:
                parts = s.split(maxsplit=1)
                if len(parts) == 2 and parts[0] in ('sectname', 'segname', 'addr', 'size'):
                    cur[parts[0]] = parts[1].strip()
                elif s.startswith('Load command'):
                    secs.append(cur)
                    cur = None
        if cur is not None:
            secs.append(cur)
        ro_secs = [sec for sec in secs if (sec.get('segname'), sec.get('sectname'))
                   in (('__TEXT', '__const'), ('__TEXT', '__literal4'), ('__TEXT', '__literal8'),
                       ('__TEXT', '__literal16'), ('__DATA', '__const'), ('__DATA_CONST', '__const'))
                   and int(sec['size'], 16) > 0]
        assert ro_secs, 'no rodata sections found'
        ro_base = min(int(s['addr'], 16) for s in ro_secs)
        ro_end = max(int(s['addr'], 16) + int(s['size'], 16) for s in ro_secs)
        ro_size = ro_end - ro_base
        ro_raw = bytearray(ro_size)
        ro_valid = set()
        ro_sec_map = {}
        for idx, sec in enumerate(ro_secs):
            seg, name = sec['segname'], sec['sectname']
            addr, size = int(sec['addr'], 16), int(sec['size'], 16)
            assert (seg, name) not in ro_sec_map, f'duplicate rodata section {(seg, name)}'
            ro_sec_map[(seg, name)] = (addr, size)
            dump_p = self.path.with_suffix(f'.ro{idx}')
            run(self.tools/'llvm-objcopy', '--dump-section', f'{seg},{name}={dump_p}', self.path, dump_p.with_suffix('.copy'))
            raw = dump_p.read_bytes()
            assert len(raw) == size
            ro_raw[addr - ro_base:addr - ro_base + size] = raw
            ro_valid.update(range(addr - ro_base, addr - ro_base + size))
        rel_dump = run(self.tools/'llvm-objdump', '--macho', '-r', self.path).decode()
        ro_ptrs, ro_poisoned = _parse_macho_rodata_relocs(
            rel_dump, ro_sec_map, ro_base, ro_end, ro_raw,
            self.text_symbols, self.all_symbols, len(self.text), TEXT_BASE,
        )
        ro_syms = {n: a for n, a in self.all_symbols.items() if ro_base <= a < ro_end}
        return bytes(ro_raw), ro_ptrs, ro_syms, ro_base, ro_size, ro_valid, ro_poisoned

    def prefetch_cold_shim(self, jobs=1):
        code, rels, loaded = {}, {}, {}
        queue = ['_probe_prefetch_cold']
        while queue:
            sym = queue.pop(0)
            if sym in loaded:
                continue
            start, fn_code, fn_rels = self._load_func(sym)
            loaded[sym] = start
            code.update(fn_code)
            rels.update(fn_rels)
            for _, (kind, dest) in fn_rels.items():
                if kind == 'ARM64_RELOC_BRANCH26' and dest in self.text_symbols and dest not in loaded:
                    queue.append(dest)
        ro_raw, ro_ptrs, ro_syms, ro_base, ro_size, ro_valid, ro_poisoned = self._load_rodata()
        handoff_prefetch_cold(code, rels, loaded, loaded['_probe_prefetch_cold'],
                              ro_raw, ro_ptrs, ro_syms, ro_base, ro_size,
                              self.text_symbols, len(self.text), jobs=jobs,
                              rodata_valid=ro_valid, rodata_poisoned=ro_poisoned)

    def kernel(self, name, stop):
        start, end = self.symbols[name], self.symbols[stop]
        assert 0 <= start < end <= len(self.text)
        code = _normalize_llvm_neon(arm.disassemble(self.path, start, end, llvm=True))
        rels = [(pc, kind, target) for pc, kind, target in self.reloc if start <= pc < end]
        # Only read-only `__TEXT,__const` `adrp`/`add` pairs (from `.section .rodata`
        # schedule tables) are permitted inside proved AArch64 kernels.
        by_pc = {}
        for pc, kind, target in rels:
            by_pc.setdefault(pc, []).append((kind, target))
        for pc, entries in by_pc.items():
            addends = [target for kind, target in entries if kind == 'ARM64_RELOC_ADDEND']
            filtered = [(kind, target) for kind, target in entries if kind != 'ARM64_RELOC_ADDEND']
            assert len(addends) <= 1, (pc, entries)
            assert len(filtered) == 1, (pc, entries)
            addend = 0
            if addends:
                raw_addend = int(addends[0], 0)
                assert 0 <= raw_addend < (1 << 24), (pc, addends[0])
                addend = raw_addend - (1 << 24) if raw_addend >= (1 << 23) else raw_addend
            kind, target = filtered[0]
            assert target in self.const_symbols, (pc, kind, target)
            addr = self.const_symbols[target] + addend
            assert self.const_base <= addr < self.const_base + self.const_size, (pc, kind, target, hex(addr))
            # Use the non-page-aligned simulated `__TEXT,__const` address so a
            # missing `ARM64_RELOC_PAGEOFF12` always lands at the wrong offset.
            sim_addr = self.const_sim_base + (addr - self.const_base)
            assert (sim_addr & 0xfff) != 0, (pc, target, hex(sim_addr))
            op, ops = code[pc]
            if kind == 'ARM64_RELOC_PAGE21':
                assert op == 'adrp', (pc, op, ops)
                code[pc] = ('adrp', [ops[0], f'{sim_addr & ~0xfff:#x}'])
            elif kind == 'ARM64_RELOC_PAGEOFF12':
                assert op == 'add' and len(ops) == 3, (pc, op, ops)
                cur_imm = int(ops[2].lstrip('#'), 0)
                assert cur_imm == 0, (pc, op, ops, 'non-zero inline addend unexpected')
                code[pc] = ('add', [ops[0], ops[1], f'#{sim_addr & 0xfff:#x}'])
            else:
                raise AssertionError(f'unexpected relocation in kernel {name}: {(pc, kind, target)}')
        text = dict(enumerate(self.text[start:end], start))
        return hybrid.Image({name: start, stop: end}, text, code, self.const or None)


def prove(case):
    image, name, stop, count, same, expected = case
    if same == 'table2':
        steps = hybrid.prove_table(image, name, 2, count, True)
        return (name, count, same), steps
    if same in ('short_t16', 'short_t32'):
        steps = prove_compress_at_image(image, name, stop, count, trunc16=(same == 'short_t16'))
        return (name, count, same), steps
    if same in ('b1', 'b1_32'):
        steps, program = hybrid.prove_b1(image, is_32b=(same == 'b1_32'), entry=name, end=stop)
        assert program == expected, (name, 'wrong B1 program')
        return (name, count, same), steps
    if same in ('tweak_t16', 'tweak_t32'):
        lpg, is_sme2 = expected
        info = tweak_leaf.prove_packed_tweak_kernel(image, name, stop, count, lpg, is_sme2, trunc16=(same == 'tweak_t16'))
        return (name, count, same), info
    # 'in place': one block that is input and last, written over the key (C1, C1u).
    steps, program = hybrid.prove_c1(image, count, same == 'in place', name, stop, input_is_last=bool(same))
    assert program == expected, (name, count, 'wrong C1 program')
    return (name, count, same), steps


def build(source, folder, tools, target, entries):
    env = dict(os.environ, CARGO_TARGET_DIR=str(folder/'cargo'), CARGO_INCREMENTAL='0')
    opts = ['--lib', '--target', target, '--offline', '--locked', '--release']
    result = run('cargo', 'build', *opts, '--message-format=json', cwd=source, env=env)
    artifacts = [(rec['target']['name'], Path(f)) for row in result.splitlines()
                 if (rec := json.loads(row))['reason'] == 'compiler-artifact'
                 for f in rec['filenames'] if f.endswith('.rlib')]
    lib, = [p for name, p in artifacts if name == 'blake3_servil_core']
    dep, = [p for name, p in artifacts if name == 'blake3_servil_version']
    names = run(tools/'llvm-nm', '-A', '--defined-only', lib).decode().splitlines()
    def owner(name):
        member, = [line.removeprefix(str(lib)+':').split(':')[0] for line in names if line.endswith(' T ' + name)]
        return member
    member, = {owner(name) for name in entries}
    obj = folder/'kernel.o'
    obj.write_bytes(run(tools/'llvm-ar', 'p', lib, member))
    return lib, dep, obj


def arm_shims(source, folder, tools):
    copy = folder/'probe'
    shutil.copytree(source, copy, symlinks=True)
    with (copy/'src/ffi_neon_hybrid.rs').open('a') as fh:
        for choice in ('false', 'true'):
            fh.write(PROBE.replace('CHOICE', choice))
            fh.write(PROBE_IN_PLACE.replace('CHOICE', choice))
        fh.write(PROBE_TWO_CHUNKS)
    with (copy/'src/ffi_packed.rs').open('a') as fh:
        for out_w in ('16', '32'):
            fh.write(PROBE_SHORT.replace('OUT', out_w))
        fh.write(tweak_leaf.probe_source())
    with (copy/'src/lib.rs').open('a') as fh:
        fh.write(PROBE_PREFETCH_COLD)
    run('cargo', 'rustc', '--lib', '--target', check.TARGET, '--offline', '--locked', '--release',
        '--', '--emit=obj', '-Ccodegen-units=1', cwd=copy,
        env=dict(os.environ, CARGO_TARGET_DIR=str(folder/'probe-build'), CARGO_INCREMENTAL='0'))
    shim, = (folder/'probe-build').rglob('blake3_servil_core-*.o')
    return Object(tools, shim)


def retain(lib, dep, work, folder, host, target):
    # Pinned Cargo splits the metadata out of both archives. Pass both
    # core files explicitly; rustc finds the version pair by its stem.
    dest = folder/'lib'
    dest.mkdir()
    core = dest/'libblake3_servil_core.rlib'
    for src, archive in ((lib, core), (dep, dest/dep.name)):
        for suffix in ('.rlib', '.rmeta'):
            src.with_suffix(suffix).rename(archive.with_suffix(suffix))
    native = host == target
    client = folder/('chunk_client' if native else 'chunk_client.o')
    run('rustc', '--edition=2024', '-O', '-C', 'panic=abort', '--target', target, '-L', f'dependency={dest}',
        '--extern', f'blake3_servil_core={core}', '--extern', f'blake3_servil_core={core.with_suffix(".rmeta")}',
        '--emit=link' if native else '--emit=obj', '-o', client, work/'source'/check.API/'chunk_client.rs')
    if native:
        print(run(client).decode(), end='')
    else:
        print(f'Cross-compiled the client; linking and running require {target}.')
    dest.rename(work/'lib')
    client.rename(work/client.name)
    return work/'lib'/core.name


def x86_image(dump, name, mac):
    """One symbol from llvm-objdump -dr. Require an instruction for every
    byte up to the return and no relocation, data read from the image or
    second entry. The instruction model rejects jumps outside this code.
    """
    import x86
    symbol = '_' + name if mac else name
    section = '__TEXT,__text' if mac else '.text.blake3_servil_asm'
    fmt = 'mach-o 64-bit x86-64' if mac else 'elf64-x86-64'
    header, title, label, *rows = (line.strip() for line in dump.splitlines() if line.strip())
    assert header.endswith('file format ' + fmt) and title == f'Disassembly of section {section}:'
    match = re.fullmatch(r'([0-9a-f]{16}) <' + re.escape(symbol) + '>:', label)
    assert match, label
    start = pc = int(match[1], 16)
    code, text = {}, {}
    returned = False
    for row in rows:
        # LLVM annotates vector permutations after # (ELF) or ## (Mach-O).
        line = row.partition(' #')[0].rstrip()
        m = re.fullmatch(r'([0-9a-f]+): ((?:[0-9a-f]{2} )*[0-9a-f]{2}) *\t([a-z0-9]+)(?:\t([^#\t]+))?', line)
        assert m and int(m[1], 16) == pc, row
        data, op, args = bytes.fromhex(m[2]), m[3], m[4] or ''
        assert 1 <= len(data) <= 15 and 'rip' not in args and 'eip' not in args, row
        if returned:
            assert op == 'nop', row
        else:
            code[pc] = op, x86.split(args), pc + len(data)
            text.update(enumerate(data, pc))
            if op == 'ret':
                assert data == b'\xc3' and not args
                returned = True
        pc += len(data)
    assert returned
    return hybrid.Image({name: start}, text, code)


def prove_x86(case):
    from prove_x86 import prove_chunk_root, prove_root32
    image, isa, pre, same, expected = case
    if same == 'root32':
        steps, program = prove_root32(image, isa)
        assert program == expected, (isa, 'wrong x86 root32 program')
        return (isa, pre, same), steps
    steps, program = prove_chunk_root(image, isa, pre, input_is_last=same)
    assert program == expected, (isa, pre, 'wrong x86 program')
    return (isa, pre, same), steps


X86_CALLEE = ('rbx', 'rbp', 'r12', 'r13', 'r14', 'r15')
X86_CALLER = ('rax', 'rcx', 'rdx', 'rsi', 'rdi', 'r8', 'r9', 'r10', 'r11')


def _ptr_eq(ptr, region, offset):
    return isinstance(ptr, arm.Ptr) and ptr.region == region and ptr.offset == offset


def x86_probe_symbol(dump, name, mac):
    """Disassemble one x86-64 probe symbol with relocations from `llvm-objdump -dr`."""
    import x86
    symbol = '_' + name if mac else name
    fmt = 'mach-o 64-bit x86-64' if mac else 'elf64-x86-64'
    lines = [line.strip() for line in dump.splitlines() if line.strip()]
    assert lines[0].endswith('file format ' + fmt), lines[0]
    assert lines[1].startswith('Disassembly of section '), lines[1]
    match = re.fullmatch(r'([0-9a-f]{16}) <' + re.escape(symbol) + '>:', lines[2])
    assert match, lines[2]
    start = pc = int(match[1], 16)
    code, relocs = {}, {}
    last_pc = last_nxt = None
    for row in lines[3:]:
        m_rel = re.fullmatch(r'([0-9a-f]{16}):\s+((?:R_X86_64_|X86_64_RELOC_)\S+)\s+(\S+)', row)
        if m_rel:
            off = int(m_rel[1], 16)
            assert last_pc is not None and last_pc <= off < last_nxt and last_pc not in relocs, row
            relocs[last_pc] = (m_rel[2], m_rel[3])
            continue
        line = row.partition(' #')[0].rstrip()
        m = re.fullmatch(r'([0-9a-f]+): ((?:[0-9a-f]{2} )*[0-9a-f]{2}) *\t([a-z0-9]+)(?:\t([^#\t]+))?', line)
        assert m and int(m[1], 16) == pc, row
        data, op, args = bytes.fromhex(m[2]), m[3], m[4] or ''
        assert 1 <= len(data) <= 15, row
        nxt = pc + len(data)
        code[pc] = (op, x86.split(args), nxt)
        last_pc, last_nxt = pc, nxt
        pc = nxt
    assert code, symbol
    return start, code, relocs


def prove_pad_block(start, code, relocs):
    """Prove `pad_block` for every length 0..=64: exact copy, zero pad,
    strict `[0, n)` source bounds, return pointer, stack and callee-saved ABI."""
    import x86
    assert not relocs, f'pad_block must have no relocations: {relocs}'
    for n in range(65):
        src_bytes = [BitVec(f's_{i}', 8) for i in range(n)]
        stack = arm.Region('stack', 4096, True, None, alignment=64)
        dst = arm.Region('dst', 64, True, None, alignment=1)
        src = arm.Region('src', n, False, lambda o, sb=src_bytes: sb[o], alignment=1)
        m = x86.Machine(code, {'stack': stack, 'dst': dst, 'src': src})
        m.v = {i: [BitVec(f'v{i}_{j}', 32) for j in range(16)] for i in range(16)}
        m.x['rsp'] = arm.Ptr('stack', 4096 - 8)
        m.store(m.x['rsp'], arm.Ptr('return', 0), 8)
        saved = {r: BitVec(f'save_{r}', 64) for r in X86_CALLEE}
        m.x.update(saved)
        for r in X86_CALLER:
            m.x[r] = BitVec(f'init_{r}', 64)
        m.x['rdi'], m.x['rsi'], m.x['rdx'] = arm.Ptr('dst', 0), arm.Ptr('src', 0), BitVecVal(n, 64)
        x86.run(m, start, max_steps=500)
        assert _ptr_eq(m.x['rax'], 'dst', 0), (n, 'wrong return pointer', m.x['rax'])
        assert _ptr_eq(m.x['rsp'], 'stack', 4096), (n, 'stack not restored', m.x['rsp'])
        for r, v in saved.items():
            assert m.x[r].eq(v), (n, 'callee-saved clobbered', r)
        assert set(dst.bytes) == set(range(64)), (n, 'dst not completely written')
        want = [src_bytes[i] if i < n else BitVecVal(0, 8) for i in range(64)]
        solver = Solver()
        solver.set(timeout=5000)
        solver.add(Or(*(dst.bytes[i] != want[i] for i in range(64))))
        assert solver.check() == unsat, f'pad_block output differs at length {n}'


def _kernel_reloc_ok(rel, kernel_name, mac):
    kind, target = rel
    if mac:
        return kind == 'X86_64_RELOC_BRANCH' and target == '_' + kernel_name
    return kind in ('R_X86_64_GOTPCREL', 'R_X86_64_PLT32', 'R_X86_64_PC32') and target in (kernel_name, kernel_name + '-0x4')


def _setup_x86_call(code, assumptions):
    import x86
    plen, llen, flags = BitVec('plen', 64), BitVec('llen', 8), BitVec('flags', 8)
    hi8, hi9 = BitVec('hi8', 56), BitVec('hi9', 56)
    stack = arm.Region('stack', 4096, True, None, alignment=64)
    out_reg = arm.Region('out', 32, True, None, alignment=1)
    m = x86.Machine(code, {'stack': stack, 'out': out_reg})
    m.v = {i: [BitVec(f'v{i}_{j}', 32) for j in range(16)] for i in range(16)}
    m.lengths.update({'plen', 'llen'})
    m.assumptions.extend(assumptions(plen, llen))
    # SysV entry rsp === 8 (mod 16); 7th arg `out` lives at [rsp + 8].
    m.x['rsp'] = arm.Ptr('stack', 4096 - 24)
    m.store(m.x['rsp'], arm.Ptr('return', 0), 8)
    m.store(m.x['rsp'] + 8, arm.Ptr('out', 0), 8)
    saved = {r: BitVec(f'save_{r}', 64) for r in X86_CALLEE}
    m.x.update(saved)
    for r in ('rax', 'r10', 'r11'):
        m.x[r] = BitVec(f'init_{r}', 64)
    m.x['rdi'], m.x['rsi'], m.x['rdx'], m.x['rcx'] = arm.Ptr('prefix', 0), plen, arm.Ptr('key', 0), arm.Ptr('last', 0)
    m.x['r8'], m.x['r9'] = Concat(hi8, llen), Concat(hi9, flags)
    return m, saved, out_reg, plen, llen, flags


def prove_x86_call(start, code, relocs, kernel_name, mac):
    """Prove one x86-64 `call` shim: exact SysV kernel arguments and 32-byte
    output copy across all valid bounds (partitioned into `(plen==0, llen==32)`,
    `(plen==0, llen!=32, llen<=64)`, and `(1<=plen<16, llen<=64)` so either the
    proved `root32` fast path or `chunk_root` is accepted only where sound), and
    panic on out-of-bounds prefix or last_len."""
    root32_name = kernel_name.removesuffix('_chunk_root') + '_root32' if kernel_name.endswith('_chunk_root') else None
    valid_cases = [
        ('root32_eligible', lambda p, l: [p == 0, l == 32], True),
        ('prefix0_other', lambda p, l: [p == 0, l != 32, ULE(l, 64)], False),
        ('prefix_pos', lambda p, l: [p != 0, ULT(p, 16), ULE(l, 64)], False),
    ]
    for tag, conds, allow_root32 in valid_cases:
        m, saved, out_reg, plen, llen, flags = _setup_x86_call(code, conds)
        ret_bytes = [BitVec(f'kout_{tag}_{i}', 8) for i in range(32)]
        pc, called = start, False
        for _ in range(300):
            mnem, ops, nxt = code[pc]
            if mnem == 'call':
                assert not called, (tag, 'multiple kernel calls')
                assert pc in relocs, (tag, 'unrelocated call')
                is_chunk_root = _kernel_reloc_ok(relocs[pc], kernel_name, mac)
                is_root32 = allow_root32 and root32_name is not None and _kernel_reloc_ok(relocs[pc], root32_name, mac)
                assert is_chunk_root or is_root32, (tag, relocs.get(pc), kernel_name)
                assert isinstance(m.x['rsp'], arm.Ptr) and m.x['rsp'].region == 'stack' and m.x['rsp'].offset % 16 == 0, 'misaligned stack at call'
                if is_root32:
                    assert _ptr_eq(m.x['rdi'], 'last', 0), ('wrong root32 input arg', m.x['rdi'])
                    assert _ptr_eq(m.x['rsi'], 'key', 0), ('wrong root32 key arg', m.x['rsi'])
                    solver = Solver()
                    solver.set(timeout=5000)
                    solver.add(*m.assumptions, Or(m.x['rcx'] != ZeroExt(56, flags)))
                    assert solver.check() == unsat, 'root32 flags argument differs'
                else:
                    assert _ptr_eq(m.x['rdi'], 'prefix', 0), ('wrong prefix arg', m.x['rdi'])
                    assert _ptr_eq(m.x['rsi'], 'key', 0), ('wrong key arg', m.x['rsi'])
                    assert _ptr_eq(m.x['rdx'], 'last', 0), ('wrong last arg', m.x['rdx'])
                    want_packed = ZeroExt(56, flags) | (ZeroExt(56, llen) << 8) | (plen << 16)
                    solver = Solver()
                    solver.set(timeout=5000)
                    solver.add(*m.assumptions, m.x['rcx'] != want_packed)
                    assert solver.check() == unsat, 'packed argument differs'
                out_ptr = m.x['r8']
                assert isinstance(out_ptr, arm.Ptr) and out_ptr.region == 'stack' and m.x['rsp'].offset <= out_ptr.offset and out_ptr.offset + 32 <= 4096 - 24, out_ptr
                for i in range(32):
                    m.store(out_ptr + i, ret_bytes[i], 1)
                for r in X86_CALLER:
                    m.x[r] = BitVec(f'clob_{tag}_{r}', 64)
                m.v = {i: [BitVec(f'cv_{tag}_{i}_{j}', 32) for j in range(16)] for i in range(16)}
                called, pc = True, nxt
                continue
            assert pc not in relocs, f'unexpected relocation on valid path {tag}: {relocs[pc]}'
            pc = m.step_at(pc)
            if pc == 'ret':
                break
        assert called and pc == 'ret', (tag, 'shim did not call kernel and return')
        assert _ptr_eq(m.x['rsp'], 'stack', 4096 - 16), 'stack not restored'
        for r, v in saved.items():
            assert m.x[r].eq(v), ('callee-saved clobbered', r)
        assert set(out_reg.bytes) == set(range(32)), 'output not completely written'
        solver = Solver()
        solver.set(timeout=5000)
        solver.add(Or(*(out_reg.bytes[i] != ret_bytes[i] for i in range(32))))
        assert solver.check() == unsat, 'output copy differs'

    # Out-of-bounds paths must reach panic_fmt without calling the kernel.
    for tag, conds in (('prefix>=16', lambda p, l: [UGE(p, 16), ULE(l, 64)]),
                       ('last_len>64', lambda p, l: [ULT(p, 16), UGT(l, 64)])):
        mp, _, _, _, _, _ = _setup_x86_call(code, conds)
        pc, panicked = start, False
        for _ in range(300):
            mnem, ops, nxt = code[pc]
            if mnem == 'call':
                assert pc in relocs and 'panic_fmt' in relocs[pc][1], (tag, relocs.get(pc))
                panicked = True
                break
            if mnem == 'lea' and pc in relocs and 'rip' in ops[1]:
                mp.gwrite(ops[0], arm.Ptr('panic_rodata', 0))
                pc = nxt
                continue
            pc = mp.step_at(pc)
            assert pc != 'ret', f'{tag}: returned instead of panicking'
        assert panicked, f'{tag}: did not reach panic_fmt'


def prove_x86_forward(start, code, relocs, kernel_name, mac):
    """A one-block compression shim must be the kernel's tail call. Run it
    to its one relocated instruction: a `jmp` to that kernel, reached with
    the five argument registers, the callee-saved registers, the stack
    pointer and the return address exactly as the caller left them. Nothing
    is promised about the upper bits of the two byte arguments, so the whole
    registers must be untouched."""
    import x86
    stack = arm.Region('stack', 4096, True, None, alignment=64)
    m = x86.Machine(code, {'stack': stack})
    m.v = {i: [BitVec(f'v{i}_{j}', 32) for j in range(16)] for i in range(16)}
    m.x['rsp'] = arm.Ptr('stack', 4096 - 8)
    m.store(m.x['rsp'], arm.Ptr('return', 0), 8)
    kept = {r: BitVec(f'entry_{r}', 64) for r in (*X86_CALLEE, 'rdx', 'rcx', 'r8')}
    m.x.update(kept)
    for r in ('rax', 'r9', 'r10', 'r11'):
        m.x[r] = BitVec(f'init_{r}', 64)
    m.x['rdi'], m.x['rsi'] = arm.Ptr('cv', 0), arm.Ptr('block', 0)
    pc = start
    for _ in range(16):
        if pc in relocs:
            break
        pc = m.step_at(pc)
        assert pc != 'ret', 'the shim returned without reaching its kernel'
    else:
        raise AssertionError('the shim did not reach a relocated instruction')
    mnem, ops, _ = code[pc]
    kind, target = relocs[pc]
    assert mnem == 'jmp' and len(ops) == 1, (mnem, ops)
    symbol = '_' + kernel_name if mac else kernel_name
    if re.fullmatch(r'qword ptr \[rip(?: \+ 0x[0-9a-f]+)?\]', ops[0]):
        # Through the linker's pointer to the kernel.
        assert (kind, target) in ((('X86_64_RELOC_GOT', symbol + '@GOTPCREL'),) if mac else
                                  (('R_X86_64_GOTPCREL', symbol + '-0x4'), ('R_X86_64_GOTPCRELX', symbol + '-0x4'))), (kind, target)
    else:
        assert re.fullmatch(r'0x[0-9a-f]+ <[^>]+>', ops[0]) and _kernel_reloc_ok((kind, target), kernel_name, mac), (ops, kind, target)
    assert _ptr_eq(m.x['rdi'], 'cv', 0) and _ptr_eq(m.x['rsi'], 'block', 0), ('a pointer argument changed', m.x['rdi'], m.x['rsi'])
    assert _ptr_eq(m.x['rsp'], 'stack', 4096 - 8), ('the stack pointer is not the caller\'s', m.x['rsp'])
    back = m.load(m.x['rsp'], 8)
    assert isinstance(back, arm.Ptr) and back.region == 'return' and back.offset == 0, ('the return address changed', back)
    for r, v in kept.items():
        assert not isinstance(m.x[r], arm.Ptr) and m.x[r].eq(v), ('a register the kernel reads or the caller keeps changed', r)


def x86_compress_image(tools, obj, name, mac):
    """One compression kernel from the archive member, through its `ret`,
    with the constants it loads. Each rip-relative operand must carry a
    relocation into the object's own constant data, in the last four bytes
    of its instruction; nothing else may be relocated. Sixteen bytes are
    taken at each such address and no other data is readable."""
    import x86
    symbol = '_' + name if mac else name
    dump = run(tools/'llvm-objdump', '-dr', '-M', 'intel', '--disassemble-symbols=' + symbol, obj).decode()
    fmt = 'mach-o 64-bit x86-64' if mac else 'elf64-x86-64'
    header, title, label, *rows = (line.strip() for line in dump.splitlines() if line.strip())
    assert header.endswith('file format ' + fmt) and title.startswith('Disassembly of section '), (header, title)
    match = re.fullmatch(r'([0-9a-f]{16}) <' + re.escape(symbol) + '>:', label)
    assert match, label
    start = pc = int(match[1], 16)
    data = {}
    sections = [row.split() for row in run(tools/'llvm-objdump', '-h', obj).decode().splitlines()]
    sections = [(f[1], int(f[2], 16), int(f[3], 16), f[4]) for f in sections if len(f) >= 5 and f[0].isdigit()]
    wanted = '__static_data' if mac else '.rodata'
    (_, size, base, kind), = [s for s in sections if s[0] == wanted]
    assert kind == 'DATA' and size >= 16, (wanted, kind, size)
    for row in run(tools/'llvm-objdump', '-s', '-j', wanted, obj).decode().splitlines():
        m = re.match(r'^ ?([0-9a-f]+) ((?:[0-9a-f]{2,8} ){1,4})', row + ' ')
        if m:
            raw = bytes.fromhex(''.join(m[2].split()))
            data.update(enumerate(raw, int(m[1], 16)))
    assert sorted(data) == list(range(base, base + size)), wanted
    code, text, pending, returned = {}, {}, None, False
    for row in rows:
        reloc = re.fullmatch(r'([0-9a-f]{16}):\s+((?:R_X86_64_|X86_64_RELOC_)\S+)\s+(\S+)', row)
        if reloc:
            assert pending and int(reloc[1], 16) == pending[0], row
            at, op, args, nxt, rip = pending[1:]
            sign, disp = rip[1], int(rip[2] or '0', 16)
            if mac:
                assert reloc[2] == 'X86_64_RELOC_SIGNED' and reloc[3] == wanted and sign != '-', row
                where = offset = nxt + disp
            else:
                target = re.fullmatch(re.escape(wanted) + r'([+-]0x[0-9a-f]+)?', reloc[3])
                assert reloc[2] == 'R_X86_64_PC32' and target and not disp, row
                offset = int(target[1] or '0', 16) + 4
                where = RODATA + offset
            assert base <= offset and offset + 16 <= base + size, row
            for i in range(16):
                assert text.setdefault(where + i, data[offset + i]) == data[offset + i]
            code[at] = op, x86.split(args[:rip.start()] + f'[abs {where:#x}]' + args[rip.end():]), nxt
            pending = None
            continue
        assert pending is None, ('a rip-relative operand without a relocation', pending)
        line = row.partition(' #')[0].rstrip()
        m = re.fullmatch(r'([0-9a-f]+): ((?:[0-9a-f]{2} )*[0-9a-f]{2}) *\t([a-z0-9]+)(?:\t([^#\t]+))?', line)
        assert m and int(m[1], 16) == pc, row
        raw, op, args = bytes.fromhex(m[2]), m[3], m[4] or ''
        assert 1 <= len(raw) <= 15, row
        nxt = pc + len(raw)
        if returned:
            assert op in ('nop', 'int3'), row
        else:
            text.update(enumerate(raw, pc))
            rip = re.search(r'\[rip(?: ([+-]) (0x[0-9a-f]+))?\]', args)
            if rip:
                assert args.count('rip') == 1 and len(raw) >= 5, row
                pending = nxt - 4, pc, op, args, nxt, rip
            else:
                assert 'rip' not in args and 'eip' not in args, row
                code[pc] = op, x86.split(args), nxt
            if op == 'ret':
                assert raw == b'\xc3' and not args
                returned = True
        pc = nxt
    assert returned and pending is None and start == min(code) == min(text) < RODATA
    return hybrid.Image({name: start}, text, code)


def prove_x86_compress(image, isa):
    """`prove_x86.prove_compress` on this image, with nothing promised about
    the upper 56 bits of the two byte arguments: the Rust shim forwards
    its registers untouched."""
    from prove_x86 import Setup, d_row_facts, u8, byte_symbols, spec, same
    cv, block = byte_symbols('cv', 32), byte_symbols('block', 64)
    counter, length, flags = BitVec('counter', 64), u8('block_len'), u8('flags')
    regions = {'cv': arm.Region('cv', 32, True, lambda o: cv[o]), 'block': arm.Region('block', 64, False, lambda o: block[o])}
    args = [arm.Ptr('cv', 0), arm.Ptr('block', 0), Concat(BitVec('high_len', 56), length), counter,
            Concat(BitVec('high_flags', 56), flags)]
    setup = Setup(image, COMPRESS[isa], regions, args)
    d_row_facts(setup.m, counter, 1, [ZeroExt(24, length), ZeroExt(24, flags)])
    m = setup.run()
    want = spec.compress(spec.words(cv), spec.words(block), counter, ZeroExt(24, length), ZeroExt(24, flags))
    out = m.regions['cv']
    assert set(out.bytes) >= set(range(32)), (isa, 'the chaining value is not wholly written')
    got = spec.words([out.bytes[i] for i in range(32)])
    assert all(same(got[w], want[w]) for w in range(8)), (isa, 'a compression word differs from the specification')
    return m.steps


def x86_compress(tools, obj, mac):
    for isa, name in COMPRESS.items():
        image = x86_compress_image(tools, obj, name, mac)
        steps = prove_x86_compress(image, isa)
        print(('_' if mac else '') + name, len(image.code), 'instructions', steps, 'steps, code and constants SHA-256',
              sha256(bytes(b for _, b in sorted(image.text.items()))).hexdigest(), flush=True)


def x86_shims(source, folder, tools, target):
    copy = folder/'probe'
    shutil.copytree(source, copy, symlinks=True)
    with (copy/'src/ffi_chunk_root.rs').open('a') as fh:
        fh.write(X86_PROBE)
    run('cargo', 'rustc', '--lib', '--target', target, '--offline', '--locked', '--release',
        '--', '--emit=obj', '-Ccodegen-units=1', cwd=copy,
        env=dict(os.environ, CARGO_TARGET_DIR=str(folder/'probe-build'), CARGO_INCREMENTAL='0'))
    obj, = (folder/'probe-build').rglob('blake3_servil_core-*.o')
    mac = target == 'x86_64-apple-darwin'
    sym = lambda n: '_' + n if mac else n
    dump = run(tools/'llvm-objdump', '-dr', '-M', 'intel', '--disassemble-symbols=' + sym('probe_pad_block'), obj)
    prove_pad_block(*x86_probe_symbol(dump.decode(), 'probe_pad_block', mac))
    for variant, isa in (('sse41', 'sse41'), ('avx2', 'avx2'), ('avx512', 'avx512')):
        pname = f'probe_call_{variant}'
        dump = run(tools/'llvm-objdump', '-dr', '-M', 'intel', '--disassemble-symbols=' + sym(pname), obj)
        prove_x86_call(*x86_probe_symbol(dump.decode(), pname, mac), f'blake3_servil_{isa}_chunk_root', mac)
    for isa, name in COMPRESS.items():
        pname = f'probe_compress_{isa}'
        dump = run(tools/'llvm-objdump', '-dr', '-M', 'intel', '--disassemble-symbols=' + sym(pname), obj)
        prove_x86_forward(*x86_probe_symbol(dump.decode(), pname, mac), name, mac)


def require_programs(receipt):
    # Hash the programs the native verifier actually imports, using the
    # encoding checked in the Lean export for this release snapshot.
    digest = sha256(hybrid.c1.lean().encode()).hexdigest()
    assert digest == receipt['sources']['ChunkSteps'], 'C1 programs differ from the Lean proof'
    return hybrid.c1.PROGRAMS


def kernels(source, folder, tools, target, programs, jobs=1):
    cases = []
    if target == check.TARGET:
        names = ['_blake3_servil_hybrid_c1' + suffix for suffix in ('', 'u')]
        b1_names = [('_blake3_servil_hybrid_b1', '_blake3_servil_hybrid_b1_end', 'b1'),
                    ('_blake3_servil_hybrid_b1_32', '_blake3_servil_hybrid_b1_32_end', 'b1_32')]
        short_names = [('_blake3_servil_aarch64_compress_at16', '_blake3_servil_aarch64_compress_at16_end', 16),
                       ('_blake3_servil_aarch64_compress_at32', '_blake3_servil_aarch64_compress_at32_end', 32)]
        k2_names = [('_blake3_servil_hybrid_k2', '_blake3_servil_hybrid_k2_end', range(1, 17)),
                    ('_blake3_servil_hybrid_kn2', '_blake3_servil_hybrid_kn2_end', (16,))]
        all_entries = (names + [n for n, _, _ in b1_names] + [n for n, _, _ in short_names]
                       + [n for n, _, _ in k2_names]
                       + [entry for entry, *_ in tweak_leaf.KERNEL_SPECS])
        lib, dep, obj = build(source, folder, tools, target, all_entries)
        kernel, shim = Object(tools, obj), arm_shims(source, folder, tools)
        for choice, suffix, name in zip(('false', 'true'), ('', 'u'), names, strict=True):
            stop = '_blake3_servil_hybrid_k1' + suffix + '_end'
            shim.shim(choice, name)
            shim.shim('in_place_' + choice, name, handoff_in_place)
            image = kernel.kernel(name, stop)
            cases.extend((image, name, stop, n, False, row) for n, row in enumerate(programs, 1))
            cases.append((image, name, stop, 1, True, programs[0]))
            cases.append((image, name, stop, 1, 'in place', programs[0]))
        for name, stop, kind in b1_names:
            image = kernel.kernel(name, stop)
            cases.append((image, name, stop, 1, kind, programs[0]))
        for out_bytes in (16, 32):
            shim.short_shim(out_bytes)
        for name, stop, nbytes in short_names:
            image = kernel.kernel(name, stop)
            for kind in ('short_t16', 'short_t32'):
                cases.append((image, name, stop, nbytes, kind, None))
        shim.two_chunks_shim(jobs=jobs)
        shim.prefetch_cold_shim(jobs=jobs)
        tweak_leaf.check_all_leaf_shims(shim)
        for name, stop, counts in k2_names:
            image = kernel.kernel(name, stop)
            for count in counts:
                cases.append((image, name, stop, count, 'table2', None))
        for entry, stop, nbytes, lpg, is_sme2 in tweak_leaf.KERNEL_SPECS:
            image = kernel.kernel(entry, stop)
            for kind in ('tweak_t16', 'tweak_t32'):
                cases.append((image, entry, stop, nbytes, kind, (lpg, is_sme2)))
        return lib, dep, prove, cases

    mac = target == 'x86_64-apple-darwin'
    x86_shims(source, folder, tools, target)
    isas = ('sse41', 'avx2', 'avx512')
    names = {isa: f'blake3_servil_{isa}_chunk_root' for isa in isas}
    r32_names = {isa: f'blake3_servil_{isa}_root32' for isa in isas}
    symbols = ['_' + n if mac else n for n in (*names.values(), *r32_names.values())]
    # The one-block compression kernels are in the same archive member.
    lib, dep, obj = build(source, folder, tools, target, symbols + ['_' + n if mac else n for n in COMPRESS.values()])
    x86_compress(tools, obj, mac)
    section = '__text' if mac else '.text.blake3_servil_asm'
    for isa in isas:
        name = names[isa]
        symbol = '_' + name if mac else name
        dump = run(tools/'llvm-objdump', '-dr', '-M', 'intel', '-j', section, '--disassemble-symbols=' + symbol, obj)
        image = x86_image(dump.decode(), name, mac)
        print(symbol, len(image.text), 'bytes SHA-256', sha256(bytes(image.text.values())).hexdigest(), flush=True)
        cases.extend((image, isa, pre, False, row) for pre, row in enumerate(programs))
        cases.append((image, isa, 0, True, programs[0]))
        r32_name = r32_names[isa]
        r32_sym = '_' + r32_name if mac else r32_name
        dump = run(tools/'llvm-objdump', '-dr', '-M', 'intel', '-j', section, '--disassemble-symbols=' + r32_sym, obj)
        r32_image = x86_image(dump.decode(), r32_name, mac)
        print(r32_sym, len(r32_image.text), 'bytes SHA-256', sha256(bytes(r32_image.text.values())).hexdigest(), flush=True)
        cases.append((r32_image, isa, 0, 'root32', programs[0]))
    return lib, dep, prove_x86, cases


def main(work, jobs, target=check.TARGET):
    assert jobs > 0 and target == check.TARGET
    driver = check
    source = work/'source'
    receipt = json.loads((work/'checked.json').read_bytes())
    assert receipt['target'] == target and receipt['profile'] == 'release'
    programs = require_programs(receipt)
    assert driver.inputs(source) == receipt['inputs'] == driver.inputs(driver.ROOT)
    assert driver.digest(source/'Cargo.lock') == receipt['inputs']['tools/release/Cargo.lock']
    version = run('rustc', '-vV').decode()
    assert check.RUST in version
    host, = re.findall('^host: (.*)$', version, re.M)
    tools = Path(run('rustc', '--print', 'sysroot').decode().strip())/'lib/rustlib'/host/'bin'
    arm.LLVM_OBJDUMP = str(tools/'llvm-objdump')
    with tempfile.TemporaryDirectory(dir=work) as folder:
        lib, dep, worker, cases = kernels(source, Path(folder), tools, target, programs, jobs=jobs)
        expected = {(case[1], case[-3], case[-2]) for case in cases}
        want_cases = 79 if target == check.TARGET else 42
        assert len(expected) == len(cases) == want_cases, (target, len(cases), want_cases)
        for case, steps in workers.each(worker, cases, jobs):
            expected.remove(case)
            name, count, same = case
            print(name, count, same if same in ('in place', 'b1', 'b1_32', 'short_t16', 'short_t32', 'table2', 'tweak_t16', 'tweak_t32') else 'input=last' if same else 'separate', steps, flush=True)
        assert not expected, expected
        assert driver.inputs(source) == receipt['inputs'] == driver.inputs(driver.ROOT)
        assert driver.digest(source/'Cargo.lock') == receipt['inputs']['tools/release/Cargo.lock']
        archive = retain(lib, dep, work, Path(folder), host, target)
        if target == check.TARGET:
            print(f'{target}: checked all shims (c1/c1u, in-place c1/c1u, short 16/32, two-chunks, prefetch_cold, 32 tweak leaves), b1/b1_32, compress_at16/32, k2/kn2, 10 packed-tweak kernels (inductive 0..=isize::MAX) and {len(cases)} kernel cases:', archive, 'SHA-256', driver.digest(archive))
        else:
            print(f'{target}: checked all six shims, both one-block in-place cases, b1/b1_32, compress_at16/32 and {len(cases)} kernel cases:', archive, 'SHA-256', driver.digest(archive))


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve(), int(sys.argv[2]), *sys.argv[3:])
