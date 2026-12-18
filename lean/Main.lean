import Lawgen.Core
import Lawgen.App
import Lawgen.Hand
open Lawgen

/-- lawcheck STEPS.jsonl [REPORT.json]: evaluate the generated laws and the
    hand-written ones over every step record. Exit 1 if any law is violated. -/
def main (args : List String) : IO UInt32 := do
  match args with
  | [steps] => runLaws (App.laws ++ Hand.laws) steps none
  | [steps, report] => runLaws (App.laws ++ Hand.laws) steps (some report)
  | _ => IO.eprintln "usage: lawcheck STEPS.jsonl [REPORT.json]"; return 2
