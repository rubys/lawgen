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


SCENARIOS = {f.__name__[2:]: f for f in [s_login_vs_deactivate, s_closed_room_vs_deactivate]}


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
