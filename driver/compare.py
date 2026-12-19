#!/usr/bin/env python3
"""compare.py — a target's merged run against its reference Rails run.

    compare.py REF_DIR TARGET_DIR [--examples N]

Prints each law by outcome pair: violated on the target and held on the
reference (the findings), violated on the target and not tested on the
reference (needs a look), violated on both, and held on the target but
violated on the reference. Examples come from the target's merged.json.
"""
import argparse
import json
import os


def load(d):
    m = json.load(open(os.path.join(d, "merged.json")))
    return {x["id"]: x for x in m["laws"]}, m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ref")
    ap.add_argument("target")
    ap.add_argument("--examples", type=int, default=1)
    a = ap.parse_args()
    ref, rm = load(a.ref)
    tgt, tm = load(a.target)
    count = lambda laws, s: sum(1 for x in laws.values() if x["status"] == s)
    print(f"reference: {rm['steps']} steps, {count(ref, 'VIOLATED')} violated, {count(ref, 'NOT TESTED')} not tested, {count(ref, 'ok')} held")
    print(f"target:    {tm['steps']} steps, {count(tgt, 'VIOLATED')} violated, {count(tgt, 'NOT TESTED')} not tested, {count(tgt, 'ok')} held")
    groups = {"FINDING (target violated, reference held)": [], "target violated, reference NOT TESTED": [],
              "violated on both": [], "reference violated, target held/not tested": []}
    for k, t in tgt.items():
        r = ref.get(k, {"status": "absent"})
        if t["status"] == "VIOLATED" and r["status"] == "ok":
            groups["FINDING (target violated, reference held)"].append(k)
        elif t["status"] == "VIOLATED" and r["status"] != "VIOLATED":
            groups["target violated, reference NOT TESTED"].append(k)
        elif t["status"] == "VIOLATED":
            groups["violated on both"].append(k)
        elif r["status"] == "VIOLATED":
            groups["reference violated, target held/not tested"].append(k)
    for g, ks in groups.items():
        print(f"\n== {g}: {len(ks)}")
        for k in sorted(ks):
            t = tgt[k]
            print(f"  {k}  (fail {t['fail']}/{t['hyp']})")
            for e in t["examples"][:a.examples] if g.startswith(("FINDING", "target")) else []:
                print(f"      {e[:400]}")


if __name__ == "__main__":
    main()
