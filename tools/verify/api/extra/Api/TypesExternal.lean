module
public import Aeneas
@[expose] public section
open Aeneas Aeneas.Std

namespace extra_api

abbrev core.num.niche_types.NonZeroU64Inner := Unit
abbrev core.num.nonzero.NonZero (T : Type _) (_ : Type _) := T

end extra_api
