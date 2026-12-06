#!/bin/zsh
# one run of the archive · double-click it, or the weekly job opens it in Terminal
cd "${0:A:h}" || exit 1
# the venv lives outside iCloud-synced Documents (B13); the repo's .venv only when it is missing
PY="$HOME/Library/Application Support/calvaire/venv/bin/python"
[[ -e "$PY" ]] || PY="./.venv/bin/python"
"$PY" archive.py "$@"
