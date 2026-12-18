#!/usr/bin/env bash
# check.sh [TARGET] [APP_DIR]
#
#   TARGET   an adapter in adapters/ (default: rails)
#   APP_DIR  the implementation's checkout (default: .work/rails, a clone of
#            ~/git/once-campfire; never the original)
#
# Exports Roundhouse's IR for Campfire (the Rails source is the declaration
# source for every target), generates the laws, State mapping and route
# list, builds lawcheck, runs the target through its adapter, evaluates.
# Exit 0 only if no law was violated.
#
# Environment: CAMPFIRE (default ~/git/once-campfire), ROUNDHOUSE (default
#   ~/git/roundhouse), LAWGEN_EXAMPLES / LAWGEN_STEPS_PER_EXAMPLE (budget),
#   LAWGEN_SEED, LAWGEN_SWEEP (1), LAWGEN_OUT (results dir).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TARGET="${1:-rails}"
WORK="$HERE/.work"
APP="${2:-$WORK/rails}"
CAMPFIRE="${CAMPFIRE:-$HOME/git/once-campfire}"
ROUNDHOUSE="${ROUNDHOUSE:-$HOME/git/roundhouse}"
OUT="${LAWGEN_OUT:-$WORK/results/$TARGET}"
PY="$WORK/venv/bin/python"
mkdir -p "$WORK"

if [[ ! -x "$PY" ]]; then
  uv venv -q "$WORK/venv"
  VIRTUAL_ENV="$WORK/venv" uv pip install -q hypothesis requests websocket-client
fi
if [[ ! -d "$APP" && "$TARGET" == rails ]]; then
  git clone -q "$CAMPFIRE" "$APP"
fi

EXPORT="$WORK/export-target/release/rh-export"
if [[ ! -x "$EXPORT" ]]; then
  if [[ ! -d "$WORK/rh-src" ]]; then
    mkdir -p "$WORK/rh-src"
    git -C "$ROUNDHOUSE" archive HEAD | tar -x -C "$WORK/rh-src"
  fi
  (cd "$HERE/export" && CARGO_TARGET_DIR="$WORK/export-target" cargo build --release -q)
fi
# declarations come from the pristine Campfire source, whatever the target
"$EXPORT" "$CAMPFIRE" > "$WORK/campfire.ir.json"
python3 "$HERE/gen/lawgen.py" "$WORK/campfire.ir.json" "$WORK/gen"
if ! cmp -s "$WORK/gen/App.lean" "$HERE/lean/Lawgen/App.lean"; then
  cp "$WORK/gen/App.lean" "$HERE/lean/Lawgen/App.lean"
fi
(cd "$HERE/lean" && lake build -q lawcheck 2>&1 | grep -E 'error' -A5 || true)
[[ -x "$HERE/lean/.lake/build/bin/lawcheck" ]] || { echo "check.sh: lawcheck did not build"; exit 2; }

exec "$PY" "$HERE/driver/run.py" --target "$TARGET" --app "$APP" --gen "$WORK/gen" --out "$OUT"
