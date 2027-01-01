import Dispatch
import HashAll

/-! Machine-checked Lean 4 verification of the extracted AArch64 packed-tweak
    dispatch ladder (`ffi_packed::hash_packed_tweak_groups`,
    `ffi_packed::hash_packed_tweak_neon`, `ffi_packed::hash_packed_tweak_after`,
    and `ffi_packed::run_packed_aarch64`).

    Only the four leaf FFI wrappers (`call_sme2_tweak19`, `call_sme2_tweak`,
    `call_neon_tweak`, and `call_neon_tweak_tail`) remain opaque in `TweakGroups`.
    All dispatch branches, arithmetic bounds, overlaps, slice indexing, and
    `run_packed_aarch64` closure wiring are proved inside Lean for every `usize`
    length on both `dev` and `release` profiles. -/
open Aeneas Aeneas.Std Result actual_api Checked OneBlock
namespace Tweak

abbrev Inputs (n : Usize) := S (A U8 n)
abbrev Outputs := S (A U8 16#usize)
abbrev Outputs32 := S (A U8 32#usize)

def Width (n : Usize) : Prop := n = 16#usize ∨ n = 32#usize ∨ n = 64#usize
def OutWidth (w : Usize) : Prop := w = 16#usize ∨ w = 32#usize

/-- Exact `root_flags : u32` bitmask computed by `hash_packed_tweak_groups`:
    `u32::from(flags | CHUNK_START | CHUNK_END | ROOT) | (if OUT == 16 then 256 else 0)`. -/
def rootFlags (f : U8) (w : Usize) : U32 :=
  core.convert.num.FromU32U8.from (OneBlock.root f) |||
    (if w = 16#usize then ffi_packed.PACKED_TRUNC16_BIT else 0#u32)

/-- Lane `i` contains the first `w` bytes of the C2SP root compression at the
    original lane's full 64-bit counter. -/
def LaneGood {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (i : Nat) (y : A U8 w) : Prop :=
  ∃ x t, xs.val[i]? = some x ∧ ts.val[i]? = some t ∧
    y.val.map byte = (root32 (words cv) f.val.toUInt32 (bytes x.val) t.val.toUInt64).take w.val

/-- The first `count` lanes exist and contain the first `w` bytes of the
    C2SP root compression at the original lane's full 64-bit counter. -/
def PrefixOut {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys : S (A U8 w)) (count : Nat) : Prop :=
  ∀ i : Nat, i < count → ∃ x t y,
    xs.val[i]? = some x ∧ ts.val[i]? = some t ∧ ys.val[i]? = some y ∧
    y.val.map byte = (root32 (words cv) f.val.toUInt32 (bytes x.val) t.val.toUInt64).take w.val

/-- The first `count` lanes exist and contain the first 16 bytes of the
    C2SP root compression at the original lane's full 64-bit counter. -/
abbrev Prefix {n : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys : Outputs) (count : Nat) : Prop :=
  PrefixOut xs ts cv f ys count

/-- Exact range-update contract for a packed-tweak leaf FFI call: preserves
    slice length, leaves every lane outside `[lo, hi)` untouched, and writes
    the C2SP truncated root digest into every lane in `[lo, hi)`. -/
def WroteRange {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys zs : S (A U8 w)) (lo hi : Nat) : Prop :=
  zs.val.length = ys.val.length ∧
  (∀ i, i < ys.val.length → (i < lo ∨ hi ≤ i) → zs.val[i]? = ys.val[i]?) ∧
  (∀ i, lo ≤ i → i < hi → ∃ y, zs.val[i]? = some y ∧ LaneGood xs ts cv f i y)

/-- Leaf FFI contract for the four opaque native wrappers beneath
    `hash_packed_tweak_groups`. All Rust dispatch logic above these four calls
    is extracted and proved directly in Lean (`Tweak.groups_spec`). -/
structure Groups (g : TweakGroups) : Prop where
  sme2_19 : ∀ {w : Usize} (xs : Inputs 64#usize) (ts : S U64) (cv : CV) (f : U8)
    (ys : S (A U8 w)) (q : Usize),
    OutWidth w → xs.val.length = ys.val.length → ts.val.length = ys.val.length →
    0 < q.val → 19 * q.val ≤ ys.val.length →
    ∃ b zs, g.sme2_19 xs ts cv (rootFlags f w) ys q = ok (b, zs) ∧
      (b = true → WroteRange xs ts cv f ys zs 0 (19 * q.val)) ∧
      (b = false → zs = ys)
  sme2_16 : ∀ {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys : S (A U8 w)) (start q : Usize),
    Width n → OutWidth w → xs.val.length = ys.val.length → ts.val.length = ys.val.length →
    0 < q.val → start.val + 16 * q.val ≤ ys.val.length →
    ∃ b zs, g.sme2_16 xs ts cv (rootFlags f w) ys start q = ok (b, zs) ∧
      (b = true → WroteRange xs ts cv f ys zs start.val (start.val + 16 * q.val)) ∧
      (b = false → zs = ys)
  neon : ∀ {n w : Usize} (W : Usize) (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys : S (A U8 w)) (start q : Usize),
    Width n → OutWidth w → (W = 4#usize ∨ W = 11#usize) →
    xs.val.length = ys.val.length → ts.val.length = ys.val.length →
    0 < q.val → start.val + W.val * q.val ≤ ys.val.length →
    ∃ zs, g.neon W xs ts cv (rootFlags f w) ys start q = ok zs ∧
      WroteRange xs ts cv f ys zs start.val (start.val + W.val * q.val)
  neon_tail : ∀ {n w : Usize} (W : Usize) (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys : S (A U8 w)),
    Width n → OutWidth w → (W = 4#usize ∨ W = 11#usize) →
    xs.val.length = ys.val.length → ts.val.length = ys.val.length →
    0 < ys.val.length → ys.val.length < W.val →
    ∃ zs, g.neon_tail W xs ts cv (rootFlags f w) ys = ok zs ∧
      WroteRange xs ts cv f ys zs 0 ys.val.length

private theorem root32_low8_rootFlags (k : KeyWords) (f : U8) (w : Usize) (b : ByteArray) (t : UInt64) :
    root32 k (rootFlags f w &&& 255#u32).val.toUInt32 b t = root32 k f.val.toUInt32 b t := by
  unfold root32
  have hlow : (rootFlags f w &&& 255#u32).val.toUInt32 = (OneBlock.root f).val.toUInt32 := by
    have htrunc : ffi_packed.PACKED_TRUNC16_BIT = 256#u32 := by
      unfold ffi_packed.PACKED_TRUNC16_BIT; rfl
    have hr : (OneBlock.root f).val < 256 := (OneBlock.root f).hBounds
    have hfrom : (core.convert.num.FromU32U8.from (OneBlock.root f)).val = (OneBlock.root f).val := by
      change (BitVec.setWidth 32 (OneBlock.root f).bv).toNat = (OneBlock.root f).val
      rw [BitVec.toNat_setWidth]
      exact Nat.mod_eq_of_lt (by omega)
    have hval : (rootFlags f w &&& 255#u32).val = (OneBlock.root f).val := by
      unfold rootFlags
      rw [UScalar.val_and, UScalar.val_or, hfrom]
      by_cases hw : w = 16#usize
      · simp only [hw, ↓reduceIte, htrunc]
        change (((OneBlock.root f).val ||| 256) &&& 255) = (OneBlock.root f).val
        apply Nat.eq_of_testBit_eq; intro i
        rw [Nat.testBit_and, Nat.testBit_or]
        by_cases hi : i < 8
        · have h256 : (256 : Nat).testBit i = false := by
            have : i = 0 ∨ i = 1 ∨ i = 2 ∨ i = 3 ∨ i = 4 ∨ i = 5 ∨ i = 6 ∨ i = 7 := by omega
            rcases this with rfl | rfl | rfl | rfl | rfl | rfl | rfl | rfl <;> rfl
          have h255 : (255 : Nat).testBit i = true := by
            have : i = 0 ∨ i = 1 ∨ i = 2 ∨ i = 3 ∨ i = 4 ∨ i = 5 ∨ i = 6 ∨ i = 7 := by omega
            rcases this with rfl | rfl | rfl | rfl | rfl | rfl | rfl | rfl <;> rfl
          simp [h256, h255]
        · have hpow : 2 ^ 8 ≤ 2 ^ i := Nat.pow_le_pow_right (by omega) (by omega)
          have h255 : (255 : Nat).testBit i = false := Nat.testBit_lt_two_pow (by omega)
          have hrf : (OneBlock.root f).val.testBit i = false := Nat.testBit_lt_two_pow (by omega)
          simp [h255, hrf]
      · simp only [hw, ↓reduceIte]
        change (((OneBlock.root f).val ||| 0) &&& 255) = (OneBlock.root f).val
        apply Nat.eq_of_testBit_eq; intro i
        rw [Nat.testBit_and, Nat.testBit_or]
        by_cases hi : i < 8
        · have h255 : (255 : Nat).testBit i = true := by
            have : i = 0 ∨ i = 1 ∨ i = 2 ∨ i = 3 ∨ i = 4 ∨ i = 5 ∨ i = 6 ∨ i = 7 := by omega
            rcases this with rfl | rfl | rfl | rfl | rfl | rfl | rfl | rfl <;> rfl
          simp [h255]
        · have hpow : 2 ^ 8 ≤ 2 ^ i := Nat.pow_le_pow_right (by omega) (by omega)
          have h255 : (255 : Nat).testBit i = false := Nat.testBit_lt_two_pow (by omega)
          have hrf : (OneBlock.root f).val.testBit i = false := Nat.testBit_lt_two_pow (by omega)
          simp [h255, hrf]
    rw [hval]
  rw [hlow, OneBlock.flags]
  have hidem : (f.val.toUInt32 ||| Blake3.CHUNK_START ||| Blake3.CHUNK_END ||| Blake3.ROOT) |||
      Blake3.CHUNK_START ||| Blake3.CHUNK_END ||| Blake3.ROOT =
      f.val.toUInt32 ||| Blake3.CHUNK_START ||| Blake3.CHUNK_END ||| Blake3.ROOT := by
    apply UInt32.eq_of_toBitVec_eq; ext i
    simp only [UInt32.toBitVec_or, BitVec.getElem_or]
    cases (f.val.toUInt32.toBitVec[i]) <;> cases (Blake3.CHUNK_START.toBitVec[i]) <;>
      cases (Blake3.CHUNK_END.toBitVec[i]) <;> cases (Blake3.ROOT.toBitVec[i]) <;> rfl
  rw [hidem]

private def refLane {n w : Usize} (hw : w.val ≤ 32) (x : A U8 n) (t : U64) (cv : CV) (rf : U32) : A U8 w :=
  let raw := (root32 (words cv) (rf &&& 255#u32).val.toUInt32 (bytes x.val) t.val.toUInt64).take w.val
  .from (raw.map fun b => ⟨b.toBitVec⟩) (by
    have hlen : (root32 (words cv) (rf &&& 255#u32).val.toUInt32 (bytes x.val) t.val.toUInt64).length = 32 := by
      simp [root32, Blake3.bytesLE]
    rw [List.length_map, List.length_take, hlen, Nat.min_eq_left hw])

private def refWriteRange {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (rf : U32)
    (ys : S (A U8 w)) (lo hi : Nat) : Result (S (A U8 w)) :=
  if hw : w.val ≤ 32 then
    let updated := (List.range ys.val.length).map fun i =>
      if lo ≤ i ∧ i < hi then
        match xs.val[i]?, ts.val[i]? with
        | some x, some t => refLane hw x t cv rf
        | _, _ => ys.val[i]?.getD (Std.Array.repeat w 0#u8)
      else
        ys.val[i]?.getD (Std.Array.repeat w 0#u8)
    ok (.from updated (by simp [updated, ys.property]))
  else
    fail .panic

/-- Concrete non-vacuity witness for `Tweak.Groups`: SME2 leaves may decline
    cleanly while the NEON leaves compute the exact C2SP reference digests. -/
theorem realized : ∃ g, Groups g := by
  let g : TweakGroups := {
    sme2_19 := fun _ _ _ _ ys _ => ok (false, ys)
    sme2_16 := fun _ _ _ _ ys _ _ => ok (false, ys)
    neon := fun W xs ts cv rf ys start q => refWriteRange xs ts cv rf ys start.val (start.val + W.val * q.val)
    neon_tail := fun _ xs ts cv rf ys => refWriteRange xs ts cv rf ys 0 ys.val.length }
  have href : ∀ {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
      (ys : S (A U8 w)) (lo hi : Nat),
      OutWidth w → xs.val.length = ys.val.length → ts.val.length = ys.val.length →
      hi ≤ ys.val.length →
      ∃ zs, refWriteRange xs ts cv (rootFlags f w) ys lo hi = ok zs ∧
        WroteRange xs ts cv f ys zs lo hi := by
    intro n w xs ts cv f ys lo hi hout nx nt hhi
    have hw : w.val ≤ 32 := by rcases hout with rfl | rfl <;> decide
    unfold refWriteRange
    simp only [hw, ↓reduceDIte]
    refine ⟨_, rfl, by simp, ?_, ?_⟩
    · intro i hi_lt hout_rng
      have hnot : ¬ (lo ≤ i ∧ i < hi) := by omega
      have hy := List.getElem?_eq_getElem hi_lt
      simp [List.getElem?_map, List.getElem?_range hi_lt, hnot, hy]
    · intro i hlo hlt
      have hi_lt : i < ys.val.length := by omega
      have hx := List.getElem?_eq_getElem (show i < xs.val.length by omega)
      have ht := List.getElem?_eq_getElem (show i < ts.val.length by omega)
      refine ⟨refLane hw xs.val[i] ts.val[i] cv (rootFlags f w), ?_, xs.val[i], ts.val[i], hx, ht, ?_⟩
      · simp [List.getElem?_map, List.getElem?_range hi_lt, hlo, hlt, hx, ht]
      · simp only [refLane, Std.Array.from_val, List.map_map, root32_low8_rootFlags]
        have id_byte : (Walk.byte ∘ fun b : UInt8 => (⟨b.toBitVec⟩ : U8)) = id := by
          funext b; cases b; rfl
        rw [id_byte, List.map_id]
  refine ⟨g, ?_, ?_, ?_, ?_⟩
  · intro w xs ts cv f ys q _ _ _ _ _
    exact ⟨false, ys, rfl, (fun h => by cases h), fun _ => rfl⟩
  · intro n w xs ts cv f ys start q _ _ _ _ _ _
    exact ⟨false, ys, rfl, (fun h => by cases h), fun _ => rfl⟩
  · intro n w W xs ts cv f ys start q _ hout _ nx nt _ hhi
    exact href xs ts cv f ys start.val (start.val + W.val * q.val) hout nx nt hhi
  · intro n w W xs ts cv f ys _ hout _ nx nt _ _
    exact href xs ts cv f ys 0 ys.val.length hout nx nt (le_refl _)

private theorem add_usize (a b : Usize) (bound : a.val + b.val ≤ UScalar.max .Usize) :
    ∃ c : Usize, (a + b = ok c ∧ Usize.wrapping_add a b = c ∧ Std.lift c = ok c) ∧
      c.val = a.val + b.val := by
  obtain ⟨c, h, e⟩ := succeeds (UScalar.add_spec (x := a) (y := b) bound)
  refine ⟨c, ⟨h, ?_, rfl⟩, e⟩
  apply UScalar.eq_of_val_eq
  change (UScalar.wrapping_add a b).val = c.val
  rw [UScalar.wrapping_add_val_eq, ← e, UScalar.size, Nat.mod_eq_of_lt c.hBounds]

private theorem sub_usize (a b : Usize) (bound : b.val ≤ a.val) :
    ∃ c : Usize, (a - b = ok c ∧ Usize.wrapping_sub a b = c ∧ Std.lift c = ok c) ∧
      c.val = a.val - b.val := by
  obtain ⟨c, h, e, _⟩ := succeeds (UScalar.sub_spec (x := a) (y := b) bound)
  exact ⟨c, ⟨h, wrapSub a b c bound e, rfl⟩, e⟩

private theorem mul_usize (a b : Usize) (bound : a.val * b.val ≤ UScalar.max .Usize) :
    ∃ c : Usize, (a * b = ok c ∧ Usize.wrapping_mul a b = c ∧ Std.lift c = ok c) ∧
      c.val = a.val * b.val := by
  obtain ⟨c, h, e⟩ := succeeds (UScalar.mul_spec (x := a) (y := b) bound)
  refine ⟨c, ⟨h, ?_, rfl⟩, e⟩
  apply UScalar.eq_of_val_eq
  change (UScalar.wrapping_mul a b).val = c.val
  rw [UScalar.wrapping_mul_val_eq, ← e, UScalar.size, Nat.mod_eq_of_lt c.hBounds]

private theorem wrote_extend {n w : Usize} {xs : Inputs n} {ts : S U64} {cv : CV} {f : U8}
    {ys zs : S (A U8 w)} {k lo hi : Nat}
    (pref : Dispatch.Prefix (LaneGood xs ts cv f) ys k)
    (wrote : WroteRange xs ts cv f ys zs lo hi)
    (hlo : lo ≤ k) (hk : k ≤ ys.val.length) (_hhi : hi ≤ ys.val.length) :
    Dispatch.Prefix (LaneGood xs ts cv f) zs (max k hi) := by
  intro i hi_lt
  by_cases h1 : lo ≤ i ∧ i < hi
  · exact wrote.2.2 i h1.1 h1.2
  · have hout : i < lo ∨ hi ≤ i := by omega
    have hik : i < k := by omega
    obtain ⟨y, hy, hgood⟩ := pref i hik
    have hsame := wrote.2.1 i (by omega) hout
    exact ⟨y, by rwa [hsame], hgood⟩

private theorem prefixOut_of_dispatch {n w : Usize} {xs : Inputs n} {ts : S U64} {cv : CV} {f : U8}
    {ys : S (A U8 w)} {k : Nat} (h : Dispatch.Prefix (LaneGood xs ts cv f) ys k) :
    PrefixOut xs ts cv f ys k := by
  intro i hi
  obtain ⟨y, hy, x, t, hx, ht, hd⟩ := h i hi
  exact ⟨x, t, y, hx, ht, hy, hd⟩

private theorem dispatch_of_prefixOut {n w : Usize} {xs : Inputs n} {ts : S U64} {cv : CV} {f : U8}
    {ys : S (A U8 w)} {k : Nat} (h : PrefixOut xs ts cv f ys k) :
    Dispatch.Prefix (LaneGood xs ts cv f) ys k := by
  intro i hi
  obtain ⟨x, t, y, hx, ht, hy, hd⟩ := h i hi
  exact ⟨y, hy, x, t, hx, ht, hd⟩

private theorem bind_returns {α β : Type} {x : Result α} {fn : α → Result β} {post : β → Prop}
    (pre : α → Prop) (first : Dispatch.Returns x pre) (rest : ∀ a, pre a → Dispatch.Returns (fn a) post) :
    Dispatch.Returns (Std.bind x fn) post := by
  obtain ⟨a, rfl, ha⟩ := first
  rw [bind_ok]; exact rest a ha

/-- Machine-checked Lean 4 verification of extracted `ffi_packed::hash_packed_tweak_neon`
    across all `usize` lengths (`0 .. usize::MAX`). -/
theorem neon_spec [g : TweakGroups] (leaves : Groups g)
    {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8) (ys : S (A U8 w))
    (hn : Width n) (hw : OutWidth w)
    (nx : xs.val.length = ys.val.length) (nt : ts.val.length = ys.val.length) :
    ∃ k zs, ffi_packed.hash_packed_tweak_neon xs ts cv (rootFlags f w) ys = ok (k, zs) ∧
      k.val ≤ ys.val.length ∧ zs.val.length = ys.val.length ∧ PrefixOut xs ts cv f zs k.val := by
  suffices hret : Dispatch.Returns (ffi_packed.hash_packed_tweak_neon xs ts cv (rootFlags f w) ys)
      (fun r => r.1.val ≤ ys.val.length ∧ r.2.val.length = ys.val.length ∧ PrefixOut xs ts cv f r.2 r.1.val) by
    obtain ⟨⟨k, zs⟩, hrun, h1, h2, h3⟩ := hret
    exact ⟨k, zs, hrun, h1, h2, h3⟩
  have bound : ys.val.length ≤ UScalar.max .Usize := by
    have h := ys.property; rw [Usize.max, Usize.numBits] at h; rw [UScalar.max]; exact h
  unfold ffi_packed.hash_packed_tweak_neon
  obtain ⟨g11, hg11, g11v⟩ := UScalar.div_spec ys.len (y := 11#usize) (by decide)
  change g11.val = ys.val.length / 11 at g11v
  simp only [hg11, bind_ok]
  refine bind_returns (fun r : S (A U8 w) × Usize =>
    r.1.val.length = ys.val.length ∧ r.2.val = g11.val * 11 ∧ r.2.val ≤ ys.val.length ∧
    (r.2.val = 0 ∨ 11 ≤ r.2.val) ∧ Dispatch.Prefix (LaneGood xs ts cv f) r.1 r.2.val) ?_ ?_
  · split
    · rename_i pos
      have hpos : 0 < g11.val := (UScalar.lt_equiv ..).mp pos
      obtain ⟨z1, hcall, hw1⟩ := leaves.neon 11#usize xs ts cv f ys 0#usize g11 hn hw (.inr rfl)
        nx nt hpos (by rw [lit, lit]; omega)
      obtain ⟨d1, hmul, dv⟩ := mul_usize g11 11#usize (by rw [lit]; omega)
      rw [lit] at dv
      have hpref : Dispatch.Prefix (LaneGood xs ts cv f) z1 d1.val := by
        have h := wrote_extend (k := 0) (fun i hi => absurd hi (Nat.not_lt_zero i)) hw1
          (by rw [lit]) (Nat.zero_le _) (by rw [lit, lit]; omega)
        rw [lit, lit, show max 0 (0 + 11 * g11.val) = d1.val by omega] at h; exact h
      refine ⟨(z1, d1), ?_, hw1.1, dv, by dsimp only; omega, Or.inr (by dsimp only; omega), hpref⟩
      simp only [ffi_packed.call_neon_tweak, hcall, bind_ok, hmul]
    · rename_i zero
      have hz : g11.val = 0 := by
        have : ¬ (0 < g11.val) := fun h => zero ((UScalar.lt_equiv ..).mpr h); omega
      exact ⟨(ys, 0#usize), rfl, rfl, by change 0 = g11.val * 11; omega, Nat.zero_le _, Or.inl rfl,
        fun i hi => absurd hi (by change ¬ i < 0; omega)⟩
  rintro ⟨z1, d1⟩ ⟨len1, dv, dlim, dgap, pref1⟩
  dsimp only at len1 dv dlim dgap pref1
  obtain ⟨rem, hsub, remv⟩ := sub_usize ys.len d1 (by change d1.val ≤ ys.val.length; omega)
  change rem.val = ys.val.length - d1.val at remv
  have hrem_lt : rem.val < 11 := by omega
  have h0le : 0#usize <= rem := (UScalar.le_equiv ..).mpr (Nat.zero_le _)
  simp only [uncurry_apply_pair, hsub, bind_ok, h0le, ↓reduceIte]
  split
  · rename_i hle2
    exact ⟨(d1, z1), rfl, dlim, len1, prefixOut_of_dispatch pref1⟩
  · rename_i hgt2
    have hrem_ge3 : 3 ≤ rem.val := by
      have : ¬ (rem.val ≤ 2) := fun h => hgt2 ((UScalar.le_equiv ..).mpr h); omega
    split
    · split
      · rename_i hdpos
        have hdp : 0 < d1.val := (UScalar.lt_equiv ..).mp hdpos
        obtain ⟨st, hst, stv⟩ := sub_usize ys.len 4#usize (by change 4 ≤ ys.val.length; omega)
        change st.val = ys.val.length - 4 at stv
        obtain ⟨z2, hcall, hw2⟩ := leaves.neon 4#usize xs ts cv f z1 st 1#usize hn hw (.inl rfl)
          (by omega) (by omega) (by decide) (by rw [lit, lit]; omega)
        have hpref2 : Dispatch.Prefix (LaneGood xs ts cv f) z2 ys.val.length := by
          have h := wrote_extend pref1 hw2 (by omega) (by omega) (by rw [lit, lit]; omega)
          rw [lit, lit, show max d1.val (st.val + 4 * 1) = ys.val.length by omega] at h; exact h
        refine ⟨(ys.len, z2), ?_, le_refl _, by dsimp only; exact hw2.1.trans len1, prefixOut_of_dispatch hpref2⟩
        simp only [hst, bind_ok, ffi_packed.call_neon_tweak, hcall]
      · rename_i hd0
        have hdz : d1.val = 0 := by
          have : ¬ (0 < d1.val) := fun h => hd0 ((UScalar.lt_equiv ..).mpr h); omega
        obtain ⟨z2, hcall, hw2⟩ := leaves.neon_tail 4#usize xs ts cv f z1 hn hw (.inl rfl)
          (by omega) (by omega) (by omega) (by rw [lit]; omega)
        have hpref2 : Dispatch.Prefix (LaneGood xs ts cv f) z2 ys.val.length := by
          intro i hi; exact hw2.2.2 i (Nat.zero_le _) (by omega)
        refine ⟨(ys.len, z2), ?_, le_refl _, by dsimp only; exact hw2.1.trans len1, prefixOut_of_dispatch hpref2⟩
        simp only [ffi_packed.call_neon_tweak_tail, hcall, bind_ok]
    · obtain ⟨z2, hcall, hw2⟩ := leaves.neon 4#usize xs ts cv f z1 d1 1#usize hn hw (.inl rfl)
        (by omega) (by omega) (by decide) (by rw [lit, lit]; omega)
      obtain ⟨tot1, hadd, tot1v⟩ := add_usize d1 4#usize (by rw [lit]; omega)
      rw [lit] at tot1v
      have hpref2 : Dispatch.Prefix (LaneGood xs ts cv f) z2 tot1.val := by
        have h := wrote_extend pref1 hw2 (le_refl _) (by omega) (by rw [lit, lit]; omega)
        rw [lit, lit, show max d1.val (d1.val + 4 * 1) = tot1.val by omega] at h; exact h
      refine ⟨(tot1, z2), ?_, by dsimp only; omega, by dsimp only; exact hw2.1.trans len1, prefixOut_of_dispatch hpref2⟩
      simp only [ffi_packed.call_neon_tweak, hcall, bind_ok, hadd]
    · obtain ⟨z2, hcall, hw2⟩ := leaves.neon 4#usize xs ts cv f z1 d1 1#usize hn hw (.inl rfl)
        (by omega) (by omega) (by decide) (by rw [lit, lit]; omega)
      obtain ⟨tot1, hadd, tot1v⟩ := add_usize d1 4#usize (by rw [lit]; omega)
      rw [lit] at tot1v
      have hpref2 : Dispatch.Prefix (LaneGood xs ts cv f) z2 tot1.val := by
        have h := wrote_extend pref1 hw2 (le_refl _) (by omega) (by rw [lit, lit]; omega)
        rw [lit, lit, show max d1.val (d1.val + 4 * 1) = tot1.val by omega] at h; exact h
      refine ⟨(tot1, z2), ?_, by dsimp only; omega, by dsimp only; exact hw2.1.trans len1, prefixOut_of_dispatch hpref2⟩
      simp only [ffi_packed.call_neon_tweak, hcall, bind_ok, hadd]
    · split
      · rename_i hdpos
        have hdp : 0 < d1.val := (UScalar.lt_equiv ..).mp hdpos
        obtain ⟨st, hst, stv⟩ := sub_usize ys.len 11#usize (by change 11 ≤ ys.val.length; omega)
        change st.val = ys.val.length - 11 at stv
        obtain ⟨z2, hcall, hw2⟩ := leaves.neon 11#usize xs ts cv f z1 st 1#usize hn hw (.inr rfl)
          (by omega) (by omega) (by decide) (by rw [lit, lit]; omega)
        have hpref2 : Dispatch.Prefix (LaneGood xs ts cv f) z2 ys.val.length := by
          have h := wrote_extend pref1 hw2 (by omega) (by omega) (by rw [lit, lit]; omega)
          rw [lit, lit, show max d1.val (st.val + 11 * 1) = ys.val.length by omega] at h; exact h
        refine ⟨(ys.len, z2), ?_, le_refl _, by dsimp only; exact hw2.1.trans len1, prefixOut_of_dispatch hpref2⟩
        simp only [hst, bind_ok, ffi_packed.call_neon_tweak, hcall]
      · rename_i hd0
        have hdz : d1.val = 0 := by
          have : ¬ (0 < d1.val) := fun h => hd0 ((UScalar.lt_equiv ..).mpr h); omega
        obtain ⟨z2, hcall, hw2⟩ := leaves.neon_tail 11#usize xs ts cv f z1 hn hw (.inr rfl)
          (by omega) (by omega) (by omega) (by rw [lit]; omega)
        have hpref2 : Dispatch.Prefix (LaneGood xs ts cv f) z2 ys.val.length := by
          intro i hi; exact hw2.2.2 i (Nat.zero_le _) (by omega)
        refine ⟨(ys.len, z2), ?_, le_refl _, by dsimp only; exact hw2.1.trans len1, prefixOut_of_dispatch hpref2⟩
        simp only [ffi_packed.call_neon_tweak_tail, hcall, bind_ok]

private theorem laneGood_drop {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (d : Usize) (j : Nat) (y : A U8 w) :
    LaneGood (xs.drop d) (ts.drop d) cv f j y → LaneGood xs ts cv f (d.val + j) y := by
  rintro ⟨x, t, hx, ht, hd⟩
  have hx' : xs.val[d.val + j]? = some x := by
    simpa [Slice.drop, List.getElem?_drop] using hx
  have ht' : ts.val[d.val + j]? = some t := by
    simpa [Slice.drop, List.getElem?_drop] using ht
  exact ⟨x, t, hx', ht', hd⟩

private theorem setSlice_prefix {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys : S (A U8 w)) (d : Usize) (rem : S (A U8 w)) (m : Nat)
    (hd : d.val ≤ ys.val.length) (hrem : rem.val.length = ys.val.length - d.val)
    (hm : m ≤ rem.val.length)
    (hpre : Dispatch.Prefix (LaneGood xs ts cv f) ys d.val)
    (hpost : Dispatch.Prefix (LaneGood (xs.drop d) (ts.drop d) cv f) rem m)
    (hfit : (ys.val.setSlice! d.val rem.val).length ≤ Usize.max) :
    Dispatch.Prefix (LaneGood xs ts cv f) (.from (ys.val.setSlice! d.val rem.val) hfit) (d.val + m) := by
  intro i hi
  have hilt : i < (ys.val.setSlice! d.val rem.val).length := by
    rw [List.length_setSlice!]; omega
  by_cases hlt : i < d.val
  · obtain ⟨y, hy, hgood⟩ := hpre i hlt
    refine ⟨y, ?_, hgood⟩
    rw [Slice.from_val, List.getElem?_eq_getElem hilt]
    have hidx : (ys.val.setSlice! d.val rem.val)[i] = ys.val[i] := by
      simp_lists
    rw [hidx, ← List.getElem?_eq_getElem (by omega)]
    exact hy
  · have hge : d.val ≤ i := by omega
    obtain ⟨y, hy, hgood⟩ := hpost (i - d.val) (by omega)
    refine ⟨y, ?_, by simpa [show d.val + (i - d.val) = i by omega] using laneGood_drop xs ts cv f d (i - d.val) y hgood⟩
    rw [Slice.from_val, List.getElem?_eq_getElem hilt]
    have hidx : (ys.val.setSlice! d.val rem.val)[i] = rem.val[i - d.val] := by
      simp_lists
    rw [hidx, ← List.getElem?_eq_getElem (by omega)]
    exact hy

/-- Machine-checked Lean 4 verification of extracted `ffi_packed::hash_packed_tweak_after`
    by instantiating `Dispatch.Laws` on the three extracted closures and applying
    `Dispatch.coverage` (`Dispatch.lean`). -/
theorem after_spec [g : TweakGroups] (leaves : Groups g)
    {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8) (ys : S (A U8 w))
    (done : Usize) (plat : platform.Platform)
    (hn : Width n) (hw : OutWidth w)
    (nx : xs.val.length = ys.val.length) (nt : ts.val.length = ys.val.length)
    (hdone : done.val ≤ ys.val.length)
    (hpre : Dispatch.Prefix (LaneGood xs ts cv f) ys done.val) :
    ∃ k zs, ffi_packed.hash_packed_tweak_after xs ts cv (rootFlags f w) ys done plat = ok (k, zs) ∧
      k.val ≤ ys.val.length ∧ zs.val.length = ys.val.length ∧ PrefixOut xs ts cv f zs k.val := by
  have bound : ys.val.length ≤ UScalar.max .Usize := by
    have h := ys.property; rw [Usize.max, Usize.numBits] at h; rw [UScalar.max]; exact h
  unfold ffi_packed.hash_packed_tweak_after
  have hinx : core.slice.index.Slice.index
      (core.slice.index.SliceIndexRangeFromUsizeSlice (Std.Array U8 n)) xs { start := done } =
      ok (xs.drop done) := by
    change core.slice.index.SliceIndexRangeFromUsizeSlice.index { start := done } xs = ok (xs.drop done)
    unfold core.slice.index.SliceIndexRangeFromUsizeSlice.index
    have hle : done.val ≤ xs.length := by simp [Slice.length]; omega
    simp [hle]
  have hint : core.slice.index.Slice.index
      (core.slice.index.SliceIndexRangeFromUsizeSlice U64) ts { start := done } =
      ok (ts.drop done) := by
    change core.slice.index.SliceIndexRangeFromUsizeSlice.index { start := done } ts = ok (ts.drop done)
    unfold core.slice.index.SliceIndexRangeFromUsizeSlice.index
    have hle : done.val ≤ ts.length := by simp [Slice.length]; omega
    simp [hle]
  have hiny : core.slice.index.Slice.index_mut
      (core.slice.index.SliceIndexRangeFromUsizeSlice (Std.Array U8 w)) ys { start := done } =
      ok (ys.drop done, fun s2 => .from (ys.val.setSlice! done.val s2.val) (by simp [ys.property])) := by
    change core.slice.index.SliceIndexRangeFromUsizeSlice.index_mut { start := done } ys = _
    unfold core.slice.index.SliceIndexRangeFromUsizeSlice.index_mut
    have hle : done ≤ ys.length := by
      change done.val ≤ ys.val.length; exact hdone
    simp [hle]
  rw [hinx, bind_ok, hint, bind_ok, hiny, bind_ok, uncurry_apply_pair]
  let rem_in := xs.drop done
  let rem_ctrs := ts.drop done
  let rem_out := ys.drop done
  have hlen_in : rem_in.val.length = rem_out.val.length := by
    simp [rem_in, rem_out, Slice.drop, nx]
  have hlen_ctrs : rem_ctrs.val.length = rem_out.val.length := by
    simp [rem_ctrs, rem_out, Slice.drop, nt]
  have hlen_out : rem_out.val.length = ys.val.length - done.val := by
    simp [rem_out, Slice.drop]
  -- Pick `sme2_overlap_min` (any `Usize` works with `Dispatch.coverage`!)
  have hoverlap : ∃ ov : Usize,
      (if w = 16#usize then ok ffi_packed.NEON_TWEAK_PAD_MIN
       else if n != 64#usize then
         if rem_out.len >= 44#usize then ok ffi_packed.NEON_TWEAK_PAD_MIN
         else ok ffi_packed.SME2_SEQ_OVERLAP_MIN
       else ok ffi_packed.SME2_SEQ_OVERLAP_MIN) = ok ov := by
    split
    · exact ⟨_, rfl⟩
    · split
      · split <;> exact ⟨_, rfl⟩
      · exact ⟨_, rfl⟩
  obtain ⟨ov, hov⟩ := hoverlap
  rw [hov, bind_ok]
  have hpadPos : 0 < ffi_packed.NEON_TWEAK_PAD_MIN.val := by
    rw [ffi_packed.NEON_TWEAK_PAD_MIN]; decide
  let clo0 : ffi_packed.hash_packed_tweak_after.closure n w := (rem_in, rem_ctrs, cv, rootFlags f w)
  let clo1 : ffi_packed.hash_packed_tweak_after.closure_1 n w := (rem_in, rem_ctrs, cv, rootFlags f w)
  let clo2 : ffi_packed.hash_packed_tweak_after.closure_2 n w := (rem_in, rem_ctrs, cv, rootFlags f w)
  have hlaws : Dispatch.Laws (LaneGood rem_in rem_ctrs cv f) rem_out.val.length
      ffi_packed.NEON_TWEAK_PAD_MIN plat
      (ffi_packed.hash_packed_tweak_after.closure.Insts.CoreOpsFunctionFnMutTupleMut8SliceArrayU8OUTUsizeUsizeBool n w)
      (ffi_packed.hash_packed_tweak_after.closure_1.Insts.CoreOpsFunctionFnMutTupleMut8SliceArrayU8OUTUsizeUsizeTuple n w)
      (ffi_packed.hash_packed_tweak_after.closure_2.Insts.CoreOpsFunctionFnMutTupleMut8SliceArrayU8OUTTuple n w)
      clo2 (fun s => s = clo0) (fun s => s = clo1) := by
    constructor
    · intro _ state row start q k hs hlen hq hfit hsk hk hpref
      subst hs
      obtain ⟨b, z, hcall, hok, hno⟩ := leaves.sme2_16 rem_in rem_ctrs cv f row start q
        hn hw (by omega) (by omega) hq (by omega)
      refine ⟨(b, clo0, z), ?_, rfl, ?_, ?_, ?_⟩
      · change Std.bind (TweakGroups.sme2_16 rem_in rem_ctrs cv (rootFlags f w) row start q)
            (fun r => ok (r.1, clo0, r.2)) = ok (b, clo0, z)
        rw [hcall, bind_ok]
      · cases b
        · simp [hno rfl, hlen]
        · exact (hok rfl).1.trans hlen
      · cases b
        · simpa [hno rfl] using hpref
        · have hw1 := hok rfl
          have hext := wrote_extend hpref hw1 hsk (by omega) (by omega)
          intro i hi; exact hext i (by omega)
      · intro hb
        have hw1 := hok hb
        have hext := wrote_extend hpref hw1 hsk (by omega) (by omega)
        intro i hi; exact hext i (by omega)
    · intro state row start q hs hlen hq hfit hpref
      subst hs
      obtain ⟨z, hcall, hw1⟩ := leaves.neon 11#usize rem_in rem_ctrs cv f row start q
        hn hw (.inr rfl) (by omega) (by omega) hq (by rw [lit]; omega)
      refine ⟨((), clo1, z), ?_, rfl, hw1.1.trans hlen, ?_⟩
      · change Std.bind (Std.bind (TweakGroups.neon 11#usize rem_in rem_ctrs cv (rootFlags f w) row start q)
            (fun outputs1 => ok (clo1, outputs1))) (fun r => ok ((), r.1, r.2)) = ok ((), clo1, z)
        rw [hcall, bind_ok, bind_ok]
      · have hext := wrote_extend hpref hw1 (le_refl _) (by omega) (by rw [lit]; omega)
        rw [lit] at hext
        intro i hi; exact hext i (by omega)
    · intro row hlen hge hlt
      obtain ⟨z, hcall, hw1⟩ := leaves.neon_tail 11#usize rem_in rem_ctrs cv f row
        hn hw (.inr rfl) (by omega) (by omega) (by omega) (by rw [lit]; omega)
      refine ⟨((), clo2, z), ?_, hw1.1.trans hlen, ?_⟩
      · change Std.bind (Std.bind (TweakGroups.neon_tail 11#usize rem_in rem_ctrs cv (rootFlags f w) row)
            (fun tupled_args1 => ok (clo2, tupled_args1))) (fun r => ok ((), r.1, r.2)) = ok ((), clo2, z)
        rw [hcall, bind_ok, bind_ok]
      · intro i hi; exact hw1.2.2 i (Nat.zero_le _) (by omega)
  obtain ⟨⟨m, rem1⟩, hrun, hrem1_len, hm_le, _, hrem1_pref⟩ :=
    Dispatch.coverage (LaneGood rem_in rem_ctrs cv f) rem_out plat ffi_packed.NEON_TWEAK_PAD_MIN ov
      hpadPos _ _ _ clo0 clo1 clo2 (fun s => s = clo0) (fun s => s = clo1) rfl rfl hlaws
  dsimp only at hrem1_len hm_le hrem1_pref
  obtain ⟨tot, hadd, totv⟩ := add_usize done m (by omega)
  refine ⟨tot, .from (ys.val.setSlice! done.val rem1.val) (by simp [ys.property]), ?_, by omega,
    by simp [List.length_setSlice!], ?_⟩
  · have hrun' : ffi_packed.run_packed_aarch64
        (ffi_packed.hash_packed_tweak_after.closure.Insts.CoreOpsFunctionFnMutTupleMut8SliceArrayU8OUTUsizeUsizeBool n w)
        (ffi_packed.hash_packed_tweak_after.closure_1.Insts.CoreOpsFunctionFnMutTupleMut8SliceArrayU8OUTUsizeUsizeTuple n w)
        (ffi_packed.hash_packed_tweak_after.closure_2.Insts.CoreOpsFunctionFnMutTupleMut8SliceArrayU8OUTTuple n w)
        rem_out plat ffi_packed.NEON_TWEAK_PAD_MIN ov clo0 clo1 clo2 = ok (m, rem1) := hrun
    rw [hrun', bind_ok, uncurry_apply_pair]
    simp only [hadd, bind_ok]
  · rw [totv]
    exact prefixOut_of_dispatch (setSlice_prefix xs ts cv f ys done rem1 m.val hdone (by omega)
      (by omega) hpre hrem1_pref _)

private theorem allowed_width {n : Usize} (hw : Width n) :
    ((n = 16#usize) || ((n = 32#usize) || (n = 64#usize))) = true := by
  rcases hw with rfl | rfl | rfl <;> decide

private theorem allowed_out {w : Usize} (hw : OutWidth w) :
    ((w = 16#usize) || (w = 32#usize)) = true := by
  rcases hw with rfl | rfl <;> decide

/-- Machine-checked Lean 4 verification of extracted `ffi_packed::hash_packed_tweak_groups`
    across ALL `usize` lengths (`0 .. usize::MAX`), both `Platform::NEON` and
    `Platform::SME2`, all `N ∈ {16, 32, 64}`, and all `OUT ∈ {16, 32}`,
    discharging all Rust dispatch logic directly inside Lean's kernel. -/
theorem groups_spec [g : TweakGroups] (leaves : Groups g)
    {n w : Usize} (xs : Inputs n) (ts : S U64) (cv : CV) (f : U8)
    (ys : S (A U8 w)) (plat : platform.Platform)
    (hn : Width n) (hw : OutWidth w)
    (nx : xs.val.length = ys.val.length) (nt : ts.val.length = ys.val.length) :
    ∃ k zs, ffi_packed.hash_packed_tweak_groups xs ts cv f ys plat = ok (k, zs) ∧
      k.val ≤ ys.val.length ∧ zs.val.length = ys.val.length ∧ PrefixOut xs ts cv f zs k.val := by
  have bound : ys.val.length ≤ UScalar.max .Usize := by
    have h := ys.property; rw [Usize.max, Usize.numBits] at h; rw [UScalar.max]; exact h
  have hxs_len : xs.len = ys.len := UScalar.eq_of_val_eq nx
  have hts_len : ts.len = ys.len := UScalar.eq_of_val_eq nt
  have hcs : CHUNK_START = ok 1#u8 := by rw [CHUNK_START]; rfl
  have hce : CHUNK_END = ok 2#u8 := by rw [CHUNK_END]; rfl
  have hrt : ROOT = ok 8#u8 := by rw [ROOT]; rfl
  unfold ffi_packed.hash_packed_tweak_groups
  simp only [allowed_width hn, allowed_out hw, massert, ↓reduceIte, hxs_len, hts_len, bind_ok]
  have hout_eq : (if w = 16#usize then ok ffi_packed.PACKED_TRUNC16_BIT else ok 0#u32) =
      ok (if w = 16#usize then ffi_packed.PACKED_TRUNC16_BIT else 0#u32) := by
    by_cases h16 : w = 16#usize <;> simp [h16]
  have hrf_eq : core.convert.num.FromU32U8.from (((f ||| 1#u8) ||| 2#u8) ||| 8#u8) |||
      (if w = 16#usize then ffi_packed.PACKED_TRUNC16_BIT else 0#u32) = rootFlags f w := rfl
  simp only [hout_eq, hcs, hce, hrt, Std.lift, bind_ok, hrf_eq]
  cases plat
  · simp only [bind_ok, Bool.false_eq_true, ↓reduceIte]
    exact neon_spec leaves xs ts cv f ys hn hw nx nt
  · simp only [bind_ok, ↓reduceIte]
    split
    · exact neon_spec leaves xs ts cv f ys hn hw nx nt
    · rename_i hge16
      have hlen16 : 16 ≤ ys.val.length := by
        have : ¬ (ys.val.length < 16) := fun h => hge16 ((UScalar.lt_equiv ..).mpr h); omega
      split
      · rename_i hn64
        subst hn64
        obtain ⟨g19, hg19, g19v⟩ := UScalar.div_spec ys.len (y := 19#usize) (by decide)
        change g19.val = ys.val.length / 19 at g19v
        simp only [hg19, bind_ok]
        split
        · rename_i hge4
          have hg19_ge4 : 4 ≤ g19.val := (UScalar.le_equiv ..).mp hge4
          obtain ⟨b1, z1, hcall19, hok19, hno19⟩ := leaves.sme2_19 xs ts cv f ys g19 hw nx nt
            (by omega) (by omega)
          simp only [ffi_packed.call_sme2_tweak19, hcall19, uncurry_apply_pair, bind_ok]
          cases b1
          · simp only [Bool.false_eq_true, ↓reduceIte]
            rw [hno19 rfl]
            exact after_spec leaves xs ts cv f ys 0#usize .SME2 hn hw nx nt (Nat.zero_le _)
              (fun i hi => absurd hi (by change ¬ i < 0; omega))
          · have hw19 := hok19 rfl
            have hz1_len : z1.val.length = ys.val.length := hw19.1
            obtain ⟨d1, hmul, dv⟩ := mul_usize g19 19#usize (by rw [lit]; omega)
            rw [lit] at dv
            have hd1_le : d1.val ≤ z1.val.length := by omega
            obtain ⟨rem, hsub, remv⟩ := sub_usize z1.len d1 (by change d1.val ≤ z1.val.length; omega)
            change rem.val = z1.val.length - d1.val at remv
            have hpref1 : Dispatch.Prefix (LaneGood xs ts cv f) z1 d1.val := by
              intro i hi; exact hw19.2.2 i (Nat.zero_le _) (by omega)
            -- Evaluate `Range.contains (3..16) rem`
            have hpad3 : ffi_packed.NEON_TWEAK_PAD_MIN.val = 3 := by
              rw [ffi_packed.NEON_TWEAK_PAD_MIN]; rfl
            have hcontains : core.ops.range.Range.contains core.cmp.PartialOrdUsize
                core.cmp.PartialOrdUsize core.cmp.PartialOrdUsize
                { start := ffi_packed.NEON_TWEAK_PAD_MIN, «end» := 16#usize } rem =
                ok (decide (3 ≤ rem.val ∧ rem.val < 16)) := by
              by_cases h1 : 3 ≤ rem.val <;>
                simp [core.ops.range.Range.contains, liftFun2, core.cmp.impls.PartialOrdUsize.le,
                  core.cmp.impls.PartialOrdUsize.lt, ffi_packed.NEON_TWEAK_PAD_MIN, h1]
            simp only [↓reduceIte, hmul, hsub, hcontains, bind_ok]
            by_cases hin : 3 ≤ rem.val ∧ rem.val < 16
            · rw [decide_eq_true hin]
              simp only [↓reduceIte]
              obtain ⟨st, hst, stv⟩ := sub_usize z1.len 16#usize (by change 16 ≤ z1.val.length; omega)
              change st.val = z1.val.length - 16 at stv
              obtain ⟨b3, z2, hcall16, hok16, hno16⟩ := leaves.sme2_16 xs ts cv f z1 st 1#usize
                hn hw (by omega) (by omega) (by decide) (by rw [lit]; omega)
              simp only [hst, bind_ok, ffi_packed.call_sme2_tweak, hcall16, uncurry_apply_pair]
              cases b3
              · simp only [Bool.false_eq_true, ↓reduceIte]
                rw [hno16 rfl]
                have hnotlt : ¬ (rem < ffi_packed.NEON_TWEAK_PAD_MIN) := fun h => by
                  have := (UScalar.lt_equiv ..).mp h; omega
                simp only [hnotlt, ↓reduceIte]
                obtain ⟨k, zs, hrun, hk, hlen, hpref⟩ := after_spec leaves xs ts cv f z1 d1 .SME2
                  hn hw (by omega) (by omega) (by omega) hpref1
                exact ⟨k, zs, hrun, by omega, by omega, hpref⟩
              · simp only [↓reduceIte]
                have hw16 := hok16 rfl
                have hz2_len : z2.val.length = z1.val.length := hw16.1
                have hpref2 : Dispatch.Prefix (LaneGood xs ts cv f) z2 ys.val.length := by
                  have h := wrote_extend hpref1 hw16 (by omega) (by omega) (by rw [lit]; omega)
                  rw [lit, show max d1.val (st.val + 16 * 1) = ys.val.length by omega] at h; exact h
                exact ⟨z2.len, z2, rfl, by change z2.val.length ≤ ys.val.length; omega,
                  by omega, prefixOut_of_dispatch (by change Dispatch.Prefix _ z2 z2.val.length; rwa [hz2_len, hz1_len])⟩
            · rw [decide_eq_false hin]
              simp only [Bool.false_eq_true, ↓reduceIte]
              split
              · exact ⟨d1, z1, rfl, by omega, hw19.1, prefixOut_of_dispatch hpref1⟩
              · obtain ⟨k, zs, hrun, hk, hlen, hpref⟩ := after_spec leaves xs ts cv f z1 d1 .SME2
                  hn hw (by omega) (by omega) (by omega) hpref1
                exact ⟨k, zs, hrun, by omega, by omega, hpref⟩
        · exact after_spec leaves xs ts cv f ys 0#usize .SME2 hn hw nx nt (Nat.zero_le _)
            (fun i hi => absurd hi (by rw [lit]; omega))
      · exact after_spec leaves xs ts cv f ys 0#usize .SME2 hn hw nx nt (Nat.zero_le _)
          (fun i hi => absurd hi (by rw [lit]; omega))

end Tweak
