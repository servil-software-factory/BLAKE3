/-
  Formal Rust-to-spec proofs for `ffi_tweak::compress_merkle_paths_on` and all 8
  remaining public `Compressor` methods:
    - `Compressor::compress_merkle_path_16`
    - `Compressor::compress_merkle_paths_16`
    - `Compressor::compress_many_at` (`OUT = 16` and `OUT = 32`)
    - `Compressor::compress_many_32_sequential` (`OUT = 16` and `OUT = 32`)
    - `Compressor::compress_chains_16` / `compress_chains_16_strided`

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

/-! ### Dev/Release Dual-Profile Arithmetic Helpers -/

private theorem wrapAdd {ty : UScalarTy} (a b c : UScalar ty) (h : c.val = a.val + b.val) :
    UScalar.wrapping_add a b = c := by
  apply UScalar.eq_of_val_eq
  rw [UScalar.wrapping_add_val_eq, ← h, UScalar.size, Nat.mod_eq_of_lt c.hBounds]

private theorem wrapMulUsize (a b c : Usize) (h : c.val = a.val * b.val) :
    Std.Usize.wrapping_mul a b = c := by
  apply UScalar.eq_of_val_eq
  rw [Usize.wrapping_mul_val_eq, ← h, UScalar.size, Nat.mod_eq_of_lt c.hBounds]

private theorem add_usize_both (a b : Usize) (h : a.val + b.val ≤ UScalar.max .Usize) :
    ∃ r : Usize, (a + b = ok r ∧ Std.Usize.wrapping_add a b = r) ∧ r.val = a.val + b.val := by
  obtain ⟨r, hok, hv⟩ := Checked.succeeds (UScalar.add_spec (x := a) (y := b) h)
  exact ⟨r, ⟨hok, wrapAdd a b r hv⟩, hv⟩

private theorem sub_usize_both (a b : Usize) (h : b.val ≤ a.val) :
    ∃ r : Usize, (a - b = ok r ∧ Std.Usize.wrapping_sub a b = r) ∧ r.val = a.val - b.val := by
  obtain ⟨r, hok, hv, _⟩ := Checked.succeeds (UScalar.sub_spec (x := a) (y := b) h)
  exact ⟨r, ⟨hok, Checked.wrapSub a b r h hv⟩, hv⟩

private theorem mul_usize_both (a b : Usize) (h : a.val * b.val ≤ UScalar.max .Usize) :
    ∃ r : Usize, (a * b = ok r ∧ Std.Usize.wrapping_mul a b = r) ∧ r.val = a.val * b.val := by
  obtain ⟨r, hok, hv⟩ := Checked.succeeds (UScalar.mul_spec (x := a) (y := b) h)
  exact ⟨r, ⟨hok, wrapMulUsize a b r hv⟩, hv⟩

private theorem usize_max_eq : Usize.max = UScalar.max .Usize := by
  simp [Usize.max, UScalar.max, Usize.numBits]

private theorem usize_val_le_max (x : Usize) : x.val ≤ UScalar.max .Usize := by
  have := x.hBounds; rw [UScalar.max]; omega

private theorem checked_add_usize_eq (a b r : Usize) (h : a + b = ok r) :
    Usize.checked_add a b = some r := by
  simp [Usize.checked_add, core.num.checked_add_UScalar, h, Option.ofResult]

private theorem checked_mul_usize_eq (a b r : Usize) (h : a * b = ok r) :
    Usize.checked_mul a b = some r := by
  change UScalar.mul a b = ok r at h
  simp [Usize.checked_mul, core.num.checked_mul_UScalar, h, Option.ofResult]

/-! ### Abstract Per-Lane Merkle Path Specification -/

/-- Abstract single-block 16-byte leaf-compression oracle. -/
abbrev LeafOracle := Array U8 16#usize → U64 → Array U32 8#usize → U8 → Array U8 16#usize

/-- Abstract single-path Merkle root oracle given `(leaf, siblings_list, idx, base_ctr, level_stride, key, flags)`. -/
abbrev PathOracle := Array U8 16#usize → List (Array U8 16#usize) → U32 → U64 → U64 → Array U32 8#usize → U8 → Array U8 16#usize

/-- Expected 16-byte root for lane `i` of a packed Merkle-path batch. -/
def laneRoot (leafSpec : LeafOracle) (pathSpec : PathOracle)
    (records : Slice (Array U8 16#usize)) (record_stride height : Nat)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8) (i : Nat) : Option (Array U8 16#usize) :=
  let base := i * record_stride
  match records.val[base]?, indices.val[i]?, node_base_counters.val[i]? with
  | some rawLeaf, some idx, some baseCtr =>
    let sibs := (records.val.drop (base + 1)).take height
    match leaf_counters with
    | none => some (pathSpec rawLeaf sibs idx baseCtr level_stride key flags)
    | some lc =>
      match lc.val[i]? with
      | some c => some (pathSpec (leafSpec rawLeaf c key flags) sibs idx baseCtr level_stride key flags)
      | none => none
  | _, _, _ => none

/-- Expected `root_flags = u64::from(flags | CHUNK_START | CHUNK_END | ROOT)`. -/
def expectedRootFlags (flags : U8) : U64 :=
  core.convert.num.FromU64U8.from (((flags ||| 1#u8) ||| 2#u8) ||| 8#u8)

private theorem root_flags_eval (flags : U8) :
    (do
      let i2 ← CHUNK_START
      let i3 ← Std.lift (flags ||| i2)
      let i4 ← CHUNK_END
      let i5 ← Std.lift (i3 ||| i4)
      let i6 ← ROOT
      let i7 ← Std.lift (i5 ||| i6)
      Std.lift (core.convert.num.FromU64U8.from i7)) = ok (expectedRootFlags flags) := by
  have h1 : CHUNK_START = ok 1#u8 := by rw [CHUNK_START]; rfl
  have h2 : CHUNK_END = ok 2#u8 := by rw [CHUNK_END]; rfl
  have h8 : ROOT = ok 8#u8 := by rw [ROOT]; rfl
  simp only [h1, h2, h8, Std.lift, bind_ok, expectedRootFlags]

/-- Scalar fallback loop invariant for `ffi_tweak::compress_merkle_paths_on_loop`. -/
private theorem merkle_tail_loop_exact [host : MerkleHost]
    (leafSpec : LeafOracle) (pathSpec : PathOracle)
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8) (platform : platform.Platform)
    (n : Usize) (hn_pos : 0 < n.val)
    (hidx_len : indices.val.length = n.val)
    (hnb_len : node_base_counters.val.length = n.val)
    (hlc_len : ∀ lc, leaf_counters = some lc → lc.val.length = n.val)
    (_hstride_ge : height.val + 1 ≤ record_stride.val)
    (hrec_ge : (n.val - 1) * record_stride.val + (height.val + 1) ≤ records.val.length)
    (hone : ∀ (a : Array U8 16#usize) (c : U64),
      host.compress_one_at 16#usize (Array.to_slice a) c key flags platform =
        ok (leafSpec a c key flags))
    (hpath : ∀ (leaf : Array U8 16#usize) (sibs : Slice (Array U8 16#usize))
      (idx : U32) (bctr : U64),
      host.compress_merkle_path_on leaf sibs idx bctr level_stride key flags platform =
        ok (pathSpec leaf sibs.val idx bctr level_stride key flags))
    (rem : Nat) :
    ∀ (cur : Usize) (out : Slice (Array U8 16#usize)),
      out.val.length = n.val →
      cur.val ≤ n.val →
      n.val - cur.val = rem →
      (∀ j, j < cur.val →
        out.val[j]? = laneRoot leafSpec pathSpec records record_stride.val height.val
          indices leaf_counters node_base_counters level_stride key flags j) →
      ∃ out',
        ffi_tweak.compress_merkle_paths_on_loop { start := cur, «end» := n }
          records record_stride height indices leaf_counters node_base_counters
          level_stride key flags out platform = ok out' ∧
        out'.val.length = n.val ∧
        ∀ j, j < n.val →
          out'.val[j]? = laneRoot leafSpec pathSpec records record_stride.val height.val
            indices leaf_counters node_base_counters level_stride key flags j := by
  induction rem with
  | zero =>
    intro cur out hout_len hle hrem hpre
    have hge : n.val ≤ cur.val := by omega
    have hnext : core.iter.range.IteratorRange.next core.iter.range.StepUsize
        { start := cur, «end» := n } = ok (none, { start := cur, «end» := n }) := by
      have hltf : core.cmp.impls.PartialOrdUsize.lt cur n = false := by
        simp [core.cmp.impls.PartialOrdUsize.lt]; omega
      unfold core.iter.range.IteratorRange.next core.iter.range.StepUsize core.iter.range.UScalarStep
      simp [hltf]
    have hbody0 : ffi_tweak.compress_merkle_paths_on_loop.body
        records record_stride height indices leaf_counters node_base_counters
        level_stride key flags platform { start := cur, «end» := n } out =
        ok (done out) := by
      unfold ffi_tweak.compress_merkle_paths_on_loop.body
      rw [hnext, bind_ok]; rfl
    refine ⟨out, ?_, hout_len, fun j hj => hpre j (by omega)⟩
    unfold ffi_tweak.compress_merkle_paths_on_loop
    rw [loop.eq_1]; dsimp only
    rw [hbody0, bind_ok]
  | succ rem ih =>
    intro cur out hout_len hle hrem hpre
    have h1u : (1#usize).val = 1 := rfl
    have hlt : cur.val < n.val := by omega
    have hcur_le : cur.val ≤ n.val - 1 := by omega
    have hrec_lt : records.val.length ≤ UScalar.max .Usize := by
      have := usize_val_le_max records.len; simpa using this
    have hbase_le : cur.val * record_stride.val + (height.val + 1) ≤ records.val.length := by
      have hmul_le : cur.val * record_stride.val ≤ (n.val - 1) * record_stride.val :=
        Nat.mul_le_mul_right record_stride.val hcur_le
      omega
    obtain ⟨cur1, hcur1_add, hcur1_val⟩ := add_usize_both cur 1#usize (by
      have := usize_val_le_max n; omega)
    have hnext : core.iter.range.IteratorRange.next core.iter.range.StepUsize
        { start := cur, «end» := n } = ok (some cur, { start := cur1, «end» := n }) := by
      have hltt : core.cmp.impls.PartialOrdUsize.lt cur n = true := by
        simp [core.cmp.impls.PartialOrdUsize.lt]; omega
      have hfit : cur.val + (1#usize).val ≤ UScalar.max .Usize := by
        have := usize_val_le_max n; omega
      have hfwd : core.iter.range.UScalarStep.forward_checked cur 1#usize = ok (some cur1) := by
        unfold core.iter.range.UScalarStep.forward_checked
        simp only [hfit, ↓reduceDIte]
        congr 2
        apply UScalar.eq_of_val_eq
        rw [UScalar.ofNatCore_val_eq]; omega
      unfold core.iter.range.IteratorRange.next core.iter.range.StepUsize core.iter.range.UScalarStep
      simp [hltt, hfwd]
    obtain ⟨base, hbase_eq, hbase_val⟩ := mul_usize_both cur record_stride (by omega)
    obtain ⟨b1, hb1_eq, hb1_val⟩ := add_usize_both base 1#usize (by omega)
    obtain ⟨b2, hb2_eq, hb2_val⟩ := add_usize_both b1 height (by omega)
    have hbase_lt : base.val < records.val.length := by omega
    have hraw_idx : Slice.index_usize records base = ok (records.val[base.val]'hbase_lt) := by
      simp [Slice.index_usize, hbase_lt]
    have hleaf_step : ∃ leaf,
        (match leaf_counters with
         | none => Slice.index_usize records base
         | some lc => do
             let a ← Slice.index_usize records base
             let i1 ← Slice.index_usize lc cur
             ffi_packed.compress_one_at 16#usize (Array.to_slice a) i1 key flags platform) = ok leaf ∧
        (match leaf_counters with
         | none => leaf = records.val[base.val]'hbase_lt
         | some lc => ∃ (hlc_lt : cur.val < lc.val.length),
             leaf = leafSpec (records.val[base.val]'hbase_lt) (lc.val[cur.val]'hlc_lt) key flags) := by
      cases leaf_counters with
      | none =>
        exact ⟨records.val[base.val]'hbase_lt, hraw_idx, rfl⟩
      | some lc =>
        have hlc_lt : cur.val < lc.val.length := by rw [hlc_len lc rfl]; omega
        have hlc_idx : Slice.index_usize lc cur = ok (lc.val[cur.val]'hlc_lt) := by
          simp [Slice.index_usize, hlc_lt]
        refine ⟨leafSpec (records.val[base.val]'hbase_lt) (lc.val[cur.val]'hlc_lt) key flags, ?_, hlc_lt, rfl⟩
        simp only [hraw_idx, hlc_idx, ffi_packed.compress_one_at, hone, bind_ok]
    obtain ⟨leaf, hleaf_eval, hleaf_val⟩ := hleaf_step
    have hslice_bounds : b1 ≤ b2 ∧ b2.val ≤ records.length := by
      constructor
      · change b1.val ≤ b2.val; omega
      · show b2.val ≤ records.val.length; omega
    let sibsSlice : Slice (Array U8 16#usize) :=
      Slice.from (records.val.slice b1.val b2.val) (by
        have hlen : (records.val.slice b1.val b2.val).length ≤ records.val.length := by
          simp [List.slice]
        have hrm := records.property; omega)
    have hsibs_idx : core.slice.index.Slice.index
        (core.slice.index.SliceIndexRangeUsizeSlice (Array U8 16#usize))
        records { start := b1, «end» := b2 } = ok sibsSlice := by
      simp [core.slice.index.Slice.index, core.slice.index.SliceIndexRangeUsizeSlice.index,
            hslice_bounds.1, hslice_bounds.2, sibsSlice]
    have hidx_lt : cur.val < indices.val.length := by omega
    have hnb_lt : cur.val < node_base_counters.val.length := by omega
    have hidx_eval : Slice.index_usize indices cur = ok (indices.val[cur.val]'hidx_lt) := by
      simp [Slice.index_usize, hidx_lt]
    have hnb_eval : Slice.index_usize node_base_counters cur = ok (node_base_counters.val[cur.val]'hnb_lt) := by
      simp [Slice.index_usize, hnb_lt]
    let resNode := pathSpec leaf sibsSlice.val (indices.val[cur.val]'hidx_lt)
      (node_base_counters.val[cur.val]'hnb_lt) level_stride key flags
    have hout_lt : cur.val < out.val.length := by omega
    obtain ⟨out1, hupd, hout1_eq⟩ := Checked.succeeds (Slice.update_spec out cur resNode (by omega))
    have hbody : ffi_tweak.compress_merkle_paths_on_loop.body
        records record_stride height indices leaf_counters node_base_counters
        level_stride key flags platform { start := cur, «end» := n } out =
        ok (cont ({ start := cur1, «end» := n }, out1)) := by
      unfold ffi_tweak.compress_merkle_paths_on_loop.body
      cases leaf_counters with
      | none =>
        subst hleaf_val
        simp only [hnext, bind_ok, uncurry_apply_pair,
                   hbase_eq.1, hbase_eq.2, hb1_eq.1, hb1_eq.2, hb2_eq.1, hb2_eq.2,
                   Std.lift, hraw_idx, hsibs_idx, hidx_eval, hnb_eval,
                   ffi_tweak.compress_merkle_path_on, hpath, resNode, hupd]
      | some lc =>
        have hlc_lt : cur.val < lc.val.length := by rw [hlc_len lc rfl]; omega
        have hlc_idx : Slice.index_usize lc cur = ok (lc.val[cur.val]'hlc_lt) := by
          simp [Slice.index_usize, hlc_lt]
        have hleaf_eq : leaf = leafSpec (records.val[base.val]'hbase_lt) (lc.val[cur.val]'hlc_lt) key flags := by
          obtain ⟨_, heq⟩ := hleaf_val; exact heq
        simp only [hnext, bind_ok, uncurry_apply_pair,
                   hbase_eq.1, hbase_eq.2, hb1_eq.1, hb1_eq.2, hb2_eq.1, hb2_eq.2,
                   Std.lift, hraw_idx, hlc_idx, ffi_packed.compress_one_at, hone,
                   hsibs_idx, hidx_eval, hnb_eval, ffi_tweak.compress_merkle_path_on, hpath,
                   ← hleaf_eq, ← show resNode = pathSpec leaf sibsSlice.val (indices.val[cur.val]'hidx_lt)
                     (node_base_counters.val[cur.val]'hnb_lt) level_stride key flags from rfl, hupd]
    have hres_eq : some resNode = laneRoot leafSpec pathSpec records record_stride.val height.val
        indices leaf_counters node_base_counters level_stride key flags cur.val := by
      unfold laneRoot; dsimp only
      have hb_raw : records.val[cur.val * record_stride.val]? = some (records.val[base.val]'hbase_lt) := by
        rw [← hbase_val]; exact List.getElem?_eq_getElem hbase_lt
      have hi_raw : indices.val[cur.val]? = some (indices.val[cur.val]'hidx_lt) := List.getElem?_eq_getElem hidx_lt
      have hn_raw : node_base_counters.val[cur.val]? = some (node_base_counters.val[cur.val]'hnb_lt) :=
        List.getElem?_eq_getElem hnb_lt
      have hsibs_eq : sibsSlice.val = (records.val.drop (cur.val * record_stride.val + 1)).take height.val := by
        have h1 : sibsSlice.val = records.val.slice b1.val b2.val := by simp [sibsSlice]
        rw [h1, List.slice]
        rw [show b1.val = cur.val * record_stride.val + 1 by omega,
            show b2.val - (cur.val * record_stride.val + 1) = height.val by omega]
      rw [hb_raw, hi_raw, hn_raw]
      cases leaf_counters with
      | none =>
        simp only [resNode, hleaf_val, hsibs_eq]
      | some lc =>
        obtain ⟨hlc_lt, hleaf_eq⟩ := hleaf_val
        have hlc_raw : lc.val[cur.val]? = some (lc.val[cur.val]'hlc_lt) := List.getElem?_eq_getElem hlc_lt
        simp only [hlc_raw, resNode, hleaf_eq, hsibs_eq]
    have hout1_len : out1.val.length = n.val := by
      rw [hout1_eq, Slice.set_val_eq, List.length_set, hout_len]
    have hpre1 : ∀ j, j < cur1.val →
        out1.val[j]? = laneRoot leafSpec pathSpec records record_stride.val height.val
          indices leaf_counters node_base_counters level_stride key flags j := by
      intro j hj
      rw [hout1_eq, Slice.set_val_eq]
      by_cases hjeq : j = cur.val
      · subst hjeq; rw [List.getElem?_set_self hout_lt]; exact hres_eq
      · rw [List.getElem?_set_ne (Ne.symm hjeq)]; exact hpre j (by omega)
    obtain ⟨out', hloop', hlen', hpost'⟩ := ih cur1 out1 hout1_len (by omega) (by omega) hpre1
    refine ⟨out', ?_, hlen', hpost'⟩
    unfold ffi_tweak.compress_merkle_paths_on_loop
    rw [loop.eq_1]; dsimp only
    rw [hbody, bind_ok]
    exact hloop'

end MerkleVerify

namespace MerkleVerify

/-- Soundness contract for batched SIMD group runners (`W = 16` SME2, `W = 8` NEON)
    invoked by `ffi_tweak::compress_merkle_paths_on`. -/
def MerkleGroupsSpec [host : MerkleHost]
    (leafSpec : LeafOracle) (pathSpec : PathOracle)
    (W : Usize) (records : Slice (Array U8 16#usize)) (record_stride : Usize)
    (stride_bytes : U64) (height : Usize) (indices : Slice U32)
    (leaf_counters : Option (Slice U64)) (node_base_counters : Slice U64)
    (level_stride : U64) (key : Array U32 8#usize) (flags : U8) : Prop :=
  ∀ (out : Slice (Array U8 16#usize)) (done : Usize),
    out.val.length = indices.val.length →
    done.val ≤ out.val.length →
    (∀ j, j < done.val →
      out.val[j]? = laneRoot leafSpec pathSpec records record_stride.val height.val
        indices leaf_counters node_base_counters level_stride key flags j) →
    ∃ out' done',
      host.run_merkle_groups W records record_stride stride_bytes height indices
        leaf_counters node_base_counters level_stride key (expectedRootFlags flags) out done =
        ok (out', done') ∧
      out'.val.length = out.val.length ∧
      done.val ≤ done'.val ∧ done'.val ≤ out.val.length ∧
      ∀ j, j < done'.val →
        out'.val[j]? = laneRoot leafSpec pathSpec records record_stride.val height.val
          indices leaf_counters node_base_counters level_stride key flags j

/-- Exact empty-batch fast path: `out.is_empty()` returns `ok out` without
    checking `record_stride` or `records.len()`. -/
theorem compress_merkle_paths_on_empty [host : MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 16#usize)) (platform : platform.Platform)
    (hout : out.val.length = 0)
    (hidx : indices.val.length = 0)
    (hnb : node_base_counters.val.length = 0)
    (hlc : ∀ lc, leaf_counters = some lc → lc.val.length = 0) :
    ffi_tweak.compress_merkle_paths_on records record_stride height indices
      leaf_counters node_base_counters level_stride key flags out platform = ok out := by
  have hn0 : Slice.len out = 0#usize := UScalar.eq_of_val_eq (by simp [hout])
  have hi0 : Slice.len indices = Slice.len out := UScalar.eq_of_val_eq (by simp [hidx, hout])
  have hnb0 : Slice.len node_base_counters = Slice.len out := UScalar.eq_of_val_eq (by simp [hnb, hout])
  unfold ffi_tweak.compress_merkle_paths_on
  cases hlc_eq : leaf_counters with
  | none => simp only [hi0, hnb0, hn0, ↓reduceIte, bind_ok]
  | some lc =>
    have hlc0 : Slice.len lc = Slice.len out := UScalar.eq_of_val_eq (by simp [hlc lc hlc_eq, hout])
    simp only [hi0, hnb0, hlc0, hn0, ↓reduceIte, bind_ok]

/-- End-to-end exactness of `ffi_tweak::compress_merkle_paths_on` across SME2 16-lane,
    NEON 8-lane, and scalar tail loops, for both `leaf_counters = none` and `some lc`. -/
theorem compress_merkle_paths_on_exact [host : MerkleHost]
    (leafSpec : LeafOracle) (pathSpec : PathOracle)
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 16#usize)) (platform : platform.Platform)
    (hidx : indices.val.length = out.val.length)
    (hnb : node_base_counters.val.length = out.val.length)
    (hlc : ∀ lc, leaf_counters = some lc → lc.val.length = out.val.length)
    (hmin_ok : height.val + 1 ≤ UScalar.max .Usize)
    (hstride_ge : height.val + 1 ≤ record_stride.val)
    (hrec_ge : out.val.length > 0 →
      (out.val.length - 1) * record_stride.val + (height.val + 1) ≤ records.val.length)
    (hstride_bytes_ok : out.val.length ≥ 8 →
      record_stride.val * 16 ≤ UScalar.max .Usize ∧ record_stride.val * 16 ≤ UScalar.max .U64)
    (hgrp16 : out.val.length > 0 →
      MerkleGroupsSpec leafSpec pathSpec 16#usize records record_stride
        (if out.val.length ≥ 8 then UScalar.cast .U64 (Usize.wrapping_mul record_stride 16#usize) else 0#u64)
        height indices leaf_counters node_base_counters level_stride key flags)
    (hgrp8 : out.val.length > 0 →
      MerkleGroupsSpec leafSpec pathSpec 8#usize records record_stride
        (if out.val.length ≥ 8 then UScalar.cast .U64 (Usize.wrapping_mul record_stride 16#usize) else 0#u64)
        height indices leaf_counters node_base_counters level_stride key flags)
    (hone : ∀ (a : Array U8 16#usize) (c : U64),
      host.compress_one_at 16#usize (Array.to_slice a) c key flags platform =
        ok (leafSpec a c key flags))
    (hpath : ∀ (leaf : Array U8 16#usize) (sibs : Slice (Array U8 16#usize))
      (idx : U32) (bctr : U64),
      host.compress_merkle_path_on leaf sibs idx bctr level_stride key flags platform =
        ok (pathSpec leaf sibs.val idx bctr level_stride key flags)) :
    ∃ out',
      ffi_tweak.compress_merkle_paths_on records record_stride height indices
        leaf_counters node_base_counters level_stride key flags out platform = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j, j < out.val.length →
        out'.val[j]? = laneRoot leafSpec pathSpec records record_stride.val height.val
          indices leaf_counters node_base_counters level_stride key flags j := by
  by_cases hn0 : out.val.length = 0
  · exact ⟨out, compress_merkle_paths_on_empty records record_stride height indices
      leaf_counters node_base_counters level_stride key flags out platform
      hn0 (by omega) (by omega) (fun lc h => by rw [hlc lc h]; omega),
      rfl, fun j hj => by omega⟩
  · have hn_pos : 0 < out.val.length := by omega
    have hrec_ge' := hrec_ge hn_pos
    have h1u : (1#usize).val = 1 := rfl
    have h16u : (16#usize).val = 16 := rfl
    have hrec_max : records.val.length ≤ UScalar.max .Usize := by
      have := usize_val_le_max records.len; simpa using this
    have hi_eq : Slice.len indices = Slice.len out := UScalar.eq_of_val_eq (by simp [hidx])
    have hnb_eq : Slice.len node_base_counters = Slice.len out := UScalar.eq_of_val_eq (by simp [hnb])
    have hn_ne : Slice.len out ≠ 0#usize := fun h => hn0 (by have := congrArg UScalar.val h; simpa using this)
    have hlc_ok : (match leaf_counters with
        | none => True
        | some lc => Slice.len lc = Slice.len out) := by
      cases leaf_counters with
      | none => trivial
      | some lc => exact UScalar.eq_of_val_eq (by simp [hlc lc rfl])
    obtain ⟨min_stride, hmin_add, hmin_val⟩ := add_usize_both height 1#usize hmin_ok
    have hchk_min : Usize.checked_add height 1#usize = some min_stride :=
      checked_add_usize_eq height 1#usize min_stride hmin_add.1
    have hstride_ge_u : record_stride ≥ min_stride := by
      change min_stride.val ≤ record_stride.val; omega
    obtain ⟨nm1, hnm1_sub, hnm1_val⟩ := sub_usize_both (Slice.len out) 1#usize (by
      change 1 ≤ out.val.length; omega)
    have hnm1_eq : nm1.val = out.val.length - 1 := by simp [hnm1_val, h1u]
    have hnm1_mul : nm1.val * record_stride.val = (out.val.length - 1) * record_stride.val := by
      rw [hnm1_eq]
    obtain ⟨prod, hprod_mul, hprod_val⟩ := mul_usize_both nm1 record_stride (by omega)
    have hchk_mul : Usize.checked_mul nm1 record_stride = some prod :=
      checked_mul_usize_eq nm1 record_stride prod hprod_mul.1
    obtain ⟨needed, hneed_add, hneed_val⟩ := add_usize_both prod min_stride (by omega)
    have hand_then : core.option.Option.and_then
        ffi_tweak.compress_merkle_paths_on.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize
        (some prod) min_stride = ok (some needed) := by
      simp [core.option.Option.and_then,
            ffi_tweak.compress_merkle_paths_on.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize.call_once,
            checked_add_usize_eq prod min_stride needed hneed_add.1]
    have hrec_ge_u : Slice.len records ≥ needed := by
      change needed.val ≤ records.val.length; omega
    let sb := if out.val.length ≥ 8 then UScalar.cast .U64 (Std.Usize.wrapping_mul record_stride 16#usize) else 0#u64
    -- Step through SME2 (if SME2) and NEON group runners
    have hstep1 : ∃ out1 done1,
        (match platform with
         | .NEON => out1 = out ∧ done1 = 0#usize
         | .SME2 =>
             host.run_merkle_groups 16#usize records record_stride sb height indices
               leaf_counters node_base_counters level_stride key (expectedRootFlags flags) out 0#usize =
               ok (out1, done1)) ∧
        out1.val.length = out.val.length ∧
        done1.val ≤ out.val.length ∧
        ∀ j, j < done1.val →
          out1.val[j]? = laneRoot leafSpec pathSpec records record_stride.val height.val
            indices leaf_counters node_base_counters level_stride key flags j := by
      cases platform with
      | NEON => exact ⟨out, 0#usize, ⟨rfl, rfl⟩, rfl, Nat.zero_le _, fun j hj => by simp at hj⟩
      | SME2 =>
        obtain ⟨out1, done1, hr1, hlen1, _, hle1, hpre1⟩ :=
          hgrp16 hn_pos out 0#usize hidx.symm (Nat.zero_le _) (fun j hj => by simp at hj)
        exact ⟨out1, done1, hr1, hlen1, hle1, hpre1⟩
    obtain ⟨out1, done1, hs1, hlen1, hle1, hpre1⟩ := hstep1
    obtain ⟨out2, done2, hs2, hlen2, _, hle2, hpre2⟩ :=
      hgrp8 hn_pos out1 done1 (by omega) (by omega) hpre1
    have hlen2' : out2.val.length = out.val.length := by omega
    have hle2' : done2.val ≤ out.val.length := by omega
    obtain ⟨out', hloop, hlen', hpost'⟩ :=
      merkle_tail_loop_exact leafSpec pathSpec records record_stride height indices
        leaf_counters node_base_counters level_stride key flags platform (Slice.len out) hn_pos
        hidx hnb hlc hstride_ge hrec_ge' hone hpath (out.val.length - done2.val) done2 out2
        hlen2' hle2' rfl hpre2
    refine ⟨out', ?_, hlen', hpost'⟩
    unfold ffi_tweak.compress_merkle_paths_on
    have hcs : CHUNK_START = ok 1#u8 := by rw [CHUNK_START]; rfl
    have hce : CHUNK_END = ok 2#u8 := by rw [CHUNK_END]; rfl
    have hrt : ROOT = ok 8#u8 := by rw [ROOT]; rfl
    have hrf_def : core.convert.num.FromU64U8.from (((flags ||| 1#u8) ||| 2#u8) ||| 8#u8) = expectedRootFlags flags := rfl
    have finish : ∀ (sb_val : U64), sb_val = sb →
        (do
          let b ← match platform with | .NEON => ok false | .SME2 => ok true
          let (out1', done1') ←
            if b then
              ffi_tweak.run_merkle_groups 16#usize
                ffi_tweak.compress_merkle_paths_on.closure_1.Insts.CoreOpsFunctionFnMutPairShared6MerkleBatchArgsU64Bool
                records record_stride sb_val height indices leaf_counters node_base_counters
                level_stride key (expectedRootFlags flags) out 0#usize ()
            else ok (out, 0#usize)
          let p1 ← match platform with
            | .NEON => ok merkle_api.platform.Platform.NEON
            | .SME2 => ok merkle_api.platform.Platform.SME2
          let (out2', done2') ←
            ffi_tweak.run_merkle_groups 8#usize
              ffi_tweak.compress_merkle_paths_on.closure_2.Insts.CoreOpsFunctionFnMutPairShared6MerkleBatchArgsU64Bool
              records record_stride sb_val height indices leaf_counters node_base_counters
              level_stride key (expectedRootFlags flags) out1' done1' ()
          ffi_tweak.compress_merkle_paths_on_loop
            { start := done2', «end» := Slice.len out } records record_stride height
            indices leaf_counters node_base_counters level_stride key flags out2' p1) = ok out' := by
      intro sb_val hsbv; subst hsbv
      cases platform with
      | NEON =>
        rcases hs1 with ⟨ho1, hd1⟩
        subst ho1; subst hd1
        simp only [bind_ok, Bool.false_eq_true, ↓reduceIte, uncurry_apply_pair,
                   ffi_tweak.run_merkle_groups]
        rw [hs2, bind_ok, uncurry_apply_pair]
        exact hloop
      | SME2 =>
        dsimp only at hs1
        simp only [bind_ok, ↓reduceIte, ffi_tweak.run_merkle_groups]
        rw [hs1, bind_ok, uncurry_apply_pair, hs2, bind_ok, uncurry_apply_pair]
        exact hloop
    by_cases hge8 : out.val.length ≥ 8
    · have hge8_u : Slice.len out ≥ 8#usize := by change 8 ≤ out.val.length; exact hge8
      obtain ⟨h16_u, h16_64⟩ := hstride_bytes_ok hge8
      have hr16_eq : record_stride.val * (16#usize).val = record_stride.val * 16 := by rw [h16u]
      obtain ⟨sb_u, hsb_mul, hsb_val⟩ := mul_usize_both record_stride 16#usize (by omega)
      have hchk16 : Usize.checked_mul record_stride 16#usize = some sb_u :=
        checked_mul_usize_eq record_stride 16#usize sb_u hsb_mul.1
      have htry : U64.Insts.CoreConvertTryFromUsizeTryFromIntError.try_from sb_u =
          ok (.Ok (UScalar.cast .U64 sb_u)) := by
        have hle64 : sb_u.val ≤ UScalar.max .U64 := by omega
        unfold U64.Insts.CoreConvertTryFromUsizeTryFromIntError.try_from
        simp only [hle64, ↓reduceDIte]
      have hsb_def : UScalar.cast .U64 sb_u = sb := by simp [sb, hge8, hsb_mul.2]
      cases leaf_counters with
      | none =>
        simp only [hi_eq, hnb_eq, ↓reduceIte, bind_ok, hn_ne, hchk_min, Std.lift,
                   core.option.Option.expect, ofOption, hstride_ge_u, hnm1_sub.1, hnm1_sub.2,
                   hchk_mul, hand_then, hrec_ge_u, hcs, hce, hrt, hrf_def, hge8_u, hchk16,
                   htry, core.result.Result.expect]
        exact finish _ hsb_def
      | some lc =>
        simp only [hi_eq, hnb_eq, hlc_ok, ↓reduceIte, bind_ok, hn_ne, hchk_min, Std.lift,
                   core.option.Option.expect, ofOption, hstride_ge_u, hnm1_sub.1, hnm1_sub.2,
                   hchk_mul, hand_then, hrec_ge_u, hcs, hce, hrt, hrf_def, hge8_u, hchk16,
                   htry, core.result.Result.expect]
        exact finish _ hsb_def
    · have hge8_u : ¬ (Slice.len out ≥ 8#usize) := by change ¬ (8 ≤ out.val.length); exact hge8
      have hsb_def : 0#u64 = sb := by simp [sb, hge8]
      cases leaf_counters with
      | none =>
        simp only [hi_eq, hnb_eq, ↓reduceIte, bind_ok, hn_ne, hchk_min, Std.lift,
                   core.option.Option.expect, ofOption, hstride_ge_u, hnm1_sub.1, hnm1_sub.2,
                   hchk_mul, hand_then, hrec_ge_u, hcs, hce, hrt, hrf_def, hge8_u]
        exact finish _ hsb_def
      | some lc =>
        simp only [hi_eq, hnb_eq, hlc_ok, ↓reduceIte, bind_ok, hn_ne, hchk_min, Std.lift,
                   core.option.Option.expect, ofOption, hstride_ge_u, hnm1_sub.1, hnm1_sub.2,
                   hchk_mul, hand_then, hrec_ge_u, hcs, hce, hrt, hrf_def, hge8_u]
        exact finish _ hsb_def

end MerkleVerify

namespace MerkleVerify

/-! ### Fail-Closed Refusal Proofs for `ffi_tweak::compress_merkle_paths_on` -/

theorem compress_merkle_paths_on_refuses_bad_indices [host : MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 16#usize)) (platform : platform.Platform)
    (hne : indices.val.length ≠ out.val.length) :
    ffi_tweak.compress_merkle_paths_on records record_stride height indices
      leaf_counters node_base_counters level_stride key flags out platform = fail .panic := by
  have hne_u : Slice.len indices ≠ Slice.len out := fun h =>
    hne (by have := congrArg UScalar.val h; simpa using this)
  unfold ffi_tweak.compress_merkle_paths_on
  simp [hne_u, core.fmt.Arguments.from_str]
  exact bind_ok _ _

theorem compress_merkle_paths_on_refuses_bad_node_base [host : MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 16#usize)) (platform : platform.Platform)
    (hidx : indices.val.length = out.val.length)
    (hne : node_base_counters.val.length ≠ out.val.length) :
    ffi_tweak.compress_merkle_paths_on records record_stride height indices
      leaf_counters node_base_counters level_stride key flags out platform = fail .panic := by
  have hi_eq : Slice.len indices = Slice.len out := UScalar.eq_of_val_eq (by simp [hidx])
  have hne_u : Slice.len node_base_counters ≠ Slice.len out := fun h =>
    hne (by have := congrArg UScalar.val h; simpa using this)
  unfold ffi_tweak.compress_merkle_paths_on
  simp [hi_eq, hne_u, core.fmt.Arguments.from_str]
  exact bind_ok _ _

theorem compress_merkle_paths_on_refuses_bad_leaf_counters [host : MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (lc : Slice U64)
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 16#usize)) (platform : platform.Platform)
    (hidx : indices.val.length = out.val.length)
    (hnb : node_base_counters.val.length = out.val.length)
    (hne : lc.val.length ≠ out.val.length) :
    ffi_tweak.compress_merkle_paths_on records record_stride height indices
      (some lc) node_base_counters level_stride key flags out platform = fail .panic := by
  have hi_eq : Slice.len indices = Slice.len out := UScalar.eq_of_val_eq (by simp [hidx])
  have hnb_eq : Slice.len node_base_counters = Slice.len out := UScalar.eq_of_val_eq (by simp [hnb])
  have hne_u : Slice.len lc ≠ Slice.len out := fun h =>
    hne (by have := congrArg UScalar.val h; simpa using this)
  unfold ffi_tweak.compress_merkle_paths_on
  simp [hi_eq, hnb_eq, hne_u, core.fmt.Arguments.from_str]
  exact bind_ok _ _

private theorem panic_fmt_display {T α : Type _} {I : core.fmt.Display T} (x : T)
    (k : core.fmt.rt.Argument → Result α) :
    (do let a ← core.fmt.rt.Argument.new_display I x; k a) = k () := by
  simp only [core.fmt.rt.Argument.new_display]; exact bind_ok _ _

private theorem panic_fmt_new {N M : Usize} {α : Type _}
    (a : Array U8 N) (b : Array core.fmt.rt.Argument M) :
    (do let _ ← core.fmt.Arguments.new a b; fail Error.panic : Result α) = fail Error.panic := by
  simp only [core.fmt.Arguments.new]; exact bind_ok _ _

theorem compress_merkle_paths_on_refuses_short_stride [host : MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 16#usize)) (platform : platform.Platform)
    (hn_pos : 0 < out.val.length)
    (hidx : indices.val.length = out.val.length)
    (hnb : node_base_counters.val.length = out.val.length)
    (hlc : ∀ lc, leaf_counters = some lc → lc.val.length = out.val.length)
    (hmin_ok : height.val + 1 ≤ UScalar.max .Usize)
    (hshort : record_stride.val < height.val + 1) :
    ffi_tweak.compress_merkle_paths_on records record_stride height indices
      leaf_counters node_base_counters level_stride key flags out platform = fail .panic := by
  have h1u : (1#usize).val = 1 := rfl
  have hi_eq : Slice.len indices = Slice.len out := UScalar.eq_of_val_eq (by simp [hidx])
  have hnb_eq : Slice.len node_base_counters = Slice.len out := UScalar.eq_of_val_eq (by simp [hnb])
  have hn_ne : Slice.len out ≠ 0#usize := fun h => by
    have h0 : out.val.length = 0 := by simpa [Slice.len] using congrArg UScalar.val h
    exact Nat.ne_of_gt hn_pos h0
  have hlc_ok : (match leaf_counters with
      | none => True
      | some lc => Slice.len lc = Slice.len out) := by
    cases leaf_counters with
    | none => trivial
    | some lc => exact UScalar.eq_of_val_eq (by simp [hlc lc rfl])
  obtain ⟨min_stride, hmin_add, hmin_val⟩ := add_usize_both height 1#usize (by rw [h1u]; exact hmin_ok)
  rw [h1u] at hmin_val
  have hchk_min : Usize.checked_add height 1#usize = some min_stride :=
    checked_add_usize_eq height 1#usize min_stride hmin_add.1
  have hnotge : ¬ (min_stride.val ≤ record_stride.val) := by omega
  unfold ffi_tweak.compress_merkle_paths_on
  cases leaf_counters with
  | none =>
    simp [hi_eq, hnb_eq, hn_ne, hchk_min, Std.lift, core.option.Option.expect, ofOption, hnotge,
          panic_fmt_display, panic_fmt_new, bind_fail]
  | some lc =>
    simp [hi_eq, hnb_eq, hlc_ok, hn_ne, hchk_min, Std.lift, core.option.Option.expect, ofOption, hnotge,
          panic_fmt_display, panic_fmt_new, bind_fail]

theorem compress_merkle_paths_on_refuses_short_records [host : MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters : Option (Slice U64))
    (node_base_counters : Slice U64) (level_stride : U64)
    (key : Array U32 8#usize) (flags : U8)
    (out : Slice (Array U8 16#usize)) (platform : platform.Platform)
    (hn_pos : 0 < out.val.length)
    (hidx : indices.val.length = out.val.length)
    (hnb : node_base_counters.val.length = out.val.length)
    (hlc : ∀ lc, leaf_counters = some lc → lc.val.length = out.val.length)
    (hmin_ok : height.val + 1 ≤ UScalar.max .Usize)
    (hstride_ge : height.val + 1 ≤ record_stride.val)
    (hneed_ok : (out.val.length - 1) * record_stride.val + (height.val + 1) ≤ UScalar.max .Usize)
    (hshort : records.val.length < (out.val.length - 1) * record_stride.val + (height.val + 1)) :
    ffi_tweak.compress_merkle_paths_on records record_stride height indices
      leaf_counters node_base_counters level_stride key flags out platform = fail .panic := by
  have h1u : (1#usize).val = 1 := rfl
  have hi_eq : Slice.len indices = Slice.len out := UScalar.eq_of_val_eq (by simp [hidx])
  have hnb_eq : Slice.len node_base_counters = Slice.len out := UScalar.eq_of_val_eq (by simp [hnb])
  have hn_ne : Slice.len out ≠ 0#usize := fun h => by
    have h0 : out.val.length = 0 := by simpa [Slice.len] using congrArg UScalar.val h
    exact Nat.ne_of_gt hn_pos h0
  have hlc_ok : (match leaf_counters with
      | none => True
      | some lc => Slice.len lc = Slice.len out) := by
    cases leaf_counters with
    | none => trivial
    | some lc => exact UScalar.eq_of_val_eq (by simp [hlc lc rfl])
  obtain ⟨min_stride, hmin_add, hmin_val⟩ := add_usize_both height 1#usize (by rw [h1u]; exact hmin_ok)
  rw [h1u] at hmin_val
  have hchk_min : Usize.checked_add height 1#usize = some min_stride :=
    checked_add_usize_eq height 1#usize min_stride hmin_add.1
  have hstride_ge_u : min_stride.val ≤ record_stride.val := by omega
  obtain ⟨nm1, hnm1_sub, hnm1_val⟩ := sub_usize_both (Slice.len out) 1#usize (by
    change 1 ≤ out.val.length; omega)
  have hnm1_eq : nm1.val = out.val.length - 1 := by simp [hnm1_val, h1u]
  have hnm1_mul : nm1.val * record_stride.val = (out.val.length - 1) * record_stride.val := by
    rw [hnm1_eq]
  obtain ⟨prod, hprod_mul, hprod_val⟩ := mul_usize_both nm1 record_stride (by omega)
  have hchk_mul : Usize.checked_mul nm1 record_stride = some prod :=
    checked_mul_usize_eq nm1 record_stride prod hprod_mul.1
  obtain ⟨needed, hneed_add, hneed_val⟩ := add_usize_both prod min_stride (by omega)
  have hand_then : core.option.Option.and_then
      ffi_tweak.compress_merkle_paths_on.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize
      (some prod) min_stride = ok (some needed) := by
    simp [core.option.Option.and_then,
          ffi_tweak.compress_merkle_paths_on.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize.call_once,
          checked_add_usize_eq prod min_stride needed hneed_add.1]
  have hnotge : ¬ (needed.val ≤ records.val.length) := by omega
  unfold ffi_tweak.compress_merkle_paths_on
  cases leaf_counters with
  | none =>
    simp [hi_eq, hnb_eq, hn_ne, hchk_min, Std.lift, core.option.Option.expect, ofOption, hstride_ge_u,
          hnm1_sub.1, hnm1_sub.2, hchk_mul, hand_then, hnotge,
          panic_fmt_display, panic_fmt_new, bind_fail]
  | some lc =>
    simp [hi_eq, hnb_eq, hlc_ok, hn_ne, hchk_min, Std.lift, core.option.Option.expect, ofOption, hstride_ge_u,
          hnm1_sub.1, hnm1_sub.2, hchk_mul, hand_then, hnotge,
          panic_fmt_display, panic_fmt_new, bind_fail]

/-! ### Public `Compressor` Dispatch Proofs (All 6 Remaining Methods) -/

theorem compressor_compress_many_at_exact [host : MerkleHost]
    {N OUT : Usize} (self : throughput.Compressor)
    (inputs : Slice (Array U8 N)) (counters : Slice U64)
    (out : Slice (Array U8 OUT)) (turn : platform.Sme2Turn)
    (hturn : host.turn_if self (decide (out.len ≥ SME2_SIZED_BATCH)) = ok turn) :
    throughput.Compressor.compress_many_at self inputs counters out =
      host.compress_many_at_on inputs counters self.domain.key self.domain.flags out turn.platform := by
  unfold throughput.Compressor.compress_many_at
  simp only [throughput.Compressor.turn_if, hturn, domain.Domain.impl.key, domain.Domain.impl.flags,
             platform.Sme2Turn.impl.platform, ffi_packed.compress_many_at_on, bind_ok]

theorem compressor_compress_many_32_sequential_exact [host : MerkleHost]
    {OUT : Usize} (self : throughput.Compressor) (inputs : Slice (Array U8 32#usize))
    (start_counter : U64) (out : Slice (Array U8 OUT)) (turn : platform.Sme2Turn)
    (hturn : host.turn_if self (decide (out.len ≥ SME2_SIZED_BATCH)) = ok turn) :
    throughput.Compressor.compress_many_32_sequential self inputs start_counter out =
      host.compress_many_32_seq_on inputs start_counter self.domain.key self.domain.flags out turn.platform := by
  unfold throughput.Compressor.compress_many_32_sequential
  simp only [throughput.Compressor.turn_if, hturn, domain.Domain.impl.key, domain.Domain.impl.flags,
             platform.Sme2Turn.impl.platform, ffi_tweak.compress_many_32_seq_on, bind_ok]

theorem compressor_compress_chains_16_exact [host : MerkleHost]
    (self : throughput.Compressor) (init : Slice (Array U8 16#usize))
    (base_counters : Slice U64) (steps : U32) (out : Slice (Array U8 16#usize))
    (turn : platform.Sme2Turn)
    (hturn : host.turn_if self (decide (out.len ≥ SME2_SIZED_BATCH)) = ok turn) :
    throughput.Compressor.compress_chains_16 self init base_counters steps out =
      host.compress_chains_16_on init base_counters steps self.domain.key self.domain.flags out turn.platform := by
  unfold throughput.Compressor.compress_chains_16
  simp only [throughput.Compressor.turn_if, hturn, domain.Domain.impl.key, domain.Domain.impl.flags,
             platform.Sme2Turn.impl.platform, ffi_tweak.compress_chains_16_on, bind_ok]

theorem compressor_compress_chains_16_strided_exact [host : MerkleHost]
    (self : throughput.Compressor) (init : Slice (Array U8 16#usize))
    (start_counter : U64) (lane_stride steps : U32) (out : Slice (Array U8 16#usize))
    (turn : platform.Sme2Turn)
    (hturn : host.turn_if self (decide (out.len ≥ SME2_SIZED_BATCH)) = ok turn) :
    throughput.Compressor.compress_chains_16_strided self init start_counter lane_stride steps out =
      host.compress_chains_16_strided_on init start_counter lane_stride steps self.domain.key self.domain.flags out turn.platform := by
  unfold throughput.Compressor.compress_chains_16_strided
  simp only [throughput.Compressor.turn_if, hturn, domain.Domain.impl.key, domain.Domain.impl.flags,
             platform.Sme2Turn.impl.platform, ffi_tweak.compress_chains_16_strided_on, bind_ok]

theorem compressor_compress_merkle_path_16_exact [host : MerkleHost]
    (self : throughput.Compressor) (leaf : Array U8 16#usize)
    (auth_path : Slice (Array U8 16#usize)) (leaf_index : U32)
    (base_counter level_stride : U64) :
    throughput.Compressor.compress_merkle_path_16 self leaf auth_path leaf_index base_counter level_stride =
      host.compress_merkle_path_on leaf auth_path leaf_index base_counter level_stride
        self.domain.key self.domain.flags self.platform := by
  unfold throughput.Compressor.compress_merkle_path_16
  simp only [throughput.Compressor.impl.platform, domain.Domain.impl.key, domain.Domain.impl.flags,
             ffi_tweak.compress_merkle_path_on, bind_ok]

theorem merkle_paths_from_nodes_exact [MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (node_base_counters : Slice U64) (level_stride : U64)
    (hnb : node_base_counters.val.length = indices.val.length)
    (hmin_ok : indices.val.length > 0 → height.val + 1 ≤ UScalar.max .Usize)
    (hstride_ge : indices.val.length > 0 → height.val + 1 ≤ record_stride.val)
    (hrec_ge : indices.val.length > 0 →
      (indices.val.length - 1) * record_stride.val + (height.val + 1) ≤ records.val.length) :
    ∃ p : throughput.MerklePaths,
      throughput.MerklePaths.from_nodes records record_stride height indices node_base_counters level_stride = ok p ∧
      p.records = records ∧ p.record_stride = record_stride ∧ p.height = height ∧
      p.indices = indices ∧ p.leaf_counters = none ∧
      p.node_base_counters = node_base_counters ∧ p.level_stride = level_stride ∧
      throughput.MerklePaths.len p = ok (Slice.len indices) ∧
      throughput.MerklePaths.is_empty p = ok (decide (indices.val.length = 0)) ∧
      throughput.MerklePaths.impl.height p = ok height := by
  have hnb_eq : Slice.len node_base_counters = Slice.len indices := UScalar.eq_of_val_eq hnb
  have h1u : (1#usize).val = 1 := rfl
  have hlen : throughput.MerklePaths.len
      { records, record_stride, height, indices, leaf_counters := none, node_base_counters, level_stride } =
      ok (Slice.len indices) := rfl
  have hemp : throughput.MerklePaths.is_empty
      { records, record_stride, height, indices, leaf_counters := none, node_base_counters, level_stride } =
      ok (decide (indices.val.length = 0)) := by
    unfold throughput.MerklePaths.is_empty core.slice.Slice.is_empty
    simp [Slice.len]
  have hht : throughput.MerklePaths.impl.height
      { records, record_stride, height, indices, leaf_counters := none, node_base_counters, level_stride } =
      ok height := rfl
  refine ⟨{ records, record_stride, height, indices, leaf_counters := none, node_base_counters, level_stride },
          ?_, rfl, rfl, rfl, rfl, rfl, rfl, rfl, hlen, hemp, hht⟩
  unfold throughput.MerklePaths.from_nodes throughput.MerklePaths.new_checked
  by_cases hn0 : indices.val.length = 0
  · have hnotgt : ¬ (Slice.len indices > 0#usize) := by
      change ¬ (0 < indices.val.length); omega
    simp [hnb_eq, hnotgt]
  · have hn_pos : indices.val.length > 0 := Nat.pos_of_ne_zero hn0
    have hgt0 : Slice.len indices > 0#usize := hn_pos
    obtain ⟨min_stride, hmin_add, hmin_val⟩ := add_usize_both height 1#usize (by rw [h1u]; exact hmin_ok hn_pos)
    rw [h1u] at hmin_val
    have hchk_min : Usize.checked_add height 1#usize = some min_stride :=
      checked_add_usize_eq height 1#usize min_stride hmin_add.1
    have hstride_ge_u : min_stride.val ≤ record_stride.val := by have := hstride_ge hn_pos; omega
    obtain ⟨nm1, hnm1_sub, hnm1_val⟩ := sub_usize_both (Slice.len indices) 1#usize (by change 1 ≤ indices.val.length; omega)
    have hnm1_eq : nm1.val = indices.val.length - 1 := by simp [hnm1_val, h1u]
    have hrec := hrec_ge hn_pos
    have hrec_bound : records.val.length ≤ UScalar.max .Usize := by
      simpa [UScalar.max, Usize.max, UScalarTy.Usize_numBits_eq, Usize.numBits] using records.property
    obtain ⟨prod, hprod_mul, hprod_val⟩ := mul_usize_both nm1 record_stride (by rw [hnm1_eq]; omega)
    have hchk_mul : Usize.checked_mul nm1 record_stride = some prod :=
      checked_mul_usize_eq nm1 record_stride prod hprod_mul.1
    obtain ⟨needed, hneed_add, hneed_val⟩ := add_usize_both prod min_stride (by rw [hprod_val, hnm1_eq]; omega)
    have hand_then : core.option.Option.and_then
        throughput.MerklePaths.new_checked.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize
        (some prod) min_stride = ok (some needed) := by
      simp [core.option.Option.and_then,
            throughput.MerklePaths.new_checked.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize.call_once,
            checked_add_usize_eq prod min_stride needed hneed_add.1]
    have hrec_ge_u : needed.val ≤ records.val.length := by rw [hneed_val, hprod_val, hnm1_eq]; omega
    simp [hnb_eq, hgt0, hchk_min, Std.lift, core.option.Option.expect, ofOption, hstride_ge_u,
          hnm1_sub.1, hnm1_sub.2, hchk_mul, hand_then, hrec_ge_u, massert]

theorem merkle_paths_from_leaves_exact [MerkleHost]
    (records : Slice (Array U8 16#usize)) (record_stride height : Usize)
    (indices : Slice U32) (leaf_counters node_base_counters : Slice U64) (level_stride : U64)
    (hlc : leaf_counters.val.length = indices.val.length)
    (hnb : node_base_counters.val.length = indices.val.length)
    (hmin_ok : indices.val.length > 0 → height.val + 1 ≤ UScalar.max .Usize)
    (hstride_ge : indices.val.length > 0 → height.val + 1 ≤ record_stride.val)
    (hrec_ge : indices.val.length > 0 →
      (indices.val.length - 1) * record_stride.val + (height.val + 1) ≤ records.val.length) :
    ∃ p : throughput.MerklePaths,
      throughput.MerklePaths.from_leaves records record_stride height indices leaf_counters node_base_counters level_stride = ok p ∧
      p.records = records ∧ p.record_stride = record_stride ∧ p.height = height ∧
      p.indices = indices ∧ p.leaf_counters = some leaf_counters ∧
      p.node_base_counters = node_base_counters ∧ p.level_stride = level_stride := by
  have hnb_eq : Slice.len node_base_counters = Slice.len indices := UScalar.eq_of_val_eq hnb
  have hlc_eq : Slice.len leaf_counters = Slice.len indices := UScalar.eq_of_val_eq hlc
  have h1u : (1#usize).val = 1 := rfl
  refine ⟨{ records, record_stride, height, indices, leaf_counters := some leaf_counters, node_base_counters, level_stride },
          ?_, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
  unfold throughput.MerklePaths.from_leaves throughput.MerklePaths.new_checked
  by_cases hn0 : indices.val.length = 0
  · have hnotgt : ¬ (Slice.len indices > 0#usize) := by change ¬ (0 < indices.val.length); omega
    simp [hnb_eq, hlc_eq, hnotgt]
  · have hn_pos : indices.val.length > 0 := Nat.pos_of_ne_zero hn0
    have hgt0 : Slice.len indices > 0#usize := hn_pos
    obtain ⟨min_stride, hmin_add, hmin_val⟩ := add_usize_both height 1#usize (by rw [h1u]; exact hmin_ok hn_pos)
    rw [h1u] at hmin_val
    have hchk_min : Usize.checked_add height 1#usize = some min_stride :=
      checked_add_usize_eq height 1#usize min_stride hmin_add.1
    have hstride_ge_u : min_stride.val ≤ record_stride.val := by have := hstride_ge hn_pos; omega
    obtain ⟨nm1, hnm1_sub, hnm1_val⟩ := sub_usize_both (Slice.len indices) 1#usize (by change 1 ≤ indices.val.length; omega)
    have hnm1_eq : nm1.val = indices.val.length - 1 := by simp [hnm1_val, h1u]
    have hrec := hrec_ge hn_pos
    have hrec_bound : records.val.length ≤ UScalar.max .Usize := by
      simpa [UScalar.max, Usize.max, UScalarTy.Usize_numBits_eq, Usize.numBits] using records.property
    obtain ⟨prod, hprod_mul, hprod_val⟩ := mul_usize_both nm1 record_stride (by rw [hnm1_eq]; omega)
    have hchk_mul : Usize.checked_mul nm1 record_stride = some prod :=
      checked_mul_usize_eq nm1 record_stride prod hprod_mul.1
    obtain ⟨needed, hneed_add, hneed_val⟩ := add_usize_both prod min_stride (by rw [hprod_val, hnm1_eq]; omega)
    have hand_then : core.option.Option.and_then
        throughput.MerklePaths.new_checked.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize
        (some prod) min_stride = ok (some needed) := by
      simp [core.option.Option.and_then,
            throughput.MerklePaths.new_checked.closure.Insts.CoreOpsFunctionFnOnceTupleUsizeOptionUsize.call_once,
            checked_add_usize_eq prod min_stride needed hneed_add.1]
    have hrec_ge_u : needed.val ≤ records.val.length := by rw [hneed_val, hprod_val, hnm1_eq]; omega
    simp [hnb_eq, hlc_eq, hgt0, hchk_min, Std.lift, core.option.Option.expect, ofOption, hstride_ge_u,
          hnm1_sub.1, hnm1_sub.2, hchk_mul, hand_then, hrec_ge_u, massert]

theorem compressor_compress_merkle_paths_16_exact [host : MerkleHost]
    (leafSpec : LeafOracle) (pathSpec : PathOracle)
    (self : throughput.Compressor)
    (paths : throughput.MerklePaths)
    (out : Slice (Array U8 16#usize)) (turn : platform.Sme2Turn)
    (hturn : host.turn_if self (decide (out.len ≥ SME2_SIZED_BATCH)) = ok turn)
    (hidx : paths.indices.val.length = out.val.length)
    (hnb : paths.node_base_counters.val.length = out.val.length)
    (hlc : ∀ lc, paths.leaf_counters = some lc → lc.val.length = out.val.length)
    (hmin_ok : paths.height.val + 1 ≤ UScalar.max .Usize)
    (hstride_ge : paths.height.val + 1 ≤ paths.record_stride.val)
    (hrec_ge : out.val.length > 0 →
      (out.val.length - 1) * paths.record_stride.val + (paths.height.val + 1) ≤ paths.records.val.length)
    (hstride_bytes_ok : out.val.length ≥ 8 →
      paths.record_stride.val * 16 ≤ UScalar.max .Usize ∧ paths.record_stride.val * 16 ≤ UScalar.max .U64)
    (hgrp16 : out.val.length > 0 →
      MerkleGroupsSpec leafSpec pathSpec 16#usize paths.records paths.record_stride
        (if out.val.length ≥ 8 then UScalar.cast .U64 (Usize.wrapping_mul paths.record_stride 16#usize) else 0#u64)
        paths.height paths.indices paths.leaf_counters paths.node_base_counters paths.level_stride self.domain.key self.domain.flags)
    (hgrp8 : out.val.length > 0 →
      MerkleGroupsSpec leafSpec pathSpec 8#usize paths.records paths.record_stride
        (if out.val.length ≥ 8 then UScalar.cast .U64 (Usize.wrapping_mul paths.record_stride 16#usize) else 0#u64)
        paths.height paths.indices paths.leaf_counters paths.node_base_counters paths.level_stride self.domain.key self.domain.flags)
    (hone : ∀ (a : Array U8 16#usize) (c : U64),
      host.compress_one_at 16#usize (Array.to_slice a) c self.domain.key self.domain.flags turn.platform =
        ok (leafSpec a c self.domain.key self.domain.flags))
    (hpath : ∀ (leaf : Array U8 16#usize) (sibs : Slice (Array U8 16#usize))
      (idx : U32) (bctr : U64),
      host.compress_merkle_path_on leaf sibs idx bctr paths.level_stride self.domain.key self.domain.flags turn.platform =
        ok (pathSpec leaf sibs.val idx bctr paths.level_stride self.domain.key self.domain.flags)) :
    ∃ out',
      throughput.Compressor.compress_merkle_paths_16 self paths out = ok out' ∧
      out'.val.length = out.val.length ∧
      ∀ j, j < out.val.length →
        out'.val[j]? = laneRoot leafSpec pathSpec paths.records paths.record_stride.val paths.height.val
          paths.indices paths.leaf_counters paths.node_base_counters paths.level_stride self.domain.key self.domain.flags j := by
  unfold throughput.Compressor.compress_merkle_paths_16
  simp only [throughput.Compressor.turn_if, hturn, domain.Domain.impl.key, domain.Domain.impl.flags,
             platform.Sme2Turn.impl.platform, bind_ok]
  exact compress_merkle_paths_on_exact leafSpec pathSpec paths.records paths.record_stride paths.height paths.indices
    paths.leaf_counters paths.node_base_counters paths.level_stride self.domain.key self.domain.flags out turn.platform
    hidx hnb hlc hmin_ok hstride_ge hrec_ge hstride_bytes_ok hgrp16 hgrp8 hone hpath

end MerkleVerify
