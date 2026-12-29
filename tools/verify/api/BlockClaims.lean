import Public

/-! Public statements in C2SP terminology. See `OneBlock.call` for the sequence
    of extracted methods, `OneBlock.C1` for the exact native assumption. -/
open Aeneas Aeneas.Std Result actual_api
namespace OneBlock
variable [host : Runtime] [pending : Pending] [hot : RootCalls]
variable {m : Mode} {k : KeyWords} {f : UInt32}

theorem complete (startup : Ready host) (native : C1 host) (short : Short host) (mode : DomainOf host m k f)
    (own : Bool) (x : S U8) (t : U64) :
    call m own x t = if x.val.length ≤ 64 then ok (root32 k f (bytes x.val) t.val.toUInt64)
      else fail .panic := by
  obtain ⟨p,hp⟩ := startup
  obtain ⟨d,init,keys,flags⟩ := setup_compressor hp mode
  have useCore : (if own then throughput.Compressor.on_this_core ⟨d,p⟩ else ok ⟨d,p⟩) =
      ok ⟨d, if own then platform.Platform.NEON else p⟩ := by
    cases own <;> simp [throughput.Compressor.on_this_core, selected]
  simp only [call,init,bind_ok,useCore]
  by_cases h : x.val.length ≤ 64
  · obtain ⟨y,run,post⟩ := compress_at native short ⟨d, if own then platform.Platform.NEON else p⟩ x t h
    simp only [h,↓reduceIte,run,bind_ok,Hash.as_bytes,post,keys,flags]
  · rw [ite_eq_right h, too_long _ _ _ (by omega), bind_fail]

/-- C2SP section 4.4, including the standard's length bound. -/
theorem xof (startup : Ready host) (native : C1 host) (short : Short host) (mode : DomainOf host m k f)
    (own : Bool) (x : S U8) (t : U64) (h : x.val.length ≤ 64) (ht : t.val < 2^58) :
    64*t.val+32 < 2^64 ∧ call m own x t =
      ok ((Blake3.blake3 k f (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val)) := by
  obtain ⟨bound,eq⟩ := window k f (bytes x.val) t.val (by simpa using h) ht
  exact ⟨bound,by rw [complete startup native short mode,ite_eq_left h,eq]⟩

theorem complete_trunc16 (startup : Ready host) (native : C1 host) (short : Short host) (mode : DomainOf host m k f)
    (own : Bool) (x : S U8) (t : U64) :
    call_trunc16 m own x t = if x.val.length ≤ 64 then ok ((root32 k f (bytes x.val) t.val.toUInt64).take 16)
      else fail .panic := by
  obtain ⟨p,hp⟩ := startup
  obtain ⟨d,init,keys,flags⟩ := setup_compressor hp mode
  have useCore : (if own then throughput.Compressor.on_this_core ⟨d,p⟩ else ok ⟨d,p⟩) =
      ok ⟨d, if own then platform.Platform.NEON else p⟩ := by
    cases own <;> simp [throughput.Compressor.on_this_core, selected]
  simp only [call_trunc16,init,bind_ok,useCore]
  by_cases h : x.val.length ≤ 64
  · obtain ⟨y,run,post⟩ := compress_at_16 native short ⟨d, if own then platform.Platform.NEON else p⟩ x t h
    simp only [h,↓reduceIte,run,bind_ok,post,keys,flags]
  · rw [ite_eq_right h, trunc16_too_long _ _ _ (by omega), bind_fail]

/-- For counters below 2^58, `Compressor::compress_at_16` equals the first 16 bytes
    of C2SP `Blake3.blake3` XOF output at byte offset `64 * t`. -/
theorem xof_trunc16 (startup : Ready host) (native : C1 host) (short : Short host) (mode : DomainOf host m k f)
    (own : Bool) (x : S U8) (t : U64) (h : x.val.length ≤ 64) (ht : t.val < 2^58) :
    64*t.val+32 < 2^64 ∧ call_trunc16 m own x t =
      ok (((Blake3.blake3 k f (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val)).take 16) := by
  obtain ⟨bound,eq⟩ := window k f (bytes x.val) t.val (by simpa using h) ht
  exact ⟨bound,by rw [complete_trunc16 startup native short mode,ite_eq_left h,eq]⟩

/-- The documented XOF equivalence, with no premise on a context-key service. -/
theorem keyed (startup : Ready host) (native : C1 host) (short : Short host) (key : Key) (own : Bool)
    (x : S U8) (t : U64) (h : x.val.length ≤ 64) (ht : t.val < 2^58) :
    call (.Keyed key) own x t = ok ((Blake3.keyed_hash (bytes key.val) (bytes x.val)
      (64*t.val+32)).data.toList.drop (64*t.val)) :=
  (xof startup native short (.keyed key) own x t h ht).2

theorem plain (startup : Ready host) (native : C1 host) (short : Short host) (own : Bool)
    (x : S U8) (t : U64) (h : x.val.length ≤ 64) (ht : t.val < 2^58) :
    call .Plain own x t = ok ((Blake3.hash (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val)) :=
  (xof startup native short .plain own x t h ht).2

theorem prepared (startup : Ready host) (native : C1 host) (short : Short host) (key : ContextKey) (own : Bool)
    (x : S U8) (t : U64) (h : x.val.length ≤ 64) (ht : t.val < 2^58) :
    call (.DeriveKeyWith key) own x t = ok ((Blake3.blake3 (Blake3.wordsLE (bytes key.val) 0 8)
      Blake3.DERIVE_KEY_MATERIAL (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val)) :=
  (xof startup native short (.prepared key) own x t h ht).2

/-- Full derive_key depends on the separate first phase, for this context.
    `Entry` discharges these two premises using the actual tree walk. -/
theorem derive (startup : Ready host) (native : C1 host) (short : Short host) (ctx : Str) (key : ContextKey)
    (obtained : throughput.context_key ctx = ok key)
    (firstPhase : bytes key.val = Blake3.blake3 Blake3.IV Blake3.DERIVE_KEY_CONTEXT (bytes ctx.val) 32)
    (own : Bool) (x : S U8) (t : U64) (h : x.val.length ≤ 64) (ht : t.val < 2^58) :
    call (.DeriveKey ctx) own x t = ok ((Blake3.derive_key (bytes ctx.val) (bytes x.val)
      (64*t.val+32)).data.toList.drop (64*t.val)) := by
  rw [Blake3.derive_key, ← firstPhase]
  exact (xof startup native short (.context ctx key obtained) own x t h ht).2

omit host pending hot in
/-- Initialized detection, C1, and Short are simultaneously satisfiable on every
    platform. No assumption on context derivation. -/
theorem instance_exists (p : platform.Platform) :
    ∃ r : Runtime, @platform.Platform.detect r = ok p ∧ Ready r ∧ C1 r ∧ Short r := by
  let mkOut (n : Usize) (x : S U8) (t : U64) (cv : CV) (rf : U8) (h : n = 16#usize ∨ n = 32#usize) :
      Std.Array U8 n :=
    let ws := (Blake3.first8 (Blake3.BLAKE3_COMPRESS (words cv)
      (Blake3.wordsLE (bytes x.val) 0 16) t.val.toUInt64 (bytes x.val).size.toUInt32
      rf.val.toUInt32)).toList
    let bs := (Blake3.bytesLE ws).data.toList.take n.val
    .from (bs.map fun b => (⟨b.toBitVec⟩ : U8)) (by
      have hlen : (Blake3.bytesLE ws).data.toList.length = 32 := by
        change (ws.flatMap octets).length = 32
        rw [encodedLength]
        exact congrArg (4 * ·) Vector.length_toList
      rw [List.length_map, List.length_take, hlen]
      rcases h with rfl | rfl <;> rfl)
  let r : Runtime := { exampleHost p with
    short := fun n x t cv rf =>
      if h : n = 16#usize ∨ n = 32#usize then ok (mkOut n x t cv rf h) else fail .panic }
  refine ⟨r, (consistent p).2, ⟨p, (consistent p).2⟩, (consistent p).1, ?_⟩
  intro n x t cv f w _
  refine ⟨mkOut n x t cv (root f) w, ?_, ?_⟩
  · change (if h : n = 16#usize ∨ n = 32#usize then ok (mkOut n x t cv (root f) h) else fail .panic) = _
    simp only [w, ↓reduceDIte]
  · simp only [mkOut, Std.Array.from_val, List.map_map, Function.comp_def, root32, flags]
    have idb : (fun b : UInt8 => byte (⟨b.toBitVec⟩ : U8)) = id := by funext b; rfl
    rw [idb, List.map_id]
end OneBlock
