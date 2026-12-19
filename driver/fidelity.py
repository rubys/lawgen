#!/usr/bin/env python3
"""fidelity.py A B — how closely run B (a replay) repeated run A's requests.

For each instance i, compares the step sequences of A/i and B/i: each step
as its requests' (verb, path, actor, tag). Reports the common prefix and
the share of positions that agree, per instance and overall."""
import difflib
import json
import os
import sys

SECRET = {"join_code", "token", "bot_key"}


def seq(path):
    out = []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            # the route and the parameters, less the run's own secrets (join
            # code, reset token, bot key), which differ between any two runs
            out.append(tuple((q["route"], q["actor"], q["tag"],
                              tuple(sorted((k, v) for k, v in q["params"] if k not in SECRET)))
                             for q in r["reqs"]) or (r["kind"],))
    return out


def main(a, b):
    tot = same = 0
    rows = []
    i = 0
    while os.path.exists(os.path.join(a, str(i), "steps.jsonl")) and os.path.exists(os.path.join(b, str(i), "steps.jsonl")):
        x, y = seq(os.path.join(a, str(i), "steps.jsonl")), seq(os.path.join(b, str(i), "steps.jsonl"))
        pre = next((k for k, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
        m = difflib.SequenceMatcher(a=x, b=y, autojunk=False)
        matched = sum(blk.size for blk in m.get_matching_blocks())
        rows.append({"instance": i, "a_steps": len(x), "b_steps": len(y), "common_prefix": pre, "matched": matched})
        tot += len(x)
        same += matched
        i += 1
    res = {"instances": rows, "a_steps": tot, "matched": same, "share": round(same / max(tot, 1), 3)}
    print(json.dumps(res, indent=1))
    return res


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
