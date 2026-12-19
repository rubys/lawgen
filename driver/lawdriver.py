"""lawdriver — the target-independent half of the driver.

Taken from lawgen/driver/lawdriver.py and generalised for an app with users:

* reads a State from the app's SQLite database through the generated
  mapping (raw columns, one read transaction, read-only connection);
* sends HTTP requests as a browser would (cookies per actor, Sec-Fetch-Site,
  X-Forwarded-For for the address the actor claims), concurrently when a
  step has several;
* waits for the database to settle after each step (background jobs), so
  the post-state is the step's whole effect;
* extracts from each response what the laws look at (content markers,
  current-user meta tag, room links, unread links) next to the full body;
* runs a small SMTP sink, so mailed links (password resets) are seen the
  way a user would see them;
* records one JSON line per step.

Nothing here names a target: a target is a base URL and a database path.
"""
import base64
import email
import json
import os
import random
import re
import socketserver
import sqlite3
import threading
import time
import urllib.parse

import requests

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
MAX_BODY = 400_000
IDLE = None   # () -> bool: the target's background jobs are all done (None: unknown)

MARK_RE = re.compile(r"qz(\d+)x")
META_USER_RE = re.compile(r'<meta name="current-user-id" content="(\d+)"')
ROOM_LINK_RE = re.compile(r'href="/rooms/(\d+)(?:[/"?#@])')
A_TAG_RE = re.compile(r"<a\b[^>]*>", re.S)


def cell(v):
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return {"real": str(v)}
        return {"real": v}
    if isinstance(v, (bytes, bytearray)):
        return {"blob": bytes(v).hex()}
    return v


class StateReader:
    def __init__(self, path, mapping):
        self.path = path
        self.mapping = mapping
        self.lock = threading.Lock()
        self.con = None
        self.sql = None

    def adapt(self, con):
        """Each table's query, fitted to the schema actually present. A target
        whose schema predates the one the mapping was generated from (upstream
        Campfire lacks some of the fork's tables and columns) reads a missing
        table as empty and a missing column as NULL."""
        sql = {}
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        for t, spec in self.mapping["tables"].items():
            if t not in have:
                sql[t] = None
                continue
            present = {r[1] for r in con.execute(f'PRAGMA table_info("{t}")')} | {"rowid"}
            if all(c in present for c in spec["columns"]):
                sql[t] = spec["sql"]
                continue
            cols = ", ".join(f'"{c}"' if c in present else f'NULL AS "{c}"' for c in spec["columns"])
            sql[t] = f'SELECT {cols} FROM "{t}" ORDER BY ' + spec["sql"].rsplit(" ORDER BY ", 1)[1]
        return sql

    def connect(self):
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=10, isolation_level=None, check_same_thread=False)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        return con

    def read(self, con=None):
        own = con is None
        if own:
            self.lock.acquire()
        try:
            if own:
                if self.con is None:
                    self.con = self.connect()
                con = self.con
            for _ in range(200):
                try:
                    con.execute("BEGIN")
                    try:
                        out = {}
                        if self.sql is None:
                            self.sql = self.adapt(con)
                        for t, spec in self.mapping["tables"].items():
                            cols = spec["columns"]
                            q = self.sql[t]
                            out[t] = [] if q is None else [{c: cell(v) for c, v in zip(cols, row)} for row in con.execute(q)]
                    finally:
                        con.execute("COMMIT")
                    return out
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) or "busy" in str(e):
                        time.sleep(0.02)
                        continue
                    raise
            raise RuntimeError("database stayed locked")
        finally:
            if own:
                self.lock.release()


# ---------------------------------------------------------------- SMTP sink


class Mailbox:
    def __init__(self):
        self.lock = threading.Lock()
        self.mails = []   # (time, to, text)

    def add(self, to, text):
        with self.lock:
            self.mails.append((time.time(), to, text))

    def wait_for(self, to, since, pattern, timeout=20.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                for t, rcpt, text in self.mails:
                    if t >= since and any(to.lower() == r.lower() for r in rcpt):
                        m = re.search(pattern, text)
                        if m:
                            return m
            time.sleep(0.05)
        return None


def _mail_text(raw):
    msg = email.message_from_bytes(raw)
    parts = []
    for part in msg.walk():
        if part.get_content_maintype() == "text":
            payload = part.get_payload(decode=True) or b""
            parts.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
    return "\n".join(parts)


def start_smtp(mailbox):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            w = lambda s: self.wfile.write((s + "\r\n").encode())
            w("220 lawgen sink")
            rcpt, data_mode, buf = [], False, []
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                if data_mode:
                    if line in (b".\r\n", b".\n"):
                        data_mode = False
                        mailbox.add(rcpt, _mail_text(b"".join(buf)))
                        rcpt, buf = [], []
                        w("250 ok")
                    else:
                        buf.append(line[1:] if line.startswith(b"..") else line)
                    continue
                cmd = line.decode("utf-8", "replace").strip()
                up = cmd.upper()
                if up.startswith("EHLO"):
                    w("250-lawgen")
                    w("250 8BITMIME")
                elif up.startswith("HELO"):
                    w("250 lawgen")
                elif up.startswith("MAIL"):
                    w("250 ok")
                elif up.startswith("RCPT"):
                    m = re.search(r"<([^>]*)>", cmd)
                    rcpt.append(m.group(1) if m else cmd[8:])
                    w("250 ok")
                elif up == "DATA":
                    data_mode = True
                    w("354 go")
                elif up == "QUIT":
                    w("221 bye")
                    return
                else:
                    w("250 ok")

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


# ---------------------------------------------------------------- HTTP


def extract(body):
    marks = sorted({int(x) for x in MARK_RE.findall(body)})
    m = META_USER_RE.search(body)
    rooms = sorted({int(x) for x in ROOM_LINK_RE.findall(body)})
    unread = set()
    for tag in A_TAG_RE.findall(body):
        im = re.search(r'id="list_room_(\d+)"', tag)
        cm = re.search(r'class="([^"]*)"', tag)
        if im and cm and "unread" in cm.group(1).split():
            unread.add(int(im.group(1)))
    return marks, (int(m.group(1)) if m else -1), rooms, sorted(unread)


def resp_record(r, t0, t1, err=None):
    if err is not None:
        return {"status": 599, "location": "", "ctype": "", "body": f"driver: request failed: {err}", "json": None,
                "marks": [], "metaUser": -1, "rooms": [], "unread": [], "t0": t0, "t1": t1}
    ctype = r.headers.get("content-type", "")
    body = r.content.decode("utf-8", "replace")
    js = None
    if "json" in ctype:
        try:
            js = r.json()
        except Exception:
            js = None
    marks, mu, rooms, unread = extract(body)
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY]
    return {"status": r.status_code, "location": r.headers.get("location", ""), "ctype": ctype, "body": body, "json": js,
            "marks": marks, "metaUser": mu, "rooms": rooms, "unread": unread, "t0": t0, "t1": t1}


class Call:
    """One request: who sends it, where, and how."""

    def __init__(self, verb, route, params, *, query=None, attrs=None, raw=None, actor=None, site="same-origin",
                 accept="text/html", server="main", bot=None, bot_header=False, tag="", extra_headers=None, ip=None,
                 files=None):
        self.verb, self.route, self.params = verb, route, dict(params)
        self.query = dict(query or {})
        self.attrs = list(attrs or [])       # [(name, value)]
        self.raw = raw                        # raw text body (bot API)
        self.actor = actor                    # Slot or None
        self.site, self.accept, self.server = site, accept, server
        self.bot, self.bot_header = bot, bot_header   # (user id, key)
        self.tag = tag
        self.extra_headers = extra_headers or {}
        self.ip = ip
        self.files = files                    # {field: (filename, bytes, content type)} → multipart

    def path(self):
        pattern = self.route.split(" ", 1)[1]
        path = pattern
        for k, v in self.params.items():
            path = path.replace(":" + k, urllib.parse.quote(str(v), safe=""))
        if self.query:
            path += "?" + urllib.parse.urlencode(self.query)
        return path

    def record(self):
        p = dict(self.params)
        p.update({k: str(v) for k, v in self.query.items()})
        return {"verb": self.verb, "path": self.path(), "route": self.route, "action": self.tag, "format": self.accept,
                "csrf": "n/a" if self.verb == "GET" else ("cross-site" if self.site == "cross-site" else "valid"),
                "params": [[k, str(v)] for k, v in p.items()],
                "attrs": [[k, str(v)] for k, v in self.attrs] + ([["raw", self.raw]] if self.raw is not None else []),
                "actor": (self.bot[0] if self.bot else (self.actor.uid if self.actor else 0)),
                "sid": (self.actor.sid if (self.actor and not self.bot) else 0),
                "ip": self.ip or (self.actor.ip if self.actor else ""),
                "site": self.site, "server": self.server, "bot": bool(self.bot), "tag": self.tag}


class Slot:
    """One browser of one user: a cookie jar, a claimed address, and the id
    of the sessions row its cookie names (0 when signed out)."""

    def __init__(self, uid, name, ip):
        self.uid, self.name, self.ip = uid, name, ip
        self.http = requests.Session()
        self.http.headers["User-Agent"] = UA
        self.sid = 0

    def session_token(self):
        raw = self.http.cookies.get("session_token")
        if not raw:
            return None
        raw = urllib.parse.unquote(raw)
        data = raw.split("--")[0]
        try:
            d = json.loads(base64.b64decode(data + "=" * (-len(data) % 4)))
            # Rails' signed cookie: base64 JSON {"_rails": {"message": base64(JSON value), "exp", "pur"}}
            # (older form: {"_rails": {"data": value}})
            r = d.get("_rails", {}) if isinstance(d, dict) else {}
            if "message" in r:
                m = r["message"]
                v = json.loads(base64.b64decode(m + "=" * (-len(m) % 4)))
            else:
                v = r.get("data", d)
            if isinstance(v, str):
                return v
        except Exception:
            pass
        return None

    def __repr__(self):
        return f"<{self.name}#{self.uid} sid={self.sid}>"


class World:
    def __init__(self, base, fresh_base, db, mapping, out, mailbox):
        self.base, self.fresh_base = base, fresh_base
        self.reader = StateReader(db, mapping)
        self.out = open(out, "a")
        self.step_no = 0
        self.mailbox = mailbox
        self.anon_n = 0

    def state(self):
        return self.reader.read()

    def settle(self, first=None, wrote=True, max_wait=8.0, jobs_wait=30.0):
        """Wait until two reads `gap` apart agree and, if the target can tell
        (IDLE, set by the runner from the adapter), its background job queue
        is empty and no job is running: the post-state is the step's whole
        effect, not missing a job that starts after the reads agreed."""
        gap = 0.25 if wrote else 0.08
        last = first if first is not None else self.state()
        deadline = time.time() + max_wait
        while True:
            time.sleep(gap)
            cur = self.state()
            if cur == last or time.time() >= deadline:
                if IDLE is None or not wrote:
                    return cur
                jd = time.time() + jobs_wait
                while not IDLE() and time.time() < jd:
                    time.sleep(0.05)
                after = self.state()
                if after == cur:
                    return after
                last, deadline = after, time.time() + max_wait
                continue
            last = cur

    def anon_ip(self):
        self.anon_n += 1
        return f"2001:db8::{self.anon_n:x}"

    def send(self, c):
        """One request; a request with no actor gets a fresh cookie-less
        session, closed afterwards (left open, their sockets ran a long run
        out of file descriptors)."""
        if c.actor:
            return self._send(c, c.actor.http)
        with requests.Session() as sess:
            r = self._send(c, sess)
            r.content   # read the body before the connection closes
            return r

    def _send(self, c, sess):
        base = self.fresh_base if c.server == "fresh" else self.base
        url = base + c.path()
        headers = {"User-Agent": UA, "Accept": c.accept}
        ip = c.ip or (c.actor.ip if c.actor else self.anon_ip())
        c.ip = ip
        headers["X-Forwarded-For"] = ip
        if c.site:
            headers["Sec-Fetch-Site"] = c.site
            headers["Sec-Fetch-Mode"] = "navigate" if c.verb == "GET" else "cors"
        if c.site == "cross-site":
            headers["Origin"] = "https://evil.example"
        if c.server == "fresh":
            headers["Host"] = urllib.parse.urlparse(self.base).netloc
        if c.bot and c.bot_header:
            headers["Authorization"] = f"Bearer {c.bot[1]}"
        headers.update(c.extra_headers)
        kw = {"timeout": 60, "allow_redirects": False, "headers": headers}
        if c.verb == "GET":
            return sess.get(url, **kw)
        if c.raw is not None:
            headers["Content-Type"] = "text/plain"
            return sess.request(c.verb, url, data=c.raw.encode(), **kw)
        form = list(c.attrs)
        if c.verb not in ("POST",):
            form = [("_method", c.verb.lower())] + form
        if c.files:
            return sess.post(url, data=form, files=c.files, **kw)
        return sess.post(url, data=form, **kw)

    def run(self, kind, calls, sample=False, extra=None, wrote=None):
        """Run calls (all at once when several), record the step, return it."""
        pre = self.state()
        mids, stop = [], threading.Event()

        def sampler():
            con = self.reader.connect()
            last = None
            while not stop.is_set():
                try:
                    s = self.reader.read(con)
                except Exception:
                    s = None
                if s is not None and s != last:
                    mids.append(s)
                    last = s
                time.sleep(0.002)
            con.close()

        th = None
        if sample:
            th = threading.Thread(target=sampler, daemon=True)
            th.start()
            time.sleep(0.02)
        for c in calls:
            if not c.ip and not c.actor:
                c.ip = self.anon_ip()
        records = [c.record() for c in calls]
        results = [None] * len(calls)
        barrier = threading.Barrier(len(calls)) if len(calls) > 1 else None

        def go(i, c):
            if barrier:
                try:
                    barrier.wait(5)
                except Exception:
                    pass
            t0 = time.time()
            try:
                r = self.send(c)
                results[i] = resp_record(r, t0, time.time())
            except Exception as e:
                results[i] = resp_record(None, t0, time.time(), repr(e)[:300])

        if len(calls) == 1:
            go(0, calls[0])
        else:
            ths = [threading.Thread(target=go, args=(i, c)) for i, c in enumerate(calls)]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
        if wrote is None:
            wrote = any(c.verb != "GET" for c in calls)
        post = self.settle(wrote=wrote)
        if th:
            stop.set()
            th.join()
        # keep each slot's idea of its session row current
        for c in calls:
            if c.actor and not c.bot:
                tok = c.actor.session_token()
                row = next((s for s in post["sessions"] if tok and s.get("token") == tok), None)
                c.actor.sid = row["id"] if row else 0
        rec = {"kind": kind, "reqs": records, "resps": results, "pre": pre, "post": post,
               "mids": [m for m in mids if m != pre and m != post] if sample else [],
               "subs": [], "cable": [], "extra": [[k, int(v)] for k, v in (extra or {}).items()]}
        self.step_no += 1
        rec["i"] = self.step_no
        self.out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.out.flush()
        return rec


# ---------------------------------------------------------------- Action Cable (presence)


def cable_subscribe_many(base, cookies, identifier, k, timeout=6.0, ip=None):
    """Open k Action Cable connections with the given cookies at once and
    subscribe each to `identifier`. Returns (sockets, confirmed, rejected)."""
    import websocket
    url = base.replace("http", "ws", 1) + "/cable"
    origin = base
    cookie = "; ".join(f"{n}={v}" for n, v in cookies.items())
    socks, confirmed, rejected = [None] * k, [False] * k, [False] * k
    barrier = threading.Barrier(k)

    def one(i):
        try:
            # origin= only: websocket-client adds its own Origin, and a second
            # header makes Rails see "a, b" and refuse the handshake
            ws = websocket.create_connection(url, subprotocols=["actioncable-v1-json"], timeout=timeout, origin=origin,
                                             header=[f"User-Agent: {UA}"] + ([f"X-Forwarded-For: {ip}"] if ip else []),
                                             cookie=cookie)
        except Exception:
            try:
                barrier.wait(timeout)
            except Exception:
                pass
            return
        socks[i] = ws
        deadline = time.time() + timeout
        # wait for the welcome, then subscribe all together
        while time.time() < deadline:
            try:
                d = json.loads(ws.recv() or "{}")
            except Exception:
                break
            if d.get("type") == "welcome":
                break
        try:
            barrier.wait(timeout)
        except Exception:
            pass
        ws.send(json.dumps({"command": "subscribe", "identifier": identifier}))
        while time.time() < deadline:
            try:
                d = json.loads(ws.recv() or "{}")
            except Exception:
                return
            if d.get("type") == "confirm_subscription":
                confirmed[i] = True
                return
            if d.get("type") == "reject_subscription":
                rejected[i] = True
                return

    ths = [threading.Thread(target=one, args=(i,)) for i in range(k)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    return [s for s in socks if s], sum(confirmed), sum(rejected)


def record_custom(world, kind, fn, extra):
    """A step that is not an HTTP request (cable traffic): pre, fn(), settle, post."""
    pre = world.state()
    more = fn() or {}
    post = world.settle(wrote=True)
    rec = {"kind": kind, "reqs": [], "resps": [], "pre": pre, "post": post, "mids": [], "subs": [], "cable": [],
           "extra": [[k, int(v)] for k, v in dict(extra, **more).items()]}
    world.step_no += 1
    rec["i"] = world.step_no
    world.out.write(json.dumps(rec, ensure_ascii=False) + "\n")
    world.out.flush()
    return rec
