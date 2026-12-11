# Operations

## Backups

The Git remote is the primary backup. Keep at least one protected private copy of the repository, and ensure generated indexes are committed alongside source memories.

## Multiple machines and concurrent agents

- **Reads**: run `sh scripts/memory-ctx.sh "$PWD"` (15-minute cache; Hook mode always syncs fresh) or `sh scripts/memory-sync.sh`. Both expose explicit status tags (`OK`, `SYNCED`, `STALE`, `OFFLINE`, `AHEAD`, `DIVERGED`, `SKIP`).
- **Single-session writes**: prefer `sh scripts/memory-commit.sh -m "<message>" <files...>` over bare `git commit`. It acquires a POSIX kernel lock (`.memory-lock/write.lock`), rebuilds `INDEX.md` + `moc/*`, and automatically resolves `DIVERGED` rebases when 100% of conflicts are inside generated index markers.
- **Parallel agents / worktrees**: never write unverified trial findings directly to `main`. Submit them to `.gitignore`d `inbox/` via `sh scripts/memory-inbox.sh propose`, then review and consolidate with `list` -> `inspect` -> `promote --commit` / `drop`.
- **Cleaning stale inbox proposals**: preview expired or orphaned proposals with `sh scripts/memory-inbox.sh prune --days 14 --orphaned`, then pass `--apply` to delete.

## Index recovery

Generated files (`INDEX.md`, `moc/*.md` including `moc/radar.md`) can always be recreated:

```bash
python3 scripts/build_memory_index.py
python3 scripts/build_memory_index.py --check
```

Never hand-merge `INDEX.md` or `moc/*.md`. On divergence, run `sh scripts/memory-commit.sh --rebase-only` (it auto-rebuilds pure generated-index conflicts and aborts cleanly on content conflicts).

## Stale memory hygiene

Schedule periodic read-only audits instead of automatic expiration:

```bash
sh scripts/memory-ctx.sh stale --limit 5 --sync
```

See [Agent integration](agent-integration.md) for wiring a monthly audit into a personal agent (such as Grok Bot or OpenClaw) or a local cron job.

## Rotating a leaked secret

1. Revoke or rotate the secret outside this repository.
2. Remove the value from the working tree (and check local `inbox/` as well).
3. Determine whether it exists in Git history.
4. Rewrite history only with explicit owner approval and a coordinated backup.
5. Force-push only under that approved recovery plan; normal memory workflows must never force-push.

## Retiring a project

Set the project's memory records to `status: archived`. If the project has no active facts, the generator removes its project page and omits it from `moc/radar.md`. If the generated page was manually edited outside the markers, the generator preserves it and reports an error for human review.
