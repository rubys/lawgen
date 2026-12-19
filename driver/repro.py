#!/usr/bin/env python3
"""repro.py — minimal reproductions of the suspected Rails bugs, each against
a fresh clone of the unmodified ~/git/once-campfire, started through the same
adapter, on the same seed database (Rails' own db:prepare).

    repro.py [--app .work/repro-rails] [NAME ...]

Prints a transcript per scenario: each request, its status, and the database
rows that matter, read with sqlite3 after the request returned.
"""
import argparse
import os
import re
import sqlite3
import subprocess
import sys
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import lawdriver as L  # noqa: E402
from run import free_port, wait_up  # noqa: E402
from adapters.rails import Target  # noqa: E402

PW = "secret-password-1"


class Browser:
    def __init__(self, base, ip):
        self.base, self.ip, self.s = base, ip, requests.Session()

    def req(self, verb, path, data=None):
        h = {"User-Agent": L.UA, "Sec-Fetch-Site": "same-origin", "X-Forwarded-For": self.ip, "Accept": "text/html"}
        r = self.s.request(verb, self.base + path, data=data, headers=h, allow_redirects=False, timeout=30)
        print(f"    {verb} {path} {data or ''} -> {r.status_code} {r.headers.get('Location', '')}")
        return r


def q(db, sql, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def setup(base, db):
    ada = Browser(base, "203.0.113.1")
    ada.req("POST", "/first_run", {"user[name]": "Ada Admin", "user[email_address]": "ada@example.com", "user[password]": PW})
    code = q(db, "select join_code from accounts")[0][0]
    bo = Browser(base, "203.0.113.2")
    bo.req("POST", f"/join/{code}", {"user[name]": "Bo Member", "user[email_address]": "bo@example.com", "user[password]": PW})
    bo_id = q(db, "select id from users where email_address = 'bo@example.com'")[0][0]
    return ada, bo, bo_id


def last_room(db, typ):
    return q(db, "select id from rooms where type = ? order by id desc limit 1", typ)[0][0]


def s_destroy_subclass(base, db):
    """DELETE /rooms/opens/:id and /rooms/closeds/:id by the room's creator (an admin)."""
    ada, bo, bo_id = setup(base, db)
    ada.req("POST", "/rooms/opens", {"room[name]": "open-one"})
    rid = last_room(db, "Rooms::Open")
    ada.req("DELETE", f"/rooms/opens/{rid}")
    print("    room still there:", q(db, "select id, type from rooms where id = ?", rid))
    ada.req("POST", "/rooms/closeds", {"room[name]": "closed-one", "user_ids[]": str(bo_id)})
    rid = last_room(db, "Rooms::Closed")
    ada.req("DELETE", f"/rooms/closeds/{rid}")
    print("    room still there:", q(db, "select id, type from rooms where id = ?", rid))
    ada.req("DELETE", f"/rooms/{rid}")
    print("    after DELETE /rooms/:id, rooms:", q(db, "select id, type from rooms where id = ?", rid))


def s_direct_show(base, db):
    """GET /rooms/directs/:id for a direct room the user is in."""
    ada, bo, bo_id = setup(base, db)
    ada.req("POST", "/rooms/directs", {"user_ids[]": str(bo_id)})
    rid = last_room(db, "Rooms::Direct")
    ada.req("GET", f"/rooms/directs/{rid}")
    ada.req("GET", f"/rooms/{rid}")


def s_unban_deactivated(base, db):
    """Unbanning a deactivated user makes them active, without the open rooms."""
    ada, bo, bo_id = setup(base, db)
    ada.req("DELETE", f"/account/users/{bo_id}")
    print("    Bo:", q(db, "select id, status, email_address from users where id = ?", bo_id))
    ada.req("DELETE", f"/users/{bo_id}/ban")
    print("    Bo:", q(db, "select id, status, email_address from users where id = ?", bo_id))
    print("    open rooms:", q(db, "select id from rooms where type = 'Rooms::Open'"),
          "Bo's memberships:", q(db, "select room_id from memberships where user_id = ?", bo_id))
    ada.req("GET", "/account/users")


def s_ban_deactivated(base, db):
    """Banning a deactivated user, then unbanning: same end state."""
    ada, bo, bo_id = setup(base, db)
    ada.req("DELETE", f"/account/users/{bo_id}")
    ada.req("POST", f"/users/{bo_id}/ban")
    print("    Bo:", q(db, "select id, status from users where id = ?", bo_id))
    ada.req("DELETE", f"/users/{bo_id}/ban")
    print("    Bo:", q(db, "select id, status from users where id = ?", bo_id))


def s_closed_grants_deactivated(base, db):
    """A closed room created or revised with a deactivated user's id makes them a member."""
    ada, bo, bo_id = setup(base, db)
    ada.req("DELETE", f"/account/users/{bo_id}")
    ada.req("POST", "/rooms/closeds", {"room[name]": "closed-two", "user_ids[]": str(bo_id)})
    rid = last_room(db, "Rooms::Closed")
    print("    Bo:", q(db, "select id, status from users where id = ?", bo_id),
          "memberships of room", rid, ":", q(db, "select user_id from memberships where room_id = ?", rid))


def s_direct_involvement(base, db):
    """A direct-room involvement the UI never offers, then the user's own profile page."""
    ada, bo, bo_id = setup(base, db)
    ada.req("POST", "/rooms/directs", {"user_ids[]": str(bo_id)})
    rid = last_room(db, "Rooms::Direct")
    ada.req("PUT", f"/rooms/{rid}/involvement", {"involvement": "mentions"})
    print("    membership:", q(db, "select user_id, involvement from memberships where room_id = ?", rid))
    ada.req("GET", "/users/me/profile")
    ada.req("GET", f"/rooms/{rid}/involvement")


def s_unban_misses_open_rooms(base, db):
    """A user banned while an open room is created is not in it once unbanned."""
    ada, bo, bo_id = setup(base, db)
    ada.req("POST", f"/users/{bo_id}/ban")
    ada.req("POST", "/rooms/opens", {"room[name]": "while-banned"})
    rid = last_room(db, "Rooms::Open")
    ada.req("DELETE", f"/users/{bo_id}/ban")
    print("    Bo:", q(db, "select id, status from users where id = ?", bo_id),
          "member of", rid, ":", q(db, "select count(*) from memberships where room_id = ? and user_id = ?", rid, bo_id))


def s_search_without_rooms(base, db):
    """A user in no room (every shared room closed before they joined) opens the search page."""
    ada = Browser(base, "203.0.113.1")
    ada.req("POST", "/first_run", {"user[name]": "Ada Admin", "user[email_address]": "ada@example.com", "user[password]": PW})
    rid = q(db, "select id from rooms where type = 'Rooms::Open'")[0][0]
    ada.req("PATCH", f"/rooms/closeds/{rid}", {"room[name]": "now-closed"})
    print("    rooms:", q(db, "select id, type from rooms"))
    code = q(db, "select join_code from accounts")[0][0]
    bo = Browser(base, "203.0.113.2")
    bo.req("POST", f"/join/{code}", {"user[name]": "Bo Member", "user[email_address]": "bo@example.com", "user[password]": PW})
    print("    Bo's memberships:", q(db, "select room_id from memberships m join users u on u.id = m.user_id where u.email_address = 'bo@example.com'"))
    bo.req("GET", "/searches")
    bo.req("GET", "/searches?q=hello")
    bo.req("GET", "/rooms")
    bo.req("GET", "/")


def s_push_garbage_keys(base, db):
    """A push subscription whose keys are not base64 is stored; its test notification then answers 500."""
    ada = Browser(base, "203.0.113.1")
    ada.req("POST", "/first_run", {"user[name]": "Ada Admin", "user[email_address]": "ada@example.com", "user[password]": PW})
    ada.req("POST", "/users/me/push_subscriptions", {"push_subscription[endpoint]": "https://fcm.googleapis.com/fcm/send/x1",
                                                      "push_subscription[p256dh_key]": "not-a-key", "push_subscription[auth_key]": "not-a-key"})
    sid = q(db, "select id from push_subscriptions")[0][0]
    ada.req("POST", f"/users/me/push_subscriptions/{sid}/test_notifications")


def s_reset_rate_limited(base, db):
    """A password reset request: is a mail enqueued, or is the request refused by a rate limit?"""
    ada = Browser(base, "203.0.113.1")
    ada.req("POST", "/first_run", {"user[name]": "Ada Admin", "user[email_address]": "ada@example.com", "user[password]": PW})
    for ip, addr in [("198.51.100.7", "ada@example.com"), ("198.51.100.8", "nobody@example.com"),
                     ("198.51.100.9", "ada@example.com"), ("198.51.100.10", "ada@example.com")]:
        anon = Browser(base, ip)
        anon.req("POST", "/session/password_resets", {"email_address": addr})
        time.sleep(1)


SCENARIOS = {f.__name__[2:]: f for f in [s_destroy_subclass, s_direct_show, s_unban_deactivated, s_ban_deactivated,
                                        s_closed_grants_deactivated, s_direct_involvement, s_unban_misses_open_rooms,
                                        s_search_without_rooms, s_push_garbage_keys, s_reset_rate_limited]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", default=os.path.join(ROOT, ".work/repro-rails"))
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    if not os.path.isdir(a.app):
        subprocess.run(["git", "clone", "-q", os.path.expanduser("~/git/once-campfire"), a.app], check=True)
    head = subprocess.run(["git", "-C", a.app, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", a.app, "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True).stdout.strip()
    print(f"app {a.app} at {head}; tracked files modified: {dirty or 'none'}")
    t = Target(a.app, os.path.join(ROOT, ".work"))
    log = os.path.join(ROOT, ".work/repro.log")
    open(log, "w").close()
    seed = os.path.join(ROOT, ".work/seed/campfire.sqlite3")
    t.prepare(log, seed)
    for name in a.names or SCENARIOS:
        print(f"== {name}: {SCENARIOS[name].__doc__}")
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
            SCENARIOS[name](base, t.db_path())
        finally:
            t.stop()
        errs = [l for l in open(log, errors="replace") if re.search(r"\] (NoMethodError|ActionView::Template::Error) ", l)]
        for e in errs:
            print("    server:", e.strip()[:200])
        for l in open(log, errors="replace"):
            if True:
                m = re.search(r"(Filter chain halted as #<Proc:\S+ \S+?rate_limiting\.rb:\d+|Filter chain halted.*|Enqueued ActionMailer::MailDeliveryJob)", l)
                if m and name == "reset_rate_limited":
                    print("    server:", l[l.find("]")+2:].strip()[:60], "|", m.group(1)[-60:])
        open(log, "w").close()


if __name__ == "__main__":
    main()
