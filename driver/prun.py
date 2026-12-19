#!/usr/bin/env python3
"""prun.py — N independent law-checking runs at once, merged.

    prun.py --n N --out DIR [--seed0 S] [--examples E] [--spe K] [--no-sweep]
            [--replay DIR] [--stop-beyond BASELINE.json] [--patch FILE.json]

Each instance gets its own copy of the app (.work/slots/K/app, refreshed
from .work/rails with rsync before every run, so a mutant planted in a slot
never outlives its run), and through driver/run.py its own SQLite file, its
own pair of Rails servers on free ports, its own redis-server, its own SMTP
sink and its own driver seed (LAWGEN_SEED = seed0 + i). The route sweep is
split across the instances (instance i takes every N-th route).

Every instance records the action seeds it drew (DIR/i/seeds.txt). With
--replay DIR0 an instance replays DIR0/i's seeds in place of Hypothesis'
search: same seed, same sweep shard, same sequence of actions.

With --stop-beyond B the instances are watched: lawcheck runs over each
growing steps file, and as soon as any instance violates a law that is not
in B's list (the clean run's violations, plus the excluded laws) every
instance of this run is stopped.

The merged report (DIR/merged.json) sums each law's hyp / pass / fail over
the instances; DIR/summary.json has steps, wall time and throughput.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORK = os.path.join(ROOT, ".work")
PRISTINE = os.path.join(WORK, "rails")
GEN = os.path.join(WORK, "gen")
PY = os.path.join(WORK, "venv", "bin", "python")
LAWCHECK = os.path.join(ROOT, "lean", ".lake", "build", "bin", "lawcheck")

# Laws left out of every mutant score, with the reason (README: "Excluded").
EXCLUDED = {
    "no_server_error POST /users/:user_id/push_subscriptions/:push_subscription_id/test_notifications":
        "the driver stores push keys no browser produces (so nothing is ever delivered to a real push "
        "service); sending a test notification to one is a 500, and whether the sweep picks the actor's "
        "own subscription is chance, so this law fired under unrelated mutants",
}


SLOTS = os.path.join(WORK, "slots")
TARGET = "rails"
SEED = None   # run.py's default (.work/seed/campfire.sqlite3)


def slot_app(k):
    return os.path.join(SLOTS, str(k), "app")


def prepare_slot(k, patch=None, src=None):
    """Refresh slot k from the pristine copy, then apply patch:
    [{"file": rel, "old": text, "new": text}] (old must occur exactly once)
    or [{"file": rel, "content": text}]."""
    src = src or PRISTINE
    app = slot_app(k)
    os.makedirs(app, exist_ok=True)
    subprocess.run(["rsync", "-a", "--delete", "--exclude", "/storage", "--exclude", "/tmp", "--exclude", "/log",
                    "--exclude", "/.git", src + "/", app + "/"], check=True)
    for d in ("tmp/pids", "log", "storage"):
        os.makedirs(os.path.join(app, d), exist_ok=True)
    # the app's .bundle/config says BUNDLE_PATH "../bundle" (local config wins
    # over the environment): point every slot's ../bundle at the shared gems
    link = os.path.join(os.path.dirname(app), "bundle")
    if os.path.isdir(link) and not os.path.islink(link):
        shutil.rmtree(link)
    if not os.path.islink(link):
        os.symlink(os.path.join(WORK, "bundle"), link)
    for p in patch or []:
        path = os.path.join(app, p["file"])
        if "content" in p:
            open(path, "w").write(p["content"])
            continue
        s = open(path).read()
        if s.count(p["old"]) != 1:
            raise ValueError(f"patch text not found exactly once in {p['file']}: {p['old'][:60]!r}")
        open(path, "w").write(s.replace(p["old"], p["new"], 1))
    return app


def kill_tree(proc, out):
    """Stop run.py (it stops its servers on SIGTERM) and anything it left."""
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    pidf = os.path.join(out, "pids.json")
    if os.path.exists(pidf):
        for pid in json.load(open(pidf)):
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pid, sig)
                    time.sleep(0.5)
                except (ProcessLookupError, PermissionError):
                    break


def lawcheck(steps, report):
    r = subprocess.run([LAWCHECK, steps, report], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    if not os.path.exists(report):
        return None
    return json.load(open(report))


def violated(rep):
    return {x["id"] for x in rep["laws"] if x["status"] == "VIOLATED"} if rep else set()


def merge(reports):
    """Sum each law's tallies over the instances' reports."""
    laws, order = {}, []
    steps = unreadable = 0
    for i, rep in reports:
        if not rep:
            continue
        steps += rep["steps"]
        unreadable += rep.get("unreadable", 0)
        for x in rep["laws"]:
            if x["id"] not in laws:
                laws[x["id"]] = {"id": x["id"], "source": x["source"], "says": x["says"], "hyp": 0, "pass": 0, "fail": 0,
                                 "examples": [], "violated_in": []}
                order.append(x["id"])
            m = laws[x["id"]]
            for k in ("hyp", "pass", "fail"):
                m[k] += x[k]
            if x["fail"]:
                m["violated_in"].append(i)
                m["examples"] += [f"[instance {i}] {e}" for e in x["examples"][:2]]
    out = []
    for k in order:
        m = laws[k]
        m["status"] = "VIOLATED" if m["fail"] else ("NOT TESTED" if m["hyp"] == 0 else "ok")
        out.append(m)
    return {"steps": steps, "unreadable": unreadable, "laws": out}


def avail_gb():
    if os.path.exists("/proc/meminfo"):
        for l in open("/proc/meminfo"):
            if l.startswith("MemAvailable:"):
                return int(l.split()[1]) / 2**20
    vm = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    pg = {l.split(":")[0]: int(l.split(":")[1].strip(" .")) for l in vm.splitlines()[1:]
          if ":" in l and l.split(":")[1].strip(" .").isdigit()}
    return (pg.get("Pages free", 0) + pg.get("Pages inactive", 0) + pg.get("Pages speculative", 0)) * 16384 / 2**30


def sample_load(stop, samples):
    while not stop.is_set():
        try:
            rails = subprocess.run("ps -eo rss,args | grep -E 'puma|rails server' | grep -v grep | awk '{s+=$1} END {print s}'",
                                   shell=True, capture_output=True, text=True).stdout.strip()
            samples.append({"t": time.time(), "load1": os.getloadavg()[0], "avail_gb": round(avail_gb(), 1),
                            "rails_rss_gb": round(int(rails or 0) / 2**20, 2)})
        except Exception:
            pass
        stop.wait(5)


def run_instances(n, out, *, seed0=1, examples=None, spe=None, sweep=True, tour=True, replay=None, stop_beyond=None,
                  patch=None, slots=None, timeout=3600, check_every=20, quiet=False, cancel=None):
    """Run n instances (slots `slots`, default 0..n-1); returns the summary dict.
    cancel: a threading.Event that stops the run from outside."""
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    slots = slots or list(range(n))
    t0 = time.time()
    procs = []
    for i in range(n):
        app = prepare_slot(slots[i], patch)
        d = os.path.join(out, str(i))
        os.makedirs(d, exist_ok=True)
        for f in ("steps.jsonl", "report.json", "partial.json", "pids.json", "seeds.txt"):
            if os.path.exists(os.path.join(d, f)):
                os.remove(os.path.join(d, f))
        env = dict(os.environ, LAWGEN_SEED=str(seed0 + i), LAWGEN_SHARD=str(i), LAWGEN_SHARDS=str(n),
                   LAWGEN_SWEEP="1" if sweep else "0", LAWGEN_TOUR="1" if tour else "0",
                   LAWGEN_SEEDS_OUT=os.path.join(d, "seeds.txt"))
        if examples is not None:
            env["LAWGEN_EXAMPLES"] = str(examples)
        if spe is not None:
            env["LAWGEN_STEPS_PER_EXAMPLE"] = str(spe)
        if replay:
            env["LAWGEN_REPLAY"] = os.path.join(replay, str(i), "seeds.txt")
            env.pop("LAWGEN_SEEDS_OUT")
            env["LAWGEN_SEEDS_OUT"] = os.path.join(d, "seeds.txt")
        log = open(os.path.join(d, "run.log"), "w")
        cmd = [PY, os.path.join(HERE, "run.py"), "--target", TARGET, "--app", app, "--gen", GEN, "--out", d]
        if SEED:
            cmd += ["--seed", SEED]
        p = subprocess.Popen(cmd,
                             cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        procs.append((i, p, d))
    stop_load, samples = threading.Event(), []
    th = threading.Thread(target=sample_load, args=(stop_load, samples), daemon=True)
    th.start()
    stopped_by, new = None, set()
    deadline = time.time() + timeout
    last_check = time.time()
    try:
        while any(p.poll() is None for _, p, _ in procs):
            if time.time() > deadline:
                stopped_by = "timeout"
                break
            if cancel is not None and cancel.is_set():
                stopped_by = "cancelled"
                break
            time.sleep(1)
            if stop_beyond is not None and time.time() - last_check > check_every:
                last_check = time.time()
                for i, p, d in procs:
                    st = os.path.join(d, "steps.jsonl")
                    if p.poll() is None and os.path.exists(st):
                        rep = lawcheck(st, os.path.join(d, "partial.json"))
                        nv = violated(rep) - stop_beyond
                        if nv:
                            stopped_by, new = f"instance {i}", nv
                            break
                if stopped_by:
                    break
    finally:
        for i, p, d in procs:
            kill_tree(p, d)
        stop_load.set()
    drive_end = time.time()
    reports = []
    for i, p, d in procs:
        st = os.path.join(d, "steps.jsonl")
        rep_path = os.path.join(d, "report.json")
        rep = json.load(open(rep_path)) if (os.path.exists(rep_path) and not stopped_by) else (
            lawcheck(st, rep_path) if os.path.exists(st) else None)
        reports.append((i, rep))
    merged = merge(reports)
    json.dump(merged, open(os.path.join(out, "merged.json"), "w"), indent=1)
    timings = []
    for i, p, d in procs:
        tf = os.path.join(d, "timing.json")
        timings.append(json.load(open(tf)) if os.path.exists(tf) else None)
    v = violated(merged)
    summary = {
        "n": n, "seed0": seed0, "replay": replay, "stopped_by": stopped_by,
        "new_violations": sorted(new or (v - stop_beyond if stop_beyond is not None else set())),
        "violated": sorted(v), "not_tested": sum(1 for x in merged["laws"] if x["status"] == "NOT TESTED"),
        "held": sum(1 for x in merged["laws"] if x["status"] == "ok"), "laws": len(merged["laws"]),
        "steps": merged["steps"], "unreadable": merged["unreadable"],
        "per_instance_steps": [r["steps"] if r else None for _, r in reports],
        "exit_codes": [p.returncode for _, p, _ in procs],
        "wall_s": round(drive_end - t0, 1),
        "drive_s": [t.get("drive_s") if t else None for t in timings],
        "boot_s": [t.get("boot_s") if t else None for t in timings],
        "steps_per_s": round(merged["steps"] / max(drive_end - t0, 1e-9), 2),
        "load1_max": max((s["load1"] for s in samples), default=None),
        "load1_mean": round(sum(s["load1"] for s in samples) / len(samples), 2) if samples else None,
        "avail_gb_min": min((s["avail_gb"] for s in samples), default=None),
        "rails_rss_gb_max": max((s["rails_rss_gb"] for s in samples), default=None),
    }
    json.dump(summary, open(os.path.join(out, "summary.json"), "w"), indent=1)
    json.dump(samples, open(os.path.join(out, "load.json"), "w"))
    if not quiet:
        print(json.dumps({k: summary[k] for k in ("n", "steps", "wall_s", "steps_per_s", "load1_mean", "load1_max",
                                                  "avail_gb_min", "rails_rss_gb_max", "stopped_by", "violated")}, indent=1))
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed0", type=int, default=1)
    ap.add_argument("--examples", type=int)
    ap.add_argument("--spe", type=int)
    ap.add_argument("--no-sweep", action="store_true")
    ap.add_argument("--no-tour", action="store_true")
    ap.add_argument("--replay")
    ap.add_argument("--stop-beyond", help="JSON list of law ids (or a summary.json) not to stop on")
    ap.add_argument("--patch", help="JSON patch list applied to every slot")
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--target", default="rails", help="adapter module under adapters/")
    ap.add_argument("--pristine", help="the app copy slots are refreshed from (default .work/rails)")
    ap.add_argument("--slots", help="directory of the per-instance app copies (default .work/slots)")
    ap.add_argument("--seed", help="seed database (default .work/seed/campfire.sqlite3)")
    a = ap.parse_args()
    global PRISTINE, SLOTS, TARGET, SEED
    TARGET = a.target
    if a.pristine:
        PRISTINE = os.path.abspath(a.pristine)
    if a.slots:
        SLOTS = os.path.abspath(a.slots)
    if a.seed:
        SEED = os.path.abspath(a.seed)
    stop = None
    if a.stop_beyond:
        j = json.load(open(a.stop_beyond))
        stop = set(j["violated"] if isinstance(j, dict) else j) | set(EXCLUDED)
    patch = json.load(open(a.patch)) if a.patch else None

    def term(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, term)
    s = run_instances(a.n, a.out, seed0=a.seed0, examples=a.examples, spe=a.spe, sweep=not a.no_sweep, tour=not a.no_tour,
                      replay=os.path.abspath(a.replay) if a.replay else None, stop_beyond=stop, patch=patch, timeout=a.timeout)
    return 0 if not s["violated"] else 1


if __name__ == "__main__":
    sys.exit(main())
