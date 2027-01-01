"""Concrete, zero-axiom Lean 4 refutation witnesses for core_complete_controls.py.

Every planted Rust mutation in `core_complete_controls.CASES` must not only
break the positive proof suite with strict single-record JSON diagnostics,
it must ALSO admit a concrete Lean refutation witness (`CoreCompleteWitness.refutes`)
compiled under `lean -DwarningAsError=true` with strictly standard Lean axioms
(`propext`, `Classical.choice`, `Quot.sound`).

Because every witness evaluates the mutated extracted Rust function on concrete
inputs and proves an explicit divergence from the documented API specification,
semantically neutral Rust mutations (e.g., `self.len.wrapping_add(0)`) cannot
falsely satisfy any control.
"""

WITNESS_PREAMBLE = """import Api.Funs
open Aeneas Aeneas.Std Result Error core_api
set_option linter.unusedVariables false
set_option linter.concreteInstances false
set_option linter.style.haveILetI false
set_option maxHeartbeats 8000000
set_option maxRecDepth 16000

namespace CoreCompleteWitness

def zero32 : Array U8 32#usize := Array.repeat 32#usize 0#u8
def one32 : Array U8 32#usize := Array.repeat 32#usize 1#u8
def zero64 : Array U8 64#usize := Array.repeat 64#usize 0#u8
def zeroKey : Array U32 8#usize := Array.repeat 8#usize 0#u32
def dummyDomain (flags : U8 := 0#u8) : domain.Domain := { key := zeroKey, flags }
def dummyChunkState : hasher.ChunkState :=
  { buf := zero64, cv := zeroKey, chunk_counter := 0#u64, buf_len := 0#u8,
    blocks_compressed := 0#u8, flags := 0#u8, platform := .NEON }
def dummyCvStack : hasher.CvStack :=
  { cvs := Array.repeat 55#usize none, len := 0#usize, wide := 0#u64,
    widths := Array.repeat 8#usize 0#u8, ready := 0#u64,
    rows := Array.repeat 8#usize (Array.repeat 32#usize none) }
def dummyHasher : incremental.Hasher :=
  { core := { domain := dummyDomain 0#u8, chunk_state := dummyChunkState, cv_stack := dummyCvStack },
    stage := { len := 0#usize, buf := Array.repeat 16384#usize none } }
def dummyOutput (ctr : U64 := 0#u64) (flags : U8 := 0#u8) : hasher.Output :=
  { block := zero64, input_chaining_value := zeroKey, block_len := 0#u8,
    counter := ctr, flags := flags, platform := .NEON }
def dummyReader (ctr : U64 := 0#u64) (pb : U8 := 0#u8) (cv : Bool := false) : OutputReader :=
  { inner := dummyOutput ctr 0#u8, position_within_block := pb,
    cached_block := zero64, cache_valid := cv }
def dummyTreeHasher (flags : U8 := 0#u8) : throughput.TreeHasher :=
  { domain := dummyDomain flags, platform := .NEON }

theorem le_usize_max {n : Nat} (h : n ≤ 65535) : n ≤ Usize.max := by
  have hb := System.Platform.numBits_eq
  rcases hb with hb | hb <;>
    simp only [Usize.max, UScalarTy.numBits, Usize.numBits, hb] <;> omega

theorem le_uscalar_usize_max {n : Nat} (h : n ≤ 65535) : n ≤ UScalar.max .Usize := by
  have hb := System.Platform.numBits_eq
  rcases hb with hb | hb <;>
    simp only [UScalar.max, UScalarTy.numBits, hb] <;> omega

theorem lt_usize_pow {n : Nat} (h : n ≤ 65535) : n < 2 ^ UScalarTy.Usize.numBits := by
  have hb := System.Platform.numBits_eq
  rcases hb with hb | hb <;> simp only [UScalarTy.numBits, hb] <;> omega

def mkSlice {T : Type _} (xs : List T) (h : xs.length ≤ 65535 := by decide) : Slice T :=
  Slice.from xs (le_usize_max h)

theorem ok_ne_ok {α : Type _} {a b : α} (h : a ≠ b) : (ok a : Result α) ≠ ok b :=
  fun e => h (by simpa using e)

theorem ok_ne_fail {α : Type _} {a : α} {e : Error} : (ok a : Result α) ≠ fail e :=
  fun h => by simp at h

theorem bind_fail_of {α β : Type _} {x : Result α} {e : Error} {f : α → Result β} (h : x = fail e) :
    (x >>= f) = fail e := by
  rw [h]; simp

theorem if_true_eq {α : Type _} {p : Prop} [Decidable p] {a b c : α} (hp : p) (h : a = b) :
    (if p then a else c) = b := by
  split
  · exact h
  · rename_i hn; exact absurd hp hn

theorem usize_add_eq (a b c : Usize) (ha : a.val + b.val ≤ 65535) (hc : a.val + b.val = c.val) :
    a + b = ok c := by
  change UScalar.add a b = ok c
  have hlt : a.val + b.val < 2 ^ System.Platform.numBits := by simpa [UScalarTy.numBits] using lt_usize_pow ha
  have hcb : UScalar.check_bounds .Usize (a.val + b.val) = true := by simp [UScalar.check_bounds, hlt]
  unfold UScalar.add UScalar.tryMk UScalar.tryMkOpt ofOption
  simp only [hcb, ↓reduceDIte]
  congr 1; apply UScalar.eq_of_val_eq; simpa using hc

theorem usize_wadd_eq (a b c : Usize) (ha : a.val + b.val ≤ 65535) (hc : a.val + b.val = c.val) :
    Usize.wrapping_add a b = c := by
  apply UScalar.eq_of_val_eq
  rw [Usize.wrapping_add, UScalar.wrapping_add_val_eq, UScalar.size, Nat.mod_eq_of_lt (lt_usize_pow ha), hc]

theorem usize_sub_eq (a b c : Usize) (hge : b.val ≤ a.val) (hc : a.val - b.val = c.val) :
    a - b = ok c := by
  change UScalar.sub a b = ok c
  unfold UScalar.sub
  simp only [show ¬ (a.val < b.val) by omega, ↓reduceIte]
  congr 1; apply UScalar.eq_of_val_eq
  change (BitVec.ofNat UScalarTy.Usize.numBits (a.val - b.val)).toNat = c.val
  rw [BitVec.toNat_ofNat, Nat.mod_eq_of_lt (by have := a.hBounds; omega), hc]

theorem usize_wsub_eq (a b c : Usize) (hge : b.val ≤ a.val) (hc : a.val - b.val = c.val) :
    Usize.wrapping_sub a b = c := by
  apply UScalar.eq_of_val_eq
  have hbv : (a.bv - b.bv).toNat = a.val - b.val := by
    rw [BitVec.toNat_sub_of_le (by exact hge)]; rfl
  change (a.bv - b.bv).toNat = c.val
  rw [hbv, hc]

theorem usize_mul_eq (a b c : Usize) (ha : a.val * b.val ≤ 65535) (hc : a.val * b.val = c.val) :
    a * b = ok c := by
  change UScalar.mul a b = ok c
  have hlt : a.val * b.val < 2 ^ System.Platform.numBits := by simpa [UScalarTy.numBits] using lt_usize_pow ha
  have hcb : UScalar.check_bounds .Usize (a.val * b.val) = true := by simp [UScalar.check_bounds, hlt]
  unfold UScalar.mul UScalar.tryMk UScalar.tryMkOpt ofOption
  simp only [hcb, ↓reduceDIte]
  congr 1; apply UScalar.eq_of_val_eq; simpa using hc

theorem usize_wmul_eq (a b c : Usize) (ha : a.val * b.val ≤ 65535) (hc : a.val * b.val = c.val) :
    Usize.wrapping_mul a b = c := by
  apply UScalar.eq_of_val_eq
  rw [Usize.wrapping_mul, UScalar.wrapping_mul_val_eq, UScalar.size, Nat.mod_eq_of_lt (lt_usize_pow ha), hc]

theorem usize_div_eq (a b c : Usize) (hb : b.val ≠ 0) (hc : a.val / b.val = c.val) :
    a / b = ok c := by
  change UScalar.div a b = ok c
  unfold UScalar.div
  split
  · congr 1; apply UScalar.eq_of_val_eq
    change (a.bv / b.bv).toNat = c.val; rw [BitVec.toNat_udiv]; exact hc
  · next h0 =>
    exfalso; apply hb
    simp only [bne_iff_ne, ne_eq, Decidable.not_not] at h0
    change b.bv.toNat = 0; simp [h0]

theorem usize_rem_eq (a b c : Usize) (hb : b.val ≠ 0) (hc : a.val % b.val = c.val) :
    a % b = ok c := by
  change UScalar.rem a b = ok c
  unfold UScalar.rem
  split
  · congr 1; apply UScalar.eq_of_val_eq
    change (a.bv % b.bv).toNat = c.val; rw [BitVec.toNat_umod]; exact hc
  · next h0 =>
    exfalso; apply hb
    simp only [bne_iff_ne, ne_eq, Decidable.not_not] at h0; exact h0

theorem usize_div_ceil_eq (a b c : Usize) (hb : b.val ≠ 0) (hc : a.val ⌈/⌉ b.val = c.val) :
    core.num.Usize.div_ceil a b = ok c := by
  unfold core.num.Usize.div_ceil UScalar.div_ceil
  simp only [hb, ↓reduceDIte]
  congr 1; apply UScalar.eq_of_val_eq
  rw [UScalar.ofNatCore_val_eq]; exact hc

theorem u64_cast_usize_eq (x : Usize) (y : U64) (hxy : x.val = y.val) :
    UScalar.cast .U64 x = y := by
  apply UScalar.eq_of_val_eq
  simp [UScalar.cast_val_eq, hxy]

theorem split_first_nil {T : Type _} (s : Slice T) (h : s.val = []) :
    core.slice.Slice.split_first s = ok none := by
  unfold core.slice.Slice.split_first
  split
  · rfl
  · rename_i _ _ hc; rw [h] at hc; cases hc

theorem split_first_cons {T : Type _} (s : Slice T) (x : T) (xs : List T) (h : s.val = x :: xs) :
    core.slice.Slice.split_first s =
      ok (some (x, Slice.from xs (by have hp := s.property; rw [h] at hp; simp at hp; omega))) := by
  unfold core.slice.Slice.split_first
  split
  · rename_i hnil; rw [h] at hnil; cases hnil
  · rename_i y ys hcons; rw [h] at hcons; injection hcons with hx hxs; subst hx hxs; rfl

theorem first_mut_nil {T : Type _} (s : Slice T) (h : s.val = []) :
    core.slice.Slice.first_mut s = ok (none, fun _ => s) := by
  unfold core.slice.Slice.first_mut
  split
  · rfl
  · rename_i _ _ hc; rw [h] at hc; cases hc

theorem first_mut_cons {T : Type _} (s : Slice T) (x : T) (xs : List T) (h : s.val = x :: xs) :
    core.slice.Slice.first_mut s =
      ok (some x, fun o => match o with
        | some x' => Slice.from (x' :: xs) (by have hp := s.property; rw [h] at hp; simpa using hp)
        | none => s) := by
  unfold core.slice.Slice.first_mut
  split
  · rename_i hnil; rw [h] at hnil; cases hnil
  · rename_i y ys hcons; rw [h] at hcons; injection hcons with hx hxs; subst hx hxs; rfl

theorem checked_next_multiple_64 (x : Usize) (hx : x.val = 1 ∨ x.val = 64) :
    core.num.Usize.checked_next_multiple_of x 64#usize = ok (some 64#usize) := by
  unfold core.num.Usize.checked_next_multiple_of
  have h64le : (64 : Nat) ≤ UScalar.max .Usize := le_uscalar_usize_max (by decide)
  have hcond : (if x.val % (64#usize : Usize).val = 0 then x.val
      else x.val + ((64#usize : Usize).val - x.val % (64#usize : Usize).val)) = 64 := by
    rcases hx with h | h <;> simp [h]
  simp only [show ¬ ((64#usize : Usize).val = 0) by decide, ↓reduceIte, hcond, h64le, ↓reduceDIte]

@[instance_reducible]
def mkHost
    (bytes_align_offset : Slice U8 → Result Usize := fun _ => ok 0#usize)
    (detect : Result platform.Platform := ok .NEON)
    (sme2_take : platform.Platform → Bool → Result platform.Sme2Turn := fun p _ => ok { platform := p, held := false })
    (sme2_platform : platform.Sme2Turn → Result platform.Platform := fun t => ok t.platform)
    (domain_from_mode : Mode → Result domain.Domain := fun _ => ok (dummyDomain 1#u8))
    (xof_many : platform.Platform → Array U32 8#usize → Array U8 64#usize → U8 → U64 → U8 → Slice U8 → Result (Slice U8) :=
      fun _ _ _ _ _ _ s => ok (Slice.from (List.replicate s.val.length 0#u8) (by simp [s.property])))
    (hash_serial_on : Slice U8 → Array U32 8#usize → U8 → platform.Platform → Result Hash :=
      fun _ _ _ _ => ok zero32)
    (tree_turn_if : throughput.TreeHasher → Bool → Result platform.Sme2Turn :=
      fun th _ => ok { platform := th.platform, held := false })
    (tree_hash : throughput.TreeHasher → Slice U8 → Result Hash := fun _ _ => ok zero32)
    (hasher_update : incremental.Hasher → Slice U8 → Result (incremental.Hasher × (incremental.Hasher → incremental.Hasher)) :=
      fun h _ => ok (h, fun x => x))
    (hasher_finalize : incremental.Hasher → Result Hash := fun _ => ok zero32)
    (hasher_reset : incremental.Hasher → Result incremental.Hasher := fun h => ok h)
    (each_hash_each_on :
      {I T1 : Type} → each.Item I → core_api.core.ops.function.Fn T1 I Hash →
      Array U32 8#usize → U8 → Slice I → Slice (Array U8 32#usize) →
      platform.Platform → T1 → Result (Slice (Array U8 32#usize)) :=
      fun _ _ _ _ _ out _ _ => ok (Slice.from (List.replicate out.val.length zero32) (by simp [out.property])))
    (each_update_turn_checked : Slice incremental.Hasher → Slice (Usize × Slice U8) → Result (Slice incremental.Hasher) :=
      fun hs _ => ok hs)
    (each_finalize_each_one_window :
      {H : Type} → core.borrow.BorrowMut H incremental.Hasher →
      Slice H → Slice (Array U8 32#usize) → Result (Slice H × Slice (Array U8 32#usize)) :=
      fun _ hs out => ok (hs, Slice.from (List.replicate out.val.length zero32) (by simp [out.property])))
    : CoreHost where
  bytes_align_offset := bytes_align_offset
  detect := detect
  sme2_take := sme2_take
  sme2_platform := sme2_platform
  sme2_drop := fun t => ok t
  domain_from_mode := domain_from_mode
  root_output_block := fun _ => ok zero64
  xof_many := xof_many
  hash_serial_on := hash_serial_on
  hash_serial_blocks_on := fun _ _ _ _ => ok zero32
  many_hash_many_block_run_checked := fun _ _ _ out _ =>
    ok (Slice.from (List.replicate out.val.length zero32) (by simp [out.property]))
  many_hash_many_multi_checked := fun _ _ _ _ _ out _ =>
    ok (Slice.from (List.replicate out.val.length zero32) (by simp [out.property]))
  many_sme2_sized := fun _ _ _ => ok false
  tree_turn_if := tree_turn_if
  tree_hash := tree_hash
  tree_hasher := fun _ => ok dummyHasher
  tree_hash_blocks := fun _ _ => ok zero32
  tree_bare_parent_cvs_on := fun _ _ _ p =>
    ok (Slice.from (List.replicate p.val.length zero32) (by simp [p.property]))
  hasher_update := hasher_update
  hasher_finalize := hasher_finalize
  hasher_take_root_hash := fun h => ok (zero32, h)
  hasher_reset := hasher_reset
  each_hash_each_on := each_hash_each_on
  each_update_turn_checked := each_update_turn_checked
  each_finalize_each_one_window := each_finalize_each_one_window

def idBorrowMut : core.borrow.BorrowMut incremental.Hasher incremental.Hasher :=
  { BorrowInst := { borrow := fun h => ok h }, borrow_mut := fun h => ok (h, fun x => x) }

def u64_one : Usize := 1#usize
"""

WITNESSES: dict[str, str] = {
    'hasher_new_nonzero_counter': """
theorem refutes :
    letI : CoreHost := mkHost
    ∃ h : incremental.Hasher,
      incremental.Hasher.new .Plain = ok h ∧
      h.core.chunk_state.chunk_counter ≠ 0#u64 := by
  letI : CoreHost := mkHost
  apply Exists.intro _
  constructor
  · unfold incremental.Hasher.new domain.Domain.from_mode platform.Platform.detect
      domain.Domain.impl.key domain.Domain.impl.flags
      hasher.ChunkState.new hasher.CvStack.new incremental.stage.Stage.new
      core.mem.maybe_uninit.MaybeUninit.uninit
    change (do
      let domain ← ok (dummyDomain 1#u8)
      let platform ← ok platform.Platform.NEON
      _) = ok _
    simp only [bind_ok]
    rfl
  · decide
""",
    'output_reader_position_wrong_stride': """
theorem refutes :
    OutputReader.position (dummyReader 1#u64 0#u8 false) ≠ ok 64#u64 := by
  have h : OutputReader.position (dummyReader 1#u64 0#u8 false) = ok 65#u64 := by
    unfold OutputReader.position dummyReader dummyOutput BLOCK_LEN
    have hc : UScalar.cast .U64 64#usize = 64#u64 := u64_cast_usize_eq 64#usize 64#u64 rfl
    have hc0 : UScalar.cast .U64 0#u8 = 0#u64 := by apply UScalar.eq_of_val_eq; simp [UScalar.cast_val_eq]
    have ha : (64#u64 : U64) + 1#u64 = ok 65#u64 := by
      change UScalar.add _ _ = _; unfold UScalar.add UScalar.tryMk UScalar.tryMkOpt; rfl
    have hm : (1#u64 : U64) * 65#u64 = ok 65#u64 := by
      change UScalar.mul _ _ = _; unfold UScalar.mul UScalar.tryMk UScalar.tryMkOpt; rfl
    have hb : (65#u64 : U64) + 0#u64 = ok 65#u64 := by
      change UScalar.add _ _ = _; unfold UScalar.add UScalar.tryMk UScalar.tryMkOpt; rfl
    simp only [Std.lift, hc, hc0, ha, hm, hb, bind_ok]
  rw [h]
  exact ok_ne_ok (by decide)
""",
    'output_reader_set_position_keep_cache': """
theorem refutes :
    ∃ r' : OutputReader,
      OutputReader.set_position (dummyReader 0#u64 0#u8 false) 0#u64 = ok r' ∧
      r'.cache_valid = true := by
  have hc : UScalar.cast .U64 64#usize = 64#u64 := u64_cast_usize_eq 64#usize 64#u64 rfl
  have hrem : (0#u64 : U64) % 64#u64 = ok 0#u64 := by change UScalar.rem _ _ = _; unfold UScalar.rem; rfl
  have hdiv : (0#u64 : U64) / 64#u64 = ok 0#u64 := by change UScalar.div _ _ = _; unfold UScalar.div; rfl
  have hle8 : (0#u64 : U64).val ≤ UScalar.max .U8 := by decide
  apply Exists.intro _
  constructor
  · unfold OutputReader.set_position dummyReader dummyOutput BLOCK_LEN
      U8.Insts.CoreConvertTryFromU64TryFromIntError.try_from core.num.tryFromUScalar
      core.result.Result.expect
    simp only [Std.lift, hc, hrem, hdiv, hle8, ↓reduceIte, bind_ok]
    rfl
  · rfl
""",
    'output_reader_fill_drop_423_guard': """
private theorem hfob_423 :
    letI : CoreHost := mkHost
    ∃ b' r', OutputReader.fill_one_block (dummyReader 288230376151711743#u64 63#u8 false)
      (mkSlice [0#u8] (by decide)) = ok (mkSlice [] (by decide), b', r') := by
  letI : CoreHost := mkHost
  have huc63 : UScalar.cast .Usize 63#u8 = 63#usize := by
    apply UScalar.eq_of_val_eq
    rw [UScalar.cast_val_eq]; exact Nat.mod_eq_of_lt (lt_usize_pow (by decide))
  have hlen1 : (Slice.from [0#u8] (le_usize_max (by decide))).len = 1#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len]
  have hrob : CoreHost.root_output_block ({ block := zero64, input_chaining_value := zeroKey, block_len := 0#u8, counter := 288230376151711743#u64, flags := 0#u8, platform := .NEON } : hasher.Output) = ok zero64 := rfl
  have hmin1 : core.cmp.impls.OrdUsize.min 1#usize 1#usize = 1#usize := by unfold core.cmp.impls.OrdUsize.min; decide
  have hadd63 : (63#u8 : U8) + 1#u8 = ok 64#u8 := by
    change UScalar.add _ _ = _; unfold UScalar.add UScalar.tryMk UScalar.tryMkOpt; rfl
  have haddc : (288230376151711743#u64 : U64) + 1#u64 = ok 288230376151711744#u64 := by
    change UScalar.add _ _ = _; unfold UScalar.add UScalar.tryMk UScalar.tryMkOpt; rfl
  have hlt8 : (1#usize : Usize).val ≤ UScalar.max .U8 := by rw [UScalar.max]; decide
  have hcast8 : UScalar.cast .U8 1#usize = 1#u8 := by apply UScalar.eq_of_val_eq; simp [UScalar.cast_val_eq]
  have hdrop63 : ((Slice.from zero64.val (le_usize_max (by simp [zero64]))).drop 63#usize).len = 1#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.drop, Slice.len, zero64]
  have hdrop_len : (Slice.from zero64.val (le_usize_max (by simp [zero64]))).length = 64 := by simp [zero64]
  have h63le : (63#usize : Usize).val ≤ (Slice.from zero64.val (le_usize_max (by simp [zero64]))).length := by
    rw [hdrop_len]; decide
  have huc64 : core.convert.num.FromUsizeU8.from 64#u8 = 64#usize := by
    unfold core.convert.num.FromUsizeU8.from; apply UScalar.eq_of_val_eq
    change (BitVec.setWidth UScalarTy.Usize.numBits (64#u8 : U8).bv).toNat = (64#usize : Usize).val
    rw [BitVec.toNat_setWidth]; exact Nat.mod_eq_of_lt (lt_usize_pow (by decide))
  have hsp : ∃ spb, core.slice.Slice.split_at_mut (Slice.from [0#u8] (le_usize_max (by decide))) 1#usize =
      ok ((Slice.from [0#u8] (le_usize_max (by decide)), Slice.from [] (le_usize_max (by decide))), spb) := by
    unfold core.slice.Slice.split_at_mut
    simp only [show (1#usize : Usize).val ≤ (Slice.from [0#u8] (le_usize_max (by decide))).length by simp, ↓reduceDIte]
    apply Exists.intro _
    exact congrArg ok (Prod.ext (Prod.ext (Slice.ext _ _ (by simp)) (Slice.ext _ _ (by simp))) rfl)
  obtain ⟨spb, hsp_eq⟩ := hsp
  have hidx_drop : core.slice.index.SliceIndexRangeToUsizeSlice.index { «end» := 1#usize }
      ((Slice.from zero64.val (le_usize_max (by simp [zero64]))).drop 63#usize) =
      ok (Slice.from [0#u8] (le_usize_max (by decide))) := by
    unfold core.slice.index.SliceIndexRangeToUsizeSlice.index
    simp only [show (1#usize : Usize).val ≤ ((Slice.from zero64.val (le_usize_max (by simp [zero64]))).drop 63#usize).length by
      simp [Slice.drop, zero64], ↓reduceIte]
    exact congrArg ok (Slice.ext _ _ (by simp [Slice.drop, List.slice, zero64]))
  have hcp_eq : core.slice.Slice.copy_from_slice core.marker.CopyU8
      (Slice.from [0#u8] (le_usize_max (by decide))) (Slice.from [0#u8] (le_usize_max (by decide))) =
      ok (Slice.from [0#u8] (le_usize_max (by decide))) := by
    unfold core.slice.Slice.copy_from_slice; simp
  have htry : U8.Insts.CoreConvertTryFromUsizeTryFromIntError.try_from 1#usize = ok (.Ok 1#u8) := by
    unfold U8.Insts.CoreConvertTryFromUsizeTryFromIntError.try_from core.num.tryFromUScalar
    simp only [hlt8, hcast8, ↓reduceIte]
  have hbody : (do
      let i ← lift (UScalar.cast .Usize 63#u8)
      let output_bytes ← core.array.Array.index
        (core.ops.index.IndexSlice (core.slice.index.SliceIndexRangeFromUsizeSlice U8)) zero64 { start := i }
      let i1 := (Slice.from [0#u8] (le_usize_max (by decide))).len
      let i2 := output_bytes.len
      let take ← core.cmp.min core.cmp.OrdUsize i1 i2
      let ((head, tail), split_at_mut_back) ← core.slice.Slice.split_at_mut (Slice.from [0#u8] (le_usize_max (by decide))) take
      let s ← core.slice.index.Slice.index (core.slice.index.SliceIndexRangeToUsizeSlice U8) output_bytes { «end» := take }
      let head1 ← core.slice.Slice.copy_from_slice core.marker.CopyU8 head s
      let r ← U8.Insts.CoreConvertTryFromUsizeTryFromIntError.try_from take
      let i3 ← core.result.Result.expect core.num.error.TryFromIntError.Insts.CoreFmtDebug r (toStr "take <= BLOCK_LEN")
      let i4 ← 63#u8 + i3
      let i5 ← lift (core.convert.num.FromUsizeU8.from i4)
      if i5 = BLOCK_LEN then
        let i6 ← 288230376151711743#u64 + 1#u64
        let back'a := fun s1 => split_at_mut_back (head1, s1)
        ok (tail, back'a,
          ({ inner := { block := zero64, input_chaining_value := zeroKey, block_len := 0#u8,
                        counter := i6, flags := 0#u8, platform := .NEON },
             position_within_block := 0#u8, cached_block := zero64, cache_valid := false } : OutputReader))
      else
        let back'a := fun s1 => split_at_mut_back (head1, s1)
        ok (tail, back'a,
          ({ inner := { block := zero64, input_chaining_value := zeroKey, block_len := 0#u8,
                        counter := 288230376151711743#u64, flags := 0#u8, platform := .NEON },
             position_within_block := i4, cached_block := zero64, cache_valid := true } : OutputReader))) =
      ok (Slice.from [] (le_usize_max (by decide)),
          fun s1 => spb (Slice.from [0#u8] (le_usize_max (by decide)), s1),
          ({ inner := { block := zero64, input_chaining_value := zeroKey, block_len := 0#u8,
                        counter := 288230376151711744#u64, flags := 0#u8, platform := .NEON },
             position_within_block := 0#u8, cached_block := zero64, cache_valid := false } : OutputReader)) := by
    unfold BLOCK_LEN core.result.Result.expect core.cmp.min core.cmp.OrdUsize
      core.array.Array.index core.ops.index.IndexSlice core.slice.index.Slice.index
      core.slice.index.SliceIndexRangeFromUsizeSlice core.slice.index.SliceIndexRangeFromUsizeSlice.index
    simp only [Std.lift, huc63, hlen1, h63le, hdrop63, hmin1, hsp_eq, htry, hadd63, huc64, haddc,
               Array.to_slice, bind_ok, ↓reduceIte]
    exact (congrArg (fun x => Bind.bind x _) hidx_drop).trans <| (bind_ok _ _).trans <|
      (congrArg (fun x => Bind.bind x _) hcp_eq).trans (bind_ok _ _)
  refine ⟨fun s1 => spb (Slice.from [0#u8] (le_usize_max (by decide)), s1),
    { inner := { block := zero64, input_chaining_value := zeroKey, block_len := 0#u8,
                 counter := 288230376151711744#u64, flags := 0#u8, platform := .NEON },
      position_within_block := 0#u8, cached_block := zero64, cache_valid := false }, ?_⟩
  unfold OutputReader.fill_one_block hasher.Output.root_output_block dummyReader dummyOutput mkSlice
  simp only [Bool.false_eq_true, ↓reduceIte, bind_ok, hrob]
  exact hbody

theorem refutes :
    letI : CoreHost := mkHost
    let r : OutputReader := dummyReader 288230376151711743#u64 63#u8 false
    let buf : Slice U8 := mkSlice [0#u8] (by decide)
    OutputReader.fill r buf ≠ fail .assertionFailure := by
  letI : CoreHost := mkHost
  dsimp only
  have hc64 : UScalar.cast .U64 64#usize = 64#u64 := u64_cast_usize_eq 64#usize 64#u64 rfl
  have hc63 : UScalar.cast .U64 63#u8 = 63#u64 := by apply UScalar.eq_of_val_eq; simp [UScalar.cast_val_eq]
  have hc1 : UScalar.cast .U64 1#usize = 1#u64 := u64_cast_usize_eq 1#usize 1#u64 rfl
  have hmul : (288230376151711743#u64 : U64) * 64#u64 = ok 18446744073709551552#u64 := by
    change UScalar.mul _ _ = _; unfold UScalar.mul UScalar.tryMk UScalar.tryMkOpt; rfl
  have hadd : (18446744073709551552#u64 : U64) + 63#u64 = ok 18446744073709551615#u64 := by
    change UScalar.add _ _ = _; unfold UScalar.add UScalar.tryMk UScalar.tryMkOpt; rfl
  have hsub : core.num.U64.MAX - 18446744073709551615#u64 = ok 0#u64 := by
    change UScalar.sub _ _ = _; unfold core.num.U64.MAX UScalar.sub; rfl
  have hlen1 : (Slice.from [0#u8] (le_usize_max (by decide))).len = 1#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len]
  have hne0 : (Slice.from [0#u8] (le_usize_max (by decide))).length ≠ 0 := by simp
  obtain ⟨b', r', hfob_eq⟩ := hfob_423
  have h1 : ∃ out, OutputReader.fill (dummyReader 288230376151711743#u64 63#u8 false) (mkSlice [0#u8] (by decide)) = ok out := by
    apply Exists.intro _
    unfold OutputReader.fill OutputReader.remaining OutputReader.position
      core.slice.Slice.is_empty dummyReader dummyOutput BLOCK_LEN mkSlice
    simp only [Std.lift, hc64, hc63, hc1, hmul, hadd, hsub, hlen1, hne0, massert, decide_false, Bool.false_eq_true,
               show (false || decide ((288230376151711743#u64 : U64) > 0#u64)) = true by decide,
               show ¬ ((1#u64 : U64) ≤ 0#u64) by decide,
               show (63#u8 != 0#u8) = true by decide,
               bind_ok, ↓reduceIte]
    change (do
      let (buf1, fill_one_block_back, self2) ← OutputReader.fill_one_block (dummyReader 288230376151711743#u64 63#u8 false) (mkSlice [0#u8] (by decide))
      _) = ok _
    rw [hfob_eq, bind_ok]
    simp only [mkSlice]
    rfl
  obtain ⟨out, hout⟩ := h1
  rw [hout]
  exact ok_ne_fail
""",
    'output_reader_fill_drop_root_flag': """
theorem refutes :
    letI : CoreHost := mkHost (xof_many := fun _ _ _ _ _ flg s =>
      if flg = 8#u8 then ok (Slice.from (List.replicate s.val.length 0#u8) (by simp [s.property]))
      else fail .panic)
    let r : OutputReader := dummyReader 0#u64 0#u8 false
    let buf : Slice U8 := mkSlice (List.replicate 64 0#u8) (by decide)
    OutputReader.fill r buf = fail .panic := by
  letI : CoreHost := mkHost (xof_many := fun _ _ _ _ _ flg s =>
    if flg = 8#u8 then ok (Slice.from (List.replicate s.val.length 0#u8) (by simp [s.property]))
    else fail .panic)
  dsimp only
  unfold OutputReader.fill OutputReader.remaining OutputReader.position
    core.slice.Slice.is_empty core.slice.Slice.split_at_mut platform.Platform.xof_many
    dummyReader dummyOutput BLOCK_LEN mkSlice
  have hc64 : UScalar.cast .U64 64#usize = 64#u64 := u64_cast_usize_eq 64#usize 64#u64 rfl
  have hlen64 : (Slice.from (List.replicate 64 0#u8) (le_usize_max (by decide))).len = 64#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len]
  have hne0 : (Slice.from (List.replicate 64 0#u8) (le_usize_max (by decide))).length ≠ 0 := by simp
  have hdiv64 : (64#usize : Usize) / 64#usize = ok 1#usize := usize_div_eq 64#usize 64#usize 1#usize (by decide) rfl
  have hwmul : Usize.wrapping_mul 1#usize 64#usize = 64#usize := usize_wmul_eq 1#usize 64#usize 64#usize (by decide) rfl
  have h64le : (64#usize : Usize).val ≤ (Slice.from (List.replicate 64 0#u8) (le_usize_max (by decide))).val.length := by simp
  have hxof : ∀ s, CoreHost.xof_many .NEON zeroKey zero64 0#u8 0#u64 ((0#u8 ||| 8#u8) &&& 0#u8) s = fail .panic := fun _ => by
    change (if ((0#u8 ||| 8#u8) &&& 0#u8) = 8#u8 then _ else fail .panic) = fail .panic
    simp
  have hle_max : (64#u64 : U64) ≤ core.num.U64.MAX := by unfold core.num.U64.MAX; decide
  have hrem_max : U64.wrapping_sub core.num.U64.MAX 0#u64 = core.num.U64.MAX := by
    apply UScalar.eq_of_val_eq; unfold core.num.U64.MAX; decide
  have hroot : ROOT = ok 8#u8 := by unfold ROOT; rfl
  simp only [Std.lift, hc64, hlen64, hne0, hdiv64, hwmul, h64le, hle_max, hrem_max, hroot,
             massert, decide_false, Bool.false_eq_true,
             show (0#u8 != 0#u8) = false by decide,
             show U64.wrapping_mul 0#u64 64#u64 = 0#u64 by rfl,
             show U64.wrapping_add 0#u64 (UScalar.cast .U64 0#u8) = 0#u64 by apply UScalar.eq_of_val_eq; rfl,
             bind_ok, ↓reduceIte, ↓reduceDIte]
  exact bind_fail_of (hxof _)
""",
    'block_bytes_wrong_len': """
theorem refutes :
    let bs : Slice block.Block := mkSlice [block.Block.ZERO] (by decide)
    ∃ s : Slice U8, block.Block.bytes bs = ok s ∧ s.val.length ≠ 64 := by
  dsimp only
  apply Exists.intro (mkSlice [] (by decide))
  refine ⟨?_, by decide⟩
  unfold block.Block.bytes block.Block.blocks_as_bytes_raw flattenBlocks
    core.slice.index.Slice.index core.slice.index.SliceIndexRangeToUsizeSlice
    core.slice.index.SliceIndexRangeToUsizeSlice.index mkSlice
  simp [List.slice]
""",
    'block_bytes_mut_wrong_len': """
theorem refutes :
    let bs : Slice block.Block := mkSlice [block.Block.ZERO] (by decide)
    ∃ s back, block.Block.bytes_mut bs = ok (s, back) ∧ s.val.length ≠ 64 := by
  dsimp only
  apply Exists.intro (mkSlice [] (by decide))
  apply Exists.intro _
  constructor
  · unfold block.Block.bytes_mut block.Block.blocks_as_bytes_mut_raw
      core.slice.index.Slice.index_mut core.slice.index.SliceIndexRangeToUsizeSlice
      core.slice.index.SliceIndexRangeToUsizeSlice.index_mut mkSlice
    simp [flattenBlocks, List.slice]
    rfl
  · decide
""",
    'block_from_bytes_skip_align': """
theorem refutes :
    letI : CoreHost := mkHost (bytes_align_offset := fun _ => ok 1#usize)
    let s : Slice U8 := mkSlice (List.replicate 64 0#u8) (by decide)
    block.Block.from_bytes s ≠ ok none := by
  letI : CoreHost := mkHost (bytes_align_offset := fun _ => ok 1#usize)
  dsimp only
  have hlen64 : (Slice.from (List.replicate 64 0#u8) (le_usize_max (by decide))).len = 64#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len]
  have hne0 : (Slice.from (List.replicate 64 0#u8) (le_usize_max (by decide))).length ≠ 0 := by simp
  have hrem0 : (64#usize : Usize) % 64#usize = ok 0#usize := usize_rem_eq 64#usize 64#usize 0#usize (by decide) rfl
  have hle1 : (1 : Nat) ≤ Usize.max := le_usize_max (by decide)
  have h1 : ∃ bs, block.Block.from_bytes (mkSlice (List.replicate 64 0#u8) (by decide)) = ok (some bs) := by
    apply Exists.intro _
    unfold block.Block.from_bytes core.slice.Slice.is_empty
      block.Block.bytes_as_blocks_raw unflattenBlocks unflattenBlocksAux BLOCK_LEN mkSlice
    simp only [hlen64, hne0, hrem0, hle1, decide_false, Bool.false_eq_true, Slice.from_val, List.length_replicate,
               show (0#usize != 0#usize) = false by decide,
               show (64 : Nat) % 64 = 0 by decide, show (64 : Nat) / 64 = 1 by decide,
               show (64 : Nat) ≤ 64 by decide, List.drop_replicate, Nat.sub_self, List.replicate_zero,
               unflattenBlocksAux, List.length_cons, List.length_nil, bind_ok, ↓reduceIte, ↓reduceDIte]
    rfl
  obtain ⟨bs, hbs⟩ := h1
  rw [hbs]
  exact ok_ne_ok (by intro h; cases h)
""",
    'blocks_from_bytes_zero_padded_skip_empty': """
theorem refutes :
    letI : CoreHost := mkHost
    block.Blocks.from_bytes_zero_padded (mkSlice [] (by decide)) 0#usize = ok none := by
  letI : CoreHost := mkHost
  unfold block.Blocks.from_bytes_zero_padded
  rfl
""",
    'blocks_copy_from_slice_return_empty_oversized': """
theorem refutes :
    let bs : Slice block.Block := mkSlice [] (by decide)
    let src : Slice U8 := mkSlice [0#u8] (by decide)
    block.Blocks.copy_from_slice bs src =
      ok ({ ptr := .mkDangling, len := 0#usize, _borrow := () }, bs) := by
  dsimp only
  unfold block.Blocks.copy_from_slice
  have hsat : core.num.Usize.saturating_mul (mkSlice ([] : List block.Block) (by decide)).len BLOCK_LEN = ok 0#usize := by
    unfold core.num.Usize.saturating_mul BLOCK_LEN; rfl
  have hfp : block.Blocks.from_parts (Array.to_slice (Std.Array.empty block.Block)) 0#usize =
      ok { ptr := .mkDangling, len := 0#usize, _borrow := () } := by
    unfold block.Blocks.from_parts BLOCK_LEN
    have hdc : core.num.Usize.div_ceil 0#usize 64#usize = ok 0#usize := by
      unfold core.num.Usize.div_ceil; rfl
    simp [hdc, massert, Slice.len, core.ptr.non_null.NonNull.dangling, Std.Array.empty, Array.to_slice]
  dsimp only
  rw [hsat]
  simp [hfp, Slice.len, mkSlice, Std.lift]
""",
    'blocks_blocks_floor_div': """
theorem refutes :
    let bs : Slice block.Block := mkSlice [block.Block.ZERO] (by decide)
    let b : block.Blocks := { ptr := .mkBlocks bs, len := 1#usize, _borrow := () }
    ∃ out : Slice block.Block, block.Blocks.blocks b = ok out ∧ out.val.length ≠ 1 := by
  dsimp only
  apply Exists.intro _
  constructor
  · unfold block.Blocks.blocks BLOCK_LEN
    have hdiv : (1#usize : Usize) / 64#usize = ok 0#usize := usize_div_eq 1#usize 64#usize 0#usize (by decide) rfl
    simp only [hdiv, bind_ok, ↓reduceIte]
    rfl
  · simp [Std.Array.empty, Array.to_slice]
""",
    'blocks_len_plus_one': """
theorem refutes :
    let b : block.Blocks := { ptr := .mkDangling, len := 0#usize, _borrow := () }
    block.Blocks.impl.len b ≠ ok b.len := by
  dsimp only
  unfold block.Blocks.impl.len
  apply ok_ne_ok
  have hw : core.num.Usize.wrapping_add 0#usize 1#usize = 1#usize :=
    usize_wadd_eq 0#usize 1#usize 1#usize (by decide) rfl
  rw [hw]; decide
""",
    'blocks_is_empty_invert': """
theorem refutes :
    let b : block.Blocks := { ptr := .mkDangling, len := 0#usize, _borrow := () }
    block.Blocks.is_empty b = ok false := by
  unfold block.Blocks.is_empty
  rfl
""",
    'blocks_as_bytes_full_blocks': """
theorem refutes :
    let bs : Slice block.Block := mkSlice [block.Block.ZERO] (by decide)
    let b : block.Blocks := { ptr := .mkBlocks bs, len := 1#usize, _borrow := () }
    ∃ out : Slice U8, block.Blocks.as_bytes b = ok out ∧ out.val.length ≠ 1 := by
  let bs : Slice block.Block := mkSlice [block.Block.ZERO] (by decide)
  let b : block.Blocks := { ptr := .mkBlocks bs, len := 1#usize, _borrow := () }
  have hlen : (flattenBlocks bs.val).length = 64 := by simp [bs, mkSlice, flattenBlocks]
  have hle : (flattenBlocks bs.val).length ≤ Usize.max := le_usize_max (by rw [hlen]; decide)
  refine ⟨Slice.from (flattenBlocks bs.val) hle, ?_, by simp [Slice.from_val, hlen]⟩
  unfold block.Blocks.as_bytes block.Blocks.blocks block.Blocks.nonnull_as_blocks_raw
    block.Block.bytes block.Block.blocks_as_bytes_raw BLOCK_LEN
  have hdc : core.num.Usize.div_ceil 1#usize 64#usize = ok 1#usize :=
    usize_div_ceil_eq 1#usize 64#usize 1#usize (by decide) (by decide)
  have hle1 : (1#usize : Usize).val ≤ ([block.Block.ZERO] : List block.Block).length := by decide
  have hfl1 : (flattenBlocks [block.Block.ZERO]).length ≤ Usize.max := le_usize_max (by simp [flattenBlocks])
  have htake1 : List.take (1#usize : Usize).val [block.Block.ZERO] = [block.Block.ZERO] := rfl
  simp only [hdc, bind_ok, show ¬ (1#usize = 0#usize) by decide, ↓reduceIte,
             bs, mkSlice, Slice.from_val, hle1, htake1, hfl1, ↓reduceDIte]
""",
    'part_bytes_empty': """
theorem refutes :
    let p : block.Batch := { bytes := mkSlice [7#u8] (by decide), message_len := 1#usize, slot := 64#usize }
    block.Batch.impl.bytes p ≠ ok p.bytes := by
  dsimp only
  unfold block.Batch.impl.bytes mkSlice
  apply ok_ne_ok
  intro h
  have hl := congrArg (fun s : Slice U8 => s.val.length) h
  simp [Std.Array.empty, Array.to_slice] at hl
""",
    'part_message_len_slot': """
theorem refutes :
    let p : block.Batch := { bytes := mkSlice [] (by decide), message_len := 1#usize, slot := 64#usize }
    block.Batch.impl.message_len p ≠ ok p.message_len := by
  dsimp only
  unfold block.Batch.impl.message_len
  exact ok_ne_ok (by decide)
""",
}

WITNESSES.update({
    'part_slot_msg_len': """
theorem refutes :
    let p : block.Batch := { bytes := mkSlice [] (by decide), message_len := 1#usize, slot := 64#usize }
    block.Batch.impl.slot p ≠ ok p.slot := by
  dsimp only
  unfold block.Batch.impl.slot
  exact ok_ne_ok (by decide)
""",
    'part_len_bytes': """
theorem refutes :
    let p : block.Batch := { bytes := mkSlice (List.replicate 64 0#u8) (by decide), message_len := 64#usize, slot := 64#usize }
    block.Batch.len p ≠ ok 1#usize := by
  dsimp only
  unfold block.Batch.len mkSlice
  apply ok_ne_ok
  intro h
  have hv := congrArg UScalar.val h
  simp [Slice.len] at hv
""",
    'part_is_empty_invert': """
theorem refutes :
    let p : block.Batch := { bytes := mkSlice [] (by decide), message_len := 0#usize, slot := 64#usize }
    block.Batch.is_empty p = ok false := by
  unfold block.Batch.is_empty core.slice.Slice.is_empty mkSlice
  simp
""",
    'prepared_part_empty_range': """
theorem refutes :
    let p : block.Batch := { bytes := mkSlice (List.replicate 64 0#u8) (by decide), message_len := 64#usize, slot := 64#usize }
    ∃ p' : block.Batch,
      block.Prepared.part.default block.Batch.Insts.Blake3_servil_coreBlockPrepared p { start := 0#usize, «end» := 1#usize } = ok p' ∧
      p'.bytes.val.length ≠ 64 := by
  dsimp only
  have hlen64 : (Slice.from (List.replicate 64 0#u8) (le_usize_max (by decide))).len = 64#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len]
  have hdiv : (64#usize : Usize) / 64#usize = ok 1#usize := usize_div_eq 64#usize 64#usize 1#usize (by decide) rfl
  have hwm : Usize.wrapping_mul 0#usize 64#usize = 0#usize := usize_wmul_eq 0#usize 64#usize 0#usize (by decide) rfl
  have h0le : (0#usize : Usize).val ≤ (Slice.from (List.replicate 64 0#u8) (le_usize_max (by decide))).length := by simp
  apply Exists.intro _
  constructor
  · unfold block.Prepared.part.default block.Batch.Insts.Blake3_servil_coreBlockPrepared
      block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch block.Batch.part
      core.slice.index.Slice.index core.slice.index.SliceIndexRangeUsizeSlice
      core.slice.index.SliceIndexRangeUsizeSlice.index mkSlice
    simp only [hlen64, hdiv, hwm, h0le, Std.lift, Slice.from_val, List.slice,
               show (0#usize : Usize) ≤ 0#usize by decide, show (0#usize : Usize) ≤ 1#usize by decide,
               and_self, bind_ok, ↓reduceIte]
    rfl
  · simp
""",
    'prepared_batch_as_batch_zero_slot': """
theorem refutes :
    let p : block.Batch := { bytes := mkSlice [] (by decide), message_len := 0#usize, slot := 64#usize }
    block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch p ≠ ok p := by
  dsimp only
  unfold block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch mkSlice
  apply ok_ne_ok
  intro h
  have hs := congrArg block.Batch.slot h
  exact absurd hs (by decide)
""",
    'prepared_slice_as_batch_wrong_slot': """
theorem refutes :
    (∃ p16 : block.Batch,
      SliceArrayU816.Insts.Blake3_servil_coreBlockPrepared.as_batch (mkSlice [Array.repeat 16#usize 0#u8] (by decide)) = ok p16 ∧
      p16.slot ≠ 16#usize) ∧
    (∃ p32 : block.Batch,
      SliceArrayU832.Insts.Blake3_servil_coreBlockPrepared.as_batch (mkSlice [Array.repeat 32#usize 0#u8] (by decide)) = ok p32 ∧
      p32.slot ≠ 32#usize) ∧
    (∃ p64 : block.Batch,
      SliceArrayU864.Insts.Blake3_servil_coreBlockPrepared.as_batch (mkSlice [Array.repeat 64#usize 0#u8] (by decide)) = ok p64 ∧
      p64.slot ≠ 64#usize) := by
  have hfl16 : (List.map (fun a : Array U8 16#usize => a.val) [Array.repeat 16#usize 0#u8]).flatten.length ≤ Usize.max :=
    le_usize_max (by simp)
  have hfl32 : (List.map (fun a : Array U8 32#usize => a.val) [Array.repeat 32#usize 0#u8]).flatten.length ≤ Usize.max :=
    le_usize_max (by simp)
  have hfl64 : (List.map (fun a : Array U8 64#usize => a.val) [Array.repeat 64#usize 0#u8]).flatten.length ≤ Usize.max :=
    le_usize_max (by simp)
  refine ⟨?_, ?_, ?_⟩
  · apply Exists.intro _; constructor
    · unfold SliceArrayU816.Insts.Blake3_servil_coreBlockPrepared.as_batch core.slice.SliceArray.as_flattened mkSlice
      have ha := usize_add_eq 16#usize 1#usize 17#usize (by decide) rfl
      simp only [Slice.from_val, hfl16, ha, bind_ok, ↓reduceDIte]; rfl
    · change (17#usize : Usize) ≠ 16#usize; decide
  · apply Exists.intro _; constructor
    · unfold SliceArrayU832.Insts.Blake3_servil_coreBlockPrepared.as_batch core.slice.SliceArray.as_flattened mkSlice
      have ha := usize_add_eq 32#usize 1#usize 33#usize (by decide) rfl
      simp only [Slice.from_val, hfl32, ha, bind_ok, ↓reduceDIte]; rfl
    · change (33#usize : Usize) ≠ 32#usize; decide
  · apply Exists.intro _; constructor
    · unfold SliceArrayU864.Insts.Blake3_servil_coreBlockPrepared.as_batch core.slice.SliceArray.as_flattened mkSlice
      have ha := usize_add_eq 64#usize 1#usize 65#usize (by decide) rfl
      simp only [Slice.from_val, hfl64, ha, bind_ok, ↓reduceDIte]; rfl
    · change (65#usize : Usize) ≠ 64#usize; decide
""",
    'batch_from_blocks_with_nonzero_pad': """
theorem refutes :
    let dm : core_api.DropModel Unit := { drop_val := fun _ => ok () }
    let fnm : core_api.core.ops.function.FnMut Unit (Usize × Slice U8) Unit :=
      { FnOnceInst := { call_once := fun _ _ => ok () },
        call_mut := fun _ p => ok ((), (), p.2) }
    let bs : Slice block.Block := mkSlice [block.Block.ZERO] (by decide)
    ∃ batch bs',
      @block.Batch.from_blocks_with Unit dm fnm bs 1#usize () = ok (batch, bs') ∧
      (flattenBlocks bs'.val)[1]? ≠ some 0#u8 := by
  dsimp only
  let dm : core_api.DropModel Unit := { drop_val := fun _ => ok () }
  let fnm : core_api.core.ops.function.FnMut Unit (Usize × Slice U8) Unit :=
    { FnOnceInst := { call_once := fun _ _ => ok () },
      call_mut := fun _ p => ok ((), (), p.2) }
  let bs : Slice block.Block := mkSlice [block.Block.ZERO] (by decide)
  change ∃ batch bs', @block.Batch.from_blocks_with Unit dm fnm bs 1#usize () = ok (batch, bs') ∧
    (flattenBlocks bs'.val)[1]? ≠ some 0#u8
  have hslot : block.batch_slot_bytes bs.len 1#usize = ok 64#usize := by
    have hbl : bs.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [bs, mkSlice, Slice.len]
    have hnext : core.num.Usize.checked_next_multiple_of 1#usize 64#usize = ok (some 64#usize) :=
      checked_next_multiple_64 1#usize (Or.inl rfl)
    have hdiv := usize_div_eq 64#usize 64#usize 1#usize (by decide) rfl
    have hrem := usize_rem_eq 1#usize 1#usize 0#usize (by decide) rfl
    have hmax : core.cmp.impls.OrdUsize.max 64#usize 64#usize = 64#usize := by unfold core.cmp.impls.OrdUsize.max; decide
    unfold block.batch_slot_bytes BLOCK_LEN
    simp only [hbl, hnext, hdiv, hrem, hmax, core.option.Option.expect, ofOption,
               Std.lift, bind_ok, ↓reduceIte]
  have hbm : ∃ raw back, block.Block.bytes_mut bs = ok (raw, back) ∧
      raw.val = List.replicate 64 0#u8 ∧
      ∀ s', s'.val.length = 64 → flattenBlocks (back s').val = s'.val := by
    have hfl : flattenBlocks bs.val = List.replicate 64 0#u8 := by
      simp [bs, mkSlice, flattenBlocks, block.Block.ZERO, Array.repeat]
    have hle : (flattenBlocks bs.val).length ≤ Usize.max := le_usize_max (by rw [hfl]; decide)
    let backFn : Slice U8 → Slice block.Block := fun s' =>
      match unflattenBlocks s'.val with
      | some bs' => if hlen : bs'.length ≤ Usize.max then Slice.from bs' hlen else bs
      | none => bs
    refine ⟨Slice.from (flattenBlocks bs.val) hle, backFn, ?_, by simp [hfl], ?_⟩
    · unfold block.Block.bytes_mut block.Block.blocks_as_bytes_mut_raw; simp only [hle, ↓reduceDIte]; rfl
    · intro s' hs'
      have hunf : ∃ b0, unflattenBlocks s'.val = some [b0] ∧ flattenBlocks [b0] = s'.val := by
        unfold unflattenBlocks unflattenBlocksAux
        have hm : s'.val.length % 64 = 0 := by rw [hs']
        have hd : s'.val.length / 64 = 1 := by rw [hs']
        have h64 : 64 ≤ s'.val.length := by omega
        have hdrop : s'.val.drop 64 = [] := List.drop_eq_nil_iff.mpr (by omega)
        simp only [hm, ↓reduceIte, hd, h64, ↓reduceDIte, hdrop]
        have htake_len : (s'.val.take 64).length = 64 := by rw [List.length_take, hs']; decide
        refine ⟨Array.from (s'.val.take 64) htake_len, rfl, ?_⟩
        simp [flattenBlocks, List.take_of_length_le (by omega : s'.val.length ≤ 64)]
      obtain ⟨b0, hb0, hfl0⟩ := hunf
      have hle1 : ([b0] : List block.Block).length ≤ Usize.max := le_usize_max (by simp)
      simp only [backFn, hb0, hle1, ↓reduceDIte, Slice.from_val, hfl0]
  obtain ⟨raw, back, hbm_eq, hraw_val, hback_eq⟩ := hbm
  have hcem : core.slice.Slice.chunks_exact_mut raw 64#usize = ok (⟨raw, 64, 0⟩, fun it => it.buf) := by
    unfold core.slice.Slice.chunks_exact_mut; simp
  have hloop : ∃ resBuf,
      block.Batch.from_blocks_with_loop fnm ⟨⟨raw, 64, 0⟩, 0#usize⟩ (fun e => e) 1#usize () =
        ok ((), ⟨⟨resBuf, 64, 64⟩, 1#usize⟩) ∧
      resBuf.val.length = 64 ∧ resBuf.val[1]? = some 1#u8 := by
    let rep : List U8 := 0#u8 :: List.replicate 63 1#u8
    let resBuf : Slice U8 := raw.setSlice! 0 rep
    refine ⟨resBuf, ?_, by simp [resBuf, Slice.setSlice!, hraw_val], by simp [resBuf, Slice.setSlice!, hraw_val, rep]; rfl⟩
    unfold block.Batch.from_blocks_with_loop
    rw [Aeneas.Std.loop.eq_def]
    have hb1 : block.Batch.from_blocks_with_loop.body fnm 1#usize ⟨⟨raw, 64, 0⟩, 0#usize⟩ (fun e => e) () =
        ok (.cont (⟨⟨raw, 64, 64⟩, 1#usize⟩, fun e => { e with iter := { e.iter with buf := e.iter.buf.setSlice! 0 rep } }, ())) := by
      unfold block.Batch.from_blocks_with_loop.body
      have hraw64 : raw.val.length = 64 := by rw [hraw_val]; decide
      have hnext : core_api.core.iter.adapters.enumerate.IteratorEnumerate.next
          (core.slice.iter.ChunksExactMut.Insts.CoreIterTraitsIteratorIteratorMutASlice U8)
          ⟨⟨raw, 64, 0⟩, 0#usize⟩ =
          ok (some (0#usize, chunksView raw 0 64), ⟨⟨raw, 64, 64⟩, 1#usize⟩,
              fun e v => { e with iter := match v.map Prod.snd with
                | none => e.iter | some ch => { e.iter with buf := e.iter.buf.setSlice! 0 ch.val } }) := by
        have ha1 := usize_add_eq 0#usize 1#usize 1#usize (by decide) rfl
        simp [core_api.core.iter.adapters.enumerate.IteratorEnumerate.next, core_api.core.iter.EnumStep.step,
              core.slice.iter.ChunksExactMut.Insts.CoreIterTraitsIteratorIteratorMutASlice.next, hraw64, ha1]
        funext e' v; cases v <;> rfl
      rw [hnext, bind_ok]
      have hcv : (chunksView raw 0 64).val = List.replicate 64 0#u8 := by
        simp [chunksView, hraw_val]
      have hsp : ∃ msg pad spb, core.slice.Slice.split_at_mut (chunksView raw 0 64) 1#usize = ok ((msg, pad), spb) ∧
          msg.val = [0#u8] ∧ pad.val = List.replicate 63 0#u8 ∧
          ∀ a b, a.val.length = 1 → b.val.length = 63 → (spb (a, b)).val = a.val ++ b.val := by
        unfold core.slice.Slice.split_at_mut
        simp only [show (1#usize : Usize).val ≤ (chunksView raw 0 64).val.length by rw [hcv]; decide, ↓reduceDIte]
        refine ⟨_, _, _, rfl, by simp [hcv], by simp [hcv], fun a b ha hb => by simp [hcv, ha, hb, Slice.from_val]⟩
      obtain ⟨msg, pad, spb, hsp_eq, hmsg_v, hpad_v, hspb⟩ := hsp
      have hfill : core.slice.Slice.fill core.clone.CloneU8 pad 1#u8 =
          ok (Slice.from (List.replicate 63 1#u8) (le_usize_max (by decide))) := by
        unfold core.slice.Slice.fill core.clone.CloneU8; dsimp only
        have hml : ∀ (xs : List U8), List.mapM_with_length (fun _ => ok (1#u8 : U8)) xs = ok ⟨List.replicate xs.length 1#u8, by simp⟩ := by
          intro xs; induction xs with
          | nil => rfl
          | cons _ t ih => simp only [List.mapM_with_length, ih, Bind.bind, bind_ok, pure]; rfl
        have hlen63 : pad.val.length = 63 := by rw [hpad_v]; decide
        simp only [hml]
        exact (bind_ok _ _).trans (congrArg ok (Slice.ext _ _ (by simp [hlen63])))
      have hspb_app : (spb (msg, Slice.from (List.replicate 63 1#u8) (le_usize_max (by decide)))).val = rep := by
        rw [hspb _ _ (by simp [hmsg_v]) (by simp), hmsg_v]; rfl
      let itEnd : core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8) := ⟨⟨raw, 64, 64⟩, 1#usize⟩
      have hbody : (do
          let ((msg, pad), split_at_mut_back) ← core.slice.Slice.split_at_mut (chunksView raw 0 64) 1#usize
          let (pad1, back1) ←
            if 1#usize > 0#usize then do
              let pad2 ← core.slice.Slice.fill core.clone.CloneU8 pad 1#u8
              ok (pad2, fun (s : Slice U8) (e : core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) =>
                { e with iter := match (some (0#usize, s)).map Prod.snd with
                  | none => e.iter | some ch => { e.iter with buf := e.iter.buf.setSlice! 0 ch.val } })
            else
              ok (pad, fun (s : Slice U8) (e : core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) =>
                { e with iter := match (some (0#usize, s)).map Prod.snd with
                  | none => e.iter | some ch => { e.iter with buf := e.iter.buf.setSlice! 0 ch.val } })
          let (_, write_message1, msg1) ← fnm.call_mut () (0#usize, msg)
          let slot_bytes1 := split_at_mut_back (msg1, pad1)
          ok (ControlFlow.cont (itEnd,
            fun (e : core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) => let e1 := back1 slot_bytes1 e; e1, write_message1))) =
          (ok (ControlFlow.cont (itEnd,
            fun (e : core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) => { e with iter := { e.iter with buf := e.iter.buf.setSlice! 0 rep } }, ())) :
            Result (ControlFlow (core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8) ×
              (core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8) →
               core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) × Unit)
              (Unit × core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)))) := by
        rw [hsp_eq, bind_ok]
        simp only [show 1#usize > 0#usize by decide, ↓reduceIte]
        have hfin : (ok (ControlFlow.cont (itEnd,
            fun (e : core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) =>
              { e with iter := { e.iter with buf := e.iter.buf.setSlice! 0 (spb (msg, Slice.from (List.replicate 63 1#u8) (le_usize_max (by decide)))).val } }, ())) :
            Result (ControlFlow (core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8) ×
              (core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8) →
               core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) × Unit)
              (Unit × core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)))) =
            ok (ControlFlow.cont (itEnd,
              fun (e : core.iter.adapters.enumerate.Enumerate (core.slice.iter.ChunksExactMut U8)) =>
                { e with iter := { e.iter with buf := e.iter.buf.setSlice! 0 rep } }, ())) := by
          rw [hspb_app]
        exact (congrArg (fun x => Bind.bind x _) ((congrArg (fun x => Bind.bind x _) hfill).trans (bind_ok _ _))).trans <|
          (bind_ok _ _).trans <| (bind_ok _ _).trans hfin
      exact hbody
    dsimp only
    rw [hb1, bind_ok]
    dsimp only
    rw [Aeneas.Std.loop.eq_def]
    dsimp only
    have hb2 : block.Batch.from_blocks_with_loop.body fnm 1#usize ⟨⟨raw, 64, 64⟩, 1#usize⟩
        (fun e => { e with iter := { e.iter with buf := e.iter.buf.setSlice! 0 rep } }) () =
        ok (.done ((), ⟨⟨resBuf, 64, 64⟩, 1#usize⟩)) := by
      unfold block.Batch.from_blocks_with_loop.body
      have hraw64 : raw.val.length = 64 := by rw [hraw_val]; decide
      simp [core_api.core.iter.adapters.enumerate.IteratorEnumerate.next, core_api.core.iter.EnumStep.step,
            core.slice.iter.ChunksExactMut.Insts.CoreIterTraitsIteratorIteratorMutASlice.next, hraw64, resBuf]
    rw [hb2, bind_ok]
  obtain ⟨resBuf, hloop_eq, hres_len, hres_at1⟩ := hloop
  have hfl_res : (flattenBlocks (back resBuf).val).length ≤ Usize.max :=
    le_usize_max (by rw [hback_eq resBuf hres_len, hres_len]; decide)
  have hout : block.Block.bytes (back resBuf) = ok (Slice.from (flattenBlocks (back resBuf).val) hfl_res) := by
    unfold block.Block.bytes block.Block.blocks_as_bytes_raw
    simp only [hfl_res, ↓reduceDIte]
  refine ⟨{ bytes := Slice.from (flattenBlocks (back resBuf).val) hfl_res, message_len := 1#usize, slot := 64#usize }, back resBuf, ?_, by rw [hback_eq resBuf hres_len, hres_at1]; decide⟩
  unfold block.Batch.from_blocks_with
  dsimp only
  rw [hslot]; simp only [bind_ok]
  rw [hbm_eq]; simp only [bind_ok]
  change (do let (cem, chunks_exact_mut_back) ← core.slice.Slice.chunks_exact_mut raw 64#usize; _) = _
  rw [hcem]; simp only [Bind.bind, bind_ok]
  let cem0 : core.slice.iter.ChunksExactMut U8 := { buf := raw, width := 64, offset := 0 }
  let enumInst := core.slice.iter.ChunksExactMut.Insts.CoreIterTraitsIteratorIteratorMutASlice U8
  have henum : core_api.core.iter.traits.iterator.Iterator.enumerate.trait_default enumInst cem0 =
      ok (⟨cem0, 0#usize⟩, fun e => e.iter) := rfl
  change (do let p ← core_api.core.iter.traits.iterator.Iterator.enumerate.trait_default enumInst cem0; _) = _
  rw [henum]; simp only [Bind.bind, bind_ok]
  change (do let (_wm, back1) ← block.Batch.from_blocks_with_loop fnm ⟨cem0, 0#usize⟩ _ 1#usize (); _) = _
  rw [hloop_eq]; simp only [Bind.bind, bind_ok]
  change (do @core.mem.drop Unit dm (); core.mem.forget (); let s ← block.Block.bytes (back resBuf); ok (({ bytes := s, message_len := 1#usize, slot := 64#usize } : block.Batch), back resBuf)) = _
  have hdrop_u : @core.mem.drop Unit dm () = ok () := rfl
  rw [hdrop_u]; simp only [core.mem.forget, hout, Bind.bind, bind_ok]
""",
})

WITNESSES.update({
    'tree_hasher_hash_slices_drop_tail': """
theorem refutes :
    letI : CoreHost := mkHost
      (tree_hash := fun _ s => ok (if s.val.isEmpty then zero32 else one32))
      (hasher_update := fun h s => ok (
        { h with core := { h.core with chunk_state :=
          { h.core.chunk_state with buf_len := if s.val.isEmpty then h.core.chunk_state.buf_len else 1#u8 } } },
        fun x => x))
      (hasher_finalize := fun h => ok (if h.core.chunk_state.buf_len = 0#u8 then zero32 else one32))
    let slices : Slice (Slice U8) := mkSlice [mkSlice [7#u8] (by decide)] (by decide)
    throughput.TreeHasher.hash_slices (dummyTreeHasher 0#u8) slices ≠ ok one32 := by
  letI : CoreHost := mkHost
    (tree_hash := fun _ s => ok (if s.val.isEmpty then zero32 else one32))
    (hasher_update := fun h s => ok (
      { h with core := { h.core with chunk_state :=
        { h.core.chunk_state with buf_len := if s.val.isEmpty then h.core.chunk_state.buf_len else 1#u8 } } },
      fun x => x))
    (hasher_finalize := fun h => ok (if h.core.chunk_state.buf_len = 0#u8 then zero32 else one32))
  dsimp only
  let slices : Slice (Slice U8) := mkSlice [mkSlice [7#u8] (by decide)] (by decide)
  have h1_tco : throughput.TreeHasher.slices_total_len_tco slices 0#usize 0#usize = ok (true, 1#usize) := by
    rw [throughput.TreeHasher.slices_total_len_tco.eq_def]
    rw [split_first_cons slices (mkSlice [7#u8] (by decide)) [] (by simp [slices, mkSlice]), bind_ok]
    have hsl : (mkSlice [7#u8] (by decide)).len = 1#usize := by
      apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
    have hca : Usize.checked_add 0#usize (mkSlice [7#u8] (by decide)).len = some 1#usize := by
      rw [hsl]; unfold Usize.checked_add core.num.checked_add_UScalar
      change Option.ofResult ((0#usize : Usize) + 1#usize) = some 1#usize
      rw [usize_add_eq 0#usize 1#usize 1#usize (by decide) rfl]; rfl
    refine (congrArg (fun o => Bind.bind (Std.lift o) _) hca).trans <| (bind_ok (some 1#usize) _).trans ?_
    have hnil_tco : ∀ s : Slice (Slice U8), s.val = [] →
        throughput.TreeHasher.slices_total_len_tco s 1#usize 0#usize = ok (true, 1#usize) := fun s hs => by
      rw [throughput.TreeHasher.slices_total_len_tco.eq_def]
      rw [split_first_nil s hs, bind_ok]
    exact hnil_tco _ (by simp)
  have h1 : throughput.TreeHasher.slices_total_len slices = ok (some 1#usize) := by
    rw [throughput.TreeHasher.slices_total_len.eq_def]
    have hle : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT := by
      unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT slices mkSlice; simp [Slice.len]
    simp only [hle, ↓reduceIte, h1_tco, bind_ok]
    rfl
  have h2 : ∀ buf : Slice U8, buf.val.length = 64 →
      ∃ buf', throughput.TreeHasher.copy_slices_into slices buf 0#usize = ok (1#usize, buf') := by
    intro buf hlen
    rw [throughput.TreeHasher.copy_slices_into.eq_def]
    have hle : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT := by
      unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT slices mkSlice; simp [Slice.len]
    simp only [hle, ↓reduceIte]
    have him : ∃ sub back, core.slice.index.Slice.index_mut (core.slice.index.SliceIndexRangeUsizeSlice U8) buf
        { start := 0#usize, «end» := 1#usize } = ok (sub, back) ∧ sub.val.length = 1 := by
      unfold core.slice.index.Slice.index_mut core.slice.index.SliceIndexRangeUsizeSlice
        core.slice.index.SliceIndexRangeUsizeSlice.index_mut
      have h1 : (0#usize : Usize) ≤ 1#usize := by decide
      have h2 : (1#usize : Usize).val ≤ buf.length := by simp [hlen]
      simp only [h1, h2, and_self, ↓reduceIte]
      refine ⟨_, _, rfl, by simp [List.slice, hlen]⟩
    obtain ⟨sub, back, him_eq, hsub_len⟩ := him
    have hcp : core.slice.Slice.copy_from_slice core.marker.CopyU8 sub (mkSlice [7#u8] (by decide)) =
        ok (mkSlice [7#u8] (by decide)) := by
      unfold core.slice.Slice.copy_from_slice
      have hlen_eq : sub.len = (mkSlice [7#u8] (by decide)).len := by
        apply UScalar.eq_of_val_eq; simp [Slice.len, hsub_len, mkSlice]
      simp [hlen_eq]
    have hcp_tco : throughput.TreeHasher.copy_slices_tco slices buf 0#usize =
        ok (1#usize, back (mkSlice [7#u8] (by decide))) := by
      rw [throughput.TreeHasher.copy_slices_tco.eq_def]
      rw [split_first_cons slices (mkSlice [7#u8] (by decide)) [] (by simp [slices, mkSlice]), bind_ok]
      have hsl : (mkSlice [7#u8] (by decide)).len = 1#usize := by apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
      have ha := usize_add_eq 0#usize 1#usize 1#usize (by decide) rfl
      have hstep : (0#usize : Usize) + (mkSlice [7#u8] (by decide)).len = ok 1#usize := by rw [hsl, ha]
      refine (congrArg (fun x => Bind.bind x _) hstep).trans <| (bind_ok 1#usize _).trans <|
        (congrArg (fun x => Bind.bind x _) him_eq).trans <| (bind_ok (sub, back) _).trans <|
        (congrArg (fun x => Bind.bind x _) hcp).trans <| (bind_ok (mkSlice [7#u8] (by decide)) _).trans ?_
      rw [throughput.TreeHasher.copy_slices_tco.eq_def]
      rw [split_first_nil _ (by simp), bind_ok]
    exact ⟨back (mkSlice [7#u8] (by decide)), hcp_tco⟩
  have hres : throughput.TreeHasher.hash_slices (dummyTreeHasher 0#u8) slices = ok zero32 := by
    unfold throughput.TreeHasher.hash_slices
    rw [h1, bind_ok]
    have hle64 : 1#usize ≤ BLOCK_LEN := by unfold BLOCK_LEN; decide
    simp only [hle64, ↓reduceIte, Std.lift, Array.to_slice_mut, bind_ok]
    obtain ⟨buf', hcp'⟩ := h2 (Array.repeat 64#usize 0#u8).to_slice (by simp [Array.to_slice])
    refine (congrArg (fun x => Bind.bind x _) hcp').trans <| (bind_ok (1#usize, buf') _).trans ?_
    have hidx : core.array.Array.index (core.ops.index.IndexSlice (core.slice.index.SliceIndexRangeToUsizeSlice U8))
        ((Array.repeat 64#usize 0#u8).from_slice buf') { «end» := 0#usize } =
        ok (Slice.from [] (le_usize_max (by decide))) := by
      unfold core.array.Array.index core.ops.index.IndexSlice core.slice.index.Slice.index
        core.slice.index.SliceIndexRangeToUsizeSlice core.slice.index.SliceIndexRangeToUsizeSlice.index
      simp [Array.to_slice, List.slice]
    have hth : CoreHost.tree_hash (dummyTreeHasher 0#u8) (Slice.from [] (le_usize_max (by decide))) = ok zero32 := by
      change ok (if ([] : List U8).isEmpty then zero32 else one32) = ok zero32; simp
    refine (congrArg (fun x => Bind.bind x _) hidx).trans <| (bind_ok _ _).trans ?_
    unfold throughput.TreeHasher.hash
    exact hth
  change throughput.TreeHasher.hash_slices (dummyTreeHasher 0#u8) slices ≠ ok one32
  rw [hres]
  exact ok_ne_ok (by decide)
""",
    'tree_hasher_hash_many_zero_flags': """
theorem refutes :
    letI : CoreHost := mkHost (hash_serial_on := fun _ _ flg _ => if flg = 1#u8 then ok one32 else ok zero32)
    let p : block.Batch := { bytes := mkSlice (List.replicate 64 0#u8) (by decide), message_len := 64#usize, slot := 64#usize }
    let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
    ∃ out', throughput.TreeHasher.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared (dummyTreeHasher 1#u8) p out = ok out' ∧
      out'.val[0]? ≠ some one32 := by
  letI : CoreHost := mkHost (hash_serial_on := fun _ _ flg _ => if flg = 1#u8 then ok one32 else ok zero32)
  dsimp only
  let p : block.Batch := { bytes := mkSlice (List.replicate 64 0#u8) (by decide), message_len := 64#usize, slot := 64#usize }
  let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
  apply Exists.intro (mkSlice [zero32] (by decide))
  refine ⟨?_, by simp [mkSlice]; decide⟩
  unfold throughput.TreeHasher.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared
    block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch
    block.Batch.impl.message_len block.Batch.impl.slot
    domain.Domain.impl.key
    many.sme2_sized throughput.TreeHasher.turn_if platform.Sme2Turn.impl.platform
    many.hash_many_on many.assert_slots many.slot_len
    core.option.Option.expect ofOption
    trace.ran hash_serial_on Hash.as_bytes
    core.slice.index.Slice.index core.slice.index.SliceIndexRangeToUsizeSlice
    core.slice.index.SliceIndexRangeToUsizeSlice.index
    BLOCK_LEN dummyTreeHasher dummyDomain
  have hplen : (mkSlice (List.replicate 64 0#u8) (by decide)).len = 64#usize := by
    apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
  have holen : (mkSlice [one32] (by decide)).len = 1#usize := by
    apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
  have hcmul : Usize.checked_mul 64#usize 1#usize = some 64#usize := by
    unfold Usize.checked_mul core.num.checked_mul_UScalar
    change Option.ofResult ((64#usize : Usize) * 1#usize) = some 64#usize
    rw [usize_mul_eq 64#usize 1#usize 64#usize (by decide) rfl]; rfl
  have hnext64 : core.num.Usize.checked_next_multiple_of 64#usize 64#usize = ok (some 64#usize) :=
    checked_next_multiple_64 64#usize (Or.inr rfl)
  have hmax64 : core.cmp.impls.OrdUsize.max 64#usize 64#usize = 64#usize := by unfold core.cmp.impls.OrdUsize.max; decide
  have hrem0 : (64#usize : Usize) % 64#usize = ok 0#usize := usize_rem_eq 64#usize 64#usize 0#usize (by decide) rfl
  have hsme : CoreHost.many_sme2_sized 64#usize 64#usize 1#usize = ok false := rfl
  have hturn : CoreHost.tree_turn_if { domain := { key := zeroKey, flags := 1#u8 }, platform := .NEON } false =
      ok { platform := .NEON, held := false } := rfl
  have hsme_p : CoreHost.sme2_platform { platform := .NEON, held := false } = ok .NEON := rfl
  have hser : ∀ s, CoreHost.hash_serial_on s zeroKey 0#u8 .NEON = ok zero32 := fun _ => by
    change (if (0#u8 : U8) = 1#u8 then ok one32 else ok zero32) = ok zero32; simp
  have hpeq : core.option.Option.Insts.CoreCmpPartialEqOption.eq core.cmp.PartialEqUsize (some 64#usize) (some 64#usize) = ok true := by
    simp [core.option.Option.Insts.CoreCmpPartialEqOption.eq]
  have hfm := first_mut_cons (mkSlice [one32] (by decide)) one32 [] (by simp [mkSlice])
  have h64_le : (64#usize : Usize).val ≤ (mkSlice (List.replicate 64 0#u8) (by decide)).length := by simp [mkSlice]
  rw [holen, hfm]
  simp only [hplen, hcmul, hnext64, hmax64, hpeq, h64_le, Std.lift, bind_ok,
             block.Batch.impl.bytes, block.Batch.impl.message_len, block.Batch.impl.slot,
             show (1#usize : Usize) ≤ 1#usize by decide,
             show ¬ ((1#usize : Usize) ≥ 2#usize) by decide, ↓reduceIte]
  exact (congrArg (fun x => Bind.bind x _) hsme).trans <| (bind_ok false _).trans <|
    (congrArg (fun x => Bind.bind x _) hturn).trans <| (bind_ok _ _).trans <|
    (congrArg (fun x => Bind.bind x _) hsme_p).trans <| (bind_ok platform.Platform.NEON _).trans <|
    (congrArg (fun x => Bind.bind x _) (hser _)).trans (bind_ok zero32 _)
""",
    'tree_hasher_hash_many_skip_mismatch': """
theorem refutes :
    letI : CoreHost := mkHost
    let p : block.Batch := { bytes := mkSlice (List.replicate 64 0#u8) (by decide), message_len := 64#usize, slot := 64#usize }
    let out : Slice (Array U8 32#usize) := mkSlice [] (by decide)
    throughput.TreeHasher.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared (dummyTreeHasher 0#u8) p out ≠ fail .panic := by
  letI : CoreHost := mkHost
  dsimp only
  have hok : throughput.TreeHasher.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared (dummyTreeHasher 0#u8)
      { bytes := mkSlice (List.replicate 64 0#u8) (by decide), message_len := 64#usize, slot := 64#usize }
      (mkSlice [] (by decide)) = ok (mkSlice [] (by decide)) := by
    unfold throughput.TreeHasher.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared
      block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch
      block.Batch.impl.message_len block.Batch.impl.slot
      domain.Domain.impl.key domain.Domain.impl.flags
      many.sme2_sized throughput.TreeHasher.turn_if platform.Sme2Turn.impl.platform
      many.hash_many_on many.assert_slots many.slot_len
      core.option.Option.expect ofOption trace.ran
      BLOCK_LEN dummyTreeHasher dummyDomain
    have hplen : (mkSlice (List.replicate 64 0#u8) (by decide)).len = 64#usize := by
      apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
    have holen : (mkSlice ([] : List (Array U8 32#usize)) (by decide)).len = 0#usize := by
      apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
    have hnext64 : core.num.Usize.checked_next_multiple_of 64#usize 64#usize = ok (some 64#usize) :=
      checked_next_multiple_64 64#usize (Or.inr rfl)
    have hmax64 : core.cmp.impls.OrdUsize.max 64#usize 64#usize = 64#usize := by unfold core.cmp.impls.OrdUsize.max; decide
    have hrem0 : (64#usize : Usize) % 64#usize = ok 0#usize := usize_rem_eq 64#usize 64#usize 0#usize (by decide) rfl
    have hsme : CoreHost.many_sme2_sized 64#usize 64#usize 0#usize = ok false := rfl
    have hturn : CoreHost.tree_turn_if { domain := { key := zeroKey, flags := 0#u8 }, platform := .NEON } false =
        ok { platform := .NEON, held := false } := rfl
    have hsme_p : CoreHost.sme2_platform { platform := .NEON, held := false } = ok .NEON := rfl
    have hfm := first_mut_nil (mkSlice ([] : List (Array U8 32#usize)) (by decide)) (by simp [mkSlice])
    rw [holen, hfm]
    simp only [hsme, hturn, hsme_p, hnext64, hmax64, hrem0, bind_ok,
               block.Batch.impl.bytes, block.Batch.impl.message_len, block.Batch.impl.slot,
               show (0#usize : Usize) ≤ 1#usize by decide,
               show ¬ ((0#usize : Usize) ≥ 2#usize) by decide, ↓reduceIte]
    rfl
  rw [hok]
  exact ok_ne_fail
""",
    'tree_hasher_hash_each_zero_flags': """
theorem refutes :
    letI : CoreHost := mkHost (each_hash_each_on := fun _ _ _ flg _ out _ _ =>
      if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
    let items : Slice block.Blocks := mkSlice [{ ptr := .mkDangling, len := 0#usize, _borrow := () }] (by decide)
    let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
    throughput.TreeHasher.hash_each (dummyTreeHasher 1#u8) items out ≠ ok (mkSlice [one32] (by decide)) := by
  letI : CoreHost := mkHost (each_hash_each_on := fun _ _ _ flg _ out _ _ =>
    if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
  dsimp only
  let items : Slice block.Blocks := mkSlice [{ ptr := .mkDangling, len := 0#usize, _borrow := () }] (by decide)
  let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
  have hres : throughput.TreeHasher.hash_each (dummyTreeHasher 1#u8) items out = ok (mkSlice [zero32] (by decide)) := by
    unfold throughput.TreeHasher.hash_each domain.Domain.impl.key
      each.hash_each_on dummyTreeHasher dummyDomain
    have hl1 : items.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [items, mkSlice, Slice.len]
    have hl2 : out.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [out, mkSlice, Slice.len]
    have heo : CoreHost.each_hash_each_on block.Blocks.Insts.Blake3_servil_coreEachItem
        throughput.TreeHasher.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash
        zeroKey 0#u8 items out .NEON { domain := { key := zeroKey, flags := 1#u8 }, platform := .NEON } =
        ok (mkSlice [zero32] (by decide)) := by
      change (if (0#u8 : U8) = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide))) = _
      simp
    dsimp only
    rw [hl1, hl2]
    simp only [heo, bind_ok, ↓reduceIte]
  change throughput.TreeHasher.hash_each (dummyTreeHasher 1#u8) items out ≠ ok out
  rw [hres]
  apply ok_ne_ok
  intro h
  have hv := congrArg (fun s : Slice (Array U8 32#usize) => s.val) h
  simp [out, mkSlice] at hv
  exact absurd hv (by decide)
""",
    'tree_hasher_hash_each_slices_zero_flags': """
theorem refutes :
    letI : CoreHost := mkHost (each_hash_each_on := fun _ _ _ flg _ out _ _ =>
      if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
    let items : Slice (Slice U8) := mkSlice [mkSlice [] (by decide)] (by decide)
    let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
    throughput.TreeHasher.hash_each_slices (dummyTreeHasher 1#u8) items out ≠ ok (mkSlice [one32] (by decide)) := by
  letI : CoreHost := mkHost (each_hash_each_on := fun _ _ _ flg _ out _ _ =>
    if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
  dsimp only
  let items : Slice (Slice U8) := mkSlice [mkSlice [] (by decide)] (by decide)
  let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
  have hres : throughput.TreeHasher.hash_each_slices (dummyTreeHasher 1#u8) items out = ok (mkSlice [zero32] (by decide)) := by
    unfold throughput.TreeHasher.hash_each_slices domain.Domain.impl.key
      each.hash_each_on dummyTreeHasher dummyDomain
    have hl1 : items.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [items, mkSlice, Slice.len]
    have hl2 : out.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [out, mkSlice, Slice.len]
    have heo : CoreHost.each_hash_each_on Shared0SliceU8.Insts.Blake3_servil_coreEachItem
        throughput.TreeHasher.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash
        zeroKey 0#u8 items out .NEON { domain := { key := zeroKey, flags := 1#u8 }, platform := .NEON } =
        ok (mkSlice [zero32] (by decide)) := by
      change (if (0#u8 : U8) = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide))) = _
      simp
    dsimp only
    rw [hl1, hl2]
    simp only [heo, bind_ok, ↓reduceIte]
  change throughput.TreeHasher.hash_each_slices (dummyTreeHasher 1#u8) items out ≠ ok out
  rw [hres]
  apply ok_ne_ok
  intro h
  have hv := congrArg (fun s : Slice (Array U8 32#usize) => s.val) h
  simp [out, mkSlice] at hv
  exact absurd hv (by decide)
""",
    'tree_hasher_parent_cvs_invert_odd_first': """
theorem refutes :
    letI : CoreHost := mkHost
    let c0 : throughput.Cv := { value := zero32, place := 72057594037927936#u64 }
    let c1 : throughput.Cv := { value := zero32, place := 72057594037927937#u64 }
    let children : Slice throughput.Cv := mkSlice [c0, c1] (by decide)
    let out : Slice (Option throughput.Cv) := mkSlice [none] (by decide)
    throughput.TreeHasher.parent_cvs (dummyTreeHasher 0#u8) children out = fail .panic := by
  letI : CoreHost := mkHost
  dsimp only
  let c0 : throughput.Cv := { value := zero32, place := 72057594037927936#u64 }
  let c1 : throughput.Cv := { value := zero32, place := 72057594037927937#u64 }
  let children : Slice throughput.Cv := mkSlice [c0, c1] (by decide)
  let out : Slice (Option throughput.Cv) := mkSlice [none] (by decide)
  change throughput.TreeHasher.parent_cvs (dummyTreeHasher 0#u8) children out = fail .panic
  unfold throughput.TreeHasher.parent_cvs core.slice.Slice.first core.num.nonzero.NonZero.get
  have hc2 : children.len = 2#usize := by apply UScalar.eq_of_val_eq; simp [children, mkSlice, Slice.len]
  have ho1 : out.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [out, mkSlice, Slice.len]
  have hrem := usize_rem_eq 2#usize 2#usize 0#usize (by decide) rfl
  have hdiv := usize_div_eq 2#usize 2#usize 1#usize (by decide) rfl
  have hhead : children.val.head? = some c0 := by simp [children, mkSlice]
  dsimp only
  rw [hc2, ho1]
  simp only [hrem, hdiv, hhead, c0, Std.lift, bind_ok,
             show (72057594037927936#u64 &&& 1#u64) = 0#u64 by decide,
             show ¬ ((0#u64 : U64) = 1#u64) by decide,
             core.fmt.rt.Argument.new_debug, core.fmt.Arguments.new, ↓reduceIte]
  exact (bind_ok () _).trans (bind_ok () _)
""",
    'tree_hasher_parent_cvs_wrong_sme2_threshold': """
theorem refutes :
    letI : CoreHost := mkHost (tree_turn_if := fun th b => if b then ok { platform := th.platform, held := false } else fail .panic)
    let children : Slice throughput.Cv := mkSlice
      ((List.range 32).map fun k => { value := zero32, place := UScalar.ofNatCore (72057594037927936 + k % 32) (by have := Nat.mod_lt k (by decide : 0 < 32); simp [UScalarTy.numBits]; omega) })
      (by decide)
    let out : Slice (Option throughput.Cv) := mkSlice (List.replicate 16 none) (by decide)
    throughput.TreeHasher.parent_cvs (dummyTreeHasher 0#u8) children out = fail .panic := by
  letI : CoreHost := mkHost (tree_turn_if := fun th b => if b then ok { platform := th.platform, held := false } else fail .panic)
  dsimp only
  let children : Slice throughput.Cv := mkSlice
    ((List.range 32).map fun k => { value := zero32, place := UScalar.ofNatCore (72057594037927936 + k % 32) (by have := Nat.mod_lt k (by decide : 0 < 32); simp [UScalarTy.numBits]; omega) })
    (by decide)
  let out : Slice (Option throughput.Cv) := mkSlice (List.replicate 16 none) (by decide)
  have hloop0 : throughput.TreeHasher.parent_cvs_loop0 ⟨⟨children, 0⟩, 0#usize⟩ 72057594037927936#u64 = ok () := by
    have hgen : ∀ n, n ≤ 32 →
        throughput.TreeHasher.parent_cvs_loop0 ⟨⟨children, 32 - n⟩, UScalar.ofNatCore (32 - n) (lt_usize_pow (by omega))⟩
          72057594037927936#u64 = ok () := by
      intro n
      induction n with
      | zero =>
        intro _; unfold throughput.TreeHasher.parent_cvs_loop0; rw [Aeneas.Std.loop.eq_def]
        unfold throughput.TreeHasher.parent_cvs_loop0.body
        simp [core_api.core.iter.adapters.enumerate.IteratorEnumerate.next, core_api.core.iter.EnumStep.step,
              Aeneas.Std.core.iter.adapters.enumerate.IteratorEnumerate.next,
              Aeneas.Std.core.slice.iter.IteratorSliceIter.next, children, mkSlice]
      | succ k ih =>
        intro hk; unfold throughput.TreeHasher.parent_cvs_loop0; rw [Aeneas.Std.loop.eq_def]
        have hlt : 32 - (k + 1) < children.val.length := by simp [children, mkSlice]; omega
        have hmod32 : (31 - k) % 32 = 31 - k := Nat.mod_eq_of_lt (by omega)
        have hget : children.val[32 - (k + 1)]? = some { value := zero32, place := UScalar.ofNatCore (72057594037927936 + (32 - (k + 1))) (by simp [UScalarTy.numBits]; omega) } := by
          rw [List.getElem?_eq_getElem hlt]; simp [children, mkSlice, hmod32]
        have hnext : Aeneas.Std.core.iter.adapters.enumerate.IteratorEnumerate.next
            (Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter throughput.Cv)
            ⟨⟨children, 32 - (k + 1)⟩, UScalar.ofNatCore (32 - (k + 1)) (lt_usize_pow (by omega))⟩ =
            ok (some (UScalar.ofNatCore (32 - (k + 1)) (lt_usize_pow (by omega)),
              { value := zero32, place := UScalar.ofNatCore (72057594037927936 + (32 - (k + 1))) (by simp [UScalarTy.numBits]; omega) }),
              ⟨⟨children, 32 - k⟩, UScalar.ofNatCore (32 - k) (lt_usize_pow (by omega))⟩) := by
          unfold Aeneas.Std.core.iter.adapters.enumerate.IteratorEnumerate.next
            Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter
            Aeneas.Std.core.slice.iter.IteratorSliceIter.next
          have hlt' : 32 - (k + 1) < children.len.val := by simp [children, mkSlice, Slice.len]; omega
          have hidx : children[32 - (k + 1)] = { value := zero32, place := UScalar.ofNatCore (72057594037927936 + (32 - (k + 1))) (by simp [UScalarTy.numBits]; omega) } := by
            change children.val[32 - (k + 1)] = _
            simp [children, mkSlice, hmod32]
          have ha : (UScalar.ofNatCore (32 - (k + 1)) (lt_usize_pow (by omega)) : Usize) + 1#usize =
              ok (UScalar.ofNatCore (32 - k) (lt_usize_pow (by omega))) :=
            usize_add_eq _ 1#usize _ (by simp; omega) (by simp; omega)
          simp only [hlt', hidx, ha, bind_ok, ↓reduceDIte, show 32 - (k + 1) + 1 = 32 - k by omega]
          rfl
        have hlt64 : 72057594037927936 + (32 - (k + 1)) < 2 ^ UScalarTy.U64.numBits := by
          have hle : 32 - (k + 1) ≤ 32 := Nat.sub_le _ _
          exact Nat.lt_of_le_of_lt (Nat.add_le_add_left hle 72057594037927936) (by decide)
        have hcast : UScalar.cast .U64 (UScalar.ofNatCore (32 - (k + 1)) (lt_usize_pow (by omega)) : Usize) =
            (UScalar.ofNatCore (32 - (k + 1)) (by simp [UScalarTy.numBits]; omega) : U64) :=
          u64_cast_usize_eq _ _ (by simp)
        have hwadd : U64.wrapping_add 72057594037927936#u64 (UScalar.ofNatCore (32 - (k + 1)) (by simp [UScalarTy.numBits]; omega) : U64) =
            UScalar.ofNatCore (72057594037927936 + (32 - (k + 1))) hlt64 := by
          apply UScalar.eq_of_val_eq
          rw [U64.wrapping_add, UScalar.wrapping_add_val_eq, UScalar.size]
          exact Nat.mod_eq_of_lt hlt64
        have hbody : throughput.TreeHasher.parent_cvs_loop0.body 72057594037927936#u64
            ⟨⟨children, 32 - (k + 1)⟩, UScalar.ofNatCore (32 - (k + 1)) (lt_usize_pow (by omega))⟩ =
            ok (.cont ⟨⟨children, 32 - k⟩, UScalar.ofNatCore (32 - k) (lt_usize_pow (by omega))⟩) := by
          unfold throughput.TreeHasher.parent_cvs_loop0.body
          simp only [core_api.core.iter.adapters.enumerate.IteratorEnumerate.next, core_api.core.iter.EnumStep.step,
                     hnext, bind_ok, core.num.nonzero.NonZero.get, Std.lift]
          have hpl : (UScalar.ofNatCore (72057594037927936 + (32 - (k + 1))) (by simp [UScalarTy.numBits]; omega) : U64) =
              U64.wrapping_add 72057594037927936#u64 (UScalar.cast .U64 (UScalar.ofNatCore (32 - (k + 1)) (lt_usize_pow (by omega)) : Usize)) := by
            rw [hcast, hwadd]
          exact ite_eq_left_iff.mpr (fun h => absurd hpl h)
        rw [hbody, bind_ok]
        exact ih (by omega)
    exact hgen 32 (Nat.le_refl 32)
  change throughput.TreeHasher.parent_cvs (dummyTreeHasher 0#u8) children out = fail .panic
  unfold throughput.TreeHasher.parent_cvs core.slice.Slice.first core.num.nonzero.NonZero.get
    throughput.TreeHasher.turn_if
  have hcl : children.len = 32#usize := by apply UScalar.eq_of_val_eq; simp [children, mkSlice, Slice.len]
  have hol : out.len = 16#usize := by apply UScalar.eq_of_val_eq; simp [out, mkSlice, Slice.len]
  have hrem := usize_rem_eq 32#usize 2#usize 0#usize (by decide) rfl
  have hdiv := usize_div_eq 32#usize 2#usize 16#usize (by decide) rfl
  have hhead : children.val.head? = some { value := zero32, place := 72057594037927936#u64 } := by
    simp [children, mkSlice]; refine ⟨0, by decide, rfl⟩
  have hiter : core.slice.Slice.iter children = ok ⟨children, 0⟩ := rfl
  have henum : core_api.core.iter.traits.iterator.Iterator.enumerate.trait_default
      (Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter throughput.Cv) ⟨children, 0⟩ =
      ok ⟨⟨children, 0⟩, 0#usize⟩ := rfl
  have hturn : CoreHost.tree_turn_if (dummyTreeHasher 0#u8) false = fail .panic := rfl
  dsimp only
  rw [hcl, hol]
  simp only [hturn, hrem, hdiv, hhead, hiter, henum, hloop0, bind_ok, Std.lift, decide_false,
             show (72057594037927936#u64 &&& 1#u64) = 0#u64 by decide,
             show ¬ ((32#usize : Usize) > 32#usize) by decide,
             ↓reduceIte, bind_fail]
""",
    'throughput_hash_many_zero_flags': """
theorem refutes :
    letI : CoreHost := mkHost
      (domain_from_mode := fun _ => ok (dummyDomain 1#u8))
      (hash_serial_on := fun _ _ flg _ => if flg = 1#u8 then ok one32 else ok zero32)
    let p : block.Batch := { bytes := mkSlice (List.replicate 64 0#u8) (by decide), message_len := 64#usize, slot := 64#usize }
    let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
    ∃ out', throughput.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared (.Keyed zero32) p out = ok out' ∧
      out'.val[0]? ≠ some one32 := by
  letI : CoreHost := mkHost
    (domain_from_mode := fun _ => ok (dummyDomain 1#u8))
    (hash_serial_on := fun _ _ flg _ => if flg = 1#u8 then ok one32 else ok zero32)
  dsimp only
  apply Exists.intro (mkSlice [zero32] (by decide))
  refine ⟨?_, by simp [mkSlice]; decide⟩
  unfold throughput.hash_many core.mem.maybe_uninit.MaybeUninit.uninit
    Mode.key Mode.key_and_flags domain.Domain.from_mode domain.Domain.impl.key domain.Domain.impl.flags
    block.Batch.Insts.Blake3_servil_coreBlockPrepared block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch
    hash_many_serial hash_many_serial_from platform.Platform.detect
    many.sme2_sized platform.Sme2Turn.take platform.Sme2Turn.impl.platform
    many.hash_many_on many.assert_slots many.slot_len
    core.option.Option.expect ofOption
    trace.ran hash_serial_on Hash.as_bytes
    core.slice.index.Slice.index core.slice.index.SliceIndexRangeToUsizeSlice
    core.slice.index.SliceIndexRangeToUsizeSlice.index
    BLOCK_LEN
  have hcmul : Usize.checked_mul 64#usize 1#usize = some 64#usize := by
    unfold Usize.checked_mul core.num.checked_mul_UScalar
    change Option.ofResult ((64#usize : Usize) * 1#usize) = some 64#usize
    rw [usize_mul_eq 64#usize 1#usize 64#usize (by decide) rfl]; rfl
  have hplen : (mkSlice (List.replicate 64 0#u8) (by decide)).len = 64#usize := by
    apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
  have holen : (mkSlice [one32] (by decide)).len = 1#usize := by
    apply UScalar.eq_of_val_eq; simp [mkSlice, Slice.len]
  have hnext64 : core.num.Usize.checked_next_multiple_of 64#usize 64#usize = ok (some 64#usize) :=
    checked_next_multiple_64 64#usize (Or.inr rfl)
  have hmax64 : core.cmp.impls.OrdUsize.max 64#usize 64#usize = 64#usize := by unfold core.cmp.impls.OrdUsize.max; decide
  have hrem0 : (64#usize : Usize) % 64#usize = ok 0#usize := usize_rem_eq 64#usize 64#usize 0#usize (by decide) rfl
  have hdom : CoreHost.domain_from_mode (.Keyed zero32) = ok (dummyDomain 1#u8) := rfl
  have hdet : CoreHost.detect = ok .NEON := rfl
  have hsme : CoreHost.many_sme2_sized 64#usize 64#usize 1#usize = ok false := rfl
  have htake : CoreHost.sme2_take .NEON false = ok { platform := .NEON, held := false } := rfl
  have hsme_p : CoreHost.sme2_platform { platform := .NEON, held := false } = ok .NEON := rfl
  have hser : ∀ s, CoreHost.hash_serial_on s zeroKey 0#u8 .NEON = ok zero32 := fun _ => by
    change (if (0#u8 : U8) = 1#u8 then ok one32 else ok zero32) = ok zero32; simp
  have hpeq : core.option.Option.Insts.CoreCmpPartialEqOption.eq core.cmp.PartialEqUsize (some 64#usize) (some 64#usize) = ok true := by
    simp [core.option.Option.Insts.CoreCmpPartialEqOption.eq]
  have hfm := first_mut_cons (mkSlice [one32] (by decide)) one32 [] (by simp [mkSlice])
  have h64_le : (64#usize : Usize).val ≤ (mkSlice (List.replicate 64 0#u8) (by decide)).length := by simp [mkSlice]
  rw [holen, hfm]
  simp only [hdom, hdet, hsme, htake, hsme_p, dummyDomain, hplen, hcmul, hnext64, hmax64, hrem0, hpeq, h64_le,
             Std.lift, bind_ok, block.Batch.impl.bytes, block.Batch.impl.message_len, block.Batch.impl.slot,
             core.mem.maybe_uninit.MaybeUninit.write,
             show (1#usize : Usize) ≤ 1#usize by decide,
             show ¬ ((1#usize : Usize) ≥ 2#usize) by decide, ↓reduceIte]
  exact (bind_ok ((zeroKey, 1#u8), some zeroKey) _).trans <|
    (congrArg (fun x => Bind.bind x _) (hser _)).trans (bind_ok zero32 _)
""",
    'throughput_hash_each_zero_flags': """
theorem refutes :
    letI : CoreHost := mkHost
      (domain_from_mode := fun _ => ok (dummyDomain 1#u8))
      (each_hash_each_on := fun _ _ _ flg _ _ _ _ =>
        if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
    let items : Slice block.Blocks := mkSlice [{ ptr := .mkDangling, len := 0#usize, _borrow := () }] (by decide)
    let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
    each.hash_each (.Keyed zero32) items out ≠ ok (mkSlice [one32] (by decide)) := by
  letI : CoreHost := mkHost
    (domain_from_mode := fun _ => ok (dummyDomain 1#u8))
    (each_hash_each_on := fun _ _ _ flg _ _ _ _ =>
      if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
  dsimp only
  let items : Slice block.Blocks := mkSlice [{ ptr := .mkDangling, len := 0#usize, _borrow := () }] (by decide)
  let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
  have hres : each.hash_each (.Keyed zero32) items out = ok (mkSlice [zero32] (by decide)) := by
    unfold each.hash_each core.mem.maybe_uninit.MaybeUninit.uninit
      Mode.key Mode.key_and_flags domain.Domain.from_mode domain.Domain.impl.key domain.Domain.impl.flags
      platform.Platform.detect each.hash_each_on
    have hl1 : items.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [items, mkSlice, Slice.len]
    have hl2 : out.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [out, mkSlice, Slice.len]
    have hdom : CoreHost.domain_from_mode (.Keyed zero32) = ok (dummyDomain 1#u8) := rfl
    have hdet : CoreHost.detect = ok .NEON := rfl
    have heo : CoreHost.each_hash_each_on block.Blocks.Insts.Blake3_servil_coreEachItem
        each.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash
        zeroKey 0#u8 items out .NEON (.NEON, zeroKey, 1#u8) = ok (mkSlice [zero32] (by decide)) := by
      change (if (0#u8 : U8) = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide))) = _
      simp
    dsimp only
    rw [hl1, hl2]
    simp only [hdom, hdet, dummyDomain, core.mem.maybe_uninit.MaybeUninit.write,
               bind_ok, ↓reduceIte]
    show (do let ((key, flags), _) ← ok ((zeroKey, 1#u8), some zeroKey); CoreHost.each_hash_each_on _ _ key 0#u8 items out platform.Platform.NEON (platform.Platform.NEON, key, flags)) = _
    exact (bind_ok ((zeroKey, 1#u8), some zeroKey) _).trans heo
  change each.hash_each (.Keyed zero32) items out ≠ ok out
  rw [hres]
  apply ok_ne_ok
  intro h
  have hv := congrArg (fun s : Slice (Array U8 32#usize) => s.val) h
  simp [out, mkSlice] at hv
  exact absurd hv (by decide)
""",
    'throughput_hash_each_slices_zero_flags': """
theorem refutes :
    letI : CoreHost := mkHost
      (domain_from_mode := fun _ => ok (dummyDomain 1#u8))
      (each_hash_each_on := fun _ _ _ flg _ _ _ _ =>
        if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
    let items : Slice (Slice U8) := mkSlice [mkSlice [] (by decide)] (by decide)
    let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
    each.hash_each_slices (.Keyed zero32) items out ≠ ok (mkSlice [one32] (by decide)) := by
  letI : CoreHost := mkHost
    (domain_from_mode := fun _ => ok (dummyDomain 1#u8))
    (each_hash_each_on := fun _ _ _ flg _ _ _ _ =>
      if flg = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide)))
  dsimp only
  let items : Slice (Slice U8) := mkSlice [mkSlice [] (by decide)] (by decide)
  let out : Slice (Array U8 32#usize) := mkSlice [one32] (by decide)
  have hres : each.hash_each_slices (.Keyed zero32) items out = ok (mkSlice [zero32] (by decide)) := by
    unfold each.hash_each_slices core.mem.maybe_uninit.MaybeUninit.uninit
      Mode.key Mode.key_and_flags domain.Domain.from_mode domain.Domain.impl.key domain.Domain.impl.flags
      platform.Platform.detect each.hash_each_on
    have hl1 : items.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [items, mkSlice, Slice.len]
    have hl2 : out.len = 1#usize := by apply UScalar.eq_of_val_eq; simp [out, mkSlice, Slice.len]
    have hdom : CoreHost.domain_from_mode (.Keyed zero32) = ok (dummyDomain 1#u8) := rfl
    have hdet : CoreHost.detect = ok .NEON := rfl
    have heo : CoreHost.each_hash_each_on Shared0SliceU8.Insts.Blake3_servil_coreEachItem
        each.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash
        zeroKey 0#u8 items out .NEON (zeroKey, 1#u8, .NEON) = ok (mkSlice [zero32] (by decide)) := by
      change (if (0#u8 : U8) = 1#u8 then ok (mkSlice [one32] (by decide)) else ok (mkSlice [zero32] (by decide))) = _
      simp
    dsimp only
    rw [hl1, hl2]
    simp only [hdom, hdet, dummyDomain, core.mem.maybe_uninit.MaybeUninit.write,
               bind_ok, ↓reduceIte]
    show (do let ((key, flags), _) ← ok ((zeroKey, 1#u8), some zeroKey); CoreHost.each_hash_each_on _ _ key 0#u8 items out platform.Platform.NEON (key, flags, platform.Platform.NEON)) = _
    exact (bind_ok ((zeroKey, 1#u8), some zeroKey) _).trans heo
  change each.hash_each_slices (.Keyed zero32) items out ≠ ok out
  rw [hres]
  apply ok_ne_ok
  intro h
  have hv := congrArg (fun s : Slice (Array U8 32#usize) => s.val) h
  simp [out, mkSlice] at hv
  exact absurd hv (by decide)
""",
    'throughput_update_each_drop_pieces': """
theorem refutes :
    letI : CoreHost := mkHost
    let hashers : Slice incremental.Hasher := mkSlice [] (by decide)
    let pieces : Slice (Usize × Slice U8) := mkSlice [(0#usize, mkSlice [] (by decide))] (by decide)
    each.update_each hashers pieces ≠ fail .panic := by
  letI : CoreHost := mkHost
  dsimp only
  have hok : each.update_each (mkSlice [] (by decide)) (mkSlice [(0#usize, mkSlice [] (by decide))] (by decide)) =
      ok (mkSlice [] (by decide)) := by
    unfold each.update_each each.update_turn each.update_turn_checked
    simp only [Std.lift, bind_ok]
    rw [each.check_piece_indices.eq_def]
    have hle : (Array.to_slice (Std.Array.empty (Usize × Slice U8))).len ≤ each.PIECES_LINEAR_LIMIT := by
      unfold each.PIECES_LINEAR_LIMIT; simp [Array.to_slice, Std.Array.empty, Slice.len]
    simp only [hle, ↓reduceIte]
    rw [each.check_piece_indices_tco.eq_def]
    rw [split_first_nil _ (by simp [Array.to_slice, Std.Array.empty]), bind_ok]
    have hupd : CoreHost.each_update_turn_checked (mkSlice [] (by decide))
        (Array.to_slice (Std.Array.empty (Usize × Slice U8))) = ok (mkSlice [] (by decide)) := rfl
    simp only [hupd, bind_ok]
  rw [hok]
  exact ok_ne_fail
""",
    'throughput_update_each_skip_oob_check': """
private theorem hchk_oob :
    each.check_piece_indices (mkSlice [(0#usize, mkSlice [] (by decide))] (by decide)) 0#usize = ok () := by
  let pieces : Slice (Usize × Slice U8) := mkSlice [(0#usize, mkSlice [] (by decide))] (by decide)
  change each.check_piece_indices pieces 0#usize = ok ()
  rw [each.check_piece_indices.eq_def]
  have hle : pieces.len ≤ each.PIECES_LINEAR_LIMIT := by
    unfold each.PIECES_LINEAR_LIMIT pieces mkSlice; simp [Slice.len]
  simp only [hle, ↓reduceIte]
  rw [each.check_piece_indices_tco.eq_def]
  rw [split_first_cons pieces (0#usize, mkSlice [] (by decide)) [] (by simp [pieces, mkSlice]), bind_ok]
  have hstep : (let p : (Usize × Slice U8) × Slice (Usize × Slice U8) :=
        ((0#usize, mkSlice [] (by decide)), Slice.from [] (le_usize_max (by decide)))
      let ((i, _), rest) := p
      if i ≤ 0#usize then each.check_piece_indices_tco rest 0#usize
      else do
        let a ← core.fmt.rt.Argument.new_display Usize.Insts.CoreFmtDisplay i
        let a1 ← core.fmt.rt.Argument.new_display Usize.Insts.CoreFmtDisplay 0#usize
        let _ ← core.fmt.Arguments.new (Array.make 57#usize (have y := have y := have y := have y := [101#u8, 114#u8, 115#u8, 0#u8]; 104#u8 :: 97#u8 :: 115#u8 :: 104#u8 :: y; 102#u8 :: 111#u8 :: 114#u8 :: 32#u8 :: 192#u8 :: 8#u8 :: 32#u8 :: y; have y := 98#u8 :: 111#u8 :: 117#u8 :: 110#u8 :: 100#u8 :: 115#u8 :: 32#u8 :: y; 111#u8 :: 117#u8 :: 116#u8 :: 32#u8 :: 111#u8 :: 102#u8 :: 32#u8 :: y; 24#u8 :: 117#u8 :: 112#u8 :: 100#u8 :: 97#u8 :: 116#u8 :: 101#u8 :: 95#u8 :: 101#u8 :: 97#u8 :: 99#u8 :: 104#u8 :: 32#u8 :: 112#u8 :: 105#u8 :: 101#u8 :: 99#u8 :: 101#u8 :: 32#u8 :: 105#u8 :: 110#u8 :: 100#u8 :: 101#u8 :: 120#u8 :: 32#u8 :: 192#u8 :: 1#u8 :: 32#u8 :: y)) (Array.make 2#usize [a, a1])
        fail .panic) = ok () := by
    dsimp only
    rw [ite_eq_left_iff.mpr (fun hn => absurd (by decide : (0#usize : Usize) ≤ 0#usize) hn)]
    rw [each.check_piece_indices_tco.eq_def]
    rw [split_first_nil _ (by simp), bind_ok]
  exact hstep

theorem refutes :
    letI : CoreHost := mkHost
    let hashers : Slice incremental.Hasher := mkSlice [] (by decide)
    let pieces : Slice (Usize × Slice U8) := mkSlice [(0#usize, mkSlice [] (by decide))] (by decide)
    each.update_each hashers pieces ≠ fail .panic := by
  letI : CoreHost := mkHost
  dsimp only
  let hashers : Slice incremental.Hasher := mkSlice [] (by decide)
  let pieces : Slice (Usize × Slice U8) := mkSlice [(0#usize, mkSlice [] (by decide))] (by decide)
  have hhl : hashers.len = 0#usize := by apply UScalar.eq_of_val_eq; simp [hashers, mkSlice, Slice.len]
  have hok : each.update_each hashers pieces = ok hashers := by
    unfold each.update_each each.update_turn each.update_turn_checked
    dsimp only
    rw [hhl, hchk_oob, bind_ok]
    rfl
  change each.update_each hashers pieces ≠ fail .panic
  rw [hok]
  exact ok_ne_fail
""",
    'throughput_finalize_each_skip_reset': """
theorem refutes :
    let h1 : incremental.Hasher :=
      { dummyHasher with core := { dummyHasher.core with chunk_state :=
        { dummyHasher.core.chunk_state with chunk_counter := 1#u64 } } }
    letI : CoreHost := mkHost (hasher_reset := fun h =>
      ok { h with core := { h.core with chunk_state :=
        { h.core.chunk_state with chunk_counter := 0#u64 } } })
    let hs : Slice incremental.Hasher := mkSlice [h1] (by decide)
    let out : Slice (Array U8 32#usize) := mkSlice [zero32] (by decide)
    ∃ hs' out', each.finalize_each idBorrowMut hs out = ok (hs', out') ∧
      (hs'.val[0]?).map (fun h => h.core.chunk_state.chunk_counter) ≠ some 0#u64 := by
  let h1 : incremental.Hasher :=
    { dummyHasher with core := { dummyHasher.core with chunk_state :=
      { dummyHasher.core.chunk_state with chunk_counter := 1#u64 } } }
  letI : CoreHost := mkHost (hasher_reset := fun h =>
    ok { h with core := { h.core with chunk_state :=
      { h.core.chunk_state with chunk_counter := 0#u64 } } })
  dsimp only
  have hl1 : (Slice.from [h1] (le_usize_max (by decide))).len = 1#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len]
  have hl2 : (Slice.from [zero32] (le_usize_max (by decide))).len = 1#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len]
  have htr : CoreHost.hasher_take_root_hash h1 = ok (zero32, h1) := rfl
  have him : Slice.index_mut_usize (mkSlice [h1] (by decide)) 0#usize =
      ok (h1, (mkSlice [h1] (by decide)).set 0#usize) := by
    unfold Slice.index_mut_usize Slice.index_usize mkSlice
    simp only [Slice.getElem?_Usize_eq, Slice.from_val, show (0#usize : Usize).val = 0 from rfl,
               List.getElem?_cons_zero]
    exact bind_ok h1 _
  have hupd : Slice.update (mkSlice [zero32] (by decide)) 0#usize zero32 =
      ok (Slice.from ([zero32].set 0 zero32) (by simp [le_usize_max (show 1 ≤ 65535 by decide)])) := by
    unfold Slice.update mkSlice
    simp only [Slice.from_val, show (0#usize : Usize).val = 0 from rfl,
               List.getElem?_cons_zero]
  have hok : each.finalize_each idBorrowMut (mkSlice [h1] (by decide)) (mkSlice [zero32] (by decide)) =
      ok ((mkSlice [h1] (by decide)).set 0#usize h1,
          Slice.from ([zero32].set 0 zero32) (by simp [le_usize_max (show 1 ≤ 65535 by decide)])) := by
    unfold each.finalize_each core.slice.Slice.is_empty
      idBorrowMut incremental.Hasher.take_root_hash Hash.as_bytes
    dsimp only
    rw [show (mkSlice [h1] (by decide)).len = 1#usize from hl1,
        show (mkSlice [zero32] (by decide)).len = 1#usize from hl2]
    have hdec : decide ((mkSlice [h1] (by decide)).length = 0) = false := by simp [mkSlice]
    rw [hdec]
    simp only [Bool.false_eq_true, ↓reduceIte, him, bind_ok]
    exact (congrArg (fun x => Bind.bind x _) htr).trans <| (bind_ok (zero32, h1) _).trans <|
      (congrArg (fun x => Bind.bind x _) hupd).trans (bind_ok _ _)
  refine ⟨_, _, hok, ?_⟩
  simp [mkSlice, Slice.set, h1]
""",
    'throughput_finalize_each_windows_drop_tail': """
theorem refutes :
    letI : CoreHost := mkHost (each_finalize_each_one_window := fun _ hc oc =>
      ok (hc, Slice.from (List.replicate oc.val.length one32) (by simp [oc.property])))
    let hs127 : Slice incremental.Hasher := mkSlice (List.replicate 127 dummyHasher) (by decide)
    let out127 : Slice (Array U8 32#usize) := mkSlice (List.replicate 127 zero32) (by decide)
    let hs129 : Slice incremental.Hasher := mkSlice (List.replicate 129 dummyHasher) (by decide)
    let out129 : Slice (Array U8 32#usize) := mkSlice (List.replicate 129 zero32) (by decide)
    (∃ hs' out', each.finalize_each idBorrowMut hs127 out127 = ok (hs', out') ∧ out'.val[0]? ≠ some one32) ∧
    (∃ hs' out', each.finalize_each idBorrowMut hs129 out129 = ok (hs', out') ∧ out'.val[128]? ≠ some one32) := by
  letI : CoreHost := mkHost (each_finalize_each_one_window := fun _ hc oc =>
    ok (hc, Slice.from (List.replicate oc.val.length one32) (by simp [oc.property])))
  dsimp only
  let hs127 : Slice incremental.Hasher := mkSlice (List.replicate 127 dummyHasher) (by decide)
  let out127 : Slice (Array U8 32#usize) := mkSlice (List.replicate 127 zero32) (by decide)
  let hs129 : Slice incremental.Hasher := mkSlice (List.replicate 129 dummyHasher) (by decide)
  let out129 : Slice (Array U8 32#usize) := mkSlice (List.replicate 129 zero32) (by decide)
  have ha0 := usize_add_eq 0#usize 128#usize 128#usize (by decide) rfl
  have hwa0 := usize_wadd_eq 0#usize 128#usize 128#usize (by decide) rfl
  have ha128 := usize_add_eq 128#usize 128#usize 256#usize (by decide) rfl
  have hwa128 := usize_wadd_eq 128#usize 128#usize 256#usize (by decide) rfl
  have hsub129 := usize_sub_eq 129#usize 0#usize 129#usize (by decide) rfl
  have hwsub129 := usize_wsub_eq 129#usize 0#usize 129#usize (by decide) rfl
  constructor
  · refine ⟨hs127, out127, ?_, by simp [out127, mkSlice]; decide⟩
    have h127 : hs127.len = 127#usize ∧ out127.len = 127#usize := by
      constructor <;> (apply UScalar.eq_of_val_eq; simp [hs127, out127, mkSlice, Slice.len])
    have hne127 : hs127.length ≠ 0 := by simp [hs127, mkSlice]
    change each.finalize_each idBorrowMut hs127 out127 = ok (hs127, out127)
    unfold each.finalize_each core.slice.Slice.is_empty each.finalize_each_windows
      each.finalize_each_windows_loop
    simp only [h127.1, h127.2, hne127, show ¬ ((127#usize : Usize) = 1#usize) by decide,
               decide_false, Bool.false_eq_true, bind_ok, ↓reduceIte]
    rw [Aeneas.Std.loop.eq_def]
    unfold each.finalize_each_windows_loop.body output_common.FINALIZE_BATCH
    simp only [h127.1, ha0, Std.lift, bind_ok, show ¬ ((128#usize : Usize) ≤ 127#usize) by decide, ↓reduceIte]
  · let out129' : Slice (Array U8 32#usize) :=
      out129.setSlice! 0 (List.replicate 128 one32)
    refine ⟨hs129.setSlice! 0 (List.replicate 128 dummyHasher), out129', ?_, by simp [out129', out129, mkSlice, Slice.setSlice!]; decide⟩
    have h129 : hs129.len = 129#usize ∧ out129.len = 129#usize := by
      constructor <;> (apply UScalar.eq_of_val_eq; simp [hs129, out129, mkSlice, Slice.len])
    have hne129 : hs129.length ≠ 0 := by simp [hs129, mkSlice]
    change each.finalize_each idBorrowMut hs129 out129 = ok (hs129.setSlice! 0 (List.replicate 128 dummyHasher), out129')
    unfold each.finalize_each core.slice.Slice.is_empty each.finalize_each_windows
      each.finalize_each_windows_loop
    simp only [h129.1, h129.2, hne129, ↓reduceIte, show ¬ ((129#usize : Usize) = 1#usize) by decide,
               decide_false, Bool.false_eq_true, bind_ok]
    rw [Aeneas.Std.loop.eq_def]
    have hb1 : each.finalize_each_windows_loop.body idBorrowMut hs129 out129 0#usize =
        ok (.cont (hs129.setSlice! 0 (List.replicate 128 dummyHasher), out129', 128#usize)) := by
      unfold each.finalize_each_windows_loop.body output_common.FINALIZE_BATCH
        core.slice.index.Slice.index_mut core.slice.index.SliceIndexRangeUsizeSlice
        core.slice.index.SliceIndexRangeUsizeSlice.index_mut each.finalize_each_one_window
      have hmin : core.cmp.impls.OrdUsize.min 129#usize 128#usize = 128#usize := by
        unfold core.cmp.impls.OrdUsize.min; decide
      have hwin : ∀ (hc : Slice incremental.Hasher) (oc : Slice (Array U8 32#usize)),
          CoreHost.each_finalize_each_one_window idBorrowMut hc oc =
            ok (hc, Slice.from (List.replicate oc.val.length one32) (by simp [oc.property])) := fun _ _ => rfl
      simp only [hwin, h129.1, ha0, hsub129, hmin,
                 show (128#usize : Usize) ≤ 129#usize by decide,
                 show (0#usize : Usize) ≤ 128#usize by decide,
                 show (128#usize : Usize).val ≤ hs129.length by simp [hs129, mkSlice],
                 show (128#usize : Usize).val ≤ out129.length by simp [out129, mkSlice],
                 ↓reduceIte, and_self, Std.lift, bind_ok, List.slice]
      simp only [out129']
      apply congrArg ok
      apply congrArg ControlFlow.cont
      refine Prod.ext ?_ (Prod.ext ?_ rfl)
      · dsimp only; apply Slice.ext; simp [Slice.setSlice!, hs129, mkSlice]
      · dsimp only; apply Slice.ext; simp [Slice.setSlice!, out129, mkSlice]
    rw [hb1, bind_ok]
    show Aeneas.Std.loop (fun x => each.finalize_each_windows_loop.body idBorrowMut x.1 x.2.1 x.2.2)
      (hs129.setSlice! 0 (List.replicate 128 dummyHasher), out129', 128#usize) = _
    rw [Aeneas.Std.loop.eq_def]
    unfold each.finalize_each_windows_loop.body output_common.FINALIZE_BATCH
    have hlen_set : (hs129.setSlice! 0 (List.replicate 128 dummyHasher)).len = 129#usize := by
      apply UScalar.eq_of_val_eq; simp [Slice.len, Slice.setSlice!, hs129, mkSlice]
    simp only [hlen_set, ha128, Std.lift, bind_ok,
               show ¬ ((256#usize : Usize) ≤ 129#usize) by decide, ↓reduceIte]
""",
    'compressor_new_force_neon': """
theorem refutes :
    letI : CoreHost := mkHost (detect := ok .SME2)
    ∃ c : throughput.Compressor, throughput.Compressor.new .Plain = ok c ∧ c.platform ≠ .SME2 := by
  letI : CoreHost := mkHost (detect := ok .SME2)
  apply Exists.intro { domain := dummyDomain 1#u8, platform := .NEON }
  constructor
  · unfold throughput.Compressor.new platform.Platform.detect domain.Domain.from_mode
    have hdet : CoreHost.detect = ok .SME2 := rfl
    have hdom : CoreHost.domain_from_mode .Plain = ok (dummyDomain 1#u8) := rfl
    simp only [hdet, hdom, bind_ok]
  · intro h; cases h
""",
    'compressor_on_this_core_noop': """
theorem refutes :
    letI : CoreHost := mkHost
    let c : throughput.Compressor := { domain := dummyDomain 0#u8, platform := .SME2 }
    ∃ c' : throughput.Compressor, throughput.Compressor.on_this_core c = ok c' ∧ c'.platform ≠ .NEON := by
  letI : CoreHost := mkHost
  dsimp only
  apply Exists.intro _
  constructor
  · unfold throughput.Compressor.on_this_core
    rfl
  · intro h; cases h
""",
    'to_own_core_keeps_sme2': """
theorem refutes :
    letI : CoreHost := mkHost
    let c : throughput.Compressor := { domain := dummyDomain 0#u8, platform := .SME2 }
    ∃ c' : throughput.Compressor, throughput.Compressor.on_this_core c = ok c' ∧ c'.platform ≠ .NEON := by
  letI : CoreHost := mkHost
  dsimp only
  apply Exists.intro { domain := dummyDomain 0#u8, platform := .SME2 }
  constructor
  · unfold throughput.Compressor.on_this_core platform.Platform.to_own_core
    simp only [bind_ok, ↓reduceIte]
  · intro h; cases h
""",
})


def render_witness(name: str) -> str:
    body = WITNESSES.get(name)
    if body is None:
        raise RuntimeError(f'core_complete_witnesses: missing refutation witness for {name!r}')
    return (
        WITNESS_PREAMBLE
        + body
        + '\nend CoreCompleteWitness\n#print axioms CoreCompleteWitness.refutes\n'
    )


def render_witness_host_compat_proof() -> str:
    """Permanent Lean 4 theorems proving that all 6 custom conditional witness
    hosts (including their discriminating overrides) satisfy the exact exported
    theorem premises in `Signatures.lean` (`output_reader_fill_exact`,
    `tree_hasher_hash_slices_exact`, `tree_hasher_parent_cvs_exact`,
    `throughput_finalize_each_one`, and `throughput_finalize_each_many`) with
    standard axioms only."""
    return (
        WITNESS_PREAMBLE
        + """
theorem xofCompat :
    letI : CoreHost := mkHost (xof_many := fun _ _ _ _ _ flg s =>
      if flg = 8#u8 then ok (Slice.from (List.replicate s.val.length 0#u8) (by simp [s.property]))
      else fail .panic)
    (∀ o, CoreHost.root_output_block o = ok zero64) ∧
    (∀ plat cv block blen ctr out,
      ∃ out', CoreHost.xof_many plat cv block blen ctr (0#u8 ||| 8#u8) out = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ i (hi : i < out'.val.length), out'.val[i] = 0#u8) := by
  letI : CoreHost := mkHost (xof_many := fun _ _ _ _ _ flg s =>
    if flg = 8#u8 then ok (Slice.from (List.replicate s.val.length 0#u8) (by simp [s.property]))
    else fail .panic)
  refine ⟨fun _ => rfl, fun _ _ _ _ _ out => ?_⟩
  refine ⟨Slice.from (List.replicate out.val.length 0#u8) (by simp [out.property]), ?_, by simp, fun i hi => by simp⟩
  change (if (0#u8 ||| 8#u8) = 8#u8 then _ else fail .panic) = _
  simp [show (0#u8 ||| 8#u8) = 8#u8 by decide]

theorem sliceCompat :
    letI : CoreHost := mkHost
      (tree_hash := fun _ s => ok (if s.val.isEmpty then zero32 else one32))
      (hasher_update := fun h s => ok (
        { h with core := { h.core with chunk_state :=
          { h.core.chunk_state with buf_len := if s.val.isEmpty then h.core.chunk_state.buf_len else 1#u8 } } },
        fun x => x))
      (hasher_finalize := fun h => ok (if h.core.chunk_state.buf_len = 0#u8 then zero32 else one32))
    let HRel : List U8 → incremental.Hasher → Prop :=
      fun acc h => h.core.chunk_state.buf_len = if acc.isEmpty then 0#u8 else 1#u8
    let spec : List U8 → Array U8 32#usize :=
      fun bs => if bs.isEmpty then zero32 else one32
    (∀ th s, CoreHost.tree_hash th s = ok (spec s.val)) ∧
    (∀ th, ∃ h0, CoreHost.tree_hasher th = ok h0 ∧ HRel [] h0) ∧
    (∀ acc h s, HRel acc h →
      ∃ h1 back, CoreHost.hasher_update h s = ok (h1, back) ∧ HRel (acc ++ s.val) (back h1)) ∧
    (∀ acc h, HRel acc h → CoreHost.hasher_finalize h = ok (spec acc)) := by
  letI : CoreHost := mkHost
    (tree_hash := fun _ s => ok (if s.val.isEmpty then zero32 else one32))
    (hasher_update := fun h s => ok (
      { h with core := { h.core with chunk_state :=
        { h.core.chunk_state with buf_len := if s.val.isEmpty then h.core.chunk_state.buf_len else 1#u8 } } },
      fun x => x))
    (hasher_finalize := fun h => ok (if h.core.chunk_state.buf_len = 0#u8 then zero32 else one32))
  refine ⟨fun _ _ => rfl, fun _ => ⟨dummyHasher, rfl, rfl⟩, ?_, ?_⟩
  · intro acc h s hrel
    refine ⟨_, fun x => x, rfl, ?_⟩
    cases hs : s.val.isEmpty with
    | true =>
      have hs' : s.val = [] := List.isEmpty_iff.mp hs
      simpa [hs, hs'] using hrel
    | false =>
      have hne : (acc ++ s.val).isEmpty = false := by simp [List.isEmpty_append, hs]
      simp [hne]
  · intro acc h hrel
    change ok (if h.core.chunk_state.buf_len = 0#u8 then zero32 else one32) =
      ok (if acc.isEmpty then zero32 else one32)
    cases ha : acc.isEmpty <;> simp [hrel, ha]

theorem bareCompat :
    letI : CoreHost := mkHost
    (∀ th want, ∃ turn, CoreHost.tree_turn_if th want = ok turn ∧ CoreHost.sme2_platform turn = ok th.platform) ∧
    (∀ th plat vals pbuf,
      ∃ pbuf', CoreHost.tree_bare_parent_cvs_on th plat vals pbuf = ok pbuf' ∧
        pbuf'.val.length = pbuf.val.length ∧
        ∀ j (hj : j < pbuf'.val.length), pbuf'.val[j]'hj = zero32) := by
  letI : CoreHost := mkHost
  refine ⟨fun th _ => ⟨{ platform := th.platform, held := false }, rfl, rfl⟩,
    fun _ _ _ pbuf => ⟨Slice.from (List.replicate pbuf.val.length zero32) (by simp [pbuf.property]), rfl, by simp, fun j hj => by simp⟩⟩

theorem thresholdCompat :
    letI : CoreHost := mkHost (tree_turn_if := fun th b =>
      if b then ok { platform := th.platform, held := false } else fail .panic)
    (∀ th, ∃ turn, CoreHost.tree_turn_if th true = ok turn ∧ CoreHost.sme2_platform turn = ok th.platform) ∧
    (∀ th plat vals pbuf,
      ∃ pbuf', CoreHost.tree_bare_parent_cvs_on th plat vals pbuf = ok pbuf' ∧
        pbuf'.val.length = pbuf.val.length ∧
        ∀ j (hj : j < pbuf'.val.length), pbuf'.val[j]'hj = zero32) := by
  letI : CoreHost := mkHost (tree_turn_if := fun th b =>
    if b then ok { platform := th.platform, held := false } else fail .panic)
  refine ⟨fun th => ⟨{ platform := th.platform, held := false }, rfl, rfl⟩,
    fun _ _ _ pbuf => ⟨Slice.from (List.replicate pbuf.val.length zero32) (by simp [pbuf.property]), rfl, by simp, fun j hj => by simp⟩⟩

theorem resetCompat :
    letI : CoreHost := mkHost (hasher_reset := fun h =>
      ok { h with core := { h.core with chunk_state :=
        { h.core.chunk_state with chunk_counter := 0#u64 } } })
    (∀ h, CoreHost.hasher_take_root_hash h = ok (zero32, h)) ∧
    (∀ h, ∃ h', CoreHost.hasher_reset h = ok h' ∧ h'.core.chunk_state.chunk_counter = 0#u64) := by
  letI : CoreHost := mkHost (hasher_reset := fun h =>
    ok { h with core := { h.core with chunk_state :=
      { h.core.chunk_state with chunk_counter := 0#u64 } } })
  exact ⟨fun _ => rfl, fun h => ⟨_, rfl, rfl⟩⟩

theorem windowCompat :
    letI : CoreHost := mkHost (each_finalize_each_one_window := fun _ hc oc =>
      ok (hc, Slice.from (List.replicate oc.val.length one32) (by simp [oc.property])))
    ∀ (hc : Slice incremental.Hasher) (oc : Slice (Array U8 32#usize)),
      hc.val.length = oc.val.length →
      ∃ hc' oc',
        CoreHost.each_finalize_each_one_window idBorrowMut hc oc = ok (hc', oc') ∧
        hc'.val.length = hc.val.length ∧ oc'.val.length = oc.val.length ∧
        (∀ k (hk : k < hc.val.length) (hk' : k < hc'.val.length), hc'.val[k]'hk' = hc.val[k]'hk) ∧
        (∀ k (hk : k < hc.val.length) (hk' : k < oc'.val.length), oc'.val[k]'hk' = one32) := by
  letI : CoreHost := mkHost (each_finalize_each_one_window := fun _ hc oc =>
    ok (hc, Slice.from (List.replicate oc.val.length one32) (by simp [oc.property])))
  intro hc oc hlen
  refine ⟨hc, Slice.from (List.replicate oc.val.length one32) (by simp [oc.property]),
    rfl, rfl, by simp, fun k hk hk' => rfl, fun k hk hk' => by simp⟩

end CoreCompleteWitness
#print axioms CoreCompleteWitness.xofCompat
#print axioms CoreCompleteWitness.sliceCompat
#print axioms CoreCompleteWitness.bareCompat
#print axioms CoreCompleteWitness.thresholdCompat
#print axioms CoreCompleteWitness.resetCompat
#print axioms CoreCompleteWitness.windowCompat
"""
    )

