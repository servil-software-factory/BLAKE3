import Contract

/-! Verification of `blake3_servil_core::incremental` length accounting & mode/stage predicates:
    - `check_input_room`: exact `2^64 - 1` BLAKE3 message-length domain guard.
    - `Domain::is_plain`, `HasherCore::count`, `Hasher::count`, `is_plain_single_chunk_staged`. -/
open Aeneas Aeneas.Std Result hasher_api Checked
namespace HasherVerify

/-- **Theorem (`HasherVerify.check_input_room_ok`):** `incremental::check_input_room` succeeds
    with `ok ()` whenever `count + incoming < 2^64`, identically in `dev` and `release`. -/
theorem check_input_room_ok [HasherRuntime] (count : U64) (incoming : Usize)
    (hroom : count.val + incoming.val < 2 ^ 64) :
    incremental.check_input_room count incoming = ok () := by
  have hcast_v : (UScalar.cast .U64 incoming).val = incoming.val := by
    rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq]
    exact Nat.mod_eq_of_lt (usize_lt_2_64 incoming)
  have hmax_v : (core.num.U64.MAX).val = 2 ^ 64 - 1 := rfl
  obtain ⟨rem, hrem_ok, hrem_v, hrem_ge⟩ := Checked.succeeds (UScalar.sub_spec
    (x := core.num.U64.MAX) (y := count) (by have := count.hBounds; rw [UScalarTy.U64_numBits_eq] at this; rw [hmax_v]; omega))
  have hrem_w : Std.U64.wrapping_sub core.num.U64.MAX count = rem := wrapSub _ _ _ hrem_ge hrem_v
  have hle : UScalar.cast .U64 incoming ≤ rem :=
    (UScalar.le_equiv ..).mpr (by rw [hcast_v, hrem_v, hmax_v]; omega)
  simp only [incremental.check_input_room, Std.lift, bind_ok, And.intro hrem_ok hrem_w, hle, ↓reduceIte]

/-- **Theorem (`HasherVerify.check_input_room_overflow`):** `incremental::check_input_room`
    fail-stops with `fail .panic` whenever `count + incoming ≥ 2^64` (enforcing BLAKE3's
    `2^64 - 1` byte domain), identically in `dev` and `release`. -/
theorem check_input_room_overflow [HasherRuntime] (count : U64) (incoming : Usize)
    (hover : 2 ^ 64 ≤ count.val + incoming.val) :
    incremental.check_input_room count incoming = fail .panic := by
  have hcast_v : (UScalar.cast .U64 incoming).val = incoming.val := by
    rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq]
    exact Nat.mod_eq_of_lt (usize_lt_2_64 incoming)
  have hmax_v : (core.num.U64.MAX).val = 2 ^ 64 - 1 := rfl
  obtain ⟨rem, hrem_ok, hrem_v, hrem_ge⟩ := Checked.succeeds (UScalar.sub_spec
    (x := core.num.U64.MAX) (y := count) (by have := count.hBounds; rw [UScalarTy.U64_numBits_eq] at this; rw [hmax_v]; omega))
  have hrem_w : Std.U64.wrapping_sub core.num.U64.MAX count = rem := wrapSub _ _ _ hrem_ge hrem_v
  have hnle : ¬ (UScalar.cast .U64 incoming ≤ rem) := fun h => by
    have := (UScalar.le_equiv ..).mp h; rw [hcast_v, hrem_v, hmax_v] at this; omega
  let rtArg : core.fmt.rt.Argument := ()
  let fmtArg : core.fmt.Arguments := ()
  have hnd : ∀ (T : Type) (inst : core.fmt.Display T) (v : T),
      hasher_api.core.fmt.rt.Argument.new_display inst v = ok rtArg := fun _ _ _ => rfl
  have han : ∀ {n m : Usize} (p : Std.Array U8 n) (a : Std.Array core.fmt.rt.Argument m),
      hasher_api.core.fmt.Arguments.new p a = ok fmtArg := fun _ _ => rfl
  simp only [incremental.check_input_room, Std.lift, bind_ok, And.intro hrem_ok hrem_w, hnle, ↓reduceIte,
             hnd, han]

/-- **Theorem (`HasherVerify.domain_is_plain_exact`):** `Domain::is_plain` returns `true` iff
    `flags = 0#u8`. -/
theorem domain_is_plain_exact [HasherRuntime] (d : domain.Domain) :
    domain.Domain.is_plain d = ok (decide (d.flags = 0#u8)) := rfl

/-- Helper: `ChunkState::count` exact value (`64 * blocks_compressed + buf_len`). -/
theorem chunk_state_count_val [HasherRuntime] (cs : hasher.ChunkState)
    (hblk : cs.blocks_compressed.val ≤ 16) (hbuf : cs.buf_len.val ≤ 64) :
    ∃ r : Usize, hasher.ChunkState.count cs = ok r ∧
      r.val = 64 * cs.blocks_compressed.val + cs.buf_len.val := by
  have hb_v : (UScalar.cast .Usize cs.blocks_compressed).val = cs.blocks_compressed.val := by
    rw [UScalar.cast_val_eq, UScalarTy.Usize_numBits_eq]
    rcases System.Platform.numBits_eq with h | h <;> rw [h] <;> exact Nat.mod_eq_of_lt (by omega)
  have hf_v : (UScalar.cast .Usize cs.buf_len).val = cs.buf_len.val := by
    rw [UScalar.cast_val_eq, UScalarTy.Usize_numBits_eq]
    rcases System.Platform.numBits_eq with h | h <;> rw [h] <;> exact Nat.mod_eq_of_lt (by omega)
  have h64 : BLOCK_LEN = 64#usize := by unfold BLOCK_LEN; rfl
  obtain ⟨m, hm_ok, hm_v⟩ := Checked.succeeds (UScalar.mul_spec
    (x := BLOCK_LEN) (y := UScalar.cast .Usize cs.blocks_compressed)
    (by rw [h64, lit, hb_v]; have := usize_max_ge; omega))
  have hm_w : Std.Usize.wrapping_mul BLOCK_LEN (UScalar.cast .Usize cs.blocks_compressed) = m :=
    wrapMulAny _ _ _ hm_v
  rw [h64, lit, hb_v] at hm_v
  obtain ⟨s, hs_ok, hs_v⟩ := Checked.succeeds (UScalar.add_spec
    (x := m) (y := UScalar.cast .Usize cs.buf_len)
    (by rw [hm_v, hf_v]; have := usize_max_ge; omega))
  have hs_w : Std.Usize.wrapping_add m (UScalar.cast .Usize cs.buf_len) = s := wrapAdd _ _ _ hs_v
  rw [hm_v, hf_v] at hs_v
  refine ⟨s, ?_, hs_v⟩
  simp only [hasher.ChunkState.count, Std.lift, bind_ok, And.intro hm_ok hm_w, And.intro hs_ok hs_w]

/-- **Theorem (`HasherVerify.hasher_core_count_exact`):** For any valid chunk state within
    BLAKE3's `2^64 - 1` byte domain (`chunk_counter * 1024 + chunk.count < 2^64`),
    `HasherCore::count` returns `chunk_counter * 1024 + chunk.count` with zero overflow,
    identically in `dev` and `release`. -/
theorem hasher_core_count_exact [HasherRuntime] (core : incremental.HasherCore)
    (hblk : core.chunk_state.blocks_compressed.val ≤ 16)
    (hbuf : core.chunk_state.buf_len.val ≤ 64)
    (hdom : core.chunk_state.chunk_counter.val * 1024 +
      (64 * core.chunk_state.blocks_compressed.val + core.chunk_state.buf_len.val) < 2 ^ 64) :
    ∃ r : U64, incremental.HasherCore.count core = ok r ∧
      r.val = core.chunk_state.chunk_counter.val * 1024 +
        (64 * core.chunk_state.blocks_compressed.val + core.chunk_state.buf_len.val) := by
  have h1024_eq : CHUNK_LEN = 1024#usize := by unfold CHUNK_LEN; rfl
  have h1024 : (UScalar.cast .U64 CHUNK_LEN).val = 1024 := by
    rw [h1024_eq, UScalar.cast_val_eq, UScalarTy.U64_numBits_eq, lit]; decide
  obtain ⟨m, hm_ok, hm_v⟩ := Checked.succeeds (UScalar.mul_spec
    (x := core.chunk_state.chunk_counter) (y := UScalar.cast .U64 CHUNK_LEN)
    (by rw [h1024, UScalar.max, UScalarTy.U64_numBits_eq]; omega))
  have hm_w : Std.U64.wrapping_mul core.chunk_state.chunk_counter (UScalar.cast .U64 CHUNK_LEN) = m :=
    wrapMulAny _ _ _ hm_v
  rw [h1024] at hm_v
  obtain ⟨cc, hcc_ok, hcc_v⟩ := chunk_state_count_val core.chunk_state hblk hbuf
  have hcc64_v : (UScalar.cast .U64 cc).val = cc.val := by
    rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq]
    exact Nat.mod_eq_of_lt (usize_lt_2_64 cc)
  obtain ⟨tot, htot_ok, htot_v⟩ := Checked.succeeds (UScalar.add_spec
    (x := m) (y := UScalar.cast .U64 cc)
    (by rw [hm_v, hcc64_v, hcc_v, UScalar.max, UScalarTy.U64_numBits_eq]; omega))
  have htot_w : Std.U64.wrapping_add m (UScalar.cast .U64 cc) = tot := wrapAdd _ _ _ htot_v
  rw [hm_v, hcc64_v, hcc_v] at htot_v
  refine ⟨tot, ?_, htot_v⟩
  simp only [incremental.HasherCore.count, hasher.ChunkState.impl.chunk_counter, Std.lift, bind_ok,
             And.intro hm_ok hm_w, hcc_ok, And.intro htot_ok htot_w]

/-- **Theorem (`HasherVerify.hasher_count_exact`):** `Hasher::count` returns the exact total
    incorporated byte count `core.count + stage.len` without overflow when `< 2^64`. -/
theorem hasher_count_exact [rt : HasherRuntime] (hc : RuntimeContract rt) (h : incremental.Hasher)
    (hblk : h.core.chunk_state.blocks_compressed.val ≤ 16)
    (hbuf : h.core.chunk_state.buf_len.val ≤ 64)
    (hroom : h.core.chunk_state.chunk_counter.val * 1024 +
      (64 * h.core.chunk_state.blocks_compressed.val + h.core.chunk_state.buf_len.val) +
      h.stage.staged_len.val < 2 ^ 64) :
    ∃ r : U64, incremental.Hasher.count h = ok r ∧
      r.val = h.core.chunk_state.chunk_counter.val * 1024 +
        (64 * h.core.chunk_state.blocks_compressed.val + h.core.chunk_state.buf_len.val) +
        h.stage.staged_len.val := by
  obtain ⟨c0, hc0_ok, hc0_v⟩ :=
    hasher_core_count_exact h.core hblk hbuf (Nat.lt_of_le_of_lt (Nat.le_add_right _ _) hroom)
  have hst_v : (UScalar.cast .U64 h.stage.staged_len).val = h.stage.staged_len.val := by
    rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq]
    exact Nat.mod_eq_of_lt (usize_lt_2_64 h.stage.staged_len)
  obtain ⟨tot, htot_ok, htot_v⟩ := Checked.succeeds (UScalar.add_spec
    (x := c0) (y := UScalar.cast .U64 h.stage.staged_len)
    (by rw [hc0_v, hst_v, UScalar.max, UScalarTy.U64_numBits_eq]; omega))
  have htot_w : Std.U64.wrapping_add c0 (UScalar.cast .U64 h.stage.staged_len) = tot :=
    wrapAdd _ _ _ htot_v
  rw [hc0_v, hst_v] at htot_v
  refine ⟨tot, ?_, htot_v⟩
  simp only [incremental.Hasher.count, hc0_ok, bind_ok, incremental.stage.Stage.len,
             hc.stage_len_exact, Std.lift, And.intro htot_ok htot_w]

/-- **Theorem (`HasherVerify.is_plain_single_chunk_staged_exact`):**
    `Hasher::is_plain_single_chunk_staged` returns `true` iff `stage.len ≤ 1024`,
    `core.count = 0`, and `domain.flags = 0` (plain mode). -/
theorem is_plain_single_chunk_staged_exact [rt : HasherRuntime] (hc : RuntimeContract rt)
    (h : incremental.Hasher)
    (hblk : h.core.chunk_state.blocks_compressed.val ≤ 16)
    (hbuf : h.core.chunk_state.buf_len.val ≤ 64)
    (hdom : h.core.chunk_state.chunk_counter.val * 1024 +
      (64 * h.core.chunk_state.blocks_compressed.val + h.core.chunk_state.buf_len.val) < 2 ^ 64) :
    incremental.Hasher.is_plain_single_chunk_staged h =
      ok (decide (h.stage.staged_len.val ≤ 1024 ∧
        h.core.chunk_state.chunk_counter.val = 0 ∧
        h.core.chunk_state.blocks_compressed.val = 0 ∧
        h.core.chunk_state.buf_len.val = 0 ∧
        h.core.domain.flags = 0#u8)) := by
  have h1024_eq : CHUNK_LEN = 1024#usize := by unfold CHUNK_LEN; rfl
  have h1024 : (CHUNK_LEN).val = 1024 := by rw [h1024_eq, lit]
  by_cases hst : h.stage.staged_len.val ≤ 1024
  · have hst' : h.stage.staged_len ≤ CHUNK_LEN := (UScalar.le_equiv ..).mpr (by rw [h1024]; exact hst)
    obtain ⟨c0, hc0_ok, hc0_v⟩ := hasher_core_count_exact h.core hblk hbuf hdom
    have hc0_zero : (c0 = 0#u64) ↔
        (h.core.chunk_state.chunk_counter.val = 0 ∧
         h.core.chunk_state.blocks_compressed.val = 0 ∧
         h.core.chunk_state.buf_len.val = 0) := by
      constructor
      · intro heq; have := congrArg UScalar.val heq; rw [hc0_v, lit] at this; omega
      · rintro ⟨h1, h2, h3⟩; apply UScalar.eq_of_val_eq; rw [hc0_v, h1, h2, h3, lit]
    simp only [incremental.Hasher.is_plain_single_chunk_staged, incremental.stage.Stage.len,
               hc.stage_len_exact, bind_ok, hst', ↓reduceIte, hc0_ok, domain.Domain.is_plain]
    by_cases hz : c0 = 0#u64
    · obtain ⟨h1, h2, h3⟩ := hc0_zero.mp hz
      simp [hz, hst, h1, h2, h3]
    · have hnz : ¬ (h.core.chunk_state.chunk_counter.val = 0 ∧
          h.core.chunk_state.blocks_compressed.val = 0 ∧
          h.core.chunk_state.buf_len.val = 0) := fun t => hz (hc0_zero.mpr t)
      simp only [hz, ↓reduceIte]
      congr 1; symm; rw [decide_eq_false_iff_not]; intro ⟨_, h1, h2, h3, _⟩; exact hnz ⟨h1, h2, h3⟩
  · have hnst : ¬ (h.stage.staged_len ≤ CHUNK_LEN) :=
      fun t => hst (by have := (UScalar.le_equiv ..).mp t; rw [h1024] at this; exact this)
    simp only [incremental.Hasher.is_plain_single_chunk_staged, incremental.stage.Stage.len,
               hc.stage_len_exact, bind_ok, hnst, ↓reduceIte]
    congr 1; symm; rw [decide_eq_false_iff_not]; intro ⟨hs, _⟩; exact hst hs

end HasherVerify
