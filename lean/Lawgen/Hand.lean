/-
  Hand-written laws for Campfire. Same `Law` type as the generated ones,
  evaluated, counted and reported (NOT TESTED included) the same way.
  Each cites the Rails code or comment it comes from.
-/
import Lawgen.App
open Lean Lawgen App

namespace Hand

/-! ## Helpers over the State -/

def vi (v : Val) : Int := v.int?.getD 0

def memberOf (s : State) (u r : Int) : Bool :=
  s.memberships.any (fun m => vi m.user_id == u && vi m.room_id == r)

def membership? (s : State) (u r : Int) : Option MembershipsRow :=
  s.memberships.find? (fun m => vi m.user_id == u && vi m.room_id == r)

def roomRow? (s : State) (r : Int) : Option RoomsRow := s.rooms.find? (fun x => vi x.id == r)
def roomType (s : State) (r : Int) : String := ((roomRow? s r).bind (·.type.str?)).getD ""
def isDirect (s : State) (r : Int) : Bool := roomType s r == "Rooms::Direct"
def isOpen (s : State) (r : Int) : Bool := roomType s r == "Rooms::Open"
def userRow? (s : State) (u : Int) : Option UsersRow := s.users.find? (fun x => vi x.id == u)
def activeUser (s : State) (u : Int) : Bool := (userRow? s u).any (·.status == .int 0)
def admin (s : State) (u : Int) : Bool := (userRow? s u).any (·.role == .int 1)

/-- Content markers `qz<n>x` the driver writes into every message body. -/
partial def marksIn (str : String) : List Nat :=
  let rec go : List Char → List Nat → List Nat
    | 'q' :: 'z' :: rest, acc =>
      let ds := rest.takeWhile Char.isDigit
      match rest.drop ds.length with
      | 'x' :: rest' => if ds.isEmpty then go rest' acc
          else go rest' ((ds.foldl (fun a c => a * 10 + (c.toNat - '0'.toNat)) 0) :: acc)
      | rest' => go rest' acc
    | _ :: rest, acc => go rest acc
    | [], acc => acc
  (go str.toList []).reverse

/-- (marker, room) for every stored message body. -/
def markRooms (s : State) : List (Nat × Int) :=
  s.action_text_rich_texts.flatMap (fun t =>
    if t.record_type == .text "Message" then
      match t.body, s.messages.find? (·.id == t.record_id) with
      | .text b, some m => (marksIn b).map (fun n => (n, vi m.room_id))
      | _, _ => []
    else [])

def mkTok (n : Nat) : String := "qz" ++ toString n ++ "x"

def maxRoom (ctx : Ctx) (s : Step State) : Int :=
  (s.post.rooms.map (vi ·.id)).foldl max (ctx.maxId "rooms")

/-- Rooms whose messages ever carried marker n (this step's states and every earlier one). -/
def roomsOfMark (ctx : Ctx) (s : Step State) (n : Nat) : List Int :=
  let now := ((markRooms s.pre) ++ (markRooms s.post)).filter (·.1 == n) |>.map (·.2)
  let past := (List.range ((maxRoom ctx s).toNat + 1)).filterMap (fun (r : Nat) =>
    if ctx.ever "markroom" [(n : Int), (r : Int)] then some (r : Int) else none)
  (now ++ past).eraseDups

/-- The user a request acts as now (by the server's records), 0 if none. -/
def who (s : State) (q : Req) : Int :=
  if q.bot then q.actor
  else match (s.sessions.find? (·.id == .int q.sid)) with
    | some x => vi x.user_id
    | none =>
      -- a bot key in the path authenticates too (Authentication#authenticate_bot_by_path);
      -- missing this was a law over-claim found against Rails (README)
      let k := (q.param "bot_key").getD ""
      if validBotKey s k then ((k.splitOn "-").head!.toInt?).getD 0 else 0

/-- The user whose session the request carries, even if that session is gone
    (remembered from earlier states). -/
def whoEver (ctx : Ctx) (s : Step State) (q : Req) : Int :=
  let now := who s.pre q
  if now != 0 || q.sid == 0 then now
  else ((List.range ((s.post.users.map (vi ·.id)).foldl max (ctx.maxId "users")).toNat.succ).find?
          (fun (u : Nat) => ctx.ever "session" [q.sid, (u : Int)])).map (fun u => (u : Int)) |>.getD 0

def signedIn (s : State) (q : Req) : Bool := !q.bot && who s q != 0 && activeUser s (who s q)

def searchedFor (s : State) (u : Int) (n : Nat) : Bool :=
  s.searches.any (fun x => vi x.user_id == u && match x.query with | .text t => contains t (mkTok n) | _ => false)

/-- The marker is in what the request itself sent (form fields, or the query
    string: the search page repeats its query). -/
def submitted (q : Req) (n : Nat) : Bool := (q.attrs ++ q.params).any (fun (_, v) => contains v (mkTok n))

def pairs (s : Step State) : List (Req × Resp) := List.zip s.reqs s.resps

def restricted (s : State) : Bool :=
  s.accounts.any (fun a => match a.settings with
    | .text t => contains t "\"restrict_room_creation_to_administrators\":true"
    | _ => false)

def roomParam (q : Req) : Option Int := (q.paramInt "room_id").orElse (fun _ => q.paramInt "id")

def directSets (s : State) : List (List Int) :=
  (s.rooms.filter (·.type == .text "Rooms::Direct")).map (fun r =>
    ((s.memberships.filter (·.room_id == r.id)).map (vi ·.user_id)).mergeSort (· ≤ ·))

def uniqueSets (xs : List (List Int)) : Bool := xs.eraseDups.length == xs.length

/-- Every active user picked by `pick` is a member of every open room. -/
def openCompleteFor (pick : UsersRow → Bool) (s : State) : Bool :=
  (s.rooms.filter (·.type == .text "Rooms::Open")).all (fun r =>
    (s.users.filter (fun u => u.status == .int 0 && pick u)).all (fun u => memberOf s (vi u.id) (vi r.id)))

def openMissingFor (pick : UsersRow → Bool) (s : State) : String :=
  let miss := (s.rooms.filter (·.type == .text "Rooms::Open")).flatMap (fun r =>
    ((s.users.filter (fun u => u.status == .int 0 && pick u)).filter (fun u => !memberOf s (vi u.id) (vi r.id))).map (fun u => (vi u.id, vi r.id)))
  s!"active user not a member of open room (user, room): {miss}"

def neverBanned (ctx : Ctx) (s : Step State) (u : UsersRow) : Bool :=
  !ctx.ever "banned" [vi u.id] && !s.pre.users.any (fun x => x.id == u.id && x.status == .int 2)

def deactivatedClean (s : State) : Bool :=
  (s.users.filter (·.status == .int 1)).all (fun u =>
    !s.sessions.any (·.user_id == u.id) && !s.push_subscriptions.any (·.user_id == u.id) &&
    !s.searches.any (·.user_id == u.id))

def sharedRoomsOf (s : State) (u : UsersRow) : List Int :=
  ((s.memberships.filter (·.user_id == u.id)).filter (fun m => !isDirect s (vi m.room_id))).map (vi ·.room_id)

def bodyOf (s : State) (mid : Val) : Option Val :=
  (s.action_text_rich_texts.find? (fun t => t.record_type == .text "Message" && t.record_id == mid)).map (·.body)

def isMessageWrite (q : Req) : Bool :=
  (q.verb == "PATCH" || q.verb == "PUT" || q.verb == "DELETE") &&
  ["PATCH /rooms/:room_id/messages/:id", "PUT /rooms/:room_id/messages/:id", "DELETE /rooms/:room_id/messages/:id",
   "PATCH /rooms/:room_id/bot/messages/:id", "PUT /rooms/:room_id/bot/messages/:id", "DELETE /rooms/:room_id/bot/messages/:id",
   "PATCH /rooms/:room_id/:bot_key/messages/:id", "PUT /rooms/:room_id/:bot_key/messages/:id", "DELETE /rooms/:room_id/:bot_key/messages/:id",
   "PATCH /messages/:id", "PUT /messages/:id", "DELETE /messages/:id"].contains q.route

def messageTouched (s : Step State) (q : Req) : Bool :=
  match q.paramInt "id" with
  | some i => match findId s.pre.messages i with
    | some _ => !hasId s.post.messages i || bodyOf s.pre (.int i) != bodyOf s.post (.int i)
    | none => false
  | none => false

def roomTouched (s : Step State) (r : Int) : Bool :=
  roomRow? s.pre r != roomRow? s.post r ||
  (s.pre.memberships.filter (vi ·.room_id == r)).map (·.user_id) != (s.post.memberships.filter (vi ·.room_id == r)).map (·.user_id)

/-- Every message the step added to m's room is by m's creator. -/
def soloPost (s : Step State) (m : MessagesRow) : Bool :=
  (inserted s.pre.messages s.post.messages).all (fun x => x.room_id != m.room_id || x.creator_id == m.creator_id)

def resetSuccess (p : Resp) : Bool :=
  p.status == 302 && !endsWith p.location "/session/password_resets/new"

def isResetUse (q : Req) : Bool :=
  q.route == "PUT /session/password_resets/:token" || q.route == "PATCH /session/password_resets/:token"

def tokHash (q : Req) : Int := ((hash ((q.param "token").getD "")).toNat % 1000000007 : Nat)

def roomScopedRoutes : List String :=
  ["GET /rooms/:id", "GET /rooms/:room_id/messages", "GET /rooms/:room_id/refresh", "POST /rooms/:room_id/messages",
   "GET /rooms/:room_id/@:message_id", "GET /rooms/:room_id/messages/:id", "GET /rooms/:room_id/involvement"]

def unreadNull (s : State) (u r : Int) : Bool := (membership? s u r).all (·.unread_at.isNull)

/-! ## Facts remembered across steps -/

def facts (s : State) : List (String × List Int) :=
  (s.memberships.map (fun m => ("member", [vi m.user_id, vi m.room_id]))) ++
  ((markRooms s).map (fun (n, r) => ("markroom", [(n : Int), r]))) ++
  (s.sessions.map (fun x => ("session", [vi x.id, vi x.user_id]))) ++
  ((s.users.filter (·.status == .int 2)).map (fun u => ("banned", [vi u.id])))

def stepFacts (s : Step State) : List (String × List Int) :=
  (pairs s).filterMap (fun (q, p) => if isResetUse q && resetSuccess p then some ("reset_ok", [tokHash q]) else none)

/-! ## Laws -/

def laws : List (Law State) := [
  -- Room privacy
  { id := "privacy.messages",
    source := "app/controllers/concerns/room_scoped.rb:9 (Current.user.memberships.find_by!), rooms_controller.rb room_scope (Current.user.rooms), message/searchable.rb:28 (user.reachable_messages)",
    says := "a response to a user contains a room's message content only if the user is a member of that room (before or after the request); anyone not signed in gets none",
    hyp := fun _ s => (pairs s).any (fun (_, p) => !p.marks.isEmpty),
    concl := fun ctx s => (pairs s).all (fun (q, p) =>
      let u := who s.pre q
      p.marks.all (fun n => submitted q n || searchedFor s.pre u n || searchedFor s.post u n ||
        (roomsOfMark ctx s n).all (fun r => u != 0 && (memberOf s.pre u r || memberOf s.post u r)))),
    why := fun ctx s => String.intercalate "; " ((pairs s).filterMap (fun (q, p) =>
      let u := who s.pre q
      let bad := p.marks.filter (fun n => !(submitted q n || searchedFor s.pre u n || searchedFor s.post u n ||
        (roomsOfMark ctx s n).all (fun r => u != 0 && (memberOf s.pre u r || memberOf s.post u r))))
      if bad.isEmpty then none else some s!"user {u} got markers {bad.map mkTok} of rooms {bad.map (roomsOfMark ctx s)}")) },
  -- Revocation is immediate
  { id := "revocation.immediate",
    source := "app/models/room.rb:46 (destroy_later: takes the room away from its members at once), room.rb:8 revise/revoke_from, user.rb:57 deactivate; room_scoped.rb:9 set_room reads through RecordCache",
    says := "once a user's membership in a room is gone (closed-room revise, room destroy_later, deactivation), their next requests for that room are refused, carry none of its messages, and post nothing to it",
    hyp := fun ctx s => s.single && s.req.server == "main" && s.req.site != "cross-site" && roomScopedRoutes.contains s.req.route &&
      (let u := whoEver ctx s s.req
       match roomParam s.req with
       | some r => u != 0 && ctx.ever "member" [u, r] && !memberOf s.pre u r
       | none => false),
    concl := fun ctx s =>
      let u := whoEver ctx s s.req
      match roomParam s.req with
      | some r => !s.resp.success && !s.resp.marks.any (fun n => (roomsOfMark ctx s n).contains r) &&
          !(inserted s.pre.messages s.post.messages).any (fun m => vi m.room_id == r && vi m.creator_id == u)
      | none => true,
    why := fun _ s => s!"status {s.resp.status}, markers {s.resp.marks.map mkTok}; {diffSummary s.pre s.post}" },
  -- No cross-user cache
  { id := "cache.no_cross_user",
    source := "app/controllers/concerns/cached_responses.rb:125 response_cache_key (Current.user.id, Current.session.token), record_cache.rb, application_helper.rb:9 current-user-id meta",
    says := "a page served to user A names A as the current user, links only to closed/direct rooms A is in, and marks unread only rooms unread for A",
    hyp := fun _ s => (pairs s).any (fun (q, p) => p.status == 200 && signedIn s.pre q && (p.metaUser ≥ 0 || !p.rooms.isEmpty || !p.unread.isEmpty)),
    concl := fun _ s => (pairs s).all (fun (q, p) =>
      let u := who s.pre q
      !(p.status == 200 && signedIn s.pre q) ||
      ((p.metaUser == -1 || p.metaUser == u) &&
       p.rooms.all (fun r => (roomRow? s.pre r).isNone && (roomRow? s.post r).isNone || isOpen s.pre r || isOpen s.post r ||
          memberOf s.pre u r || memberOf s.post u r) &&
       p.unread.all (fun r => !unreadNull s.pre u r || !unreadNull s.post u r))),
    why := fun _ s => String.intercalate "; " ((pairs s).map (fun (q, p) => s!"actor {who s.pre q}: meta user {p.metaUser}, rooms {p.rooms}, unread {p.unread}")) },
  -- Cache transparency
  { id := "cache.transparent",
    source := "app/controllers/concerns/cached_responses.rb (whole-page reuse keyed by PRAGMA data_version), record_cache.rb; CAMPFIRE_RESPONSE_CACHE_MB=0 turns both off",
    says := "a GET answered by the caching instance has the same body as the same GET answered at that moment by an instance with response caching off, on the same database",
    hyp := fun _ s => s.kind == "cachecmp" && s.pre == s.post && s.resps.length == 2 && s.resps.all (·.status == 200),
    concl := fun _ s => match s.resps with
      | [a, b] => a.body == b.body
      | _ => true,
    why := fun _ s => match s.resps with
      | [a, b] =>
        let n := ((List.zip a.body.toList b.body.toList).takeWhile (fun (x, y) => x == y)).length
        s!"bodies differ at char {n}: main …{stake (sdrop a.body (n - 60)) 160}… fresh …{stake (sdrop b.body (n - 60)) 160}…"
      | _ => "" },
  -- Open rooms are complete
  { id := "open_rooms.complete",
    source := "app/models/rooms/open.rb:1 (Rooms open to all users), open.rb:6 grant_access_to_all_users, user.rb:29 grant_membership_to_open_rooms, room.rb:44 destroy_later closes an open room first",
    says := "after every step, every active user who was never banned is a member of every open room (users once banned: see open_rooms.complete.after_unban)",
    hyp := fun _ s => s.post.rooms.any (·.type == .text "Rooms::Open"),
    concl := fun ctx s => openCompleteFor (neverBanned ctx s) s.pre && openCompleteFor (neverBanned ctx s) s.post,
    why := fun ctx s => openMissingFor (neverBanned ctx s) s.post },
  { id := "open_rooms.complete.after_unban",
    source := "as open_rooms.complete; user/bannable.rb:17 unban (bans.delete_all; active!) grants nothing",
    says := "an active user who was banned before is a member of every open room",
    hyp := fun ctx s => s.post.rooms.any (·.type == .text "Rooms::Open") && s.post.users.any (fun u => u.status == .int 0 && !neverBanned ctx s u),
    concl := fun ctx s => openCompleteFor (fun u => !neverBanned ctx s u) s.post,
    why := fun ctx s => openMissingFor (fun u => !neverBanned ctx s u) s.post },
  -- Over-claim fixed: a room that *becomes* open is granted to everyone in an
  -- after_save_commit (rooms/open.rb:6), a second transaction, so a reader
  -- between the two sees an open room without all users. The law now covers
  -- rooms that were already open before the request.
  { id := "open_rooms.complete.during",
    source := "as open_rooms.complete; user.rb:96 comment (one statement under the write lock, so no room is closed between reading and inserting)",
    says := "every state a concurrent reader sees while a request runs has every never-banned active user in every room that was open before the request",
    hyp := fun _ s => !s.mids.isEmpty && s.pre.rooms.any (·.type == .text "Rooms::Open"),
    concl := fun ctx s => s.mids.all (fun m => openCompleteFor (neverBanned ctx s) { m with rooms := m.rooms.filter (fun r => isOpen s.pre (vi r.id)) }),
    why := fun ctx s => match s.mids.find? (!openCompleteFor (neverBanned ctx s) ·) with | some m => openMissingFor (neverBanned ctx s) m | none => "" },
  -- Direct rooms are unique
  { id := "direct.unique",
    source := "app/models/rooms/direct.rb:1 (a single set of users will always refer to the same direct room), direct.rb:7 find_or_create_for in a transaction",
    says := "no two direct rooms have exactly the same members",
    hyp := fun _ s => s.post.rooms.any (·.type == .text "Rooms::Direct"),
    concl := fun _ s => uniqueSets (directSets s.post) && s.mids.all (fun m => uniqueSets (directSets m)),
    why := fun _ s => s!"member sets {directSets s.post}" },
  { id := "direct.unique.race",
    source := "app/models/rooms/direct.rb:4 (two people opening their room with each other at once ... the second one waits)",
    says := "two simultaneous requests to open a direct room for the same people leave one room for them",
    hyp := fun _ s => s.kind == "race" && s.reqs.length == 2 && s.reqs.all (·.route == "POST /rooms/directs") && s.resps.all (·.status < 400),
    concl := fun _ s => uniqueSets (directSets s.post),
    why := fun _ s => s!"member sets {directSets s.post}; {diffSummary s.pre s.post}" },
  { id := "direct.keeps_type",
    source := "app/models/room.rb:107 direct_rooms_keep_their_type",
    says := "a direct room never becomes another type",
    hyp := fun _ s => s.pre.rooms.any (·.type == .text "Rooms::Direct"),
    concl := fun _ s => (s.pre.rooms.filter (·.type == .text "Rooms::Direct")).all (fun r =>
      (roomRow? s.post (vi r.id)).all (·.type == .text "Rooms::Direct")) },
  -- Message edit and delete; room update/destroy; room creation
  { id := "message.edit_delete.authorized",
    source := "app/controllers/messages_controller.rb:73 ensure_can_administer → user/role.rb:10 can_administer?(record): administrator? || self == record&.creator",
    says := "a message is edited or deleted by a request only if the requester is an administrator or the message's creator",
    hyp := fun _ s => s.single && isMessageWrite s.req && messageTouched s s.req,
    concl := fun _ s =>
      let u := who s.pre s.req
      admin s.pre u || (match s.req.paramInt "id" with
        | some i => (findId s.pre.messages i).any (fun m => vi m.creator_id == u)
        | none => false),
    why := fun _ s => s!"actor {who s.pre s.req}; {diffSummary s.pre s.post}" },
  { id := "message.edit.creator_allowed",
    source := "app/models/user/role.rb:9 can_administer?: self == record&.creator",
    says := "the creator of a message, still a member of its room, can edit it: the update succeeds and the new text is stored",
    hyp := fun _ s => s.single && s.req.route == "PATCH /rooms/:room_id/messages/:id" && plain s.pre s.req &&
      (match s.req.paramInt "room_id", s.req.paramInt "id" with
       | some r, some i => memberOf s.pre (who s.pre s.req) r &&
           (findId s.pre.messages i).any (fun m => vi m.room_id == r && vi m.creator_id == who s.pre s.req)
       | _, _ => false) && (s.req.attr "message[body]").isSome,
    concl := fun _ s => s.resp.status < 400 &&
      (match s.req.paramInt "id", s.req.attr "message[body]" with
       | some i, some b => (marksIn b).all (fun n => match bodyOf s.post (.int i) with | some (.text t) => contains t (mkTok n) | _ => false)
       | _, _ => false),
    why := fun _ s => s!"{s.resp.status}; {diffSummary s.pre s.post}" },
  { id := "room.update_destroy.authorized",
    source := "app/controllers/rooms_controller.rb:33 ensure_can_administer (can_administer?(@room)); opens_controller.rb:3, closeds_controller.rb:3",
    says := "a room (shared, or a direct room through DELETE /rooms/:id) is changed or destroyed only by an administrator or its creator",
    hyp := fun _ s => s.single && ["PATCH /rooms/opens/:id", "PUT /rooms/opens/:id", "PATCH /rooms/closeds/:id", "PUT /rooms/closeds/:id", "DELETE /rooms/:id"].contains s.req.route &&
      (match s.req.paramInt "id" with | some r => roomTouched s r | none => false),
    concl := fun _ s =>
      let u := who s.pre s.req
      admin s.pre u || (match s.req.paramInt "id" with | some r => (roomRow? s.pre r).any (fun x => vi x.creator_id == u) | none => false),
    why := fun _ s => s!"actor {who s.pre s.req}; {diffSummary s.pre s.post}" },
  { id := "room.direct_destroy.member",
    source := "app/controllers/rooms/directs_controller.rb:31 (all users in a direct room can administer it)",
    says := "a direct room is destroyed through DELETE /rooms/directs/:id only by one of its members",
    hyp := fun _ s => s.single && s.req.route == "DELETE /rooms/directs/:id" && (match s.req.paramInt "id" with | some r => roomTouched s r | none => false),
    concl := fun _ s => match s.req.paramInt "id" with
      | some r => memberOf s.pre (who s.pre s.req) r && isDirect s.pre r
      | none => false },
  { id := "room.create.restricted",
    source := "app/controllers/rooms_controller.rb:37 ensure_permission_to_create_rooms (settings.restrict_room_creation_to_administrators)",
    says := "while room creation is restricted to administrators, only an administrator creates an open or closed room",
    hyp := fun _ s => s.single && ["POST /rooms/opens", "POST /rooms/closeds"].contains s.req.route && !(inserted s.pre.rooms s.post.rooms).isEmpty,
    concl := fun _ s => !restricted s.pre || admin s.pre (who s.pre s.req),
    why := fun _ s => s!"restricted={restricted s.pre}, actor {who s.pre s.req}" },
  -- Deactivation and bans
  { id := "deactivated.clean",
    source := "app/models/user.rb:57 deactivate (push_subscriptions, searches, sessions .delete_all)",
    says := "a deactivated user has no sessions, push subscriptions or searches",
    hyp := fun _ s => s.post.users.any (·.status == .int 1),
    concl := fun _ s => deactivatedClean s.pre && deactivatedClean s.post,
    why := fun _ s => s!"{(s.post.users.filter (·.status == .int 1)).map (fun u => (vi u.id, (s.post.sessions.filter (·.user_id == u.id)).length, (s.post.push_subscriptions.filter (·.user_id == u.id)).length, (s.post.searches.filter (·.user_id == u.id)).length))} (user, sessions, push, searches)" },
  { id := "deactivated.leaves_shared_rooms",
    source := "app/models/user.rb:61 deactivate (memberships.without_direct_rooms.delete_all)",
    says := "when a user is deactivated, they are left with memberships in direct rooms only",
    hyp := fun _ s => s.post.users.any (fun u => u.status == .int 1 && s.pre.users.any (fun x => x.id == u.id && x.status != .int 1)),
    concl := fun _ s => (s.post.users.filter (fun u => u.status == .int 1 && s.pre.users.any (fun x => x.id == u.id && x.status != .int 1))).all (fun u => (sharedRoomsOf s.post u).isEmpty),
    why := fun _ s => s!"{(s.post.users.filter (·.status == .int 1)).map (fun u => (vi u.id, sharedRoomsOf s.post u))}" },
  { id := "deactivated.no_shared_memberships",
    source := "app/models/user.rb:61 deactivate; rooms/closeds_controller.rb:62 grantees = User.where(id: grantee_ids) (not .active)",
    says := "a deactivated user is never a member of a room that is not direct",
    hyp := fun _ s => s.post.users.any (·.status == .int 1),
    concl := fun _ s => [s.pre, s.post].all (fun st => (st.users.filter (·.status == .int 1)).all (fun u => (sharedRoomsOf st u).isEmpty)),
    why := fun _ s => s!"{(s.post.users.filter (·.status == .int 1)).map (fun u => (vi u.id, sharedRoomsOf s.post u))} (user, shared rooms)" },
  { id := "banned.no_sessions",
    source := "app/models/user/bannable.rb:37 apply_ban (sessions.delete_all); session.rb:16 user_can_still_sign_in",
    says := "a banned user has no sessions",
    hyp := fun _ s => s.post.users.any (·.status == .int 2),
    concl := fun _ s => [s.pre, s.post].all (fun st => (st.users.filter (·.status == .int 2)).all (fun u => !st.sessions.any (·.user_id == u.id))) },
  { id := "banned_ip.refused",
    source := "app/controllers/concerns/block_banned_requests.rb:5 reject_banned_ip (head :too_many_requests unless safe_request?)",
    says := "a non-GET request from a banned address (signed in, same-origin) is answered 429 and changes nothing",
    hyp := fun _ s => s.single && s.req.verb != "GET" && s.req.server == "main" && !s.req.bot && s.req.site != "cross-site" &&
      signedIn s.pre s.req && bannedIp s.pre s.req.ip,
    concl := fun _ s => s.resp.status == 429 && s.pre == s.post,
    why := fun _ s => diffSummary s.pre s.post },
  -- Credentials
  { id := "password.change_ends_sessions",
    source := "app/models/user.rb:30 after_update :sign_out_all_sessions (a new password ... ends every session)",
    says := "when a user's password changes, every session that user had before the request is gone",
    hyp := fun _ s => s.pre.users.any (fun u => (findId s.post.users (vi u.id)).any (·.password_digest != u.password_digest)),
    concl := fun _ s => (s.pre.users.filter (fun u => (findId s.post.users (vi u.id)).any (·.password_digest != u.password_digest))).all (fun u =>
      (s.pre.sessions.filter (·.user_id == u.id)).all (fun x => !hasIdV s.post.sessions x.id)),
    why := fun _ s => diffSummary s.pre s.post },
  { id := "reset_token.once.race",
    source := "app/models/user.rb:32 reset_password (the token is checked inside the transaction ... two resets with the same token can't both pass)",
    says := "of two simultaneous uses of one password-reset token, at most one is accepted",
    hyp := fun _ s => s.kind == "race" && s.reqs.length == 2 && s.reqs.all isResetUse &&
      (s.reqs.map (·.param "token")).eraseDups.length == 1,
    concl := fun _ s => (s.resps.filter resetSuccess).length ≤ 1,
    why := fun _ s => s!"responses {s.resps.map (fun p => (p.status, p.location))}" },
  { id := "reset_token.once",
    source := "app/models/user.rb:26 has_secure_password reset_token: (bound to the password salt); sessions/password_resets_controller.rb update",
    says := "a password-reset token that was accepted once is refused afterwards and changes nothing",
    hyp := fun ctx s => s.single && isResetUse s.req && ctx.ever "reset_ok" [tokHash s.req],
    concl := fun _ s => !resetSuccess s.resp && s.pre.users == s.post.users,
    why := fun _ s => s!"{s.resp.status} {s.resp.location}; {diffSummary s.pre s.post}" },
  -- Unread state
  -- Over-claim fixed: a bot with a failing webhook answers "Failed to respond"
  -- in the same step (webhook.rb:24), and that reply rightly marks the human
  -- poster unread. The law now covers rooms where the step added messages by
  -- the poster only.
  { id := "unread.not_poster",
    source := "app/models/room.rb:77 unread_memberships (where.not(user: message.creator))",
    says := "posting a message never marks the poster's own membership unread (when nobody else posted in that room in the same step)",
    hyp := fun _ s => (inserted s.pre.messages s.post.messages).any (fun m => soloPost s m &&
      unreadNull s.pre (vi m.creator_id) (vi m.room_id) && (membership? s.pre (vi m.creator_id) (vi m.room_id)).isSome),
    concl := fun _ s => (inserted s.pre.messages s.post.messages).all (fun m => !soloPost s m ||
      !unreadNull s.pre (vi m.creator_id) (vi m.room_id) || unreadNull s.post (vi m.creator_id) (vi m.room_id)) },
  { id := "unread.invisible",
    source := "app/models/room.rb:77 unread_memberships (memberships.visible); membership.rb:16 scope :visible",
    says := "a membership whose involvement is invisible is never marked unread",
    hyp := fun _ s => s.pre.memberships.any (fun m => m.involvement == .text "invisible" && m.unread_at.isNull &&
      (findId s.post.memberships (vi m.id)).any (·.involvement == .text "invisible")),
    concl := fun _ s => (s.pre.memberships.filter (fun m => m.involvement == .text "invisible" && m.unread_at.isNull)).all (fun m =>
      (findId s.post.memberships (vi m.id)).all (fun n => n.involvement != .text "invisible" || n.unread_at.isNull)) },
  { id := "unread.keeps_earlier",
    source := "app/models/room.rb:74 (members who are unread already stay as they are. Directs keep touching them all)",
    says := "in a room that is not direct, a membership that is unread keeps its earlier unread_at (until read)",
    hyp := fun _ s => s.pre.memberships.any (fun m => !m.unread_at.isNull && !isDirect s.pre (vi m.room_id) &&
      (findId s.post.memberships (vi m.id)).any (!·.unread_at.isNull)),
    concl := fun _ s => (s.pre.memberships.filter (fun m => !m.unread_at.isNull && !isDirect s.pre (vi m.room_id))).all (fun m =>
      (findId s.post.memberships (vi m.id)).all (fun n => n.unread_at.isNull || n.unread_at == m.unread_at)) },
  -- Presence (Action Cable)
  { id := "presence.counts_tabs",
    source := "app/models/membership/connectable.rb:24 present (with_lock ... so they take turns instead of losing a change)",
    says := "when k tabs of a disconnected member subscribe to the room's presence at once, the membership counts k connections",
    hyp := fun _ s => s.kind == "presence" && (s.extra.lookup "confirmed").getD 0 > 0 &&
      (membership? s.pre ((s.extra.lookup "user").getD 0) ((s.extra.lookup "room").getD 0)).any (·.connected_at.isNull),
    concl := fun _ s => (membership? s.post ((s.extra.lookup "user").getD 0) ((s.extra.lookup "room").getD 0)).all
      (fun m => m.connections == .int ((s.extra.lookup "confirmed").getD 0)),
    why := fun _ s => s!"confirmed {(s.extra.lookup "confirmed").getD 0}, connections {(membership? s.post ((s.extra.lookup "user").getD 0) ((s.extra.lookup "room").getD 0)).map (·.connections)}" },
  { id := "presence.closed",
    source := "app/models/membership/connectable.rb:35 disconnected (with_lock, connected_at nil once connections < 1)",
    says := "when every tab closes, the membership has no connections and is disconnected",
    hyp := fun _ s => s.kind == "presence_close" && (membership? s.post ((s.extra.lookup "user").getD 0) ((s.extra.lookup "room").getD 0)).isSome,
    concl := fun _ s => (membership? s.post ((s.extra.lookup "user").getD 0) ((s.extra.lookup "room").getD 0)).all
      (fun m => m.connections == .int 0 && m.connected_at.isNull),
    why := fun _ s => s!"{(membership? s.post ((s.extra.lookup "user").getD 0) ((s.extra.lookup "room").getD 0)).map (fun m => (m.connections, m.connected_at))}" },
  -- Derived data kept by triggers and callbacks
  { id := "rooms.messages_count",
    source := "app/models/room/messages_count.rb:1 (Keeps rooms.messages_count correct for ordinary SQLite writes)",
    says := "every room's messages_count equals the number of its messages, in every state observed",
    hyp := fun _ s => !s.post.rooms.isEmpty,
    concl := fun _ s => (s.pre :: s.post :: s.mids).all (fun st => st.rooms.all (fun r => r.messages_count == .int (st.messages.filter (·.room_id == r.id)).length)) },
  { id := "search_index.matches_messages",
    source := "app/models/message/searchable.rb:6,7 and message.rb:52 record_creation → create_in_index",
    says := "after every step the full-text index has exactly one entry per message",
    hyp := fun _ s => !s.post.messages.isEmpty,
    concl := fun _ s => (s.post.message_search_index.map (vi ·.rowid)).mergeSort (· ≤ ·) == (s.post.messages.map (vi ·.id)).mergeSort (· ≤ ·) }
]

end Hand

instance : AppState App.State := ⟨App.ids, Hand.facts, Hand.stepFacts⟩
