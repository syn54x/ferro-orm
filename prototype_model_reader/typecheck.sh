#!/bin/sh
# usage: typecheck.sh  -> out/typing_<file>_<checker>.txt for both files and both checkers
HERE=$(cd "$(dirname "$0")" && pwd)
WT=$(dirname "$HERE")
VENV=/Users/taylor/github/syn54x/ferro-orm/.claude/worktrees/agent-a224bd4d7ee60eda0/.venv
SITE=/private/tmp/claude-501/-Users-taylor-github-syn54x-ferro-orm--claude-worktrees-chief-of-staff-9806f8/df9e5052-dfed-4bbe-b7f0-26c2f75ac023/scratchpad/spike_one_validator/site
export PYTHONPATH="$SITE"
cd "$HERE/typing" || exit 1
for f in t_slice t_declared; do
  { "$SITE/bin/ty" --version; "$SITE/bin/ty" check --python "$VENV" --extra-search-path "$WT/src" --extra-search-path "$SITE" --output-format concise "$f.py"; echo "exit=$?"; } > "$HERE/out/typing_${f}_ty.txt" 2>&1
  { "$VENV/bin/python" -m pyright --version; "$VENV/bin/python" -m pyright --pythonpath "$VENV/bin/python" "$f.py"; echo "exit=$?"; } > "$HERE/out/typing_${f}_pyright.txt" 2>&1
done
tail -n 40 "$HERE"/out/typing_*.txt
