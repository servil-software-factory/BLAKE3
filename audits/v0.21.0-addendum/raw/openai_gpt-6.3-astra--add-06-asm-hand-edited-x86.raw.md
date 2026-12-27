# Delta Correctness Audit — `v0.21.0-addendum`

**Partition:** `add-06-asm-hand-edited-x86`  
**Base:** `db6038ea73c1f6182558020337d558ac26c8bc08`  
**Target:** `b3f068b86daf6fafe8d6077ddda70b85568633f5`

**Scope:** Static functional-correctness and interoperability review of the supplied diff, rather than vulnerability discovery. Neither revision was independently built or executed.

## Findings summary

| ID | Severity | Component | Status |
|---|---|---|---|
| COR-01 | Medium | AVX-512 P16 counter initialization | Confirmed arithmetic discrepancy; caller reachability unverified |

## COR-01 — AVX-512 P16 omits counter carry propagation

**Severity:** Medium, conditional on supported counter values  
**Location:** `c/blake3_avx512_32.S:932–945`  
**Function:** `blake3_servil_avx512_p16`

### Primary-source evidence

The target initializes the low and high counter words independently:

```asm
vpbroadcastd zmm13, r9d
mov rcx, r9
shr rcx, 32
vpbroadcastd zmm14, ecx
```

The newly introduced counter adjustment subsequently modifies only the low word:

```asm
mov rcx, rbx
shr rcx, 32
and ecx, 3
test rcx, rcx
jz .Lctr16_done
shl rcx, 7
lea rax, [rip + .Lindices32]
add rax, rcx
vpaddd zmm13, zmm13, ZMMWORD PTR [rax]
.Lctr16_done:
```

By contrast, the P32 implementation at `c/blake3_avx512_32.S:65–69` explicitly performs carry propagation:

```asm
vpcmpud k1, zmm2, zmm0, 1
vpcmpud k2, zmm3, zmm0, 1
vpbroadcastd zmm4, r10d
vpaddd zmm5 {k1}, zmm1, zmm4
vpaddd zmm6 {k2}, zmm1, zmm4
```

### Concrete arithmetic trigger

At P16 counter initialization:

- Base counter: `0x00000000FFFFFFFF`
- Counter-table selector: `1`
- Lane index: `1`
- Selected lane increment: `1`

The newly added table at `c/blake3_avx512_32.S:1281` supplies alternating zero and one increments.

| Counter component | Expected 64-bit addition | P16 implementation |
|---|---:|---:|
| Low word | `0x00000000` | `0x00000000` |
| High word | `0x00000001` | `0x00000000` |
| Combined | `0x0000000100000000` | `0x0000000000000000` |

`VPADDD` performs independent 32-bit additions. The high-word register, `zmm14`, remains unchanged when the low word wraps.

### Delta attribution

The original P16 implementation broadcast the counter without performing the newly introduced lane-dependent additions. The target introduces those additions without corresponding high-word carry handling.

### Recommended fix

Implement full-width lane counter addition, including unsigned low-word carry propagation, consistently with P32.

Alternatively, if P16 deliberately accepts only counter bases for which wrapping is impossible, document and enforce that precondition at its caller.

**Confirmation limitation:** The supplied partition does not contain the P16 caller or its complete input contract. The arithmetic discrepancy is directly established, but its reachability through supported release APIs cannot be confirmed from this diff alone.

## Remaining functional-correctness review

| File | Result |
|---|---|
| `c/blake3_avx2_x86-64_unix.S` | No additional confirmed functional defect. |
| `c/blake3_avx512_32.S` | COR-01 above. |
| `c/blake3_sse41_x86-64_unix.S` | No additional confirmed functional defect. |

For the SSE4.1 and AVX2 loop conversions, the supplied changes preserve the seven schedule rows, corresponding message-word offsets, sentinel termination, and explicit restoration of the outer-loop comparison.

## Conclusion

**One confirmed assembly-level arithmetic discrepancy, with release-level reachability unresolved.**

The supplied evidence does not establish an unconditional, supported-input regression. Verification of the P16 caller's counter-alignment and range invariants is necessary before classifying COR-01 as a confirmed release defect.