#!/usr/bin/env python3
"""mech.py — mechanical single-operator mutants of Campfire's Ruby, sampled.

    mech.py APP_DIR OUT.json [--n 150] [--seed 1]

The operators and the rules for where they apply are those of
caracal/bench/ruby_mutants.py (copied here, not imported; the original is
unchanged): comparison, equality, boolean and arithmetic operator swaps,
true/false, a dropped `!`, a constant incremented. They apply to the Ruby
in app/**/*.rb outside strings and comments, `class`/`module` lines left
alone. app/models/import/** (the Campfire-export importer, which no route
the driver reaches can exercise without an export file) is left out, as are
views (only .rb files are mutated here).

From every candidate a uniform random sample of --n is drawn with a fixed
seed, so the sample is reproducible and not chosen by hand. Each mutant is
written as {"id", "file", "line", "operator", "before", "after", "patch"}.
"""
import json
import random
import re
import sys
from pathlib import Path

OPERATORS = [
    ("lt-le", r"(?<= )<(?= )", "<="),
    ("le-lt", r"(?<= )<=(?= )", "<"),
    ("gt-ge", r"(?<= )>(?= )", ">="),
    ("ge-gt", r"(?<= )>=(?= )", ">"),
    ("lt-gt", r"(?<= )<(?= )", ">"),
    ("eq-ne", r"(?<= )==(?= )", "!="),
    ("ne-eq", r"(?<= )!=(?= )", "=="),
    ("and-or", r"(?<= )&&(?= )", "||"),
    ("or-and", r"(?<= )\|\|(?= )", "&&"),
    ("plus-minus", r"(?<= )\+(?= )", "-"),
    ("minus-plus", r"(?<= )-(?= )", "+"),
    ("true-false", r"\btrue\b", "false"),
    ("false-true", r"\bfalse\b", "true"),
    ("drop-not", r"(?<=[ (])!(?=[\w(@])", ""),
    ("const-inc", r"(?<![\w.:\"'])(\d+)(?![\w.\"'])", None),
]


def spans(line):
    code = line.split(" #")[0] if not line.lstrip().startswith("#") else ""
    regions = [(0, len(code))]
    strings = [m.span() for m in re.finditer(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'', line)]
    return regions, strings


def candidates(app):
    out = []
    for path in sorted((app / "app").rglob("*.rb")):
        rel = str(path.relative_to(app))
        if rel.startswith("app/models/import/") or "pwa" in path.parts:
            continue
        lines = path.read_text().split("\n")
        for n, line in enumerate(lines, 1):
            s = line.strip()
            if s.startswith("#") or s.startswith("class ") or s.startswith("module "):
                continue
            regions, strings = spans(line)
            for name, pat, rep in OPERATORS:
                for m in re.finditer(pat, line):
                    if not any(a <= m.start() < b for a, b in regions):
                        continue
                    if any(a <= m.start() < b for a, b in strings):
                        continue
                    new = str(int(m.group(1)) + 1) if rep is None else rep
                    after = line[: m.start()] + new + line[m.end():]
                    content = "\n".join(lines[: n - 1] + [after] + lines[n:])
                    out.append({"id": f"{rel}:{n}:{m.start()}:{name}", "file": rel, "line": n, "operator": name,
                                "before": line.strip(), "after": after.strip(),
                                "patch": [{"file": rel, "content": content}]})
    return out


def main(args):
    app, out = Path(args[0]).resolve(), Path(args[1])
    n = int(args[args.index("--n") + 1]) if "--n" in args else 150
    seed = int(args[args.index("--seed") + 1]) if "--seed" in args else 1
    cs = candidates(app)
    sample = random.Random(seed).sample(cs, min(n, len(cs)))
    sample.sort(key=lambda m: m["id"])
    by_op, by_dir = {}, {}
    for m in cs:
        by_op[m["operator"]] = by_op.get(m["operator"], 0) + 1
    for m in sample:
        d = m["file"].split("/")[1]
        by_dir[d] = by_dir.get(d, 0) + 1
    json.dump({"candidates": len(cs), "by_operator": by_op, "seed": seed, "sample_by_dir": by_dir, "mutants": sample},
              open(out, "w"), indent=1)
    print(f"{len(cs)} candidates; sampled {len(sample)}: {by_dir}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
