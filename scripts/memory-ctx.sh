#!/bin/sh
# Unified lightweight entry point for Open Long-Term Memory:
# one-step startup context, progressive keyword query, read-only stale audit,
# and SessionStart Hook JSON adapter.
#
# Usage:
#   sh scripts/memory-ctx.sh [project-dir] [--sync]
#   sh scripts/memory-ctx.sh query [term...] [--all] [--type T] [--project P] [--person ID]
#                                [--since DATE] [--until DATE] [--limit N] [--expand N]
#                                [--snippets] [--timeline] [--include-sessions] [--sync]
#   sh scripts/memory-ctx.sh stale [--limit N] [--as-of YYYY-MM-DD] [--sync]
#   sh scripts/memory-ctx.sh stats [--json] [--sync]
#   sh scripts/memory-ctx.sh health [--limit N] [--as-of YYYY-MM-DD] [--json] [--sync]
#   sh scripts/memory-ctx.sh --hook [auto|agy|claude]
set -u

CALLER_PWD="$(pwd)"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

if [ "${1:-}" = "query" ] || [ "${1:-}" = "stale" ] || [ "${1:-}" = "stats" ] || [ "${1:-}" = "health" ]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "error: python3 is required to run memory_ctx.py" >&2
    exit 1
  fi
  exec python3 "$SCRIPT_DIR/memory_ctx.py" "$@"
fi

IS_HOOK=0
for arg in "$@"; do
  case "$arg" in
    --hook|--hook=*)
      IS_HOOK=1
      break
      ;;
  esac
done

if [ "$IS_HOOK" -eq 1 ]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "{}"
    exit 0
  fi
  OUT="$(python3 "$SCRIPT_DIR/memory_ctx.py" --caller-pwd "$CALLER_PWD" "$@" 2>/dev/null)" || OUT=""
  case "$OUT" in
    \{*\})
      printf '%s\n' "$OUT"
      ;;
    *)
      echo "{}"
      ;;
  esac
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required to run memory_ctx.py" >&2
  exit 1
fi

exec python3 "$SCRIPT_DIR/memory_ctx.py" --caller-pwd "$CALLER_PWD" "$@"
