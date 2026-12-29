/-
  Formal Rust-to-spec proofs for `TreeHasher::parent_cv`,
  `TreeHasher::last_parent_cv`, and `Platform::own_core` on unmodified
  `src/throughput.rs` and `src/platform.rs`.

  Compiles identically against BOTH `dev` (checked arithmetic) and `release`
  (wrapping arithmetic) Charon + Aeneas extractions with zero runtime axioms.
-/
import Checked
import Api.Funs

open Aeneas Aeneas.Std Result ControlFlow Error merkle_api Checked

set_option linter.concreteInstances false
set_option linter.unusedTactic false
set_option linter.unreachableTactic false
set_option linter.unusedSimpArgs false

namespace MerkleVerify

/-! ### Bit/Coordinate Helpers for `Cv` Placement Encoding (`((level + 1) << 56) | index`) -/

/-- Construct a `U64` from a natural number modulo `2^64`. -/
abbrev mkU64 (n : Nat) : U64 := UScalar.mk (ty := .U64) (BitVec.ofNat 64 n)

/-- Construct a `U32` from a natural number modulo `2^32`. -/
abbrev mkU32 (n : Nat) : U32 := UScalar.mk (ty := .U32) (BitVec.ofNat 32 n)

/-- Packed `Cv.place` encoding for valid `(level, index)` with `level < 255` and `index < 2^56`. -/
def packPlace (level index : Nat) : U64 :=
  mkU64 ((level + 1) * 2 ^ 56 + index)

private theorem packPlace_val (level index : Nat) (hl : level < 255) (hi : index < 2 ^ 56) :
    (packPlace level index).val = (level + 1) * 2 ^ 56 + index := by
  change (BitVec.ofNat 64 ((level + 1) * 2 ^ 56 + index)).toNat = _
  rw [BitVec.toNat_ofNat]
  exact Nat.mod_eq_of_lt (by omega)

private theorem chunk_eval : throughput.CHUNK = ok 1024#u64 := by
  rw [throughput.CHUNK, CHUNK_LEN]
  apply congrArg ok
  apply UScalar.eq_of_val_eq
  simp [UScalar.cast_val_eq]

private theorem parent_flag_eval : PARENT = ok 4#u8 := by
  rw [PARENT]; rfl

private theorem wrapAdd {ty : UScalarTy} (a b c : UScalar ty) (h : c.val = a.val + b.val) :
    UScalar.wrapping_add a b = c := by
  apply UScalar.eq_of_val_eq
  rw [UScalar.wrapping_add_val_eq, ← h, UScalar.size, Nat.mod_eq_of_lt c.hBounds]

private theorem sub_u64_both (a b : U64) (h : b.val ≤ a.val) :
    ∃ r : U64, (a - b = ok r ∧ U64.wrapping_sub a b = r) ∧ r.val = a.val - b.val := by
  obtain ⟨r, hok, hv, _⟩ := Checked.succeeds (UScalar.sub_spec (x := a) (y := b) h)
  exact ⟨r, ⟨hok, Checked.wrapSub a b r h hv⟩, hv⟩

private theorem add_u64_both (a b : U64) (h : a.val + b.val < 2 ^ 64) :
    ∃ r : U64, (a + b = ok r ∧ U64.wrapping_add a b = r) ∧ r.val = a.val + b.val := by
  have hm : a.val + b.val ≤ UScalar.max .U64 := by
    rw [UScalar.max, UScalarTy.U64_numBits_eq]; omega
  obtain ⟨r, hok, hv⟩ := Checked.succeeds (UScalar.add_spec (x := a) (y := b) hm)
  exact ⟨r, ⟨hok, wrapAdd a b r hv⟩, hv⟩

private theorem shl_u64_both (a : U64) (s : U32) (hs : s.val < 64) :
    ∃ r : U64, (a <<< s = ok r ∧ U64.wrapping_shl a s = r) ∧
      r.val = (a.val * 2 ^ s.val) % 2 ^ 64 := by
  obtain ⟨r, hok, hv, hbv⟩ := Checked.succeeds (U64.ShiftLeft_spec a s hs)
  refine ⟨r, ⟨hok, Checked.wrapShift a s r hs hbv⟩, ?_⟩
  change r.bv.toNat = _
  rw [hbv, BitVec.toNat_shiftLeft, Nat.shiftLeft_eq]; rfl

private theorem shr_u64_both (a : U64) (s : U32) (hs : s.val < 64) :
    ∃ r : U64, (a >>> s = ok r ∧ U64.wrapping_shr a s = r) ∧
      r.val = a.val / 2 ^ s.val := by
  obtain ⟨r, hok, hv, hbv⟩ := Checked.succeeds (U64.ShiftRight_spec a s hs)
  have hw : U64.wrapping_shr a s = r := by
    apply UScalar.eq_of_val_eq
    change (U64.wrapping_shr a s).bv.toNat = r.bv.toNat
    rw [U64.wrapping_shr_bv_eq, Nat.mod_eq_of_lt hs, hbv]; rfl
  refine ⟨r, ⟨hok, hw⟩, ?_⟩
  rw [hv, Nat.shiftRight_eq_div_pow]

private theorem shr1_u64_both (x : U64) :
    ∃ y : U64,
      (x >>> 1#i32 = ok y ∧
       Std.U64.wrapping_shr x (IScalar.hcast .U32 1#i32) = y) ∧
      y.val = x.val / 2 := by
  have h1i : (1#i32).val = 1 := rfl
  have h1n : (1#i32).toNat = 1 := rfl
  have h1c : (IScalar.hcast .U32 1#i32).val = 1 := by decide
  obtain ⟨y, hy, hyv, hbv⟩ := Checked.succeeds (U64.ShiftRight_IScalar_spec x 1#i32 (by omega) (by omega))
  have hw : Std.U64.wrapping_shr x (IScalar.hcast .U32 1#i32) = y := by
    apply UScalar.eq_of_val_eq
    change (Std.U64.wrapping_shr x (IScalar.hcast .U32 1#i32)).bv.toNat = y.bv.toNat
    rw [U64.wrapping_shr_bv_eq, h1c, hbv, h1n]; rfl
  exact ⟨y, ⟨hy, hw⟩, by rw [hyv, h1n, Nat.shiftRight_eq_div_pow]⟩

private theorem shl_1_56_both :
    1#u64 <<< throughput.LEVEL_SHIFT = ok (mkU64 (2 ^ 56)) ∧
    U64.wrapping_shl 1#u64 throughput.LEVEL_SHIFT = mkU64 (2 ^ 56) := by
  have h56 : throughput.LEVEL_SHIFT.val = 56 := by unfold throughput.LEVEL_SHIFT; decide
  obtain ⟨r, hr, hrv⟩ := shl_u64_both 1#u64 throughput.LEVEL_SHIFT (by omega)
  have h1 : (1#u64).val = 1 := rfl
  have heq : r = mkU64 (2 ^ 56) := by
    apply UScalar.eq_of_val_eq
    rw [hrv, h1, h56]; decide
  rw [← heq]; exact hr

private theorem index_mask_eval :
    throughput.INDEX_MASK = ok (mkU64 (2 ^ 56 - 1)) := by
  obtain ⟨r, hr, hrv⟩ := sub_u64_both (mkU64 (2 ^ 56)) 1#u64 (by decide)
  have heq : r = mkU64 (2 ^ 56 - 1) := by
    apply UScalar.eq_of_val_eq
    have h256 : (mkU64 (2 ^ 56)).val = 2 ^ 56 := by decide
    have h1 : (1#u64).val = 1 := rfl
    rw [hrv, h256, h1]; decide
  rw [← heq]
  unfold throughput.INDEX_MASK
  simp only [shl_1_56_both.1, shl_1_56_both.2, Std.lift, hr.1, hr.2, bind_ok]

private theorem sub_u32_both (a b : U32) (h : b.val ≤ a.val) :
    ∃ r : U32, (a - b = ok r ∧ U32.wrapping_sub a b = r) ∧ r.val = a.val - b.val := by
  obtain ⟨r, hok, hv, _⟩ := Checked.succeeds (UScalar.sub_spec (x := a) (y := b) h)
  exact ⟨r, ⟨hok, Checked.wrapSub a b r h hv⟩, hv⟩

private theorem u64_and_val (a b : U64) : (a &&& b).val = a.val &&& b.val := by
  change (a.bv &&& b.bv).toNat = a.bv.toNat &&& b.bv.toNat
  exact BitVec.toNat_and a.bv b.bv

private theorem u64_and_1_val (x : U64) : (x &&& 1#u64).val = x.val % 2 := by
  rw [u64_and_val]
  have h1 : (1#u64).val = 2 ^ 1 - 1 := rfl
  rw [h1, Nat.and_two_pow_sub_one_eq_mod]

private theorem nat_and_high8_mask (hi lo : Nat) (hhi : hi < 256) (hlo : lo < 2 ^ 56) :
    (hi * 2 ^ 56 + lo) &&& (2 ^ 64 - 2 ^ 56) = hi * 2 ^ 56 := by
  apply Nat.eq_of_testBit_eq
  intro i
  rw [Nat.testBit_and]
  have hmul : 2 ^ 64 - 2 ^ 56 = (2 ^ 8 - 1) * 2 ^ 56 := by omega
  by_cases h56 : i < 56
  · have h1 : (2 ^ 64 - 2 ^ 56).testBit i = false := by
      rw [hmul, Nat.testBit_mul_two_pow]; simp [h56]
    have h2 : (hi * 2 ^ 56).testBit i = false := by
      rw [Nat.testBit_mul_two_pow]; simp [h56]
    rw [h1, h2, Bool.and_false]
  · by_cases h64 : i < 64
    · have h1 : (2 ^ 64 - 2 ^ 56).testBit i = true := by
        rw [hmul, Nat.testBit_mul_two_pow]
        have hle : 56 ≤ i := by omega
        have hlt8 : i - 56 < 8 := by omega
        simp only [hle, decide_true, Bool.true_and, Nat.testBit_two_pow_sub_one, hlt8]
      have h2 : (hi * 2 ^ 56 + lo).testBit i = (hi * 2 ^ 56).testBit i := by
        have hle : 56 ≤ i := by omega
        rw [Nat.testBit_eq_decide_div_mod_eq, Nat.testBit_eq_decide_div_mod_eq]
        have hdiv : (hi * 2 ^ 56 + lo) / 2 ^ i = (hi * 2 ^ 56) / 2 ^ i := by
          have hpow : 2 ^ i = 2 ^ 56 * 2 ^ (i - 56) := by
            rw [← Nat.pow_add, Nat.add_sub_cancel' hle]
          rw [hpow, ← Nat.div_div_eq_div_mul, ← Nat.div_div_eq_div_mul]
          apply congrArg (· / 2 ^ (i - 56))
          have hpos : 0 < 2 ^ 56 := Nat.two_pow_pos 56
          rw [Nat.mul_comm hi (2 ^ 56), Nat.mul_add_div hpos, Nat.div_eq_of_lt hlo,
              Nat.mul_div_right hi hpos, Nat.add_zero]
        rw [hdiv]
      rw [h1, h2, Bool.and_true]
    · have hlt64_1 : hi * 2 ^ 56 + lo < 2 ^ 64 := by
        have : hi * 2 ^ 56 + 2 ^ 56 ≤ 256 * 2 ^ 56 := by
          rw [← Nat.succ_mul]; exact Nat.mul_le_mul_right _ hhi
        exact Nat.lt_of_lt_of_le (Nat.add_lt_add_left hlo _) (by simpa [show 256 * 2 ^ 56 = 2 ^ 64 from rfl] using this)
      have hlt64_2 : hi * 2 ^ 56 < 2 ^ 64 := Nat.lt_of_le_of_lt (Nat.le_add_right _ _) hlt64_1
      have hpow : 2 ^ 64 ≤ 2 ^ i := Nat.pow_le_pow_right Nat.zero_lt_two (Nat.le_of_not_lt h64)
      have hb1 : (hi * 2 ^ 56 + lo).testBit i = false :=
        Nat.testBit_lt_two_pow (Nat.lt_of_lt_of_le hlt64_1 hpow)
      have hb2 : (hi * 2 ^ 56).testBit i = false :=
        Nat.testBit_lt_two_pow (Nat.lt_of_lt_of_le hlt64_2 hpow)
      rw [hb1, hb2]; rfl

private theorem nonzero_u64_ok [MerkleHost] (v : U64) (hne : v ≠ 0#u64) :
    throughput.nonzero_u64 v = ok v := by
  have hne_b : (v != 0#u64) = true := bne_iff_ne.mpr hne
  simp only [throughput.nonzero_u64, massert, hne_b, ↓reduceIte,
             core.num.nonzero.NonZero.new, core.option.Option.expect, ofOption, bind_ok]

private theorem parent_place_exact [MerkleHost] (level index : Nat)
    (hl : level + 1 < 255) (hi : index < 2 ^ 56) :
    throughput.parent_place (packPlace level index) = ok (packPlace (level + 1) (index / 2)) := by
  have hpv := packPlace_val level index (by omega) hi
  have hpv' := packPlace_val (level + 1) (index / 2) hl (by omega)
  have him := index_mask_eval
  have hand_mask : ((packPlace level index) &&& (mkU64 (2 ^ 56 - 1))).val = index := by
    rw [u64_and_val]
    have h2 : (mkU64 (2 ^ 56 - 1)).val = 2 ^ 56 - 1 := by decide
    rw [h2, Nat.and_two_pow_sub_one_eq_mod, hpv, Nat.mul_add_mod_self_right, Nat.mod_eq_of_lt hi]
  have hnot_and : ((packPlace level index) &&& ~~~(mkU64 (2 ^ 56 - 1))).val =
      (level + 1) * 2 ^ 56 := by
    rw [u64_and_val, hpv]
    have hmask : (~~~(mkU64 (2 ^ 56 - 1))).val = 2 ^ 64 - 2 ^ 56 := by decide
    rw [hmask]
    exact nat_and_high8_mask (level + 1) index (by omega) hi
  obtain ⟨hi4, hhi4, hhi4v⟩ := add_u64_both
    ((packPlace level index) &&& ~~~(mkU64 (2 ^ 56 - 1)))
    (mkU64 (2 ^ 56)) (by
      have h256 : (mkU64 (2 ^ 56)).val = 2 ^ 56 := by decide
      omega)
  obtain ⟨hi6, hhi6, hhi6v⟩ := shr1_u64_both ((packPlace level index) &&& (mkU64 (2 ^ 56 - 1)))
  have hhi6v' : hi6.val = index / 2 := by rw [hhi6v, hand_mask]
  obtain ⟨hi7, hhi7, hhi7v⟩ := add_u64_both hi4 hi6 (by
      have h256 : (mkU64 (2 ^ 56)).val = 2 ^ 56 := by decide
      omega)
  have hfinal : hi7 = packPlace (level + 1) (index / 2) := by
    apply UScalar.eq_of_val_eq
    have h256 : (mkU64 (2 ^ 56)).val = 2 ^ 56 := by decide
    omega
  have hnz : packPlace (level + 1) (index / 2) ≠ 0#u64 := by
    intro h0; have : (packPlace (level + 1) (index / 2)).val = 0 := by rw [h0]; rfl
    omega
  unfold throughput.parent_place
  simp only [core.num.nonzero.NonZero.get, him, Std.lift, shl_1_56_both.1, shl_1_56_both.2,
             hhi4.1, hhi4.2, hhi6.1, hhi6.2, hhi7.1, hhi7.2, hfinal, nonzero_u64_ok _ hnz, bind_ok]

/-- `Platform::to_own_core` maps `SME2 -> NEON` and preserves `NEON -> NEON`. -/
theorem platform_to_own_core_exact [MerkleHost] (p : platform.Platform) :
    platform.Platform.to_own_core p = ok platform.Platform.NEON := by
  unfold platform.Platform.to_own_core
  cases p <;> simp only [Bool.false_eq_true, ↓reduceIte, bind_ok]

/-- `TreeHasher::parent_cv` accepts valid sibling `Cv`s (`left.level == right.level`,
    `left.index` even, `right.index == left.index + 1`), hashes with `flags | PARENT`,
    and places the result at `(level + 1, left.index / 2)`. -/
theorem tree_hasher_parent_cv_exact [host : MerkleHost]
    (self : throughput.TreeHasher)
    (lv rv : Array U8 32#usize) (level index : Nat)
    (hl : level + 1 < 255) (hi : index + 1 < 2 ^ 56) (heven : index % 2 = 0)
    (out : Array U8 32#usize)
    (hcomp : host.aarch64_parent_compress self.domain.key (self.domain.flags ||| 4#u8) lv rv = ok out) :
    throughput.TreeHasher.parent_cv self
      { value := lv, place := packPlace level index }
      { value := rv, place := packPlace level (index + 1) } =
    ok { value := out, place := packPlace (level + 1) (index / 2) } := by
  have hpv := packPlace_val level index (by omega) (by omega)
  have hrv := packPlace_val level (index + 1) (by omega) hi
  have hand1 : (packPlace level index &&& 1#u64) = 0#u64 := by
    apply UScalar.eq_of_val_eq
    rw [u64_and_1_val, hpv]
    change ((level + 1) * 2 ^ 56 + index) % 2 = 0
    omega
  obtain ⟨r1, hr1, hr1v⟩ := add_u64_both (packPlace level index) 1#u64 (by
    have : (1#u64).val = 1 := rfl; omega)
  have hr_eq : packPlace level (index + 1) = r1 := by
    apply UScalar.eq_of_val_eq; have : (1#u64).val = 1 := rfl; omega
  have hbare : throughput.TreeHasher.bare_parent_cv self lv rv = ok out := by
    unfold throughput.TreeHasher.bare_parent_cv
    cases self.platform <;>
      simp only [domain.Domain.impl.key, domain.Domain.impl.flags, parent_flag_eval,
                 Std.lift, throughput.aarch64_parent_compress, hcomp, bind_ok]
  unfold throughput.TreeHasher.parent_cv
  simp only [core.num.nonzero.NonZero.get, Std.lift, hand1, ↓reduceIte, hr1.1, hr1.2, hr_eq, hbare,
             parent_place_exact level index hl (by omega), bind_ok]

private theorem panic_fmt_debug {T α : Type _} {I : core.fmt.Debug T} (x : T)
    (k : core.fmt.rt.Argument → Result α) :
    (do let a ← core.fmt.rt.Argument.new_debug I x; k a) = k () := by
  simp only [core.fmt.rt.Argument.new_debug]; exact bind_ok _ _

private theorem panic_fmt_new_p {N M : Usize} {α : Type _}
    (a : Array U8 N) (b : Array core.fmt.rt.Argument M) :
    (do let _ ← core.fmt.Arguments.new a b; fail Error.panic : Result α) = fail Error.panic := by
  simp only [core.fmt.Arguments.new]; exact bind_ok _ _

/-- `TreeHasher::parent_cv` refuses non-sibling pairs (odd `left.index` or mismatched `right.place`). -/
theorem tree_hasher_parent_cv_refuses_non_siblings [host : MerkleHost]
    (self : throughput.TreeHasher)
    (left right : throughput.Cv)
    (hbad : left.place.val % 2 ≠ 0 ∨ (left.place.val + 1 < 2 ^ 64 ∧ right.place.val ≠ left.place.val + 1)) :
    throughput.TreeHasher.parent_cv self left right = fail .panic := by
  have hbit : (left.place &&& 1#u64).val = left.place.val % 2 := u64_and_1_val left.place
  unfold throughput.TreeHasher.parent_cv
  rcases hbad with hodd | ⟨hfit, hne⟩
  · have hne0 : (left.place &&& 1#u64) ≠ 0#u64 := fun h => by
      have := congrArg UScalar.val h; simp at this; omega
    simp only [core.num.nonzero.NonZero.get, Std.lift, hne0, ↓reduceIte,
               panic_fmt_debug, panic_fmt_new_p, bind_ok]
  · by_cases hbit0 : (left.place &&& 1#u64) = 0#u64
    · obtain ⟨r1, hr1, hr1v⟩ := add_u64_both left.place 1#u64 (by
        have : (1#u64).val = 1 := rfl; omega)
      have hne_r : right.place ≠ r1 := fun h => by
        have := congrArg UScalar.val h; have : (1#u64).val = 1 := rfl; omega
      simp only [core.num.nonzero.NonZero.get, Std.lift, hbit0, ↓reduceIte, hr1.1, hr1.2, hne_r,
                 panic_fmt_debug, panic_fmt_new_p, bind_ok]
    · simp only [core.num.nonzero.NonZero.get, Std.lift, hbit0, ↓reduceIte,
                 panic_fmt_debug, panic_fmt_new_p, bind_ok]

/-- `TreeHasher::last_parent_cv` accepts a valid left sibling `Cv` and trailing `LastCv`
    (`left.index` even, `right.first_chunk == (left.index + 1) << left.level`), hashes with
    `flags | PARENT`, and returns `first_chunk = left.index << level`, `len = (1024 << level) + right.len`. -/
theorem tree_hasher_last_parent_cv_exact [host : MerkleHost]
    (self : throughput.TreeHasher)
    (lv rv : Array U8 32#usize) (level index : Nat) (rlen : U64)
    (hl : level < 54) (hi : (index + 1) * 2 ^ level < 2 ^ 56) (heven : index % 2 = 0)
    (hlen_fit : 1024 * 2 ^ level + rlen.val < 2 ^ 64)
    (out : Array U8 32#usize)
    (hcomp : host.aarch64_parent_compress self.domain.key (self.domain.flags ||| 4#u8) lv rv = ok out) :
    throughput.TreeHasher.last_parent_cv self
      { value := lv, place := packPlace level index }
      { value := rv,
        first_chunk := mkU64 ((index + 1) * 2 ^ level),
        len := rlen } =
    ok { value := out,
         first_chunk := mkU64 (index * 2 ^ level),
         len := mkU64 (1024 * 2 ^ level + rlen.val) } := by
  have h2l : 1 ≤ 2 ^ level := Nat.one_le_two_pow
  have hi56 : index < 2 ^ 56 := by
    have : index + 1 ≤ (index + 1) * 2 ^ level := Nat.le_mul_of_pos_right _ (by omega)
    omega
  have hpv := packPlace_val level index (by omega) hi56
  have hlevel : throughput.Cv.level { value := lv, place := packPlace level index } =
      ok (mkU32 level) := by
    obtain ⟨sh, hsh, hshv⟩ := shr_u64_both (packPlace level index) throughput.LEVEL_SHIFT (by
      unfold throughput.LEVEL_SHIFT; decide)
    have hshv' : sh.val = level + 1 := by
      have h56 : throughput.LEVEL_SHIFT.val = 56 := by unfold throughput.LEVEL_SHIFT; decide
      rw [hshv, h56, hpv]; omega
    have hcast : (UScalar.cast .U32 sh).val = level + 1 := by
      have h32 : 2 ^ UScalarTy.U32.numBits = 2 ^ 32 := rfl
      rw [UScalar.cast_val_eq, hshv', h32]; exact Nat.mod_eq_of_lt (by omega)
    obtain ⟨lv32, hlv32, hlv32v⟩ := sub_u32_both (UScalar.cast .U32 sh) 1#u32 (by
      have : (1#u32).val = 1 := rfl; omega)
    have hlv_eq : lv32 = mkU32 level := by
      apply UScalar.eq_of_val_eq
      change lv32.val = (BitVec.ofNat 32 level).toNat
      rw [BitVec.toNat_ofNat, Nat.mod_eq_of_lt (by omega)]
      have : (1#u32).val = 1 := rfl; omega
    unfold throughput.Cv.level
    simp only [core.num.nonzero.NonZero.get, hsh.1, hsh.2, Std.lift, hlv32.1, hlv32.2, bind_ok, hlv_eq]
  have hindex : throughput.Cv.index { value := lv, place := packPlace level index } =
      ok (mkU64 index) := by
    have him := index_mask_eval
    have hand_eq : ((packPlace level index) &&& mkU64 (2 ^ 56 - 1)) = mkU64 index := by
      apply UScalar.eq_of_val_eq
      rw [u64_and_val]
      have h2 : (mkU64 (2 ^ 56 - 1)).val = 2 ^ 56 - 1 := by decide
      have hi_val : (mkU64 index).val = index := by
        change (BitVec.ofNat 64 index).toNat = index
        rw [BitVec.toNat_ofNat]; exact Nat.mod_eq_of_lt (by omega)
      rw [h2, Nat.and_two_pow_sub_one_eq_mod, hpv, Nat.mul_add_mod_self_right,
          Nat.mod_eq_of_lt hi56, hi_val]
    unfold throughput.Cv.index
    simp only [core.num.nonzero.NonZero.get, him, bind_ok, hand_eq]
  have hlv32v : (mkU32 level).val = level := by
    change (BitVec.ofNat 32 level).toNat = level; rw [BitVec.toNat_ofNat]; exact Nat.mod_eq_of_lt (by omega)
  have hidx64v : (mkU64 index).val = index := by
    change (BitVec.ofNat 64 index).toNat = index; rw [BitVec.toNat_ofNat]; exact Nat.mod_eq_of_lt (by omega)
  have hand1 : (mkU64 index &&& 1#u64) = 0#u64 := by
    apply UScalar.eq_of_val_eq; rw [u64_and_1_val, hidx64v]; simp [heven]
  obtain ⟨ip1, hip1, hip1v⟩ := add_u64_both (mkU64 index) 1#u64 (by
    have : (1#u64).val = 1 := rfl; omega)
  obtain ⟨fc_r, hfc_r, hfc_rv⟩ := shl_u64_both ip1 (mkU32 level) (by omega)
  have hfc_req : mkU64 ((index + 1) * 2 ^ level) = fc_r := by
    apply UScalar.eq_of_val_eq
    change (BitVec.ofNat 64 ((index + 1) * 2 ^ level)).toNat = fc_r.val
    rw [BitVec.toNat_ofNat, Nat.mod_eq_of_lt (by omega), hfc_rv, hlv32v, hip1v, hidx64v]
    have : (1#u64).val = 1 := rfl
    rw [this, Nat.mod_eq_of_lt (by omega)]
  obtain ⟨fc_l, hfc_l, hfc_lv⟩ := shl_u64_both (mkU64 index) (mkU32 level) (by omega)
  have hfc_leq : fc_l = mkU64 (index * 2 ^ level) := by
    apply UScalar.eq_of_val_eq
    change fc_l.val = (BitVec.ofNat 64 (index * 2 ^ level)).toNat
    have hmul_le : index * 2 ^ level < 2 ^ 64 := by
      have : index * 2 ^ level ≤ (index + 1) * 2 ^ level := Nat.mul_le_mul_right _ (by omega)
      omega
    rw [BitVec.toNat_ofNat, Nat.mod_eq_of_lt hmul_le, hfc_lv, hlv32v, hidx64v, Nat.mod_eq_of_lt hmul_le]
  obtain ⟨cl, hcl, hclv⟩ := shl_u64_both 1024#u64 (mkU32 level) (by omega)
  have hclv' : cl.val = 1024 * 2 ^ level := by
    have h1024 : (1024#u64).val = 1024 := rfl
    rw [hclv, h1024, hlv32v]; exact Nat.mod_eq_of_lt (by omega)
  obtain ⟨tot, htot, htotv⟩ := add_u64_both cl rlen (by omega)
  have htot_eq : tot = mkU64 (1024 * 2 ^ level + rlen.val) := by
    apply UScalar.eq_of_val_eq
    change tot.val = (BitVec.ofNat 64 (1024 * 2 ^ level + rlen.val)).toNat
    rw [BitVec.toNat_ofNat, Nat.mod_eq_of_lt hlen_fit, htotv, hclv']
  have hbare : throughput.TreeHasher.bare_parent_cv self lv rv = ok out := by
    unfold throughput.TreeHasher.bare_parent_cv
    cases self.platform <;>
      simp only [domain.Domain.impl.key, domain.Domain.impl.flags, parent_flag_eval,
                 Std.lift, throughput.aarch64_parent_compress, hcomp, bind_ok]
  unfold throughput.TreeHasher.last_parent_cv
  simp only [hlevel, hindex, Std.lift, hand1, ↓reduceIte, hip1.1, hip1.2, hfc_r.1, hfc_r.2,
             hfc_req, hbare, hfc_l.1, hfc_l.2, chunk_eval, hcl.1, hcl.2, htot.1, htot.2,
             bind_ok, hfc_leq, htot_eq]

/-- `TreeHasher::last_parent_cv` refuses non-sibling pairs (odd `left.index` or mismatched
    `right.first_chunk ≠ (left.index + 1) << left.level`). -/
theorem tree_hasher_last_parent_cv_refuses_non_siblings [host : MerkleHost]
    (self : throughput.TreeHasher)
    (lv : Array U8 32#usize) (level index : Nat) (right : throughput.LastCv)
    (hl : level < 54) (hi : (index + 1) * 2 ^ level < 2 ^ 56)
    (hbad : index % 2 ≠ 0 ∨ right.first_chunk.val ≠ (index + 1) * 2 ^ level) :
    throughput.TreeHasher.last_parent_cv self
      { value := lv, place := packPlace level index } right = fail .panic := by
  have h2l : 1 ≤ 2 ^ level := Nat.one_le_two_pow
  have hi56 : index < 2 ^ 56 := by
    have : index + 1 ≤ (index + 1) * 2 ^ level := Nat.le_mul_of_pos_right _ (by omega)
    omega
  have hpv := packPlace_val level index (by omega) hi56
  have hlevel : throughput.Cv.level { value := lv, place := packPlace level index } =
      ok (mkU32 level) := by
    obtain ⟨sh, hsh, hshv⟩ := shr_u64_both (packPlace level index) throughput.LEVEL_SHIFT (by
      unfold throughput.LEVEL_SHIFT; decide)
    have hshv' : sh.val = level + 1 := by
      have h56 : throughput.LEVEL_SHIFT.val = 56 := by unfold throughput.LEVEL_SHIFT; decide
      rw [hshv, h56, hpv]; omega
    have hcast : (UScalar.cast .U32 sh).val = level + 1 := by
      have h32 : 2 ^ UScalarTy.U32.numBits = 2 ^ 32 := rfl
      rw [UScalar.cast_val_eq, hshv', h32]; exact Nat.mod_eq_of_lt (by omega)
    obtain ⟨lv32, hlv32, hlv32v⟩ := sub_u32_both (UScalar.cast .U32 sh) 1#u32 (by
      have : (1#u32).val = 1 := rfl; omega)
    have hlv_eq : lv32 = mkU32 level := by
      apply UScalar.eq_of_val_eq
      change lv32.val = (BitVec.ofNat 32 level).toNat
      rw [BitVec.toNat_ofNat, Nat.mod_eq_of_lt (by omega)]
      have : (1#u32).val = 1 := rfl; omega
    unfold throughput.Cv.level
    simp only [core.num.nonzero.NonZero.get, hsh.1, hsh.2, Std.lift, hlv32.1, hlv32.2, bind_ok, hlv_eq]
  have hindex : throughput.Cv.index { value := lv, place := packPlace level index } =
      ok (mkU64 index) := by
    have him := index_mask_eval
    have hand_eq : ((packPlace level index) &&& mkU64 (2 ^ 56 - 1)) = mkU64 index := by
      apply UScalar.eq_of_val_eq
      rw [u64_and_val]
      have h2 : (mkU64 (2 ^ 56 - 1)).val = 2 ^ 56 - 1 := by decide
      have hi_val : (mkU64 index).val = index := by
        change (BitVec.ofNat 64 index).toNat = index
        rw [BitVec.toNat_ofNat]; exact Nat.mod_eq_of_lt (by omega)
      rw [h2, Nat.and_two_pow_sub_one_eq_mod, hpv, Nat.mul_add_mod_self_right,
          Nat.mod_eq_of_lt hi56, hi_val]
    unfold throughput.Cv.index
    simp only [core.num.nonzero.NonZero.get, him, bind_ok, hand_eq]
  have hlv32v : (mkU32 level).val = level := by
    change (BitVec.ofNat 32 level).toNat = level; rw [BitVec.toNat_ofNat]; exact Nat.mod_eq_of_lt (by omega)
  have hidx64v : (mkU64 index).val = index := by
    change (BitVec.ofNat 64 index).toNat = index; rw [BitVec.toNat_ofNat]; exact Nat.mod_eq_of_lt (by omega)
  have hbit : (mkU64 index &&& 1#u64).val = index % 2 := by rw [u64_and_1_val, hidx64v]
  unfold throughput.TreeHasher.last_parent_cv
  rcases hbad with hodd | hne_fc
  · have hne0_b : (mkU64 index &&& 1#u64) ≠ 0#u64 := fun h => by
      have := congrArg UScalar.val h; simp at this; omega
    simp only [hlevel, hindex, Std.lift, hne0_b, ↓reduceIte,
               panic_fmt_debug, panic_fmt_new_p, bind_ok]
  · by_cases hbit0 : (mkU64 index &&& 1#u64) = 0#u64
    · obtain ⟨ip1, hip1, hip1v⟩ := add_u64_both (mkU64 index) 1#u64 (by
        have : (1#u64).val = 1 := rfl; omega)
      obtain ⟨fc_r, hfc_r, hfc_rv⟩ := shl_u64_both ip1 (mkU32 level) (by omega)
      have hfc_val : fc_r.val = (index + 1) * 2 ^ level := by
        rw [hfc_rv, hlv32v, hip1v, hidx64v]
        have : (1#u64).val = 1 := rfl
        rw [this, Nat.mod_eq_of_lt (by omega)]
      have hne_u : right.first_chunk ≠ fc_r := fun h =>
        hne_fc (by have := congrArg UScalar.val h; omega)
      simp only [hlevel, hindex, Std.lift, hbit0, ↓reduceIte, hip1.1, hip1.2, hfc_r.1, hfc_r.2,
                 hne_u, panic_fmt_debug, panic_fmt_new_p, bind_ok]
    · simp only [hlevel, hindex, Std.lift, hbit0, ↓reduceIte,
                 panic_fmt_debug, panic_fmt_new_p, bind_ok]

end MerkleVerify
