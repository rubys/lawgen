#!/usr/bin/env python3
"""score.py — score mutants by replaying a clean parallel run.

    score.py --clean DIR --set hand|mech|baseline [--only ID,ID] [--no-tests] [--no-laws]
             [--test-lanes 2] [--test-workers 6] [--out DIR]

Laws. For each mutant, the N instances of the clean run DIR are replayed
against the mutant (driver/prun.py --replay: same seeds, same sweep shards),
in parallel, and stopped as soon as any instance violates a law beyond the
baseline (the laws the clean run and its unmodified replay violated, plus
prun.EXCLUDED). Only if the replay ends without one does a short fresh
search run (new seeds, no sweep). Mutants run one after another, each over
all N slots.

Tests. Campfire's own `bin/rails test` (unit + integration; the system
tests are left out, see README) runs in separate slots, --test-lanes at a
time, beside the law runs. A test counts only if it does not also fail on
the unmodified app (tests/baseline runs).

Outcome per mutant: laws-only, tests-only, both, neither, or not-viable
(the app does not boot in any law instance, or every test fails/errors).
A harness crash or timeout is recorded as such and never counts as a catch.
"""
import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORK = os.path.join(ROOT, ".work")
sys.path.insert(0, os.path.join(ROOT, "driver"))
sys.path.insert(0, HERE)
import prun  # noqa: E402

RUBY_BIN = os.path.expanduser("~/.local/share/mise/installs/ruby/4.0.9/bin")
TEST_SLOT0 = 100


def hand_mutants():
    import mutants as M
    out = []
    for mid, path, old, new, what, aim in M.MUTANTS:
        if mid == "baseline":
            continue
        out.append({"id": mid, "file": path, "what": what, "aimed_at": aim, "patch": [{"file": path, "old": old, "new": new}]})
    return out


def mech_mutants():
    return json.load(open(os.path.join(WORK, "mech.json")))["mutants"]


def family(law):
    """The law's family: the generated families by their prefix, the
    hand-written ones by their own id."""
    head = law.split(" ")[0]
    if head.startswith("inv."):
        kind = head.split(".")[2] if head.count(".") >= 2 else head
        return "inv." + re.sub(r"\(.*", "", kind)
    if re.match(r"^\w+\.\w+\.dependent_", head):
        return "assoc.dependent"
    return head


# ---------------------------------------------------------------- tests

def tenv(workers):
    e = dict(os.environ)
    e["PATH"] = RUBY_BIN + ":" + e["PATH"]
    e["BUNDLE_PATH"] = os.path.join(WORK, "bundle")
    for k in [k for k in e if k.startswith("RAILS_") or k in ("SECRET_KEY_BASE", "REDIS_URL")]:
        del e[k]
    e["PARALLEL_WORKERS"] = str(workers)
    return e


def parse_tests(txt):
    m = re.findall(r"(\d+) runs, (\d+) assertions, (\d+) failures, (\d+) errors", txt)
    counts = [int(x) for x in m[-1]] if m else None
    failed = sorted({x.split(" [")[0] for x in set(re.findall(r"^([\w:]+Test#test_[^\[\n]+?) \[", txt, re.M)) |
                     set(re.findall(r"^([\w:]+Test#test_[^\n]+?):\n", txt, re.M))})
    files = sorted(set(re.findall(r"^bin/rails test (test/\S+?\.rb):\d+", txt, re.M)))
    return counts, failed, files


def run_tests(slot, patch, log, workers, timeout=900):
    app = prun.prepare_slot(slot, patch)
    t = time.time()
    with open(log, "w") as f:
        p = subprocess.Popen("bin/rails test", shell=True, cwd=app, env=tenv(workers), stdout=f, stderr=subprocess.STDOUT,
                             start_new_session=True)
        try:
            rc = p.wait(timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9)
            p.wait()
            rc = "timeout"
    txt = open(log, errors="replace").read()
    counts, failed, files = parse_tests(txt)
    return {"rc": rc, "secs": round(time.time() - t, 1), "counts": counts, "failed": failed, "files": files}


# ---------------------------------------------------------------- laws

def run_laws(m, clean, n, base_set, out, fresh_examples, fresh_spe, slots=None):
    res = {}
    t = time.time()
    try:
        s = prun.run_instances(n, os.path.join(out, "replay"), replay=clean, stop_beyond=base_set, patch=m["patch"], slots=slots,
                               seed0=1, timeout=1200, quiet=True)
    except ValueError as e:
        return {"error": str(e)}
    res["replay"] = {k: s[k] for k in ("stopped_by", "new_violations", "steps", "wall_s", "exit_codes")}
    boot_fail = all(c == 3 for c in s["exit_codes"])
    res["boot_failed"] = boot_fail
    new = set(s["new_violations"]) if s["stopped_by"] != "timeout" else set(s["violated"]) - base_set
    if not new and not boot_fail and fresh_examples:
        s2 = prun.run_instances(n, os.path.join(out, "fresh"), seed0=9000, examples=fresh_examples, spe=fresh_spe,
                                sweep=False, tour=False, stop_beyond=base_set, patch=m["patch"], slots=slots, timeout=900, quiet=True)
        res["fresh"] = {k: s2[k] for k in ("stopped_by", "new_violations", "steps", "wall_s", "exit_codes")}
        new = set(s2["new_violations"]) if s2["stopped_by"] != "timeout" else set(s2["violated"]) - base_set
    res["new_violations"] = sorted(new)
    res["harness_timeout"] = s["stopped_by"] == "timeout"
    res["laws_s"] = round(time.time() - t, 1)
    return res


def classify(r, flaky_tests):
    laws = r.get("laws", {})
    tests = r.get("tests", {})
    tfailed = [x for x in tests.get("failed", []) if x not in flaky_tests]
    counts = tests.get("counts")
    all_fail = counts is not None and counts[0] > 0 and counts[2] + counts[3] >= counts[0]
    no_run = tests and (counts is None or counts[0] == 0)
    if laws.get("boot_failed") or all_fail or (no_run and tests.get("rc") not in (0, "timeout")):
        return "not-viable"
    L = bool(laws.get("new_violations"))
    T = bool(tfailed) or tests.get("rc") == "timeout"
    if laws.get("error"):
        return "harness-error"
    return {(True, True): "both", (True, False): "laws-only", (False, True): "tests-only", (False, False): "neither"}[(L, T)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean", required=True)
    ap.add_argument("--baseline", help="JSON list of law ids violated by the unmodified app (default: clean merged + its replay)")
    ap.add_argument("--set", required=True, choices=["hand", "mech"])
    ap.add_argument("--only")
    ap.add_argument("--out")
    ap.add_argument("--no-tests", action="store_true")
    ap.add_argument("--no-laws", action="store_true")
    ap.add_argument("--test-lanes", type=int, default=2)
    ap.add_argument("--test-workers", type=int, default=6)
    ap.add_argument("--fresh-examples", type=int, default=1)
    ap.add_argument("--fresh-spe", type=int, default=40)
    ap.add_argument("--law-lanes", type=int, default=1, help="mutants whose laws run at once, each on its own N slots")
    a = ap.parse_args()
    clean = os.path.abspath(a.clean)
    n = json.load(open(os.path.join(clean, "summary.json")))["n"]
    base = set(json.load(open(a.baseline))) if a.baseline else set(json.load(open(os.path.join(clean, "summary.json")))["violated"])
    base |= set(prun.EXCLUDED)
    flaky_tests = set()
    fb = os.path.join(WORK, "score", "tests-baseline.json")
    if os.path.exists(fb):
        flaky_tests = set(json.load(open(fb))["flaky"])
    ms = hand_mutants() if a.set == "hand" else mech_mutants()
    if a.only:
        want = set(a.only.split(","))
        ms = [m for m in ms if m["id"] in want]
    outdir = os.path.abspath(a.out or os.path.join(WORK, "score", a.set))
    os.makedirs(outdir, exist_ok=True)
    lock = threading.Lock()

    def path_of(m):
        return os.path.join(outdir, re.sub(r"[^\w.-]+", "_", m["id"]))

    def save(m, key, val):
        with lock:
            d = path_of(m)
            os.makedirs(d, exist_ok=True)
            f = os.path.join(d, "result.json")
            r = json.load(open(f)) if os.path.exists(f) else {k: m[k] for k in m if k != "patch"}
            r[key] = val
            r["outcome"] = classify(r, flaky_tests)
            json.dump(r, open(f, "w"), indent=1)

    def done(m, key):
        f = os.path.join(path_of(m), "result.json")
        return os.path.exists(f) and key in json.load(open(f))

    def test_job(i_m):
        i, m = i_m
        if done(m, "tests"):
            return
        slot = TEST_SLOT0 + lanes_of[threading.get_ident()]
        r = run_tests(slot, m["patch"], os.path.join(path_of(m), "tests.log"), a.test_workers)
        save(m, "tests", r)
        print(f"[tests] {m['id']}: {r['counts']} {len([x for x in r['failed'] if x not in flaky_tests])} beyond baseline, {r['secs']} s", flush=True)

    lanes_of = {}
    lane_lock = threading.Lock()

    def init_lane():
        with lane_lock:
            lanes_of[threading.get_ident()] = len(lanes_of)

    for m in ms:
        os.makedirs(path_of(m), exist_ok=True)
    tex = None
    if not a.no_tests:
        tex = concurrent.futures.ThreadPoolExecutor(a.test_lanes, initializer=init_lane)
        tfuts = [tex.submit(test_job, (i, m)) for i, m in enumerate(ms)]
    if not a.no_laws:
        todo = [m for m in ms if not done(m, "laws")]
        qlock = threading.Lock()

        def law_lane(k):
            slots = list(range(k * n, k * n + n))
            while True:
                with qlock:
                    if not todo:
                        return
                    m = todo.pop(0)
                r = run_laws(m, clean, n, base, path_of(m), a.fresh_examples, a.fresh_spe, slots=slots)
                save(m, "laws", r)
                print(f"[laws] {m['id']}: new {r.get('new_violations')} replay={r.get('replay', {}).get('stopped_by')} "
                      f"fresh={'fresh' in r} boot_failed={r.get('boot_failed')} {r.get('laws_s')} s", flush=True)
        ths = [threading.Thread(target=law_lane, args=(k,)) for k in range(a.law_lanes)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
    if tex:
        for f in tfuts:
            f.result()
        tex.shutdown()
    rows = []
    for m in ms:
        f = os.path.join(path_of(m), "result.json")
        if os.path.exists(f):
            r = json.load(open(f))
            r["outcome"] = classify(r, flaky_tests)
            json.dump(r, open(f, "w"), indent=1)
            rows.append(r)
    json.dump(rows, open(os.path.join(outdir, "summary.json"), "w"), indent=1)
    from collections import Counter
    print(Counter(r["outcome"] for r in rows))


if __name__ == "__main__":
    main()
