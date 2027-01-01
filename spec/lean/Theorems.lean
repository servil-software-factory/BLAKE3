import Blake3ServilCore

/-!
# Theorems for `Blake3ServilCore`

Machine-checked Lean 4.36.0 theorems establishing:
1. Mode/context-key domain flags (`Domain.fromMode` on `.plain`, `.keyed`, `.deriveKey`).
2. Observational transparency of `.onThisCore` across `Compressor`, `TreeHasher`, and `Hasher`.
3. Output sizes and 16-byte truncation identity (`compressAtTrunc16 = (compressAt ...).extract 0 16`).
4. **Single-block counter-tweak XOF equivalence (`compressAt_eq_xof_for_counter_lt_2_58`)**:
   for `input.size ≤ 64` and `counter < 2^58`, `compressAt` equals the 32 bytes of C2SP
   `Blake3.blake3` XOF output at byte offset `64 * counter`.
5. Chain composition (`0` steps and `a + b` steps), Merkle path folding, and `hashSlices`
   concatenation laws.
6. Streaming chunk-partition invariance (`Hasher.updateList` + `finalize` ≡ `TreeHasher.hash`).
7. `OutputReader` seek/fill consistency and constructive satisfiability of `CoreApiContract`.

Strictly `[propext, Classical.choice, Quot.sound]` — zero `sorry`, zero `nativeDecide`.
-/

namespace Blake3ServilCore

/-! ## Helper Lemmas on `ByteArray` and `Blake3.bytesLE` -/

theorem bytesLE_size (ws : List Blake3.Word) : (Blake3.bytesLE ws).size = 4 * ws.length := by
  unfold Blake3.bytesLE
  simp only [ByteArray.size, List.size_toArray, List.length_flatMap]
  induction ws with
  | nil => rfl
  | cons _ t ih =>
    rw [List.map_cons, List.sum_cons, ih, List.length_cons]
    change 4 + 4 * t.length = 4 * (t.length + 1); omega

theorem byteArray_extract_size (b : ByteArray) (lo hi : Nat) :
    (b.extract lo hi).size = min hi b.size - lo := by
  simp only [ByteArray.size, ByteArray.data_extract, Array.size_extract]

theorem byteArray_extract_extract (b : ByteArray) (n m : Nat) (h : m ≤ n) :
    (b.extract 0 n).extract 0 m = b.extract 0 m := by
  apply ByteArray.ext
  rw [ByteArray.data_extract, ByteArray.data_extract, ByteArray.data_extract]
  apply Array.ext'
  simp only [Array.toList_extract, List.extract_eq_take_drop, List.drop_zero,
             Nat.sub_zero, List.take_take, Nat.min_eq_left h]

/-! ## 1. Mode & Context-Key Domain Flags -/

theorem domain_fromMode_plain :
    Domain.fromMode .plain = { key := Blake3.IV, flags := 0 } := rfl

theorem domain_fromMode_keyed (k : ByteArray) :
    Domain.fromMode (.keyed k) = { key := Blake3.wordsLE k 0 8, flags := Blake3.KEYED_HASH } := rfl

theorem domain_fromMode_deriveKey (ck : ByteArray) :
    Domain.fromMode (.deriveKey ck) = { key := Blake3.wordsLE ck 0 8, flags := Blake3.DERIVE_KEY_MATERIAL } := rfl

/-- End-to-end key-derivation composition: `ContextKey::new(context)` followed by
    `TreeHasher::new(Mode::DeriveKey(&ck)).hash(material)` equals C2SP BLAKE3
    key derivation (`Blake3.derive_key context material OUT_LEN`). -/
theorem treeHasher_deriveKey_eq_c2sp (context material : ByteArray) :
    (TreeHasher.new (.deriveKey (contextKey context))).hash material =
      Blake3.derive_key context material OUT_LEN := rfl

/-! ## 2. Observational Transparency of `onThisCore` -/

theorem compressor_onThisCore_compressAt (c : Compressor) (inp : ByteArray) (ctr : UInt64) :
    c.withOnThisCore.compressAt inp ctr = c.compressAt inp ctr := rfl

theorem compressor_onThisCore_compressAtTrunc16 (c : Compressor) (inp : ByteArray) (ctr : UInt64) :
    c.withOnThisCore.compressAtTrunc16 inp ctr = c.compressAtTrunc16 inp ctr := rfl

theorem compressor_onThisCore_compressManyAt (c : Compressor) (inps : List ByteArray) (ctrs : List UInt64) :
    c.withOnThisCore.compressManyAt inps ctrs = c.compressManyAt inps ctrs := rfl

theorem compressor_onThisCore_compressChain16 (c : Compressor) (node : ByteArray) (base : UInt64) (steps : Nat) :
    c.withOnThisCore.compressChain16 node base steps = c.compressChain16 node base steps := by
  induction steps generalizing node base with
  | zero => rfl
  | succ s ih =>
    unfold Compressor.compressChain16
    rw [compressor_onThisCore_compressAtTrunc16]
    exact ih _ _

theorem compressor_onThisCore_compressChains16 (c : Compressor) (init : List ByteArray) (ctrs : List UInt64) (steps : Nat) :
    c.withOnThisCore.compressChains16Trunc16 init ctrs steps = c.compressChains16Trunc16 init ctrs steps := by
  unfold Compressor.compressChains16Trunc16
  apply List.map_congr_left
  intro p _
  exact compressor_onThisCore_compressChain16 c p.1 p.2 steps

theorem compressor_onThisCore_compressMerklePath (c : Compressor) (leaf : ByteArray) (auth : List ByteArray)
    (idx : UInt32) (base stride : UInt64) :
    c.withOnThisCore.compressMerklePathTrunc16 leaf auth idx base stride =
    c.compressMerklePathTrunc16 leaf auth idx base stride := by
  have hgo : ∀ (node : ByteArray) (i : UInt32) (h : Nat) (xs : List ByteArray),
      Compressor.compressMerklePathTrunc16.go c.withOnThisCore base stride node i h xs =
      Compressor.compressMerklePathTrunc16.go c base stride node i h xs := by
    intro node i h xs
    induction xs generalizing node i h with
    | nil => rfl
    | cons sib rest ih =>
      unfold Compressor.compressMerklePathTrunc16.go
      have hstep : c.withOnThisCore.merkleStepTrunc16 node sib i h base stride =
          c.merkleStepTrunc16 node sib i h base stride := rfl
      rw [hstep]
      exact ih _ _ _
  exact hgo leaf idx 0 auth

theorem treeHasher_onThisCore_hash (t : TreeHasher) (inp : ByteArray) :
    t.withOnThisCore.hash inp = t.hash inp := rfl

theorem treeHasher_onThisCore_hashSlices (t : TreeHasher) (slices : List ByteArray) :
    t.withOnThisCore.hashSlices slices = t.hashSlices slices := rfl

theorem treeHasher_onThisCore_hashMany (t : TreeHasher) (msgs : List ByteArray) :
    t.withOnThisCore.hashMany msgs = t.hashMany msgs := rfl

theorem hasher_onThisCore_finalize (h : Hasher) (pieces : List ByteArray) :
    (h.withOnThisCore.updateList pieces).finalize = (h.updateList pieces).finalize := by
  induction pieces generalizing h with
  | nil => rfl
  | cons p ps ih => exact ih (h.update p)

/-! ## 3. Output Sizes and Truncation Identity -/

theorem compressBlockRoot_size (d : Domain) (inp : ByteArray) (ctr : UInt64) (outLen : Nat) (h : outLen ≤ 64) :
    (compressBlockRoot d inp ctr outLen).size = outLen := by
  unfold compressBlockRoot
  rw [byteArray_extract_size, bytesLE_size, Vector.length_toList]
  omega

theorem compressAt_size (c : Compressor) (inp : ByteArray) (ctr : UInt64) :
    (c.compressAt inp ctr).size = OUT_LEN :=
  compressBlockRoot_size c.domain inp ctr OUT_LEN (by decide)

theorem compressAtTrunc16_size (c : Compressor) (inp : ByteArray) (ctr : UInt64) :
    (c.compressAtTrunc16 inp ctr).size = 16 :=
  compressBlockRoot_size c.domain inp ctr 16 (by decide)

theorem compressAtTrunc16_eq_extract16 (c : Compressor) (inp : ByteArray) (ctr : UInt64) :
    c.compressAtTrunc16 inp ctr = (c.compressAt inp ctr).extract 0 16 := by
  unfold Compressor.compressAtTrunc16 Compressor.compressAt compressBlockRoot
  exact (byteArray_extract_extract _ OUT_LEN 16 (by decide)).symm

/-! ## 4. Single-Block Counter-Tweak XOF Equivalence (`t < 2^58`) -/

private theorem byteArray_extract_full (b : ByteArray) (n : Nat) (h : b.size ≤ n) :
    b.extract 0 n = b := by
  apply ByteArray.ext
  rw [ByteArray.data_extract]
  apply Array.ext'
  simp only [Array.toList_extract, List.extract_eq_take_drop, List.drop_zero, Nat.sub_zero]
  exact List.take_of_length_le (by rw [Array.length_toList]; exact h)

private theorem blake3_single_block_root (d : Domain) (inp : ByteArray) (hin : inp.size ≤ BLOCK_LEN) :
    Blake3.tree d.key d.flags
      ((Array.range (max 1 ((inp.size + 1023) / 1024))).map fun i =>
        Blake3.chunkNode d.key d.flags (inp.extract (1024 * i) (1024 * (i + 1))) i) =
    { h := d.key, m := Blake3.wordsLE inp 0 16, t := 0,
      len := inp.size.toUInt32,
      flags := d.flags ||| Blake3.CHUNK_START ||| Blake3.CHUNK_END } := by
  have hcnt : max 1 ((inp.size + 1023) / 1024) = 1 := by unfold BLOCK_LEN at hin; omega
  have hblk : Blake3.blockCount inp.size = 1 := by
    unfold Blake3.blockCount BLOCK_LEN at *; omega
  have hext : inp.extract 0 1024 = inp := byteArray_extract_full inp 1024 (by unfold BLOCK_LEN at hin; omega)
  have hrange1 : Array.range 1 = #[0] := by decide
  rw [hcnt, hrange1]
  simp only [Array.map_singleton, Nat.mul_zero, Nat.zero_add, Nat.mul_one, hext]
  unfold Blake3.tree Blake3.tree.go
  simp only [Array.size_singleton, Nat.le_refl, ↓reduceDIte]
  change Blake3.chunkNode d.key d.flags inp 0 = _
  unfold Blake3.chunkNode
  simp only [hblk, Nat.sub_self, Nat.zero_add, Nat.mul_zero, Nat.sub_zero, ↓reduceIte]
  have hfor : ∀ (f : Nat → Vector Blake3.Word 8 → Id (ForInStep (Vector Blake3.Word 8))),
      (forIn [:0] d.key f).run = d.key := fun f => by
    simp [Std.Legacy.Range.forIn_eq_forIn_range']
  simp only [Id.run, pure, bind]
  exact congrArg (fun h => { h, m := Blake3.wordsLE inp 0 16, t := 0, len := inp.size.toUInt32,
                              flags := d.flags ||| Blake3.CHUNK_START ||| Blake3.CHUNK_END : Blake3.Node }) (hfor _)

private theorem sum_replicate_nat (k c : Nat) : (List.replicate k c).sum = k * c := by
  induction k with
  | zero => simp
  | succ k ih => simp [List.replicate_succ, ih, Nat.succ_mul, Nat.add_comm]

private theorem list_slice_append {α : Type} (a b : List α) (m n : Nat) (ha : a.length = m) :
    List.take n b = List.take n (List.drop m (List.take (m + n) (a ++ b))) := by
  have h1 : List.take (m + n) a = a := List.take_of_length_le (by omega)
  have h2 : List.drop m a = [] := List.drop_of_length_le (by omega)
  rw [List.take_append, h1, ha, Nat.add_sub_cancel_left,
      List.drop_append, h2, ha, Nat.sub_self, List.nil_append,
      List.drop_zero, List.take_take, Nat.min_self]

private theorem output_extract_block (f : Nat → List Blake3.Word) (hlen_f : ∀ i, (f i).length = 16) (k : Nat) :
    (Blake3.bytesLE (f k)).extract 0 32 =
    ((Blake3.bytesLE (((List.range (k + 1)).map f).flatten)).extract 0 (64 * k + 32)).extract (64 * k) (64 * k + 32) := by
  have hrange : List.range (k + 1) = List.range k ++ [k] := List.range_succ
  rw [hrange, List.map_append, List.map_singleton, List.flatten_append, List.flatten_singleton]
  have hpref_len : ((List.range k).map f).flatten.length = 16 * k := by
    rw [List.length_flatten, List.map_map]
    have hconst : ((List.range k).map (List.length ∘ f)) = List.replicate k 16 := by
      apply List.ext_getElem
      · simp
      · intro i hi1 hi2; simp [hlen_f]
    rw [hconst, sum_replicate_nat]; omega
  have hpref_bytes : (Blake3.bytesLE ((List.range k).map f).flatten).data.toList.length = 64 * k := by
    have := bytesLE_size ((List.range k).map f).flatten
    rw [ByteArray.size, ← Array.length_toList] at this
    omega
  have happ : (Blake3.bytesLE (((List.range k).map f).flatten ++ f k)).data.toList =
      (Blake3.bytesLE ((List.range k).map f).flatten).data.toList ++ (Blake3.bytesLE (f k)).data.toList := by
    simp only [Blake3.bytesLE, List.flatMap_append, List.toList_toArray]
  apply ByteArray.ext
  rw [ByteArray.data_extract, ByteArray.data_extract, ByteArray.data_extract]
  apply Array.ext'
  simp only [Array.toList_extract, List.extract_eq_take_drop, List.drop_zero, Nat.sub_zero, happ]
  rw [show 64 * k + 32 - 64 * k = 32 from by omega]
  exact list_slice_append _ _ (64 * k) 32 hpref_bytes

/-- Core single-block counter-tweak theorem (`docs/core-api.md` / `Compressor::compress_at`):
    For any single-block message (`inp.size ≤ 64`) and any 64-bit counter `ctr < 2^58`,
    `compress_at(inp, ctr)` is bit-for-bit identical to seeking C2SP `Blake3.blake3`
    XOF output to byte offset `64 * ctr` and reading 32 bytes. -/
theorem compressAt_eq_xof_for_counter_lt_2_58 (c : Compressor) (inp : ByteArray) (ctr : UInt64)
    (hin : inp.size ≤ BLOCK_LEN) (_hctr : ctr.toNat < XOF_COUNTER_LIMIT) :
    c.compressAt inp ctr =
      (Blake3.blake3 c.domain.key c.domain.flags inp (64 * ctr.toNat + OUT_LEN)).extract
        (64 * ctr.toNat) (64 * ctr.toNat + OUT_LEN) := by
  unfold Compressor.compressAt compressBlockRoot Blake3.blake3
  dsimp only
  rw [blake3_single_block_root c.domain inp hin]
  unfold Blake3.output OUT_LEN
  dsimp only
  have hblks : (64 * ctr.toNat + 32 + 63) / 64 = ctr.toNat + 1 := by omega
  rw [hblks]
  have hres := output_extract_block
    (fun i => (Blake3.BLAKE3_COMPRESS c.domain.key (Blake3.wordsLE inp 0 16) i.toUInt64
      inp.size.toUInt32 (c.domain.flags ||| Blake3.CHUNK_START ||| Blake3.CHUNK_END ||| Blake3.ROOT)).toList)
    (fun _ => Vector.length_toList)
    ctr.toNat
  have hcu : ctr.toNat.toUInt64 = ctr := UInt64.ofNat_toNat
  rw [hcu] at hres
  exact hres

/-! ## 5. Chains, Merkle Paths, `hashSlices`, and Streaming `Hasher` Laws -/

theorem compressChain16_zero (c : Compressor) (node : ByteArray) (base : UInt64) :
    c.compressChain16 node base 0 = node := rfl

theorem compressChain16_add (c : Compressor) (node : ByteArray) (base : UInt64) (a b : Nat) :
    c.compressChain16 node base (a + b) =
    c.compressChain16 (c.compressChain16 node base a) (base + a.toUInt64) b := by
  induction a generalizing node base with
  | zero => simp [Compressor.compressChain16]
  | succ a ih =>
    rw [Nat.succ_add]
    simp only [Compressor.compressChain16]
    rw [ih (c.compressAtTrunc16 node base) (base + 1)]
    congr 1
    have h1 : (a + 1).toUInt64 = 1 + a.toUInt64 := by
      apply UInt64.eq_of_toBitVec_eq; apply BitVec.eq_of_toNat_eq
      change (a + 1) % 2 ^ 64 = (1 + a % 2 ^ 64) % 2 ^ 64
      rw [Nat.add_comm 1 (a % 2 ^ 64), Nat.mod_add_mod, Nat.add_comm]
    rw [h1, UInt64.add_assoc]

theorem compressMerklePath_nil (c : Compressor) (leaf : ByteArray) (idx : UInt32) (base stride : UInt64) :
    c.compressMerklePathTrunc16 leaf [] idx base stride = leaf := rfl

theorem concatSlices_nil : concatSlices [] = ByteArray.empty := rfl

theorem concatSlices_cons (x : ByteArray) (xs : List ByteArray) :
    concatSlices (x :: xs) = x ++ concatSlices xs := by
  have hgen : ∀ (acc : ByteArray) (ys : List ByteArray),
      ys.foldl ByteArray.append acc = acc ++ ys.foldl ByteArray.append ByteArray.empty := by
    intro acc ys
    induction ys generalizing acc with
    | nil => simp
    | cons y ys ih =>
      simp only [List.foldl_cons]
      change ys.foldl ByteArray.append (acc ++ y) = acc ++ ys.foldl ByteArray.append (ByteArray.empty ++ y)
      rw [ih (acc ++ y), ih (ByteArray.empty ++ y), ByteArray.empty_append, ByteArray.append_assoc]
  unfold concatSlices
  simp only [List.foldl_cons]
  change xs.foldl ByteArray.append (ByteArray.empty ++ x) = x ++ xs.foldl ByteArray.append ByteArray.empty
  rw [ByteArray.empty_append]
  exact hgen x xs

theorem hashSlices_singleton (t : TreeHasher) (x : ByteArray) :
    t.hashSlices [x] = t.hash x := by
  unfold TreeHasher.hashSlices
  rw [concatSlices_cons, concatSlices_nil, ByteArray.append_empty]

theorem hashSlices_append (t : TreeHasher) (xs ys : List ByteArray) :
    t.hashSlices (xs ++ ys) = t.hash (concatSlices xs ++ concatSlices ys) := by
  unfold TreeHasher.hashSlices
  congr 1
  induction xs with
  | nil => simp [concatSlices_nil]
  | cons x xs ih => rw [List.cons_append, concatSlices_cons, concatSlices_cons, ih, ByteArray.append_assoc]

theorem hasher_updateList_domain (h : Hasher) (pieces : List ByteArray) :
    (h.updateList pieces).domain = h.domain := by
  induction pieces generalizing h with
  | nil => rfl
  | cons p ps ih => exact ih (h.update p)

theorem hasher_updateList_absorbed (h : Hasher) (pieces : List ByteArray) :
    (h.updateList pieces).absorbed = h.absorbed ++ concatSlices pieces := by
  induction pieces generalizing h with
  | nil => simp [Hasher.updateList, concatSlices_nil]
  | cons p ps ih =>
    change ((h.update p).updateList ps).absorbed = h.absorbed ++ concatSlices (p :: ps)
    rw [ih (h.update p), concatSlices_cons]
    exact ByteArray.append_assoc

/-- Streaming chunk-partition invariance: feeding ANY partition `pieces` of a
    message through `TreeHasher.hasher` / `Hasher.update*` / `Hasher.finalize`
    produces the exact same 32-byte digest as `TreeHasher.hash (concatSlices pieces)`. -/
theorem hasher_updateList_finalize_eq_treeHash (t : TreeHasher) (pieces : List ByteArray) :
    (t.hasher.updateList pieces).finalize = t.hash (concatSlices pieces) := by
  unfold Hasher.finalize TreeHasher.hash
  rw [hasher_updateList_domain, hasher_updateList_absorbed]
  simp only [TreeHasher.hasher, ByteArray.empty_append]

theorem outputReader_fill_position (r : OutputReader) (len : Nat) :
    (r.fill len).2.position = r.position + len := rfl

theorem outputReader_seek_read_consistent (h : Hasher) (pos len : Nat) :
    ((h.finalizeXof.setPosition pos).fill len).1 =
    (Blake3.blake3 h.domain.key h.domain.flags h.absorbed (pos + len)).extract pos (pos + len) := rfl

/-! ## 6. Constructive Satisfiability of `CoreApiContract` -/

/-- Canonical reference implementation witnessing `CoreApiContract`. -/
def specCoreApiImpl : CoreApiImpl where
  compressAt m own inp ctr := (if own then (Compressor.new m).withOnThisCore else Compressor.new m).compressAt inp ctr
  compressAtTrunc16 m own inp ctr := (if own then (Compressor.new m).withOnThisCore else Compressor.new m).compressAtTrunc16 inp ctr
  compressManyAt m own inps ctrs := (if own then (Compressor.new m).withOnThisCore else Compressor.new m).compressManyAt inps ctrs
  compressManyAtTrunc16 m own inps ctrs := (if own then (Compressor.new m).withOnThisCore else Compressor.new m).compressManyAtTrunc16 inps ctrs
  compressChains16Trunc16 m own init ctrs steps := (if own then (Compressor.new m).withOnThisCore else Compressor.new m).compressChains16Trunc16 init ctrs steps
  compressMerklePathTrunc16 m own leaf auth idx base stride := (if own then (Compressor.new m).withOnThisCore else Compressor.new m).compressMerklePathTrunc16 leaf auth idx base stride
  hash m own inp := (if own then (TreeHasher.new m).withOnThisCore else TreeHasher.new m).hash inp
  hashSlices m own slices := (if own then (TreeHasher.new m).withOnThisCore else TreeHasher.new m).hashSlices slices
  hashMany m own msgs := (if own then (TreeHasher.new m).withOnThisCore else TreeHasher.new m).hashMany msgs
  hashManyKeyedOne keys inp := hashManyKeyedOne keys inp
  streamHash m own chunks := ((if own then (Hasher.new m).withOnThisCore else Hasher.new m).updateList chunks).finalize
  xofRead m inp pos len := (((Hasher.new m).update inp).finalizeXof.setPosition pos |>.fill len).1

theorem spec_satisfies_contract : CoreApiContract specCoreApiImpl where
  compressAt_spec m own _ _ _ _ := by cases own <;> rfl
  compressAtTrunc16_spec m own _ _ _ _ := by cases own <;> rfl
  compressManyAt_spec m own _ _ _ _ _ := by cases own <;> rfl
  compressManyAtTrunc16_spec m own _ _ _ _ _ := by cases own <;> rfl
  compressChains16Trunc16_spec m own init ctrs steps _ _ _ _ _ := by
    cases own
    · rfl
    · exact compressor_onThisCore_compressChains16 (Compressor.new m) init ctrs steps
  compressMerklePathTrunc16_spec m own leaf auth idx base stride _ _ _ _ _ := by
    cases own
    · rfl
    · exact compressor_onThisCore_compressMerklePath (Compressor.new m) leaf auth idx base stride
  hash_spec m own _ _ _ := by cases own <;> rfl
  hashSlices_spec m own _ _ _ := by cases own <;> rfl
  hashMany_spec m own _ _ _ := by cases own <;> rfl
  hashManyKeyedOne_spec _ _ _ _ := rfl
  streamHash_spec m own chunks _ _ := by
    cases own
    · rfl
    · exact hasher_onThisCore_finalize (Hasher.new m) chunks
  xofRead_spec _ _ _ _ _ _ _ := rfl

end Blake3ServilCore
