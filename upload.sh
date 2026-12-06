#!/bin/zsh
# calvaire · the vault step alone (D-20, D-22)
# The new media goes to the vault as bundles, each one read back and proven,
# then record/ is copied. The last line is the word: `clear` or `hold`.
# The vault is "vault" in config.json, or CALVAIRE_VAULT.
# The loose upload of view/ is over: never send view/ to the vault as loose files again.
cd "${0:A:h}" || exit 1
# the venv lives outside iCloud-synced Documents (B13); the repo's .venv only when it is missing
PY="$HOME/Library/Application Support/calvaire/venv/bin/python"
[[ -e "$PY" ]] || PY="./.venv/bin/python"
exec "$PY" archive.py --vault
