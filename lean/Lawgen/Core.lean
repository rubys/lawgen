/-
  Lawgen core: the app-independent half of the evaluator.

  * `Val`      — a raw SQLite cell as the mapping read it.
  * `Step S`   — one step record `(state, request(s), response(s), state')`
                 plus the states sampled while the request ran and the
                 Action Cable messages that arrived, over an app's `State`.
  * `Law S`    — a law: two Bool-valued predicates over a step (hypothesis,
                 conclusion), a witness printer, and the declaration it
                 came from.
  * `runLaws`  — read JSON-lines step records, evaluate every law on every
                 step, count how often each law's hypothesis held, report
                 violations and laws that were never exercised.

  Generated laws (`Lawgen/App.lean`) and hand-written laws
  (`Lawgen/Hand.lean`) are both just `List (Law App.State)`.
-/
import Lean.Data.Json
import Std.Data.HashSet
open Lean

namespace Lawgen

/-! ## String helpers (List Char based; `String.drop` is a slice in this Lean) -/

def sdrop (s : String) (n : Nat) : String := String.ofList (s.toList.drop n)
def stake (s : String) (n : Nat) : String := String.ofList (s.toList.take n)
def stakeWhile (s : String) (p : Char → Bool) : String := String.ofList (s.toList.takeWhile p)
def sstarts (s pre : String) : Bool := pre.toList.isPrefixOf s.toList
def strim (s : String) : String :=
  String.ofList ((s.toList.dropWhile Char.isWhitespace).reverse.dropWhile Char.isWhitespace).reverse
def sreplace (s pat rep : String) : String := String.intercalate rep (s.splitOn pat)

/-! ## Raw cells -/

inductive Val where
  | null
  | int (i : Int)
  | real (f : Float)
  | text (s : String)
  | blob (hex : String)
deriving Inhabited

instance : BEq Val where
  beq
    | .null, .null => true
    | .int a, .int b => a == b
    | .real a, .real b => a == b
    | .text a, .text b => a == b
    | .blob a, .blob b => a == b
    | _, _ => false

instance : FromJson Val where
  fromJson? j := match j with
    | .null => .ok .null
    | .str s => .ok (.text s)
    | .num n => if n.exponent == 0 then .ok (.int n.mantissa) else .ok (.real n.toFloat)
    | .obj _ =>
      match j.getObjVal? "blob" with
      | .ok (.str h) => .ok (.blob h)
      | _ => match j.getObjVal? "real" with
        | .ok (.num n) => .ok (.real n.toFloat)
        | .ok (.str s) => .ok (.real (if s == "inf" then 1.0/0.0 else 0.0/0.0))
        | _ => .error s!"bad cell {j.compress}"
    | .bool b => .ok (.int (if b then 1 else 0))
    | _ => .error s!"bad cell {j.compress}"

/-- JSON-quoted, with invisible characters (C1 controls, non-ASCII spaces,
    format characters) spelled as \uXXXX so a witness shows what is stored. -/
def jstr (s : String) : String :=
  let hex4 (n : Nat) : String :=
    let h := (Nat.toDigits 16 n)
    String.ofList (List.replicate (4 - h.length) '0' ++ h)
  let vis (c : Char) : String :=
    let n := c.val.toNat
    if (n ≥ 0x7f && n ≤ 0xa0) || n == 0x1680 || (n ≥ 0x2000 && n ≤ 0x200f) || (n ≥ 0x2028 && n ≤ 0x202f)
       || n == 0x205f || n == 0x2060 || n == 0x3000 || n == 0xfeff || n == 0x180e
    then "\\u" ++ hex4 n else c.toString
  String.join ((Json.str s).compress.toList.map vis)

instance : ToString Val where
  toString
    | .null => "NULL"
    | .int i => toString i
    | .real f => toString f
    | .text s => jstr s
    | .blob h => s!"x'{h}'"

def Val.str? : Val → Option String
  | .text s => some s
  | _ => none

def Val.int? : Val → Option Int
  | .int i => some i
  | _ => none

def Val.isNull : Val → Bool
  | .null => true
  | _ => false

/-- SQLite storage class of a cell (`typeof()`). -/
def Val.sort : Val → String
  | .null => "null"
  | .int _ => "integer"
  | .real _ => "real"
  | .text _ => "text"
  | .blob _ => "blob"

/-! ## Rails' String semantics -/

/-- `[[:space:]]` in Ruby's Onigmo for a UTF-8 string: the Unicode
    White_Space property. ActiveSupport's `String#blank?` is
    `/\A[[:space:]]*\z/`. -/
def isUnicodeSpace (c : Char) : Bool :=
  let n := c.toNat
  n == 0x20 || (n ≥ 0x09 && n ≤ 0x0D) || n == 0x85 || n == 0xA0 || n == 0x1680 ||
  (n ≥ 0x2000 && n ≤ 0x200A) || n == 0x2028 || n == 0x2029 || n == 0x202F ||
  n == 0x205F || n == 0x3000

/-- `Object#blank?` as Rails defines it, on a raw cell. -/
def railsBlank : Val → Bool
  | .null => true
  | .text s => s.all isUnicodeSpace
  | _ => false

/-- Ruby `String#length` on UTF-8: code points, not bytes or UTF-16 units. -/
def charLen (s : String) : Nat := s.length

/-- `validates length:` on a raw cell. Rails: nil fails `minimum`/`is`
    (unless allow_nil), and a lone `maximum` skips nil. -/
def lengthOk (v : Val) (min max is : Option Nat) (allowNil : Bool) : Bool :=
  match v with
  | .null => allowNil || (min.isNone && is.isNone)
  | .text s =>
    let n := charLen s
    (min.all (n ≥ ·)) && (max.all (n ≤ ·)) && (is.all (n == ·))
  | .int i => let n := (toString i).length; (min.all (n ≥ ·)) && (max.all (n ≤ ·)) && (is.all (n == ·))
  | _ => false

/-! ## Substrings and HTML -/

def contains (hay needle : String) : Bool :=
  needle.isEmpty || (hay.splitOn needle).length > 1

def countOcc (hay needle : String) : Nat :=
  if needle.isEmpty then 0 else (hay.splitOn needle).length - 1

private def hexVal (c : Char) : Option Nat :=
  if c.isDigit then some (c.toNat - '0'.toNat)
  else if c ≥ 'a' && c ≤ 'f' then some (c.toNat - 'a'.toNat + 10)
  else if c ≥ 'A' && c ≤ 'F' then some (c.toNat - 'A'.toNat + 10)
  else none

private def decodeEntity (e : String) : Option String :=
  match e with
  | "lt" => some "<" | "gt" => some ">" | "amp" => some "&" | "quot" => some "\""
  | "apos" => some "'" | "nbsp" => some " "
  | _ =>
    if sstarts e "#x" || sstarts e "#X" then
      let ds := (sdrop e 2).toList
      if ds.isEmpty then none else
      ds.foldl (fun acc c => acc.bind fun a => (hexVal c).map (a * 16 + ·)) (some 0)
        |>.map (fun n => (Char.ofNat n).toString)
    else if sstarts e "#" then
      let ds := (sdrop e 1).toList
      if ds.isEmpty || !ds.all Char.isDigit then none else
      some (Char.ofNat (ds.foldl (fun a c => a * 10 + (c.toNat - '0'.toNat)) 0)).toString
    else none

/-- Decode HTML character references (the ones an escaper produces). -/
partial def htmlDecode (s : String) : String :=
  let rec go (cs : List Char) (acc : String) : String :=
    match cs with
    | [] => acc
    | '&' :: rest =>
      let name := rest.takeWhile (fun c => c != ';' && c != '&' && c != '<' && c != ' ')
      let after := rest.drop name.length
      match after with
      | ';' :: rest' =>
        match decodeEntity (String.ofList name) with
        | some d => go rest' (acc ++ d)
        | none => go rest (acc.push '&')
      | _ => go rest (acc.push '&')
    | c :: rest => go rest (acc.push c)
  go s.toList ""

/-- A value that an HTML parser would read as markup if it were output
    unescaped: a `<` followed by a letter, `/` or `!`. -/
def looksLikeMarkup (s : String) : Bool :=
  let cs := s.toList
  let rec go : List Char → Bool
    | '<' :: c :: rest => c.isAlpha || c == '/' || c == '!' || go (c :: rest)
    | _ :: rest => go rest
    | [] => false
  go cs

/-! ## Timestamps -/

private def digits (s : String) : Option Nat :=
  if s.isEmpty || !s.all Char.isDigit then none
  else some (s.foldl (fun a c => a * 10 + (c.toNat - '0'.toNat)) 0)

/-- days since 1970-01-01 (Howard Hinnant's days_from_civil). -/
def daysFromCivil (y m d : Int) : Int :=
  let y := if m ≤ 2 then y - 1 else y
  let era := (if y ≥ 0 then y else y - 399) / 400
  let yoe := y - era * 400
  let mp := (m + 9) % 12
  let doy := (153 * mp + 2) / 5 + d - 1
  let doe := yoe * 365 + yoe / 4 - yoe / 100 + doy
  era * 146097 + doe - 719468

/-- Parse `YYYY-MM-DD[ T]HH:MM:SS[.frac][Z|+00:00|UTC]` to microseconds
    since the epoch. Offsets other than UTC are applied. -/
def parseTs (s0 : String) : Option Int := do
  let s := strim s0
  if s.length < 19 then none
  let date := stake s 10
  let sep := s.toList[10]!
  if sep != ' ' && sep != 'T' then none
  let time := stake (sdrop s 11) 8
  let rest := sdrop s 19
  let dp := date.splitOn "-"
  let tp := time.splitOn ":"
  if dp.length != 3 || tp.length != 3 then none
  let y ← digits dp[0]!; let mo ← digits dp[1]!; let d ← digits dp[2]!
  let h ← digits tp[0]!; let mi ← digits tp[1]!; let se ← digits tp[2]!
  let (frac, tz) :=
    if sstarts rest "." then
      let f := stakeWhile (sdrop rest 1) Char.isDigit
      (f, sdrop rest (1 + f.length))
    else ("", rest)
  let micros : Nat := (digits (stake (frac ++ "000000") 6)).getD 0
  let tz := strim tz
  let off : Int ←
    if tz == "" || tz == "Z" || tz == "UTC" || tz == "+00:00" || tz == "+0000" then pure 0
    else
      let sign : Int := if sstarts tz "-" then -1 else 1
      let body := sreplace (sdrop tz 1) ":" ""
      let hh ← digits (stake body 2); let mm ← digits (sdrop body 2)
      pure (sign * ((hh : Int) * 3600 + (mm : Int) * 60))
  let days := daysFromCivil y mo d
  let secs := days * 86400 + (h : Int) * 3600 + (mi : Int) * 60 + (se : Int) - off
  pure (secs * 1000000 + (micros : Int))

def Val.ts? : Val → Option Int
  | .text s => parseTs s
  | _ => none

/-- The text form Rails' SQLite adapter writes for a `datetime` column:
    `YYYY-MM-DD HH:MM:SS` plus `.dddddd` when the microseconds are not 0
    (`ActiveRecord::ConnectionAdapters::Quoting#quoted_date`). -/
def railsDatetimeText (s : String) : Bool :=
  let isD (c : Char) := c.isDigit
  let cs := s.toList
  let shape := "dddd-dd-dd dd:dd:dd".toList
  let base := cs.take 19
  base.length == 19 &&
  (List.zip base shape).all (fun (c, p) => if p == 'd' then isD c else c == p) &&
  (let rest := cs.drop 19
   rest.isEmpty || (rest.length == 7 && rest.head! == '.' && rest.tail!.all isD && rest.tail! != "000000".toList)
   -- insert_all/upsert_all let SQLite fill timestamps: STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW'),
   -- three fractional digits (over-claim found against Rails; see README)
   || (rest.length == 4 && rest.head! == '.' && rest.tail!.all isD))

/-! ## Step records -/

/-- One HTTP request as the driver sent it. `route` is the route pattern
    from the app's route table (`PATCH /rooms/:room_id/messages/:id`);
    `params` are path and query parameters, `attrs` the form fields
    (`message[body]`). `actor` is the user the driver believes it is acting
    as (0: no one), `sid` the id of the sessions row its cookie names (0:
    none), `ip` the address it claims (X-Forwarded-For), `site` the
    Sec-Fetch-Site header it sent (`same-origin`, `cross-site`, `none`),
    `server` which instance answered (`main`, or `fresh` for the uncached
    reference instance used by the cache-transparency law), `bot` whether
    it authenticated with a bot key. -/
structure Req where
  verb : String
  path : String
  route : String
  action : String
  format : String
  csrf : String
  params : List (String × String)
  attrs : List (String × String)
  actor : Int
  sid : Int
  ip : String
  site : String
  server : String
  bot : Bool
  tag : String
deriving FromJson, Inhabited

/-- One HTTP response. `marks` are the content markers (`qz<n>x`) the body
    contains, `metaUser` the `current-user-id` meta tag (-1: none), `rooms`
    the room ids the body links to (`href="/rooms/N"`), `unread` the room
    ids whose sidebar link carries the `unread` class, `t0`/`t1` when the
    request was sent and the response completed (seconds, driver clock). -/
structure Resp where
  status : Nat
  location : String
  ctype : String
  body : String
  json : Json
  marks : List Nat
  metaUser : Int
  rooms : List Int
  unread : List Int
  t0 : Float
  t1 : Float
deriving FromJson, Inhabited

structure Sub where
  id : Nat
  stream : String
deriving FromJson, Inhabited

structure CableMsg (S : Type) where
  sub : Nat
  stream : String
  action : String
  target : String
  html : String
  state : Option S
deriving FromJson, Inhabited

/-- `extra` carries driver observations that are not HTTP: for a presence
    step, how many subscriptions were confirmed; for an email step, the
    links mailed. -/
structure Step (S : Type) where
  i : Nat
  kind : String
  reqs : List Req
  resps : List Resp
  pre : S
  post : S
  mids : List S
  subs : List Sub
  cable : List (CableMsg S)
  extra : List (String × Int)
deriving FromJson, Inhabited

/-- The evaluator's memory of earlier steps: the highest id seen so far in
    each table, and every fact (a named tuple of integers, such as
    `("member", [user, room])`) that held in any state seen so far. -/
structure Ctx where
  maxIds : List (String × Int)
  facts : Std.HashSet (String × List Int)
deriving Inhabited

def Ctx.maxId (c : Ctx) (t : String) : Int :=
  (c.maxIds.lookup t).getD 0

def Ctx.ever (c : Ctx) (name : String) (args : List Int) : Bool :=
  c.facts.contains (name, args)

/-- What an app's State must provide: the ids per table (for `id.fresh`)
    and the facts the evaluator remembers across steps. -/
class AppState (S : Type) where
  ids : S → List (String × List Int)
  facts : S → List (String × List Int)
  /-- facts established by a step itself (not by a state), e.g. a token used. -/
  stepFacts : Step S → List (String × List Int) := fun _ => []

/-! ## Laws -/

structure Law (S : Type) where
  id : String
  /-- The declaration (or Rails-wide rule) the law was generated from. -/
  source : String
  says : String
  hyp : Ctx → Step S → Bool
  concl : Ctx → Step S → Bool
  why : Ctx → Step S → String := fun _ _ => ""

/-! ### Helpers the generated laws use -/

namespace Step
variable {S : Type}

def single (s : Step S) : Bool := s.kind == "single" && s.reqs.length == 1 && s.resps.length == 1
def req (s : Step S) : Req := s.reqs.headD default
def resp (s : Step S) : Resp := s.resps.headD default
/-- Every state the step observed after its request began. -/
def observed (s : Step S) : List S := s.post :: (s.mids ++ s.cable.filterMap (·.state))
end Step

def Req.param (r : Req) (k : String) : Option String := r.params.lookup k
def Req.attr (r : Req) (k : String) : Option String := r.attrs.lookup k
def Req.paramInt (r : Req) (k : String) : Option Int := (r.param k).bind String.toInt?
/-- Some submitted value contains U+0000. The Rails reference answers those
    with 500 (SQLite3::SQLException: unrecognized token), so laws that
    promise success exclude them (an over-claim the reference exposed). -/
def Req.hasNul (r : Req) : Bool := r.attrs.any (fun (_, v) => v.toList.contains (Char.ofNat 0))

def Req.refused (_ : Req) (p : Resp) : Bool := p.status ≥ 400

def Resp.ok (p : Resp) : Bool := p.status ≥ 200 && p.status < 400
def Resp.isHtml (p : Resp) : Bool := contains p.ctype "html"
def Resp.success (p : Resp) : Bool := p.status ≥ 200 && p.status < 300

/-- A row type's primary key. -/
class HasKey (R : Type) where
  key : R → Val

/-- Rows of `post` whose key is absent from `pre`. -/
def inserted {R : Type} [HasKey R] (pre post : List R) : List R :=
  post.filter (fun r => !pre.any (fun q => HasKey.key q == HasKey.key r))
def deleted {R : Type} [HasKey R] (pre post : List R) : List R :=
  pre.filter (fun r => !post.any (fun q => HasKey.key q == HasKey.key r))
def changed {R : Type} [HasKey R] [BEq R] (pre post : List R) : List (R × R) :=
  pre.filterMap (fun r => match post.find? (fun q => HasKey.key q == HasKey.key r) with
    | some q => if q == r then none else some (r, q)
    | none => none)
def touched {R : Type} [BEq R] (pre post : List R) : Bool :=
  post.any (fun r => !pre.contains r)
def findId {R : Type} [HasKey R] (rows : List R) (id : Int) : Option R :=
  rows.find? (fun r => HasKey.key r == .int id)
def hasId {R : Type} [HasKey R] (rows : List R) (id : Int) : Bool :=
  (findId rows id).isSome
def hasIdV {R : Type} [HasKey R] (rows : List R) (v : Val) : Bool :=
  rows.any (fun r => HasKey.key r == v)

/-- A field of a JSON object as a Val (strings and integers only). -/
def jsonField (j : Json) (k : String) : Option Json := (j.getObjVal? k).toOption

def jsonMatchesText (j : Option Json) (v : Val) : Bool :=
  match j, v with
  | some (.str s), .text t => s == t
  | some .null, .null => true
  | some (.num n), .int i => n.exponent == 0 && n.mantissa == i
  | _, _ => false

/-- A JSON timestamp denotes the stored instant, to the millisecond
    (Rails' JSON encoder writes three fractional digits). -/
def jsonMatchesTs (j : Option Json) (v : Val) : Bool :=
  match j, v.ts? with
  | some (.str s), some t => match parseTs s with
    | some u => u / 1000 == t / 1000
    | none => false
  | _, _ => false

def summarizeReq (r : Req) (p : Resp) : String :=
  let a := if r.attrs.isEmpty then "" else " " ++ (Json.mkObj (r.attrs.map fun (k, v) => (k, Json.str v))).compress
  let who := if r.bot then s!"bot {r.actor}" else if r.sid == 0 then "anonymous" else s!"user {r.actor} (session {r.sid})"
  let srv := if r.server == "main" then "" else s!" @{r.server}"
  s!"{r.verb} {r.path}{srv} as {who} [site={r.site}, ip={r.ip}]{a} → {p.status}{if p.location.isEmpty then "" else " " ++ p.location}"

def summarizeStep {S : Type} (s : Step S) : String :=
  let rs := (List.zip s.reqs s.resps).map (fun (r, p) => summarizeReq r p)
  s!"step {s.i} ({s.kind}): " ++ String.intercalate " | " rs

/-! ## The evaluator -/

structure Tally where
  hyp : Nat := 0
  pass : Nat := 0
  fail : Nat := 0
  examples : Array String := #[]
deriving Inhabited

def updateCtx {S : Type} [AppState S] (c : Ctx) (s : Step S) : Ctx :=
  let states := s.pre :: s.observed
  let pairs := states.flatMap AppState.ids
  let m := pairs.foldl (fun acc (t, ids) =>
    let cur := (acc.lookup t).getD 0
    let mx := ids.foldl max cur
    (t, mx) :: acc.filter (·.1 != t)) c.maxIds
  let fs := states.foldl (fun acc st => (AppState.facts st).foldl (fun a f => a.insert f) acc) c.facts
  let fs := (AppState.stepFacts s).foldl (fun a f => a.insert f) fs
  { maxIds := m, facts := fs }

def runLaws {S : Type} [FromJson S] [AppState S] (laws : List (Law S)) (stepsPath : String)
    (reportPath : Option String) (maxExamples : Nat := 3) : IO UInt32 := do
  let lines ← IO.FS.lines stepsPath
  let mut tallies : Array Tally := Array.replicate laws.length {}
  let mut ctx : Ctx := { maxIds := [], facts := {} }
  let mut nsteps := 0
  let mut bad := 0
  for line in lines do
    if (strim line).isEmpty then continue
    let step ← match Json.parse line >>= fromJson? (α := Step S) with
      | .ok s => pure s
      | .error e =>
        bad := bad + 1
        IO.eprintln s!"lawcheck: unreadable step record: {stake e 300}"
        continue
    nsteps := nsteps + 1
    let mut k := 0
    for law in laws do
      if law.hyp ctx step then
        let t := tallies[k]!
        if law.concl ctx step then
          tallies := tallies.set! k { t with hyp := t.hyp + 1, pass := t.pass + 1 }
        else
          let ex := if t.examples.size < maxExamples then
              t.examples.push (summarizeStep step ++ "\n        " ++ law.why ctx step)
            else t.examples
          tallies := tallies.set! k { t with hyp := t.hyp + 1, fail := t.fail + 1, examples := ex }
      k := k + 1
    ctx := updateCtx ctx step
  -- report
  let mut violated := 0
  let mut untested := 0
  let mut report : Array Json := #[]
  IO.println s!"lawcheck: {nsteps} steps, {laws.length} laws"
  let mut k := 0
  for law in laws do
    let t := tallies[k]!
    let status := if t.fail > 0 then "VIOLATED" else if t.hyp == 0 then "NOT TESTED" else "ok"
    if t.fail > 0 then violated := violated + 1
    if t.hyp == 0 then untested := untested + 1
    IO.println s!"{status.pushn ' ' (10 - status.length)} {law.id}  (hyp {t.hyp}, pass {t.pass}, fail {t.fail})"
    if t.fail > 0 then
      IO.println s!"           from: {law.source}"
      IO.println s!"           says: {law.says}"
      for e in t.examples do
        IO.println s!"           - {e}"
    report := report.push (Json.mkObj [
      ("id", Json.str law.id), ("source", Json.str law.source), ("says", Json.str law.says),
      ("status", Json.str status), ("hyp", toJson t.hyp), ("pass", toJson t.pass),
      ("fail", toJson t.fail), ("examples", toJson t.examples)])
    k := k + 1
  IO.println s!"lawcheck: {violated} violated, {untested} not tested, {laws.length - violated - untested} held; {bad} unreadable records"
  if let some p := reportPath then
    IO.FS.writeFile p (Json.mkObj [("steps", toJson nsteps), ("unreadable", toJson bad), ("laws", Json.arr report)]).pretty
  return (if violated > 0 || bad > 0 then 1 else 0)

end Lawgen
