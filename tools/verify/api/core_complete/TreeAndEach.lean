-- Formal verification of `TreeHasher::{hash_slices, hash_many, hash_each, parent_cvs}`
-- and `throughput::{hash_many, hash_each, update_each, finalize_each}`
-- in `blake3-servil-core` (`dev` and `release` profiles, zero axioms).
import Aeneas
import Api.Funs
import XofAndHasher
import BlockAndBatch

open Aeneas Aeneas.Std Result ControlFlow Error core_api

set_option linter.dupNamespace false
set_option linter.unusedVariables false
set_option linter.unusedSimpArgs false
set_option linter.style.whitespace false
set_option linter.style.setOption false
set_option linter.style.longLine false
set_option linter.concreteInstances false
set_option linter.unusedTactic false
set_option linter.unreachableTactic false
set_option maxHeartbeats 8000000
set_option maxRecDepth 16000

namespace CoreVerify

/-- Mathematical parent place: increments the 8-bit level header (`>> 56`) by 1 and halves
    the 56-bit index (`& ((1 << 56) - 1)`). -/
def parentPlaceNat (p : Nat) : Nat :=
  ((p / 2 ^ 56 + 1) * 2 ^ 56) + ((p % 2 ^ 56) / 2)

theorem parentPlaceNat_lt (p : Nat) (h : p / 2 ^ 56 < 255) :
    parentPlaceNat p < 2 ^ UScalarTy.U64.numBits := by
  unfold parentPlaceNat
  have hmod : p % 2 ^ 56 < 2 ^ 56 := Nat.mod_lt _ (by decide)
  have h64 : UScalarTy.U64.numBits = 64 := rfl
  rw [h64]; omega

private theorem m_ok_bind {α β : Type} (x : α) (f : α → Result β) :
    (@Bind.bind Result (@Monad.toBind Result instMonadResult) α β (ok x) f) = f x := by
  simp [Bind.bind, Monad.toBind, instMonadResult, bind_ok]
private theorem m_fail_bind {α β : Type} (e : Error) (f : α → Result β) :
    (@Bind.bind Result (@Monad.toBind Result instMonadResult) α β (fail e) f) = fail e := by
  simp [Bind.bind, Monad.toBind, instMonadResult, bind_fail]
private theorem lift_ok {α : Type} (x : α) : Std.lift x = ok x := rfl
private theorem uncurry_mk {α β γ : Type} (f : α → β → γ) (a : α) (b : β) :
    uncurry f (a, b) = f a b := rfl
private theorem ite_pos {α : Sort _} {c : Prop} [Decidable c] {a b : α} (h : c) :
    (if c then a else b) = a := by split; rfl; contradiction
private theorem ite_neg {α : Sort _} {c : Prop} [Decidable c] {a b : α} (h : ¬ c) :
    (if c then a else b) = b := by split; contradiction; rfl

theorem level_shift_56 : throughput.LEVEL_SHIFT = 56#u32 := by unfold throughput.LEVEL_SHIFT; rfl

theorem u64_shl_1_56_ok :
    (1#u64 : U64) <<< throughput.LEVEL_SHIFT = ok (UScalar.ofNatCore (2 ^ 56) (by decide)) := by
  rw [level_shift_56]
  change UScalar.shiftLeft_UScalar 1#u64 56#u32 = _
  unfold UScalar.shiftLeft_UScalar UScalar.shiftLeft
  have hlt : (56#u32 : U32).val < UScalarTy.U64.numBits := by decide
  rw [ite_pos hlt]
  congr 1

theorem index_mask_val :
    throughput.INDEX_MASK = ok (UScalar.ofNatCore (2 ^ 56 - 1) (by decide)) := by
  unfold throughput.INDEX_MASK
  rw [u64_shl_1_56_ok, bind_ok]
  have hsub := uscalar_sub_ok (UScalar.ofNatCore (2 ^ 56) (by decide) : U64) 1#u64 (by decide)
  rw [hsub]; congr 1

theorem u64_wshl_1_56_eq :
    U64.wrapping_shl 1#u64 throughput.LEVEL_SHIFT = UScalar.ofNatCore (2 ^ 56) (by decide) := by
  rw [level_shift_56]; decide

theorem nat_testBit_255 (k : Nat) (hk : k < 8) : Nat.testBit 255 k = true := by
  match k with
  | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 => decide
  | _ + 8 => omega

/-- Exact byte concatenation of a slice-of-slices `&[&[u8]]`. -/
def concatSlices (xs : List (Slice U8)) : List U8 :=
  (xs.map fun s => s.val).flatten

theorem concatSlices_nil : concatSlices [] = [] := rfl

theorem concatSlices_singleton (s : Slice U8) : concatSlices [s] = s.val := by
  simp [concatSlices]

theorem concatSlices_append (a b : List (Slice U8)) :
    concatSlices (a ++ b) = concatSlices a ++ concatSlices b := by
  simp [concatSlices]

theorem concatSlices_split (xs : List (Slice U8)) (k : Nat) :
    concatSlices xs = concatSlices (xs.take k) ++ concatSlices (xs.drop k) := by
  rw [← concatSlices_append, List.take_append_drop]

theorem chunk_len_1024 : CHUNK_LEN = 1024#usize := by unfold CHUNK_LEN; rfl
theorem chunk_len_val : CHUNK_LEN.val = 1024 := by rw [chunk_len_1024]; rfl

theorem slice_split_at_ok {T : Type _} (s : Slice T) (n : Usize) (hn : n.val ≤ s.val.length) :
    ∃ lo hi,
      core.slice.Slice.split_at s n = ok (lo, hi) ∧
      lo.val = s.val.take n.val ∧
      hi.val = s.val.drop n.val := by
  unfold core.slice.Slice.split_at
  have hle : n.val ≤ s.length := by simpa using hn
  simp only [hle, ↓reduceDIte]
  exact ⟨_, _, rfl, by simp [List.splitAt_eq], by simp [List.splitAt_eq]⟩

theorem checked_add_usize_eq (a b : Usize) :
    Usize.checked_add a b =
      if h : a.val + b.val ≤ UScalar.max .Usize then
        some (UScalar.ofNatCore (a.val + b.val) (lt_pow_of_le_max h))
      else none := by
  unfold Usize.checked_add core.num.checked_add_UScalar
  by_cases h : a.val + b.val ≤ UScalar.max .Usize
  · rw [uscalar_add_ok a b h]; simp [h, Option.ofResult]
  · have hfail : a + b = fail integerOverflow := by
      change UScalar.add a b = fail integerOverflow
      unfold UScalar.add UScalar.tryMk UScalar.tryMkOpt
      have hgt : ¬ (a.val + b.val < 2 ^ System.Platform.numBits) := by
        have hm : UScalar.max .Usize = 2 ^ System.Platform.numBits - 1 := by
          simp [UScalar.max, UScalar.cMax, Usize.numBits]
        omega
      simp [hgt]
    rw [hfail]; simp [h, Option.ofResult]

/-- Helper: `Slice.split_first` on empty / cons slices. -/
private theorem slice_split_first_nil {T : Type _} (s : Slice T) (h : s.val = []) :
    core.slice.Slice.split_first s = ok none := by
  unfold core.slice.Slice.split_first
  split
  · rfl
  · rename_i _ _ hc; rw [h] at hc; cases hc

private theorem slice_split_first_cons {T : Type _} (s : Slice T) (x : T) (xs : List T)
    (h : s.val = x :: xs) :
    ∃ rest : Slice T,
      core.slice.Slice.split_first s = ok (some (x, rest)) ∧
      rest.val = xs := by
  unfold core.slice.Slice.split_first
  refine ⟨Slice.from xs (by have := s.property; rw [h] at this; simp only [List.length_cons] at this; omega), ?_, by simp [Slice.from_val]⟩
  split
  · rename_i hnil; rw [h] at hnil; cases hnil
  · rename_i y ys hcons; rw [h] at hcons; injection hcons with hx hxs; subst hx hxs; rfl

/-- Helper: tail-recursive `slices_total_len_tco` computes exact checked sum with accumulator `acc`. -/
private theorem slices_total_len_tco_exact :
    ∀ (n : Nat) (slices : Slice (Slice U8)) (acc out : Usize),
      slices.val.length = n →
      throughput.TreeHasher.slices_total_len_tco slices acc out =
        if h : acc.val + (concatSlices slices.val).length ≤ UScalar.max .Usize then
          ok (true, UScalar.ofNatCore (acc.val + (concatSlices slices.val).length) (lt_pow_of_le_max h))
        else ok (false, out) := by
  intro n
  induction n with
  | zero =>
    intro slices acc out hlen
    have hnil : slices.val = [] := List.eq_nil_of_length_eq_zero hlen
    have hacc_le : acc.val ≤ UScalar.max .Usize := by
      have := acc.hBounds; have hm : UScalar.max .Usize = 2 ^ UScalarTy.Usize.numBits - 1 := by
        simp [UScalar.max, UScalar.cMax, Usize.numBits]
      omega
    rw [throughput.TreeHasher.slices_total_len_tco.eq_def, slice_split_first_nil slices hnil]
    simp only [bind_ok, hnil, concatSlices_nil, List.length_nil, Nat.add_zero, hacc_le, ↓reduceDIte]
    have hacc_eq : acc = UScalar.ofNatCore acc.val (lt_pow_of_le_max hacc_le) := by
      apply UScalar.eq_of_val_eq; simp
    rw [← hacc_eq]
  | succ n ih =>
    intro slices acc out hlen
    cases hv : slices.val with
    | nil => rw [hv] at hlen; simp at hlen
    | cons first restL =>
      obtain ⟨rest, hsf, hrest_val⟩ := slice_split_first_cons slices first restL hv
      have hrest_len : rest.val.length = n := by
        rw [hrest_val]; rw [hv] at hlen; simpa using hlen
      have hcat : (concatSlices slices.val).length = first.val.length + (concatSlices rest.val).length := by
        rw [hv, hrest_val]; simp [concatSlices, List.length_append]
      rw [throughput.TreeHasher.slices_total_len_tco.eq_def, hsf, bind_ok]
      change (do let o1 ← Std.lift (Usize.checked_add acc first.len)
                 match o1 with
                 | none => ok (false, out)
                 | some sum => throughput.TreeHasher.slices_total_len_tco rest sum out) = _
      simp only [bind_ok, Std.lift, checked_add_usize_eq]
      by_cases h1 : acc.val + first.len.val ≤ UScalar.max .Usize
      · have h1' : acc.val + first.val.length ≤ UScalar.max .Usize := by simpa [Slice.len] using h1
        simp only [h1, ↓reduceDIte, m_ok_bind]
        let sumU : Usize := UScalar.ofNatCore (acc.val + first.len.val) (lt_pow_of_le_max h1)
        have hrec := ih rest sumU out hrest_len
        have hsum_val : sumU.val = acc.val + first.val.length := by simp [sumU, Slice.len]
        rw [hrec]
        by_cases htot : acc.val + (concatSlices (first :: restL)).length ≤ UScalar.max .Usize
        · have htot2 : sumU.val + (concatSlices rest.val).length ≤ UScalar.max .Usize := by rw [← hv] at htot; omega
          simp only [htot, htot2, ↓reduceDIte]
          congr 1; congr 1; apply UScalar.eq_of_val_eq; simp [hsum_val, ← hv, hcat]; omega
        · have htot2 : ¬ (sumU.val + (concatSlices rest.val).length ≤ UScalar.max .Usize) := by rw [← hv] at htot; omega
          simp only [htot, htot2, ↓reduceDIte]
      · have htot : ¬ (acc.val + (concatSlices (first :: restL)).length ≤ UScalar.max .Usize) := by
          simp [Slice.len] at h1; rw [← hv]; omega
        simp only [h1, htot, ↓reduceDIte, m_ok_bind]

/-- **Lemma (`slices_total_len_exact`):** Strong induction on `slices.len` proving
    `TreeHasher::slices_total_len` (linear TCO for `≤ 64`, balanced split above)
    returns `some total` iff `(concatSlices slices).length ≤ Usize.max`,
    and `none` iff the sum overflows `usize::MAX`. -/
theorem slices_total_len_exact :
    ∀ (k : Nat) (slices : Slice (Slice U8)),
      slices.val.length ≤ k →
      throughput.TreeHasher.slices_total_len slices =
        ok (if h : (concatSlices slices.val).length ≤ UScalar.max .Usize then
              some (UScalar.ofNatCore (concatSlices slices.val).length (lt_pow_of_le_max h))
            else none) := by
  intro k
  induction k with
  | zero =>
    intro slices hle
    have h0 : slices.val.length = 0 := by omega
    have hle_lim : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT := by
      unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT; change slices.val.length ≤ 64; omega
    rw [throughput.TreeHasher.slices_total_len.eq_def]
    simp only [hle_lim, ↓reduceIte, slices_total_len_tco_exact slices.val.length slices 0#usize 0#usize rfl]
    by_cases hfit : (concatSlices slices.val).length ≤ UScalar.max .Usize
    · have hfit0 : (0#usize : Usize).val + (concatSlices slices.val).length ≤ UScalar.max .Usize := by simpa using hfit
      simp only [hfit0, hfit, ↓reduceDIte, bind_ok]
      change (if true = true then ok (some _) else ok none) = _
      simp only [↓reduceIte]; congr 2; apply UScalar.eq_of_val_eq; simp
    · have hfit0 : ¬ ((0#usize : Usize).val + (concatSlices slices.val).length ≤ UScalar.max .Usize) := by simpa using hfit
      simp only [hfit0, hfit, ↓reduceDIte, bind_ok]
      change (if false = true then ok (some _) else ok none) = _
      simp only [Bool.false_eq_true, ↓reduceIte]
  | succ k ih =>
    intro slices hle
    by_cases hlin : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT
    · rw [throughput.TreeHasher.slices_total_len.eq_def]
      simp only [hlin, ↓reduceIte, slices_total_len_tco_exact slices.val.length slices 0#usize 0#usize rfl]
      by_cases hfit : (concatSlices slices.val).length ≤ UScalar.max .Usize
      · have hfit0 : (0#usize : Usize).val + (concatSlices slices.val).length ≤ UScalar.max .Usize := by simpa using hfit
        simp only [hfit0, hfit, ↓reduceDIte, bind_ok]
        change (if true = true then ok (some _) else ok none) = _
        simp only [↓reduceIte]; congr 2; apply UScalar.eq_of_val_eq; simp
      · have hfit0 : ¬ ((0#usize : Usize).val + (concatSlices slices.val).length ≤ UScalar.max .Usize) := by simpa using hfit
        simp only [hfit0, hfit, ↓reduceDIte, bind_ok]
        change (if false = true then ok (some _) else ok none) = _
        simp only [Bool.false_eq_true, ↓reduceIte]
    · have hgt : 64 < slices.val.length := by
        unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT at hlin
        change ¬ (slices.val.length ≤ 64) at hlin; omega
      have hdiv := uscalar_div_ok slices.len 2#usize (by decide)
      let midU : Usize := UScalar.ofNatCore (slices.len.val / (2#usize : Usize).val)
          (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) slices.len.hBounds)
      have hmid_val : midU.val = slices.val.length / 2 := by simp [midU, Slice.len]
      have hmid_le : midU.val ≤ slices.val.length := by rw [hmid_val]; exact Nat.div_le_self _ _
      obtain ⟨lo, hi, hsplit, hlo_val, hhi_val⟩ := slice_split_at_ok slices midU hmid_le
      have hlo_len : lo.val.length ≤ k := by rw [hlo_val, List.length_take, hmid_val]; omega
      have hhi_len : hi.val.length ≤ k := by rw [hhi_val, List.length_drop, hmid_val]; omega
      have hsum : (concatSlices slices.val).length =
          (concatSlices lo.val).length + (concatSlices hi.val).length := by
        rw [concatSlices_split slices.val midU.val, List.length_append, hlo_val, hhi_val]
      have hrec_lo := ih lo hlo_len
      have hrec_hi := ih hi hhi_len
      rw [throughput.TreeHasher.slices_total_len.eq_def]
      simp only [hlin, ↓reduceIte]
      rw [hdiv, bind_ok, hsplit, bind_ok, uncurry_mk, hrec_lo, bind_ok]
      by_cases hlo_fit : (concatSlices lo.val).length ≤ UScalar.max .Usize
      · simp only [hlo_fit, ↓reduceDIte, core.option.Option.Insts.CoreOpsTry_traitTry.branch, Bind.bind, bind_ok]
        change (do let o1 ← throughput.TreeHasher.slices_total_len hi; _) = _
        rw [hrec_hi]; simp only [Bind.bind, bind_ok]
        by_cases hhi_fit : (concatSlices hi.val).length ≤ UScalar.max .Usize
        · simp only [hhi_fit, ↓reduceDIte, core.option.Option.Insts.CoreOpsTry_traitTry.branch, Bind.bind, bind_ok,
                     checked_add_usize_eq, UScalar.ofNatCore_val_eq, ← hsum]
        · have hnot : ¬ ((concatSlices slices.val).length ≤ UScalar.max .Usize) := by omega
          simp only [hhi_fit, hnot, ↓reduceDIte, core.option.Option.Insts.CoreOpsTry_traitTry.branch,
                     core.option.Option.Insts.CoreOpsTry_traitFromResidualOptionNever.from_residual, Bind.bind, bind_ok]
      · have hnot : ¬ ((concatSlices slices.val).length ≤ UScalar.max .Usize) := by omega
        simp only [hlo_fit, hnot, ↓reduceDIte, core.option.Option.Insts.CoreOpsTry_traitTry.branch,
                   core.option.Option.Insts.CoreOpsTry_traitFromResidualOptionNever.from_residual, Bind.bind, bind_ok]

/-- Helper: `Slice.index_mut` for `Range Usize` updates `[start..end]` cleanly. -/
private theorem slice_index_mut_range_ok (buf : Slice U8) (a b : Usize)
    (hab : a.val ≤ b.val) (hblen : b.val ≤ buf.val.length) :
    ∃ sub back,
      core.slice.index.Slice.index_mut (core.slice.index.SliceIndexRangeUsizeSlice U8) buf
        { start := a, «end» := b } = ok (sub, back) ∧
      sub.val.length = b.val - a.val ∧
      ∀ (rep : Slice U8), rep.val.length = b.val - a.val →
        (back rep).val = buf.val.setSlice! a.val rep.val := by
  unfold core.slice.index.Slice.index_mut core.slice.index.SliceIndexRangeUsizeSlice
    core.slice.index.SliceIndexRangeUsizeSlice.index_mut
  dsimp only
  have h1 : a ≤ b := hab
  have h2 : b.val ≤ buf.length := by simpa using hblen
  simp only [h1, h2, and_self, ↓reduceIte]
  refine ⟨_, _, rfl, by simp [List.slice]; omega, fun rep hrep => ?_⟩
  simp [Slice.setSlice!]

/-- Helper: tail-recursive `copy_slices_tco` copies `concatSlices slices.val` into `buf[off..]`. -/
private theorem copy_slices_tco_exact :
    ∀ (n : Nat) (slices : Slice (Slice U8)) (buf : Slice U8) (off : Usize),
      slices.val.length = n →
      off.val + (concatSlices slices.val).length ≤ buf.val.length →
      ∃ (endU : Usize) (buf' : Slice U8),
        throughput.TreeHasher.copy_slices_tco slices buf off = ok (endU, buf') ∧
        endU.val = off.val + (concatSlices slices.val).length ∧
        buf'.val.length = buf.val.length ∧
        (∀ p (_hp : p < off.val) (hp' : p < buf'.val.length) (hp0 : p < buf.val.length),
          buf'.val[p]'hp' = buf.val[p]'hp0) ∧
        (∀ p (_hp : p < (concatSlices slices.val).length) (hp' : off.val + p < buf'.val.length),
          buf'.val[off.val + p]'hp' = (concatSlices slices.val)[p]'_hp) ∧
        (∀ p (_hp : off.val + (concatSlices slices.val).length ≤ p) (hp' : p < buf'.val.length) (hp0 : p < buf.val.length),
          buf'.val[p]'hp' = buf.val[p]'hp0) := by
  intro n
  induction n with
  | zero =>
    intro slices buf off hlen _
    have hnil : slices.val = [] := List.eq_nil_of_length_eq_zero hlen
    refine ⟨off, buf, ?_, by simp [hnil, concatSlices_nil], rfl,
            fun _ _ _ _ => rfl, fun p hp => by simp [hnil, concatSlices_nil] at hp, fun _ _ _ _ => rfl⟩
    rw [throughput.TreeHasher.copy_slices_tco.eq_def, slice_split_first_nil slices hnil]
    simp only [bind_ok]
  | succ n ih =>
    intro slices buf off hlen hroom
    cases hv : slices.val with
    | nil => rw [hv] at hlen; simp at hlen
    | cons first restL =>
      obtain ⟨rest, hsf, hrest_val⟩ := slice_split_first_cons slices first restL hv
      have hrest_len : rest.val.length = n := by rw [hrest_val]; rw [hv] at hlen; simpa using hlen
      have hcat : concatSlices slices.val = first.val ++ concatSlices rest.val := by
        rw [hv, hrest_val]; simp [concatSlices]
      have hcat_len : (concatSlices slices.val).length = first.val.length + (concatSlices rest.val).length := by
        rw [hcat, List.length_append]
      have hfit : off.val + first.len.val ≤ UScalar.max .Usize := by
        have : off.val + first.val.length ≤ buf.val.length := by omega
        simpa [Slice.len] using Nat.le_trans this (slice_len_le_max buf)
      have hadd := uscalar_add_ok off first.len hfit
      have hwadd := uscalar_wadd_eq off first.len hfit
      let midU : Usize := UScalar.ofNatCore (off.val + first.len.val) (lt_pow_of_le_max hfit)
      have hmid_val : midU.val = off.val + first.val.length := by simp [midU, Slice.len]
      obtain ⟨sub, back, him, hsub_len, hback⟩ :=
        slice_index_mut_range_ok buf off midU (by omega) (by omega)
      have hcp := copy_slice_ok sub first (by rw [hsub_len, hmid_val]; omega)
      let buf1 := back first
      have hbuf1_val : buf1.val = buf.val.setSlice! off.val first.val :=
        hback first (by rw [hmid_val]; omega)
      have hbuf1_len : buf1.val.length = buf.val.length := by rw [hbuf1_val, List.length_setSlice!]
      obtain ⟨endU, buf2, hrec, hendU, hb2_len, hb2_pre, hb2_mid, hb2_post⟩ :=
        ih rest buf1 midU hrest_len (by rw [hbuf1_len, hmid_val]; omega)
      refine ⟨endU, buf2, ?_, by rw [hendU, hmid_val, ← hv, hcat_len]; omega, hb2_len.trans hbuf1_len, ?_, ?_, ?_⟩
      · rw [throughput.TreeHasher.copy_slices_tco.eq_def, hsf, bind_ok]
        change (do let «end» ← _; let (s, index_mut_back) ← core.slice.index.Slice.index_mut (core.slice.index.SliceIndexRangeUsizeSlice U8) buf { start := off, «end» }; let s1 ← core.slice.Slice.copy_from_slice core.marker.CopyU8 s first; throughput.TreeHasher.copy_slices_tco rest (index_mut_back s1) «end») = _
        simp only [Bind.bind, bind_ok, Std.lift,
                   show Usize.wrapping_add = UScalar.wrapping_add (ty := .Usize) from rfl,
                   hadd, hwadd]
        change (do let p ← core.slice.index.Slice.index_mut (core.slice.index.SliceIndexRangeUsizeSlice U8) buf { start := off, «end» := midU }; _) = _
        rw [him]; simp only [Bind.bind, bind_ok]
        change (do let s1 ← core.slice.Slice.copy_from_slice core.marker.CopyU8 sub first; _) = _
        rw [hcp, m_ok_bind]; exact hrec
      · intro p hp hp' hp0
        have hp1 : p < buf1.val.length := by rw [hbuf1_len]; exact hp0
        rw [hb2_pre p (by omega) hp' hp1]
        simp only [hbuf1_val]
        exact List.getElem_setSlice!_prefix buf.val first.val off.val p ⟨hp, hp0⟩
      · intro p hp hp'
        by_cases hlt : p < first.val.length
        · have hp1 : off.val + p < buf1.val.length := by rw [hbuf1_len]; omega
          rw [hb2_pre (off.val + p) (by omega) hp' hp1]
          have hcat' : concatSlices (first :: restL) = first.val ++ concatSlices rest.val := by rwa [← hv]
          simp only [hbuf1_val, hcat', List.getElem_append_left hlt]
          rw [List.getElem_setSlice!_middle buf.val first.val off.val (off.val + p)
              ⟨Nat.le_add_right _ _, by omega, by omega⟩]
          simp only [Nat.add_sub_cancel_left]
        · have hcat' : concatSlices (first :: restL) = first.val ++ concatSlices rest.val := by rwa [← hv]
          have hge : first.val.length ≤ p := by omega
          have hq : p - first.val.length < (concatSlices rest.val).length := by rw [← hv] at hp; omega
          have hidx : off.val + p = midU.val + (p - first.val.length) := by omega
          have hp2 : midU.val + (p - first.val.length) < buf2.val.length := by rw [← hidx]; exact hp'
          have h := hb2_mid (p - first.val.length) hq hp2
          simp only [hcat', List.getElem_append_right hge]
          simpa [hidx] using h
      · intro p hp hp' hp0
        have hp1 : p < buf1.val.length := by rw [hbuf1_len]; exact hp0
        rw [hb2_post p (by rw [← hv] at hp; omega) hp' hp1]
        simp only [hbuf1_val]
        exact List.getElem_setSlice!_suffix buf.val first.val off.val p ⟨by rw [← hv] at hp; omega, hp0⟩

/-- **Lemma (`copy_slices_into_exact`):** Strong induction on `slices.len` proving
    `TreeHasher::copy_slices_into` writes exact `concatSlices slices.val` at `[off .. off + total]`
    while preserving every byte outside `[off .. off + total]`. -/
theorem copy_slices_into_exact :
    ∀ (k : Nat) (slices : Slice (Slice U8)) (buf : Slice U8) (off : Usize),
      slices.val.length ≤ k →
      off.val + (concatSlices slices.val).length ≤ buf.val.length →
      ∃ (endU : Usize) (buf' : Slice U8),
        throughput.TreeHasher.copy_slices_into slices buf off = ok (endU, buf') ∧
        endU.val = off.val + (concatSlices slices.val).length ∧
        buf'.val.length = buf.val.length ∧
        (∀ p (_hp : p < off.val) (hp' : p < buf'.val.length) (hp0 : p < buf.val.length),
          buf'.val[p]'hp' = buf.val[p]'hp0) ∧
        (∀ p (_hp : p < (concatSlices slices.val).length) (hp' : off.val + p < buf'.val.length),
          buf'.val[off.val + p]'hp' = (concatSlices slices.val)[p]'_hp) ∧
        (∀ p (_hp : off.val + (concatSlices slices.val).length ≤ p) (hp' : p < buf'.val.length) (hp0 : p < buf.val.length),
          buf'.val[p]'hp' = buf.val[p]'hp0) := by
  intro k
  induction k with
  | zero =>
    intro slices buf off hle hroom
    have hlin : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT := by
      unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT; change slices.val.length ≤ 64; omega
    obtain ⟨endU, buf', h, h1, h2, h3, h4, h5⟩ := copy_slices_tco_exact slices.val.length slices buf off rfl hroom
    refine ⟨endU, buf', ?_, h1, h2, h3, h4, h5⟩
    rw [throughput.TreeHasher.copy_slices_into.eq_def]; simp only [hlin, ↓reduceIte, h]
  | succ k ih =>
    intro slices buf off hle hroom
    by_cases hlin : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT
    · obtain ⟨endU, buf', h, h1, h2, h3, h4, h5⟩ := copy_slices_tco_exact slices.val.length slices buf off rfl hroom
      refine ⟨endU, buf', ?_, h1, h2, h3, h4, h5⟩
      rw [throughput.TreeHasher.copy_slices_into.eq_def]; simp only [hlin, ↓reduceIte, h]
    · have hgt : 64 < slices.val.length := by
        unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT at hlin
        change ¬ (slices.val.length ≤ 64) at hlin; omega
      have hdiv := uscalar_div_ok slices.len 2#usize (by decide)
      let midU : Usize := UScalar.ofNatCore (slices.len.val / (2#usize : Usize).val)
          (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) slices.len.hBounds)
      have hmid_val : midU.val = slices.val.length / 2 := by simp [midU, Slice.len]
      obtain ⟨lo, hi, hsplit, hlo_val, hhi_val⟩ := slice_split_at_ok slices midU (by rw [hmid_val]; exact Nat.div_le_self _ _)
      have hcat_eq : concatSlices slices.val = concatSlices lo.val ++ concatSlices hi.val := by
        rw [concatSlices_split slices.val midU.val, hlo_val, hhi_val]
      have hlo_len : lo.val.length ≤ k := by rw [hlo_val, List.length_take, hmid_val]; omega
      have hhi_len : hi.val.length ≤ k := by rw [hhi_val, List.length_drop, hmid_val]; omega
      have hsum_len : (concatSlices slices.val).length =
          (concatSlices lo.val).length + (concatSlices hi.val).length := by rw [hcat_eq, List.length_append]
      obtain ⟨midOff, buf1, hrec1, hmidOff, hb1_len, hb1_pre, hb1_mid, hb1_post⟩ :=
        ih lo buf off hlo_len (by omega)
      obtain ⟨endOff, buf2, hrec2, hendOff, hb2_len, hb2_pre, hb2_mid, hb2_post⟩ :=
        ih hi buf1 midOff hhi_len (by rw [hb1_len, hmidOff]; omega)
      refine ⟨endOff, buf2, ?_, by rw [hendOff, hmidOff, hsum_len]; omega, hb2_len.trans hb1_len, ?_, ?_, ?_⟩
      · rw [throughput.TreeHasher.copy_slices_into.eq_def]
        simp only [hlin, ↓reduceIte]
        change (do let i ← slices.len / 2#usize; _) = _
        rw [hdiv]; simp only [Bind.bind, bind_ok]
        change (do let p ← core.slice.Slice.split_at slices midU; _) = _
        rw [hsplit]; simp only [Bind.bind, bind_ok]
        change (do let p ← throughput.TreeHasher.copy_slices_into lo buf off; _) = _
        rw [hrec1]; simp only [Bind.bind, bind_ok]
        exact hrec2
      · intro p hp hp' hp0
        have hp1 : p < buf1.val.length := by rw [hb1_len]; exact hp0
        rw [hb2_pre p (by omega) hp' hp1]
        exact hb1_pre p hp hp1 hp0
      · intro p hp hp'
        by_cases hlt : p < (concatSlices lo.val).length
        · have hp1 : off.val + p < buf1.val.length := by rw [hb1_len]; omega
          rw [hb2_pre (off.val + p) (by omega) hp' hp1, hb1_mid p hlt hp1]
          simp [hcat_eq, List.getElem_append_left hlt]
        · have hge : (concatSlices lo.val).length ≤ p := by omega
          have hq : p - (concatSlices lo.val).length < (concatSlices hi.val).length := by omega
          have hidx : off.val + p = midOff.val + (p - (concatSlices lo.val).length) := by omega
          have hp2 : midOff.val + (p - (concatSlices lo.val).length) < buf2.val.length := by rw [← hidx]; exact hp'
          have h := hb2_mid (p - (concatSlices lo.val).length) hq hp2
          simp only [hcat_eq, List.getElem_append_right hge]
          simpa [hidx] using h
      · intro p hp hp' hp0
        have hp1 : p < buf1.val.length := by rw [hb1_len]; exact hp0
        rw [hb2_post p (by omega) hp' hp1]
        exact hb1_post p (by omega) hp1 hp0


/-- Helper: tail-recursive `feed_slices_tco` preserves `HRel` up to `2^64 - 1` bytes. -/
private theorem feed_slices_tco_exact [host : CoreHost]
    (HRel : List U8 → incremental.Hasher → Prop)
    (hupd : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length + s.val.length ≤ 2 ^ 64 - 1 →
      ∃ h1 back, host.hasher_update h s = ok (h1, back) ∧ HRel (acc ++ s.val) (back h1)) :
    ∀ (n : Nat) (slices : Slice (Slice U8)) (acc : List U8) (h : incremental.Hasher),
      slices.val.length = n →
      HRel acc h →
      acc.length + (concatSlices slices.val).length ≤ 2 ^ 64 - 1 →
      ∃ h', throughput.TreeHasher.feed_slices_tco slices h = ok h' ∧
            HRel (acc ++ concatSlices slices.val) h' := by
  intro n
  induction n with
  | zero =>
    intro slices acc h hlen hr _
    have hnil : slices.val = [] := List.eq_nil_of_length_eq_zero hlen
    refine ⟨h, ?_, by simpa [hnil, concatSlices_nil] using hr⟩
    rw [throughput.TreeHasher.feed_slices_tco.eq_def, slice_split_first_nil slices hnil]
    simp only [bind_ok]
  | succ n ih =>
    intro slices acc h hlen hr hbound
    cases hv : slices.val with
    | nil => rw [hv] at hlen; simp at hlen
    | cons first restL =>
      obtain ⟨rest, hsf, hrest_val⟩ := slice_split_first_cons slices first restL hv
      have hrest_len : rest.val.length = n := by rw [hrest_val]; rw [hv] at hlen; simpa using hlen
      have hcat : concatSlices slices.val = first.val ++ concatSlices rest.val := by
        rw [hv, hrest_val]; simp [concatSlices]
      have hcat_len : (concatSlices slices.val).length = first.val.length + (concatSlices rest.val).length := by
        rw [hcat, List.length_append]
      obtain ⟨h1, back, hu, hr1⟩ := hupd acc h first hr (by omega)
      obtain ⟨h', hrec, hr'⟩ := ih rest (acc ++ first.val) (back h1) hrest_len hr1 (by simp; omega)
      refine ⟨h', ?_, by rw [← hv, hcat, ← List.append_assoc]; exact hr'⟩
      rw [throughput.TreeHasher.feed_slices_tco.eq_def, hsf, bind_ok]
      change (do let (h1, update_back) ← host.hasher_update h first; throughput.TreeHasher.feed_slices_tco rest (update_back h1)) = _
      rw [hu]; simp only [Bind.bind, bind_ok]; exact hrec

/-- Helper: tail-recursive `feed_slices_tco` panics when concatenation crosses `2^64 - 1`. -/
private theorem feed_slices_tco_refuses_overflow [host : CoreHost]
    (HRel : List U8 → incremental.Hasher → Prop)
    (hupd_ok : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length + s.val.length ≤ 2 ^ 64 - 1 →
      ∃ h1 back, host.hasher_update h s = ok (h1, back) ∧ HRel (acc ++ s.val) (back h1))
    (hupd_ov : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length ≤ 2 ^ 64 - 1 → 2 ^ 64 - 1 < acc.length + s.val.length →
      host.hasher_update h s = fail panic) :
    ∀ (n : Nat) (slices : Slice (Slice U8)) (acc : List U8) (h : incremental.Hasher),
      slices.val.length = n →
      HRel acc h →
      acc.length ≤ 2 ^ 64 - 1 →
      2 ^ 64 - 1 < acc.length + (concatSlices slices.val).length →
      throughput.TreeHasher.feed_slices_tco slices h = fail panic := by
  intro n
  induction n with
  | zero =>
    intro slices acc _ hlen _ hle hgt
    have hnil : slices.val = [] := List.eq_nil_of_length_eq_zero hlen
    simp [hnil, concatSlices_nil] at hgt; omega
  | succ n ih =>
    intro slices acc h hlen hr hle hgt
    cases hv : slices.val with
    | nil => rw [hv] at hlen; simp at hlen
    | cons first restL =>
      obtain ⟨rest, hsf, hrest_val⟩ := slice_split_first_cons slices first restL hv
      have hrest_len : rest.val.length = n := by rw [hrest_val]; rw [hv] at hlen; simpa using hlen
      have hcat_len : (concatSlices slices.val).length = first.val.length + (concatSlices rest.val).length := by
        rw [hv, hrest_val]; simp [concatSlices, List.length_append]
      rw [throughput.TreeHasher.feed_slices_tco.eq_def, hsf, bind_ok]
      change (do let (h1, update_back) ← host.hasher_update h first; throughput.TreeHasher.feed_slices_tco rest (update_back h1)) = _
      by_cases h1 : acc.length + first.val.length ≤ 2 ^ 64 - 1
      · obtain ⟨h1', back, hu, hr1⟩ := hupd_ok acc h first hr h1
        rw [hu]; simp only [Bind.bind, bind_ok]
        exact ih rest (acc ++ first.val) (back h1') hrest_len hr1 (by simp; omega) (by simp; omega)
      · rw [hupd_ov acc h first hr hle (by omega), m_fail_bind]

/-- **Lemma (`feed_slices_into_exact`):** Strong induction on `slices.len` proving
    `TreeHasher::feed_slices_into` preserves any streaming state relation `HRel` across
    `concatSlices slices.val` whenever total length fits in `2^64 - 1`. -/
theorem feed_slices_into_exact [host : CoreHost]
    (HRel : List U8 → incremental.Hasher → Prop)
    (hupd : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length + s.val.length ≤ 2 ^ 64 - 1 →
      ∃ h1 back, host.hasher_update h s = ok (h1, back) ∧ HRel (acc ++ s.val) (back h1)) :
    ∀ (k : Nat) (slices : Slice (Slice U8)) (acc : List U8) (h : incremental.Hasher),
      slices.val.length ≤ k →
      HRel acc h →
      acc.length + (concatSlices slices.val).length ≤ 2 ^ 64 - 1 →
      ∃ h', throughput.TreeHasher.feed_slices_into slices h = ok h' ∧
            HRel (acc ++ concatSlices slices.val) h' := by
  intro k
  induction k with
  | zero =>
    intro slices acc h hle hr hbound
    have hlin : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT := by
      unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT; change slices.val.length ≤ 64; omega
    obtain ⟨h', hf, hr'⟩ := feed_slices_tco_exact HRel hupd slices.val.length slices acc h rfl hr hbound
    refine ⟨h', ?_, hr'⟩
    rw [throughput.TreeHasher.feed_slices_into.eq_def]; simp only [hlin, ↓reduceIte, hf]
  | succ k ih =>
    intro slices acc h hle hr hbound
    by_cases hlin : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT
    · obtain ⟨h', hf, hr'⟩ := feed_slices_tco_exact HRel hupd slices.val.length slices acc h rfl hr hbound
      refine ⟨h', ?_, hr'⟩
      rw [throughput.TreeHasher.feed_slices_into.eq_def]; simp only [hlin, ↓reduceIte, hf]
    · have hgt : 64 < slices.val.length := by
        unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT at hlin
        change ¬ (slices.val.length ≤ 64) at hlin; omega
      have hdiv := uscalar_div_ok slices.len 2#usize (by decide)
      let midU : Usize := UScalar.ofNatCore (slices.len.val / (2#usize : Usize).val)
          (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) slices.len.hBounds)
      have hmid_val : midU.val = slices.val.length / 2 := by simp [midU, Slice.len]
      obtain ⟨lo, hi, hsplit, hlo_val, hhi_val⟩ := slice_split_at_ok slices midU (by rw [hmid_val]; exact Nat.div_le_self _ _)
      have hcat_eq : concatSlices slices.val = concatSlices lo.val ++ concatSlices hi.val := by
        rw [concatSlices_split slices.val midU.val, hlo_val, hhi_val]
      have hcat_len : (concatSlices slices.val).length = (concatSlices lo.val).length + (concatSlices hi.val).length := by
        rw [hcat_eq, List.length_append]
      have hlo_len : lo.val.length ≤ k := by rw [hlo_val, List.length_take, hmid_val]; omega
      have hhi_len : hi.val.length ≤ k := by rw [hhi_val, List.length_drop, hmid_val]; omega
      obtain ⟨h1, hrec_lo, hr1⟩ := ih lo acc h hlo_len hr (by omega)
      obtain ⟨h2, hrec_hi, hr2⟩ := ih hi (acc ++ concatSlices lo.val) h1 hhi_len hr1 (by simp; omega)
      refine ⟨h2, ?_, by rwa [hcat_eq, ← List.append_assoc]⟩
      rw [throughput.TreeHasher.feed_slices_into.eq_def]; simp only [hlin, ↓reduceIte]
      change (do let i ← slices.len / 2#usize; _) = _
      rw [hdiv]; simp only [Bind.bind, bind_ok]
      change (do let p ← core.slice.Slice.split_at slices midU; _) = _
      rw [hsplit]; simp only [Bind.bind, bind_ok]
      change (do let h1 ← throughput.TreeHasher.feed_slices_into lo h; _) = _
      rw [hrec_lo]; simp only [Bind.bind, bind_ok]; exact hrec_hi

/-- Helper: `feed_slices_into` panics whenever cumulative bytes cross `2^64 - 1`. -/
private theorem feed_slices_into_refuses_overflow [host : CoreHost]
    (HRel : List U8 → incremental.Hasher → Prop)
    (hupd_ok : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length + s.val.length ≤ 2 ^ 64 - 1 →
      ∃ h1 back, host.hasher_update h s = ok (h1, back) ∧ HRel (acc ++ s.val) (back h1))
    (hupd_ov : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length ≤ 2 ^ 64 - 1 → 2 ^ 64 - 1 < acc.length + s.val.length →
      host.hasher_update h s = fail panic) :
    ∀ (k : Nat) (slices : Slice (Slice U8)) (acc : List U8) (h : incremental.Hasher),
      slices.val.length ≤ k →
      HRel acc h →
      acc.length ≤ 2 ^ 64 - 1 →
      2 ^ 64 - 1 < acc.length + (concatSlices slices.val).length →
      throughput.TreeHasher.feed_slices_into slices h = fail panic := by
  intro k
  induction k with
  | zero =>
    intro slices acc h hle hr hle64 hgt
    have hlin : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT := by
      unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT; change slices.val.length ≤ 64; omega
    rw [throughput.TreeHasher.feed_slices_into.eq_def]; simp only [hlin, ↓reduceIte]
    exact feed_slices_tco_refuses_overflow HRel hupd_ok hupd_ov slices.val.length slices acc h rfl hr hle64 hgt
  | succ k ih =>
    intro slices acc h hle hr hle64 hgt
    by_cases hlin : slices.len ≤ throughput.TreeHasher.SLICES_LINEAR_LIMIT
    · rw [throughput.TreeHasher.feed_slices_into.eq_def]; simp only [hlin, ↓reduceIte]
      exact feed_slices_tco_refuses_overflow HRel hupd_ok hupd_ov slices.val.length slices acc h rfl hr hle64 hgt
    · have hgt_lim : 64 < slices.val.length := by
        unfold throughput.TreeHasher.SLICES_LINEAR_LIMIT at hlin
        change ¬ (slices.val.length ≤ 64) at hlin; omega
      have hdiv := uscalar_div_ok slices.len 2#usize (by decide)
      let midU : Usize := UScalar.ofNatCore (slices.len.val / (2#usize : Usize).val)
          (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) slices.len.hBounds)
      have hmid_val : midU.val = slices.val.length / 2 := by simp [midU, Slice.len]
      obtain ⟨lo, hi, hsplit, hlo_val, hhi_val⟩ := slice_split_at_ok slices midU (by rw [hmid_val]; exact Nat.div_le_self _ _)
      have hcat_len : (concatSlices slices.val).length = (concatSlices lo.val).length + (concatSlices hi.val).length := by
        rw [concatSlices_split slices.val midU.val, List.length_append, hlo_val, hhi_val]
      have hlo_len : lo.val.length ≤ k := by rw [hlo_val, List.length_take, hmid_val]; omega
      have hhi_len : hi.val.length ≤ k := by rw [hhi_val, List.length_drop, hmid_val]; omega
      rw [throughput.TreeHasher.feed_slices_into.eq_def]; simp only [hlin, ↓reduceIte]
      change (do let i ← slices.len / 2#usize; _) = _
      rw [hdiv]; simp only [Bind.bind, bind_ok]
      change (do let p ← core.slice.Slice.split_at slices midU; _) = _
      rw [hsplit]; simp only [Bind.bind, bind_ok]
      by_cases hlo_ok : acc.length + (concatSlices lo.val).length ≤ 2 ^ 64 - 1
      · obtain ⟨h1, hrec_lo, hr1⟩ := feed_slices_into_exact HRel hupd_ok lo.val.length lo acc h (Nat.le_refl _) hr hlo_ok
        change (do let h1 ← throughput.TreeHasher.feed_slices_into lo h; _) = _
        rw [hrec_lo]; simp only [Bind.bind, bind_ok]
        exact ih hi (acc ++ concatSlices lo.val) h1 hhi_len hr1 (by simp; omega) (by simp; omega)
      · change (do let h1 ← throughput.TreeHasher.feed_slices_into lo h; _) = _
        rw [ih lo acc h hlo_len hr hle64 (by omega), m_fail_bind]

/-- **Theorem (`tree_hasher_hash_slices_exact`):** For any slice sequence whose
    concatenated length fits within the BLAKE3 maximum message domain (`≤ 2^64 - 1`),
    across ALL three internal tiers (`≤ 64 B` stack block, `65..=1024 B` stack chunk,
    `> 1024 B` or `usize`-overflow streaming), `TreeHasher::hash_slices` computes
    the exact hash of `concatSlices slices.val` under any state relation `HRel`. -/
theorem tree_hasher_hash_slices_exact [host : CoreHost]
    (th : throughput.TreeHasher) (slices : Slice (Slice U8))
    (hashSpec : List U8 → Hash)
    (HRel : List U8 → incremental.Hasher → Prop)
    (hdom : (concatSlices slices.val).length ≤ 2 ^ 64 - 1)
    (htree_hash : ∀ (s : Slice U8), s.val.length ≤ 1024 → host.tree_hash th s = ok (hashSpec s.val))
    (htree_hasher : ∃ h0, host.tree_hasher th = ok h0 ∧ HRel [] h0)
    (hupd : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length + s.val.length ≤ 2 ^ 64 - 1 →
      ∃ h1 back, host.hasher_update h s = ok (h1, back) ∧ HRel (acc ++ s.val) (back h1))
    (hfin : ∀ (acc : List U8) (h : incremental.Hasher), HRel acc h → host.hasher_finalize h = ok (hashSpec acc)) :
    throughput.TreeHasher.hash_slices th slices = ok (hashSpec (concatSlices slices.val)) := by
  have hlen_ok := slices_total_len_exact slices.val.length slices (Nat.le_refl _)
  have hlong : throughput.TreeHasher.hash_slices_long th slices = ok (hashSpec (concatSlices slices.val)) := by
    obtain ⟨h0, hh0, hr0⟩ := htree_hasher
    obtain ⟨h1, hfeed, hr1⟩ := feed_slices_into_exact HRel hupd slices.val.length slices [] h0 (Nat.le_refl _) hr0 (by simpa using hdom)
    unfold throughput.TreeHasher.hash_slices_long
    simp only [throughput.TreeHasher.hasher, incremental.Hasher.finalize, hh0, Bind.bind, bind_ok]
    rw [hfeed]; simp only [Bind.bind, bind_ok]
    simpa only [List.nil_append] using hfin (concatSlices slices.val) h1 (by simpa using hr1)
  have hbuf_tier : ∀ (N : Usize) (hN1024 : N.val ≤ 1024) (hleN : (concatSlices slices.val).length ≤ N.val),
      (do
        let buf := Array.repeat N 0#u8
        let (s, to_slice_mut_back) ← Std.lift (Array.to_slice_mut buf)
        let (_, s1) ← throughput.TreeHasher.copy_slices_into slices s 0#usize
        let buf1 := to_slice_mut_back s1
        let s2 ← core.array.Array.index (core.ops.index.IndexSlice
          (core.slice.index.SliceIndexRangeToUsizeSlice U8)) buf1
          { «end» := UScalar.ofNatCore (concatSlices slices.val).length
              (Nat.lt_of_le_of_lt hleN N.hBounds) }
        throughput.TreeHasher.hash th s2) = ok (hashSpec (concatSlices slices.val)) := by
    intro N hN1024 hleN
    let buf0 := Array.repeat N 0#u8
    have hbuf0_len : buf0.to_slice.val.length = N.val := by simp [buf0, Array.to_slice]
    obtain ⟨endU, s1, hcp, _, hs1_len, _, hs1_mid, _⟩ :=
      copy_slices_into_exact slices.val.length slices buf0.to_slice 0#usize (Nat.le_refl _) (by rw [hbuf0_len]; simpa using hleN)
    let buf1 := Array.from_slice buf0 s1
    have hbuf1_val : buf1.val = s1.val := Array.from_slice_val buf0 s1 (hs1_len.trans hbuf0_len)
    let totalU : Usize := UScalar.ofNatCore (concatSlices slices.val).length (Nat.lt_of_le_of_lt hleN N.hBounds)
    let s2 : Slice U8 := Slice.from (concatSlices slices.val) (by
      have hN := N.hBounds
      have hm : Usize.max = 2 ^ UScalarTy.Usize.numBits - 1 := by
        simp [Usize.max, UScalar.cMax, Usize.numBits]
      omega)
    have hidx : core.array.Array.index (core.ops.index.IndexSlice
        (core.slice.index.SliceIndexRangeToUsizeSlice U8)) buf1 { «end» := totalU } = ok s2 := by
      unfold core.array.Array.index core.ops.index.IndexSlice core.slice.index.Slice.index
        core.slice.index.SliceIndexRangeToUsizeSlice core.slice.index.SliceIndexRangeToUsizeSlice.index
      dsimp only
      have hle_b1 : totalU.val ≤ buf1.to_slice.length := by
        simp [totalU, Array.to_slice, hbuf1_val, hs1_len, hbuf0_len, hleN]
      simp only [hle_b1, ↓reduceIte]
      congr 1; apply Slice.ext
      apply List.ext_getElem
      · simp [Array.to_slice, List.slice, hbuf1_val, hs1_len, hbuf0_len, totalU, s2, Nat.min_eq_left hleN]
      · intro i hi1 hi2
        have hi_lt : i < (concatSlices slices.val).length := by simpa [s2] using hi2
        have hi_s1 : (0#usize : Usize).val + i < s1.val.length := by rw [hs1_len, hbuf0_len]; simp; omega
        have hm := hs1_mid i hi_lt hi_s1
        simpa [Array.to_slice, List.slice, hbuf1_val, totalU, s2] using hm
    simp only [Array.to_slice_mut, Std.lift, Bind.bind, bind_ok]
    change (do let p ← throughput.TreeHasher.copy_slices_into slices buf0.to_slice 0#usize; _) = _
    rw [hcp]; simp only [Bind.bind, bind_ok]
    change (do let s2' ← core.array.Array.index (core.ops.index.IndexSlice
      (core.slice.index.SliceIndexRangeToUsizeSlice U8)) buf1 { «end» := totalU }; throughput.TreeHasher.hash th s2') = _
    rw [hidx, m_ok_bind]; unfold throughput.TreeHasher.hash
    rw [htree_hash s2 (by simp [s2]; omega)]; simp [s2]
  unfold throughput.TreeHasher.hash_slices
  rw [hlen_ok]; simp only [Bind.bind, bind_ok]
  by_cases hfit : (concatSlices slices.val).length ≤ UScalar.max .Usize
  · simp only [hfit, ↓reduceDIte]
    by_cases hle64 : UScalar.ofNatCore (concatSlices slices.val).length (lt_pow_of_le_max hfit) ≤ BLOCK_LEN
    · have hle64' : (concatSlices slices.val).length ≤ 64 := by simpa [block_len_val] using hle64
      simp only [hle64, ↓reduceIte]
      exact hbuf_tier 64#usize (by decide) hle64'
    · simp only [hle64, ↓reduceIte]
      by_cases hle1024 : UScalar.ofNatCore (concatSlices slices.val).length (lt_pow_of_le_max hfit) ≤ CHUNK_LEN
      · have hle1024' : (concatSlices slices.val).length ≤ 1024 := by simpa [chunk_len_val] using hle1024
        simp only [hle1024, ↓reduceIte]
        unfold throughput.TreeHasher.hash_slices_chunk
        exact hbuf_tier 1024#usize (by decide) hle1024'
      · simp only [hle1024, ↓reduceIte, hlong]
  · simp only [hfit, ↓reduceDIte, hlong]

/-- **Theorem (`tree_hasher_hash_slices_refuses_overflow`):** When the concatenated
    length of `slices` exceeds BLAKE3's maximum message domain `2^64 - 1` (and
    `Hasher::update` panics on the first slice crossing `2^64 - 1`),
    `TreeHasher::hash_slices` routes through streaming and panics. -/
theorem tree_hasher_hash_slices_refuses_overflow [host : CoreHost]
    (th : throughput.TreeHasher) (slices : Slice (Slice U8))
    (HRel : List U8 → incremental.Hasher → Prop)
    (hov : 2 ^ 64 - 1 < (concatSlices slices.val).length)
    (htree_hasher : ∃ h0, host.tree_hasher th = ok h0 ∧ HRel [] h0)
    (hupd_ok : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length + s.val.length ≤ 2 ^ 64 - 1 →
      ∃ h1 back, host.hasher_update h s = ok (h1, back) ∧ HRel (acc ++ s.val) (back h1))
    (hupd_ov : ∀ (acc : List U8) (h : incremental.Hasher) (s : Slice U8),
      HRel acc h → acc.length ≤ 2 ^ 64 - 1 → 2 ^ 64 - 1 < acc.length + s.val.length →
      host.hasher_update h s = fail panic) :
    throughput.TreeHasher.hash_slices th slices = fail panic := by
  have hlen_ok := slices_total_len_exact slices.val.length slices (Nat.le_refl _)
  have hnot_fit : ¬ ((concatSlices slices.val).length ≤ UScalar.max .Usize) := by
    have h64 : UScalar.max .Usize ≤ 2 ^ 64 - 1 := by
      simp only [UScalar.max, UScalar.cMax]
      rcases System.Platform.numBits_eq with h | h <;> simp [h]
    omega
  obtain ⟨h0, hh0, hr0⟩ := htree_hasher
  have hlong_fail : throughput.TreeHasher.hash_slices_long th slices = fail panic := by
    unfold throughput.TreeHasher.hash_slices_long
    simp only [throughput.TreeHasher.hasher, hh0, Bind.bind, bind_ok]
    rw [feed_slices_into_refuses_overflow HRel hupd_ok hupd_ov slices.val.length slices [] h0 (Nat.le_refl _) hr0 (by simp) (by simpa using hov), bind_fail]
  unfold throughput.TreeHasher.hash_slices
  rw [hlen_ok]
  simp only [hnot_fit, ↓reduceDIte, Bind.bind, bind_ok, hlong_fail]


/-- Zero-padding invariant for batch input slices: every trailing byte past `len`
    inside every `slot`-byte message slot is `0#u8`. -/
def PartZeroPadded (bs : List U8) (len slot : Nat) : Prop :=
  ∀ c ∈ (if h : 0 < slot then (List.toChunksExact slot h bs).1 else []),
    c.length = slot ∧ ∀ x ∈ c.drop len, x = 0#u8

/-- Valid `Part` slot geometry checked before the trailing-zero padding assertion in
    `many::assert_slots`: valid rounded or packed (16/32 B) slot width and exact
    divisibility `bytes.len % slot = 0`. -/
def PartGeometry (p : block.Batch) : Prop :=
  blocksPerNat p.message_len.val * 64 ≤ UScalar.max .Usize ∧
  (p.slot.val = blocksPerNat p.message_len.val * 64 ∨
    ((p.message_len.val = 16 ∨ p.message_len.val = 32) ∧ p.slot.val = p.message_len.val)) ∧
  p.bytes.val.length % p.slot.val = 0

/-- Valid `Part` layout invariant matching `many::assert_slots` exactly: valid slot
    geometry (`PartGeometry`) plus zero-padded trailing bytes whenever
    `message_len % 64 ≠ 0 ∧ slot ≠ message_len` (so legal empty-message batches with
    arbitrary nonzero backing storage, exact-block-multiple messages, and packed
    16/32 B slices are all included). -/
def PartValid (p : block.Batch) : Prop :=
  PartGeometry p ∧
  (p.message_len.val % 64 = 0 ∨ p.slot.val = p.message_len.val ∨
    PartZeroPadded p.bytes.val p.message_len.val p.slot.val)

/-- Message `j` inside `p : Part` (`p.bytes[j * p.slot ..][.. p.message_len]`). -/
def partMessage (p : block.Batch) (j : Nat) : List U8 :=
  (p.bytes.val.drop (j * p.slot.val)).take p.message_len.val

private theorem partGeom_slot_pos (p : block.Batch) (hg : PartGeometry p) : 0 < p.slot.val := by
  rcases hg.2.1 with h | ⟨h16 | h32, hs⟩
  · rw [h]; unfold blocksPerNat; omega
  · omega
  · omega

private theorem partGeom_len_le_slot (p : block.Batch) (hg : PartGeometry p) : p.message_len.val ≤ p.slot.val := by
  rcases hg.2.1 with h | ⟨_, hs⟩
  · rw [h]; unfold blocksPerNat; omega
  · omega

private theorem partValid_slot_pos (p : block.Batch) (hv : PartValid p) : 0 < p.slot.val :=
  partGeom_slot_pos p hv.1

private theorem partValid_len_le_slot (p : block.Batch) (hv : PartValid p) : p.message_len.val ≤ p.slot.val :=
  partGeom_len_le_slot p hv.1

private theorem many_slot_len_exact (len : Usize)
    (hfit : blocksPerNat len.val * 64 ≤ UScalar.max .Usize) :
    many.slot_len len = ok (UScalar.ofNatCore (blocksPerNat len.val * 64) (lt_pow_of_le_max hfit)) := by
  let next := if len.val % 64 = 0 then len.val else len.val + (64 - len.val % 64)
  have hslot_eq : blocksPerNat len.val * 64 = max next 64 := blocksPerNat_mul_64 len.val
  have hnext_le : next ≤ UScalar.max .Usize := Nat.le_trans (Nat.le_max_left _ _) (hslot_eq ▸ hfit)
  have hcm : core.num.Usize.checked_next_multiple_of len BLOCK_LEN =
      ok (some (UScalar.ofNatCore next (lt_pow_of_le_max hnext_le))) := by
    unfold core.num.Usize.checked_next_multiple_of; rw [block_len_64]
    have h64 : (64#usize : Usize).val ≠ 0 := by decide
    simp only [h64, ↓reduceIte]
    have hle : (if len.val % (64#usize : Usize).val = 0 then len.val
      else len.val + ((64#usize : Usize).val - len.val % (64#usize : Usize).val)) ≤ UScalar.max .Usize := hnext_le
    simp only [hle, ↓reduceDIte]; rfl
  unfold many.slot_len
  simp only [hcm, bind_ok, core.option.Option.expect, ofOption]
  congr 1; apply UScalar.eq_of_val_eq
  rw [ord_usize_max_val, UScalar.ofNatCore_val_eq, UScalar.ofNatCore_val_eq, block_len_val]
  exact hslot_eq.symm

private theorem many_packed_true (len slot : Usize)
    (hp : (len.val = 16 ∨ len.val = 32) ∧ slot.val = len.val) :
    many.packed len slot = ok true := by
  have heq : slot = len := UScalar.eq_of_val_eq hp.2
  unfold many.packed
  rcases hp.1 with h16 | h32
  · simp [h16, heq]
  · simp [h32, heq]

private theorem sliceIterAllAux_zeros (s : Slice U8) :
    ∀ (fuel idx : Nat), idx + fuel = s.val.length →
      (∀ k (hk : idx ≤ k) (hk2 : k < s.val.length), s.val[k]'hk2 = 0#u8) →
      ∃ it', sliceIterAllAux (T := U8) (F := many.assert_slots.closure.closure) rfl
        many.assert_slots.closure.closure.Insts.CoreOpsFunctionFnMutTupleShared3U8Bool
        s fuel () idx = ok (true, it') := by
  intro fuel
  induction fuel with
  | zero => intro idx _ _; exact ⟨_, rfl⟩
  | succ fuel ih =>
    intro idx hsum hz
    have hlt : idx < s.val.length := by omega
    have hx : s.val[idx]'hlt = 0#u8 := hz idx (Nat.le_refl _) hlt
    obtain ⟨it', hit'⟩ := ih (idx + 1) (by omega) (fun k hk hk2 => hz k (by omega) hk2)
    refine ⟨it', ?_⟩
    unfold sliceIterAllAux
    simp only [hlt, ↓reduceDIte]
    change (do let res ← ok (decide (s.val[idx]'hlt = 0#u8), ())
               if res.1 = true then sliceIterAllAux rfl _ s fuel res.2 (idx + 1)
               else ok (false, ⟨s, idx + 1⟩)) = ok (true, it')
    simp only [hx, decide_true, bind_ok, ↓reduceIte, hit']

private theorem chunksExact_all_zeros (chunks : List (Slice U8)) (rem : Slice U8) (len : Usize)
    (hall : ∀ c ∈ chunks, len.val ≤ c.val.length ∧ ∀ x ∈ c.val.drop len.val, x = 0#u8) :
    ∃ ce', core.iter.traits.iterator.Iterator.all.default
      (core.iter.traits.iterator.IteratorChunksExact Std.U8)
      many.assert_slots.closure.Insts.CoreOpsFunctionFnMutTupleShared1SliceU8Bool
      { chunks, remainder := rem } len = ok (true, ce') := by
  induction chunks with
  | nil =>
    refine ⟨{ chunks := [], remainder := rem }, ?_⟩
    unfold core.iter.traits.iterator.Iterator.all.default
    rw [Aeneas.Std.loop.eq_def]
    simp [core.iter.traits.iterator.IteratorChunksExact, core.slice.iter.IteratorChunksExact.next]
  | cons c cs ih =>
    have hc := hall c (List.mem_cons_self ..)
    obtain ⟨ce', hce'⟩ := ih (fun c' hc' => hall c' (List.mem_cons_of_mem _ hc'))
    let tailSl : Slice U8 := Slice.from (c.val.drop len.val) (le_trans (by rw [List.length_drop]; omega) c.property)
    have hidx : core.slice.index.Slice.index
        (core.slice.index.SliceIndexRangeFromUsizeSlice Std.U8) c { start := len } = ok tailSl := by
      unfold core.slice.index.Slice.index core.slice.index.SliceIndexRangeFromUsizeSlice
             core.slice.index.SliceIndexRangeFromUsizeSlice.index
      have hle : len.val ≤ c.val.length := hc.1
      simp only [Slice.length, hle, ↓reduceIte]; rfl
    obtain ⟨it', hit'⟩ := sliceIterAllAux_zeros tailSl tailSl.val.length 0 (by simp) (fun k _ hk => by
      have hmem : tailSl.val[k]'hk ∈ c.val.drop len.val := by
        simpa [tailSl, Slice.from_val] using List.getElem_mem hk
      exact hc.2 _ hmem)
    have hcall :
        many.assert_slots.closure.Insts.CoreOpsFunctionFnMutTupleShared1SliceU8Bool.call_mut len c =
          ok (true, len) := by
      unfold many.assert_slots.closure.Insts.CoreOpsFunctionFnMutTupleShared1SliceU8Bool.call_mut
      simp only [hidx, bind_ok, core.slice.Slice.iter,
                 core.slice.iter.Iter.Insts.CoreIterTraitsIteratorIteratorSharedAT.all,
                 Nat.sub_zero, hit']
      rfl
    refine ⟨ce', ?_⟩
    rw [iter_all_default_step (core.iter.traits.iterator.IteratorChunksExact Std.U8)
        many.assert_slots.closure.Insts.CoreOpsFunctionFnMutTupleShared1SliceU8Bool
        { chunks := c :: cs, remainder := rem } { chunks := cs, remainder := rem } len len c rfl rfl hcall]
    exact hce'

private theorem many_assert_slots_valid (p : block.Batch) (count : Usize)
    (hv : PartValid p) (hlen : p.bytes.val.length = p.slot.val * count.val) :
    many.assert_slots p.bytes p.message_len p.slot count = ok () := by
  have hslot_pos := partValid_slot_pos p hv
  have hlen_le := partValid_len_le_slot p hv
  have hsl := many_slot_len_exact p.message_len hv.1.1
  let slU : Usize := UScalar.ofNatCore (blocksPerNat p.message_len.val * 64) (lt_pow_of_le_max hv.1.1)
  have hcheck1 : (if p.slot = slU then ok () else do let b ← many.packed p.message_len p.slot; massert b) = ok () := by
    rcases hv.1.2.1 with h | hp
    · have hseq : p.slot = slU := UScalar.eq_of_val_eq (by simpa [slU] using h)
      simp [hseq]
    · by_cases hseq : p.slot = slU
      · simp [hseq]
      · simp only [hseq, ↓reduceIte, many_packed_true p.message_len p.slot hp, bind_ok, massert]
  have hcm : Usize.checked_mul p.slot count = some (Slice.len p.bytes) := by
    have hspec := Usize.checked_mul_bv_spec p.slot count
    cases h : Usize.checked_mul p.slot count with
    | none => rw [h] at hspec; have hp := p.bytes.property; omega
    | some z => rw [h] at hspec; congr 1; apply UScalar.eq_of_val_eq; rw [hspec.2.1]; exact hlen.symm
  have heq_opt : core.option.Option.Insts.CoreCmpPartialEqOption.eq core.cmp.PartialEqUsize
      (some (Slice.len p.bytes)) (some (Slice.len p.bytes)) = ok true := by
    simp [core.option.Option.Insts.CoreCmpPartialEqOption.eq]
  have hdev :
      (do
        let i2 ← p.message_len % BLOCK_LEN
        if i2 = 0#usize then ok ()
        else if p.slot = p.message_len then ok ()
        else
          let ce ← core.slice.Slice.chunks_exact p.bytes p.slot
          let (b1, _) ←
            core.iter.traits.iterator.Iterator.all.default
              (core.iter.traits.iterator.IteratorChunksExact Std.U8)
              many.assert_slots.closure.Insts.CoreOpsFunctionFnMutTupleShared1SliceU8Bool
              ce p.message_len
          massert b1
          ok ()) = ok () := by
    have hrem := uscalar_rem_ok p.message_len BLOCK_LEN block_len_ne0
    rw [hrem, bind_ok]
    by_cases hr0 : UScalar.ofNatCore (p.message_len.val % BLOCK_LEN.val)
        (Nat.lt_trans (Nat.mod_lt _ (Nat.pos_of_ne_zero block_len_ne0)) BLOCK_LEN.hBounds) = 0#usize
    · simp [hr0]
    · by_cases hsl_eq : p.slot = p.message_len
      · simp [hr0, hsl_eq]
      · simp only [hr0, hsl_eq, ↓reduceIte]
        have hce : ∃ ce : core.slice.iter.ChunksExact U8,
            core.slice.Slice.chunks_exact p.bytes p.slot = ok ce ∧
            ∀ c ∈ ce.chunks, p.message_len.val ≤ c.val.length ∧ ∀ x ∈ c.val.drop p.message_len.val, x = 0#u8 := by
          unfold core.slice.Slice.chunks_exact
          simp only [hslot_pos, ↓reduceDIte]
          refine ⟨_, rfl, ?_⟩
          intro c hc
          rw [List.mem_map] at hc
          rcases hc with ⟨⟨l, hl⟩, _, rfl⟩
          have hmod_ne : p.message_len.val % 64 ≠ 0 := by
            intro hm0
            apply hr0
            apply UScalar.eq_of_val_eq
            simpa [block_len_val] using hm0
          have hsl_ne : p.slot.val ≠ p.message_len.val := fun hs => hsl_eq (UScalar.eq_of_val_eq hs)
          have hpad : PartZeroPadded p.bytes.val p.message_len.val p.slot.val := by
            rcases hv.2 with hm0 | hs | hzp
            · exact absurd hm0 hmod_ne
            · exact absurd hs hsl_ne
            · exact hzp
          have hzp := hpad l (by simpa [hslot_pos] using hl)
          exact ⟨by rw [Slice.from_val, hzp.1]; exact hlen_le, by simpa using hzp.2⟩
        obtain ⟨⟨chunks, rem⟩, hce_ok, hall⟩ := hce
        obtain ⟨ce', hce'⟩ := chunksExact_all_zeros chunks rem p.message_len hall
        rw [hce_ok, bind_ok, hce', bind_ok]; simp [massert]
  have hboth := And.intro heq_opt hdev
  unfold many.assert_slots
  rw [hsl, bind_ok]
  dsimp only [slU] at hcheck1
  rw [hcheck1, bind_ok]
  simp only [hcm, Std.lift, hboth, ↓reduceIte, Bind.bind, bind_ok]

private theorem many_assert_slots_refuses_mismatch (p : block.Batch) (count : Usize)
    (hg : PartGeometry p) (hne : count.val ≠ p.bytes.val.length / p.slot.val) :
    many.assert_slots p.bytes p.message_len p.slot count = fail panic := by
  have hslot_pos := partGeom_slot_pos p hg
  have hbad : p.bytes.val.length ≠ p.slot.val * count.val := by
    intro heq
    have hdiv : p.bytes.val.length / p.slot.val = count.val := by
      rw [heq, Nat.mul_div_cancel_left _ hslot_pos]
    exact hne hdiv.symm
  have hsl := many_slot_len_exact p.message_len hg.1
  let slU : Usize := UScalar.ofNatCore (blocksPerNat p.message_len.val * 64) (lt_pow_of_le_max hg.1)
  have hcheck1 : (if p.slot = slU then ok () else do let b ← many.packed p.message_len p.slot; massert b) = ok () := by
    rcases hg.2.1 with h | hp
    · have hseq : p.slot = slU := UScalar.eq_of_val_eq (by simpa [slU] using h)
      simp [hseq]
    · by_cases hseq : p.slot = slU
      · simp [hseq]
      · simp only [hseq, ↓reduceIte, many_packed_true p.message_len p.slot hp, bind_ok, massert]
  have heq_false : core.option.Option.Insts.CoreCmpPartialEqOption.eq core.cmp.PartialEqUsize
      (some (Slice.len p.bytes)) (Usize.checked_mul p.slot count) = ok false := by
    have hspec := Usize.checked_mul_bv_spec p.slot count
    cases h : Usize.checked_mul p.slot count with
    | none => rfl
    | some z =>
      rw [h] at hspec
      have hne_u : Slice.len p.bytes ≠ z := fun e => by
        have hval := congrArg UScalar.val e
        rw [hspec.2.1] at hval; exact hbad hval
      simp [core.option.Option.Insts.CoreCmpPartialEqOption.eq, hne_u]
  unfold many.assert_slots
  rw [hsl, bind_ok]
  dsimp only [slU] at hcheck1
  rw [hcheck1, bind_ok]
  change (do
    let right_val ← lift (Usize.checked_mul p.slot count)
    let b ← core.option.Option.Insts.CoreCmpPartialEqOption.eq _
      (some p.bytes.len) right_val
    if b then _ else _) = fail panic
  simp only [Std.lift, heq_false, Bool.false_eq_true, ↓reduceIte,
             core.fmt.Arguments.from_str, core.fmt.Arguments, Bind.bind, bind_ok]

private theorem many_hash_many_on_refuses_mismatch [host : CoreHost]
    (p : block.Batch) (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 32#usize)) (plat : platform.Platform)
    (hg : PartGeometry p) (hne : out.val.length ≠ p.bytes.val.length / p.slot.val) :
    many.hash_many_on p key flags out plat = fail panic := by
  have hass := many_assert_slots_refuses_mismatch p out.len hg (by simpa [Slice.len] using hne)
  unfold many.hash_many_on block.Batch.impl.bytes block.Batch.impl.message_len block.Batch.impl.slot trace.ran
  simp only [Bind.bind, bind_ok]
  by_cases h64 : p.message_len = BLOCK_LEN
  · rw [ite_pos h64]
    by_cases hge2 : out.len ≥ 2#usize
    · rw [ite_pos hge2, hass, bind_fail]
    · rw [ite_neg hge2, hass, bind_fail]
  · rw [ite_neg h64, hass, bind_fail]

private theorem many_hash_many_on_exact [host : CoreHost]
    (p : block.Batch) (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 32#usize)) (plat : platform.Platform)
    (digestSpec : List U8 → Array U8 32#usize)
    (hv : PartValid p) (heq : out.val.length = p.bytes.val.length / p.slot.val)
    (hserial : ∀ (s : Slice U8), host.hash_serial_on s key flags plat = ok (digestSpec s.val))
    (hblock : p.message_len = BLOCK_LEN → 2 ≤ out.val.length →
      ∃ out', host.many_hash_many_block_run_checked p.bytes key flags out plat = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j))
    (hmulti : 2 ≤ out.val.length →
      ∃ out', host.many_hash_many_multi_checked p.bytes p.message_len p.slot key flags out plat = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j)) :
    ∃ out',
      many.hash_many_on p key flags out plat = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j) := by
  have hslot_pos := partValid_slot_pos p hv
  have hlen_le := partValid_len_le_slot p hv
  have hbytes_len : p.bytes.val.length = p.slot.val * out.len.val := by
    have hdm := Nat.div_add_mod p.bytes.val.length p.slot.val
    rw [hv.1.2.2, Nat.add_zero] at hdm
    have : out.len.val = p.bytes.val.length / p.slot.val := heq
    rw [this]; exact hdm.symm
  have hass := many_assert_slots_valid p out.len hv hbytes_len
  have hle1_branch : out.val.length ≤ 1 →
      ∃ out',
        (do let (o, first_mut_back) ← core.slice.Slice.first_mut out
            match o with
            | none => ok (first_mut_back none)
            | some _ =>
              let s ← core.slice.index.Slice.index
                (core.slice.index.SliceIndexRangeToUsizeSlice Std.U8) p.bytes { «end» := p.message_len }
              let h ← hash_serial_on s key flags plat
              let first ← Hash.as_bytes h
              ok (first_mut_back (some first))) = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j) := by
    intro hle1
    cases ho : out.val with
    | nil =>
      refine ⟨out, ?_, by rw [ho], fun j hj => by rw [ho] at hj; simp at hj⟩
      unfold core.slice.Slice.first_mut
      split
      · simp [Bind.bind, bind_ok]
      · rename_i _ _ hc; rw [ho] at hc; cases hc
    | cons x xs =>
      have hxs : xs = [] := by
        have hlen_c : (x :: xs).length = out.val.length := by rw [ho]
        have hlen_le1 : (x :: xs).length ≤ 1 := by omega
        simp only [List.length_cons] at hlen_le1
        exact List.eq_nil_of_length_eq_zero (by omega)
      subst hxs
      have h1_le : p.message_len.val ≤ p.bytes.val.length := by
        have : p.slot.val * 1 ≤ p.bytes.val.length := by rw [hbytes_len]; simp [Slice.len, ho]
        omega
      let msg0 : Slice U8 := Slice.from (p.bytes.val.take p.message_len.val)
        (by rw [List.length_take]; exact le_trans (Nat.min_le_right ..) p.bytes.property)
      have hidx : core.slice.index.Slice.index
          (core.slice.index.SliceIndexRangeToUsizeSlice Std.U8) p.bytes { «end» := p.message_len } = ok msg0 := by
        unfold core.slice.index.Slice.index core.slice.index.SliceIndexRangeToUsizeSlice
               core.slice.index.SliceIndexRangeToUsizeSlice.index
        simp only [Slice.length, h1_le, ↓reduceIte]; rfl
      let out' : Slice (Array U8 32#usize) := Slice.from [digestSpec msg0.val]
        (by have := out.property; rw [ho] at this; simpa using this)
      refine ⟨out', ?_, by simp [out', ho], fun j hj => ?_⟩
      · unfold core.slice.Slice.first_mut Hash.as_bytes
        split
        · rename_i hnil; rw [ho] at hnil; cases hnil
        · rename_i y ys hcons; rw [ho] at hcons; injection hcons with _ hys; subst hys
          rw [bind_ok]
          change (do let s ← core.slice.index.Slice.index (core.slice.index.SliceIndexRangeToUsizeSlice Std.U8) p.bytes { «end» := p.message_len }
                     let h ← hash_serial_on s key flags plat
                     let first ← ok h
                     ok (Slice.from [first] _)) = ok out'
          rw [hidx, bind_ok, hash_serial_on, hserial, bind_ok, bind_ok]
      · have hj0 : j = 0 := by simp [out'] at hj; omega
        subst hj0; simp [out', msg0, partMessage]
  unfold many.hash_many_on block.Batch.impl.bytes block.Batch.impl.message_len block.Batch.impl.slot trace.ran
  simp only [Bind.bind, bind_ok]
  by_cases h64 : p.message_len = BLOCK_LEN
  · rw [ite_pos h64]
    by_cases hge2 : out.len ≥ 2#usize
    · have hge2' : 2 ≤ out.val.length := hge2
      obtain ⟨out', hrun, hlen', hat⟩ := hblock h64 hge2'
      refine ⟨out', ?_, hlen', hat⟩
      rw [ite_pos hge2, hass, bind_ok]; exact hrun
    · have hle1_u : out.len ≤ 1#usize := by
        change out.val.length ≤ 1; change ¬ (2 ≤ out.val.length) at hge2; omega
      obtain ⟨out', hrun, hlen', hat⟩ := hle1_branch hle1_u
      refine ⟨out', ?_, hlen', hat⟩
      rw [ite_neg hge2, hass, bind_ok, ite_pos hle1_u]; exact hrun
  · rw [ite_neg h64, hass, bind_ok]
    by_cases hle1_u : out.len ≤ 1#usize
    · obtain ⟨out', hrun, hlen', hat⟩ := hle1_branch hle1_u
      refine ⟨out', ?_, hlen', hat⟩
      rw [ite_pos hle1_u]; exact hrun
    · have hge2' : 2 ≤ out.val.length := by change ¬ (out.val.length ≤ 1) at hle1_u; omega
      obtain ⟨out', hrun, hlen', hat⟩ := hmulti hge2'
      refine ⟨out', ?_, hlen', hat⟩
      rw [ite_neg hle1_u]; exact hrun

/-- **Theorem (`tree_hasher_hash_many_refuses_mismatch`):** `TreeHasher::hash_many`
    panics via `many::assert_slots` whenever `out.len ≠ part.len`. -/
theorem tree_hasher_hash_many_refuses_mismatch [host : CoreHost] {P : Type}
    (inst : block.Prepared P) (th : throughput.TreeHasher) (batch : P)
    (out : Slice (Array U8 32#usize)) (p : block.Batch)
    (useSme2 : Bool) (turn : platform.Sme2Turn) (plat : platform.Platform)
    (has : inst.as_batch batch = ok p)
    (hg : PartGeometry p) (hne : out.val.length ≠ p.bytes.val.length / p.slot.val)
    (hsme : host.many_sme2_sized p.message_len p.slot out.len = ok useSme2)
    (hturn : host.tree_turn_if th useSme2 = ok turn)
    (hplat : host.sme2_platform turn = ok plat) :
    throughput.TreeHasher.hash_many inst th batch out = fail panic := by
  unfold throughput.TreeHasher.hash_many block.Batch.impl.message_len block.Batch.impl.slot
    domain.Domain.impl.key domain.Domain.impl.flags
  simp only [many.sme2_sized, throughput.TreeHasher.turn_if, platform.Sme2Turn.impl.platform,
             has, hsme, hturn, hplat, Bind.bind, bind_ok,
             many_hash_many_on_refuses_mismatch p th.domain.key th.domain.flags out plat hg hne]

/-- **Theorem (`tree_hasher_hash_many_exact`):** `TreeHasher::hash_many` validates
    `out.len == part.len` via `many::assert_slots`, acquires the SME2 turn, and
    produces exact per-lane digests `out'[j] = digestSpec (partMessage p j)` with
    `out'.len = out.len` across empty, singleton, 64B block-run, and general multi-lane paths. -/
theorem tree_hasher_hash_many_exact [host : CoreHost] {P : Type}
    (inst : block.Prepared P) (th : throughput.TreeHasher) (batch : P)
    (out : Slice (Array U8 32#usize)) (p : block.Batch)
    (useSme2 : Bool) (turn : platform.Sme2Turn) (plat : platform.Platform)
    (digestSpec : List U8 → Array U8 32#usize)
    (has : inst.as_batch batch = ok p)
    (hv : PartValid p) (heq : out.val.length = p.bytes.val.length / p.slot.val)
    (hsme : host.many_sme2_sized p.message_len p.slot out.len = ok useSme2)
    (hturn : host.tree_turn_if th useSme2 = ok turn)
    (hplat : host.sme2_platform turn = ok plat)
    (hserial : ∀ (s : Slice U8), host.hash_serial_on s th.domain.key th.domain.flags plat = ok (digestSpec s.val))
    (hblock : p.message_len = BLOCK_LEN → 2 ≤ out.val.length →
      ∃ out', host.many_hash_many_block_run_checked p.bytes th.domain.key th.domain.flags out plat = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j))
    (hmulti : 2 ≤ out.val.length →
      ∃ out', host.many_hash_many_multi_checked p.bytes p.message_len p.slot th.domain.key th.domain.flags out plat = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j)) :
    ∃ out',
      throughput.TreeHasher.hash_many inst th batch out = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j) := by
  obtain ⟨out', hrun, hlen', hat⟩ :=
    many_hash_many_on_exact p th.domain.key th.domain.flags out plat digestSpec hv heq hserial hblock hmulti
  refine ⟨out', ?_, hlen', hat⟩
  unfold throughput.TreeHasher.hash_many block.Batch.impl.message_len block.Batch.impl.slot
    domain.Domain.impl.key domain.Domain.impl.flags
  simp only [many.sme2_sized, throughput.TreeHasher.turn_if, platform.Sme2Turn.impl.platform,
             has, hsme, hturn, hplat, hrun, Bind.bind, bind_ok]

/-- **Theorem (`tree_hasher_hash_each_refuses_mismatch`):** `TreeHasher::hash_each`
    panics whenever `items.len ≠ out.len`. -/
theorem tree_hasher_hash_each_refuses_mismatch [host : CoreHost]
    (th : throughput.TreeHasher) (items : Slice block.Blocks)
    (out : Slice (Array U8 32#usize))
    (hne : items.val.length ≠ out.val.length) :
    throughput.TreeHasher.hash_each th items out = fail panic := by
  have hne_u : ¬ (items.len = out.len) := by
    intro h; exact hne (by simpa [Slice.len] using congrArg UScalar.val h)
  unfold throughput.TreeHasher.hash_each
  simp only [hne_u, ↓reduceIte, core.fmt.Arguments.from_str, core.fmt.Arguments, Bind.bind, bind_ok]

/-- **Theorem (`tree_hasher_hash_each_exact`):** `TreeHasher::hash_each` checks
    `items.len == out.len`, delegates to `each::hash_each_on` with `self.domain.{key, flags}`,
    `self.platform`, and a fallback closure calling `TreeHasher::hash_blocks self`, and
    under the per-lane kernel contract produces `out'.len = out.len` with
    `out'[j] = digestSpec items[j]` for every `j`. -/
theorem tree_hasher_hash_each_exact [host : CoreHost]
    (th : throughput.TreeHasher) (items : Slice block.Blocks)
    (out : Slice (Array U8 32#usize))
    (digestSpec : block.Blocks → Array U8 32#usize)
    (hlen : items.val.length = out.val.length)
    (hrun : ∃ out',
      host.each_hash_each_on block.Blocks.Insts.Blake3_servil_coreEachItem
        throughput.TreeHasher.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash
        th.domain.key th.domain.flags items out th.platform th = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) :
    (∃ out',
      throughput.TreeHasher.hash_each th items out = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) ∧
    (∀ blk, throughput.TreeHasher.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash.call th blk =
      host.tree_hash_blocks th { blk with _borrow := () }) := by
  have heq : items.len = out.len := UScalar.eq_of_val_eq (by simp [Slice.len, hlen])
  obtain ⟨out', hr, hlen', hat⟩ := hrun
  refine ⟨⟨out', ?_, hlen', hat⟩, fun _ => rfl⟩
  unfold throughput.TreeHasher.hash_each domain.Domain.impl.key domain.Domain.impl.flags
  simp only [heq, ↓reduceIte, each.hash_each_on, hr, Bind.bind, bind_ok]

/-- **Theorem (`tree_hasher_hash_each_slices_refuses_mismatch`):** `TreeHasher::hash_each_slices`
    panics whenever `items.len ≠ out.len`. -/
theorem tree_hasher_hash_each_slices_refuses_mismatch [host : CoreHost]
    (th : throughput.TreeHasher) (items : Slice (Slice U8))
    (out : Slice (Array U8 32#usize))
    (hne : items.val.length ≠ out.val.length) :
    throughput.TreeHasher.hash_each_slices th items out = fail panic := by
  have hne_u : ¬ (items.len = out.len) := by
    intro h; exact hne (by simpa [Slice.len] using congrArg UScalar.val h)
  unfold throughput.TreeHasher.hash_each_slices
  simp only [hne_u, ↓reduceIte, core.fmt.Arguments.from_str, core.fmt.Arguments, Bind.bind, bind_ok]

/-- **Theorem (`tree_hasher_hash_each_slices_exact`):** `TreeHasher::hash_each_slices` checks
    `items.len == out.len`, delegates to `each::hash_each_on` with `self.domain.{key, flags}`,
    `self.platform`, and a fallback closure calling `TreeHasher::hash self`, and
    under the per-lane kernel contract produces `out'.len = out.len` with
    `out'[j] = digestSpec items[j]` for every `j`. -/
theorem tree_hasher_hash_each_slices_exact [host : CoreHost]
    (th : throughput.TreeHasher) (items : Slice (Slice U8))
    (out : Slice (Array U8 32#usize))
    (digestSpec : Slice U8 → Array U8 32#usize)
    (hlen : items.val.length = out.val.length)
    (hrun : ∃ out',
      host.each_hash_each_on Shared0SliceU8.Insts.Blake3_servil_coreEachItem
        throughput.TreeHasher.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash
        th.domain.key th.domain.flags items out th.platform th = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) :
    (∃ out',
      throughput.TreeHasher.hash_each_slices th items out = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) ∧
    (∀ s, throughput.TreeHasher.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash.call th s =
      host.tree_hash th s) := by
  have heq : items.len = out.len := UScalar.eq_of_val_eq (by simp [Slice.len, hlen])
  obtain ⟨out', hr, hlen', hat⟩ := hrun
  refine ⟨⟨out', ?_, hlen', hat⟩, fun _ => rfl⟩
  unfold throughput.TreeHasher.hash_each_slices domain.Domain.impl.key domain.Domain.impl.flags
  simp only [heq, ↓reduceIte, each.hash_each_on, hr, Bind.bind, bind_ok]

/-- Mode key/flags specification: `Mode::Plain` yields `(IV, 0)`; keyed/derive-key modes
    yield `(dom.key, dom.flags)` from `Domain::from_mode mode`. -/
def ModeKeySpec [host : CoreHost] (mode : Mode) (key : Array U32 8#usize) (flags : U8) : Prop :=
  match mode with
  | .Plain => key = IV ∧ flags = 0#u8
  | _ => ∃ dom, host.domain_from_mode mode = ok dom ∧ key = dom.key ∧ flags = dom.flags

private theorem mode_key_exact [host : CoreHost] (mode : Mode)
    (key : Array U32 8#usize) (flags : U8)
    (hmode : ModeKeySpec mode key flags) :
    ∃ room', Mode.key mode none = ok ((key, flags), room') := by
  cases mode with
  | Plain =>
    obtain ⟨rfl, rfl⟩ := hmode
    exact ⟨none, by unfold Mode.key; rfl⟩
  | Keyed _ =>
    obtain ⟨dom, hdom, rfl, rfl⟩ := hmode
    refine ⟨some dom.key, ?_⟩
    unfold Mode.key Mode.key_and_flags domain.Domain.from_mode
      domain.Domain.impl.key domain.Domain.impl.flags core.mem.maybe_uninit.MaybeUninit.write
    simp only [hdom, Bind.bind, bind_ok]; rfl
  | DeriveKey _ =>
    obtain ⟨dom, hdom, rfl, rfl⟩ := hmode
    refine ⟨some dom.key, ?_⟩
    unfold Mode.key Mode.key_and_flags domain.Domain.from_mode
      domain.Domain.impl.key domain.Domain.impl.flags core.mem.maybe_uninit.MaybeUninit.write
    simp only [hdom, Bind.bind, bind_ok]; rfl

/-- **Theorem (`throughput_hash_many_refuses_mismatch`):** `throughput::hash_many`
    panics via `many::assert_slots` whenever `out.len ≠ part.len`. -/
theorem throughput_hash_many_refuses_mismatch [host : CoreHost] {P : Type}
    (inst : block.Prepared P) (mode : Mode) (batch : P)
    (out : Slice (Array U8 32#usize)) (p : block.Batch)
    (key : Array U32 8#usize) (flags : U8)
    (detPlat turnPlat : platform.Platform) (useSme2 : Bool) (turn : platform.Sme2Turn)
    (hmode : ModeKeySpec mode key flags)
    (has : inst.as_batch batch = ok p)
    (hg : PartGeometry p) (hne : out.val.length ≠ p.bytes.val.length / p.slot.val)
    (hdet : host.detect = ok detPlat)
    (hsme : host.many_sme2_sized p.message_len p.slot out.len = ok useSme2)
    (htake : host.sme2_take detPlat useSme2 = ok turn)
    (hplat : host.sme2_platform turn = ok turnPlat) :
    throughput.hash_many inst mode batch out = fail panic := by
  obtain ⟨room', hkey⟩ := mode_key_exact mode key flags hmode
  unfold throughput.hash_many core.mem.maybe_uninit.MaybeUninit.uninit
  rw [bind_ok, hkey, bind_ok]
  change (do let p1 ← inst.as_batch batch; hash_many_serial p1 key flags out) = _
  rw [has, m_ok_bind]
  unfold hash_many_serial hash_many_serial_from block.Batch.impl.message_len block.Batch.impl.slot
  simp only [platform.Platform.detect, many.sme2_sized, platform.Sme2Turn.take,
             platform.Sme2Turn.impl.platform, hdet, hsme, htake, hplat, Bind.bind, bind_ok,
             many_hash_many_on_refuses_mismatch p key flags out turnPlat hg hne]

/-- **Theorem (`throughput_hash_many_exact`):** `throughput::hash_many` derives
    `(key, flags)` from `mode`, validates `out.len == part.len` via `many::assert_slots`,
    acquires the SME2 turn, and produces exact per-lane digests
    `out'[j] = digestSpec (partMessage p j)` with `out'.len = out.len`. -/
theorem throughput_hash_many_exact [host : CoreHost] {P : Type}
    (inst : block.Prepared P) (mode : Mode) (batch : P)
    (out : Slice (Array U8 32#usize)) (p : block.Batch)
    (key : Array U32 8#usize) (flags : U8)
    (detPlat turnPlat : platform.Platform) (useSme2 : Bool) (turn : platform.Sme2Turn)
    (digestSpec : List U8 → Array U8 32#usize)
    (hmode : ModeKeySpec mode key flags)
    (has : inst.as_batch batch = ok p)
    (hv : PartValid p) (heq : out.val.length = p.bytes.val.length / p.slot.val)
    (hdet : host.detect = ok detPlat)
    (hsme : host.many_sme2_sized p.message_len p.slot out.len = ok useSme2)
    (htake : host.sme2_take detPlat useSme2 = ok turn)
    (hplat : host.sme2_platform turn = ok turnPlat)
    (hserial : ∀ (s : Slice U8), host.hash_serial_on s key flags turnPlat = ok (digestSpec s.val))
    (hblock : p.message_len = BLOCK_LEN → 2 ≤ out.val.length →
      ∃ out', host.many_hash_many_block_run_checked p.bytes key flags out turnPlat = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j))
    (hmulti : 2 ≤ out.val.length →
      ∃ out', host.many_hash_many_multi_checked p.bytes p.message_len p.slot key flags out turnPlat = ok out' ∧
        out'.val.length = out.val.length ∧
        ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j)) :
    ∃ out',
      throughput.hash_many inst mode batch out = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestSpec (partMessage p j) := by
  obtain ⟨room', hkey⟩ := mode_key_exact mode key flags hmode
  obtain ⟨out', hrun, hlen', hat⟩ :=
    many_hash_many_on_exact p key flags out turnPlat digestSpec hv heq hserial hblock hmulti
  refine ⟨out', ?_, hlen', hat⟩
  unfold throughput.hash_many core.mem.maybe_uninit.MaybeUninit.uninit
  rw [bind_ok, hkey, bind_ok]
  change (do let p1 ← inst.as_batch batch; hash_many_serial p1 key flags out) = _
  rw [has, m_ok_bind]
  unfold hash_many_serial hash_many_serial_from block.Batch.impl.message_len block.Batch.impl.slot
  simp only [platform.Platform.detect, many.sme2_sized, platform.Sme2Turn.take,
             platform.Sme2Turn.impl.platform, hdet, hsme, htake, hplat, hrun, Bind.bind, bind_ok]

/-- **Theorem (`throughput_hash_each_refuses_mismatch`):** `throughput::hash_each`
    panics whenever `items.len ≠ out.len`. -/
theorem throughput_hash_each_refuses_mismatch [host : CoreHost]
    (mode : Mode) (items : Slice block.Blocks) (out : Slice (Array U8 32#usize))
    (hne : items.val.length ≠ out.val.length) :
    each.hash_each mode items out = fail panic := by
  have hne_u : ¬ (items.len = out.len) := by
    intro h; exact hne (by simpa [Slice.len] using congrArg UScalar.val h)
  unfold each.hash_each
  simp only [hne_u, ↓reduceIte, core.fmt.Arguments.from_str, core.fmt.Arguments, Bind.bind, bind_ok]

/-- **Theorem (`throughput_hash_each_exact`):** `throughput::hash_each` checks
    `items.len == out.len`, derives `(key, flags)` from `mode`, detects `platform`,
    wires the fallback closure to `hash_serial_blocks_on`, and under the per-lane
    kernel contract produces `out'.len = out.len` with `out'[j] = digestSpec items[j]`. -/
theorem throughput_hash_each_exact [host : CoreHost]
    (mode : Mode) (items : Slice block.Blocks) (out : Slice (Array U8 32#usize))
    (key : Array U32 8#usize) (flags : U8) (plat : platform.Platform)
    (digestSpec : block.Blocks → Array U8 32#usize)
    (hlen : items.val.length = out.val.length)
    (hmode : ModeKeySpec mode key flags)
    (hdet : host.detect = ok plat)
    (hrun : ∃ out',
      host.each_hash_each_on block.Blocks.Insts.Blake3_servil_coreEachItem
        each.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash
        key flags items out plat (plat, key, flags) = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) :
    (∃ out',
      each.hash_each mode items out = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) ∧
    (∀ blk, each.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash.call (plat, key, flags) blk =
      host.hash_serial_blocks_on plat { blk with _borrow := () } key flags) := by
  have heq : items.len = out.len := UScalar.eq_of_val_eq (by simp [Slice.len, hlen])
  obtain ⟨room', hkey⟩ := mode_key_exact mode key flags hmode
  obtain ⟨out', hr, hlen', hat⟩ := hrun
  refine ⟨⟨out', ?_, hlen', hat⟩, fun _ => rfl⟩
  unfold each.hash_each core.mem.maybe_uninit.MaybeUninit.uninit
  rw [ite_pos heq, bind_ok, hkey, bind_ok]
  change (do let p1 ← platform.Platform.detect; each.hash_each_on block.Blocks.Insts.Blake3_servil_coreEachItem each.hash_each.closure.Insts.CoreOpsFunctionFnTupleBlocksHash key flags items out p1 (p1, key, flags)) = _
  simp only [platform.Platform.detect, each.hash_each_on, hdet, hr, Bind.bind, bind_ok]

/-- **Theorem (`throughput_hash_each_slices_refuses_mismatch`):** `throughput::hash_each_slices`
    panics whenever `items.len ≠ out.len`. -/
theorem throughput_hash_each_slices_refuses_mismatch [host : CoreHost]
    (mode : Mode) (items : Slice (Slice U8)) (out : Slice (Array U8 32#usize))
    (hne : items.val.length ≠ out.val.length) :
    each.hash_each_slices mode items out = fail panic := by
  have hne_u : ¬ (items.len = out.len) := by
    intro h; exact hne (by simpa [Slice.len] using congrArg UScalar.val h)
  unfold each.hash_each_slices
  simp only [hne_u, ↓reduceIte, core.fmt.Arguments.from_str, core.fmt.Arguments, Bind.bind, bind_ok]

/-- **Theorem (`throughput_hash_each_slices_exact`):** `throughput::hash_each_slices` checks
    `items.len == out.len`, derives `(key, flags)` from `mode`, detects `platform`,
    wires the fallback closure to `hash_serial_on`, and under the per-lane
    kernel contract produces `out'.len = out.len` with `out'[j] = digestSpec items[j]`. -/
theorem throughput_hash_each_slices_exact [host : CoreHost]
    (mode : Mode) (items : Slice (Slice U8)) (out : Slice (Array U8 32#usize))
    (key : Array U32 8#usize) (flags : U8) (plat : platform.Platform)
    (digestSpec : Slice U8 → Array U8 32#usize)
    (hlen : items.val.length = out.val.length)
    (hmode : ModeKeySpec mode key flags)
    (hdet : host.detect = ok plat)
    (hrun : ∃ out',
      host.each_hash_each_on Shared0SliceU8.Insts.Blake3_servil_coreEachItem
        each.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash
        key flags items out plat (key, flags, plat) = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) :
    (∃ out',
      each.hash_each_slices mode items out = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j (hj : j < out'.val.length) (hi : j < items.val.length),
        out'.val[j]'hj = digestSpec (items.val[j]'hi)) ∧
    (∀ s, each.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash.call (key, flags, plat) s =
      host.hash_serial_on s key flags plat) := by
  have heq : items.len = out.len := UScalar.eq_of_val_eq (by simp [Slice.len, hlen])
  obtain ⟨room', hkey⟩ := mode_key_exact mode key flags hmode
  obtain ⟨out', hr, hlen', hat⟩ := hrun
  refine ⟨⟨out', ?_, hlen', hat⟩, fun _ => rfl⟩
  unfold each.hash_each_slices core.mem.maybe_uninit.MaybeUninit.uninit
  rw [ite_pos heq, bind_ok, hkey, bind_ok]
  change (do let p1 ← platform.Platform.detect; each.hash_each_on Shared0SliceU8.Insts.Blake3_servil_coreEachItem each.hash_each_slices.closure.Insts.CoreOpsFunctionFnTupleShared4SliceU8Hash key flags items out p1 (key, flags, p1)) = _
  simp only [platform.Platform.detect, each.hash_each_on, hdet, hr, Bind.bind, bind_ok]

/-- Helper: tail-recursive `check_piece_indices_tco` returns `ok ()` iff every piece index
    is `< hashers_len`, and `fail panic` otherwise. -/
private theorem check_piece_indices_tco_exact :
    ∀ (n : Nat) (pieces : Slice (Usize × Slice U8)) (hashers_len : Usize),
      pieces.val.length = n →
      each.check_piece_indices_tco pieces hashers_len =
        if ∀ p ∈ pieces.val, p.1.val < hashers_len.val then ok () else fail panic := by
  intro n
  induction n with
  | zero =>
    intro pieces hashers_len hlen
    have hnil : pieces.val = [] := List.eq_nil_of_length_eq_zero hlen
    rw [each.check_piece_indices_tco.eq_def, slice_split_first_nil pieces hnil]
    simp [hnil]
  | succ n ih =>
    intro pieces hashers_len hlen
    cases hv : pieces.val with
    | nil => rw [hv] at hlen; simp at hlen
    | cons hd restL =>
      obtain ⟨rest, hsf, hrest_val⟩ := slice_split_first_cons pieces hd restL hv
      have hrest_len : rest.val.length = n := by rw [hrest_val]; rw [hv] at hlen; simpa using hlen
      rw [each.check_piece_indices_tco.eq_def, hsf, bind_ok]
      change (if hd.1 < hashers_len then each.check_piece_indices_tco rest hashers_len else _) = _
      by_cases hlt : hd.1 < hashers_len
      · have hlt' : hd.1.val < hashers_len.val := hlt
        rw [ite_pos hlt, ih rest hashers_len hrest_len]
        have hiff : (∀ p ∈ rest.val, p.1.val < hashers_len.val) ↔ (∀ p ∈ pieces.val, p.1.val < hashers_len.val) := by
          rw [hv, hrest_val]; constructor
          · intro hall p hp; rcases List.mem_cons.mp hp with rfl | hm; exact hlt'; exact hall p hm
          · intro hall p hp; exact hall p (List.mem_cons_of_mem _ hp)
        by_cases hr : ∀ p ∈ rest.val, p.1.val < hashers_len.val
        · have h1 := hiff.mp hr; rw [hv] at h1; rw [ite_pos hr, ite_pos h1]
        · have h1 : ¬ (∀ p ∈ hd :: restL, p.1.val < hashers_len.val) := fun h => hr (hiff.mpr (by rwa [hv]))
          rw [ite_neg hr, ite_neg h1]
      · have hnot : ¬ (∀ p ∈ hd :: restL, p.1.val < hashers_len.val) := by
          intro hall; exact hlt (hall hd (List.mem_cons_self ..))
        rw [ite_neg hlt, ite_neg hnot]
        simp only [core.fmt.rt.Argument.new_display, core.fmt.Arguments.new,
                   core.fmt.rt.Argument, core.fmt.Arguments, Bind.bind, bind_ok]

/-- Helper: `check_piece_indices` returns `ok ()` iff every piece index is `< hashers_len`,
    and `fail panic` otherwise. -/
private theorem check_piece_indices_exact :
    ∀ (k : Nat) (pieces : Slice (Usize × Slice U8)) (hashers_len : Usize),
      pieces.val.length ≤ k →
      each.check_piece_indices pieces hashers_len =
        if ∀ p ∈ pieces.val, p.1.val < hashers_len.val then ok () else fail panic := by
  intro k
  induction k with
  | zero =>
    intro pieces hashers_len hle
    have hlin : pieces.len ≤ each.PIECES_LINEAR_LIMIT := by
      unfold each.PIECES_LINEAR_LIMIT; change pieces.val.length ≤ 64; omega
    rw [each.check_piece_indices.eq_def]
    simp only [hlin, ↓reduceIte, check_piece_indices_tco_exact pieces.val.length pieces hashers_len rfl]
  | succ k ih =>
    intro pieces hashers_len hle
    by_cases hlin : pieces.len ≤ each.PIECES_LINEAR_LIMIT
    · rw [each.check_piece_indices.eq_def]
      simp only [hlin, ↓reduceIte, check_piece_indices_tco_exact pieces.val.length pieces hashers_len rfl]
    · have hgt : 64 < pieces.val.length := by
        unfold each.PIECES_LINEAR_LIMIT at hlin; change ¬ (pieces.val.length ≤ 64) at hlin; omega
      have hdiv := uscalar_div_ok pieces.len 2#usize (by decide)
      let midU : Usize := UScalar.ofNatCore (pieces.len.val / (2#usize : Usize).val)
          (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) pieces.len.hBounds)
      have hmid_val : midU.val = pieces.val.length / 2 := by simp [midU, Slice.len]
      obtain ⟨lo, hi, hsplit, hlo_val, hhi_val⟩ := slice_split_at_ok pieces midU (by rw [hmid_val]; exact Nat.div_le_self _ _)
      have hlo_len : lo.val.length ≤ k := by rw [hlo_val, List.length_take, hmid_val]; omega
      have hhi_len : hi.val.length ≤ k := by rw [hhi_val, List.length_drop, hmid_val]; omega
      have hsplit_list : pieces.val = lo.val ++ hi.val := by
        rw [hlo_val, hhi_val, List.take_append_drop]
      rw [each.check_piece_indices.eq_def]; simp only [hlin, ↓reduceIte]
      change (do let i2 ← pieces.len / 2#usize; _) = _
      rw [hdiv, m_ok_bind]
      change (do let p ← core.slice.Slice.split_at pieces midU; _) = _
      rw [hsplit, m_ok_bind]
      change (do each.check_piece_indices lo hashers_len; each.check_piece_indices hi hashers_len) = _
      rw [ih lo hashers_len hlo_len]
      by_cases hlo_ok : ∀ p ∈ lo.val, p.1.val < hashers_len.val
      · rw [ite_pos hlo_ok, m_ok_bind, ih hi hashers_len hhi_len]
        have hiff : (∀ p ∈ hi.val, p.1.val < hashers_len.val) ↔ (∀ p ∈ pieces.val, p.1.val < hashers_len.val) := by
          rw [hsplit_list]; constructor
          · intro hhi p hp; rcases List.mem_append.mp hp with hl | hr; exact hlo_ok p hl; exact hhi p hr
          · intro hall p hp; exact hall p (List.mem_append_right _ hp)
        by_cases hhi_ok : ∀ p ∈ hi.val, p.1.val < hashers_len.val
        · rw [ite_pos hhi_ok, ite_pos (hiff.mp hhi_ok)]
        · rw [ite_neg hhi_ok, ite_neg (fun h => hhi_ok (hiff.mpr h))]
      · have hnot : ¬ (∀ p ∈ pieces.val, p.1.val < hashers_len.val) := by
          intro hall; apply hlo_ok; intro p hp; exact hall p (by rw [hsplit_list]; exact List.mem_append_left _ hp)
        rw [ite_neg hlo_ok, m_fail_bind, ite_neg hnot]

/-- **Theorem (`throughput_update_each_refuses_oob`):** `throughput::update_each`
    panics BEFORE mutating any hasher whenever any piece index is `≥ hashers.len`. -/
theorem throughput_update_each_refuses_oob [host : CoreHost]
    (hashers : Slice incremental.Hasher) (pieces : Slice (Usize × Slice U8))
    (hoob : ∃ p ∈ pieces.val, hashers.val.length ≤ p.1.val) :
    each.update_each hashers pieces = fail panic := by
  have hnot : ¬ (∀ p ∈ pieces.val, p.1.val < hashers.len.val) := by
    intro hall; obtain ⟨p, hmem, hge⟩ := hoob
    have hlt := hall p hmem; simp [Slice.len] at hlt; omega
  unfold each.update_each each.update_turn
  change (do each.check_piece_indices pieces hashers.len; each.update_turn_checked hashers pieces) = _
  rw [check_piece_indices_exact pieces.val.length pieces hashers.len (Nat.le_refl _), ite_neg hnot, m_fail_bind]

/-- **Theorem (`throughput_update_each_exact`):** When every piece index is `< hashers.len`,
    `throughput::update_each` passes the extracted `check_piece_indices` guard and
    delegates to `each::update_turn_checked` (whose `StackVec`-based `gather`/`drain`
    scheduler is outside value-level extraction and modeled via `CoreHost`). -/
theorem throughput_update_each_exact [host : CoreHost]
    (hashers : Slice incremental.Hasher) (pieces : Slice (Usize × Slice U8))
    (hin : ∀ p ∈ pieces.val, p.1.val < hashers.val.length) :
    each.update_each hashers pieces = host.each_update_turn_checked hashers pieces := by
  have hin' : ∀ p ∈ pieces.val, p.1.val < hashers.len.val := by simpa [Slice.len] using hin
  unfold each.update_each each.update_turn each.update_turn_checked
  change (do each.check_piece_indices pieces hashers.len; host.each_update_turn_checked hashers pieces) = _
  rw [check_piece_indices_exact pieces.val.length pieces hashers.len (Nat.le_refl _), ite_pos hin', m_ok_bind]

/-- **Theorem (`throughput_finalize_each_refuses_mismatch`):** `throughput::finalize_each`
    panics whenever `hashers.len ≠ out.len`. -/
theorem throughput_finalize_each_refuses_mismatch [host : CoreHost] {H : Type}
    (bm : core.borrow.BorrowMut H incremental.Hasher)
    (hashers : Slice H) (out : Slice (Array U8 32#usize))
    (hne : hashers.val.length ≠ out.val.length) :
    each.finalize_each bm hashers out = fail panic := by
  have hne_u : ¬ (hashers.len = out.len) := by
    intro h; exact hne (by simpa [Slice.len] using congrArg UScalar.val h)
  unfold each.finalize_each
  simp only [hne_u, ↓reduceIte, core.fmt.Arguments.from_str, core.fmt.Arguments, Bind.bind, bind_ok]

/-- **Theorem (`throughput_finalize_each_empty`):** `throughput::finalize_each`
    returns `(hashers, out)` untouched when both slices are empty. -/
theorem throughput_finalize_each_empty [host : CoreHost] {H : Type}
    (bm : core.borrow.BorrowMut H incremental.Hasher)
    (hashers : Slice H) (out : Slice (Array U8 32#usize))
    (hemp_h : hashers.val.length = 0) (hemp_o : out.val.length = 0) :
    each.finalize_each bm hashers out = ok (hashers, out) := by
  have heq : hashers.len = out.len := UScalar.eq_of_val_eq (by simp [Slice.len, hemp_h, hemp_o])
  unfold each.finalize_each core.slice.Slice.is_empty
  simp only [heq, ↓reduceIte, hemp_h, decide_true, Bind.bind, bind_ok]

/-- **Theorem (`throughput_finalize_each_one`):** When `hashers.len = out.len = 1`,
    `throughput::finalize_each` borrows the sole hasher mutably, calls `take_root_hash`,
    writes the 32-byte digest to `out[0]`, and calls `reset` on the hasher. -/
theorem throughput_finalize_each_one [host : CoreHost] {H : Type}
    (bm : core.borrow.BorrowMut H incremental.Hasher)
    (hashers : Slice H) (out : Slice (Array U8 32#usize))
    (h0 : H) (hr hr2 hr3 : incremental.Hasher) (bback : incremental.Hasher → H) (dig : Hash)
    (hs_h : hashers.val = [h0]) (hlen_o : out.val.length = 1)
    (hbm : bm.borrow_mut h0 = ok (hr, bback))
    (htake : host.hasher_take_root_hash hr = ok (dig, hr2))
    (hreset : host.hasher_reset hr2 = ok hr3) :
    ∃ hashers1 out1,
      each.finalize_each bm hashers out = ok (hashers1, out1) ∧
      hashers1.val = [bback hr3] ∧
      out1.val = [dig] := by
  have hlen_h : hashers.val.length = 1 := by simp [hs_h]
  have heq : hashers.len = out.len := UScalar.eq_of_val_eq (by simp [Slice.len, hlen_h, hlen_o])
  have hlen1 : hashers.len = 1#usize := UScalar.eq_of_val_eq (by simp [Slice.len, hlen_h])
  have h1_le_max : 1 ≤ Usize.max := by
    have := sixtyfour_lt_usize_pow
    have hm : Usize.max = 2 ^ UScalarTy.Usize.numBits - 1 := by simp [Usize.max, UScalar.cMax, Usize.numBits]
    omega
  have hidx0 : Slice.index_mut_usize hashers 0#usize = ok (h0, fun x => Slice.from [x] (by simpa using h1_le_max)) := by
    unfold Slice.index_mut_usize
    have hget : Slice.index_usize hashers 0#usize = ok h0 := by
      unfold Slice.index_usize; simp [Slice.getElem?_Usize_eq, hs_h]
    rw [hget]; simp only [Bind.bind, bind_ok]
    congr 1; congr 1; funext x; apply Slice.ext
    simp [Slice.set, Slice.setAtNat, hs_h]
  have hupd0 : Slice.update out 0#usize dig = ok (Slice.from [dig] (by simpa using h1_le_max)) := by
    unfold Slice.update
    obtain ⟨o0, ho0⟩ : ∃ o0, out.val = [o0] := by
      cases hv : out.val with
      | nil => rw [hv] at hlen_o; simp at hlen_o
      | cons a tl =>
        cases tl with
        | nil => exact ⟨a, rfl⟩
        | cons _ _ => rw [hv] at hlen_o; simp at hlen_o
    have hget : (out.val)[(0#usize : Usize).val]? = some o0 := by simp [ho0]
    rw [hget]; dsimp only
    congr 1; apply Slice.ext; simp [ho0]
  refine ⟨Slice.from [bback hr3] (by simpa using h1_le_max), Slice.from [dig] (by simpa using h1_le_max), ?_, rfl, rfl⟩
  unfold each.finalize_each core.slice.Slice.is_empty Hash.as_bytes
  rw [ite_pos heq]
  have hne0 : ¬ (hashers.val.length = 0) := by omega
  have hempf : decide (hashers.val.length = 0) = false := decide_eq_false hne0
  rw [hempf, bind_ok, ite_neg (by decide : ¬ (false = true))]
  rw [ite_pos hlen1, hidx0, bind_ok, uncurry_mk]
  rw [hbm, bind_ok, uncurry_mk]
  unfold incremental.Hasher.take_root_hash incremental.Hasher.reset
  rw [htake, bind_ok, uncurry_mk, bind_ok, hupd0, bind_ok, hreset, bind_ok]

/-- Generic `Slice.index_mut` for `Range Usize` on any element type `T`. -/
private theorem slice_index_mut_range_ok_gen {T : Type _} (buf : Slice T) (a b : Usize)
    (hab : a.val ≤ b.val) (hblen : b.val ≤ buf.val.length) :
    ∃ sub back,
      core.slice.index.Slice.index_mut (core.slice.index.SliceIndexRangeUsizeSlice T) buf
        { start := a, «end» := b } = ok (sub, back) ∧
      sub.val = (buf.val.drop a.val).take (b.val - a.val) ∧
      sub.val.length = b.val - a.val ∧
      ∀ (rep : Slice T), rep.val.length = b.val - a.val →
        (back rep).val = buf.val.setSlice! a.val rep.val := by
  unfold core.slice.index.Slice.index_mut core.slice.index.SliceIndexRangeUsizeSlice
    core.slice.index.SliceIndexRangeUsizeSlice.index_mut
  dsimp only
  have h1 : a ≤ b := hab
  have h2 : b.val ≤ buf.length := by simpa using hblen
  simp only [h1, h2, and_self, ↓reduceIte]
  refine ⟨_, _, rfl, ?_, by simp [List.slice]; omega, fun rep _ => by simp [Slice.setSlice!]⟩
  simp [List.slice, Slice.from_val]

private theorem ord_usize_min_val_early (a b : Usize) :
    (core.cmp.impls.OrdUsize.min a b).val = min a.val b.val := by
  unfold core.cmp.impls.OrdUsize.min
  by_cases h : b.val < a.val
  · simp [h, Nat.min_eq_right (Nat.le_of_lt h)]
  · simp [h, Nat.min_eq_left (Nat.le_of_not_lt h)]

/-- Helper: inductive proof of `each::finalize_each_windows_loop` over 128-entry windows
    (including any trailing partial window `len % 128`). -/
private theorem finalize_each_windows_loop_exact [host : CoreHost] {H : Type}
    (bm : core.borrow.BorrowMut H incremental.Hasher)
    (resetFn : H → H) (digestFn : H → Array U8 32#usize)
    (hwin : ∀ (hc : Slice H) (oc : Slice (Array U8 32#usize)),
      1 ≤ hc.val.length → hc.val.length ≤ 128 → hc.val.length = oc.val.length →
      ∃ hc' oc',
        host.each_finalize_each_one_window bm hc oc = ok (hc', oc') ∧
        hc'.val.length = hc.val.length ∧ oc'.val.length = oc.val.length ∧
        (∀ k (hk : k < hc.val.length) (hk' : k < hc'.val.length), hc'.val[k]'hk' = resetFn (hc.val[k]'hk)) ∧
        (∀ k (hk : k < hc.val.length) (hk' : k < oc'.val.length), oc'.val[k]'hk' = digestFn (hc.val[k]'hk))) :
    ∀ (steps : Nat) (hashers : Slice H) (out : Slice (Array U8 32#usize)) (off : Usize),
      hashers.val.length = out.val.length →
      off.val ≤ hashers.val.length →
      hashers.val.length - off.val ≤ steps * 128 →
      ∃ hashers' out',
        each.finalize_each_windows_loop bm hashers out off = ok (hashers', out') ∧
        hashers'.val.length = hashers.val.length ∧
        out'.val.length = out.val.length ∧
        (∀ j (_hj : j < off.val) (hj' : j < hashers'.val.length) (hj0 : j < hashers.val.length),
          hashers'.val[j]'hj' = hashers.val[j]'hj0) ∧
        (∀ j (_hj : j < off.val) (hj' : j < out'.val.length) (hj0 : j < out.val.length),
          out'.val[j]'hj' = out.val[j]'hj0) ∧
        (∀ j (_hj1 : off.val ≤ j) (hj2 : j < hashers.val.length) (hj' : j < hashers'.val.length),
          hashers'.val[j]'hj' = resetFn (hashers.val[j]'hj2)) ∧
        (∀ j (_hj1 : off.val ≤ j) (hj2 : j < hashers.val.length) (hj' : j < out'.val.length),
          out'.val[j]'hj' = digestFn (hashers.val[j]'hj2)) := by
  intro steps
  induction steps with
  | zero =>
    intro hashers out off hlen hoff hrem
    have hge : ¬ (off < hashers.len) := by change ¬ (off.val < hashers.val.length); omega
    refine ⟨hashers, out, ?_, rfl, rfl, fun _ _ _ _ => rfl, fun _ _ _ _ => rfl,
            fun _ h1 h2 => by omega, fun _ h1 h2 => by omega⟩
    unfold each.finalize_each_windows_loop
    rw [Aeneas.Std.loop.eq_def]
    unfold each.finalize_each_windows_loop.body
    simp only [hge, ↓reduceIte, bind_ok]
  | succ steps ih =>
    intro hashers out off hlen hoff hrem
    by_cases hlt : off < hashers.len
    · have hlt' : off.val < hashers.val.length := hlt
      have hsub := uscalar_sub_ok hashers.len off (by simpa [Slice.len] using hoff)
      have hwsub := uscalar_wsub_eq hashers.len off (by simpa [Slice.len] using hoff)
      let remU : Usize := UScalar.ofNatCore (hashers.len.val - off.val) (by
        have := Nat.sub_le hashers.len.val off.val; exact Nat.lt_of_le_of_lt this hashers.len.hBounds)
      have hremU_val : remU.val = hashers.val.length - off.val := by simp [remU, Slice.len]
      let nU : Usize := core.cmp.impls.OrdUsize.min remU output_common.FINALIZE_BATCH
      have hn_val : nU.val = min (hashers.val.length - off.val) 128 := by
        have hfb : output_common.FINALIZE_BATCH.val = 128 := by unfold output_common.FINALIZE_BATCH; rfl
        rw [ord_usize_min_val_early, hremU_val, hfb]
      have hn_pos : 1 ≤ nU.val := by omega
      have hn_le128 : nU.val ≤ 128 := by omega
      have hend_le : off.val + nU.val ≤ hashers.val.length := by omega
      have hend_fit : off.val + nU.val ≤ UScalar.max .Usize :=
        Nat.le_trans hend_le (slice_len_le_max hashers)
      have hadd := uscalar_add_ok off nU hend_fit
      have hwadd := uscalar_wadd_eq off nU hend_fit
      let endU : Usize := UScalar.ofNatCore (off.val + nU.val) (lt_pow_of_le_max hend_fit)
      have hend_val : endU.val = off.val + nU.val := by simp [endU]
      obtain ⟨sH, backH, himH, hsH_val, hsH_len, hbackH⟩ :=
        slice_index_mut_range_ok_gen hashers off endU (by omega) (by omega)
      obtain ⟨sO, backO, himO, _, hsO_len, hbackO⟩ :=
        slice_index_mut_range_ok_gen out off endU (by omega) (by omega)
      obtain ⟨sH', sO', hcall, hsH'_len, hsO'_len, hsH'_at, hsO'_at⟩ :=
        hwin sH sO (by omega) (by omega) (by omega)
      let hashers1 := backH sH'
      let out1 := backO sO'
      have hh1_val : hashers1.val = hashers.val.setSlice! off.val sH'.val := hbackH sH' (by omega)
      have ho1_val : out1.val = out.val.setSlice! off.val sO'.val := hbackO sO' (by omega)
      have hh1_len : hashers1.val.length = hashers.val.length := by rw [hh1_val, List.length_setSlice!]
      have ho1_len : out1.val.length = out.val.length := by rw [ho1_val, List.length_setSlice!]
      obtain ⟨hashers', out', hrec, hh'_len, ho'_len, hh'_pre, ho'_pre, hh'_post, ho'_post⟩ :=
        ih hashers1 out1 endU (by omega) (by omega) (by
          rw [hh1_len, hend_val, hn_val]
          have : (steps + 1) * 128 = steps * 128 + 128 := by rw [Nat.add_mul, Nat.one_mul]
          omega)
      refine ⟨hashers', out', ?_, hh'_len.trans hh1_len, ho'_len.trans ho1_len, ?_, ?_, ?_, ?_⟩
      · unfold each.finalize_each_windows_loop
        rw [Aeneas.Std.loop.eq_def]
        have hbody : each.finalize_each_windows_loop.body bm hashers out off =
            ok (cont (hashers1, out1, endU)) := by
          unfold each.finalize_each_windows_loop.body
          simp only [hlt, ↓reduceIte, hsub, hwsub, Std.lift, Bind.bind, bind_ok,
                     show Usize.wrapping_sub = UScalar.wrapping_sub (ty := .Usize) from rfl,
                     show Usize.wrapping_add = UScalar.wrapping_add (ty := .Usize) from rfl]
          have hadd' : off + nU = ok endU := hadd
          have hwadd' : UScalar.wrapping_add off nU = endU := hwadd
          simp only [show core.cmp.impls.OrdUsize.min
            (UScalar.ofNatCore (hashers.len.val - off.val) (Nat.lt_of_le_of_lt (Nat.sub_le _ _) hashers.len.hBounds))
            output_common.FINALIZE_BATCH = nU from rfl, hadd', hwadd', Bind.bind, bind_ok]
          change (do let p ← core.slice.index.Slice.index_mut (core.slice.index.SliceIndexRangeUsizeSlice H) hashers { start := off, «end» := endU }; _) = _
          rw [himH]; simp only [Bind.bind, bind_ok]
          change (do let p ← core.slice.index.Slice.index_mut (core.slice.index.SliceIndexRangeUsizeSlice (Array U8 32#usize)) out { start := off, «end» := endU }; _) = _
          rw [himO]; simp only [Bind.bind, bind_ok]
          change (do let p ← host.each_finalize_each_one_window bm sH sO; _) = _
          rw [hcall]; simp only [Bind.bind, bind_ok]
          rfl
        dsimp only; rw [hbody, bind_ok]; exact hrec
      · intro j hj hj' hj0
        have hj1 : j < hashers1.val.length := by rw [hh1_len]; exact hj0
        rw [hh'_pre j (by omega) hj' hj1]
        simp only [hh1_val]; exact List.getElem_setSlice!_prefix hashers.val sH'.val off.val j ⟨hj, hj0⟩
      · intro j hj hj' hj0
        have hj1 : j < out1.val.length := by rw [ho1_len]; exact hj0
        rw [ho'_pre j (by omega) hj' hj1]
        simp only [ho1_val]; exact List.getElem_setSlice!_prefix out.val sO'.val off.val j ⟨hj, hj0⟩
      · intro j hj1 hj2 hj'
        by_cases hwin_j : j < endU.val
        · have hj_h1 : j < hashers1.val.length := by rw [hh1_len]; exact hj2
          rw [hh'_pre j hwin_j hj' hj_h1]
          simp only [hh1_val]
          rw [List.getElem_setSlice!_middle hashers.val sH'.val off.val j ⟨hj1, by omega, hj2⟩]
          rw [hsH'_at (j - off.val) (by omega) (by omega)]
          congr 1
          simp only [hsH_val, List.getElem_take, List.getElem_drop, show off.val + (j - off.val) = j by omega]
        · have hj_h1 : j < hashers1.val.length := by rw [hh1_len]; exact hj2
          rw [hh'_post j (by omega) hj_h1 hj']
          congr 1
          simp only [hh1_val]
          exact List.getElem_setSlice!_suffix hashers.val sH'.val off.val j ⟨by omega, hj2⟩
      · intro j hj1 hj2 hj'
        by_cases hwin_j : j < endU.val
        · have hj_o1 : j < out1.val.length := by rw [ho1_len]; omega
          rw [ho'_pre j hwin_j hj' hj_o1]
          simp only [ho1_val]
          rw [List.getElem_setSlice!_middle out.val sO'.val off.val j ⟨hj1, by omega, by omega⟩]
          rw [hsO'_at (j - off.val) (by omega) (by omega)]
          congr 1
          simp only [hsH_val, List.getElem_take, List.getElem_drop, show off.val + (j - off.val) = j by omega]
        · have hj_h1 : j < hashers1.val.length := by rw [hh1_len]; exact hj2
          rw [ho'_post j (by omega) hj_h1 hj']
          congr 1
          simp only [hh1_val]
          exact List.getElem_setSlice!_suffix hashers.val sH'.val off.val j ⟨by omega, hj2⟩
    · have hoff_eq : off.val = hashers.val.length := by change ¬ (off.val < hashers.val.length) at hlt; omega
      refine ⟨hashers, out, ?_, rfl, rfl, fun _ _ _ _ => rfl, fun _ _ _ _ => rfl,
              fun _ h1 h2 => by omega, fun _ h1 h2 => by omega⟩
      unfold each.finalize_each_windows_loop
      rw [Aeneas.Std.loop.eq_def]
      unfold each.finalize_each_windows_loop.body
      simp only [hlt, ↓reduceIte, bind_ok]

/-- **Theorem (`throughput_finalize_each_many`):** For ANY `hashers.len = out.len ≥ 2`
    (covering all full 128-entry windows and any trailing partial window, including
    127, 128, 129, 255, 256, 257), `throughput::finalize_each` tiles through
    `each::finalize_each_windows` and produces `hashers'[j] = resetFn hashers[j]` and
    `out'[j] = digestFn hashers[j]` in exact order for EVERY `j < hashers.len`. -/
theorem throughput_finalize_each_many [host : CoreHost] {H : Type}
    (bm : core.borrow.BorrowMut H incremental.Hasher)
    (hashers : Slice H) (out : Slice (Array U8 32#usize))
    (resetFn : H → H) (digestFn : H → Array U8 32#usize)
    (hlen : hashers.val.length = out.val.length) (hge2 : 2 ≤ hashers.val.length)
    (hwin : ∀ (hc : Slice H) (oc : Slice (Array U8 32#usize)),
      1 ≤ hc.val.length → hc.val.length ≤ 128 → hc.val.length = oc.val.length →
      ∃ hc' oc',
        host.each_finalize_each_one_window bm hc oc = ok (hc', oc') ∧
        hc'.val.length = hc.val.length ∧ oc'.val.length = oc.val.length ∧
        (∀ k (hk : k < hc.val.length) (hk' : k < hc'.val.length), hc'.val[k]'hk' = resetFn (hc.val[k]'hk)) ∧
        (∀ k (hk : k < hc.val.length) (hk' : k < oc'.val.length), oc'.val[k]'hk' = digestFn (hc.val[k]'hk))) :
    ∃ hashers' out',
      each.finalize_each bm hashers out = ok (hashers', out') ∧
      hashers'.val.length = hashers.val.length ∧
      out'.val.length = out.val.length ∧
      (∀ j (hj : j < hashers.val.length) (hj' : j < hashers'.val.length),
        hashers'.val[j]'hj' = resetFn (hashers.val[j]'hj)) ∧
      (∀ j (hj : j < hashers.val.length) (hj' : j < out'.val.length),
        out'.val[j]'hj' = digestFn (hashers.val[j]'hj)) := by
  have heq : hashers.len = out.len := UScalar.eq_of_val_eq (by simp [Slice.len, hlen])
  have hne0 : hashers.val.length ≠ 0 := by omega
  have hne1 : ¬ (out.len = 1#usize) := by
    intro h; have := congrArg UScalar.val h; simp [Slice.len] at this; omega
  obtain ⟨hashers', out', hloop, hh'_len, ho'_len, _, _, hh'_post, ho'_post⟩ :=
    finalize_each_windows_loop_exact bm resetFn digestFn hwin
      ((hashers.val.length + 127) / 128) hashers out 0#usize hlen (by simp) (by simp; omega)
  refine ⟨hashers', out', ?_, hh'_len, ho'_len,
          fun j hj hj' => hh'_post j (by simp) hj hj',
          fun j hj hj' => ho'_post j (by simp) hj hj'⟩
  unfold each.finalize_each core.slice.Slice.is_empty each.finalize_each_windows
  simp only [heq, ↓reduceIte, hne0, decide_false, Bool.false_eq_true, hne1, hloop, Bind.bind, bind_ok]

theorem u64_shr1_ok (x : U64) :
    x >>> 1#i32 = ok (UScalar.ofNatCore (x.val / 2) (by
      have := Nat.div_le_self x.val 2; have := x.hBounds; omega)) := by
  change UScalar.shiftRight_IScalar x 1#i32 = _
  unfold UScalar.shiftRight_IScalar UScalar.shiftRight
  have h0 : (1#i32 : I32).val ≥ 0 := by decide
  have hlt : (1#i32 : I32).val.toNat < UScalarTy.U64.numBits := by decide
  rw [ite_pos h0, ite_pos hlt]
  congr 1

theorem u64_wshr1_eq (x : U64) :
    U64.wrapping_shr x (IScalar.hcast .U32 1#i32) =
      UScalar.ofNatCore (x.val / 2) (by
        have := Nat.div_le_self x.val 2; have := x.hBounds; omega) := by
  apply UScalar.eq_of_val_eq
  rw [UScalar.ofNatCore_val_eq]
  unfold U64.wrapping_shr UScalar.wrapping_shr
  change (x.bv >>> ((IScalar.hcast .U32 1#i32).val % 64)).toNat = x.val / 2
  have h1 : (IScalar.hcast .U32 1#i32).val % 64 = 1 := by decide
  rw [h1, BitVec.toNat_ushiftRight, Nat.shiftRight_eq_div_pow, Nat.pow_one]
  rfl

/-- **Theorem (`parent_place_exact`):** For any valid subtree place `p` with
    encoded level `< 255` (`p / 2^56 < 255`), `parent_place p` succeeds (nonzero!)
    and returns exact `parentPlaceNat p`. -/
theorem parent_place_exact [host : CoreHost] (p : U64)
    (hlvl : p.val / 2 ^ 56 < 255) :
    throughput.parent_place p =
      ok (UScalar.ofNatCore (parentPlaceNat p.val) (parentPlaceNat_lt p.val hlvl)) := by
  let mask : U64 := UScalar.ofNatCore (2 ^ 56 - 1) (by decide)
  let step : U64 := UScalar.ofNatCore (2 ^ 56) (by decide)
  let hi : U64 := p &&& (~~~ mask)
  let lo : U64 := p &&& mask
  have hhi_val : hi.val = (p.val / 2 ^ 56) * 2 ^ 56 := by
    have hbv : hi.bv = p.bv &&& (~~~ mask.bv) := rfl
    change hi.bv.toNat = _
    rw [hbv, BitVec.toNat_and]
    have hnm : (~~~ mask.bv).toNat = (2 ^ 64 - 1) - (2 ^ 56 - 1) := by decide
    rw [hnm]
    have hp64 : p.bv.toNat < 2 ^ 64 := p.bv.isLt
    change p.bv.toNat &&& (2 ^ 64 - 2 ^ 56) = (p.bv.toNat / 2 ^ 56) * 2 ^ 56
    apply Nat.eq_of_testBit_eq; intro i
    rw [Nat.testBit_and]
    by_cases h56 : i < 56
    · have h1 : (2 ^ 64 - 2 ^ 56).testBit i = false := by
        have hdiv : (2 ^ 64 - 2 ^ 56) = (2 ^ 8 - 1) * 2 ^ 56 := by decide
        rw [hdiv, Nat.mul_comm, Nat.testBit_two_pow_mul]; simp [h56]
      have h2 : ((p.bv.toNat / 2 ^ 56) * 2 ^ 56).testBit i = false := by
        rw [Nat.mul_comm, Nat.testBit_two_pow_mul]; simp [h56]
      rw [h1, h2, Bool.and_false]
    · by_cases h64 : i < 64
      · have h1 : (2 ^ 64 - 2 ^ 56).testBit i = true := by
          have hdiv : (2 ^ 64 - 2 ^ 56) = (2 ^ 8 - 1) * 2 ^ 56 := by decide
          rw [hdiv, Nat.mul_comm, Nat.testBit_two_pow_mul]
          have hge : 56 ≤ i := by omega
          simp only [hge, decide_true, Bool.true_and]
          have hlt8 : i - 56 < 8 := by omega
          have h255 : (2 ^ 8 - 1 : Nat) = 255 := by decide
          rw [h255]
          exact nat_testBit_255 (i - 56) hlt8
        have h2 : ((p.bv.toNat / 2 ^ 56) * 2 ^ 56).testBit i = p.bv.toNat.testBit i := by
          rw [Nat.mul_comm, Nat.testBit_two_pow_mul]
          have hge : 56 ≤ i := by omega
          simp only [hge, decide_true, Bool.true_and, Nat.testBit_div_two_pow]
          congr 1; omega
        rw [h1, h2, Bool.and_true]
      · have hp0 : p.bv.toNat.testBit i = false := Nat.testBit_lt_two_pow (Nat.lt_of_lt_of_le hp64 (Nat.pow_le_pow_right (by decide) (by omega)))
        have hq0 : ((p.bv.toNat / 2 ^ 56) * 2 ^ 56).testBit i = false :=
          Nat.testBit_lt_two_pow (by have : (p.bv.toNat / 2 ^ 56) * 2 ^ 56 ≤ p.bv.toNat := Nat.div_mul_le_self _ _; exact Nat.lt_of_le_of_lt this (Nat.lt_of_lt_of_le hp64 (Nat.pow_le_pow_right (by decide) (by omega))))
        rw [hp0, hq0, Bool.false_and]
  have hlo_val : lo.val = p.val % 2 ^ 56 := by
    have hbv : lo.bv = p.bv &&& mask.bv := rfl
    change lo.bv.toNat = _
    rw [hbv, BitVec.toNat_and]
    have hm : mask.bv.toNat = 2 ^ 56 - 1 := by decide
    rw [hm, Nat.and_two_pow_sub_one_eq_mod]
    rfl
  have hadd1_le : hi.val + step.val ≤ UScalar.max .U64 := by
    rw [u64_max_eq, hhi_val]; have hstep : step.val = 2 ^ 56 := rfl; rw [hstep]; omega
  have hadd1 := uscalar_add_ok hi step hadd1_le
  have hwadd1 := uscalar_wadd_eq hi step hadd1_le
  let i4 : U64 := UScalar.ofNatCore (hi.val + step.val) (lt_pow_of_le_max hadd1_le)
  have hshr := u64_shr1_ok lo
  have hwshr := u64_wshr1_eq lo
  let i6 : U64 := UScalar.ofNatCore (lo.val / 2) (by have := Nat.div_le_self lo.val 2; have := lo.hBounds; omega)
  have hadd2_le : i4.val + i6.val ≤ UScalar.max .U64 := by
    rw [u64_max_eq]; simp only [i4, i6, UScalar.ofNatCore_val_eq, hhi_val, hlo_val]
    have hstep : step.val = 2 ^ 56 := rfl; rw [hstep]
    have hmod : p.val % 2 ^ 56 < 2 ^ 56 := Nat.mod_lt _ (by decide)
    omega
  have hadd2 := uscalar_add_ok i4 i6 hadd2_le
  have hwadd2 := uscalar_wadd_eq i4 i6 hadd2_le
  let i7 : U64 := UScalar.ofNatCore (i4.val + i6.val) (lt_pow_of_le_max hadd2_le)
  have hi7_val : i7.val = parentPlaceNat p.val := by
    simp only [i7, i4, i6, UScalar.ofNatCore_val_eq, hhi_val, hlo_val, parentPlaceNat]
    have hstep : step.val = 2 ^ 56 := rfl; rw [hstep]
    rw [Nat.add_mul, Nat.one_mul]
  have hi7_ne0 : i7 ≠ 0#u64 := by
    intro h; have := congrArg UScalar.val h; rw [hi7_val] at this
    have h0 : (0#u64 : U64).val = 0 := rfl
    rw [h0] at this
    unfold parentPlaceNat at this
    have : 0 < (p.val / 2 ^ 56 + 1) * 2 ^ 56 := Nat.mul_pos (Nat.succ_pos _) (by decide)
    omega
  have hne_b : (i7 != 0#u64) = true := by simp [bne_iff_ne, hi7_ne0]
  have hisz : (i7 == 0#u64) = false := by simp [beq_iff_eq, hi7_ne0]
  unfold throughput.parent_place throughput.nonzero_u64 core.num.nonzero.NonZero.get
    core.num.nonzero.NonZero.new core.option.Option.expect
  rw [bind_ok, index_mask_val, bind_ok, lift_ok, bind_ok, lift_ok, bind_ok]
  first | rw [u64_shl_1_56_ok, bind_ok] | rw [u64_wshl_1_56_eq, lift_ok, bind_ok]
  first | rw [hadd1, bind_ok] | rw [show U64.wrapping_add = UScalar.wrapping_add (ty := .U64) from rfl, hwadd1, lift_ok, bind_ok]
  rw [lift_ok, bind_ok]
  first | rw [hshr, bind_ok] | rw [hwshr, lift_ok, bind_ok]
  first | rw [hadd2, bind_ok] | rw [hwadd2, lift_ok, bind_ok]
  unfold massert
  rw [ite_pos hne_b, bind_ok]
  unfold IsZero.isZero instIsZeroU64; dsimp only
  rw [ite_neg (by simp [hisz] : ¬ ((i7 == 0#u64) = true)), bind_ok]
  unfold ofOption; dsimp only
  apply congrArg ok
  apply UScalar.eq_of_val_eq; rw [hi7_val, UScalar.ofNatCore_val_eq]

/-- **Theorems (`tree_hasher_parent_cvs_refuses_*` & `tree_hasher_parent_cvs_empty`):**
    Exact refusal semantics for odd children count, output length mismatch, odd first place,
    and empty fast path. -/
theorem tree_hasher_parent_cvs_refuses_odd_children [host : CoreHost]
    (th : throughput.TreeHasher) (children : Slice throughput.Cv)
    (out : Slice (Option throughput.Cv))
    (hodd : children.val.length % 2 ≠ 0) :
    throughput.TreeHasher.parent_cvs th children out = fail panic := by
  have hrem := uscalar_rem_ok children.len 2#usize (by decide)
  have hne0 : ¬ (UScalar.ofNatCore (children.len.val % (2#usize : Usize).val)
      (Nat.lt_trans (Nat.mod_lt _ (by decide)) (2#usize : Usize).hBounds) = 0#usize) := by
    intro h; have := congrArg UScalar.val h; simp [Slice.len] at this; exact hodd this
  unfold throughput.TreeHasher.parent_cvs
  simp only [hrem, Bind.bind, bind_ok, hne0, ↓reduceIte,
             core.fmt.Arguments.from_str, core.fmt.Arguments]

theorem tree_hasher_parent_cvs_refuses_out_len_mismatch [host : CoreHost]
    (th : throughput.TreeHasher) (children : Slice throughput.Cv)
    (out : Slice (Option throughput.Cv))
    (heven : children.val.length % 2 = 0) (hne : out.val.length ≠ children.val.length / 2) :
    throughput.TreeHasher.parent_cvs th children out = fail panic := by
  have hrem := uscalar_rem_ok children.len 2#usize (by decide)
  have hdiv := uscalar_div_ok children.len 2#usize (by decide)
  have hrem0 : UScalar.ofNatCore (children.len.val % (2#usize : Usize).val)
      (Nat.lt_trans (Nat.mod_lt _ (by decide)) (2#usize : Usize).hBounds) = 0#usize := by
    apply UScalar.eq_of_val_eq; simpa [Slice.len] using heven
  have hne_u : ¬ (out.len = UScalar.ofNatCore (children.len.val / (2#usize : Usize).val)
      (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) children.len.hBounds)) := by
    intro h; have := congrArg UScalar.val h; simp [Slice.len] at this; exact hne this
  unfold throughput.TreeHasher.parent_cvs
  simp only [hrem, hdiv, hrem0, Bind.bind, bind_ok, ↓reduceIte, hne_u,
             core.fmt.Arguments.from_str, core.fmt.Arguments]

/-- Helper: if every element of `l : List (Option T)` is `some`, then `sequenceOptions l`
    succeeds with the exact unwrapped list `vs` (`vs.map some = l`, `vs.length = l.length`). -/
private theorem sequenceOptions_of_all_some {T : Type _} (l : List (Option T))
    (hall : ∀ i (hi : i < l.length), ∃ v, l[i]'hi = some v) :
    ∃ vs : List T, sequenceOptions l = some vs ∧ vs.map some = l ∧ vs.length = l.length := by
  induction l with
  | nil => exact ⟨[], rfl, rfl, rfl⟩
  | cons x xs ih =>
    obtain ⟨v0, hv0⟩ := hall 0 (by simp)
    simp only [List.getElem_cons_zero] at hv0
    subst hv0
    obtain ⟨vs, hseq, hmap, hlen⟩ := ih (fun i hi => by
      obtain ⟨v, hv⟩ := hall (i + 1) (by simp; omega)
      exact ⟨v, by simpa using hv⟩)
    refine ⟨v0 :: vs, ?_, by simp [hmap], by simp [hlen]⟩
    simp [sequenceOptions, hseq]

/-- **Theorem (`tree_hasher_parent_cvs_empty`):** On empty children and empty output,
    `TreeHasher::parent_cvs` succeeds with an empty `Slice Cv` and faithful writeback
    `fun res' => res'.map some`. -/
theorem tree_hasher_parent_cvs_empty [host : CoreHost]
    (th : throughput.TreeHasher) (children : Slice throughput.Cv)
    (out : Slice (Option throughput.Cv))
    (hemp_c : children.val.length = 0) (hemp_o : out.val.length = 0) :
    ∃ (res : Slice throughput.Cv) (back : Slice throughput.Cv → Slice (Option throughput.Cv)),
      throughput.TreeHasher.parent_cvs th children out = ok (res, back) ∧
      res.val = [] ∧
      res.val.length = 0 ∧
      ∀ (res' : Slice throughput.Cv), (back res').val = res'.val.map some := by
  have hrem := uscalar_rem_ok children.len 2#usize (by decide)
  have hdiv := uscalar_div_ok children.len 2#usize (by decide)
  have hrem0 : UScalar.ofNatCore (children.len.val % (2#usize : Usize).val)
      (Nat.lt_trans (Nat.mod_lt _ (by decide)) (2#usize : Usize).hBounds) = 0#usize := by
    apply UScalar.eq_of_val_eq; simp [Slice.len, hemp_c]
  have heq_o : out.len = UScalar.ofNatCore (children.len.val / (2#usize : Usize).val)
      (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) children.len.hBounds) := by
    apply UScalar.eq_of_val_eq; simp [Slice.len, hemp_c, hemp_o]
  have hnil_c : children.val = [] := List.eq_nil_of_length_eq_zero hemp_c
  have hnil_o : out.val = [] := List.eq_nil_of_length_eq_zero hemp_o
  have hle0 : ([] : List throughput.Cv).length ≤ Usize.max := by simp
  refine ⟨Slice.from [] hle0,
          fun res' => Slice.from (res'.val.map some) (by rw [List.length_map]; exact res'.property),
          ?_, by simp [Slice.from_val], by simp [Slice.from_val], fun _ => by simp [Slice.from_val]⟩
  unfold throughput.TreeHasher.parent_cvs core.slice.Slice.first throughput.TreeHasher.assume_init_cvs_mut
  simp only [hrem, hdiv, hrem0, heq_o, ↓reduceIte, Bind.bind, bind_ok, hnil_c, List.head?_nil,
             hnil_o, sequenceOptions, hle0, ↓reduceDIte]

theorem tree_hasher_parent_cvs_refuses_odd_first [host : CoreHost]
    (th : throughput.TreeHasher) (children : Slice throughput.Cv)
    (out : Slice (Option throughput.Cv)) (first : throughput.Cv) (tl : List throughput.Cv)
    (hcons : children.val = first :: tl)
    (heven : children.val.length % 2 = 0) (hout : out.val.length = children.val.length / 2)
    (hodd_base : (first.place &&& 1#u64) ≠ 0#u64) :
    throughput.TreeHasher.parent_cvs th children out = fail panic := by
  have hrem := uscalar_rem_ok children.len 2#usize (by decide)
  have hdiv := uscalar_div_ok children.len 2#usize (by decide)
  have hrem0 : UScalar.ofNatCore (children.len.val % (2#usize : Usize).val)
      (Nat.lt_trans (Nat.mod_lt _ (by decide)) (2#usize : Usize).hBounds) = 0#usize := by
    apply UScalar.eq_of_val_eq; simpa [Slice.len] using heven
  have heq_o : out.len = UScalar.ofNatCore (children.len.val / (2#usize : Usize).val)
      (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) children.len.hBounds) := by
    apply UScalar.eq_of_val_eq; simpa [Slice.len] using hout
  unfold throughput.TreeHasher.parent_cvs core.slice.Slice.first core.num.nonzero.NonZero.get
  simp only [hrem, hdiv, hrem0, heq_o, ↓reduceIte, Bind.bind, bind_ok, hcons, List.head?_cons,
             Std.lift, hodd_base, core.fmt.rt.Argument.new_debug, core.fmt.Arguments.new,
             core.fmt.rt.Argument, core.fmt.Arguments]


section
open Classical
/-- Helper: `parent_cvs_loop0` checks `children[k].place == base + k` for every remaining child `k`. -/
private theorem parent_cvs_loop0_spec [host : CoreHost]
    (children : Slice throughput.Cv) (base : U64)
    (hbase : base.val + children.val.length ≤ UScalar.max .U64) :
    ∀ (rem : Nat) (idx : Nat) (cnt : Usize),
      idx + rem = children.val.length →
      cnt.val = idx →
      throughput.TreeHasher.parent_cvs_loop0 ⟨⟨children, idx⟩, cnt⟩ base =
        if ∀ j, idx ≤ j → ∀ (hj : j < children.val.length), (children.val[j]'hj).place.val = base.val + j then
          ok ()
        else fail panic := by
  intro rem
  induction rem with
  | zero =>
    intro idx cnt hsum hcnt
    have hge : children.val.length ≤ idx := by omega
    have hall : ∀ j, idx ≤ j → ∀ (hj : j < children.val.length), (children.val[j]'hj).place.val = base.val + j := by
      intro j hj1 hj2; omega
    rw [throughput.TreeHasher.parent_cvs_loop0.eq_def, Aeneas.Std.loop.eq_def]
    have hnot : ¬ (idx < children.len.val) := by simp [Slice.len]; omega
    have hbody0 : throughput.TreeHasher.parent_cvs_loop0.body base ⟨⟨children, idx⟩, cnt⟩ = ok (done ()) := by
      unfold throughput.TreeHasher.parent_cvs_loop0.body
        core_api.core.iter.adapters.enumerate.IteratorEnumerate.next
        core_api.core.iter.EnumStep.step
        core_api.core.iter.instEnumStepIteratorProdOptionUsizeEnumerate
        Aeneas.Std.core.iter.adapters.enumerate.IteratorEnumerate.next
        Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter
        Aeneas.Std.core.slice.iter.IteratorSliceIter.next
      simp only [hnot, ↓reduceDIte, bind_ok, m_ok_bind, uncurry_mk]
    change (do let r ← throughput.TreeHasher.parent_cvs_loop0.body base ⟨⟨children, idx⟩, cnt⟩; _) = _
    rw [hbody0, m_ok_bind]; rw [ite_pos hall]
  | succ rem ih =>
    intro idx cnt hsum hcnt
    have hlt : idx < children.val.length := by omega
    have hlt_len : idx < children.len.val := by simpa [Slice.len] using hlt
    have hcnt1_le : cnt.val + 1 ≤ UScalar.max .Usize := by
      have := slice_len_le_max children; omega
    have hcnt_add := uscalar_add_ok cnt 1#usize (by simpa using hcnt1_le)
    have hcast_k : (UScalar.cast .U64 cnt).val = idx := by
      rw [UScalar.cast_val_eq, hcnt]
      have h64 : idx < 2 ^ UScalarTy.U64.numBits := by
        have := lt_pow_of_le_max hbase; omega
      exact Nat.mod_eq_of_lt h64
    have hadd_le : base.val + (UScalar.cast .U64 cnt).val ≤ UScalar.max .U64 := by rw [hcast_k]; omega
    have hb_add := uscalar_add_ok base (UScalar.cast .U64 cnt) hadd_le
    have hb_wadd := uscalar_wadd_eq base (UScalar.cast .U64 cnt) hadd_le
    let child := children.val[idx]'hlt
    let expU : U64 := UScalar.ofNatCore (base.val + (UScalar.cast .U64 cnt).val) (lt_pow_of_le_max hadd_le)
    have hexp_val : expU.val = base.val + idx := by simp [expU, hcast_k]
    let nextIt : core.iter.adapters.enumerate.Enumerate (core.slice.iter.Iter throughput.Cv) :=
      ⟨⟨children, idx + 1⟩, UScalar.ofNatCore (cnt.val + (1#usize : Usize).val) (lt_pow_of_le_max hcnt1_le)⟩
    have hstep : core_api.core.iter.adapters.enumerate.IteratorEnumerate.next
        (Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter throughput.Cv)
        ⟨⟨children, idx⟩, cnt⟩ = ok (some (cnt, child), nextIt) := by
      change Aeneas.Std.core.iter.adapters.enumerate.IteratorEnumerate.next
        (Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter throughput.Cv)
        ⟨⟨children, idx⟩, cnt⟩ = _
      unfold Aeneas.Std.core.iter.adapters.enumerate.IteratorEnumerate.next
        Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter
        Aeneas.Std.core.slice.iter.IteratorSliceIter.next
      simp only [hlt_len, ↓reduceDIte, bind_ok, hcnt_add]
      rfl
    rw [throughput.TreeHasher.parent_cvs_loop0.eq_def, Aeneas.Std.loop.eq_def]
    by_cases hmatch : child.place.val = base.val + idx
    · have heq_u : child.place = expU := UScalar.eq_of_val_eq (by rw [hmatch, hexp_val])
      have hbody : throughput.TreeHasher.parent_cvs_loop0.body base ⟨⟨children, idx⟩, cnt⟩ = ok (cont nextIt) := by
        unfold throughput.TreeHasher.parent_cvs_loop0.body
        rw [hstep, bind_ok, uncurry_mk]; dsimp only
        rw [uncurry_mk]
        unfold core.num.nonzero.NonZero.get
        rw [bind_ok, lift_ok, bind_ok]
        first | rw [hb_add, bind_ok] | rw [show U64.wrapping_add = UScalar.wrapping_add (ty := .U64) from rfl, hb_wadd, lift_ok, bind_ok]
        rw [ite_pos heq_u]
      change (do let r ← throughput.TreeHasher.parent_cvs_loop0.body base ⟨⟨children, idx⟩, cnt⟩; _) = _
      rw [hbody, m_ok_bind]
      change throughput.TreeHasher.parent_cvs_loop0 nextIt base = _
      rw [ih (idx + 1) _ (by omega) (by simp [nextIt, hcnt])]
      split_ifs with h1 h2 h2
      · rfl
      · exfalso; apply h2; intro j hj1 hj2
        by_cases hje : j = idx
        · subst hje; exact hmatch
        · exact h1 j (by omega) hj2
      · exfalso; apply h1; intro j hj1 hj2; exact h2 j (by omega) hj2
      · rfl
    · have hne_u : ¬ (child.place = expU) := fun h => hmatch (by rw [← hexp_val]; exact congrArg UScalar.val h)
      have hnotall : ¬ (∀ j, idx ≤ j → ∀ (hj : j < children.val.length), (children.val[j]'hj).place.val = base.val + j) :=
        fun h => hmatch (h idx (Nat.le_refl _) hlt)
      have hbody : throughput.TreeHasher.parent_cvs_loop0.body base ⟨⟨children, idx⟩, cnt⟩ = fail panic := by
        unfold throughput.TreeHasher.parent_cvs_loop0.body
        rw [hstep, bind_ok, uncurry_mk]; dsimp only
        rw [uncurry_mk]
        unfold core.num.nonzero.NonZero.get
        rw [bind_ok, lift_ok, bind_ok]
        first | rw [hb_add, bind_ok] | rw [show U64.wrapping_add = UScalar.wrapping_add (ty := .U64) from rfl, hb_wadd, lift_ok, bind_ok]
        rw [ite_neg hne_u]
        simp only [core.fmt.rt.Argument.new_display, core.fmt.rt.Argument.new_debug,
                   core.fmt.Arguments.new, core.fmt.rt.Argument, core.fmt.Arguments, bind_ok]
      change (do let r ← throughput.TreeHasher.parent_cvs_loop0.body base ⟨⟨children, idx⟩, cnt⟩; _) = _
      rw [hbody, m_fail_bind, ite_neg hnotall]
end

/-- **Theorem (`tree_hasher_parent_cvs_refuses_nonconsecutive`):** `TreeHasher::parent_cvs`
    panics if any child's place disagrees with `children[0].place + k`. -/
theorem tree_hasher_parent_cvs_refuses_nonconsecutive [host : CoreHost]
    (th : throughput.TreeHasher) (children : Slice throughput.Cv)
    (out : Slice (Option throughput.Cv)) (first : throughput.Cv) (tl : List throughput.Cv)
    (hcons : children.val = first :: tl)
    (heven : children.val.length % 2 = 0) (hout : out.val.length = children.val.length / 2)
    (heven_base : (first.place &&& 1#u64) = 0#u64)
    (hbase : first.place.val + children.val.length ≤ UScalar.max .U64)
    (hbad : ∃ (j : Nat) (hj : j < children.val.length), (children.val[j]'hj).place.val ≠ first.place.val + j) :
    throughput.TreeHasher.parent_cvs th children out = fail panic := by
  have hrem := uscalar_rem_ok children.len 2#usize (by decide)
  have hdiv := uscalar_div_ok children.len 2#usize (by decide)
  have hrem0 : UScalar.ofNatCore (children.len.val % (2#usize : Usize).val)
      (Nat.lt_trans (Nat.mod_lt _ (by decide)) (2#usize : Usize).hBounds) = 0#usize := by
    apply UScalar.eq_of_val_eq; simpa [Slice.len] using heven
  have heq_o : out.len = UScalar.ofNatCore (children.len.val / (2#usize : Usize).val)
      (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) children.len.hBounds) := by
    apply UScalar.eq_of_val_eq; simpa [Slice.len] using hout
  have hloop0 := parent_cvs_loop0_spec children first.place hbase children.val.length 0 0#usize (by omega) rfl
  have hnotall : ¬ (∀ j, 0 ≤ j → ∀ (hj : j < children.val.length), (children.val[j]'hj).place.val = first.place.val + j) := by
    obtain ⟨j, hj, hne⟩ := hbad; intro hall; exact hne (hall j (Nat.zero_le _) hj)
  simp only [hnotall, ↓reduceIte] at hloop0
  unfold throughput.TreeHasher.parent_cvs core.slice.Slice.first core.num.nonzero.NonZero.get
  dsimp only
  rw [hrem, bind_ok, hrem0, ite_pos rfl, hdiv, bind_ok, ite_pos heq_o]
  simp only [hcons, List.head?_cons, lift_ok, bind_ok, heven_base, ↓reduceIte]
  have hiter : core.slice.Slice.iter children = ok ⟨children, 0⟩ := rfl
  have henum : core_api.core.iter.traits.iterator.Iterator.enumerate.trait_default
      (Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter throughput.Cv) ⟨children, 0⟩ =
      ok ⟨⟨children, 0⟩, 0#usize⟩ := rfl
  rw [hiter, bind_ok, henum, bind_ok, hloop0, bind_fail]


/-- Helper: `parent_cvs_loop1_loop0` copies `children[c_off + i].value` into `values[i]` for `i < c_len`. -/
private theorem parent_cvs_loop1_loop0_exact [host : CoreHost]
    (children : Slice throughput.Cv) (c_off c_len : Usize)
    (hbound : c_off.val + c_len.val ≤ children.val.length) (h32 : c_len.val ≤ 32) :
    ∀ (rem : Nat) (i : Usize) (values : Array (Array U8 32#usize) 32#usize),
      i.val + rem = c_len.val →
      (∀ t (ht : t < i.val) (htv : t < values.val.length) (htc : c_off.val + t < children.val.length),
        values.val[t]'htv = (children.val[c_off.val + t]'htc).value) →
      ∃ values',
        throughput.TreeHasher.parent_cvs_loop1_loop0 children values c_off c_len i = ok values' ∧
        ∀ t (ht : t < c_len.val) (htv : t < values'.val.length) (htc : c_off.val + t < children.val.length),
          values'.val[t]'htv = (children.val[c_off.val + t]'htc).value := by
  intro rem
  induction rem with
  | zero =>
    intro i values hsum hinv
    refine ⟨values, ?_, fun t ht htv htc => hinv t (by omega) htv htc⟩
    rw [throughput.TreeHasher.parent_cvs_loop1_loop0.eq_def, Aeneas.Std.loop.eq_def]
    dsimp only
    unfold throughput.TreeHasher.parent_cvs_loop1_loop0.body
    have hnot : ¬ (i < c_len) := by intro h; change i.val < c_len.val at h; omega
    simp only [hnot, ↓reduceIte, Bind.bind, bind_ok]
  | succ rem ih =>
    intro i values hsum hinv
    have hlt : i < c_len := by change i.val < c_len.val; omega
    have hadd_c_le : c_off.val + i.val ≤ UScalar.max .Usize :=
      Nat.le_trans (by omega) (slice_len_le_max children)
    have hadd_c := uscalar_add_ok c_off i hadd_c_le
    have hwadd_c := uscalar_wadd_eq c_off i hadd_c_le
    have hadd_i_le : i.val + (1#usize : Usize).val ≤ UScalar.max .Usize := by
      have := slice_len_le_max children
      have h1 : (1#usize : Usize).val = 1 := rfl
      omega
    have hadd_i := uscalar_add_ok i 1#usize hadd_i_le
    have hwadd_i := uscalar_wadd_eq i 1#usize hadd_i_le
    have hlt_c : c_off.val + i.val < children.val.length := by omega
    let ch := children.val[c_off.val + i.val]'hlt_c
    have hidx_c : Slice.index_usize children (UScalar.ofNatCore (c_off.val + i.val) (lt_pow_of_le_max hadd_c_le)) = ok ch := by
      unfold Slice.index_usize
      simp only [Slice.getElem?_Usize_eq, UScalar.ofNatCore_val_eq, List.getElem?_eq_getElem hlt_c]
      rfl
    have hlt_v : i.val < values.val.length := by
      have hv : values.val.length = (32#usize : Usize).val := values.property
      have h32v : (32#usize : Usize).val = 32 := rfl
      omega
    let values1 : Array (Array U8 32#usize) 32#usize := values.set i ch.value
    have hupd_v : Array.update values i ch.value = ok values1 := by
      unfold Array.update
      rw [Array.getElem?_Usize_eq, List.getElem?_eq_getElem hlt_v]
      rfl
    let i1 : Usize := UScalar.ofNatCore (i.val + (1#usize : Usize).val) (lt_pow_of_le_max hadd_i_le)
    have hinv1 : ∀ t (ht : t < i1.val) (htv : t < values1.val.length) (htc : c_off.val + t < children.val.length),
        values1.val[t]'htv = (children.val[c_off.val + t]'htc).value := by
      intro t ht htv htc
      have ht' : t < i.val + 1 := by simpa [i1] using ht
      by_cases hteq : t = i.val
      · subst hteq; simp [values1, Array.set, ch]
      · have htl : t < i.val := by omega
        have htv0 : t < values.val.length := by simpa [values1, Array.set] using htv
        have hset : values1.val[t]'htv = values.val[t]'htv0 := by
          simp [values1, Array.set, List.getElem_set_ne (by omega : i.val ≠ t)]
        rw [hset]; exact hinv t htl htv0 htc
    obtain ⟨values', hrec, hpost⟩ := ih i1 values1 (by simp [i1]; omega) hinv1
    refine ⟨values', ?_, hpost⟩
    rw [throughput.TreeHasher.parent_cvs_loop1_loop0.eq_def, Aeneas.Std.loop.eq_def]
    dsimp only
    have hbody : throughput.TreeHasher.parent_cvs_loop1_loop0.body children c_off c_len values i =
        ok (cont (values1, i1)) := by
      unfold throughput.TreeHasher.parent_cvs_loop1_loop0.body
      rw [ite_pos hlt]
      simp only [lift_ok, bind_ok,
                 show Usize.wrapping_add = UScalar.wrapping_add (ty := .Usize) from rfl,
                 hadd_c, hwadd_c, hidx_c, hupd_v, hadd_i, hwadd_i]
      rfl
    rw [hbody, bind_ok]
    exact hrec

/-- Helper: `parent_cvs_loop1_loop1` writes `p_len` labeled `Cv`s into `out[p_off .. p_off + p_len]`. -/
private theorem parent_cvs_loop1_loop1_exact [host : CoreHost]
    (children : Slice throughput.Cv) (parents : Array (Array U8 32#usize) 16#usize)
    (c_off p_off p_len : Usize)
    (h16 : p_len.val ≤ 16)
    (hcbound : c_off.val + 2 * p_len.val ≤ children.val.length)
    (hlvl : ∀ k (hk : k < children.val.length), (children.val[k]'hk).place.val / 2 ^ 56 < 255) :
    ∀ (rem : Nat) (j : Usize) (out : Slice (Option throughput.Cv)),
      j.val + rem = p_len.val →
      p_off.val + p_len.val ≤ out.val.length →
      ∃ out',
        throughput.TreeHasher.parent_cvs_loop1_loop1 children out parents c_off p_off p_len j = ok out' ∧
        out'.val.length = out.val.length ∧
        (∀ idx (_h : idx < p_off.val + j.val ∨ p_off.val + p_len.val ≤ idx)
          (hi' : idx < out'.val.length) (hi0 : idx < out.val.length),
          out'.val[idx]'hi' = out.val[idx]'hi0) ∧
        (∀ t (ht1 : j.val ≤ t) (ht2 : t < p_len.val)
          (ho' : p_off.val + t < out'.val.length)
          (hp : t < parents.val.length)
          (hc : c_off.val + 2 * t < children.val.length),
          out'.val[p_off.val + t]'ho' =
            some { value := parents.val[t]'hp,
                   place := UScalar.ofNatCore (parentPlaceNat (children.val[c_off.val + 2 * t]'hc).place.val)
                     (parentPlaceNat_lt _ (hlvl (c_off.val + 2 * t) hc)) }) := by
  intro rem
  induction rem with
  | zero =>
    intro j out hsum hobound
    refine ⟨out, ?_, rfl, fun _ _ _ _ => rfl, fun t ht1 ht2 => by omega⟩
    rw [throughput.TreeHasher.parent_cvs_loop1_loop1.eq_def, Aeneas.Std.loop.eq_def]
    dsimp only
    unfold throughput.TreeHasher.parent_cvs_loop1_loop1.body
    have hnot : ¬ (j < p_len) := by intro h; change j.val < p_len.val at h; omega
    simp only [hnot, ↓reduceIte, Bind.bind, bind_ok]
  | succ rem ih =>
    intro j out hsum hobound
    have hlt : j < p_len := by change j.val < p_len.val; omega
    have hadd_p_le : p_off.val + j.val ≤ UScalar.max .Usize :=
      Nat.le_trans (by omega) (slice_len_le_max out)
    have hadd_p := uscalar_add_ok p_off j hadd_p_le
    have hwadd_p := uscalar_wadd_eq p_off j hadd_p_le
    have hmul_le : (2#usize : Usize).val * j.val ≤ UScalar.max .Usize :=
      Nat.le_trans (by change 2 * j.val ≤ children.val.length; omega) (slice_len_le_max children)
    have hmul := uscalar_mul_ok 2#usize j hmul_le
    have hwmul := uscalar_wmul_eq 2#usize j hmul_le
    let twoJ : Usize := UScalar.ofNatCore ((2#usize : Usize).val * j.val) (lt_pow_of_le_max hmul_le)
    have hadd_c_le : c_off.val + twoJ.val ≤ UScalar.max .Usize :=
      Nat.le_trans (by simp [twoJ]; omega) (slice_len_le_max children)
    have hadd_c := uscalar_add_ok c_off twoJ hadd_c_le
    have hwadd_c := uscalar_wadd_eq c_off twoJ hadd_c_le
    have hadd_j_le : j.val + (1#usize : Usize).val ≤ UScalar.max .Usize := by
      have := slice_len_le_max out
      have h1 : (1#usize : Usize).val = 1 := rfl
      omega
    have hadd_j := uscalar_add_ok j 1#usize hadd_j_le
    have hwadd_j := uscalar_wadd_eq j 1#usize hadd_j_le
    have hlt_o : p_off.val + j.val < out.val.length := by omega
    have hlt_p : j.val < parents.val.length := by
      have hp : parents.val.length = (16#usize : Usize).val := parents.property
      have h16v : (16#usize : Usize).val = 16 := rfl
      omega
    have hlt_c : c_off.val + 2 * j.val < children.val.length := by omega
    let pIdx : Usize := UScalar.ofNatCore (p_off.val + j.val) (lt_pow_of_le_max hadd_p_le)
    let cIdx : Usize := UScalar.ofNatCore (c_off.val + twoJ.val) (lt_pow_of_le_max hadd_c_le)
    let pVal := parents.val[j.val]'hlt_p
    let ch := children.val[c_off.val + 2 * j.val]'hlt_c
    have hidx_o : Slice.index_mut_usize out pIdx = ok (out.val[p_off.val + j.val]'hlt_o, fun v => out.set pIdx v) := by
      unfold Slice.index_mut_usize
      have hget : Slice.index_usize out pIdx = ok (out.val[p_off.val + j.val]'hlt_o) := by
        unfold Slice.index_usize
        simp only [Slice.getElem?_Usize_eq, pIdx, UScalar.ofNatCore_val_eq, List.getElem?_eq_getElem hlt_o]
      rw [hget, m_ok_bind]
    have hidx_p : Array.index_usize parents j = ok pVal := by
      unfold Array.index_usize
      simp only [Array.getElem?_Usize_eq, List.getElem?_eq_getElem hlt_p]
      rfl
    have hidx_c : Slice.index_usize children cIdx = ok ch := by
      unfold Slice.index_usize
      have hc_eq : cIdx.val = c_off.val + 2 * j.val := by simp [cIdx, twoJ]
      simp only [Slice.getElem?_Usize_eq, hc_eq, List.getElem?_eq_getElem hlt_c]
      rfl
    have hpp := parent_place_exact ch.place (hlvl (c_off.val + 2 * j.val) hlt_c)
    let newCv : throughput.Cv := {
      value := pVal,
      place := UScalar.ofNatCore (parentPlaceNat ch.place.val) (parentPlaceNat_lt _ (hlvl (c_off.val + 2 * j.val) hlt_c))
    }
    let out1 := out.set pIdx (some newCv)
    have hout1_len : out1.val.length = out.val.length := by simp [out1, Slice.set]
    let j1 : Usize := UScalar.ofNatCore (j.val + (1#usize : Usize).val) (lt_pow_of_le_max hadd_j_le)
    obtain ⟨out', hrec, hout'_len, hout'_out, hout'_in⟩ :=
      ih j1 out1 (by simp [j1]; omega) (by rw [hout1_len]; exact hobound)
    refine ⟨out', ?_, hout'_len.trans hout1_len, ?_, ?_⟩
    · rw [throughput.TreeHasher.parent_cvs_loop1_loop1.eq_def, Aeneas.Std.loop.eq_def]
      dsimp only
      have hbody : throughput.TreeHasher.parent_cvs_loop1_loop1.body children parents c_off p_off p_len out j =
          ok (cont (out1, j1)) := by
        unfold throughput.TreeHasher.parent_cvs_loop1_loop1.body core.mem.maybe_uninit.MaybeUninit.write
        rw [ite_pos hlt]
        first | rw [hadd_p, bind_ok] | rw [show Usize.wrapping_add = UScalar.wrapping_add (ty := .Usize) from rfl, hwadd_p, lift_ok, bind_ok]
        rw [hidx_o, bind_ok, uncurry_mk, hidx_p, bind_ok]
        first | rw [hmul, bind_ok] | rw [show Usize.wrapping_mul = UScalar.wrapping_mul (ty := .Usize) from rfl, hwmul, lift_ok, bind_ok]
        first | rw [hadd_c, bind_ok] | rw [hwadd_c, lift_ok, bind_ok]
        rw [hidx_c, bind_ok, hpp, bind_ok, bind_ok, uncurry_mk]
        first | rw [hadd_j, bind_ok] | rw [hwadd_j, lift_ok, bind_ok]
      rw [hbody, bind_ok]
      exact hrec
    · intro idx hidx hi' hi0
      have hi1 : idx < out1.val.length := by rw [hout1_len]; exact hi0
      have hout_o := hout'_out idx (by simp [j1]; rcases hidx with h | h <;> [left; right] <;> omega) hi' hi1
      rw [hout_o]
      have hne : pIdx.val ≠ idx := by simp [pIdx]; rcases hidx with h | h <;> omega
      exact Slice.getElem_Nat_setAtNat_ne out pIdx.val idx (some newCv) ⟨hne, hi0⟩
    · intro t ht1 ht2 ho' hp hc
      by_cases hteq : t = j.val
      · subst hteq
        have hi1 : p_off.val + j.val < out1.val.length := by rw [hout1_len]; omega
        have hout_o := hout'_out (p_off.val + j.val) (by left; simp [j1]) ho' hi1
        rw [hout_o]
        exact Slice.getElem_Nat_setAtNat_eq out (p_off.val + j.val) (some newCv) (by simpa using hlt_o)
      · exact hout'_in t (by simp [j1]; omega) ht2 ho' hp hc


theorem parent_cvs_pairs_16 : throughput.TreeHasher.parent_cvs.PAIRS = 16#usize := by
  unfold throughput.TreeHasher.parent_cvs.PAIRS; rfl

theorem parent_cvs_pairs_val : throughput.TreeHasher.parent_cvs.PAIRS.val = 16 := by
  rw [parent_cvs_pairs_16]; rfl

theorem ord_usize_min_val (a b : Usize) : (core.cmp.impls.OrdUsize.min a b).val = min a.val b.val := by
  unfold core.cmp.impls.OrdUsize.min
  by_cases h : b < a
  · have hlt : b.val < a.val := h
    simp only [h, ↓reduceIte]; omega
  · have hle : a.val ≤ b.val := by
      have : ¬ (b.val < a.val) := h; omega
    simp only [h, ↓reduceIte]; omega

/-- Helper: `parent_cvs_loop1` tiles `children[c_off..]` in 32-child windows via `bare_parent_cvs_on`,
    writing EVERY parent `out[j]` with exact `parentFn(children[2*j].value, children[2*j+1].value)`
    and `parentPlaceNat(children[2*j].place)`. -/
private theorem parent_cvs_loop1_exact [host : CoreHost]
    (th : throughput.TreeHasher) (children : Slice throughput.Cv) (plat : platform.Platform)
    (parentFn : Array U8 32#usize → Array U8 32#usize → Array U8 32#usize)
    (heven : children.val.length % 2 = 0)
    (hroom : children.val.length + 32 ≤ UScalar.max .Usize)
    (hlvl : ∀ k (hk : k < children.val.length), (children.val[k]'hk).place.val / 2 ^ 56 < 255)
    (hbare : ∀ (vals pbuf : Slice (Array U8 32#usize)),
      vals.val.length % 2 = 0 →
      pbuf.val.length = vals.val.length / 2 →
      ∃ pbuf',
        host.tree_bare_parent_cvs_on th plat vals pbuf = ok pbuf' ∧
        pbuf'.val.length = pbuf.val.length ∧
        ∀ j (hj : j < pbuf'.val.length) (h0 : 2 * j < vals.val.length) (h1 : 2 * j + 1 < vals.val.length),
          pbuf'.val[j]'hj = parentFn (vals.val[2 * j]'h0) (vals.val[2 * j + 1]'h1)) :
    ∀ (steps : Nat) (c_off : Usize) (out : Slice (Option throughput.Cv))
      (values : Array (Array U8 32#usize) 32#usize)
      (parents : Array (Array U8 32#usize) 16#usize),
      c_off.val % 2 = 0 →
      c_off.val ≤ children.val.length →
      children.val.length - c_off.val ≤ 32 * steps →
      out.val.length = children.val.length / 2 →
      ∃ out',
        throughput.TreeHasher.parent_cvs_loop1 th children out plat values parents c_off = ok out' ∧
        out'.val.length = out.val.length ∧
        (∀ idx (_h : idx < c_off.val / 2) (hi' : idx < out'.val.length) (hi0 : idx < out.val.length),
          out'.val[idx]'hi' = out.val[idx]'hi0) ∧
        (∀ idx (hge : c_off.val / 2 ≤ idx) (hi' : idx < out'.val.length)
          (hc0 : 2 * idx < children.val.length) (hc1 : 2 * idx + 1 < children.val.length),
          out'.val[idx]'hi' =
            some { value := parentFn (children.val[2 * idx]'hc0).value (children.val[2 * idx + 1]'hc1).value,
                   place := UScalar.ofNatCore (parentPlaceNat (children.val[2 * idx]'hc0).place.val)
                     (parentPlaceNat_lt _ (hlvl (2 * idx) hc0)) }) := by
  intro steps
  induction steps with
  | zero =>
    intro c_off out values parents _ hcle hrem _
    have hge : children.val.length ≤ c_off.val := by omega
    refine ⟨out, ?_, rfl, fun _ _ _ _ => rfl, fun idx hge' _ hc0 => by omega⟩
    rw [throughput.TreeHasher.parent_cvs_loop1.eq_def, Aeneas.Std.loop.eq_def]
    dsimp only
    unfold throughput.TreeHasher.parent_cvs_loop1.body
    have hnot : ¬ (c_off < children.len) := by intro h; change c_off.val < children.val.length at h; omega
    simp only [hnot, ↓reduceIte, Bind.bind, bind_ok]
  | succ steps ih =>
    intro c_off out values parents hceven hcle hrem hout
    by_cases hdone : children.val.length ≤ c_off.val
    · refine ⟨out, ?_, rfl, fun _ _ _ _ => rfl, fun idx hge' _ hc0 => by omega⟩
      rw [throughput.TreeHasher.parent_cvs_loop1.eq_def, Aeneas.Std.loop.eq_def]
      dsimp only
      unfold throughput.TreeHasher.parent_cvs_loop1.body
      have hnot : ¬ (c_off < children.len) := by intro h; change c_off.val < children.val.length at h; omega
      simp only [hnot, ↓reduceIte, Bind.bind, bind_ok]
    · have hlt : c_off < children.len := by change c_off.val < children.val.length; omega
      have hmul_le : (2#usize : Usize).val * throughput.TreeHasher.parent_cvs.PAIRS.val ≤ UScalar.max .Usize := by
        rw [parent_cvs_pairs_val]; change 2 * 16 ≤ UScalar.max .Usize; omega
      have hmul := uscalar_mul_ok 2#usize throughput.TreeHasher.parent_cvs.PAIRS hmul_le
      have hwmul := uscalar_wmul_eq 2#usize throughput.TreeHasher.parent_cvs.PAIRS hmul_le
      let step32 : Usize := UScalar.ofNatCore ((2#usize : Usize).val * throughput.TreeHasher.parent_cvs.PAIRS.val)
          (lt_pow_of_le_max hmul_le)
      have h32_val : step32.val = 32 := by simp [step32, parent_cvs_pairs_val]
      have hadd_le : c_off.val + step32.val ≤ UScalar.max .Usize := by rw [h32_val]; omega
      have hadd := uscalar_add_ok c_off step32 hadd_le
      have hwadd := uscalar_wadd_eq c_off step32 hadd_le
      let i2U : Usize := UScalar.ofNatCore (c_off.val + step32.val) (lt_pow_of_le_max hadd_le)
      let c_end : Usize := core.cmp.impls.OrdUsize.min i2U children.len
      have hcend_val : c_end.val = min (c_off.val + 32) children.val.length := by
        simp [c_end, ord_usize_min_val, i2U, h32_val, Slice.len]
      have hsub_le : c_off.val ≤ c_end.val := by rw [hcend_val]; omega
      have hsub := uscalar_sub_ok c_end c_off hsub_le
      have hwsub := uscalar_wsub_eq c_end c_off hsub_le
      let c_len : Usize := UScalar.ofNatCore (c_end.val - c_off.val) (by have := c_end.hBounds; omega)
      have hclen_val : c_len.val = c_end.val - c_off.val := rfl
      have hclen_even : c_len.val % 2 = 0 := by rw [hclen_val, hcend_val]; omega
      have hclen_32 : c_len.val ≤ 32 := by rw [hclen_val, hcend_val]; omega
      have hdiv_off := uscalar_div_ok c_off 2#usize (by decide)
      have hdiv_len := uscalar_div_ok c_len 2#usize (by decide)
      let p_off : Usize := UScalar.ofNatCore (c_off.val / (2#usize : Usize).val)
          (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) c_off.hBounds)
      let p_len : Usize := UScalar.ofNatCore (c_len.val / (2#usize : Usize).val)
          (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) c_len.hBounds)
      have hpoff_val : p_off.val = c_off.val / 2 := rfl
      have hplen_val : p_len.val = c_len.val / 2 := rfl
      obtain ⟨values1, hloop0, hval1⟩ :=
        parent_cvs_loop1_loop0_exact children c_off c_len (by rw [hclen_val, hcend_val]; omega) hclen_32
          c_len.val 0#usize values (by simp) (fun t ht => by simp at ht)
      let valSl : Slice (Array U8 32#usize) := Slice.from (values1.val.take c_len.val) (by
        rw [List.length_take]; exact le_trans (Nat.min_le_right _ _) (by simpa [Array.to_slice] using values1.to_slice.property))
      have hidx_vals : core.array.Array.index (core.ops.index.IndexSlice
          (core.slice.index.SliceIndexRangeToUsizeSlice (Array U8 32#usize))) values1 { «end» := c_len } = ok valSl := by
        unfold core.array.Array.index core.ops.index.IndexSlice core.slice.index.Slice.index
          core.slice.index.SliceIndexRangeToUsizeSlice core.slice.index.SliceIndexRangeToUsizeSlice.index
        dsimp only
        have hle32 : c_len.val ≤ values1.to_slice.length := by simp [Array.to_slice, values1.property]; exact hclen_32
        simp only [hle32, ↓reduceIte]
        congr 1; apply Slice.ext; simp [valSl, Array.to_slice, List.slice]
      let parSl : Slice (Array U8 32#usize) := Slice.from (parents.val.take p_len.val) (by
        rw [List.length_take]; exact le_trans (Nat.min_le_right _ _) (by simpa [Array.to_slice] using parents.to_slice.property))
      have hidx_pars : core.array.Array.index_mut (core.ops.index.IndexMutSlice
          (core.slice.index.SliceIndexRangeToUsizeSlice (Array U8 32#usize))) parents { «end» := p_len } =
          ok (parSl, fun s => Array.from_slice parents (parents.to_slice.setSlice! 0 s.val)) := by
        unfold core.array.Array.index_mut core.ops.index.IndexMutSlice core.slice.index.Slice.index_mut
          core.slice.index.SliceIndexRangeToUsizeSlice core.slice.index.SliceIndexRangeToUsizeSlice.index_mut
        dsimp only
        have hle16 : p_len.val ≤ parents.to_slice.length := by
          simp [Array.to_slice, parents.property, hplen_val]; omega
        rw [ite_pos hle16, m_ok_bind]; dsimp only
        congr 1; congr 1
        · apply Slice.ext; simp [parSl, Array.to_slice, List.slice]
      have hvalSl_len : valSl.val.length = c_len.val := by
        simp [valSl, values1.property]; exact hclen_32
      have hparSl_len : parSl.val.length = p_len.val := by
        simp [parSl, parents.property, hplen_val]; omega
      obtain ⟨parSl', hbare_ok, hparSl'_len, hparSl'_at⟩ :=
        hbare valSl parSl (by rw [hvalSl_len]; exact hclen_even) (by rw [hvalSl_len, hparSl_len, hplen_val])
      let parents1 : Array (Array U8 32#usize) 16#usize :=
        Array.from_slice parents (parents.to_slice.setSlice! 0 parSl'.val)
      have hpar1_val : parents1.val = parents.val.setSlice! 0 parSl'.val := by
        have hlen16 : (parents.to_slice.setSlice! 0 parSl'.val).val.length = (16#usize : Usize).val := by
          simp [Slice.setSlice!, List.length_setSlice!, Array.to_slice, parents.property]
        rw [Array.from_slice_val parents _ hlen16]
        simp [Slice.setSlice!, Array.to_slice]
      obtain ⟨out1, hloop11, hout1_len, hout1_out, hout1_in⟩ :=
        parent_cvs_loop1_loop1_exact children parents1 c_off p_off p_len (by rw [hplen_val]; omega)
          (by rw [hplen_val, hclen_val, hcend_val]; omega) hlvl
          p_len.val 0#usize out (by simp) (by rw [hout, hpoff_val, hplen_val, hclen_val, hcend_val]; omega)
      have hcend_even : c_end.val % 2 = 0 := by rw [hcend_val]; omega
      have hcend_le : c_end.val ≤ children.val.length := by rw [hcend_val]; omega
      have hcend_rem : children.val.length - c_end.val ≤ 32 * steps := by rw [hcend_val]; omega
      obtain ⟨out', hrec, hout'_len, hout'_pre, hout'_post⟩ :=
        ih c_end out1 values1 parents1 hcend_even hcend_le hcend_rem (hout1_len.trans hout)
      refine ⟨out', ?_, hout'_len.trans hout1_len, ?_, ?_⟩
      · rw [throughput.TreeHasher.parent_cvs_loop1.eq_def, Aeneas.Std.loop.eq_def]
        dsimp only
        have hbody : throughput.TreeHasher.parent_cvs_loop1.body th children plat out values parents c_off =
            ok (cont (out1, values1, parents1, c_end)) := by
          unfold throughput.TreeHasher.parent_cvs_loop1.body
          dsimp only
          rw [ite_pos hlt]
          first | rw [hmul, bind_ok] | rw [show Usize.wrapping_mul = UScalar.wrapping_mul (ty := .Usize) from rfl, hwmul, lift_ok, bind_ok]
          first | rw [hadd, bind_ok] | rw [show Usize.wrapping_add = UScalar.wrapping_add (ty := .Usize) from rfl, hwadd, lift_ok, bind_ok]
          rw [lift_ok, bind_ok]
          first | rw [hsub, bind_ok] | rw [show Usize.wrapping_sub = UScalar.wrapping_sub (ty := .Usize) from rfl, hwsub, lift_ok, bind_ok]
          rw [hdiv_off, bind_ok, hdiv_len, bind_ok]
          rw [hloop0, bind_ok, hidx_vals, bind_ok, hidx_pars, bind_ok, uncurry_mk]
          unfold throughput.TreeHasher.bare_parent_cvs_on
          rw [hbare_ok, bind_ok, hloop11, bind_ok]
        rw [hbody, bind_ok]
        exact hrec
      · intro idx hlt_idx hi' hi0
        have hi1 : idx < out1.val.length := by rw [hout1_len]; exact hi0
        rw [hout'_pre idx (by omega) hi' hi1]
        exact hout1_out idx (by left; simp [hpoff_val]; exact hlt_idx) hi1 hi0
      · intro idx hge_idx hi' hc0 hc1
        by_cases hin : idx < c_end.val / 2
        · have hi1 : idx < out1.val.length := by rw [← hout'_len]; exact hi'
          rw [hout'_pre idx hin hi' hi1]
          let t := idx - c_off.val / 2
          have ht_lt : t < p_len.val := by simp [t, hplen_val, hclen_val]; omega
          have hidx_eq : p_off.val + t = idx := by simp [t, hpoff_val]; omega
          have hp_lt : t < parents1.val.length := by simp [parents1.property]; omega
          have hc_eq : c_off.val + 2 * t = 2 * idx := by simp [t]; omega
          have hwin := hout1_in t (by simp) ht_lt (by rw [hidx_eq]; exact hi1) hp_lt (by rw [hc_eq]; exact hc0)
          have hout1_eq : out1.val[idx]'hi1 = out1.val[p_off.val + t]'(by rw [hidx_eq]; exact hi1) := by
            congr 1; exact hidx_eq.symm
          rw [hout1_eq, hwin]
          congr 1
          have hval_eq : parents1.val[t]'hp_lt =
              parentFn (children.val[2 * idx]'hc0).value (children.val[2 * idx + 1]'hc1).value := by
            have hpar1_at : parents1.val[t]'hp_lt = parSl'.val[t]'(by rw [hparSl'_len, hparSl_len]; exact ht_lt) := by
              simp only [hpar1_val]
              rw [List.getElem_setSlice!_middle parents.val parSl'.val 0 t
                  ⟨Nat.zero_le _, by rw [hparSl'_len, hparSl_len]; simp; exact ht_lt, by simp [parents.property]; omega⟩]
              simp
            rw [hpar1_at]
            have h0v : 2 * t < valSl.val.length := by rw [hvalSl_len]; omega
            have h1v : 2 * t + 1 < valSl.val.length := by rw [hvalSl_len]; omega
            rw [hparSl'_at t (by rw [hparSl'_len, hparSl_len]; exact ht_lt) h0v h1v]
            have hv0 : valSl.val[2 * t]'h0v = (children.val[2 * idx]'hc0).value := by
              have h := hval1 (2 * t) (by omega) (by simp [values1.property]; omega) (by rw [hc_eq]; exact hc0)
              simpa [valSl, List.getElem_take, hc_eq] using h
            have hv1 : valSl.val[2 * t + 1]'h1v = (children.val[2 * idx + 1]'hc1).value := by
              have h := hval1 (2 * t + 1) (by omega) (by simp [values1.property]; omega) (by omega)
              simpa [valSl, List.getElem_take, show c_off.val + (2 * t + 1) = 2 * idx + 1 by omega] using h
            rw [hv0, hv1]
          have hpl_eq : UScalar.ofNatCore (parentPlaceNat (children.val[c_off.val + 2 * t]'(by rw [hc_eq]; exact hc0)).place.val)
              (parentPlaceNat_lt _ (hlvl (c_off.val + 2 * t) (by rw [hc_eq]; exact hc0))) =
              UScalar.ofNatCore (parentPlaceNat (children.val[2 * idx]'hc0).place.val)
              (parentPlaceNat_lt _ (hlvl (2 * idx) hc0)) := by
            apply UScalar.eq_of_val_eq
            simp only [UScalar.ofNatCore_val_eq, hc_eq]
          rw [hval_eq, hpl_eq]
        · exact hout'_post idx (by omega) hi' hc0 hc1

/-- **Theorem (`tree_hasher_parent_cvs_exact`):** Full end-to-end specification of
    `TreeHasher::parent_cvs` for any valid non-empty consecutive even-based child slice:
    verifies consecutiveness, acquires `turn_if self (children.len >= 32)`, tiles all
    children through `bare_parent_cvs_on`, initializes EVERY output slot, and returns
    `(res, back)` where EVERY element `res[idx]` of the returned `Slice Cv` carries exact
    `{ value := parentFn(children[2*idx].value, children[2*idx+1].value), place := parentPlaceNat(...) }`,
    `res.val.length = children.val.length / 2`, and `back res'` faithfully maps caller
    mutations back into initialized storage (`res'.val.map some`). -/
theorem tree_hasher_parent_cvs_exact [host : CoreHost]
    (th : throughput.TreeHasher) (children : Slice throughput.Cv)
    (out : Slice (Option throughput.Cv))
    (first : throughput.Cv) (tl : List throughput.Cv)
    (turn : platform.Sme2Turn) (plat : platform.Platform)
    (parentFn : Array U8 32#usize → Array U8 32#usize → Array U8 32#usize)
    (hcons : children.val = first :: tl)
    (heven : children.val.length % 2 = 0)
    (hout : out.val.length = children.val.length / 2)
    (hroom : children.val.length + 32 ≤ UScalar.max .Usize)
    (heven_base : (first.place &&& 1#u64) = 0#u64)
    (hbase : first.place.val + children.val.length ≤ UScalar.max .U64)
    (hconsec : ∀ j (hj : j < children.val.length), (children.val[j]'hj).place.val = first.place.val + j)
    (hlvl : ∀ k (hk : k < children.val.length), (children.val[k]'hk).place.val / 2 ^ 56 < 255)
    (hturn : host.tree_turn_if th (decide (children.len ≥ 32#usize)) = ok turn)
    (hplat : host.sme2_platform turn = ok plat)
    (hbare : ∀ (vals pbuf : Slice (Array U8 32#usize)),
      vals.val.length % 2 = 0 → pbuf.val.length = vals.val.length / 2 →
      ∃ pbuf', host.tree_bare_parent_cvs_on th plat vals pbuf = ok pbuf' ∧
        pbuf'.val.length = pbuf.val.length ∧
        ∀ j (hj : j < pbuf'.val.length) (h0 : 2 * j < vals.val.length) (h1 : 2 * j + 1 < vals.val.length),
          pbuf'.val[j]'hj = parentFn (vals.val[2 * j]'h0) (vals.val[2 * j + 1]'h1)) :
    ∃ (res : Slice throughput.Cv) (back : Slice throughput.Cv → Slice (Option throughput.Cv)),
      throughput.TreeHasher.parent_cvs th children out = ok (res, back) ∧
      res.val.length = children.val.length / 2 ∧
      (∀ idx (hi : idx < res.val.length)
        (hc0 : 2 * idx < children.val.length) (hc1 : 2 * idx + 1 < children.val.length),
        res.val[idx]'hi =
          { value := parentFn (children.val[2 * idx]'hc0).value (children.val[2 * idx + 1]'hc1).value,
            place := UScalar.ofNatCore (parentPlaceNat (children.val[2 * idx]'hc0).place.val)
              (parentPlaceNat_lt _ (hlvl (2 * idx) hc0)) }) ∧
      ∀ (res' : Slice throughput.Cv), (back res').val = res'.val.map some := by
  have hrem := uscalar_rem_ok children.len 2#usize (by decide)
  have hdiv := uscalar_div_ok children.len 2#usize (by decide)
  have hrem0 : UScalar.ofNatCore (children.len.val % (2#usize : Usize).val)
      (Nat.lt_trans (Nat.mod_lt _ (by decide)) (2#usize : Usize).hBounds) = 0#usize := by
    apply UScalar.eq_of_val_eq; simpa [Slice.len] using heven
  have heq_o : out.len = UScalar.ofNatCore (children.len.val / (2#usize : Usize).val)
      (Nat.lt_of_le_of_lt (Nat.div_le_self _ _) children.len.hBounds) := by
    apply UScalar.eq_of_val_eq; simpa [Slice.len] using hout
  have hloop0 := parent_cvs_loop0_spec children first.place hbase children.val.length 0 0#usize (by omega) rfl
  have hall : ∀ j, 0 ≤ j → ∀ (hj : j < children.val.length), (children.val[j]'hj).place.val = first.place.val + j :=
    fun j _ hj => hconsec j hj
  have hloop0' : throughput.TreeHasher.parent_cvs_loop0 ⟨⟨children, 0⟩, 0#usize⟩ first.place = ok () := by
    rw [hloop0]; split; rfl; contradiction
  let z32 := Array.repeat 32#usize 0#u8
  let vals0 := Array.repeat 32#usize z32
  let pars0 := Array.repeat 16#usize z32
  obtain ⟨out1, hloop1, hout1_len, _, hout1_post⟩ :=
    parent_cvs_loop1_exact th children plat parentFn heven hroom hlvl hbare
      ((children.val.length + 31) / 32) 0#usize out vals0 pars0
      (by simp) (by simp) (by simp; omega) hout
  obtain ⟨cvs, hseq, hmap_cvs, hcvs_len⟩ := sequenceOptions_of_all_some out1.val (fun i hi => by
    have hc0 : 2 * i < children.val.length := by omega
    have hc1 : 2 * i + 1 < children.val.length := by omega
    exact ⟨_, hout1_post i (by simp) hi hc0 hc1⟩)
  have hcvs_le : cvs.length ≤ Usize.max := by rw [hcvs_len]; exact out1.property
  let res : Slice throughput.Cv := Slice.from cvs hcvs_le
  let back : Slice throughput.Cv → Slice (Option throughput.Cv) :=
    fun res' => Slice.from (res'.val.map some) (by rw [List.length_map]; exact res'.property)
  refine ⟨res, back, ?_, by simp [res, Slice.from_val, hcvs_len, hout1_len, hout], ?_,
          fun _ => by simp [back, Slice.from_val]⟩
  · unfold throughput.TreeHasher.parent_cvs core.slice.Slice.first core.num.nonzero.NonZero.get
      platform.Sme2Turn.impl.platform throughput.TreeHasher.assume_init_cvs_mut
    dsimp only
    rw [hrem, bind_ok, hrem0, ite_pos rfl, hdiv, bind_ok, ite_pos heq_o]
    rw [hcons]; dsimp only [List.head?]
    rw [bind_ok]; dsimp only
    rw [bind_ok, lift_ok, bind_ok, heven_base, ite_pos rfl]
    have hiter : core.slice.Slice.iter children = ok ⟨children, 0⟩ := rfl
    have henum : core_api.core.iter.traits.iterator.Iterator.enumerate.trait_default
        (Aeneas.Std.core.iter.traits.iterator.IteratorSliceIter throughput.Cv) ⟨children, 0⟩ =
        ok ⟨⟨children, 0⟩, 0#usize⟩ := rfl
    rw [hiter, bind_ok, henum, bind_ok, hloop0', bind_ok]
    unfold throughput.TreeHasher.turn_if
    rw [hturn, bind_ok, hplat, bind_ok, hloop1, bind_ok]
    simp only [hseq, hcvs_le, ↓reduceDIte]
    rfl
  · intro idx hi hc0 hc1
    have hi_cvs : idx < cvs.length := by simpa [res, Slice.from_val] using hi
    have hi_out1 : idx < out1.val.length := by rw [← hcvs_len]; exact hi_cvs
    have h1 : some (cvs[idx]'hi_cvs) = out1.val[idx]'hi_out1 := by
      have hm := congrArg (fun l => l[idx]?) hmap_cvs
      simp only [List.getElem?_eq_getElem (show idx < (cvs.map some).length by simp [hi_cvs]),
                 List.getElem_map, List.getElem?_eq_getElem hi_out1] at hm
      exact Option.some.inj hm
    have h2 := hout1_post idx (by simp) hi_out1 hc0 hc1
    have h3 : some (cvs[idx]'hi_cvs) = some _ := h1.trans h2
    simpa [res, Slice.from_val] using Option.some.inj h3

/-- **Theorem (`compressor_new_exact`):** `Compressor::new mode` detects the host platform,
    prepares `Domain::from_mode mode`, and returns `{ domain := d, platform := plat }`. -/
theorem compressor_new_exact [host : CoreHost]
    (mode : Mode) (plat : platform.Platform) (d : domain.Domain)
    (hdet : host.detect = ok plat)
    (hdom : host.domain_from_mode mode = ok d) :
    throughput.Compressor.new mode = ok { domain := d, platform := plat } := by
  unfold throughput.Compressor.new platform.Platform.detect domain.Domain.from_mode
  rw [hdet, bind_ok, hdom, bind_ok]

/-- **Theorem (`compressor_on_this_core_exact`):** `Compressor::on_this_core` preserves
    `self.domain` and downgrades `Platform::SME2` to `Platform::NEON` (leaving `NEON`
    unchanged) directly through extracted Rust `Platform::to_own_core` with ZERO
    runtime assumptions. -/
theorem compressor_on_this_core_exact [CoreHost] (c : throughput.Compressor) :
    throughput.Compressor.on_this_core c =
      ok { c with platform := match c.platform with | .SME2 => .NEON | p => p } := by
  unfold throughput.Compressor.on_this_core
  cases c with
  | mk dom plat =>
    cases plat with
    | NEON => simp only [platform.Platform.to_own_core, bind_ok, Bool.false_eq_true, ↓reduceIte]
    | SME2 => simp only [platform.Platform.to_own_core, bind_ok, ↓reduceIte]

/-- **Theorem (`hash_many_nonzero_empty_batch_exact`):** Regression witness establishing
    that a legal empty-message `Batch` backed by nonzero `0xff` storage satisfies
    `PartValid`, succeeds through both `TreeHasher::hash_many` and
    `throughput::hash_many` producing `digestSpec []` for every lane, and refuses a
    mismatched 1-element output slice. -/
theorem hash_many_nonzero_empty_batch_exact [host : CoreHost]
    (th : throughput.TreeHasher) (mode : Mode)
    (rawBytes : Slice U8) (hraw : rawBytes.val = List.replicate 128 255#u8)
    (key : Array U32 8#usize) (flags : U8)
    (detPlat turnPlat thPlat : platform.Platform)
    (useSme2Th useSme2M : Bool) (turnTh turnM : platform.Sme2Turn)
    (out2 : Slice (Array U8 32#usize)) (out1 : Slice (Array U8 32#usize))
    (digestTh digestM : List U8 → Array U8 32#usize)
    (hout2 : out2.val.length = 2) (hout1 : out1.val.length = 1)
    (hmode : ModeKeySpec mode key flags)
    (hdet : host.detect = ok detPlat)
    (hsmeTh : host.many_sme2_sized 0#usize 64#usize out2.len = ok useSme2Th)
    (hturnTh : host.tree_turn_if th useSme2Th = ok turnTh)
    (hplatTh : host.sme2_platform turnTh = ok thPlat)
    (hsmeM : host.many_sme2_sized 0#usize 64#usize out2.len = ok useSme2M)
    (htakeM : host.sme2_take detPlat useSme2M = ok turnM)
    (hplatM : host.sme2_platform turnM = ok turnPlat)
    (hsmeTh1 : host.many_sme2_sized 0#usize 64#usize out1.len = ok useSme2Th)
    (hserialTh : ∀ (s : Slice U8), host.hash_serial_on s th.domain.key th.domain.flags thPlat = ok (digestTh s.val))
    (hmultiTh : ∃ out',
      host.many_hash_many_multi_checked rawBytes 0#usize 64#usize th.domain.key th.domain.flags out2 thPlat = ok out' ∧
      out'.val.length = 2 ∧
      ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestTh [])
    (hserialM : ∀ (s : Slice U8), host.hash_serial_on s key flags turnPlat = ok (digestM s.val))
    (hmultiM : ∃ out',
      host.many_hash_many_multi_checked rawBytes 0#usize 64#usize key flags out2 turnPlat = ok out' ∧
      out'.val.length = 2 ∧
      ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestM []) :
    let batch : block.Batch := { bytes := rawBytes, message_len := 0#usize, slot := 64#usize }
    (∃ out',
      throughput.TreeHasher.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared th batch out2 = ok out' ∧
      out'.val.length = 2 ∧ ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestTh []) ∧
    (∃ out',
      throughput.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared mode batch out2 = ok out' ∧
      out'.val.length = 2 ∧ ∀ j (hj : j < out'.val.length), out'.val[j]'hj = digestM []) ∧
    throughput.TreeHasher.hash_many block.Batch.Insts.Blake3_servil_coreBlockPrepared th batch out1 = fail panic := by
  intro batch
  have hfit64 : blocksPerNat 0 * 64 ≤ UScalar.max .Usize := by
    unfold blocksPerNat; scalar_tac
  let p : block.Batch := { bytes := rawBytes, message_len := 0#usize, slot := 64#usize }
  have has : block.Batch.Insts.Blake3_servil_coreBlockPrepared.as_batch batch = ok p := rfl
  have hp_len : p.bytes.val.length = 128 := by simp only [p, hraw, List.length_replicate]
  have hp_slot : p.slot.val = 64 := rfl
  have hg : PartGeometry p :=
    ⟨hfit64, Or.inl (by change (64#usize : Usize).val = blocksPerNat (0#usize : Usize).val * 64; unfold blocksPerNat; decide), by rw [hp_len, hp_slot]⟩
  have hv : PartValid p := ⟨hg, Or.inl rfl⟩
  have hpm_nil : ∀ j, partMessage p j = [] := fun j => by simp only [partMessage, p, UScalar.ofNatCore_val_eq, List.take_zero]
  refine ⟨?_, ?_, ?_⟩
  · obtain ⟨out', hr, hl, ha⟩ := tree_hasher_hash_many_exact
      block.Batch.Insts.Blake3_servil_coreBlockPrepared th batch out2 p useSme2Th turnTh thPlat digestTh
      has hv (by rw [hout2, hp_len, hp_slot]) hsmeTh hturnTh hplatTh hserialTh
      (fun h64 => by have := congrArg UScalar.val h64; simp only [p, block_len_64, UScalar.ofNatCore_val_eq] at this; omega)
      (fun _ => by
        obtain ⟨o', ho1, ho2, ho3⟩ := hmultiTh
        exact ⟨o', ho1, by rw [ho2, hout2], fun j hj => by rw [hpm_nil j]; exact ho3 j hj⟩)
    exact ⟨out', hr, by rw [hl, hout2], fun j hj => by simpa [hpm_nil j] using ha j hj⟩
  · obtain ⟨out', hr, hl, ha⟩ := throughput_hash_many_exact
      block.Batch.Insts.Blake3_servil_coreBlockPrepared mode batch out2 p key flags detPlat turnPlat useSme2M turnM digestM
      hmode has hv (by rw [hout2, hp_len, hp_slot]) hdet hsmeM htakeM hplatM hserialM
      (fun h64 => by have := congrArg UScalar.val h64; simp only [p, block_len_64, UScalar.ofNatCore_val_eq] at this; omega)
      (fun _ => by
        obtain ⟨o', ho1, ho2, ho3⟩ := hmultiM
        exact ⟨o', ho1, by rw [ho2, hout2], fun j hj => by rw [hpm_nil j]; exact ho3 j hj⟩)
    exact ⟨out', hr, by rw [hl, hout2], fun j hj => by simpa [hpm_nil j] using ha j hj⟩
  · exact tree_hasher_hash_many_refuses_mismatch
      block.Batch.Insts.Blake3_servil_coreBlockPrepared th batch out1 p useSme2Th turnTh thPlat
      has hg (by rw [hout1, hp_len, hp_slot]; omega) hsmeTh1 hturnTh hplatTh

/-- **Theorem (`nonzero_u64_new_spec`):** Kernel-checked proof that the `NonZero::new`
    model in `Api/FunsExternal.lean` rejects `0#u64` (`ok none`) and preserves every
    nonzero `U64` (`ok (some x)`). -/
theorem nonzero_u64_new_spec :
    core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner 0#u64 = ok none ∧
    ∀ x : U64, x ≠ 0#u64 →
      core.num.nonzero.NonZero.new U64.Insts.CoreNumNonzeroZeroablePrimitiveNonZeroU64Inner x = ok (some x) := by
  refine ⟨rfl, fun x hx => ?_⟩
  unfold core.num.nonzero.NonZero.new
  simp [IsZero.isZero, hx]

end CoreVerify
