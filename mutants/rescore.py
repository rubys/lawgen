#!/usr/bin/env python3
"""rescore.py hand|mech — list mutants whose law runs hit a harness failure
(a step with status 599: the driver's request failed, e.g. out of file
descriptors before that was fixed; or a run that timed out), and drop their
law results so `score.py --only` runs them again.

Prints the ids, comma-separated, for score.py --only."""
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(os.path.dirname(HERE), ".work")


def harness_failed(d):
    for f in glob.glob(os.path.join(d, "replay", "*", "steps.jsonl")) + glob.glob(os.path.join(d, "fresh", "*", "steps.jsonl")):
        with open(f) as fh:
            for line in fh:
                if '"status": 599' in line:
                    return "599"
    r = json.load(open(os.path.join(d, "result.json")))
    if r.get("laws", {}).get("harness_timeout"):
        return "timeout"
    return None


def main(which):
    ids = []
    for d in sorted(glob.glob(os.path.join(WORK, "score", which, "*"))):
        rf = os.path.join(d, "result.json")
        if not os.path.exists(rf):
            continue
        why = harness_failed(d)
        if why:
            r = json.load(open(rf))
            r.setdefault("rescored_because", []).append(why)
            r.pop("laws", None)
            json.dump(r, open(rf, "w"), indent=1)
            ids.append(r["id"])
            print(f"{r['id']}: {why}", file=sys.stderr)
    print(",".join(ids))


if __name__ == "__main__":
    main(sys.argv[1])
