#!/bin/sh
# usage: run.sh <script.py> [args...]   -> writes out/<script>.txt (stdout+stderr)
# Runs this worktree's src with the borrowed venv and the scratchpad site (FastAPI, Litestar, ty, pyright).
HERE=$(cd "$(dirname "$0")" && pwd)
WT=$(dirname "$HERE")
PY=/Users/taylor/github/syn54x/ferro-orm/.claude/worktrees/agent-a224bd4d7ee60eda0/.venv/bin/python
SITE=/private/tmp/claude-501/-Users-taylor-github-syn54x-ferro-orm--claude-worktrees-chief-of-staff-9806f8/df9e5052-dfed-4bbe-b7f0-26c2f75ac023/scratchpad/spike_one_validator/site
export PYTHONPATH="$WT/src:$HERE:$SITE"
name=$(basename "$1" .py)
shift_out="$HERE/out/$name${OUT_SUFFIX:-}.txt"
script="$1"; shift
"$PY" "$HERE/$script" "$@" > "$shift_out" 2>&1
echo "exit=$?" >> "$shift_out"
tail -n "${TAIL:-80}" "$shift_out"
