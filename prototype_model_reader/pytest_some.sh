#!/bin/sh
# usage: pytest_some.sh <label> <pytest args...>  -> out/pytest_<label>.txt
HERE=$(cd "$(dirname "$0")" && pwd)
WT=$(dirname "$HERE")
PY=/Users/taylor/github/syn54x/ferro-orm/.claude/worktrees/agent-a224bd4d7ee60eda0/.venv/bin/python
label=$1; shift
cd "$WT" || exit 1
unset FERRO_POSTGRES_URL
PYTHONPATH="$WT/src" "$PY" -m pytest -q -p no:cacheprovider --no-cov "$@" > "$HERE/out/pytest_$label.txt" 2>&1
echo "exit=$?" >> "$HERE/out/pytest_$label.txt"
tail -n 8 "$HERE/out/pytest_$label.txt" | cut -c1-250
