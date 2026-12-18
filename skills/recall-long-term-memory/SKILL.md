---
name: recall-long-term-memory
description: >-
  Use when a task touches a project, person, past decision, open loop, or topic
  in the Markdown long-term memory repo, or when tracing historical/conflicting
  records. Prefer scripts/memory-ctx.sh for one-step startup context and keyword
  queries; never dump the whole repository into context.
---

# Recall long-term memory

This repository stores durable facts as Markdown files, one fact per file. Never bulk-load the entire tree "just in case".

## Fast path (`scripts/memory-ctx.sh`)

For routine startup and mid-conversation lookups, run the lightweight CLI directly instead of manually walking `INDEX.md`:

```bash
# 1. One-step startup context (skip if a SessionStart Hook already injected [MEMORY ... · Hook auto-inject])
sh "<clone>/scripts/memory-ctx.sh" "$PWD"

# 2. Mid-chat BM25 lookup (pass 2-4 concise keywords + 1 synonym rather than a full sentence)
sh "<clone>/scripts/memory-ctx.sh" query <term-or-exact-id...>

# 3. Multi-session aggregation & date-window / chronological timeline queries
sh "<clone>/scripts/memory-ctx.sh" query <term...> --since YYYY-MM-DD --until YYYY-MM-DD --timeline --limit 20
sh "<clone>/scripts/memory-ctx.sh" query <term...> --type journal,decision --snippets --limit 20

# 4. Include superseded / archived history, or cold-archive past assistant outputs (`sessions/`)
sh "<clone>/scripts/memory-ctx.sh" query <term...> --all
sh "<clone>/scripts/memory-ctx.sh" query <term...> --include-sessions

# 5. Read-only health probe (PA Memory Gardener), stale audit, and repository/L0 budget stats
sh "<clone>/scripts/memory-ctx.sh" health [--limit 5] [--json]
sh "<clone>/scripts/memory-ctx.sh" stale [--limit 5]
sh "<clone>/scripts/memory-ctx.sh" stats [--json]
```

`memory-ctx.sh` throttles `memory-sync.sh` (15-minute clean cache, 60-second offline cache; Hook mode always syncs fresh; pass `--sync` to force), matches `$PWD` or `git remote` against `project` `repos` / `<slug>`, prints a bounded startup view of `moc/project-<slug>.md` (all active open loops + recent active decisions/journal) plus the bounded 3-line `moc/radar.md`, and ranks `query` hits with standard-library BM25 backed by a disposable `.git/memory-ctx-index.json` cache (auto-expanding 1–3 hits, or Top-1 + L1 summaries on broader hits). For colloquial or CJK questions, split the question into 2–4 core nouns/aliases instead of passing an entire sentence so BM25 stays sharp without any embedding model. Candidate proposals in `inbox/` and cold-archive session notes in `sessions/` are excluded from routine startup/L0 recall (pass `--include-sessions` when recalling a past assistant-generated list, link, or comparison).

## When to run deep manual recall

Use the manual L0 -> L1 -> L2 workflow below when:

- Two sources conflict and you need full dated evidence chains across multiple files.
- `query` returned more than 3 L1 candidates and you need targeted `rg` filtering across `decisions/`, `open-loops/`, or `journal/`.
- You are auditing `moc/unfiled.md` or historical `superseded` chains.

## Sync status tags

`memory-ctx.sh` and `sh scripts/memory-sync.sh` print one status tag:

| Tag | Meaning | Action |
|-----|---------|--------|
| `OK main@<sha>` | Clone is current | Continue |
| `SYNCED main@<sha>` | Fast-forwarded N commit(s) | Continue |
| `STALE main@<sha>` | Behind, but local changes prevented a pull | Continue, and disclose that the clone may be behind |
| `OFFLINE main@<sha>` | Remote unavailable | Continue with local data, and disclose that the remote was not checked |
| `AHEAD main@<sha>` | Local has unpushed commits | Continue using local data, and mention unpushed commits |
| `DIVERGED` | Both sides advanced | Stop and ask the user; do not choose a side or overwrite blindly |
| `SKIP` | Not on `main`, no remote, or not a Git repo | Continue as a local copy and disclose that it is not synced |

## Manual progressive disclosure (L0 -> L1 -> L2)

1. **L0**: Read `INDEX.md` and the smallest relevant `moc/*.md` (`moc/project-<slug>.md` first for known projects; otherwise `moc/standing-rules.md`, `moc/people.md`, `moc/decisions.md`, `moc/open-loops.md`, `moc/radar.md`, or `moc/unfiled.md`).
2. **L1**: For candidate files, read frontmatter plus the title and first paragraph. Prefer `status: active`. Skip `superseded` and `archived` unless history is requested.
3. **L2**: Read the full body only for the 1–3 clearest records. If more may apply, list titles and ask which to expand.

Never bulk-read a whole content directory.

## Reporting results

- State the recalled fact briefly and include its ID or path.
- If sync was not clean, include the revision basis (`main@<sha>`) and freshness warning.
- Mention `author` when source trust matters.
- Follow declared `supersedes`, `contradicts`, and `links` relations and report the chain.
- Distinguish **event date** (`occurred`) from **recorded date** (`created`) when answering temporal ordering or duration questions; use `--timeline` and `--since`/`--until` instead of guessing from `updated`.
- When facts evolve over time (e.g. a revised figure or an incremental addition/removal), prefer the latest dated record and compute the updated total from dated deltas rather than repeating an older snapshot verbatim.
- If active records genuinely conflict at the same point in time without a declared relation, prefer the newer `updated` or `created` value and disclose the conflict.
- When asked about a specific past assistant recommendation, URL, or list that is absent from main memory — or when `memory-ctx.sh query` prints a `Tip: ... matching cold-archive session note(s)` line — retry with `--include-sessions` before concluding nothing was recorded.
- Never reproduce a secret if one appears. Warn the user and avoid repeating the value.
- If nothing solid matches a factual lookup, say that no durable memory was found and do not invent a fact. For open-ended advice or recommendation requests, apply any recalled user preferences and constraints directly to give actionable guidance rather than declining solely because no prior tip list was stored.

## Out of scope

Writing, updating, archiving, or consolidating `inbox/` proposals belongs to the `write-long-term-memory` skill.
