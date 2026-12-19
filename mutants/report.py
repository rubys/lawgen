#!/usr/bin/env python3
"""report.py — markdown tables from score.py's results.

    report.py hand|mech

Prints the per-mutant table, the outcome counts, per-law-family catch counts
(how many viable mutants each family caught beyond baseline) and per-test-file
catch counts (how many viable mutants made a test in that file fail beyond the
unmodified app's failures)."""
import json
import os
import re
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from score import family, WORK  # noqa: E402


def test_files(r):
    """Test files with a failing test: from the log's `bin/rails test FILE:LINE` lines."""
    log = os.path.join(WORK, "score", r["_set"], re.sub(r"[^\w.-]+", "_", r["id"]), "tests.log")
    if not os.path.exists(log):
        return set()
    txt = open(log, errors="replace").read()
    return set(re.findall(r"^bin/rails test (test/\S+?\.rb):\d+", txt, re.M))


def main(which):
    import glob
    from score import classify
    rows = [json.load(open(f)) for f in sorted(glob.glob(os.path.join(WORK, "score", which, "*", "result.json")))]
    flaky0 = set(json.load(open(os.path.join(WORK, "score", "tests-baseline.json")))["flaky"])
    for r in rows:
        r["outcome"] = classify(r, flaky0)
    flaky = set(json.load(open(os.path.join(WORK, "score", "tests-baseline.json")))["flaky"])
    for r in rows:
        r["_set"] = which
    out = []
    out.append("| mutant | outcome | laws beyond baseline | Campfire tests failing (beyond baseline) | law time |")
    out.append("|---|---|---|---|---|")
    fam, tfile = Counter(), Counter()
    for r in rows:
        laws = r.get("laws", {})
        nv = laws.get("new_violations") or []
        tf = sorted({x.split(" [")[0] for x in r.get("tests", {}).get("failed", [])} - flaky)
        if r.get("outcome") != "not-viable":
            for f in sorted({family(x) for x in nv}):
                fam[f] += 1
            for f in test_files(r):
                tfile[f] += 1
        lawtxt = ", ".join(f"`{x}`" for x in nv[:4]) + (f" (+{len(nv) - 4})" if len(nv) > 4 else "")
        how = ""
        if laws.get("replay", {}).get("stopped_by"):
            how = " (replay)"
        elif laws.get("fresh", {}).get("stopped_by"):
            how = " (fresh search)"
        rid = r["id"] if which == "hand" else f"`{r['id']}`"
        tests_txt = str(len(tf)) + (": " + ", ".join(f"`{x}`" for x in tf[:2]) + (" …" if len(tf) > 2 else "") if tf else "")
        if r.get("tests", {}).get("rc") == "timeout":
            tests_txt = "timeout"
        out.append(f"| {rid} | {r.get('outcome')} | {lawtxt or '—'}{how} | {tests_txt} | {laws.get('laws_s', '')} s |")
    c = Counter(r.get("outcome") for r in rows)
    out.append("")
    out.append("Outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())))
    out.append("")
    out.append("| law family | mutants caught |")
    out.append("|---|---|")
    for k, v in fam.most_common():
        out.append(f"| `{k}` | {v} |")
    out.append("")
    out.append("| test file | mutants caught |")
    out.append("|---|---|")
    for k, v in tfile.most_common():
        out.append(f"| `{k}` | {v} |")
    print("\n".join(out))


if __name__ == "__main__":
    main(sys.argv[1])
