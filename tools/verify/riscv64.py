"""A symbolic RV64I machine for proving the RISC-V Tier 2 kernels
(#598), in the style of aarch64.py but deliberately small: the scalar
kernel is straight-line code, so the machine needs concrete stack
offsets, symbolic 64-bit register terms, and byte-addressed regions
with contract checking (bounds, writability, no unwritten reads).

Instruction subset (everything c/blake3_scalar_riscv64.S uses):
addi, addw, andi, lbu, ld, li, lw, or, sd, slli, slliw, srli, srliw,
sw, xor, ret. Anything else raises Unproved.
"""

import re
import subprocess
import tempfile
import os

from z3 import BitVec, BitVecVal, Concat, Extract, SignExt, ZeroExt


class Unproved(Exception):
    pass


class Ptr:
    def __init__(self, region, offset):
        self.region, self.offset = region, offset

    def __add__(self, n):
        if not isinstance(n, int) or not isinstance(self.offset, int):
            raise Unproved("pointer arithmetic with a symbolic offset (offsets must stay concrete)")
        return Ptr(self.region, self.offset + n)

    def __sub__(self, n):
        if not isinstance(n, int) or not isinstance(self.offset, int):
            raise Unproved("pointer arithmetic with a symbolic offset (offsets must stay concrete)")
        return Ptr(self.region, self.offset - n)

    def __repr__(self):
        return f"Ptr({self.region}, {self.offset})"


class Region:
    def __init__(self, name, size, writable, initial=None):
        """`initial`: offset -> 8-bit term for untouched bytes, or None."""
        self.name, self.size, self.writable, self.initial = name, size, writable, initial
        self.bytes = {}

    def read_byte(self, off):
        if off in self.bytes:
            return self.bytes[off]
        if self.initial is None:
            raise Unproved(f"read of unwritten {self.name}+{off}")
        return self.initial(off)

    def write_byte(self, off, val):
        self.bytes[off] = val


REGS = (["zero", "ra", "sp", "gp", "tp"] + [f"a{i}" for i in range(8)]
        + [f"t{i}" for i in range(7)] + [f"s{i}" for i in range(12)])


class Machine:
    def __init__(self, code, regions):
        """`code`: {address: (mnemonic, [operands])}; `regions`: {name: Region}."""
        self.code, self.regions = code, regions
        self.x = {r: BitVecVal(0, 64) for r in REGS}
        self.x["sp"] = Ptr("stack", regions["stack"].size)
        self.x["ra"] = Ptr("return", 0)
        self.steps = 0

    def reg(self, name):
        if name == "zero":
            return BitVecVal(0, 64)
        v = self.x[name]
        if isinstance(v, Ptr):
            raise Unproved(f"arithmetic on pointer in {name}")
        return v

    def set(self, name, val):
        if name == "zero":
            return
        if isinstance(val, int):
            val = BitVecVal(val & ((1 << 64) - 1), 64)
        self.x[name] = val

    def access(self, addr, n, write):
        if not isinstance(addr, Ptr):
            raise Unproved(f"access through a non-pointer {addr!r}")
        if not isinstance(addr.offset, int):
            raise Unproved(f"access with a symbolic offset at {addr!r} (offsets must stay concrete)")
        r = self.regions.get(addr.region)
        if r is None:
            raise Unproved(f"access to {addr.region}, which is not memory")
        if not (0 <= addr.offset and addr.offset + n <= r.size):
            raise Unproved(f"{'write' if write else 'read'} of {n} bytes at {addr} outside {r.name} [0, {r.size})")
        if write and not r.writable:
            raise Unproved(f"write to read-only {r.name}")
        return r

    def load(self, addr, n, signed):
        r = self.access(addr, n, False)
        parts = [r.read_byte(addr.offset + i) for i in range(n)]
        val = Concat(*reversed(parts)) if n > 1 else parts[0]
        if n == 8:
            return val
        return SignExt(64 - 8 * n, val) if signed else ZeroExt(64 - 8 * n, val)

    def store(self, addr, val, n):
        r = self.access(addr, n, True)
        for i in range(n):
            r.write_byte(addr.offset + i, Extract(8 * i + 7, 8 * i, val))


def _imm(s):
    return int(s, 0)


def step(m, pc, mnem, ops):
    """Execute one instruction; return next pc, or "ret"."""
    def r(name):
        return m.reg(name)

    def mem(op):
        # offset(base) form
        mm = re.fullmatch(r"(-?(?:0x[0-9a-fA-F]+|\d+))\((\w+)\)", op)
        if not mm:
            raise Unproved(f"bad memory operand {op!r}")
        base = m.x[mm.group(2)]
        if not isinstance(base, Ptr):
            raise Unproved(f"memory access through non-pointer {mm.group(2)}")
        return base + int(mm.group(1), 0)

    if mnem == "ret":
        return "ret"
    dst = ops[0] if ops else None
    if mnem == "addi":
        base = m.x[ops[1]]
        if isinstance(base, Ptr):
            m.set(dst, base + _imm(ops[2]))
        else:
            m.set(dst, r(ops[1]) + _imm(ops[2]))
    elif mnem == "addw":
        m.set(dst, SignExt(32, Extract(31, 0, r(ops[1]) + r(ops[2]))))
    elif mnem == "andi":
        m.set(dst, r(ops[1]) & _imm(ops[2]))
    elif mnem == "li":
        m.set(dst, _imm(ops[1]))
    elif mnem == "lui":
        # imm is the 20-bit upper immediate; masking also normalizes a
        # signed-decimal rendering (e.g. `lui a0, -1`) to the same bits.
        m.set(dst, SignExt(32, BitVecVal((_imm(ops[1]) & 0xFFFFF) << 12, 32)))
    elif mnem == "zext.b":
        m.set(dst, ZeroExt(56, Extract(7, 0, r(ops[1]))))
    elif mnem == "slli":
        m.set(dst, r(ops[1]) << _imm(ops[2]))
    elif mnem == "slliw":
        m.set(dst, SignExt(32, Extract(31, 0, r(ops[1])) << _imm(ops[2])))
    elif mnem == "srli":
        from z3 import LShR
        m.set(dst, LShR(r(ops[1]), _imm(ops[2])))
    elif mnem == "srliw":
        from z3 import LShR
        m.set(dst, SignExt(32, LShR(Extract(31, 0, r(ops[1])), _imm(ops[2]))))
    elif mnem == "or":
        m.set(dst, r(ops[1]) | r(ops[2]))
    elif mnem == "xor":
        m.set(dst, r(ops[1]) ^ r(ops[2]))
    elif mnem == "lw":
        m.set(dst, m.load(mem(ops[1]), 4, True))
    elif mnem == "lbu":
        m.set(dst, m.load(mem(ops[1]), 1, False))
    elif mnem == "ld":
        m.set(dst, m.load(mem(ops[1]), 8, False))
    elif mnem == "sw":
        m.store(mem(ops[1]), Extract(31, 0, r(ops[0])), 4)
    elif mnem == "sd":
        v = m.x[ops[0]]
        if isinstance(v, Ptr):
            raise Unproved("storing a pointer with sd (kernel stores only data)")
        m.store(mem(ops[1]), v, 8)
    else:
        raise Unproved(f"unhandled instruction {mnem} {ops}")
    return pc + 4


def run(m, entry, max_steps=100_000):
    pc = entry
    while True:
        m.steps += 1
        if m.steps > max_steps:
            raise Unproved("too many steps")
        if pc not in m.code:
            raise Unproved(f"execution reached {pc:#x}, outside the code under proof")
        mnem, ops = m.code[pc]
        nxt = step(m, pc, mnem, ops)
        if nxt == "ret":
            to = m.x["ra"]
            if isinstance(to, Ptr) and to.region == "return":
                return m
            raise Unproved(f"return through {to!r}")
        pc = nxt


CC = os.environ.get("RISCV_CC", "clang")


def assemble(path):
    obj = os.path.join(tempfile.mkdtemp(), "kernel.o")
    subprocess.run([CC, "--target=riscv64-linux-gnu", "-march=rv64i", "-c", path, "-o", obj], check=True)
    return obj


def symbols(obj):
    """Symbols defined in .text, by name. Mapping symbols ($x/$d) are
    dropped, so a section or file symbol can never alias a kernel entry
    or its end label; callers assert the exact names they need exist."""
    out = subprocess.run(["llvm-objdump", "--syms", obj], capture_output=True, text=True, check=True).stdout
    syms = {}
    for line in out.splitlines():
        parts = line.split()
        # ADDR FLAGS SECTION SIZE NAME (flags may be several tokens)
        if len(parts) < 5:
            continue
        try:
            addr = int(parts[0], 16)
        except ValueError:
            continue
        if ".text" not in parts or parts[-1].startswith("$"):
            continue
        syms[parts[-1]] = addr
    return syms


def disassemble(obj, start, stop):
    out = subprocess.run(["llvm-objdump", "-d", "--no-show-raw-insn", obj],
                         capture_output=True, text=True, check=True).stdout
    code = {}
    for line in out.splitlines():
        mm = re.match(r"\s*([0-9a-f]+):\s+(\S+)\s*(.*)", line)
        if not mm:
            continue
        addr = int(mm.group(1), 16)
        if not (start <= addr < stop):
            continue
        ops = [o.strip() for o in mm.group(3).split(",")] if mm.group(3).strip() else []
        # objdump prints register-offset operands without spaces already; strip comments
        ops = [o.split("<")[0].strip() for o in ops]
        # Some objdump configurations print x8 as fp; the machine calls it s0.
        ops = [("s0" if o == "fp" else o) for o in ops]
        code[addr] = (mm.group(2), ops)
    # Nothing in [start, stop) may be silently dropped: the proved code is
    # exactly the contiguous instruction stream between the two symbols.
    expect = start
    for addr in sorted(code):
        if addr != expect:
            raise Unproved(f"disassembly gap at {addr:#x} (expected {expect:#x}); refusing to prove a partial stream")
        expect = addr + 4
    if expect != stop:
        raise Unproved(f"disassembly ends at {expect:#x}, but the end symbol is at {stop:#x}")
    return code
