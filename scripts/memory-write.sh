#!/bin/sh
# Single-step atomic memory writer and optional cold-archive session logger.
#
# Usage:
#   sh scripts/memory-write.sh upsert --id <id> --type <type> --author <name> ...
#   sh scripts/memory-write.sh batch [--input-file <path|->] [--commit -m "<msg>"]
#   sh scripts/memory-write.sh archive <id> [--note "<reason>"] [--commit -m "<msg>"]
#   sh scripts/memory-write.sh verify <id> [--date YYYY-MM-DD] [--review-after DATE|never|clear] [--commit -m "<msg>"]
#   sh scripts/memory-write.sh session --slug <slug> --author <name> [--date YYYY-MM-DD] --body-file - [--commit -m "<msg>"]
#   sh scripts/memory-write.sh rename-project <old-slug> <new-slug> [--commit -m "<msg>"]
set -u

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required to run memory_write.py" >&2
  exit 1
fi

exec python3 "$SCRIPT_DIR/memory_write.py" "$@"
