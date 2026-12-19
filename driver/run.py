#!/usr/bin/env python3
"""run.py — one law-checking run against one Campfire implementation.

    run.py --target rails --app DIR --gen GENDIR --out OUTDIR [--seed SEED.sqlite3]

Starts (through the target's adapter) a redis-server, the app on a free
port against a fresh copy of the seed database, and a second instance with
response caching off on the same database (for the cache-transparency
law); runs the SMTP sink and the driver in this process; stops everything
it started; runs lawcheck. Exits with lawcheck's status.
"""
import argparse
import importlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import lawdriver  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_up(base, procs, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if any(p.poll() is not None for p in procs):
            return False
        try:
            urllib.request.urlopen(base + "/up", timeout=5)
            return True
        except urllib.error.HTTPError:
            return True
        except Exception:
            time.sleep(0.3)
    return False


def _terminate(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


def main():
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 8192 if hard == resource.RLIM_INFINITY else min(8192, hard)
    if soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGHUP, _terminate)
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default="rails")
    ap.add_argument("--app", required=True)
    ap.add_argument("--gen", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", default=os.path.join(ROOT, ".work/seed/campfire.sqlite3"))
    ap.add_argument("--no-fresh", action="store_true")
    args = ap.parse_args()
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    log = os.path.join(out, "server.log")
    open(log, "w").close()
    gen = os.path.abspath(args.gen)
    adapter = importlib.import_module(f"adapters.{args.target}").Target(args.app, os.path.join(ROOT, ".work"))
    timing = {"target": args.target}
    t0 = time.time()
    adapter.prepare(log, os.path.abspath(args.seed))
    adapter.reset_db(os.path.abspath(args.seed))
    timing["prepare_s"] = round(time.time() - t0, 1)
    mailbox = lawdriver.Mailbox()
    smtp_port = lawdriver.start_smtp(mailbox)
    status = 1
    steps = os.path.join(out, "steps.jsonl")
    if os.path.exists(steps):
        os.remove(steps)
    try:
        redis_port = free_port()
        adapter.start_redis(redis_port, log)
        port = free_port()
        base = adapter.base_url(port)
        procs = [adapter.start(port, log, redis_port, smtp_port, base, cached=True)]
        fresh = None
        if not args.no_fresh:
            fport = free_port()
            fresh = adapter.base_url(fport)
            procs.append(adapter.start(fport, log, redis_port, smtp_port, base, cached=False))
        # so a parallel runner can stop what this run started if this process is killed
        json.dump([p.pid for p in adapter.procs], open(os.path.join(out, "pids.json"), "w"))
        t1 = time.time()
        ok = wait_up(base, procs, 180) and (fresh is None or wait_up(fresh, procs, 180))
        if not ok:
            print(f"run.py: server did not come up (see {log})")
            return 3
        timing["boot_s"] = round(time.time() - t1, 1)
        os.environ.update({"LAWGEN_BASE": base, "LAWGEN_FRESH_BASE": fresh or "", "LAWGEN_DB": adapter.db_path(),
                           "LAWGEN_MAPPING": os.path.join(gen, "mapping.json"), "LAWGEN_ROUTES": os.path.join(gen, "routes.json"),
                           "LAWGEN_STEPS": steps})
        import campfire
        if hasattr(adapter, "jobs_idle"):
            lawdriver.IDLE = lambda: adapter.jobs_idle(redis_port)
        orig = lawdriver.Mailbox
        lawdriver.Mailbox = lambda: mailbox   # the driver uses the sink started above
        t2 = time.time()
        try:
            campfire.main()
        except Exception as e:
            import traceback
            traceback.print_exc()
            print(f"run.py: driver stopped: {e!r}")
        finally:
            lawdriver.Mailbox = orig
        timing["drive_s"] = round(time.time() - t2, 1)
    finally:
        adapter.stop()
    t3 = time.time()
    lawcheck = os.path.join(ROOT, "lean", ".lake", "build", "bin", "lawcheck")
    with open(os.path.join(out, "lawcheck.txt"), "w") as f:
        r = subprocess.run([lawcheck, steps, os.path.join(out, "report.json")], stdout=subprocess.PIPE, text=True)
        f.write(r.stdout)
    tail = [l for l in r.stdout.splitlines() if l.startswith("lawcheck:")]
    print("\n".join(tail))
    timing["lawcheck_s"] = round(time.time() - t3, 1)
    timing["total_s"] = round(time.time() - t0, 1)
    json.dump(timing, open(os.path.join(out, "timing.json"), "w"), indent=1)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
