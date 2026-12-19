"""Adapter for the Rust port of Campfire (basecamp/once-campfire-rust).

The app directory holds one file that matters, the `campfire` binary built
with `cargo build --release -p campfire` (prun copies it into every slot).
The binary reads Rails' schema and storage layout as is, so the seed is the
empty database the matching Rails reference (upstream 90b3300, the port's
`reference/` submodule) prepares with `bin/rails db:prepare`; run.py's
--seed points at it.

The binary is two listeners: the front server (Thruster's job) on
HTTP_PORT, and the app on TARGET_PORT (loopback). The Rails adapter drives
Puma directly, with no Thruster in front, so this adapter drives the app
listener on TARGET_PORT and puts the front server on a throwaway port.

No Redis, no Resque (in-process job queues), so there is no jobs_idle:
settle falls back on two equal database reads. No SMTP either: the port's
reference has no password-reset mail, so the SMTP sink just sits idle.
"""
import os
import signal
import socket
import subprocess
import time


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Target:
    name = "rust"
    BASE_ENV = {
        "RAILS_ENV": "production", "DISABLE_SSL": "true",
        "APP_VERSION": "parity", "GIT_REVISION": "parity",
        "RAILS_MAX_THREADS": "5", "JOB_CONCURRENCY": "1",
        "RAILS_LOG_LEVEL": "info",
        "SECRET_KEY_BASE": "lawgen-campfire-" + "0" * 112,
    }

    def __init__(self, app_dir, work):
        self.app = os.path.abspath(app_dir)
        self.work = os.path.abspath(work)
        self.procs = []

    def prepare(self, log, seed):
        if not os.path.exists(os.path.join(self.app, "campfire")):
            raise SystemExit(f"rust adapter: no campfire binary in {self.app}")
        if not os.path.exists(seed):
            raise SystemExit(f"rust adapter: no seed at {seed} (make it with the reference Rails' db:prepare)")

    def storage(self):
        return os.path.join(self.app, "storage")

    def db_path(self):
        return os.path.join(self.storage(), "db", "production.sqlite3")

    def reset_db(self, seed):
        import shutil
        db = self.db_path()
        os.makedirs(os.path.dirname(db), exist_ok=True)
        for s in ("", "-wal", "-shm"):
            if os.path.exists(db + s):
                os.remove(db + s)
        shutil.copy(seed, db)

    def start_redis(self, port, log):
        return None   # no Redis in the port

    def start(self, port, log, redis_port, smtp_port, base_url, cached=True):
        e = dict(os.environ)
        e.update(self.BASE_ENV)
        e.update({"TARGET_PORT": str(port), "HTTP_PORT": str(_free_port()),
                  "CAMPFIRE_STORAGE_PATH": self.storage(),
                  "SMTP_ADDRESS": "127.0.0.1", "SMTP_PORT": str(smtp_port), "BASE_URL": base_url})
        if not cached:
            e["CAMPFIRE_RESPONSE_CACHE_MB"] = "0"
        lf = open(log, "a")
        lf.write(f"\n$ campfire server (TARGET_PORT={port}, cached={cached})\n")
        lf.flush()
        p = subprocess.Popen([os.path.join(self.app, "campfire"), "server"], cwd=self.app, env=e, stdout=lf,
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
