#!/bin/sh
# Locked atomic commit and generated-index rebase self-healing wrapper.
#
# Usage:
#   sh scripts/memory-commit.sh -m "<message>" [memory-files...]
#   sh scripts/memory-commit.sh --rebase-only [--push]
set -u

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required to run memory_commit.py" >&2
  exit 1
fi

exec python3 "$SCRIPT_DIR/memory_commit.py" "$@"
