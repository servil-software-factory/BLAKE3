import GroupPush

/-! Full public lifecycle proofs for `blake3_servil_core::incremental::{Hasher, HasherCore}`:
    - `HasherCore::reset`, `Hasher::reset`
    - `Hasher::root_output` across all 5 branches (empty stage, partial chunk,
      unaligned counter, zero-copy tail-apart at counter = 0, and zero-copy
      tail-apart + `hasher::above` at aligned counter > 0)
    - `Hasher::finalize` & `Hasher::finalize_xof` exact C2SP
    - `Hasher::update` & multi-call split-invariance against C2SP `Blake3.blake3` -/
open Aeneas Aeneas.Std Result inc_api Checked
namespace IncVerify

/-- **Theorem (`IncVerify.hasher_core_reset_exact`):** `HasherCore::reset`
    resets `chunk_state` to chunk `0` with empty buffer and clears `cv_stack`,
    preserving `domain` and `platform` (yielding `CoreWF` with `coreBytes = []`). -/
theorem hasher_core_reset_exact [rt : IncRuntime] (hc : IncContract rt)
    (c : incremental.HasherCore) :
    ∃ c', incremental.HasherCore.reset c = ok (c', fun x => x) ∧
      CoreWF c' ∧ c'.domain = c.domain ∧
      c'.chunk_state.platform = c.chunk_state.platform ∧
      coreBytes c' = [] := by
  refine ⟨{ c with chunk_state := ⟨c.domain.key, 0#u64, c.domain.flags, c.chunk_state.platform, []⟩,
                   cv_stack := ⟨[], []⟩ },
          ?_, ⟨rfl, rfl, by simp, by simp, by simp⟩, rfl, rfl, rfl⟩
  simp only [incremental.HasherCore.reset, domain.Domain.impl.key, domain.Domain.impl.flags,
             inc_api.hasher.ChunkState.platform, hc.chunk_platform_exact,
             hasher.ChunkState.new, hc.chunk_new_exact,
             hasher.CvStack.clear, hc.cvstack_clear_exact, bind_ok]

/-- **Theorem (`IncVerify.hasher_reset_exact`):** `Hasher::reset` resets both
    `core` and `stage` to empty, preserving `domain` and `platform` and
    yielding `HasherWF` with `hasherBytes = []`. -/
theorem hasher_reset_exact [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) :
    ∃ h', incremental.Hasher.reset h = ok h' ∧
      HasherWF h' ∧ h'.core.domain = h.core.domain ∧
      h'.core.chunk_state.platform = h.core.chunk_state.platform ∧
      hasherBytes h' = [] := by
  obtain ⟨c', hcr, hwf, hdom, hplat, hcb⟩ := hasher_core_reset_exact hc h.core
  refine ⟨⟨c', ⟨[]⟩⟩, ?_, ⟨hwf, by simp, by simp [hcb]⟩,
          hdom, hplat, by unfold hasherBytes; rw [hcb]; rfl⟩
  simp only [incremental.Hasher.reset, hcr, incremental.stage.Stage.clear, hc.stage_clear_exact, bind_ok]
  rfl

/-- **Theorem (`IncVerify.root_output_empty_stage_c2sp`):** When `stage` is empty,
    `Hasher::root_output` returns the exact C2SP root `Output` of `coreBytes`. -/
theorem root_output_empty_stage_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h) (hempty : h.stage.buf = []) :
    incremental.Hasher.root_output h =
      ok ⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩ := by
  have hfn := hc.hasher_final_node_exact
    ⟨h.core.domain.key, h.core.domain.flags, h.core.chunk_state.platform⟩
    h.core.chunk_state h.core.cv_stack hwf.core_wf.key_eq hwf.core_wf.flags_eq
  simp only [incremental.Hasher.root_output, incremental.stage.Stage.is_empty, hc.stage_is_empty_exact,
             hempty, List.isEmpty_nil, ↓reduceIte, incremental.HasherCore.final_output,
             incremental.HasherCore.kernels, hc.core_kernels_exact, hasher.final_node, hfn,
             bind_ok, hasherBytes, coreBytes, List.append_nil]

/-- **Theorem (`IncVerify.root_output_partial_chunk_c2sp`):** When `stage` is
    non-empty and `core.chunk_state` holds a partial chunk (`buf.length > 0`),
    `Hasher::root_output` delegates to `root_output_cloned`, feeds `stage`, and
    returns the exact C2SP root `Output` of `coreBytes ++ stage.buf`. -/
theorem root_output_partial_chunk_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h)
    (hne : h.stage.buf ≠ []) (hpart : 0 < h.core.chunk_state.buf.length) :
    incremental.Hasher.root_output h =
      ok ⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩ := by
  have hise : h.stage.buf.isEmpty = false := by cases hbuf : h.stage.buf <;> simp_all
  obtain ⟨b, hb_ok, hb_v⟩ := hc.chunk_count_exact h.core.chunk_state hwf.core_wf.buf_le
  have hbgt : b > 0#usize := by change 0 < b.val; rw [hb_v]; exact hpart
  obtain ⟨sl, hsl_ok, hsl_v⟩ := hc.stage_as_bytes_exact h.stage hwf.stage_le
  obtain ⟨c1, hc1_ok, hc1_wf, hc1_dom, _, hc1_bytes⟩ :=
    hc.core_update_pooled_exact h.core sl none hwf.core_wf (by rw [hsl_v]; exact hwf.total_lt)
  have hfn := hc.hasher_final_node_exact
    ⟨c1.domain.key, c1.domain.flags, c1.chunk_state.platform⟩
    c1.chunk_state c1.cv_stack hc1_wf.key_eq hc1_wf.flags_eq
  simp only [incremental.Hasher.root_output, incremental.Hasher.root_output_cloned,
             incremental.stage.Stage.is_empty, hc.stage_is_empty_exact,
             hise, Bool.false_eq_true, ↓reduceIte, hasher.ChunkState.chunk_counter, hc.chunk_counter_exact,
             hasher.ChunkState.count, hb_ok, hbgt, incremental.HasherCore.Insts.CoreCloneClone.clone,
             hasher.ChunkState.Insts.CoreCloneClone.clone, hc.chunk_clone_exact,
             hasher.CvStack.Insts.CoreCloneClone.clone, hc.cvstack_clone_exact,
             incremental.stage.Stage.as_bytes, hsl_ok, incremental.HasherCore.update,
             incremental.HasherCore.update_pooled, hc1_ok, incremental.HasherCore.final_output,
             incremental.HasherCore.kernels, hc.core_kernels_exact, hasher.final_node,
             uncurry_apply_pair, bind_ok]
  rw [hfn]; congr 1
  simp only [hc1_dom]; congr 1
  change coreBytes c1 = hasherBytes h
  rw [hc1_bytes, hsl_v]; rfl

/-- **Theorem (`IncVerify.root_output_unaligned_counter_c2sp`):** When `stage` is
    non-empty, `chunk_state` is empty, and `counter % 16 ≠ 0`, `Hasher::root_output`
    takes the `root_output_cloned` path and returns the exact C2SP `Output` of
    `coreBytes ++ stage.buf`. -/
theorem root_output_unaligned_counter_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h)
    (hne : h.stage.buf ≠ []) (hbuf : h.core.chunk_state.buf = [])
    (hunaligned : h.core.chunk_state.counter.val % 16 ≠ 0) :
    incremental.Hasher.root_output h =
      ok ⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩ := by
  have hise : h.stage.buf.isEmpty = false := by cases hst : h.stage.buf <;> simp_all
  obtain ⟨b, hb_ok, hb_v⟩ := hc.chunk_count_exact h.core.chunk_state hwf.core_wf.buf_le
  have hb0 : b = 0#usize := UScalar.eq_of_val_eq (by rw [hb_v, hbuf]; rfl)
  have hdiv : 16384#usize / 1024#usize = ok 16#usize := by
    obtain ⟨q, hq, hqv⟩ := UScalar.div_spec (x := 16384#usize) (y := 1024#usize) (by decide)
    have : q = 16#usize := UScalar.eq_of_val_eq (by simpa using hqv); subst this; exact hq
  have hcast : UScalar.cast .U64 16#usize = 16#u64 :=
    UScalar.eq_of_val_eq (by rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq]; decide)
  obtain ⟨rem, hrem_ok, hrem_v⟩ := Checked.succeeds (UScalar.rem_spec (x := h.core.chunk_state.counter) (y := 16#u64) (by decide))
  have hrem_ne : (rem != 0#u64) = true := by
    rw [bne_iff_ne]; intro heq; rw [heq] at hrem_v; change 0 = h.core.chunk_state.counter.val % 16 at hrem_v; omega
  obtain ⟨sl, hsl_ok, hsl_v⟩ := hc.stage_as_bytes_exact h.stage hwf.stage_le
  obtain ⟨c1, hc1_ok, hc1_wf, hc1_dom, _, hc1_bytes⟩ :=
    hc.core_update_pooled_exact h.core sl none hwf.core_wf (by rw [hsl_v]; exact hwf.total_lt)
  have hfn := hc.hasher_final_node_exact
    ⟨c1.domain.key, c1.domain.flags, c1.chunk_state.platform⟩
    c1.chunk_state c1.cv_stack hc1_wf.key_eq hc1_wf.flags_eq
  simp only [incremental.Hasher.root_output, incremental.Hasher.root_output_cloned,
             incremental.stage.Stage.is_empty, hc.stage_is_empty_exact,
             hise, Bool.false_eq_true, ↓reduceIte, hasher.ChunkState.chunk_counter, hc.chunk_counter_exact,
             hasher.ChunkState.count, hb_ok, hb0, show ¬ (0#usize > 0#usize) by decide,
             stage_len_eq, CHUNK_LEN, hdiv, Std.lift, hcast, hrem_ok, hrem_ne,
             incremental.HasherCore.Insts.CoreCloneClone.clone,
             hasher.ChunkState.Insts.CoreCloneClone.clone, hc.chunk_clone_exact,
             hasher.CvStack.Insts.CoreCloneClone.clone, hc.cvstack_clone_exact,
             incremental.stage.Stage.as_bytes, hsl_ok, incremental.HasherCore.update,
             incremental.HasherCore.update_pooled, hc1_ok, incremental.HasherCore.final_output,
             incremental.HasherCore.kernels, hc.core_kernels_exact, hasher.final_node,
             uncurry_apply_pair, bind_ok]
  rw [hfn]; congr 1
  simp only [hc1_dom]; congr 1
  change coreBytes c1 = hasherBytes h
  rw [hc1_bytes, hsl_v]; rfl

/-- **Theorem (`IncVerify.root_output_tail_apart_zero_c2sp`):** When `stage` is
    non-empty, `chunk_state` is empty, and `counter = 0`, `Hasher::root_output`
    computes `subtree_output` directly at counter 0 without cloning `core` and
    returns the exact C2SP `Output` of `stage.buf` (= `hasherBytes h`). -/
theorem root_output_tail_apart_zero_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h)
    (hne : h.stage.buf ≠ []) (hbuf : h.core.chunk_state.buf = [])
    (hctr0 : h.core.chunk_state.counter = 0#u64) :
    incremental.Hasher.root_output h =
      ok ⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩ := by
  have hise : h.stage.buf.isEmpty = false := by cases hst : h.stage.buf <;> simp_all
  obtain ⟨b, hb_ok, hb_v⟩ := hc.chunk_count_exact h.core.chunk_state hwf.core_wf.buf_le
  have hb0 : b = 0#usize := UScalar.eq_of_val_eq (by rw [hb_v, hbuf]; rfl)
  have hdiv : 16384#usize / 1024#usize = ok 16#usize := by
    obtain ⟨q, hq, hqv⟩ := UScalar.div_spec (x := 16384#usize) (y := 1024#usize) (by decide)
    have : q = 16#usize := UScalar.eq_of_val_eq (by simpa using hqv); subst this; exact hq
  have hcast : UScalar.cast .U64 16#usize = 16#u64 :=
    UScalar.eq_of_val_eq (by rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq]; decide)
  have hrem0 : 0#u64 % 16#u64 = ok 0#u64 := by
    obtain ⟨q, hq, hqv⟩ := Checked.succeeds (UScalar.rem_spec (x := 0#u64) (y := 16#u64) (by decide))
    have : q = 0#u64 := UScalar.eq_of_val_eq (by simpa using hqv); subst this; exact hq
  obtain ⟨sl, hsl_ok, hsl_v⟩ := hc.stage_as_bytes_exact h.stage hwf.stage_le
  have hdata0 : h.core.cv_stack.data = [] := by
    apply List.eq_nil_of_length_eq_zero; rw [hwf.core_wf.data_len, hctr0]; rfl
  simp only [incremental.Hasher.root_output, incremental.stage.Stage.is_empty, hc.stage_is_empty_exact,
             hise, Bool.false_eq_true, ↓reduceIte, hasher.ChunkState.chunk_counter, hc.chunk_counter_exact,
             hasher.ChunkState.count, hb_ok, hb0, show ¬ (0#usize > 0#usize) by decide,
             stage_len_eq, CHUNK_LEN, hdiv, Std.lift, hcast, hctr0, hrem0, bne_self_eq_false,
             trace.counted, domain.Domain.impl.key, domain.Domain.impl.flags,
             inc_api.hasher.ChunkState.platform, hc.chunk_platform_exact,
             incremental.stage.Stage.as_bytes, hsl_ok, subtree_output, hc.subtree_output_exact, bind_ok]
  congr 1; unfold hasherBytes coreBytes; rw [hdata0, hbuf, hsl_v]; rfl

/-- **Theorem (`IncVerify.root_output_tail_apart_above_c2sp`):** When `stage` is
    non-empty, `chunk_state` is empty, and `counter > 0` with `counter % 16 = 0`,
    `Hasher::root_output` computes `subtree_output` at chunk `counter` and
    merges it above `core.cv_stack` at exact target `hasher::ones(counter)`,
    yielding the exact C2SP `Output` of `coreBytes ++ stage.buf`. -/
theorem root_output_tail_apart_above_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h)
    (hne : h.stage.buf ≠ []) (hbuf : h.core.chunk_state.buf = [])
    (hpos : 0 < h.core.chunk_state.counter.val)
    (haligned : h.core.chunk_state.counter.val % 16 = 0) :
    incremental.Hasher.root_output h =
      ok ⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩ := by
  have hise : h.stage.buf.isEmpty = false := by cases hst : h.stage.buf <;> simp_all
  obtain ⟨b, hb_ok, hb_v⟩ := hc.chunk_count_exact h.core.chunk_state hwf.core_wf.buf_le
  have hb0 : b = 0#usize := UScalar.eq_of_val_eq (by rw [hb_v, hbuf]; rfl)
  have hdiv : 16384#usize / 1024#usize = ok 16#usize := by
    obtain ⟨q, hq, hqv⟩ := UScalar.div_spec (x := 16384#usize) (y := 1024#usize) (by decide)
    have : q = 16#usize := UScalar.eq_of_val_eq (by simpa using hqv); subst this; exact hq
  have hcast : UScalar.cast .U64 16#usize = 16#u64 :=
    UScalar.eq_of_val_eq (by rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq]; decide)
  obtain ⟨rem, hrem_ok, hrem_v⟩ := Checked.succeeds (UScalar.rem_spec (x := h.core.chunk_state.counter) (y := 16#u64) (by decide))
  have hrem0 : rem = 0#u64 := UScalar.eq_of_val_eq (by simpa [haligned] using hrem_v)
  have hne0 : h.core.chunk_state.counter ≠ 0#u64 := by intro heq; rw [heq] at hpos; simp at hpos
  obtain ⟨sl, hsl_ok, hsl_v⟩ := hc.stage_as_bytes_exact h.stage hwf.stage_le
  obtain ⟨oc, hoc_ok, hoc_v⟩ := hasher_ones_exact h.core.chunk_state.counter
  have habove := hc.hasher_above_exact ⟨h.core.domain.key, h.core.domain.flags, h.core.chunk_state.platform⟩
    h.core.cv_stack h.core.chunk_state.counter oc
    ⟨h.core.domain.key, h.core.domain.flags, h.core.chunk_state.counter, sl.val⟩
    hwf.core_wf.data_len hoc_v rfl rfl rfl
  simp only [incremental.Hasher.root_output, incremental.stage.Stage.is_empty, hc.stage_is_empty_exact,
             hise, Bool.false_eq_true, ↓reduceIte, hasher.ChunkState.chunk_counter, hc.chunk_counter_exact,
             hasher.ChunkState.count, hb_ok, hb0, show ¬ (0#usize > 0#usize) by decide,
             stage_len_eq, CHUNK_LEN, hdiv, Std.lift, hcast, hrem_ok, hrem0, bne_self_eq_false,
             trace.counted, domain.Domain.impl.key, domain.Domain.impl.flags,
             inc_api.hasher.ChunkState.platform, hc.chunk_platform_exact,
             incremental.stage.Stage.as_bytes, hsl_ok, subtree_output, hc.subtree_output_exact,
             hne0, incremental.HasherCore.kernels, hc.core_kernels_exact,
             hoc_ok, hasher.above, habove, bind_ok]
  congr 1; unfold hasherBytes coreBytes; rw [hbuf, List.append_nil, hsl_v]

/-- Unified `root_output` C2SP theorem combining all 5 branches. -/
theorem root_output_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h) :
    incremental.Hasher.root_output h =
      ok ⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩ := by
  by_cases hst : h.stage.buf = []
  · exact root_output_empty_stage_c2sp hc h hwf hst
  · by_cases hbuf : h.core.chunk_state.buf = []
    · by_cases hal : h.core.chunk_state.counter.val % 16 = 0
      · by_cases hctr : h.core.chunk_state.counter.val = 0
        · exact root_output_tail_apart_zero_c2sp hc h hwf hst hbuf (UScalar.eq_of_val_eq hctr)
        · exact root_output_tail_apart_above_c2sp hc h hwf hst hbuf (by omega) hal
      · exact root_output_unaligned_counter_c2sp hc h hwf hst hbuf hal
    · exact root_output_partial_chunk_c2sp hc h hwf hst (List.length_pos_of_ne_nil hbuf)

/-- **Theorem (`IncVerify.finalize_c2sp`):** For ANY well-formed
    `Hasher`, `Hasher::finalize` returns the exact 32-byte C2SP `Blake3.blake3`
    digest of `hasherBytes h` across both the zero-core one-shot path and all 5
    `root_output` multi-chunk paths. -/
theorem finalize_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h) :
    ∃ d : inc_api.Hash, incremental.Hasher.finalize h = ok d ∧
      d.val.map byte = c2spHash h.core.domain.key h.core.domain.flags (hasherBytes h) := by
  obtain ⟨cnt, hcnt_ok, hcnt_v⟩ := core_count_exact hc h.core hwf.core_wf
  by_cases hzero : cnt = 0#u64
  · have hsum0 : 1024 * h.core.chunk_state.counter.val + h.core.chunk_state.buf.length = 0 := by
      rw [hzero] at hcnt_v; change 0 = _ at hcnt_v; omega
    have hctr0 : h.core.chunk_state.counter.val = 0 := by omega
    have hbuf0 : h.core.chunk_state.buf = [] := by
      apply List.eq_nil_of_length_eq_zero; omega
    have hdata0 : h.core.cv_stack.data = [] := by
      apply List.eq_nil_of_length_eq_zero; rw [hwf.core_wf.data_len, hctr0]
    obtain ⟨sl, hsl_ok, hsl_v⟩ := hc.stage_as_bytes_exact h.stage hwf.stage_le
    have hfk := fresh_key_ok hc h hwf.core_wf hctr0 hbuf0
    obtain ⟨d, hd_ok, hd_c2sp⟩ := hc.hash_serial_from_exact h.core.chunk_state.platform sl
      h.core.domain.key h.core.domain.flags false
    refine ⟨d, ?_, ?_⟩
    · simp only [incremental.Hasher.finalize,
                 hcnt_ok, hzero, ↓reduceIte, inc_api.hasher.ChunkState.platform, hc.chunk_platform_exact,
                 incremental.stage.Stage.as_bytes, hsl_ok, hfk, domain.Domain.impl.flags,
                 hash_serial_from, hd_ok, bind_ok]
    · rw [hd_c2sp, hsl_v]; unfold hasherBytes coreBytes; rw [hdata0, hbuf0]; rfl
  · have hro := root_output_c2sp hc h hwf
    obtain ⟨d, hd_ok, hd_c2sp⟩ := hc.output_root_hash_exact ⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩
    refine ⟨d, ?_, hd_c2sp⟩
    simp only [incremental.Hasher.finalize,
               hcnt_ok, hzero, ↓reduceIte, hro, hasher.Output.root_hash, hd_ok, bind_ok]

/-- **Theorem (`IncVerify.finalize_xof_c2sp`):** For ANY well-formed
    `Hasher`, `Hasher::finalize_xof` returns an `OutputReader` whose XOF stream
    at every length `n` equals exact C2SP `Blake3.blake3` of `hasherBytes h`. -/
theorem finalize_xof_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h) :
    ∃ r : OutputReader, incremental.Hasher.finalize_xof h = ok r ∧
      ∀ n : Nat, readerXof r n = c2spXof h.core.domain.key h.core.domain.flags (hasherBytes h) n := by
  have hro := root_output_c2sp hc h hwf
  refine ⟨⟨⟨h.core.domain.key, h.core.domain.flags, 0#u64, hasherBytes h⟩⟩, ?_, fun _ => rfl⟩
  simp only [incremental.Hasher.finalize_xof,
             hro, OutputReader.new, hc.output_reader_new_exact, bind_ok]

/-- **Theorem (`IncVerify.update_c2sp`):** For any well-formed `Hasher`,
    public `Hasher::update` appends `input` to `hasherBytes h` (whether
    `count = 0` with or without `prefetch_cold`, or `count > 0`) while
    preserving `HasherWF`, `domain`, and `platform`. -/
theorem update_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (inp : S U8) (hwf : HasherWF h)
    (hroom : (hasherBytes h).length + inp.val.length < 2 ^ 64) :
    ∃ h', incremental.Hasher.update h inp = ok (h', fun x => x) ∧
      HasherWF h' ∧ h'.core.domain = h.core.domain ∧
      h'.core.chunk_state.platform = h.core.chunk_state.platform ∧
      hasherBytes h' = hasherBytes h ++ inp.val := by
  obtain ⟨ccnt, hccnt_ok, hccnt_v⟩ := core_count_exact hc h.core hwf.core_wf
  obtain ⟨sl, hsl_ok, hsl_v⟩ := hc.stage_len_exact h.stage hwf.stage_le
  have hsl_cast : (UScalar.cast .U64 sl).val = h.stage.buf.length := by
    rw [UScalar.cast_val_eq, UScalarTy.U64_numBits_eq, hsl_v]
    exact Nat.mod_eq_of_lt (by have := hwf.stage_le; omega)
  obtain ⟨tot, ⟨ht_ok, ht_w⟩, ht_v⟩ := add_u64_both ccnt (UScalar.cast .U64 sl)
    (by rw [hccnt_v, hsl_cast]; have := hwf.total_lt; unfold coreBytes at this;
        rw [List.length_append, hwf.core_wf.data_len] at this; omega)
  have hcount : incremental.Hasher.count h = ok tot := by
    simp only [incremental.Hasher.count, hccnt_ok, incremental.stage.Stage.len, hsl_ok,
               Std.lift, And.intro ht_ok ht_w, bind_ok]
  obtain ⟨rem, h', consumed, hgp_ok, hsplit, hrem_empty, hwf', hdom', hplat', hbytes'⟩ :=
    hc.gather_part_exact h inp none false hwf hroom
  have hcons : consumed = inp.val := by
    have hr := hrem_empty rfl
    rw [hr, List.append_nil] at hsplit
    exact hsplit.symm
  rw [hcons] at hbytes'
  have hgather : incremental.Hasher.gather h inp none = ok (h', fun x => x) := by
    simp only [incremental.Hasher.gather, incremental.Hasher.gather_part, hgp_ok, bind_ok]; rfl
  refine ⟨h', ?_, hwf', hdom', hplat', hbytes'⟩
  simp only [incremental.Hasher.update, incremental.Hasher.update_longer, hcount, bind_ok]
  by_cases h0 : tot = 0#u64
  · simp only [h0, ↓reduceIte]
    have hmax := usize_max_ge
    obtain ⟨c1025, hc1025_ok, hc1025_v⟩ := Checked.succeeds
      (UScalar.add_spec (x := 1024#usize) (y := 1#usize) (by change 1024 + 1 ≤ UScalar.max .Usize; omega))
    have hc1025_w : Std.Usize.wrapping_add 1024#usize 1#usize = c1025 :=
      wrapAdd 1024#usize 1#usize c1025 hc1025_v
    have hc1025_lift : Std.lift (Std.Usize.wrapping_add CHUNK_LEN 1#usize) = ok c1025 := by
      rw [CHUNK_LEN]; exact congrArg ok hc1025_w
    have hpb : PREFETCH_BELOW = ok 65536#usize := by
      obtain ⟨p, hp, hpv⟩ := Checked.succeeds
        (UScalar.mul_spec (x := 64#usize) (y := 1024#usize) (by change 64 * 1024 ≤ UScalar.max .Usize; omega))
      have : p = 65536#usize := UScalar.eq_of_val_eq (by simpa using hpv); subst this
      simp only [PREFETCH_BELOW, hp]
    have hstep_tail : ∀ b : Bool,
        (if b then do
              let p ← inc_api.hasher.ChunkState.platform h.core.chunk_state
              let i6 ← incremental.STAGE_LEN
              prefetch_cold (Slice.len inp) p (Slice.len inp >= i6)
              ok h
            else ok h) = ok h := by
      intro b
      cases b with
      | false => simp only [Bool.false_eq_true, ↓reduceIte]
      | true =>
        simp only [↓reduceIte, inc_api.hasher.ChunkState.platform, hc.chunk_platform_exact,
                   stage_len_eq, prefetch_cold, hc.prefetch_cold_total, bind_ok]
    have hc1025_ok' : CHUNK_LEN + 1#usize = ok c1025 := by rw [CHUNK_LEN]; exact hc1025_ok
    have hstep :
        (do let i1 ← lift (Std.Usize.wrapping_add CHUNK_LEN 1#usize)
            let i2 ← PREFETCH_BELOW
            let b ← core.ops.range.Range.contains core.cmp.PartialOrdUsize
              core.cmp.PartialOrdUsize core.cmp.PartialOrdUsize { start := i1, «end» := i2 } (Slice.len inp)
            if b then do
              let p ← inc_api.hasher.ChunkState.platform h.core.chunk_state
              let i6 ← incremental.STAGE_LEN
              prefetch_cold (Slice.len inp) p (Slice.len inp >= i6)
              ok h
            else ok h) = ok h := by
      simp only [hc1025_lift, hpb,
                 core.ops.range.Range.contains, core.cmp.impls.PartialOrdUsize.le,
                 core.cmp.impls.PartialOrdUsize.lt, bind_ok]
      exact hstep_tail _
    have hboth := And.intro hc1025_ok' hstep
    simp only [hboth, bind_ok, hgather]
  · simp only [h0, ↓reduceIte, bind_ok, hgather]

/-- **Theorem (`IncVerify.update_split_c2sp`):** Multi-call streaming split
    invariance — updating a `Hasher` with `a` then `b` and calling `finalize`
    yields the exact C2SP `Blake3.blake3` digest of `hasherBytes h ++ a ++ b`. -/
theorem update_split_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (a b : S U8) (hwf : HasherWF h)
    (hroom : (hasherBytes h).length + a.val.length + b.val.length < 2 ^ 64) :
    ∃ h1 h2 d,
      incremental.Hasher.update h a = ok (h1, fun x => x) ∧
      incremental.Hasher.update h1 b = ok (h2, fun x => x) ∧
      incremental.Hasher.finalize h2 = ok d ∧
      d.val.map byte = c2spHash h.core.domain.key h.core.domain.flags (hasherBytes h ++ a.val ++ b.val) := by
  obtain ⟨h1, hu1, hwf1, hdom1, _, hb1⟩ := update_c2sp hc h a hwf (by omega)
  obtain ⟨h2, hu2, hwf2, hdom2, _, hb2⟩ := update_c2sp hc h1 b hwf1
    (by rw [hb1, List.length_append]; omega)
  obtain ⟨d, hfin, hd⟩ := finalize_c2sp hc h2 hwf2
  refine ⟨h1, h2, d, hu1, hu2, hfin, ?_⟩
  rw [hd, hdom2, hdom1, hb2, hb1]

/-- **Theorem (`IncVerify.on_this_core_exact`):** `Hasher::on_this_core` pins
    `chunk_state.platform` to `Platform::to_own_core` (`1`) while preserving
    `domain`, well-formedness (`HasherWF`), and all accumulated bytes verbatim. -/
theorem on_this_core_exact [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (hwf : HasherWF h) :
    ∃ h' : incremental.Hasher,
      incremental.Hasher.on_this_core h = ok h' ∧
      HasherWF h' ∧ h'.core.domain = h.core.domain ∧
      h'.core.chunk_state.platform = 1 ∧
      hasherBytes h' = hasherBytes h := by
  refine ⟨{ h with core := { h.core with chunk_state := { h.core.chunk_state with platform := 1 } } },
          ?_, ⟨⟨hwf.core_wf.key_eq, hwf.core_wf.flags_eq, hwf.core_wf.buf_le,
                hwf.core_wf.data_len, hwf.core_wf.total_lt⟩, hwf.stage_le, hwf.total_lt⟩,
          rfl, rfl, rfl⟩
  simp only [incremental.Hasher.on_this_core, inc_api.hasher.ChunkState.platform,
             hc.chunk_platform_exact, platform.Platform.to_own_core,
             hc.platform_to_own_core_exact, hasher.ChunkState.set_platform,
             hc.chunk_set_platform_exact, bind_ok]

/-- **Theorem (`IncVerify.on_this_core_finalize_c2sp`):** Observational transparency
    of `Hasher::on_this_core`: pinning a `Hasher` to the calling core, updating it
    with `a`, and calling `finalize` yields the exact C2SP `Blake3.blake3` digest
    of `hasherBytes h ++ a`. -/
theorem on_this_core_finalize_c2sp [rt : IncRuntime] (hc : IncContract rt)
    (h : incremental.Hasher) (a : S U8) (hwf : HasherWF h)
    (hroom : (hasherBytes h).length + a.val.length < 2 ^ 64) :
    ∃ h0 h1 d,
      incremental.Hasher.on_this_core h = ok h0 ∧
      h0.core.chunk_state.platform = 1 ∧
      incremental.Hasher.update h0 a = ok (h1, fun x => x) ∧
      incremental.Hasher.finalize h1 = ok d ∧
      d.val.map byte = c2spHash h.core.domain.key h.core.domain.flags (hasherBytes h ++ a.val) := by
  obtain ⟨h0, hotc, hwf0, hdom0, hplat0, hb0⟩ := on_this_core_exact hc h hwf
  obtain ⟨h1, hu1, hwf1, hdom1, _, hb1⟩ := update_c2sp hc h0 a hwf0
    (by rw [hb0]; exact hroom)
  obtain ⟨d, hfin, hd⟩ := finalize_c2sp hc h1 hwf1
  refine ⟨h0, h1, d, hotc, hplat0, hu1, hfin, ?_⟩
  rw [hd, hdom1, hdom0, hb1, hb0]

end IncVerify
