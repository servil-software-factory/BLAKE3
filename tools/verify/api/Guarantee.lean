import Walk.Model
import BlockClaims
import Tweak
import Dispatch
import Root.Join
import Hot
import Entry
import Short
import Started

/-! Lean-kernel-checked end-to-end public-API contract and explicit assumption ledger
    for `blake3-servil-core`'s AArch64 entry suite (`tools/verify/api/check.py`,
    142 claims). The other 13 API proof suites carry suite-local `Runtime`/`Host`
    contracts checked independently under `tools/verify/api/run.py --suite all`.

    Every assumption required by the top-level theorems in this file lives
    explicitly in one of the four typed `Prop` structures below, checked
    directly by Lean's kernel (`leanchecker` + `leanchecker-paranoid`, axioms
    restricted to `[propext, Classical.choice, Quot.sound]`):

    1. `CallerObligation` — the crate's stated caller contract (`initialize()` ran).
    2. `StdAxioms`        — standard-library `AtomicBool` load/store reply hypotheses.
    3. `MachineChecked`   — the 8 kernel/shim premises checkable against
                            compiled release machine code under `run.py --arm-chunk`.
    4. `OpenAssumptions`  — the 1 remaining open kernel/dispatch premise (`Walk.Batches`)
                            not yet mechanically discharged from compiled release machine code.

    Any new assumption introduced anywhere in the sub-theorems invoked here
    fails to typecheck unless explicitly declared in one of these four structures.
-/
open Aeneas Aeneas.Std Result actual_api actual_api.throughput OneBlock Walk Checked
open tree.PlatformKernels.Insts
namespace Guarantee

/-- Caller obligation stated by the crate contract: `initialize()` ran once and
    published a valid platform before hashing. (`Launch.short` and `full_launch`
    derive this directly from `initialize()` without assuming it.) -/
structure CallerObligation (host : Runtime) : Prop where
  ready : OneBlock.Ready host

/-- Standard-library atomic reply assumption for the SME2 turn flag. -/
structure StdAxioms (hot : RootCalls) : Prop where
  flag : HashAll.Flag hot

/-- Premises mechanically discharged against compiled release machine code in the
    same `run.py --arm-chunk` run (`C1`, `C1u`, `ChunkKernel.Calls false`,
    `ChunkKernel.Calls true`, `OneBlock.Short`, `HashAll.Pairs`, `Serial.Prefetch`,
    and `Tweak.Groups`: all packed-tweak Rust dispatch is proved inside Lean in
    `TweakDispatch.lean`, while `tweak_leaf.py` checks the 32 compiled leaf FFI
    shims in a separate probe build and inductively proves all 10 release-archive
    packed-tweak kernels across all valid Rust `isize::MAX`-bounded slice group
    counts, bridging Lean's `Slice.len <= usize::MAX` element bound to the native
    ABI via Rust's slice-byte validity invariant). -/
structure MachineChecked (host : Runtime) (hot : RootCalls) (tweak : TweakGroups) : Prop where
  c1 : OneBlock.C1 host
  c1u : Top.C1u host
  chunk_ordinary : ChunkKernel.Calls hot false
  chunk_unrolled : ChunkKernel.Calls hot true
  short_le32 : OneBlock.Short host
  pairs : HashAll.Pairs hot
  prefetch : Serial.Prefetch host
  tweak_groups : Tweak.Groups tweak

/-- Remaining open kernel/dispatch assumption not yet mechanically discharged from
    compiled release machine code (`Walk.Batches`). -/
structure OpenAssumptions (host : Runtime) (pending : Pending) (hot : RootCalls) : Prop where
  batches : ∀ (k : Backend.K) (stop : Nat),
    Batches (@Blake3_servil_coreTreeKernels host pending hot) k (Backend.width k.platform) (Backend.domain k) stop

/-- Derive `Serial.Lower` mechanically inside Lean from the four assumption records. -/
theorem toLower {host : Runtime} {pending : Pending} {hot : RootCalls} {tweak : TweakGroups}
    (hc : CallerObligation host) (hs : StdAxioms hot) (hm : MachineChecked host hot tweak)
    (ho : OpenAssumptions host pending hot) :
    Serial.Lower host pending hot :=
  ⟨hc.ready, HashAll.available hot hs.flag, hm.c1, hm.chunk_ordinary, ho.batches⟩

/-- Derive `HashAll.Inputs` mechanically inside Lean from the four assumption records. -/
theorem toInputs {host : Runtime} {pending : Pending} {hot : RootCalls} {tweak : TweakGroups}
    (hc : CallerObligation host) (hs : StdAxioms hot) (hm : MachineChecked host hot tweak)
    (ho : OpenAssumptions host pending hot) :
    HashAll.Inputs host pending hot :=
  ⟨hc.ready, hm.chunk_unrolled, hm.pairs, hm.c1u, HashAll.available hot hs.flag, hm.c1, ho.batches⟩

private theorem root32_or_idemp (k : KeyWords) (f : U8) (b : ByteArray) (t : UInt64) :
    root32 k (OneBlock.root f).val.toUInt32 b t = root32 k f.val.toUInt32 b t := by
  unfold root32
  rw [OneBlock.flags]
  have h : (f.val.toUInt32 ||| Blake3.CHUNK_START ||| Blake3.CHUNK_END ||| Blake3.ROOT) |||
      Blake3.CHUNK_START ||| Blake3.CHUNK_END ||| Blake3.ROOT =
      f.val.toUInt32 ||| Blake3.CHUNK_START ||| Blake3.CHUNK_END ||| Blake3.ROOT := by
    apply UInt32.eq_of_toBitVec_eq
    ext i
    simp only [UInt32.toBitVec_or, BitVec.getElem_or]
    cases (f.val.toUInt32.toBitVec[i]) <;>
      cases (Blake3.CHUNK_START.toBitVec[i]) <;>
      cases (Blake3.CHUNK_END.toBitVec[i]) <;>
      cases (Blake3.ROOT.toBitVec[i]) <;> rfl
  rw [h]

private def shortModel (n : Usize) (x : S U8) (t : U64) (cv : CV) (rf : U8) : Result (Std.Array U8 n) :=
  if h : (n = 16#usize ∨ n = 32#usize) then
    let raw := (root32 (words cv) rf.val.toUInt32 (bytes x.val) t.val.toUInt64).take n.val
    let us : List U8 := raw.map fun b => ⟨b.toBitVec⟩
    ok (.from us (by
      have hlen : (root32 (words cv) rf.val.toUInt32 (bytes x.val) t.val.toUInt64).length = 32 := by
        simp [root32, Blake3.bytesLE]
      have hn : n.val ≤ 32 := by
        rcases h with rfl | rfl <;> decide
      simp [us, raw, List.length_map, List.length_take, hlen, hn]))
  else
    fail .panic

private theorem shortModel_spec (h : Runtime) :
    OneBlock.Short { h with short := shortModel } := by
  intro n x t cv f hn _
  simp only [shortModel, hn, ↓reduceDIte]
  refine ⟨_, rfl, ?_⟩
  simp only [Std.Array.from_val, List.map_map, root32_or_idemp]
  have id_byte : (Walk.byte ∘ fun b : UInt8 => (⟨b.toBitVec⟩ : U8)) = id := by
    funext b; cases b; rfl
  rw [id_byte, List.map_id]

/-- Joint consistency (non-vacuity) proof inside Lean: for every platform, all four
    assumption structures hold simultaneously on a concrete model. -/
theorem assumptions_consistent (p : platform.Platform) :
    ∃ host pending hot tweak,
      @platform.Platform.detect host = ok p ∧
      CallerObligation host ∧
      StdAxioms hot ∧
      MachineChecked host hot tweak ∧
      OpenAssumptions host pending hot := by
  obtain ⟨g, hgroups⟩ := Tweak.realized
  obtain ⟨h0, det0, c1, c1u⟩ := Top.compatible p
  let r' : RootCalls := {
    chunk _ ptr blocks last n cv t f first finish _ :=
      ok (ChunkKernel.compress ptr blocks last n cv t f first finish)
    pair x cv t f :=
      let d : Walk.Domain := ⟨words cv, f.val.toUInt32⟩
      ok (pairBytes (chunk d x t.val 0).cv (chunk d x t.val 1).cv)
    load _ _ := ok false
    store _ _ _ := ok () }
  let h' : Runtime := { h0 with short := shortModel, prefetch := fun _ _ _ => ok () }
  have det' : @platform.Platform.detect h' = ok p := det0
  have c1' : OneBlock.C1 h' := c1
  have c1u' : Top.C1u h' := c1u
  have ord' : ChunkKernel.Calls r' false := by rw [ChunkKernel.calls_iff]; intros; rfl
  have unr' : ChunkKernel.Calls r' true := by rw [ChunkKernel.calls_iff]; intros; rfl
  have flag' : HashAll.Flag r' := ⟨fun _ _ => ⟨false, rfl⟩, fun _ _ _ => rfl⟩
  have pairs' : HashAll.Pairs r' := by unfold HashAll.Pairs; intros; rfl
  exact ⟨h', Backend.exampleRows, r', g, det',
    ⟨p, det'⟩,
    ⟨flag'⟩,
    ⟨c1', c1u', ord', unr', shortModel_spec h0, pairs', (fun _ _ _ => rfl), hgroups⟩,
    ⟨Backend.witness h' r'⟩⟩

/-- Public invariants proved with ZERO assumptions (neither caller obligations,
    nor standard-library axioms, nor machine-code checks, nor open kernel premises). -/
theorem zero_assumption_invariants [pending : Pending] [hot : RootCalls] [g : TweakGroups] :
    (∀ (r : Runtime) (hi lo : U8) (x : Input),
      (lo = 0#u8 ∨ lo = 1#u8) →
      r.startup.read ⟨0#u16⟩ .Relaxed = ok (Launch.slot hi lo) →
      @convenience.hash r pending hot x = fail .panic) ∧
    (∀ x : U64, 1024 < x.val → ∃ left, throughput.left_len x = ok left ∧ Split.Correct x.val left.val) ∧
    (∀ x : U64, x.val ≤ 1024 → throughput.left_len x = fail .assertionFailure) ∧
    (∀ (host : Runtime) (s : Compressor) (x : S U8) (t : U64),
      x.val.length > 64 → @Compressor.compress_at host s x t = fail .panic) ∧
    (∀ (host : Runtime) (s : Compressor) (x : S U8) (t : U64),
      x.val.length > 64 → @Compressor.compress_at_16 host s x t = fail .panic) ∧
    (∀ (host : Runtime) {n : Usize} (xs : Tweak.Inputs n) (ts : S U64) (cv : CV) (f : U8)
      (ys : Tweak.Outputs) (p : platform.Platform),
      ¬ Tweak.Width n → @ffi_packed.compress_many_at_on host g n 16#usize xs ts cv f ys p = fail .assertionFailure) :=
  ⟨fun r hi lo x unpub read => Launch.too_early r hi lo x unpub read,
   fun x h => Split.left_len x h,
   Split.refused.1,
   fun host s x t h => @OneBlock.too_long host s x t h,
   fun host s x t h => @OneBlock.trunc16_too_long host s x t h,
   fun host {_} xs ts cv f ys p bad => let _ := host; Tweak.bad_width xs ts cv f ys p bad⟩

/-- Public API guarantees backed strictly by `MachineChecked` (discharged against
    compiled release machine code under `run.py --arm-chunk`) — ZERO `CallerObligation`,
    ZERO `OpenAssumptions`, and ZERO `StdAxioms`. Covers cold `initialize()` through
    1 KiB hashing, 2 KiB `TreeHasher::hash`, and `Compressor::compress_at` /
    `compress_at_16` across all 64-bit counters. -/
theorem machine_checked_api [host : Runtime] [pending : Pending] [hot : RootCalls] [g : TweakGroups]
    (hm : MachineChecked host hot g) :
    -- 1. Cold `initialize()` -> `convenience::hash` & `hash_with` (0..=1024 B), no `CallerObligation` needed
    (∀ (r : Runtime) (before now : U8) (checks : Result (platform.Platform × Usize)) (seen : U16) (x : Input),
      x.val.length ≤ 1024 →
      Launch.invoke r before now checks seen (fun h => @convenience.hash h pending hot x) =
        Launch.expected now checks seen (Blake3.hash (bytes x.val) 32).data.toList ∧
      ∀ m : Mode,
        Launch.invoke r before now checks seen (fun h => @convenience.hash_with h pending hot m x) =
          Launch.expected now checks seen (Entry.output m x)) ∧
    -- 2. `TreeHasher::hash` (0..=2048 B: one-chunk unrolled + two-chunk `k2`/`kn2`+`c1u` pair)
    (∀ (s : TreeHasher) (x : Input), x.val.length ≤ 2048 →
      ∃ out, s.hash x = ok out ∧ out.val.map byte =
        (Blake3.blake3 (words s.domain.key) s.domain.flags.val.toUInt32 (bytes x.val) 32).data.toList) ∧
    -- 3. `Compressor::compress_at` (0..=64 B, every u64 counter)
    (∀ (s : Compressor) (x : S U8) (t : U64), x.val.length ≤ 64 →
      ∃ out, s.compress_at x t = ok out ∧
        out.val.map byte = root32 (words s.domain.key) s.domain.flags.val.toUInt32 (bytes x.val) t.val.toUInt64) ∧
    -- 4. `Compressor::compress_at_16` (0..=64 B, every u64 counter)
    (∀ (s : Compressor) (x : S U8) (t : U64), x.val.length ≤ 64 →
      ∃ out, s.compress_at_16 x t = ok out ∧
        out.val.map byte = (root32 (words s.domain.key) s.domain.flags.val.toUInt32 (bytes x.val) t.val.toUInt64).take 16) :=
  ⟨fun r before now checks seen x small => Launch.short r before now checks seen hm.chunk_ordinary x small,
   fun s x le => by
     by_cases small : x.val.length ≤ 1024
     · exact HashAll.one hm.chunk_unrolled s x small
     · exact HashAll.two hm.pairs hm.c1u s x (by omega) le,
   fun s x t h => OneBlock.compress_at hm.c1 hm.short_le32 s x t h,
   fun s x t h => OneBlock.compress_at_16 hm.c1 hm.short_le32 s x t h⟩

/-- Arbitrary-length `Compressor::compress_many_at<N, 16/32>` guarantee backed
    strictly by `StdAxioms` (SME2 turn atomic) and `MachineChecked` (`--arm-chunk`) —
    ZERO `CallerObligation` and ZERO `OpenAssumptions`. Every Rust dispatch path
    (`hash_packed_tweak_groups`, `hash_packed_tweak_neon`, `hash_packed_tweak_after`,
    `run_packed_aarch64`) is proved directly in Lean (`TweakDispatch.lean`). -/
theorem machine_checked_tweak [host : Runtime] [hot : RootCalls] [g : TweakGroups]
    (hs : StdAxioms hot) (hm : MachineChecked host hot g) :
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs),
      Tweak.Width n → xs.val.length = ys.val.length → ts.val.length = ys.val.length →
      ∃ zs, s.compress_many_at xs ts ys = ok zs ∧ zs.val.length = xs.val.length ∧
        Tweak.Prefix xs ts s.domain.key s.domain.flags zs xs.val.length) ∧
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs),
      Tweak.Width n → (xs.val.length ≠ ys.val.length ∨ ts.val.length ≠ ys.val.length) →
      s.compress_many_at xs ts ys = fail .panic) ∧
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs32),
      Tweak.Width n → xs.val.length = ys.val.length → ts.val.length = ys.val.length →
      ∃ zs, s.compress_many_at xs ts ys = ok zs ∧ zs.val.length = xs.val.length ∧
        ∀ i : Nat, i < xs.val.length → ∃ x t y,
          xs.val[i]? = some x ∧ ts.val[i]? = some t ∧ zs.val[i]? = some y ∧
          y.val.map byte = root32 (words s.domain.key) s.domain.flags.val.toUInt32 (bytes x.val) t.val.toUInt64) ∧
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs32),
      Tweak.Width n → (xs.val.length ≠ ys.val.length ∨ ts.val.length ≠ ys.val.length) →
      s.compress_many_at xs ts ys = fail .panic) := by
  have havail := HashAll.available hot hs.flag
  exact
    ⟨fun {_} s xs ts ys hw nx nt => Tweak.many havail hm.c1 hm.short_le32 hm.tweak_groups s xs ts ys hw nx nt,
     fun {_} s xs ts ys hw bad => Tweak.mismatch havail s xs ts ys hw bad,
     fun {_} s xs ts ys hw nx nt => Tweak.many32 havail hm.c1 hm.short_le32 hm.tweak_groups s xs ts ys hw nx nt,
     fun {_} s xs ts ys hw bad => Tweak.mismatch32 havail s xs ts ys hw bad⟩

/-- Public API guarantees backed strictly by `CallerObligation` (`initialize()` ran)
    and `MachineChecked` (discharged by `--arm-chunk`) — ZERO `OpenAssumptions` and
    ZERO `StdAxioms`. Covers 0..=1024 B convenience calls (all 4 modes) and 0..=64 B
    `Compressor` XOF windows across all counters `< 2^58`. -/
theorem machine_checked_api_after_init [host : Runtime] [pending : Pending] [hot : RootCalls] [g : TweakGroups]
    (hc : CallerObligation host) (hm : MachineChecked host hot g) :
    (∀ (x : Input), x.val.length ≤ 1024 →
      ∃ v, convenience.hash x = ok v ∧ convenience.hash_with .Plain x = ok v ∧
        v.val.map byte = (Blake3.hash (bytes x.val) 32).data.toList) ∧
    (∀ (k : Key) (x : Input), x.val.length ≤ 1024 →
      ∃ v, convenience.hash_with (.Keyed k) x = ok v ∧
        v.val.map byte = (Blake3.keyed_hash (bytes k.val) (bytes x.val) 32).data.toList) ∧
    (∀ (ctx : Str), ctx.val.length ≤ 1024 →
      ∃ ck, ContextKey.new ctx = ok ck ∧
        bytes ck.val = Blake3.blake3 Blake3.IV Blake3.DERIVE_KEY_CONTEXT (bytes ctx.val) 32 ∧
        ∀ x : Input, x.val.length ≤ 1024 → ∃ v,
          convenience.hash_with (.DeriveKey ck) x = ok v ∧
          v.val.map byte = (Blake3.derive_key (bytes ctx.val) (bytes x.val) 32).data.toList) ∧
    (∀ (own : Bool) (x : S U8) (t : U64), x.val.length ≤ 64 → t.val < 2^58 →
      OneBlock.call .Plain own x t = ok ((Blake3.hash (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val))) ∧
    (∀ (k : Key) (own : Bool) (x : S U8) (t : U64), x.val.length ≤ 64 → t.val < 2^58 →
      OneBlock.call (.Keyed k) own x t =
        ok ((Blake3.keyed_hash (bytes k.val) (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val))) ∧
    (∀ (ck : ContextKey) (own : Bool) (x : S U8) (t : U64), x.val.length ≤ 64 → t.val < 2^58 →
      OneBlock.call (.DeriveKey ck) own x t =
        ok ((Blake3.blake3 (Blake3.wordsLE (bytes ck.val) 0 8) Blake3.DERIVE_KEY_MATERIAL
          (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val))) :=
  ⟨fun x small => Serial.plain_short hc.ready hm.chunk_ordinary x small,
   fun k x small => Serial.keyed_short hc.ready hm.chunk_ordinary k x small,
   fun ctx fits => Serial.derive_short hc.ready hm.chunk_ordinary ctx fits,
   fun own x t h ht => OneBlock.plain hc.ready hm.c1 hm.short_le32 own x t h ht,
   fun k own x t h ht => OneBlock.keyed hc.ready hm.c1 hm.short_le32 k own x t h ht,
   fun ck own x t h ht => OneBlock.derive hc.ready hm.c1 hm.short_le32 ck own x t h ht⟩

/-- Full arbitrary-length public API contract for the AArch64 entry suite, explicitly
    parameterized by the four typed assumption records (`CallerObligation`, `StdAxioms`,
    `MachineChecked`, and `OpenAssumptions`). -/
theorem full_public_api [host : Runtime] [pending : Pending] [hot : RootCalls] [g : TweakGroups]
    (hc : CallerObligation host) (hs : StdAxioms hot) (hm : MachineChecked host hot g)
    (ho : OpenAssumptions host pending hot) :
    -- 1. `convenience::hash` (all lengths)
    (∀ x : Input, ∃ v, convenience.hash x = ok v ∧ convenience.hash_with .Plain x = ok v ∧
      v.val.map byte = (Blake3.hash (bytes x.val) 32).data.toList) ∧
    -- 2. `convenience::hash_with` (all 3 modes, all lengths)
    (∀ (m : Mode) (x : Input), ∃ v, convenience.hash_with m x = ok v ∧ v.val.map byte = Entry.output m x) ∧
    -- 3. `ContextKey::new` (all UTF-8 context strings, all lengths)
    (∀ ctx : Str, ∃ ck, ContextKey.new ctx = ok ck ∧
      bytes ck.val = Blake3.blake3 Blake3.IV Blake3.DERIVE_KEY_CONTEXT (bytes ctx.val) 32) ∧
    -- 4. `TreeHasher::new` (+ optional `on_this_core`) + `hash` == `convenience::hash_with` == C2SP (all lengths)
    (∀ (m : Mode) (own : Bool), ∃ s, Entry.prepare m own = ok s ∧ (own = true → s.platform = .NEON) ∧
      ∀ x : Input, ∃ v, s.hash x = ok v ∧ convenience.hash_with m x = ok v ∧
        Hash.as_bytes v = ok v ∧ v.val.map byte = Entry.output m x) ∧
    -- 5. Single `ContextKey::new` & `TreeHasher` matches C2SP `Blake3.derive_key` for all inputs
    (∀ (ctx : Str) (own : Bool), ∃ ck s, ContextKey.new ctx = ok ck ∧
      bytes ck.val = Blake3.blake3 Blake3.IV Blake3.DERIVE_KEY_CONTEXT (bytes ctx.val) 32 ∧
      Entry.prepare (.DeriveKey ck) own = ok s ∧
      ∀ x : Input, ∃ v, s.hash x = ok v ∧ convenience.hash_with (.DeriveKey ck) x = ok v ∧
        v.val.map byte = (Blake3.derive_key (bytes ctx.val) (bytes x.val) 32).data.toList) ∧
    -- 6. `ContextKey::new` + `Compressor::compress_at` XOF window (all `t < 2^58`)
    (∀ (ctx : Str) (own : Bool) (x : Input) (t : U64), x.val.length ≤ 64 → t.val < 2^58 →
      ∃ ck, ContextKey.new ctx = ok ck ∧
        OneBlock.call (.DeriveKey ck) own x t =
          ok ((Blake3.derive_key (bytes ctx.val) (bytes x.val) (64*t.val+32)).data.toList.drop (64*t.val))) ∧
    -- 7. `Compressor::compress_many_at<N, 16>` (exact 16-byte C2SP root prefix + XOF window + mismatch panic)
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs),
      Tweak.Width n → xs.val.length = ys.val.length → ts.val.length = ys.val.length →
      ∃ zs, s.compress_many_at xs ts ys = ok zs ∧ zs.val.length = xs.val.length ∧
        Tweak.Prefix xs ts s.domain.key s.domain.flags zs xs.val.length) ∧
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs),
      Tweak.Width n → (xs.val.length ≠ ys.val.length ∨ ts.val.length ≠ ys.val.length) →
      s.compress_many_at xs ts ys = fail .panic) ∧
    -- 8. `Compressor::compress_many_at<N, 32>` (exact 32-byte C2SP root + XOF window + mismatch panic)
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs32),
      Tweak.Width n → xs.val.length = ys.val.length → ts.val.length = ys.val.length →
      ∃ zs, s.compress_many_at xs ts ys = ok zs ∧ zs.val.length = xs.val.length ∧
        ∀ i : Nat, i < xs.val.length → ∃ x t y,
          xs.val[i]? = some x ∧ ts.val[i]? = some t ∧ zs.val[i]? = some y ∧
          y.val.map byte = root32 (words s.domain.key) s.domain.flags.val.toUInt32 (bytes x.val) t.val.toUInt64) ∧
    (∀ {n : Usize} (s : Compressor) (xs : Tweak.Inputs n) (ts : S U64) (ys : Tweak.Outputs32),
      Tweak.Width n → (xs.val.length ≠ ys.val.length ∨ ts.val.length ≠ ys.val.length) →
      s.compress_many_at xs ts ys = fail .panic) := by
  have hlower := toLower hc hs hm ho
  have hinputs := toInputs hc hs hm ho
  have havail := HashAll.available hot hs.flag
  exact
    ⟨fun x => Entry.plain hlower hm.prefetch x,
     fun m x => Entry.hash_with hlower hm.prefetch m x,
     fun ctx => Entry.context hlower ctx,
     fun m own => Entry.equivalent hlower hm.prefetch hinputs m own,
     fun ctx own => Entry.derive hlower hm.prefetch hinputs ctx own,
     fun ctx own x t h ht => Entry.window hlower hm.short_le32 ctx own x t h ht,
     fun {_} s xs ts ys hw nx nt => Tweak.many havail hm.c1 hm.short_le32 hm.tweak_groups s xs ts ys hw nx nt,
     fun {_} s xs ts ys hw bad => Tweak.mismatch havail s xs ts ys hw bad,
     fun {_} s xs ts ys hw nx nt => Tweak.many32 havail hm.c1 hm.short_le32 hm.tweak_groups s xs ts ys hw nx nt,
     fun {_} s xs ts ys hw bad => Tweak.mismatch32 havail s xs ts ys hw bad⟩

/-- End-to-end startup through arbitrary-length `convenience::hash` and `hash_with`,
    discharging `CallerObligation` directly from `initialize()`. -/
theorem full_launch [pending : Pending] [hot : RootCalls] [g : TweakGroups]
    (r : Runtime) (before now : U8) (checks : Result (platform.Platform × Usize)) (seen : U16)
    (hs : StdAxioms hot)
    (hm : ∀ p, MachineChecked (Launch.after r now p) hot g)
    (ho : ∀ p, OpenAssumptions (Launch.after r now p) pending hot)
    (x : Input) :
    Launch.invoke r before now checks seen (fun h => @convenience.hash h pending hot x) =
      Launch.expected now checks seen (Blake3.hash (bytes x.val) 32).data.toList ∧
    ∀ m : Mode, Launch.invoke r before now checks seen (fun h => @convenience.hash_with h pending hot m x) =
      Launch.expected now checks seen (Entry.output m x) :=
  Launch.long r before now checks seen
    (fun p hready => toLower ⟨hready⟩ hs (hm p) (ho p))
    (fun p => (hm p).prefetch)
    x

end Guarantee
