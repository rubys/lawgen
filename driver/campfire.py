"""campfire — the driver's Campfire vocabulary: who the actors are and what
requests they send. HTTP in, SQLite state out: nothing here depends on the
implementation under test, only on Campfire's routes, forms and pages
(which every port reproduces).

Phases:
  setup   first run, joins, second browsers, a bot, a few rooms
  sweep   every live route from routes.json, as: no one, a bot key, a
          cross-site page (writes), a member with good / foreign / absent
          ids, a non-administrator on administrator routes. These requests
          are refusals or reads, so the sweep is safe to run on any state.
  explore a Hypothesis state machine whose single rule draws a seed and
          performs one weighted action (lawgen's PRNG trick: Hypothesis'
          own early draws are minimal and made rare branches common)
  races   paired concurrent requests: two direct-room creations for the
          same people, two uses of one reset token, deactivation racing
          the victim's own writes
"""
import json
import os
import random
import re
import time
import uuid

from hypothesis import settings, HealthCheck, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule, run_state_machine_as_test

import lawdriver as L
from lawdriver import Call, Slot

PASSWORD = "secret-password-1"
TURBO = "text/vnd.turbo-stream.html, text/html, application/xhtml+xml"
NAMES = ["Ada Admin", "Bo Brown", "Cy Chen", "Di Diaz", "Ed Eto", "Flo Fox", "Gus Gil", "Hal Hu", "Ivy Ito", "Jo Jun", "Kai Kim", "Lu Li"]
MAX_USERS = 11


import base64 as _b64
PNG_1X1 = _b64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

class Campfire:
    def __init__(self, world, routes, rng):
        self.w = world
        self.routes = {r["key"]: r for r in routes}
        self.rnd = rng
        self.users = {}       # uid -> dict(name, email, password, slots=[Slot, Slot])
        self.bot = None       # (uid, key)
        self.mark = 0
        self.ipn = 0
        self.resets = {}      # email -> [times]
        self.used_tokens = []
        self.stats = {}

    # ------------------------------------------------ helpers
    def note(self, k):
        self.stats[k] = self.stats.get(k, 0) + 1

    def ip(self):
        self.ipn += 1
        n = self.ipn
        return f"{['203.0.113', '198.51.100', '192.0.2'][(n // 250) % 3]}.{n % 250 + 1}"

    def next_mark(self):
        self.mark += 1
        return self.mark

    def body(self):
        n = self.next_mark()
        words = self.rnd.choice(["hello there", "on it", "see <b>this</b>", "ok & done", "lunch?", "ship it", "thanks!"])
        return n, f"<div>qz{n}x {words}</div>"

    def state(self):
        return self.w.state()

    def run(self, kind, calls, **kw):
        if isinstance(calls, Call):
            calls = [calls]
        return self.w.run(kind, calls, **kw)

    def slots(self, active_only=True):
        st_ = self.state()
        status = {u["id"]: u["status"] for u in st_["users"]}
        out = []
        for uid, u in self.users.items():
            if active_only and status.get(uid) != 0:
                continue
            out.extend(s for s in u["slots"] if s.sid)
        return out

    def any_slot(self):
        s = self.slots()
        return self.rnd.choice(s) if s else None

    def admin_slot(self, st_):
        admins = {u["id"] for u in st_["users"] if u["role"] == 1 and u["status"] == 0}
        cands = [s for s in self.slots() if s.uid in admins]
        return self.rnd.choice(cands) if cands else None

    def member_rooms(self, st_, uid):
        return sorted({m["room_id"] for m in st_["memberships"] if m["user_id"] == uid})

    def nonmember_rooms(self, st_, uid):
        mine = set(self.member_rooms(st_, uid))
        return [r["id"] for r in st_["rooms"] if r["id"] not in mine]

    def absent(self, st_, table):
        return max([r["id"] for r in st_[table]] + [0]) + self.rnd.randint(100, 900)

    def pick_room(self, st_, uid, p_member=0.8):
        r = self.rnd.random()
        mine, other = self.member_rooms(st_, uid), self.nonmember_rooms(st_, uid)
        if r < p_member and mine:
            return self.rnd.choice(mine)
        if r < 0.95 and other:
            return self.rnd.choice(other)
        return self.absent(st_, "rooms")

    def messages_in(self, st_, rid):
        return [m for m in st_["messages"] if m["room_id"] == rid]

    def email_of(self, uid):
        """The address stored now (a profile edit may have changed it)."""
        row = next((u for u in self.state()["users"] if u["id"] == uid), None)
        return (row or {}).get("email_address") or self.users[uid]["email"]

    def login(self, slot, password=None, tag="login"):
        email = self.email_of(slot.uid)
        slot.http.cookies.clear()
        slot.sid = 0
        slot.ip = self.ip()
        return self.run("single", Call("POST", "POST /session", {}, attrs=[("email_address", email), ("password", password or self.users[slot.uid]["password"])], actor=slot, tag=tag))

    # ------------------------------------------------ setup
    def setup(self):
        a = Slot(0, "Ada", self.ip())
        rec = self.run("single", Call("POST", "POST /first_run", {}, attrs=[("user[name]", NAMES[0]), ("user[email_address]", "ada@example.com"), ("user[password]", PASSWORD)], actor=a, tag="setup"))
        st_ = rec["post"]
        uid = st_["users"][0]["id"]
        a.uid = uid
        a.sid = st_["sessions"][0]["id"] if st_["sessions"] else 0
        self.users[uid] = {"name": NAMES[0], "email": "ada@example.com", "password": PASSWORD, "slots": [a]}
        for i in range(1, 5):
            self.join(i)
        # a second browser for everyone
        for uid, u in list(self.users.items()):
            s = Slot(uid, u["name"].split()[0] + "2", self.ip())
            u["slots"].append(s)
            self.login(s, tag="setup")
        # a bot
        adm = self.users[uid0(self)]["slots"][0]
        self.run("single", Call("POST", "POST /account/bots", {}, attrs=[("user[name]", "Robo Bot"), ("user[webhook_url]", "http://127.0.0.1:9/hook")], actor=adm, tag="setup"))
        self.refresh_bot()
        st_ = self.state()
        ids = [u for u in self.users]
        # a closed room with three people, a direct room
        self.run("single", Call("POST", "POST /rooms/closeds", {}, attrs=[("room[name]", "rn-closed")] + [("user_ids[]", str(x)) for x in ids[:3]], actor=adm, tag="setup"))
        self.run("single", Call("POST", "POST /rooms/directs", {}, attrs=[("user_ids[]", str(ids[1]))], actor=adm, tag="setup"))
        for s in self.slots()[:4]:
            self.post_message(s, force_member=True)

    def join(self, i, code=None, tag="join"):
        st_ = self.state()
        code = code or st_["accounts"][0]["join_code"]
        name = NAMES[i % len(NAMES)] + ("" if i < len(NAMES) else f" {i}")
        email = f"{name.split()[0].lower()}{i}@example.com"
        s = Slot(0, name.split()[0], self.ip())
        rec = self.run("single", Call("POST", "POST /join/:join_code", {"join_code": code},
                                      attrs=[("user[name]", name), ("user[email_address]", email), ("user[password]", PASSWORD)], actor=s, tag=tag))
        new = L_inserted(rec["pre"]["users"], rec["post"]["users"])
        if new:
            s.uid = new[0]["id"]
            self.users[s.uid] = {"name": name, "email": email, "password": PASSWORD, "slots": [s]}
            # the slot's sid was resolved by run(); it has uid 0 at that time, fix
            s.sid = next((x["id"] for x in rec["post"]["sessions"] if x["token"] == s.session_token()), 0)
        return rec

    def refresh_bot(self):
        st_ = self.state()
        bots = [u for u in st_["users"] if u["role"] == 2 and u["status"] == 0 and u["bot_token"]]
        self.bot = (bots[0]["id"], f"{bots[0]['id']}-{bots[0]['bot_token']}") if bots else None

    # ------------------------------------------------ parameter filling for the sweep
    def fill(self, route, st_, slot, variant):
        """Path parameters for a route: 'good' (the actor's own / a member's),
        'foreign' (someone else's: a room the actor is not in, a message of
        another room), 'absent' (no such row)."""
        uid = slot.uid if slot else 0
        params = {}
        path = route["path"]
        mine = self.member_rooms(st_, uid)
        other = self.nonmember_rooms(st_, uid)
        for p in route["path_params"]:
            if p in ("room_id",) or (p == "id" and path.startswith("/rooms")):
                if variant == "absent":
                    params[p] = self.absent(st_, "rooms")
                elif variant == "foreign" and other:
                    params[p] = self.rnd.choice(other)
                else:
                    cands = mine
                    if "/directs" in path:
                        cands = [r for r in mine if any(x["id"] == r and x["type"] == "Rooms::Direct" for x in st_["rooms"])] or mine
                    elif "/opens" in path or "/closeds" in path:
                        cands = [r for r in mine if any(x["id"] == r and x["type"] != "Rooms::Direct" for x in st_["rooms"])] or mine
                    params[p] = self.rnd.choice(cands) if cands else self.absent(st_, "rooms")
            elif p == "message_id" or (p == "id" and "/messages" in path and not path.endswith("/boosts/:id")):
                room = params.get("room_id")
                msgs = st_["messages"]
                if variant == "absent":
                    params[p] = self.absent(st_, "messages")
                elif room is not None:
                    inroom = [m["id"] for m in msgs if m["room_id"] == room]
                    elsewhere = [m["id"] for m in msgs if m["room_id"] != room]
                    pool = elsewhere if variant == "foreign" else inroom
                    params[p] = self.rnd.choice(pool) if pool else self.absent(st_, "messages")
                else:
                    reach = [m["id"] for m in msgs if m["room_id"] in mine]
                    unreach = [m["id"] for m in msgs if m["room_id"] not in mine]
                    pool = unreach if variant == "foreign" else reach
                    params[p] = self.rnd.choice(pool) if pool else self.absent(st_, "messages")
            elif p == "id" and path.endswith("/boosts/:id"):
                bs = [b["id"] for b in st_["boosts"]]
                params[p] = self.rnd.choice(bs) if bs and variant != "absent" else self.absent(st_, "boosts")
            elif p == "user_id":
                if any(path.startswith(x) for x in ("/users/:user_id/sidebar", "/users/:user_id/profile", "/users/:user_id/push_subscriptions", "/users/:user_id/email_address_changes")):
                    params[p] = "me"
                elif variant == "absent":
                    params[p] = self.absent(st_, "users")
                else:
                    others = [u["id"] for u in st_["users"] if u["id"] != uid and u["id"] != uid0(self)]
                    params[p] = self.rnd.choice(others) if others else uid
            elif p == "id" and path.startswith("/users"):
                if path.startswith("/users/:user_id/push_subscriptions"):
                    ps = [x["id"] for x in st_["push_subscriptions"]]
                    params[p] = self.rnd.choice(ps) if ps and variant != "absent" else self.absent(st_, "push_subscriptions")
                else:
                    params[p] = self.absent(st_, "users") if variant == "absent" else self.rnd.choice([u["id"] for u in st_["users"]])
            elif p == "push_subscription_id":
                ps = [x["id"] for x in st_["push_subscriptions"]]
                params[p] = self.rnd.choice(ps) if ps and variant != "absent" else self.absent(st_, "push_subscriptions")
            elif p == "id" and path.startswith("/account/users"):
                others = [u["id"] for u in st_["users"] if u["id"] != uid0(self) and u["role"] != 2]
                params[p] = self.absent(st_, "users") if variant == "absent" or not others else self.rnd.choice(others)
            elif p in ("bot_id",) or (p == "id" and path.startswith("/account/bots")):
                bots = [u["id"] for u in st_["users"] if u["role"] == 2]
                params[p] = self.absent(st_, "users") if variant == "absent" or not bots else self.rnd.choice(bots)
            elif p == "id" and path.startswith("/account/custom_emojis"):
                params[p] = self.absent(st_, "custom_emojis")
            elif p in ("id", "import_id") and path.startswith("/account/imports"):
                params[p] = self.rnd.randint(1, 50)
            elif p == "token":
                params[p] = "lawgen-not-a-token"
            elif p == "join_code":
                params[p] = st_["accounts"][0]["join_code"] if variant != "absent" else "nope-nope-nope"
            elif p == "bot_key":
                params[p] = self.bot[1] if self.bot and variant != "absent" else "0-nokey"
            elif p == "id" and path.startswith("/qr_code"):
                params[p] = "aHR0cDovL2V4YW1wbGUuY29t"
            else:
                params[p] = self.rnd.randint(1, 30)
        return params

    def sweep(self, admin_writes=False):
        """Every live route, as the refusal variants. Writes are sent only
        where they must be refused (no session, bot key on a human route,
        cross-site page, non-administrator, foreign/absent ids)."""
        shard, shards = int(os.environ.get("LAWGEN_SHARD", "0")), int(os.environ.get("LAWGEN_SHARDS", "1"))
        for n, (key, route) in enumerate(self.routes.items()):
            if n % shards != shard:
                continue   # parallel runs split the sweep: each instance takes every N-th route
            verb = route["verb"]
            filters = route["filters"]
            st_ = self.state()
            m = self.any_slot()
            nonadmin = [s for s in self.slots() if not any(u["id"] == s.uid and u["role"] == 1 for u in st_["users"])]
            na = self.rnd.choice(nonadmin) if nonadmin else None
            accept = TURBO if ("refresh" in key or (verb == "POST" and key.endswith("/messages")) or (verb == "DELETE" and "/messages/" in key)) else "text/html"
            # no one
            self.run("single", Call(verb, key, self.fill(route, st_, m, "good"), actor=None, tag="sweep:anon", accept=accept))
            # a bot key on the header
            if self.bot:
                self.run("single", Call(verb, key, self.fill(route, st_, None, "good"), bot=self.bot, bot_header=True, tag="sweep:bot", accept=accept))
            if verb == "GET":
                for s in [m, self.admin_slot(st_)]:
                    if s:
                        self.run("single", Call(verb, key, self.fill(route, st_, s, "good"), actor=s, tag="sweep:get", accept=accept))
                for v in ("foreign", "absent"):
                    if na and route["path_params"]:
                        self.run("single", Call(verb, key, self.fill(route, st_, na, v), actor=na, tag=f"sweep:{v}", accept=accept))
            else:
                if m:
                    self.run("single", Call(verb, key, self.fill(route, st_, m, "good"), actor=m, site="cross-site", tag="sweep:csrf", accept=accept))
                if na and "ensure_can_administer" in filters:
                    self.run("single", Call(verb, key, self.fill(route, st_, na, "good"), actor=na, tag="sweep:nonadmin", accept=accept))
                for v in ("foreign", "absent"):
                    if na and route["path_params"] and not key.startswith("POST /join"):
                        self.run("single", Call(verb, key, self.fill(route, st_, na, v), actor=na, tag=f"sweep:{v}", accept=accept))
            # a signed-in user on the signed-out-only routes
            if "redirect_signed_in_user_to_root" in filters and m:
                self.run("single", Call(verb, key, self.fill(route, st_, m, "good"), actor=m, tag="sweep:signedin", accept=accept))

    # ------------------------------------------------ actions (one or a few steps each)
    def post_message(self, s, force_member=False, room=None):
        st_ = self.state()
        rid = room or (self.rnd.choice(self.member_rooms(st_, s.uid)) if force_member and self.member_rooms(st_, s.uid) else self.pick_room(st_, s.uid, 0.85))
        n, html = self.body()
        return self.run("single", Call("POST", "POST /rooms/:room_id/messages", {"room_id": rid}, attrs=[("message[body]", html), ("message[client_message_id]", str(uuid.uuid4()))], actor=s, accept=TURBO, tag="post_message"))

    def bot_post(self):
        if not self.bot:
            return
        st_ = self.state()
        rid = self.pick_room(st_, self.bot[0], 0.7)
        n = self.next_mark()
        if self.rnd.random() < 0.5:
            c = Call("POST", "POST /rooms/:room_id/:bot_key/messages", {"room_id": rid, "bot_key": self.bot[1]}, raw=f"qz{n}x from the bot", bot=self.bot, tag="bot_post", accept="application/json")
        else:
            c = Call("POST", "POST /rooms/:room_id/bot/messages", {"room_id": rid}, raw=f"qz{n}x from the bot", bot=self.bot, bot_header=True, tag="bot_post", accept="application/json")
        self.run("single", c)

    def pick_message(self, st_, s):
        mine = self.member_rooms(st_, s.uid)
        msgs = st_["messages"]
        own = [m for m in msgs if m["creator_id"] == s.uid]
        reach = [m for m in msgs if m["room_id"] in mine]
        r = self.rnd.random()
        pool = own if r < 0.4 else (reach if r < 0.85 else msgs)
        pool = pool or msgs
        if not pool:
            return None, None
        m = self.rnd.choice(pool)
        room = m["room_id"]
        if self.rnd.random() < 0.08:
            room = self.rnd.choice([x["id"] for x in st_["rooms"]])
        return m, room

    def edit_message(self, s):
        st_ = self.state()
        m, room = self.pick_message(st_, s)
        if not m:
            return
        n, html = self.body()
        self.run("single", Call("PATCH", "PATCH /rooms/:room_id/messages/:id", {"room_id": room, "id": m["id"]}, attrs=[("message[body]", html)], actor=s, tag="edit_message"))

    def delete_message(self, s):
        st_ = self.state()
        m, room = self.pick_message(st_, s)
        if m:
            self.run("single", Call("DELETE", "DELETE /rooms/:room_id/messages/:id", {"room_id": room, "id": m["id"]}, actor=s, accept=TURBO, tag="delete_message"))

    def view_message(self, s):
        st_ = self.state()
        m, room = self.pick_message(st_, s)
        if m:
            k = self.rnd.choice(["GET /rooms/:room_id/messages/:id", "GET /rooms/:room_id/messages/:id/edit", "GET /rooms/:room_id/@:message_id"])
            p = {"room_id": room, ("message_id" if "@" in k else "id"): m["id"]}
            self.run("single", Call("GET", k, p, actor=s, tag="view_message"))

    def view_room(self, s, rid=None, tag="view_room"):
        st_ = self.state()
        rid = rid or self.pick_room(st_, s.uid, 0.75)
        return self.run("single", Call("GET", "GET /rooms/:id", {"id": rid}, actor=s, tag=tag))

    def messages_index(self, s, rid=None, tag="messages_index"):
        st_ = self.state()
        rid = rid or self.pick_room(st_, s.uid, 0.75)
        q = {}
        msgs = self.messages_in(st_, rid)
        r = self.rnd.random()
        if msgs and r < 0.35:
            q["before"] = self.rnd.choice(msgs)["id"]
        elif msgs and r < 0.6:
            q["after"] = self.rnd.choice(msgs)["id"]
        return self.run("single", Call("GET", "GET /rooms/:room_id/messages", {"room_id": rid}, query=q, actor=s, tag=tag))

    def refresh(self, s, rid=None, tag="refresh"):
        st_ = self.state()
        rid = rid or self.pick_room(st_, s.uid, 0.75)
        since = int((time.time() - self.rnd.choice([5, 60, 3600, 86400])) * 1000)
        shown = ",".join(str(m["id"]) for m in self.messages_in(st_, rid)[-5:])
        return self.run("single", Call("GET", "GET /rooms/:room_id/refresh", {"room_id": rid}, query={"since": since, "shown": shown}, actor=s, accept=TURBO, tag=tag))

    def involvement(self, s):
        st_ = self.state()
        rid = self.pick_room(st_, s.uid, 0.9)
        if self.rnd.random() < 0.3:
            self.run("single", Call("GET", "GET /rooms/:room_id/involvement", {"room_id": rid}, actor=s, tag="involvement"))
        else:
            v = self.rnd.choice(["invisible", "nothing", "mentions", "everything", "invisible"])
            self.run("single", Call("PATCH", "PATCH /rooms/:room_id/involvement", {"room_id": rid}, attrs=[("involvement", v)], actor=s, tag="involvement"))

    def boost(self, s):
        st_ = self.state()
        m, _ = self.pick_message(st_, s)
        if not m:
            return
        r = self.rnd.random()
        mine = [b for b in st_["boosts"] if b["booster_id"] == s.uid]
        if r < 0.5:
            self.run("single", Call("POST", "POST /messages/:message_id/boosts", {"message_id": m["id"]}, attrs=[("boost[content]", self.rnd.choice(["👍", "🎉", "ok", "+1"]))], actor=s, tag="boost"))
        elif r < 0.75 and st_["boosts"]:
            b = self.rnd.choice(mine or st_["boosts"])
            self.run("single", Call("DELETE", "DELETE /messages/:message_id/boosts/:id", {"message_id": b["message_id"], "id": b["id"]}, actor=s, accept=TURBO, tag="boost"))
        else:
            self.run("single", Call("GET", "GET /messages/:message_id/boosts", {"message_id": m["id"]}, actor=s, tag="boost"))

    def search(self, s, q=None, tag="search"):
        st_ = self.state()
        if q is None:
            texts = [r["body"] for r in st_["action_text_rich_texts"] if r["body"]]
            marks = [int(x) for t in texts for x in L.MARK_RE.findall(t)]
            q = f"qz{self.rnd.choice(marks)}x" if marks and self.rnd.random() < 0.85 else self.rnd.choice(["hello", "bot", "ship"])
        r = self.rnd.random()
        if r < 0.45:
            return self.run("single", Call("POST", "POST /searches", {}, attrs=[("q", q)], actor=s, tag=tag))
        elif r < 0.92:
            return self.run("single", Call("GET", "GET /searches", {}, query={"q": q}, actor=s, tag=tag))
        return self.run("single", Call("DELETE", "DELETE /searches/clear", {}, actor=s, tag=tag))

    def sidebar(self, s, tag="sidebar"):
        return self.run("single", Call("GET", "GET /users/:user_id/sidebar", {"user_id": "me"}, actor=s, tag=tag))

    def create_room(self, s):
        st_ = self.state()
        kind = self.rnd.choice(["opens", "closeds", "closeds", "directs", "directs"])
        users = [u["id"] for u in st_["users"] if u["id"] != s.uid]
        attrs = []
        if kind != "directs":
            attrs.append(("room[name]", f"rn{self.next_mark()}"))
        if kind != "opens":
            k = self.rnd.randint(1, 3) if kind == "closeds" else self.rnd.choice([1, 1, 1, 2])
            pick = self.rnd.sample(users, min(k, len(users)))
            if kind == "closeds" and self.rnd.random() < 0.8:
                pick.append(s.uid)
            attrs += [("user_ids[]", str(x)) for x in pick]
        self.run("single", Call("POST", f"POST /rooms/{kind}", {}, attrs=attrs, actor=s, tag="create_room"))

    def update_room(self, s, room=None, revoke=None, tag="update_room"):
        st_ = self.state()
        rooms = [r for r in st_["rooms"] if r["type"] != "Rooms::Direct"]
        if not rooms:
            return None
        mine = set(self.member_rooms(st_, s.uid))
        r = room or self.rnd.choice([x for x in rooms if x["id"] in mine] or rooms)
        to = self.rnd.choice(["closeds", "closeds", "opens"]) if revoke is None else "closeds"
        attrs = [("room[name]", f"rn{self.next_mark()}")]
        if to == "closeds":
            members = sorted({m["user_id"] for m in st_["memberships"] if m["room_id"] == r["id"]})
            allu = [u["id"] for u in st_["users"]]
            if revoke is not None:
                keep = [x for x in members if x != revoke]
            else:
                keep = [x for x in members if self.rnd.random() < 0.75]
                keep += [x for x in allu if x not in members and self.rnd.random() < 0.25]
            attrs += [("user_ids[]", str(x)) for x in keep]
        return self.run("single", Call("PATCH", f"PATCH /rooms/{to}/:id", {"id": r["id"]}, attrs=attrs, actor=s, tag=tag),
                        sample=(to == "opens" and self.rnd.random() < 0.5))

    def destroy_room(self, s, rid=None, tag="destroy_room"):
        st_ = self.state()
        if rid is None:
            mine = self.member_rooms(st_, s.uid)
            if not mine:
                return None
            rid = self.rnd.choice(mine)
        direct = any(r["id"] == rid and r["type"] == "Rooms::Direct" for r in st_["rooms"])
        k = "DELETE /rooms/directs/:id" if direct and self.rnd.random() < 0.5 else "DELETE /rooms/:id"
        return self.run("single", Call("DELETE", k, {"id": rid}, actor=s, tag=tag), sample=True)

    def profile(self, s):
        r = self.rnd.random()
        u = self.users[s.uid]
        if r < 0.3:
            self.run("single", Call("GET", "GET /users/:user_id/profile", {"user_id": "me"}, actor=s, tag="profile"))
        elif r < 0.6:
            self.run("single", Call("PATCH", "PATCH /users/:user_id/profile", {"user_id": "me"}, attrs=[("user[bio]", f"bio {self.next_mark()}"), ("user[name]", u["name"])], actor=s, tag="profile"))
        else:
            self.change_password(s)

    def change_password(self, s, tag="change_password"):
        u = self.users[s.uid]
        new = f"pw-{self.next_mark()}-long-enough"
        right = self.rnd.random() < 0.8
        rec = self.run("single", Call("PATCH", "PATCH /users/:user_id/profile", {"user_id": "me"},
                                      attrs=[("user[password]", new), ("user[password_challenge]", u["password"] if right else "wrong-password")], actor=s, tag=tag))
        a = next((x for x in rec["pre"]["users"] if x["id"] == s.uid), {})
        b = next((x for x in rec["post"]["users"] if x["id"] == s.uid), {})
        if a.get("password_digest") != b.get("password_digest"):
            u["password"] = new
        return rec

    def admin_action(self, s):
        st_ = self.state()
        r = self.rnd.random()
        others = [u for u in st_["users"] if u["id"] != uid0(self) and u["role"] != 2]
        if r < 0.15:
            v = self.rnd.choice(["true", "false"])
            self.run("single", Call("PATCH", "PATCH /account", {}, attrs=[("account[settings][restrict_room_creation_to_administrators]", v)], actor=s, tag="account_settings"))
        elif r < 0.3 and others:
            u = self.rnd.choice(others)
            self.run("single", Call("PATCH", "PATCH /account/users/:id", {"id": u["id"]}, attrs=[("user[role]", self.rnd.choice(["administrator", "member", "member"]))], actor=s, tag="role"))
        elif r < 0.45 and others and self.active_humans(st_) > 4:
            u = self.rnd.choice(others)
            self.run("single", Call("DELETE", "DELETE /account/users/:id", {"id": u["id"]}, actor=s, tag="deactivate"), sample=self.rnd.random() < 0.3)
        elif r < 0.6 and others:
            u = self.rnd.choice(others)
            verb = "POST" if u["status"] != 2 or self.rnd.random() < 0.2 else "DELETE"
            if verb == "POST" and self.active_humans(st_) <= 4:
                verb = "DELETE"
            self.run("single", Call(verb, f"{verb} /users/:user_id/ban", {"user_id": u["id"]}, actor=s, tag="ban"))
        elif r < 0.7:
            self.run("single", Call("POST", "POST /account/join_code", {}, actor=s, tag="join_code"))
        elif r < 0.8:
            k = self.rnd.choice(["GET /account/edit", "GET /account/users", "GET /account/bots", "GET /rooms/closeds/new", "GET /rooms/opens/new", "GET /rooms/directs/new", "GET /account/custom_emojis", "GET /account/custom_styles/edit"])
            self.run("single", Call("GET", k, {}, actor=s, tag="admin_get"))
        elif r < 0.9 and self.bot:
            self.run("single", Call("PATCH", "PATCH /account/bots/:bot_id/key", {"bot_id": self.bot[0]}, actor=s, tag="bot_key"))
            self.refresh_bot()
        else:
            if not self.bot:
                hook = [("user[webhook_url]", "http://127.0.0.1:9/hook")] if self.rnd.random() < 0.5 else []
                self.run("single", Call("POST", "POST /account/bots", {}, attrs=[("user[name]", f"Bot {self.next_mark()}")] + hook, actor=s, tag="bot_create"))
            elif self.rnd.random() < 0.3:
                hook = self.rnd.choice(["http://127.0.0.1:9/hook2", ""])
                self.run("single", Call("PATCH", "PATCH /account/bots/:id", {"id": self.bot[0]}, attrs=[("user[name]", f"Bot {self.next_mark()}"), ("user[webhook_url]", hook)], actor=s, tag="bot_update"))
            elif self.rnd.random() < 0.3:
                self.run("single", Call("DELETE", "DELETE /account/bots/:id", {"id": self.bot[0]}, actor=s, tag="bot_delete"))
            self.refresh_bot()

    def custom_emoji(self, s):
        """Add (valid, duplicate, too long, blank, odd characters) or remove a custom emoji."""
        st_ = self.state()
        mine = st_.get("custom_emojis", [])
        if mine and self.rnd.random() < 0.3:
            e = self.rnd.choice(mine)
            self.run("single", Call("DELETE", "DELETE /account/custom_emojis/:id", {"id": e["id"]}, actor=s, tag="emoji_delete"))
            return
        name = self.rnd.choice([f"e{self.next_mark()}", f"e{self.next_mark()}", (mine[0]["name"].upper() if mine else "dup"),
                                "x" * 15, " ", "bad name!", f":E{self.next_mark()}:"])
        self.run("single", Call("POST", "POST /account/custom_emojis", {}, attrs=[("custom_emoji[name]", name)], actor=s, tag="emoji_create",
                                files={"custom_emoji[image]": ("e.png", PNG_1X1, "image/png")}))

    def active_humans(self, st_):
        return sum(1 for u in st_["users"] if u["status"] == 0 and u["role"] != 2)

    def push(self, s):
        st_ = self.state()
        mine = [p for p in st_["push_subscriptions"] if p["user_id"] == s.uid]
        if mine and self.rnd.random() < 0.3:
            self.run("single", Call("DELETE", "DELETE /users/:user_id/push_subscriptions/:id", {"user_id": "me", "id": self.rnd.choice(mine)["id"]}, actor=s, tag="push"))
        elif self.rnd.random() < 0.2:
            self.run("single", Call("GET", "GET /users/:user_id/push_subscriptions", {"user_id": "me"}, actor=s, tag="push"))
        else:
            # an endpoint on a permitted push host, with keys that are not a
            # valid P-256 point, so delivery fails before any connection
            self.run("single", Call("POST", "POST /users/:user_id/push_subscriptions", {"user_id": "me"},
                                    attrs=[("push_subscription[endpoint]", f"https://fcm.googleapis.com/fcm/send/lawgen-{self.next_mark()}"),
                                           ("push_subscription[p256dh_key]", "not-a-key"), ("push_subscription[auth_key]", "not-a-key")], actor=s, tag="push"))

    def session_action(self, s):
        r = self.rnd.random()
        if r < 0.35:
            self.run("single", Call("DELETE", "DELETE /session", {}, actor=s, tag="logout"))
        else:
            self.login(s, password=None if r < 0.9 else "wrong-password")

    def relogin_all(self):
        """Signed-out browsers of users who may sign in sign in again."""
        st_ = self.state()
        for uid, u in self.users.items():
            row = next((x for x in st_["users"] if x["id"] == uid), None)
            if not row or row["status"] != 0:
                continue
            for s in u["slots"]:
                if not s.sid and self.rnd.random() < 0.7:
                    self.login(s)

    def misc_get(self, s):
        st_ = self.state()
        k = self.rnd.choice(["GET /", "GET /rooms", "GET /users/:id", "GET /autocompletable/users", "GET /webmanifest", "GET /rooms/closeds/:id/edit", "GET /rooms/opens/:id/edit", "GET /rooms/directs/:id/edit", "GET /users/:user_id/profile"])
        p, q = {}, {}
        if k == "GET /users/:id":
            p["id"] = self.rnd.choice([u["id"] for u in st_["users"]])
        elif k == "GET /autocompletable/users":
            q["query"] = self.rnd.choice(["", "a", "Bo", "o"])
        elif ":id" in k:
            p["id"] = self.pick_room(st_, s.uid, 0.8)
        elif k == "GET /users/:user_id/profile":
            p["user_id"] = "me"
        self.run("single", Call("GET", k, p, query=q, actor=s, tag="misc_get"))

    def password_reset(self, concurrent=False, reuse=False):
        st_ = self.state()
        cands = [u for u in st_["users"] if u["status"] == 0 and u["role"] != 2 and u["id"] in self.users]
        if not cands:
            return
        u = self.rnd.choice(cands)
        email_ = u["email_address"]   # the stored address: a profile edit may have changed it
        now = time.time()
        times = [t for t in self.resets.get(email_, []) if now - t < 900]
        if reuse and self.used_tokens:
            tok, uid = self.rnd.choice(self.used_tokens)
            a = Slot(0, "anon", self.ip())
            self.run("single", Call("PUT", "PUT /session/password_resets/:token", {"token": tok}, attrs=[("password", f"pw-{self.next_mark()}-again")], actor=a, tag="reset_reuse"))
            return
        if len(times) >= 3:
            return
        self.resets[email_] = times + [now]
        a = Slot(0, "anon", self.ip())
        since = time.time()
        self.run("single", Call("POST", "POST /session/password_resets", {}, attrs=[("email_address", email_)], actor=a, tag="reset_request"))
        m = self.w.mailbox.wait_for(email_, since, r"/session/password_resets/([A-Za-z0-9_\-=%.]+)")
        if not m:
            self.note("reset_mail_missing")
            return
        tok = m.group(1)
        self.run("single", Call("GET", "GET /session/password_resets/:token", {"token": tok}, actor=a, tag="reset_show"))
        if concurrent:
            b = Slot(0, "anon", self.ip())
            calls = [Call("PUT", "PUT /session/password_resets/:token", {"token": tok}, attrs=[("password", f"pw-{self.next_mark()}-a")], actor=a, tag="reset_race"),
                     Call("PATCH", "PATCH /session/password_resets/:token", {"token": tok}, attrs=[("password", f"pw-{self.next_mark()}-b")], actor=b, tag="reset_race")]
            rec = self.run("race", calls)
            self.note("reset_race")
            if calls[0].attrs and rec["resps"][0]["t1"] > rec["resps"][1]["t0"] and rec["resps"][1]["t1"] > rec["resps"][0]["t0"]:
                self.note("reset_race_overlap")
        else:
            rec = self.run("single", Call("PUT", "PUT /session/password_resets/:token", {"token": tok}, attrs=[("password", f"pw-{self.next_mark()}-r")], actor=a, tag="reset_use"))
        # whichever password is now stored: the driver learns it by trying them
        a_ = next(x for x in rec["pre"]["users"] if x["id"] == u["id"])
        b_ = next(x for x in rec["post"]["users"] if x["id"] == u["id"])
        if a_["password_digest"] != b_["password_digest"]:
            for c in (rec_calls(rec)):
                pass
            self.used_tokens.append((tok, u["id"]))
            self.learn_password(u["id"], [v for r_ in rec["reqs"] for k, v in r_["attrs"] if k == "password"])

    def learn_password(self, uid, candidates):
        for pw in candidates:
            s = Slot(uid, "probe", self.ip())
            rec = self.run("single", Call("POST", "POST /session", {}, attrs=[("email_address", self.email_of(uid)), ("password", pw)], actor=s, tag="learn_password"))
            if rec["resps"][0]["status"] == 302:
                self.users[uid]["password"] = pw
                # keep the probe as this user's browser in place of a signed-out one
                slots = self.users[uid]["slots"]
                for i, x in enumerate(slots):
                    if not x.sid:
                        slots[i] = s
                        break
                return

    # ------------------------------------------------ races
    def race_direct(self):
        st_ = self.state()
        ss = self.slots()
        if len(ss) < 2:
            return
        a = self.rnd.choice(ss)
        others = [u["id"] for u in st_["users"] if u["id"] != a.uid and u["status"] == 0]
        if not others:
            return
        k = self.rnd.choice([1, 1, 2])
        pick = self.rnd.sample(others, min(k, len(others)))
        if self.rnd.random() < 0.5:
            # the same person from two tabs
            b = next((x for x in self.users[a.uid]["slots"] if x is not a and x.sid), a)
            calls = [Call("POST", "POST /rooms/directs", {}, attrs=[("user_ids[]", str(x)) for x in pick], actor=a, tag="race_direct"),
                     Call("POST", "POST /rooms/directs", {}, attrs=[("user_ids[]", str(x)) for x in pick], actor=b, tag="race_direct")]
        else:
            # the two people opening their room with each other at once
            if k != 1 or pick[0] not in self.users:
                return
            bslots = [x for x in self.users[pick[0]]["slots"] if x.sid]
            if not bslots:
                return
            calls = [Call("POST", "POST /rooms/directs", {}, attrs=[("user_ids[]", str(pick[0]))], actor=a, tag="race_direct"),
                     Call("POST", "POST /rooms/directs", {}, attrs=[("user_ids[]", str(a.uid))], actor=bslots[0], tag="race_direct")]
        rec = self.run("race", calls)
        self.note("race_direct")
        r0, r1 = rec["resps"]
        if r0["t1"] > r1["t0"] and r1["t1"] > r0["t0"]:
            self.note("race_direct_overlap")

    def race_deactivate(self):
        st_ = self.state()
        adm = self.admin_slot(st_)
        victims = [s for s in self.slots() if s.uid != uid0(self) and s.uid != (adm.uid if adm else 0)]
        if not adm or not victims or self.active_humans(st_) <= 4:
            return
        v = self.rnd.choice(victims)
        kind = self.rnd.choice(["search", "push", "login", "direct", "closed"])
        if kind == "search":
            vc = Call("POST", "POST /searches", {}, attrs=[("q", f"qz{self.mark}x")], actor=v, tag="race_victim")
        elif kind == "push":
            vc = Call("POST", "POST /users/:user_id/push_subscriptions", {"user_id": "me"}, attrs=[("push_subscription[endpoint]", f"https://fcm.googleapis.com/fcm/send/lawgen-{self.next_mark()}"), ("push_subscription[p256dh_key]", "x"), ("push_subscription[auth_key]", "y")], actor=v, tag="race_victim")
        elif kind == "login":
            s2 = Slot(v.uid, "race", self.ip())
            vc = Call("POST", "POST /session", {}, attrs=[("email_address", self.email_of(v.uid)), ("password", self.users[v.uid]["password"])], actor=s2, tag="race_victim")
        elif kind == "direct":
            vc = Call("POST", "POST /rooms/directs", {}, attrs=[("user_ids[]", str(uid0(self)))], actor=v, tag="race_victim")
        else:
            vc = Call("POST", "POST /rooms/closeds", {}, attrs=[("room[name]", f"rn{self.next_mark()}"), ("user_ids[]", str(v.uid))], actor=v, tag="race_victim")
        calls = [Call("DELETE", "DELETE /account/users/:id", {"id": v.uid}, actor=adm, tag="race_deactivate"), vc]
        self.run("race", calls)
        self.note("race_deactivate_" + kind)

    # ------------------------------------------------ revocation (cache warm, revoke, ask again)
    def revocation(self):
        st_ = self.state()
        adm = self.admin_slot(st_)
        if not adm:
            return
        victims = [s for s in self.slots() if s.uid != adm.uid and s.uid != uid0(self)]
        if not victims:
            return
        v = self.rnd.choice(victims)
        rooms = [r for r in st_["rooms"] if r["id"] in self.member_rooms(st_, v.uid)]
        how = self.rnd.choice(["closed_revise", "closed_revise", "destroy", "deactivate"])
        if how == "closed_revise":
            rooms = [r for r in rooms if r["type"] != "Rooms::Direct" and r["id"] in self.member_rooms(st_, adm.uid)]
        if how == "destroy":
            rooms = [r for r in rooms if r["type"] != "Rooms::Direct" or r["id"] in self.member_rooms(st_, adm.uid)]
            rooms = [r for r in rooms if r["id"] in self.member_rooms(st_, adm.uid)]
        if how == "deactivate" and self.active_humans(st_) <= 4:
            return
        if not rooms:
            return
        room = self.rnd.choice(rooms)
        rid = room["id"]
        # warm every cache the victim's requests go through
        for f in (self.view_room, self.messages_index, self.refresh):
            f(v, rid, tag="revoke_warm")
        self.sidebar(v, tag="revoke_warm")
        if how == "closed_revise":
            self.update_room(adm, room=room, revoke=v.uid, tag="revoke")
        elif how == "destroy":
            self.destroy_room(adm, rid, tag="revoke")
        else:
            self.run("single", Call("DELETE", "DELETE /account/users/:id", {"id": v.uid}, actor=adm, tag="revoke"))
        self.note("revocation_" + how)
        # the victim asks again: same requests, same browser
        self.view_room(v, rid, tag="revoke_after")
        self.messages_index(v, rid, tag="revoke_after")
        self.refresh(v, rid, tag="revoke_after")
        self.post_message(v, room=rid) if self.rnd.random() < 0.3 else None
        self.sidebar(v, tag="revoke_after")

    # ------------------------------------------------ cache transparency
    def cache_compare(self):
        if not self.w.fresh_base:
            return
        s = self.any_slot()
        if not s:
            return
        st_ = self.state()
        rid = self.pick_room(st_, s.uid, 0.9)
        k = self.rnd.choice(["GET /rooms/:id", "GET /rooms/:id", "GET /users/:user_id/sidebar", "GET /searches", "GET /rooms/:room_id/messages", "GET /users/:user_id/sidebar"])
        p, q = {}, {}
        if k == "GET /rooms/:id":
            p["id"] = rid
        elif k == "GET /rooms/:room_id/messages":
            p["room_id"] = rid
        elif k == "GET /users/:user_id/sidebar":
            p["user_id"] = "me"
        else:
            q["q"] = f"qz{self.rnd.randint(1, max(self.mark, 1))}x"
        # twice on the main instance, so the second is served from its cache, then the uncached one
        self.run("single", Call("GET", k, p, query=q, actor=s, tag="cache_warm"))
        self.run("cachecmp", [Call("GET", k, p, query=q, actor=s, tag="cache_main"), Call("GET", k, p, query=q, actor=s, server="fresh", tag="cache_fresh")])

    # ------------------------------------------------ presence (Action Cable)
    def presence(self, s=None, rid=None):
        """k tabs of one user open the room at once (PresenceChannel), then close."""
        st_ = self.state()
        s = s or self.any_slot()
        if not s:
            return
        rooms = [m["room_id"] for m in st_["memberships"] if m["user_id"] == s.uid and m["connected_at"] is None]
        if not rooms:
            return
        rid = rid if rid in rooms else self.rnd.choice(rooms)
        k = self.rnd.choice([2, 3, 4, 4])
        ident = json.dumps({"channel": "PresenceChannel", "room_id": rid})
        socks = []

        def open_():
            nonlocal socks
            socks, conf, rej = L.cable_subscribe_many(self.w.base, s.http.cookies.get_dict(), ident, k, ip=s.ip)
            return {"confirmed": conf, "rejected": rej}
        L.record_custom(self.w, "presence", open_, {"user": s.uid, "room": rid, "tabs": k})
        self.note("presence")

        def close_():
            for ws in socks:
                try:
                    ws.close()
                except Exception:
                    pass
            time.sleep(0.3)
            return {}
        L.record_custom(self.w, "presence_close", close_, {"user": s.uid, "room": rid, "tabs": k})

    # ------------------------------------------------ one weighted action
    def act(self):
        ss = self.slots()
        if len([u for u in self.users if any(x.sid for x in self.users[u]["slots"])]) < 3 or self.rnd.random() < 0.03:
            self.relogin_all()
            ss = self.slots()
        st_ = self.state()
        if self.active_humans(st_) < 5 and len(self.users) < MAX_USERS:
            self.join(len(self.users) + 1)
            return
        if not ss:
            return
        s = self.rnd.choice(ss)
        adm = self.admin_slot(st_)
        acts = [
            (14, lambda: self.post_message(s)), (3, self.bot_post), (5, lambda: self.edit_message(s)), (4, lambda: self.delete_message(s)),
            (3, lambda: self.view_message(s)), (7, lambda: self.view_room(s)), (5, lambda: self.messages_index(s)), (3, lambda: self.refresh(s)),
            (3, lambda: self.involvement(s)), (3, lambda: self.boost(s)), (5, lambda: self.search(s)), (4, lambda: self.sidebar(s)),
            (4, lambda: self.create_room(s)), (4, lambda: self.update_room(s)), (2, lambda: self.destroy_room(s)),
            (3, lambda: self.profile(s)), (5, lambda: self.admin_action(adm if adm and self.rnd.random() < 0.8 else s)),
            (2, lambda: self.push(s)), (2, lambda: self.session_action(s)), (3, lambda: self.misc_get(s)),
            (2, lambda: self.password_reset(concurrent=self.rnd.random() < 0.5, reuse=self.rnd.random() < 0.15)),
            (2, self.race_direct), (2, self.race_deactivate), (3, self.revocation), (4, self.cache_compare),
            (1, lambda: self.join(len(self.users) + 1, code=None if self.rnd.random() < 0.7 else "wrong-code") if len(self.users) < MAX_USERS else None),
            (2, lambda: self.banned_ip_write(s)), (3, lambda: self.presence(s)), (2, lambda: self.custom_emoji(s)),
        ]
        total = sum(w for w, _ in acts)
        x = self.rnd.random() * total
        for w, f in acts:
            x -= w
            if x <= 0:
                f()
                return

    def tour(self):
        """One deterministic pass over the actions the hand-written laws need,
        so a short budget still fires them (the random phase follows)."""
        st_ = self.state()
        adm = self.admin_slot(st_)
        while self.active_humans(self.state()) < 6 and len(self.users) < MAX_USERS:
            self.join(len(self.users) + 1, tag="tour_join")
        self.relogin_all()
        st_ = self.state()
        adm = self.admin_slot(st_)
        others = [x for x in self.slots() if adm is None or x.uid != adm.uid]
        if adm is None or len(others) < 2:
            return
        a, b = others[0], next((x for x in others if x.uid != others[0].uid), others[1])
        shared = [r for r in self.member_rooms(st_, a.uid) if r in self.member_rooms(st_, b.uid)
                  and any(x["id"] == r and x["type"] != "Rooms::Direct" for x in st_["rooms"])]
        if shared:
            r = shared[0]
            # b reads the room (presence marks it read), sets it invisible,
            # then someone else posts there
            self.presence(b, rid=r)
            self.run("single", Call("PATCH", "PATCH /rooms/:room_id/involvement", {"room_id": r}, attrs=[("involvement", "invisible")], actor=b, tag="tour_invisible"))
            self.post_message(a, room=r)
            self.post_message(a, room=r)
            self.run("single", Call("PATCH", "PATCH /rooms/:room_id/involvement", {"room_id": r}, attrs=[("involvement", "everything")], actor=b, tag="tour_invisible"))
            # two users read the same pages back to back, twice
            for _ in range(2):
                for x in (a, b):
                    self.view_room(x, rid=r, tag="tour_cross_read")
                for x in (a, b):
                    self.messages_index(x, rid=r, tag="tour_cross_read")
                for x in (a, b):
                    self.sidebar(x, tag="tour_cross_read")
            for x in (a, b):
                self.search(x, q="ship", tag="tour_cross_read")
        # room creation while restricted
        self.run("single", Call("PATCH", "PATCH /account", {}, attrs=[("account[settings][restrict_room_creation_to_administrators]", "true")], actor=adm, tag="tour_restrict"))
        for route, extra in (("POST /rooms/opens", []), ("POST /rooms/closeds", [("user_ids[]", str(b.uid))])):
            self.run("single", Call("POST", route, {}, attrs=[("room[name]", f"rn{self.next_mark()}")] + extra, actor=a, tag="tour_restrict"))
        self.run("single", Call("PATCH", "PATCH /account", {}, attrs=[("account[settings][restrict_room_creation_to_administrators]", "false")], actor=adm, tag="tour_restrict"))
        # a ban, a write from the banned address, the ban lifted
        st_ = self.state()
        victim = next((x for x in others[::-1] if x.uid not in (a.uid, b.uid)), None)
        if victim:
            self.run("single", Call("POST", "POST /users/:user_id/ban", {"user_id": victim.uid}, actor=adm, tag="tour_ban"))
            self.banned_ip_write(a)
            self.banned_ip_write(b)
            self.run("single", Call("DELETE", "DELETE /users/:user_id/ban", {"user_id": victim.uid}, actor=adm, tag="tour_ban"))
            self.relogin_all()
        # password resets: one used once then again, one used twice at once
        self.password_reset()
        self.password_reset(reuse=True)
        self.password_reset(concurrent=True)
        self.password_reset(concurrent=True)
        # races and presence
        self.race_direct()
        self.race_direct()
        self.presence(a)
        self.presence(b)
        self.revocation()
        self.cache_compare()

    def banned_ip_write(self, s):
        """A write sent from an address that a ban covers (X-Forwarded-For)."""
        st_ = self.state()
        ips = [b["ip_address"] for b in st_["bans"]]
        if not ips:
            return
        ip = self.rnd.choice(ips)
        rid = self.pick_room(st_, s.uid, 0.9)
        n, html = self.body()
        self.run("single", Call("POST", "POST /rooms/:room_id/messages", {"room_id": rid}, attrs=[("message[body]", html)], actor=s, accept=TURBO, ip=ip, tag="banned_ip"))


def uid0(cf):
    return min(cf.users)


def L_inserted(pre, post):
    ids = {r["id"] for r in pre}
    return [r for r in post if r["id"] not in ids]


def rec_calls(rec):
    return []


CF = None


class Machine(RuleBasedStateMachine):
    @rule(seed=st.integers(0, 2**32 - 1))
    def act(self, seed):
        act_with(seed)


SEEDS = []


def act_with(seed):
    # Hypothesis' early draws are minimal (often 0): mix the draw with a
    # step counter, so equal draws still give different actions
    SEEDS.append(seed)
    if os.environ.get("LAWGEN_SEEDS_OUT"):
        with open(os.environ["LAWGEN_SEEDS_OUT"], "a") as f:
            f.write(f"{seed}\n")
    CF.counter = getattr(CF, "counter", 0) + 1
    CF.rnd.seed(seed * 1_000_003 + CF.counter * 7919 + CF.base_seed)
    CF.act()


def main():
    global CF
    base = os.environ["LAWGEN_BASE"]
    fresh = os.environ.get("LAWGEN_FRESH_BASE") or None
    mapping = json.load(open(os.environ["LAWGEN_MAPPING"]))
    routes = json.load(open(os.environ["LAWGEN_ROUTES"]))
    mailbox = L.Mailbox()
    port = int(os.environ["LAWGEN_SMTP_PORT"]) if os.environ.get("LAWGEN_SMTP_PORT") else None
    w = L.World(base, fresh, os.environ["LAWGEN_DB"], mapping, os.environ["LAWGEN_STEPS"], mailbox)
    CF = Campfire(w, routes, random.Random(int(os.environ.get("LAWGEN_SEED", "1"))))
    CF.base_seed = int(os.environ.get("LAWGEN_SEED", "1"))
    if os.environ.get("LAWGEN_SMTP_FD"):
        pass
    t0 = time.time()
    CF.setup()
    phases = {"setup_steps": w.step_no}
    if os.environ.get("LAWGEN_SWEEP", "1") == "1":
        CF.sweep()
    phases["sweep_steps"] = w.step_no - phases["setup_steps"]
    if os.environ.get("LAWGEN_TOUR", "1") == "1":
        CF.tour()
    phases["tour_steps"] = w.step_no - phases["sweep_steps"] - phases["setup_steps"]
    if os.environ.get("LAWGEN_SEEDS_OUT") and os.path.exists(os.environ["LAWGEN_SEEDS_OUT"]):
        os.remove(os.environ["LAWGEN_SEEDS_OUT"])
    if os.environ.get("LAWGEN_REPLAY"):
        # replay: the recorded action seeds of an earlier run, in order, without
        # Hypothesis. Each action still reads the current state to pick its
        # rows, so on an unchanged app this repeats the earlier run's requests.
        for line in open(os.environ["LAWGEN_REPLAY"]):
            if line.strip():
                act_with(int(line))
    else:
        run_state_machine_as_test(Machine, settings=settings(
            max_examples=int(os.environ.get("LAWGEN_EXAMPLES", "10")),
            stateful_step_count=int(os.environ.get("LAWGEN_STEPS_PER_EXAMPLE", "50")),
            deadline=None, database=None, derandomize=True, suppress_health_check=list(HealthCheck),
            print_blob=False, report_multiple_bugs=False))
    if os.environ.get("LAWGEN_SWEEP", "1") == "1":
        CF.sweep()
    phases["total_steps"] = w.step_no
    phases["drive_s"] = round(time.time() - t0, 1)
    json.dump({"phases": phases, "stats": CF.stats}, open(os.environ["LAWGEN_STEPS"] + ".stats.json", "w"), indent=1)
    print(f"campfire driver: {w.step_no} steps; {CF.stats}")


if __name__ == "__main__":
    main()
