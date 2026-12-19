#!/usr/bin/env python3
"""port_repro.py — minimal witnesses for the findings on the ports, run the
same way against a port and against its reference Rails.

    port_repro.py --target rust|spinel|rails --app DIR --seed SEED [--trials N] [NAME ...]

Each scenario starts the target through its adapter on a fresh copy of the
seed, signs up an administrator and a few members through /first_run and
the join link, and prints each request with its status and the rows that
matter. Writes carry Sec-Fetch-Site: same-origin and, when the page the
browser last fetched carried a csrf-token meta tag, X-CSRF-Token: so an
unmodified token-checking Rails (upstream 90b3300) accepts them without the
rails_upstream harness patch.
"""
import argparse
import importlib
import os
import re
import sqlite3
import sys
import threading

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import lawdriver as L  # noqa: E402
from run import free_port, wait_up  # noqa: E402

PW = "secret-password-1"
TOKEN_RE = re.compile(r'<meta name="csrf-token" content="([^"]+)"')
QUIET = threading.local()


class Browser:
    def __init__(self, base, ip):
        self.base, self.ip, self.s, self.token = base, ip, requests.Session(), None

    def req(self, verb, path, data=None, token_from=None):
        if verb != "GET" and token_from:
            self.req("GET", token_from)
        h = {"User-Agent": L.UA, "Sec-Fetch-Site": "same-origin", "X-Forwarded-For": self.ip, "Accept": "text/html",
             "Origin": self.base}
        if verb != "GET" and self.token:
            h["X-CSRF-Token"] = self.token
        r = self.s.request(verb, self.base + path, data=data, headers=h, allow_redirects=False, timeout=60)
        m = TOKEN_RE.search(r.text or "")
        if m:
            self.token = m.group(1)
        if not getattr(QUIET, "on", False) and verb != "GET":
            print(f"    {verb} {path} {data or ''} -> {r.status_code} {r.headers.get('Location', '')}")
        return r


def q(db, sql, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def setup(base, db, members):
    ada = Browser(base, "203.0.113.1")
    ada.req("POST", "/first_run", {"user[name]": "Ada Admin", "user[email_address]": "ada@example.com", "user[password]": PW},
            token_from="/first_run")
    code = q(db, "select join_code from accounts")[0][0]
    out = []
    for i in range(members):
        b = Browser(base, f"203.0.113.{10 + i}")
        email = f"m{i}@example.com"
        b.req("POST", f"/join/{code}", {"user[name]": f"Member {i}", "user[email_address]": email, "user[password]": PW},
              token_from=f"/join/{code}")
        uid = q(db, "select id from users where email_address = ?", email)[0][0]
        out.append((b, uid, email))
    return ada, out


def concurrently(*fns):
    res = [None] * len(fns)
    bar = threading.Barrier(len(fns))

    def go(i, f):
        QUIET.on = True
        bar.wait()
        res[i] = f()
    ts = [threading.Thread(target=go, args=(i, f)) for i, f in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return res


def s_login_vs_deactivate(base, db, trials):
    """an administrator deactivates a member while that member signs in from another browser, at the same moment"""
    ada, members = setup(base, db, trials)
    browsers = {}
    for b, uid, email in members:
        ada.req("GET", f"/users/{uid}")   # the page an admin deletes from (and its token)
        fresh = Browser(base, b.ip.replace("113.", "113.1"))
        fresh.req("GET", "/session/new")
        r1, r2 = concurrently(lambda: ada.req("DELETE", f"/account/users/{uid}"),
                              lambda: fresh.req("POST", "/session", {"email_address": email, "password": PW}))
        print(f"    user {uid}: DELETE /account/users/{uid} -> {r1.status_code}, POST /session -> {r2.status_code} {r2.headers.get('Location', '')}")
        browsers[uid] = fresh
    rows = q(db, "select u.id, u.status, count(s.id) from users u left join sessions s on s.user_id = u.id where u.status = 1 group by u.id")
    bad = [r for r in rows if r[2]]
    print(f"    deactivated users: {len(rows)}; deactivated users holding a session: {len(bad)} {bad}")
    for uid, _, _ in bad:
        print(f"      user {uid} sessions: {q(db, 'select id, created_at from sessions where user_id = ?', uid)}")
        r = browsers[uid].req("GET", "/")
        loc = r.headers.get("Location", "")
        r2 = browsers[uid].req("GET", loc.replace(base, "")) if loc.startswith(base + "/rooms/") else None
        mu = L.META_USER_RE.search(r.text or "")
        print(f"      that browser afterwards: GET / -> {r.status_code} {loc}" + (f" (page for signed-in user {mu.group(1)})" if mu else "") + (f"; GET {loc.replace(base, '')} -> {r2.status_code}, signed in as user {L.META_USER_RE.search(r2.text).group(1) if L.META_USER_RE.search(r2.text) else '?'}" if r2 is not None else ""))
    return bool(bad)


def s_closed_room_vs_deactivate(base, db, trials):
    """an administrator deactivates a member while that member creates a closed room including themselves"""
    ada, members = setup(base, db, trials)
    for b, uid, email in members:
        ada.req("GET", f"/users/{uid}")
        b.req("GET", "/rooms/closeds/new")
        r1, r2 = concurrently(lambda: ada.req("DELETE", f"/account/users/{uid}"),
                              lambda: b.req("POST", "/rooms/closeds", {"room[name]": f"race-{uid}", "user_ids[]": str(uid)}))
        print(f"    user {uid}: DELETE -> {r1.status_code}, POST /rooms/closeds -> {r2.status_code} {r2.headers.get('Location', '')}")
    rows = q(db, "select u.id, r.id, r.type from users u join memberships m on m.user_id = u.id join rooms r on r.id = m.room_id "
                 "where u.status = 1 and r.type != 'Rooms::Direct'")
    print(f"    deactivated users with shared-room memberships: {rows}")
    return bool(rows)


def _directs_with(db, uids):
    want = sorted(uids)
    rows = q(db, "select r.id, group_concat(m.user_id) from rooms r join memberships m on m.room_id = r.id "
                 "where r.type = 'Rooms::Direct' group by r.id")
    return [rid for rid, ms in rows if sorted(int(x) for x in ms.split(",")) == want]


def s_direct_twice(base, db, trials):
    """a member opens a direct room with the administrator twice, one request after the other"""
    ada, members = setup(base, db, 1)
    b, uid, _ = members[0]
    for _ in range(2):
        b.req("GET", "/rooms/directs/new")
        b.req("POST", "/rooms/directs", {"user_ids[]": "1"})
    rooms = _directs_with(db, [1, uid])
    print(f"    direct rooms for members {{1, {uid}}}: {rooms}")
    return len(rooms) > 1


def s_direct_race(base, db, trials):
    """a member opens a direct room with the administrator from two tabs at the same moment"""
    ada, members = setup(base, db, trials)
    dup = 0
    for b, uid, _ in members:
        b.req("GET", "/rooms/directs/new")
        concurrently(lambda: b.req("POST", "/rooms/directs", {"user_ids[]": "1"}),
                     lambda: b.req("POST", "/rooms/directs", {"user_ids[]": "1"}))
        n = len(_directs_with(db, [1, uid]))
        dup += n > 1
        print(f"    user {uid}: direct rooms with the administrator: {n}")
    print(f"    duplicated: {dup}/{len(members)}")
    return dup > 0


def s_direct_view(base, db, trials):
    """a member opens a direct room with the administrator, posts in it, and views it"""
    ada, members = setup(base, db, 1)
    b, uid, _ = members[0]
    b.req("GET", "/rooms/directs/new")
    r = b.req("POST", "/rooms/directs", {"user_ids[]": "1"})
    path = r.headers.get("Location", "").replace(base, "")
    b.req("POST", f"{path}/messages", {"message[body]": "hello"}, token_from=path)
    statuses = {p: b.req("GET", p).status_code for p in (path, f"/rooms/directs/{path.rsplit('/', 1)[-1]}/edit", "/users/me/profile")}
    print(f"    GET statuses: {statuses}")
    return any(s >= 500 for s in statuses.values())


def s_message_edit(base, db, trials):
    """a member posts a message in the open room, then edits, updates and deletes it"""
    ada, members = setup(base, db, 1)
    b, uid, _ = members[0]
    room = q(db, "select id from rooms where type = 'Rooms::Open' order by id limit 1")[0][0]
    b.req("POST", f"/rooms/{room}/messages", {"message[body]": "first"}, token_from=f"/rooms/{room}")
    mid = q(db, "select id from messages where creator_id = ? order by id desc limit 1", uid)[0][0]
    out = {"GET edit": b.req("GET", f"/rooms/{room}/messages/{mid}/edit").status_code,
           "PATCH": b.req("PATCH", f"/rooms/{room}/messages/{mid}", {"message[body]": "second"}).status_code,
           "DELETE": b.req("DELETE", f"/rooms/{room}/messages/{mid}").status_code}
    print(f"    statuses: {out}")
    return any(s >= 500 for s in out.values())


def s_roomless(base, db, trials):
    """the administrator deletes the only room; a member then opens /rooms and searches"""
    ada, members = setup(base, db, 1)
    b, uid, _ = members[0]
    for (rid,) in q(db, "select id from rooms"):
        ada.req("DELETE", f"/rooms/{rid}", token_from="/")
    left = q(db, "select count(*) from memberships where user_id = ?", uid)[0][0]
    out = {p: b.req("GET", p).status_code for p in ("/rooms", "/searches?q=hello")}
    print(f"    member's memberships left: {left}; statuses: {out}")
    return any(s >= 500 for s in out.values())


def s_bot_update(base, db, trials):
    """the administrator creates a bot and renames it"""
    ada, members = setup(base, db, 0)
    ada.req("POST", "/account/bots", {"user[name]": "Bot A"}, token_from="/account/bots/new")
    bid = q(db, "select id from users where role = 2 order by id desc limit 1")[0][0]
    r = ada.req("PATCH", f"/account/bots/{bid}", {"user[name]": "Bot B"}, token_from=f"/account/bots/{bid}/edit")
    print(f"    names now: {q(db, 'select name from users where id = ?', bid)}")
    return r.status_code >= 500


SCENARIOS = {f.__name__[2:]: f for f in [s_login_vs_deactivate, s_closed_room_vs_deactivate, s_direct_twice, s_direct_race,
                                          s_direct_view, s_message_edit, s_roomless, s_bot_update]}


def s_direct_three(base, db, trials):
    """a member opens a direct room with the administrator and another member twice, one request after the other"""
    ada, members = setup(base, db, 2)
    (b, uid, _), (_, other, _) = members
    for _ in range(2):
        b.req("GET", "/rooms/directs/new")
        b.req("POST", "/rooms/directs", {"user_ids[]": ["1", str(other)]})
    rooms = _directs_with(db, [1, uid, other])
    print(f"    direct rooms for members {{1, {uid}, {other}}}: {rooms}")
    return len(rooms) > 1


SCENARIOS["direct_three"] = s_direct_three


def s_direct_three_race(base, db, trials):
    """a member opens a direct room with the administrator and another member from two tabs at the same moment"""
    ada, members = setup(base, db, trials + 1)
    other = members[-1][1]
    dup = 0
    for b, uid, _ in members[:-1]:
        b.req("GET", "/rooms/directs/new")
        data = {"user_ids[]": [str(other), "1"]}
        concurrently(lambda: b.req("POST", "/rooms/directs", data), lambda: b.req("POST", "/rooms/directs", data))
        n = len(_directs_with(db, [1, uid, other]))
        dup += n > 1
        print(f"    user {uid}: direct rooms with members {{1, {uid}, {other}}}: {n}")
    print(f"    duplicated: {dup}/{trials}")
    return dup > 0


SCENARIOS["direct_three_race"] = s_direct_three_race


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--seed", required=True)
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    t = importlib.import_module(f"adapters.{a.target}").Target(a.app, os.path.join(ROOT, ".work"))
    log = os.path.join(ROOT, f".work/port-repro-{a.target}.log")
    open(log, "w").close()
    seed = os.path.abspath(a.seed)
    t.prepare(log, seed)
    print(f"target {a.target}, app {a.app}, seed {seed}")
    for name in a.names or SCENARIOS:
        print(f"== {name}: {SCENARIOS[name].__doc__} ({a.trials} trials)")
        t.reset_db(seed)
        rp = free_port()
        t.start_redis(rp, log)
        port = free_port()
        base = t.base_url(port)
        procs = [t.start(port, log, rp, 1, base)]
        try:
            if not wait_up(base, procs, 180):
                print("    server did not come up")
                continue
            hit = SCENARIOS[name](base, t.db_path(), a.trials)
            print(f"    => {'REPRODUCED' if hit else 'not reproduced'}")
        finally:
            t.stop()


if __name__ == "__main__":
    main()
