"""Adapter for the Rails implementation of Campfire.

A target adapter answers four questions — how to start the app on a port
against a given SQLite file, how to stop it, its base URL, and where its
database file is — plus, optionally, how to start a second instance with
response caching off (used only by the cache-transparency law). Everything
else (laws, State mapping, driver) is target-agnostic.

Rails runs in its production environment, as the verification repo runs it
(fixtures/reference.env): RAILS_ENV=production, DISABLE_SSL, one Puma
process with 5 threads, Resque jobs in the Puma process (config/puma.rb
starts BackgroundJobs). Each run gets its own redis-server (so runs in
parallel cannot see each other's Action Cable traffic or jobs).
"""
import os
import shutil
import signal
import subprocess
import time

RUBY_BIN = os.environ.get("CAMPFIRE_RUBY_BIN", os.path.expanduser("~/.local/share/mise/installs/ruby/4.0.9/bin"))


# Written into the app copy by prepare() (never into ~/git/once-campfire); acts
# only when the adapter starts the server (LAWGEN_HARNESS=1), so Campfire's own
# test suite is unaffected.
HARNESS_FILES = {
    "config/initializers/zz_lawgen_harness_cache.rb": """\
# Written by lawgen's Rails adapter; not part of Campfire.
# config/environments/production.rb says `config.cache_store = :redis_cache_store`
# with no URL, which the Redis client resolves to localhost:6379 whatever REDIS_URL
# says (Resque and Action Cable do read REDIS_URL). Rate-limit counters live in
# Rails.cache, so without this every run on a machine, parallel or not, would share
# them through that one Redis. Here the cache goes to the run's own redis-server.
if ENV["LAWGEN_HARNESS"] == "1" && ENV["REDIS_URL"].present?
  Rails.cache = ActiveSupport::Cache::RedisCacheStore.new(url: ENV["REDIS_URL"])
  ActiveSupport.on_load(:action_controller) { self.cache_store = Rails.cache }
end
""",
}


def _redis(port, *args):
    """One command over RESP; returns int, str, list or None."""
    import socket
    with socket.create_connection(("127.0.0.1", port), timeout=2) as so:
        so.sendall(("*%d\r\n" % len(args) + "".join("$%d\r\n%s\r\n" % (len(a.encode()), a) for a in args)).encode())
        f = so.makefile("rb")

        def read():
            line = f.readline().rstrip(b"\r\n")
            t, rest = line[:1], line[1:]
            if t == b":":
                return int(rest)
            if t in (b"+", b"-"):
                return rest.decode()
            if t == b"$":
                n = int(rest)
                if n < 0:
                    return None
                data = f.read(n + 2)[:-2]
                return data.decode("utf-8", "replace")
            if t == b"*":
                n = int(rest)
                return None if n < 0 else [read() for _ in range(n)]
            return None
        return read()


class Target:
    name = "rails"
    # same environment for every instance, as in the verification repo's reference.env
    BASE_ENV = {
        "RAILS_ENV": "production", "DISABLE_SSL": "true", "SKIP_TELEMETRY": "true",
        "APP_VERSION": "parity", "GIT_REVISION": "parity",
        "WEB_CONCURRENCY": "1", "RAILS_MAX_THREADS": "5", "JOB_CONCURRENCY": "1",
        "RAILS_LOG_LEVEL": "info",
        "SECRET_KEY_BASE": "lawgen-campfire-" + "0" * 112,
        "MAILER_FROM_ADDRESS": "campfire@example.com",
    }

    def __init__(self, app_dir, work):
        self.app = os.path.abspath(app_dir)
        self.work = os.path.abspath(work)
        self.procs = []

    def env(self):
        e = dict(os.environ)
        e["PATH"] = RUBY_BIN + ":" + e["PATH"]
        e.update(self.BASE_ENV)
        # gems installed once, shared by the mutant copies
        bundle = os.path.join(self.work, "bundle")
        if os.path.isdir(bundle):
            e["BUNDLE_PATH"] = bundle
        return e

    # ---- one-time preparation (dependencies, assets, the shared seed)
    def prepare(self, log, seed):
        for rel, text in HARNESS_FILES.items():
            path = os.path.join(self.app, rel)
            if not os.path.exists(path) or open(path).read() != text:
                open(path, "w").write(text)
        e = self.env()
        def sh(cmd):
            with open(log, "a") as f:
                f.write(f"\n$ {cmd}\n")
                f.flush()
                r = subprocess.run(cmd, shell=True, cwd=self.app, env=e, stdout=f, stderr=subprocess.STDOUT)
            if r.returncode:
                raise SystemExit(f"rails adapter: `{cmd}` failed (see {log})")
        if subprocess.run("bundle check", shell=True, cwd=self.app, env=e, capture_output=True).returncode:
            sh("bundle install -j8")
        if not os.path.exists(os.path.join(self.app, "public/assets/.manifest.json")):
            sh("bin/rails assets:precompile")
        if not os.path.exists(seed):
            # The seed every target starts from: an empty Campfire database as
            # the Rails app prepares it (schema, FTS table, message-count triggers).
            db = self.db_path()
            for s in ("", "-wal", "-shm"):
                if os.path.exists(db + s):
                    os.remove(db + s)
            sh("bin/rails db:prepare")
            sh(f"sqlite3 {db} 'PRAGMA wal_checkpoint(TRUNCATE);'")
            os.makedirs(os.path.dirname(seed), exist_ok=True)
            shutil.copy(db, seed)

    def db_path(self):
        return os.path.join(self.app, "storage/db/production.sqlite3")

    def reset_db(self, seed):
        db = self.db_path()
        os.makedirs(os.path.dirname(db), exist_ok=True)
        for s in ("", "-wal", "-shm"):
            if os.path.exists(db + s):
                os.remove(db + s)
        shutil.copy(seed, db)

    # ---- services
    def start_redis(self, port, log):
        p = subprocess.Popen(["redis-server", "--port", str(port), "--save", "", "--appendonly", "no", "--bind", "127.0.0.1"],
                             stdout=open(log, "a"), stderr=subprocess.STDOUT, start_new_session=True)
        self.procs.append(p)
        for _ in range(50):
            if subprocess.run(["redis-cli", "-p", str(port), "ping"], capture_output=True).stdout.strip() == b"PONG":
                return p
            time.sleep(0.1)
        raise SystemExit("rails adapter: redis-server did not start")

    def start(self, port, log, redis_port, smtp_port, base_url, cached=True):
        """Start one app instance on `port`. cached=False starts it with
        response reuse off (CAMPFIRE_RESPONSE_CACHE_MB=0, the switch the
        app documents), which also turns RecordCache off."""
        e = self.env()
        e.update({"LAWGEN_HARNESS": "1", "PORT": str(port), "PIDFILE": f"tmp/pids/lawgen-{port}.pid",
                  "REDIS_URL": f"redis://127.0.0.1:{redis_port}",
                  "SMTP_ADDRESS": "127.0.0.1", "SMTP_PORT": str(smtp_port), "BASE_URL": base_url})
        if not cached:
            e["CAMPFIRE_RESPONSE_CACHE_MB"] = "0"
        lf = open(log, "a")
        lf.write(f"\n$ bin/rails server (PORT={port}, cached={cached})\n")
        lf.flush()
        p = subprocess.Popen("exec bin/rails server", shell=True, cwd=self.app, env=e, stdout=lf,
                             stderr=subprocess.STDOUT, start_new_session=True)
        self.procs.append(p)
        return p

    def jobs_idle(self, redis_port):
        """Resque (in the Puma process) has nothing queued and nothing running:
        every resque:queue:* list is empty and no registered worker has a
        resque:worker:ID payload (Resque writes it while a job runs)."""
        try:
            queues = _redis(redis_port, "SMEMBERS", "resque:queues")
            for q in queues or []:
                if _redis(redis_port, "LLEN", f"resque:queue:{q}"):
                    return False
            for w in _redis(redis_port, "SMEMBERS", "resque:workers") or []:
                if _redis(redis_port, "EXISTS", f"resque:worker:{w}"):
                    return False
            return True
        except OSError:
            return True

    def base_url(self, port):
        return f"http://127.0.0.1:{port}"

    def stop(self):
        for p in reversed(self.procs):
            if p.poll() is not None:
                continue
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            for _ in range(60):
                if p.poll() is not None:
                    break
                time.sleep(0.1)
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()
        self.procs = []
