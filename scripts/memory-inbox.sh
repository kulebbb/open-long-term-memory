#!/bin/sh
# Multi-agent candidate memory inbox (inbox/) and verified merger entry point.
#
# Usage:
#   sh scripts/memory-inbox.sh propose --id <id> --type <type> --author <name> ...
#   sh scripts/memory-inbox.sh list [--project <slug>] [--ready-only]
#   sh scripts/memory-inbox.sh inspect <proposal_id>
#   sh scripts/memory-inbox.sh promote <proposal_id> [--supersede <old>] [--contradict <other>] [--commit]
#   sh scripts/memory-inbox.sh drop <proposal_id> [--reason "<reason>"]
#   sh scripts/memory-inbox.sh prune [--days 14] [--orphaned] [--apply]
set -u

CALLER_PWD="$(pwd)"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required to run memory_inbox.py" >&2
  exit 1
fi

exec python3 "$SCRIPT_DIR/memory_inbox.py" --caller-pwd "$CALLER_PWD" "$@"
