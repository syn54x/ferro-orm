#!/bin/sh
# usage: typecheck_src.sh -> out/typing_src_ty.txt : ty over src/ferro, to see what the split costs the package's own typing
HERE=$(cd "$(dirname "$0")" && pwd)
WT=$(dirname "$HERE")
VENV=/Users/taylor/github/syn54x/ferro-orm/.claude/worktrees/agent-a224bd4d7ee60eda0/.venv
SITE=/private/tmp/claude-501/-Users-taylor-github-syn54x-ferro-orm--claude-worktrees-chief-of-staff-9806f8/df9e5052-dfed-4bbe-b7f0-26c2f75ac023/scratchpad/spike_one_validator/site
cd "$WT" || exit 1
{ "$SITE/bin/ty" --version; "$SITE/bin/ty" check --python "$VENV" --output-format concise src/ferro; echo "exit=$?"; } > "$HERE/out/typing_src_ty.txt" 2>&1
tail -n 30 "$HERE/out/typing_src_ty.txt"
