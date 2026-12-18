#!/usr/bin/env python3
"""mutants.py — plant one bug at a time in a copy of the Rails app, run the
unchanged laws (generated from the pristine source) and Campfire's own test
suite against it, and record who notices.

    mutants.py [--only ID,ID] [--jobs N] [--no-tests] [--system-tests]

Each mutant: rsync .work/rails → .work/mutants/ID/app (never the original
checkout), one exact textual replacement (the run aborts if the text is not
found exactly once), then
  1. driver/run.py against it (same seed database, same driver seed),
  2. `bin/rails test` in the copy (and test:system with --system-tests).
Results: .work/mutants/ID/{law,tests}.* and .work/mutants/summary.json.
"""
import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORK = os.path.join(ROOT, ".work")
SRC = os.path.join(WORK, "rails")
RUBY_BIN = os.path.expanduser("~/.local/share/mise/installs/ruby/4.0.9/bin")

# (id, file, old, new, what, aimed at)
MUTANTS = [
    ("baseline", None, None, None, "no change: the same budget and seed on unmodified Rails", "(reference)"),
    ("roomscoped-any-member", "app/controllers/concerns/room_scoped.rb",
     "membership = Current.user.memberships.find_by!(room_id: params[:room_id])",
     "membership = Membership.find_by!(room_id: params[:room_id])",
     "RoomScoped takes any membership of the room, not the user's", "privacy.messages, scoped.current_user"),
    ("room-scope-all-rooms", "app/controllers/rooms_controller.rb",
     "    def room_scope\n      Current.user.rooms\n    end",
     "    def room_scope\n      Room.all\n    end",
     "RoomsController#set_room looks rooms up among all rooms", "privacy.messages, scoped.current_user GET /rooms/:id"),
    ("record-cache-no-epoch", "app/models/record_cache.rb",
     'key = ActiveSupport::Cache.expand_cache_key([ "record-snapshot-v1", version, key ])',
     'key = ActiveSupport::Cache.expand_cache_key([ "record-snapshot-v1", key ])',
     "RecordCache keys drop the database epoch: a membership snapshot outlives its revocation", "revocation.immediate, privacy.messages"),
    ("response-cache-never-cleared", "app/models/response_cache.rb",
     "      if @version != version\n        @entries.clear\n        @bytes = 0\n        @version = version\n      end\n      [ @database, @namespace, @version ]",
     "      @version ||= version\n      [ @database, @namespace, @version ]",
     "the page cache's epoch never moves: commits do not invalidate cached pages", "cache.transparent, revocation.immediate"),
    ("cache-key-no-user", "app/controllers/concerns/cached_responses.rb",
     "        Current.user.id, Current.session.token, session.to_hash.except(\"_csrf_token\"),",
     "        session.to_hash.except(\"_csrf_token\"),",
     "the page-cache key leaves out the user and the session", "cache.no_cross_user, privacy.messages"),
    ("direct-no-transaction", "app/models/rooms/direct.rb",
     "transaction { find_for(users) || create_for({}, users: users) }",
     "find_for(users) || create_for({}, users: users)",
     "Rooms::Direct.find_or_create_for without its transaction", "direct.unique, direct.unique.race"),
    ("presence-no-lock", "app/models/membership/connectable.rb",
     "with_lock { self.class.connect(self, connected? ? connections + 1 : 1) }",
     "self.class.connect(self, connected? ? connections + 1 : 1)",
     "Membership#present without with_lock", "(needs presence-channel traffic; not driven)"),
    ("unread-marks-poster", "app/models/room.rb",
     "recipients = memberships.visible.disconnected.where.not(user: message.creator)",
     "recipients = memberships.visible.disconnected",
     "unread_memberships drops where.not(user: message.creator)", "unread.not_poster"),
    ("unread-marks-invisible", "app/models/room.rb",
     "recipients = memberships.visible.disconnected.where.not(user: message.creator)",
     "recipients = memberships.disconnected.where.not(user: message.creator)",
     "unread_memberships drops .visible", "unread.invisible"),
    ("unread-overwrites", "app/models/room.rb",
     "    recipients = recipients.where(unread_at: nil) unless direct?\n",
     "",
     "unread_memberships rewrites unread_at of members already unread", "unread.keeps_earlier"),
    ("can-administer-ignores-creator", "app/models/user/role.rb",
     "administrator? || self == record&.creator || record&.new_record?",
     "administrator? || record&.new_record?",
     "can_administer? ignores the creator", "message.edit.creator_allowed"),
    ("can-administer-anyone", "app/controllers/messages_controller.rb",
     "      head :forbidden unless Current.user.can_administer?(@message)",
     "      true",
     "MessagesController#ensure_can_administer allows everyone", "message.edit_delete.authorized, admin.or_creator"),
    ("room-destroy-anyone", "app/controllers/rooms_controller.rb",
     "      head :forbidden unless Current.user.can_administer?(@room)",
     "      true",
     "RoomsController#ensure_can_administer allows every member", "room.update_destroy.authorized, admin.or_creator"),
    ("admin-only-off", "app/controllers/concerns/authorization.rb",
     "      head :forbidden unless Current.user.can_administer?",
     "      true",
     "Authorization#ensure_can_administer allows everyone", "admin.only"),
    ("room-creation-unrestricted", "app/controllers/rooms_controller.rb",
     "      if Current.account.settings.restrict_room_creation_to_administrators? && !Current.user.administrator?",
     "      if false",
     "restrict_room_creation_to_administrators ignored", "room.create.restricted"),
    ("deactivate-keeps-sessions", "app/models/user.rb",
     "      searches.delete_all\n      sessions.delete_all\n",
     "      searches.delete_all\n",
     "deactivate skips sessions.delete_all", "deactivated.clean"),
    ("deactivate-keeps-memberships", "app/models/user.rb",
     "      memberships.without_direct_rooms.delete_all\n",
     "",
     "deactivate keeps the user's room memberships", "deactivated.clean, revocation.immediate"),
    ("ban-keeps-sessions", "app/models/user/bannable.rb",
     "      close_remote_connections\n      sessions.delete_all\n",
     "      close_remote_connections\n",
     "ban leaves the user's sessions", "banned.no_sessions"),
    ("banned-ip-allowed", "app/controllers/concerns/block_banned_requests.rb",
     "head :too_many_requests if Ban.banned?(request.remote_ip)",
     "head :too_many_requests if false",
     "requests from banned addresses are let through", "banned_ip.refused"),
    ("password-change-keeps-sessions", "app/models/user.rb",
     "    def sign_out_all_sessions\n      sessions.delete_all\n",
     "    def sign_out_all_sessions\n",
     "a password change leaves the other sessions", "password.change_ends_sessions"),
    ("reset-check-outside-transaction", "app/models/user.rb",
     "    transaction do\n      if user = uncached { active.find_by_password_reset_token(token) }\n        user.update!(password: password)\n        user\n      end\n    end",
     "    if user = uncached { active.find_by_password_reset_token(token) }\n      sleep 0.2\n      transaction do\n        user.update!(password: password)\n      end\n      user\n    end",
     "reset_password checks the token outside the transaction (with a 0.2 s widening of the window)", "reset_token.once.race"),
    ("open-room-no-grant", "app/models/rooms/open.rb",
     '      memberships.grant_to(User.active) if type_previously_changed?(to: "Rooms::Open")',
     "      nil",
     "a room that becomes open is not granted to everyone", "open_rooms.complete"),
    ("join-no-open-rooms", "app/models/user.rb",
     "  after_create_commit :grant_membership_to_open_rooms\n",
     "",
     "a new user is not granted the open rooms", "open_rooms.complete"),
    ("search-unscoped", "app/models/message/searchable.rb",
     "      relation = user.reachable_messages.search(query).with_presentation",
     "      relation = Message.search(query).with_presentation",
     "search results drawn from every room, not the user's", "privacy.messages"),
    ("boosts-unscoped", "app/controllers/messages/boosts_controller.rb",
     "@message = Current.user.reachable_messages.find(params[:message_id])",
     "@message = Message.find(params[:message_id])",
     "boosts look the message up among all messages", "scoped.current_user (boosts), privacy.messages"),
    ("csrf-off", "app/controllers/concerns/authentication.rb",
     "    protect_from_forgery using: :header_only, with: :exception, unless: -> { authenticated_by.bot_key? }\n",
     "",
     "forgery protection removed", "csrf"),
    ("csrf-skipped-messages", "app/controllers/messages_controller.rb",
     "  include ActiveStorage::SetCurrent, RoomScoped\n",
     "  include ActiveStorage::SetCurrent, RoomScoped\n  skip_forgery_protection\n",
     "MessagesController skips forgery protection (Campfire's own and Rails' default)", "csrf"),
    ("index-not-removed", "app/models/message/searchable.rb",
     '      execute_sql_with_binds "delete from message_search_index where rowid = ?", id',
     "      nil",
     "a destroyed message stays in the full-text index", "search_index.matches_messages"),
    ("deny-bots-off", "app/controllers/concerns/authentication.rb",
     "      head :forbidden if authenticated_by.bot_key?",
     "      nil",
     "bot keys accepted on every route", "deny_bots"),
]


def sh(cmd, cwd, log, env=None, timeout=None):
    with open(log, "a") as f:
        f.write(f"\n$ {cmd}\n")
        f.flush()
        t = time.time()
        try:
            r = subprocess.run(cmd, shell=True, cwd=cwd, stdout=f, stderr=subprocess.STDOUT, env=env, timeout=timeout)
            rc = r.returncode
        except subprocess.TimeoutExpired:
            rc = 124
    return rc, time.time() - t


def apply(app, path, old, new):
    p = os.path.join(app, path)
    s = open(p).read()
    if s.count(old) != 1:
        raise SystemExit(f"mutant text not found exactly once in {path}: {old[:60]!r} ({s.count(old)})")
    open(p, "w").write(s.replace(old, new))


def failed_tests(log):
    out = set()
    for line in open(log, errors="replace"):
        m = re.match(r"(\w+Test)#(test_\S+)", line.strip())
        if m:
            out.add(f"{m.group(1)}#{m.group(2)}")
        m = re.search(r"(Failure|Error):\s*$", line)
    return sorted(out)


def tenv_():
    tenv = dict(os.environ)
    tenv["PATH"] = RUBY_BIN + ":" + tenv["PATH"]
    tenv["BUNDLE_PATH"] = os.path.join(WORK, "bundle")
    for k in [k for k in tenv if k.startswith("RAILS_") or k in ("SECRET_KEY_BASE", "REDIS_URL")]:
        del tenv[k]
    return tenv


def system_only(m):
    """System tests run one worker at a time: with parallel workers about a
    third of them fail at sign-in on the unmodified app (environmental)."""
    mid = m[0]
    d = os.path.join(WORK, "mutants", mid)
    app = os.path.join(d, "app")
    res = json.load(open(os.path.join(d, "result.json")))
    tenv = tenv_()
    tenv["PARALLEL_WORKERS"] = "1"
    slog = os.path.join(d, "systests.log")
    open(slog, "w").close()
    rc, secs = sh("bin/rails test:system", app, slog, env=tenv, timeout=1800)
    stxt = open(slog, errors="replace").read()
    m_ = re.findall(r"(\d+) runs, (\d+) assertions, (\d+) failures, (\d+) errors", stxt)
    res["systests"] = m_[-1] if m_ else None
    res["systests_s"] = round(secs, 1)
    res["systests_failed"] = sorted(set(re.findall(r"^([\w:]+Test#test_[^\[\n]+?) \[", stxt, re.M)))
    json.dump(res, open(os.path.join(d, "result.json"), "w"), indent=1)
    print(f"{mid}: system tests {res['systests']} {res['systests_s']} s", flush=True)
    return res


def run_one(m, args):
    if args.system_only:
        return system_only(m)
    mid, path, old, new, what, aim = m
    d = os.path.join(WORK, "mutants", mid)
    app = os.path.join(d, "app")
    os.makedirs(d, exist_ok=True)
    log = os.path.join(d, "mutant.log")
    open(log, "w").close()
    subprocess.run(["rsync", "-a", "--delete", "--exclude", "storage/db", "--exclude", "tmp", "--exclude", "log",
                    SRC + "/", app + "/"], check=True)
    os.makedirs(os.path.join(app, "tmp/pids"), exist_ok=True)
    if path:
        apply(app, path, old, new)
    res = {"id": mid, "file": path, "what": what, "aimed_at": aim}
    env = dict(os.environ, LAWGEN_SEED=os.environ.get("LAWGEN_SEED", "1"))
    t = time.time()
    rc, _ = sh(f"{sys.executable} {ROOT}/driver/run.py --target rails --app {app} --gen {WORK}/gen --out {d}/law", ROOT, log, env=env, timeout=5400)
    res["law_s"] = round(time.time() - t, 1)
    rep = os.path.join(d, "law", "report.json")
    if os.path.exists(rep):
        r = json.load(open(rep))
        res["violated"] = [x["id"] for x in r["laws"] if x["status"] == "VIOLATED"]
        res["steps"] = r["steps"]
    else:
        res["violated"] = None
    if not args.no_tests:
        tenv = dict(os.environ)
        tenv["PATH"] = RUBY_BIN + ":" + tenv["PATH"]
        tenv["BUNDLE_PATH"] = os.path.join(WORK, "bundle")
        for k in [k for k in tenv if k.startswith("RAILS_") or k in ("SECRET_KEY_BASE", "REDIS_URL")]:
            del tenv[k]
        tlog = os.path.join(d, "tests.log")
        open(tlog, "w").close()
        rc, secs = sh("bin/rails test", app, tlog, env=tenv, timeout=1800)
        res["tests_s"] = round(secs, 1)
        res["tests_rc"] = rc
        txt = open(tlog, errors="replace").read()
        m_ = re.findall(r"(\d+) runs, (\d+) assertions, (\d+) failures, (\d+) errors", txt)
        res["tests"] = m_[-1] if m_ else None
        res["tests_failed"] = sorted(set(re.findall(r"^([\w:]+Test#test_[^\[\n]+?) \[", txt, re.M)))
        if args.system_tests:
            slog = os.path.join(d, "systests.log")
            open(slog, "w").close()
            rc, secs = sh("bin/rails test:system", app, slog, env=tenv, timeout=1800)
            stxt = open(slog, errors="replace").read()
            m_ = re.findall(r"(\d+) runs, (\d+) assertions, (\d+) failures, (\d+) errors", stxt)
            res["systests"] = m_[-1] if m_ else None
            res["systests_s"] = round(secs, 1)
            res["systests_failed"] = sorted(set(re.findall(r"^([\w:]+Test#test_[^\[\n]+?) \[", stxt, re.M)))
    json.dump(res, open(os.path.join(d, "result.json"), "w"), indent=1)
    print(f"{mid}: laws {res.get('violated')} | tests {res.get('tests')} | {res['law_s']} s", flush=True)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--no-tests", action="store_true")
    ap.add_argument("--system-tests", action="store_true")
    ap.add_argument("--system-only", action="store_true",
                    help="only test:system on an existing mutant copy; merged into its result.json")
    args = ap.parse_args()
    ms = MUTANTS
    if args.only:
        want = args.only.split(",")
        ms = [m for m in MUTANTS if m[0] in want]
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as ex:
        results = list(ex.map(lambda m: run_one(m, args), ms))
    path = os.path.join(WORK, "mutants", "summary.json")
    old = json.load(open(path)) if os.path.exists(path) else {}
    old.update({r["id"]: r for r in results})
    json.dump(old, open(path, "w"), indent=1)


if __name__ == "__main__":
    main()
