#!/bin/sh
# usage: suite.sh <label>  -> out/suite_<label>.txt ; whole pytest suite on SQLite (Postgres tests skip: no FERRO_POSTGRES_URL)
HERE=$(cd "$(dirname "$0")" && pwd)
WT=$(dirname "$HERE")
PY=/Users/taylor/github/syn54x/ferro-orm/.claude/worktrees/agent-a224bd4d7ee60eda0/.venv/bin/python
cd "$WT" || exit 1
unset FERRO_POSTGRES_URL
PYTHONPATH="$WT/src" "$PY" -m pytest -q -n 8 -p no:cacheprovider --no-cov tests > "$HERE/out/suite_$1.txt" 2>&1
echo "exit=$?" >> "$HERE/out/suite_$1.txt"
tail -n 25 "$HERE/out/suite_$1.txt"
