-- Zero-axiom external bindings for the `merkle` verification suite
-- (`compress_merkle_paths_on`, all remaining `Compressor` public APIs,
-- and `TreeHasher::{parent_cv, last_parent_cv}`).
module
public import Aeneas
public import Api.Types
@[expose] public section
open Aeneas Aeneas.Std Result ControlFlow Error
set_option linter.dupNamespace false
set_option linter.hashCommand false
set_option linter.unusedVariables false
set_option linter.style.whitespace false
set_option linter.style.setOption false
set_option linter.style.longLine false
set_option linter.internalConstructors false
set_option maxHeartbeats 8000000
set_option maxRecDepth 16000

namespace merkle_api

/-- Standard Rust `u64::try_from(x: usize)` modeled via checked `UScalar.cast`. -/
def U64.Insts.CoreConvertTryFromUsizeTryFromIntError.try_from
    (x : Std.Usize) : Result (core.result.Result Std.U64 core.num.error.TryFromIntError) :=
  if h : x.val ≤ UScalar.max .U64 then
    ok (.Ok (UScalar.cast .U64 x))
  else
    ok (.Err ())

/-- Unreachable formatter for `TryFromIntError` (only called on panic). -/
def core.num.error.TryFromIntError.Insts.CoreFmtDebug.fmt
    (_ : core.num.error.TryFromIntError) (_ : core.fmt.Formatter) :
    Result ((core.result.Result Unit core.fmt.Error) × core.fmt.Formatter) :=
  fail .panic

def core.num.niche_types.NonZeroU64Inner.Insts.CoreCloneClone.clone
    (x : core.num.niche_types.NonZeroU64Inner) : Result core.num.niche_types.NonZeroU64Inner := ok x

def core.num.nonzero.NonZero.new
    {T : Type _} {Clause0_NonZeroInner : Type _}
    (_ : core.num.nonzero.ZeroablePrimitive T Clause0_NonZeroInner) (x : T) :
    Result (Option (core.num.nonzero.NonZero T Clause0_NonZeroInner)) := ok (some x)

def core.num.nonzero.NonZero.get
    {T : Type _} {Clause0_NonZeroInner : Type _}
    (_ : core.num.nonzero.ZeroablePrimitive T Clause0_NonZeroInner)
    (x : core.num.nonzero.NonZero T Clause0_NonZeroInner) : Result T := ok x

def core.num.nonzero.NonZero.Insts.CoreCmpPartialEqNonZero.eq
    {T : Type _} {Clause0_NonZeroInner : Type _}
    (_ : core.num.nonzero.ZeroablePrimitive T Clause0_NonZeroInner)
    (cmpPartialEqInst : core.cmp.PartialEq T T)
    (a b : core.num.nonzero.NonZero T Clause0_NonZeroInner) : Result Bool :=
  cmpPartialEqInst.eq a b

/-- Standard Rust `Option::and_then`. -/
def core.option.Option.and_then
    {T : Type _} {U : Type _} {F : Type _}
    (inst : core.ops.function.FnOnce F T (Option U))
    (opt : Option T) (f : F) : Result (Option U) :=
  match opt with
  | none => ok none
  | some x => inst.call_once f x

/-- Universally quantified external runtime hooks for the `merkle` suite.
    Zero axioms: every theorem quantifies `[host : MerkleHost]` explicitly. -/
class MerkleHost where
  compress_one_at :
    (OUT : Std.Usize) → Slice Std.U8 → Std.U64 → Array Std.U32 8#usize →
    Std.U8 → platform.Platform → Result (Array Std.U8 OUT)
  compress_many_at_on :
    {N OUT : Std.Usize} → Slice (Array Std.U8 N) → Slice Std.U64 →
    Array Std.U32 8#usize → Std.U8 → Slice (Array Std.U8 OUT) →
    platform.Platform → Result (Slice (Array Std.U8 OUT))
  compress_chains_16_strided_on :
    Slice (Array Std.U8 16#usize) → Std.U64 → Std.U32 → Std.U32 →
    Array Std.U32 8#usize → Std.U8 → Slice (Array Std.U8 16#usize) →
    platform.Platform → Result (Slice (Array Std.U8 16#usize))
  compress_many_32_seq_on :
    {OUT : Std.Usize} → Slice (Array Std.U8 32#usize) → Std.U64 →
    Array Std.U32 8#usize → Std.U8 → Slice (Array Std.U8 OUT) →
    platform.Platform → Result (Slice (Array Std.U8 OUT))
  compress_chains_16_on :
    Slice (Array Std.U8 16#usize) → Slice Std.U64 → Std.U32 →
    Array Std.U32 8#usize → Std.U8 → Slice (Array Std.U8 16#usize) →
    platform.Platform → Result (Slice (Array Std.U8 16#usize))
  run_merkle_groups :
    (W : Std.Usize) →
    Slice (Array Std.U8 16#usize) → Std.Usize → Std.U64 → Std.Usize →
    Slice Std.U32 → Option (Slice Std.U64) → Slice Std.U64 → Std.U64 →
    Array Std.U32 8#usize → Std.U64 → Slice (Array Std.U8 16#usize) →
    Std.Usize → Result ((Slice (Array Std.U8 16#usize)) × Std.Usize)
  compress_merkle_path_on :
    Array Std.U8 16#usize → Slice (Array Std.U8 16#usize) → Std.U32 →
    Std.U64 → Std.U64 → Array Std.U32 8#usize → Std.U8 →
    platform.Platform → Result (Array Std.U8 16#usize)
  detect : Result platform.Platform
  turn_if : throughput.Compressor → Bool → Result platform.Sme2Turn
  aarch64_parent_compress :
    Array Std.U32 8#usize → Std.U8 → Array Std.U8 32#usize →
    Array Std.U8 32#usize → Result (Array Std.U8 32#usize)

def ffi_packed.compress_one_at [host : MerkleHost] (OUT : Std.Usize) :=
  host.compress_one_at OUT

def ffi_packed.compress_many_at_on [host : MerkleHost] {N OUT : Std.Usize} :=
  @host.compress_many_at_on N OUT

def ffi_tweak.compress_chains_16_strided_on [host : MerkleHost] :=
  host.compress_chains_16_strided_on

def ffi_tweak.compress_many_32_seq_on [host : MerkleHost] {OUT : Std.Usize} :=
  @host.compress_many_32_seq_on OUT

def ffi_tweak.compress_chains_16_on [host : MerkleHost] :=
  host.compress_chains_16_on

def ffi_tweak.run_merkle_groups [host : MerkleHost]
    {T1 : Type _} (W : Std.Usize)
    (_ : core.ops.function.FnMut T1 (ffi_tweak.MerkleBatchArgs × Std.U64) Bool)
    (records : Slice (Array Std.U8 16#usize)) (record_stride : Std.Usize)
    (stride_bytes : Std.U64) (height : Std.Usize) (indices : Slice Std.U32)
    (leaf_counters : Option (Slice Std.U64)) (node_base_counters : Slice Std.U64)
    (level_stride : Std.U64) (key : Array Std.U32 8#usize) (root_flags : Std.U64)
    (out : Slice (Array Std.U8 16#usize)) (done : Std.Usize) (_ : T1) :
    Result ((Slice (Array Std.U8 16#usize)) × Std.Usize) :=
  host.run_merkle_groups W records record_stride stride_bytes height indices
    leaf_counters node_base_counters level_stride key root_flags out done

def ffi_tweak.compress_merkle_path_on [host : MerkleHost] :=
  host.compress_merkle_path_on

def ffi_tweak.compress_merkle_paths_on.closure_1.Insts.CoreOpsFunctionFnMutPairShared6MerkleBatchArgsU64Bool.call_mut
    (_ : ffi_tweak.compress_merkle_paths_on.closure_1)
    (_ : ffi_tweak.MerkleBatchArgs × Std.U64) :
    Result (Bool × ffi_tweak.compress_merkle_paths_on.closure_1) :=
  ok (false, ())

def ffi_tweak.compress_merkle_paths_on.closure_2.Insts.CoreOpsFunctionFnMutPairShared6MerkleBatchArgsU64Bool.call_mut
    (_ : ffi_tweak.compress_merkle_paths_on.closure_2)
    (_ : ffi_tweak.MerkleBatchArgs × Std.U64) :
    Result (Bool × ffi_tweak.compress_merkle_paths_on.closure_2) :=
  ok (false, ())

def platform.Sme2Turn.Insts.CoreOpsDropDrop.drop (t : platform.Sme2Turn) :
    Result platform.Sme2Turn :=
  ok t

def platform.Platform.detect [host : MerkleHost] : Result platform.Platform :=
  host.detect

def throughput.Compressor.turn_if [host : MerkleHost] :=
  host.turn_if

def throughput.aarch64_parent_compress [host : MerkleHost] :=
  host.aarch64_parent_compress

end merkle_api
