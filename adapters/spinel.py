"""Adapter for Roundhouse's Spinel build of Campfire (one native binary).

The app directory is the run-time file set of an emitted tree after
`spin build` (docs/guide/spinel.md, "Deploying"): `campfire` (the binary,
build/bin/blog in the tree), `static/`, `public/`, `db/`, `config/`, and a
writable `storage/`. The binary reads Rails' schema as is, so the seed is
the empty database the matching Rails reference (upstream c8f74a0, the
revision Roundhouse's CI pins as CAMPFIRE_SHA) prepares with
`bin/rails db:prepare`.

RAILS_ENV=production as for Rails; BLOG_DB names the SQLite file
explicitly. Jobs run inline in the binary (runtime/active_job.rb), and
Action Cable is in-process, so there is no Redis and no jobs_idle. The
second, uncached instance turns off both the Tep response cache
(ROUNDHOUSE_RESPONSE_CACHE=0) and Campfire's own (CAMPFIRE_RESPONSE_CACHE_MB=0).
"""
import os
import shutil
import signal
import subprocess
import time


class Target:
    name = "spinel"
    BASE_ENV = {
        "RAILS_ENV": "production", "DISABLE_SSL": "true", "SKIP_TELEMETRY": "true",
        "APP_VERSION": "parity", "GIT_REVISION": "parity",
        "SECRET_KEY_BASE": "lawgen-campfire-" + "0" * 112,
        "SPINEL_WORKERS": os.environ.get("LAWGEN_SPINEL_WORKERS", "4"),
    }

    def __init__(self, app_dir, work):
        self.app = os.path.abspath(app_dir)
        self.work = os.path.abspath(work)
        self.procs = []

    def prepare(self, log, seed):
        if not os.path.exists(os.path.join(self.app, "campfire")):
            raise SystemExit(f"spinel adapter: no campfire binary in {self.app}")
        if not os.path.exists(seed):
            raise SystemExit(f"spinel adapter: no seed at {seed}")

    def db_path(self):
        return os.path.join(self.app, "storage", "db", "production.sqlite3")

    def reset_db(self, seed):
        db = self.db_path()
        os.makedirs(os.path.dirname(db), exist_ok=True)
        for s in ("", "-wal", "-shm"):
            if os.path.exists(db + s):
                os.remove(db + s)
        shutil.copy(seed, db)

    def start_redis(self, port, log):
        return None

    def start(self, port, log, redis_port, smtp_port, base_url, cached=True):
        e = dict(os.environ)
        e.update(self.BASE_ENV)
        e.update({"BLOG_DB": self.db_path(), "PORT": str(port), "BINDING": "127.0.0.1",
                  "SMTP_ADDRESS": "127.0.0.1", "SMTP_PORT": str(smtp_port), "BASE_URL": base_url})
        if not cached:
            e["ROUNDHOUSE_RESPONSE_CACHE"] = "0"
            e["CAMPFIRE_RESPONSE_CACHE_MB"] = "0"
        lf = open(log, "a")
        lf.write(f"\n$ campfire -p {port} (cached={cached})\n")
        lf.flush()
        p = subprocess.Popen([os.path.join(self.app, "campfire"), "-p", str(port)], cwd=self.app, env=e, stdout=lf,
                             stderr=subprocess.STDOUT, start_new_session=True)
        self.procs.append(p)
        return p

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
