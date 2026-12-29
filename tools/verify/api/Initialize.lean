import Short

/-! Observe one uncontended call to `initialize`, one concurrent call while
    `INITIALIZING` is set, and a post-init reuse call. All transitions live in
    the single `DETECTED` atomic word (`0 -> 1 -> tag p`). -/
open Aeneas Aeneas.Std Result ControlFlow actual_api OneBlock Checked
namespace Launch

/-- One step of `platform::try_begin_init`: when low byte is `0`, it tries to
    CAS `slot hi 0 -> slot hi 1` (`AcqRel`, `Acquire`); low byte `1` returns
    `ConcurrentInit`; low byte `>= 3` returns `AlreadyInitialized`. -/
theorem begin_step (h : Runtime) (hi : U8) :
    @platform.try_begin_init_loop.body h ⟨0#u16⟩ (slot hi 0#u8) = (do
      let r ← h.startup.record ⟨0#u16⟩ (slot hi 0#u8) (slot hi 1#u8) .AcqRel .Acquire
      match r with
      | .Ok _ => ok (done .Claimed)
      | .Err now => ok (cont now)) := by
  have hnotinit : platform.is_initialized_word (slot hi 0#u8) = ok false := by
    simp [platform.is_initialized_word, platform.MIN_PLATFORM_CODE, low, Std.lift]
  have hinit1 : platform.INITIALIZING = 1#u8 := by unfold platform.INITIALIZING; rfl
  simp only [platform.try_begin_init_loop.body, hnotinit, bind_ok, Bool.false_eq_true, ↓reduceIte,
    Std.lift, low, bne_self_eq_false, hinit1, replace,
    core.sync.atomic.AtomicU16Align2U16.compare_exchange_weak]
  congr 1

/-- Even a failed CAS gives the next loop iteration exactly its observed word. -/
theorem record_step (h : Runtime) (hi old : U8) (p : Platform) :
    @platform.Platform.record_loop.body h ⟨0#u16⟩ p (slot hi old) = (do
      let r ← h.startup.record ⟨0#u16⟩ (slot hi old) (slot hi (tag p)) .Release .Relaxed
      match r with
      | .Ok _ => ok (done ())
      | .Err now => ok (cont now)) := by
  have code : UScalar.cast .U8 (platform.Platform.read_discriminant p) = tag p := (tags p).1
  simp only [platform.Platform.record_loop.body,Std.lift,code,replace,bind_ok,
    core.sync.atomic.AtomicU16Align2U16.compare_exchange_weak]
  congr 1

/-- A candidate published word must be accepted by the actual code.
    A wrong claim CAS, wrong publish CAS, or unexpected ordering fails here. -/
abbrev cold (before now : U8) (claim : Result Unit) (checks : Result (Platform × Usize))
    (candidate : U16) : Startup where
  read _ o := match o with
    | .Acquire => ok (slot before 0#u8)
    | .Relaxed => ok (slot now 1#u8)
    | _ => fail .panic
  record _ x y a b := match a,b with
    | .AcqRel,.Acquire =>
        if x = slot before 0#u8 ∧ y = slot before 1#u8 then (do claim; ok (.Ok x)) else fail .panic
    | .Release,.Relaxed =>
        if x = slot now 1#u8 ∧ y = candidate then ok (.Ok x) else fail .assertionFailure
    | _,_ => fail .panic
  checks := checks
  stop := fail .panic

private theorem record (r : Runtime) (before now : U8) (claim : Result Unit)
    (checks : Result (Platform × Usize)) (v : U16) (p : Platform) :
    @platform.Platform.record {r with startup := cold before now claim checks v} p =
      if slot now (tag p) = v then ok () else fail .assertionFailure := by
  simp only [platform.Platform.record,initial,core.sync.atomic.AtomicU16Align2U16.load,bind_ok]
  unfold platform.Platform.record_loop
  rw [loop.eq_1]
  simp only [record_step,cold,true_and]
  split <;> simp only [bind_ok,bind_fail]

private theorem return_unit (x : Result Unit) : (do x; ok ()) = x := Std.bind_pure x

/-- The monitor observes the `0 -> INITIALIZING` claim before `run_checks`,
    and `Platform::record` publishes `slot now (tag result.1)` after `run_checks`. -/
theorem first (r : Runtime) (before now : U8) (claim : Result Unit)
    (checks : Result (Platform × Usize)) (v : U16) :
    @«initialize» {r with startup := cold before now claim checks v} = (do
      claim
      let result ← checks
      if slot now (tag result.1) = v then ok () else fail .assertionFailure) := by
  let h := {r with startup := cold before now claim checks v}
  have acquire : @platform.is_initialized h = ok false := by
    rw [inspected h before 0#u8 rfl]; rfl'
  have enter : h.startup.record ⟨0#u16⟩ (slot before 0#u8) (slot before 1#u8) .AcqRel .Acquire =
      (do claim; ok (.Ok (slot before 0#u8))) := by
    change (if slot before 0#u8 = slot before 0#u8 ∧ slot before 1#u8 = slot before 1#u8
            then (do claim; ok _) else fail .panic) = _
    rw [ite_eq_left ⟨rfl,rfl⟩]
  have hread : h.startup.read ⟨0#u16⟩ .Acquire = ok (slot before 0#u8) := rfl
  have claimStep : @platform.try_begin_init h = (do claim; ok platform.InitClaim.Claimed) := by
    simp only [platform.try_begin_init,initial,core.sync.atomic.AtomicU16Align2U16.load,hread,bind_ok]
    unfold platform.try_begin_init_loop
    rw [loop.eq_1]
    simp only [begin_step,enter,Std.bind_assoc,bind_ok]
  have ck : @self_test.run_checks h = checks := rfl
  change @«initialize» h = _
  simp only [«initialize»,self_test.ensure,acquire,bind_ok,Bool.false_eq_true,↓reduceIte,
    self_test.ensure_slow,claimStep,Std.bind_assoc]
  apply congrArg (Std.bind claim)
  funext _
  simp only [self_test.run,ck,Std.bind_assoc]
  apply congrArg (Std.bind checks)
  funext result
  obtain ⟨p,n⟩ := result
  simp only [uncurry_apply_pair,h,record,core.mem.forget]
  split <;> simp only [bind_ok,bind_fail]

/-- A concurrent `initialize()` observing `INITIALIZING` (`1`) in `DETECTED`'s
    low byte immediately invokes `fail_stop()` without running `run_checks`. -/
theorem concurrent (r : Runtime) (hi : U8) (e : Error) :
    @«initialize» {r with startup := {
      read := fun _ _ => ok (slot hi 1#u8)
      record := fun _ _ _ _ _ => fail .assertionFailure
      checks := fail .assertionFailure
      stop := fail e }} = fail e := by
  let st : Startup := {
    read := fun _ _ => ok (slot hi 1#u8)
    record := fun _ _ _ _ _ => fail .assertionFailure
    checks := fail .assertionFailure
    stop := fail e }
  let h := {r with startup := st}
  have acquire : @platform.is_initialized h = ok false := by
    rw [inspected h hi 1#u8 rfl]; rfl'
  have hread : h.startup.read ⟨0#u16⟩ .Acquire = ok (slot hi 1#u8) := rfl
  have hnotinit : platform.is_initialized_word (slot hi 1#u8) = ok false := by
    simp [platform.is_initialized_word, platform.MIN_PLATFORM_CODE, low, Std.lift]
  have hne0 : ((1#u8 : U8) != 0#u8) = true := by decide
  have claimConc : @platform.try_begin_init h = ok platform.InitClaim.ConcurrentInit := by
    simp only [platform.try_begin_init,initial,core.sync.atomic.AtomicU16Align2U16.load,hread,bind_ok]
    unfold platform.try_begin_init_loop
    rw [loop.eq_1]
    simp only [platform.try_begin_init_loop.body,hnotinit,bind_ok,Bool.false_eq_true,↓reduceIte,
      Std.lift,low,hne0]
  have hstop : @self_test.fail_stop h = fail e := rfl
  change @«initialize» h = _
  simp only [«initialize»,self_test.ensure,acquire,bind_ok,Bool.false_eq_true,↓reduceIte,
    self_test.ensure_slow,claimConc,hstop,bind_fail]

theorem reused (r : Runtime) (hi : U8) (p : Platform) :
    @«initialize» {r with startup := warm (slot hi (tag p))} = ok () := by
  have read := inspected {r with startup := warm (slot hi (tag p))} hi (tag p) rfl
  simp only [«initialize»,self_test.ensure,read,bind_ok]
  cases p <;> rfl'

/-- First initialization, a public call and its byte accessor. The runtime
    hands the candidate word to subsequent reads. `reused` checks re-entry. -/
noncomputable def invoke (r : Runtime) (before now : U8) (checks : Result (Platform × Usize))
    (seen : U16) (action : Runtime → Result Hash) : Result (List UInt8) := do
  @«initialize» {r with startup := cold before now (ok ()) checks seen}
  let d ← action {r with startup := warm seen}
  let raw ← Hash.as_bytes d
  ok (raw.val.map byte)

def expected (now : U8) (checks : Result (Platform × Usize)) (seen : U16) (value : List UInt8) :=
  Std.bind checks fun result => if slot now (tag result.1) = seen then ok value else fail .assertionFailure

/-- A call that is correct on every initialized host is correct after this startup. -/
theorem deliver (r : Runtime) (before now : U8) (checks : Result (Platform × Usize))
    (seen : U16) (action : Runtime → Result Hash) (value : List UInt8)
    (correct : ∀ h : Runtime, Ready h → ∃ d, action h = ok d ∧ d.val.map byte = value) :
    invoke r before now checks seen action = expected now checks seen value := by
  simp only [invoke,first,bind_ok,Std.bind_assoc,expected]
  apply congrArg (Std.bind checks)
  funext result
  split
  · subst seen
    let h := {r with startup := warm (slot now (tag result.1))}
    obtain ⟨d,call,answer⟩ := correct h ⟨result.1,published h now _ rfl⟩
    unfold h at call
    simp only [bind_ok,call,Hash.as_bytes,answer]
  · rw [bind_fail]

/-- The runtime as later calls see it once `p` has been published. -/
abbrev after (r : Runtime) (now : U8) (p : Platform) : Runtime :=
  {r with startup := warm (slot now (tag p))}

private theorem ready_after (r : Runtime) (now : U8) (p : Platform) : Ready (after r now p) :=
  ⟨p,published _ now p rfl⟩

/-- `deliver` for a call that is correct on exactly the published runtime. -/
theorem deliver_at (r : Runtime) (before now : U8) (checks : Result (Platform × Usize))
    (seen : U16) (action : Runtime → Result Hash) (value : List UInt8)
    (correct : ∀ p, ∃ d, action (after r now p) = ok d ∧ d.val.map byte = value) :
    invoke r before now checks seen action = expected now checks seen value := by
  simp only [invoke,first,bind_ok,Std.bind_assoc,expected]
  apply congrArg (Std.bind checks)
  funext result
  split
  · subst seen
    obtain ⟨d,call,answer⟩ := correct result.1
    unfold after at call
    simp only [bind_ok,call,Hash.as_bytes,answer]
  · rw [bind_fail]

open Walk
variable [pending : Pending] [hot : RootCalls]

/-- Every message length after the observed startup. The worker contracts
    are stated on the published runtime, where detection is a fact: no
    `Ready` premise is left. Their `ready` field is supplied here. -/
theorem long (r : Runtime) (before now : U8) (checks : Result (Platform × Usize)) (seen : U16)
    (law : ∀ p, Ready (after r now p) → Serial.Lower (after r now p) pending hot)
    (hint : ∀ p, Serial.Prefetch (after r now p)) (x : Input) :
    invoke r before now checks seen (fun h => @convenience.hash h pending hot x) =
      expected now checks seen (Blake3.hash (bytes x.val) 32).data.toList ∧
    ∀ m : Mode, invoke r before now checks seen (fun h => @convenience.hash_with h pending hot m x) =
      expected now checks seen (Entry.output m x) := by
  constructor
  · apply deliver_at; intro p
    let _ : Runtime := after r now p
    obtain ⟨v,call,_,value⟩ := Entry.plain (law p (ready_after r now p)) (hint p) x
    exact ⟨v,call,value⟩
  · intro m
    apply deliver_at; intro p
    let _ : Runtime := after r now p
    exact Entry.hash_with (law p (ready_after r now p)) (hint p) m x

end Launch
