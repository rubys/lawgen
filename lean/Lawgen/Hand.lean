import Lawgen.App
open Lean Lawgen App
namespace Hand
def facts (_ : State) : List (String × List Int) := []
def laws : List (Law State) := []
end Hand
instance : AppState App.State := ⟨App.ids, Hand.facts⟩
