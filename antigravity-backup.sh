#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRY="$SCRIPT_DIR/antigravity_backup.py"

if command -v python3 >/dev/null 2>&1; then
  exec python3 "$ENTRY" "$@"
elif command -v python >/dev/null 2>&1; then
  exec python "$ENTRY" "$@"
elif command -v uv >/dev/null 2>&1; then
  exec uv run --no-project python "$ENTRY" "$@"
else
  echo "Fehler: Python 3.9+ nicht gefunden." >&2
  exit 1
fi
