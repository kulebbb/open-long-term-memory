# Memory schema

One fact per Markdown file. YAML frontmatter is the source of truth. `INDEX.md` and `moc/*.md` are generated projections and must not be edited between their markers.

## Directories and types

| Directory | Required `type` | Purpose |
|-----------|-----------------|---------|
| `profile/` | `profile` | Stable identity, preferences, and standing rules |
| `people/` | `person` | People, roles, and relationships |
| `projects/<slug>/` | `project` | Facts about one project; `<slug>` is the project anchor |
| `decisions/` | `decision` | Dated decisions that may later be superseded |
| `journal/` | `journal` | Time-bound notes that may be archived |
| `open-loops/` | `open-loop` | Unfinished items with explicit close conditions |

The `type` must match the containing directory. A mismatch is a hard error.

### `profile` or `decision`?

Ask one question: **could a later fact supersede this?**

- No: use `profile` for long-lived identity, preferences, and standing rules.
- Yes: use `decision` so the change has a date and a history.

Do not record the same rule in both places.

## Frontmatter

```yaml
---
id: dec-2026-01-15-example-stack
type: decision
status: active
created: 2026-01-15
updated: 2026-01-15
occurred: 2026-01-14            # optional: actual event date (YYYY-MM-DD or YYYY-MM) when different from created
verified: 2026-02-01            # optional: last human review confirming still valid (do not bump updated)
review_after: 2026-04-01        # optional: scheduled review date (YYYY-MM-DD) or `never`
pin: true                       # optional: prioritize in bounded L0 moc/radar.md
author: user
tags: [example, architecture]
projects: [sample-app]
people: [person-example-maintainer]
repos: [example-org/sample-app] # optional, `project` type only: Git owner/repo or path suffix for memory-ctx
links: [journal-2026-01-16-example-kickoff]
contradicts: []
supersedes: null
source: chat
recall_hint: "How should the sample app be built?"
confirm_required: true
---
```

Required fields:

- `id`
- `type`
- `status`
- `created`
- `author`

Recommended fields:

- `updated`
- `tags`
- `projects`
- `people`
- `links`
- `contradicts`
- `supersedes`
- `source`
- `recall_hint`
- `confirm_required`

### Field reference

| Field | Meaning |
|-------|---------|
| `id` | Globally unique lowercase identifier using letters, digits, and hyphens |
| `type` | One of `profile`, `person`, `project`, `decision`, `journal`, `open-loop` |
| `status` | `active`, `superseded`, or `archived` |
| `created` | Creation date in `YYYY-MM-DD` format |
| `updated` | Last meaningful update date in `YYYY-MM-DD` format |
| `occurred` | Optional actual event date (`YYYY-MM-DD` or `YYYY-MM`) when different from `created` |
| `verified` | Optional date (`YYYY-MM-DD`) when a human last confirmed the entry is still valid (does not overwrite business `updated`) |
| `review_after` | Optional review date (`YYYY-MM-DD`) for `--stale`, or `never` for permanent exemption |
| `pin` | Optional boolean (`true` / `false`) to keep high-frequency records pinned in bounded L0 `moc/radar.md` |
| `author` | `user`, or the short name of the agent that recorded the fact |
| `tags` | Free-form retrieval tags |
| `projects` | Project directory slugs under `projects/` |
| `people` | IDs of existing `person` records |
| `repos` | Optional (`project` only): Git `owner/repo`, remote URL, repo name, or local path suffix used by `memory-ctx.sh` for automatic project matching |
| `links` | Related memory IDs; direction-free |
| `contradicts` | IDs of conflicting facts that have not been resolved |
| `supersedes` | ID of the fact replaced by this one |
| `source` | `chat`, `manual`, or `import` |
| `recall_hint` | A phrase the user might naturally use when recalling this fact |
| `confirm_required` | Whether a write should be confirmed in chat first |

Every fact should answer: **who recorded this?**

- Use `author: user` when the user dictates or writes the fact.
- Otherwise use the agent's short, stable name.
- Never use generic values such as `assistant` or `AI`.
- Never sign on behalf of another person or agent.

### File names

The filename must equal `<id>.md`.

```text
id: dec-2026-01-15-example-stack
path: decisions/dec-2026-01-15-example-stack.md
```

This lets Obsidian resolve `[[id]]` links and lets `rg` find a fact by ID.

Files whose names start with `_` or `.` are ignored by the indexer.

Content directories should contain memory files only. Put other notes in `journal/` or exclude them with an underscore-prefixed filename.

Arrays may use inline syntax:

```yaml
tags: [example, architecture]
```

or a block list:

```yaml
projects:
  - sample-app
```

Do not declare the same field twice.

## Anchors

`projects` and `people` are the primary axes used to retrieve a fact.

| Type | Anchor requirement | If missing |
|------|--------------------|------------|
| `decision` | At least one project or person | Listed in `moc/unfiled.md`; warning |
| `open-loop` | At least one project or person | Listed in `moc/unfiled.md`; warning |
| `journal` | Recommended, not required | Not listed as unfiled |
| `person` / `profile` | Exempt | — |
| `project` | Inferred from `projects/<slug>/` | — |

Missing anchors warn by default. `--strict` upgrades the warning to an error.

Do not invent an unrelated anchor just to silence the warning. A false edge is harder to clean than a missing one.

## Relations

Only three relation fields are supported:

| Field | Semantics | Example |
|-------|-----------|---------|
| `supersedes` | This fact replaces an older fact; mark the old fact `status: superseded` | A new pricing rule replaces an old one |
| `contradicts` | Two facts conflict and neither is resolved; keep both | "Prefers A" versus "Actually prefers B" |
| `links` | Contextually related; no direction | A decision derived from a project lesson |

Relation values are memory IDs, never paths.

A missing target ID is a hard error. A `supersedes` target that is still `active` produces a warning.

For an explicit Obsidian graph edge, add this to the body:

```markdown
Related: [[other-memory-id]]
```

The generator does not rewrite body content.

## Body conventions

- The first non-heading paragraph is the conclusion and becomes the index summary.
- Keep one fact within roughly one screen.
- Start the conclusion with `Conclusion:` if your team wants a visible convention.
- Add a `Do not infer` section when a nearby but incorrect inference would be harmful.
- Never include secrets.

## Generated files

`INDEX.md` and `moc/*.md` are generated. Only content between `<!-- moc:begin -->` and `<!-- moc:end -->` is replaced.

```bash
python3 scripts/build_memory_index.py
python3 scripts/build_memory_index.py --check
```

Generated outputs:

- `INDEX.md`: L0 entry point with counts, recent decisions, and top active projects (<= 20, `pin: true` prioritized)
- `moc/standing-rules.md`: active profiles
- `moc/people.md`: active people, including related projects
- `moc/decisions.md`: active and superseded decisions
- `moc/open-loops.md`: active open loops
- `moc/journal.md`: active and superseded journal records
- `moc/unfiled.md`: active decisions/open loops with no anchors
- `moc/radar.md`: bounded 3-line L0 trigger list (top active people <= 15, projects <= 20, global profile topics <= 15; `pin: true` sorted first, overflow collapsed with `(+N more)`)
- `moc/project-<slug>.md`: one aggregation page per project
- `sessions/YYYY-MM/` (optional cold archive): concise assistant-output notes written via `scripts/memory-write.sh` (`--session-note` or `session`). Excluded from `INDEX.md` and `moc/radar.md`; searched on demand with `memory-ctx.sh query --include-sessions`.

Project aggregation pages collect the project file, decisions, open loops, journal notes, and related people. A page is generated when a project has at least one active fact.

If a project is deleted or fully archived, its generated page is removed only when the content outside the markers is byte-for-byte what the generator wrote. A hand-edited page is preserved and produces an error for human review.

`status: archived` records are omitted from indexes. Search them with `rg` when history is needed.

Files ignored by `.gitignore`, hidden files, and symbolic links are not indexed.

## Link suggestions

```bash
python3 scripts/build_memory_index.py --suggest-links <id>
```

This command is read-only. It scores candidates by:

- shared project anchor: weight 2
- shared tag: weight 1

Candidates must score at least 2. Archived records and project container files are excluded.

Relations are not added automatically. Show candidates to the user and add only confirmed IDs. A wrong edge is worse than no edge.

## Startup context, progressive query, and Hooks

For routine sessions, use the unified read-only CLI instead of loading Skills or full MOCs up front:

```bash
sh scripts/memory-ctx.sh "$PWD"          # One-step startup: throttled sync + matched project MOC + bounded 3-line radar
sh scripts/memory-ctx.sh --hook          # SessionStart Hook adapter (auto-detects Antigravity / Claude Code JSON)
sh scripts/memory-ctx.sh query <term...> # Mid-chat BM25 lookup (supports --since/--until, --type, --snippets, --timeline, --include-sessions)
sh scripts/memory-ctx.sh stale --limit 5 # Read-only stale memory audit
sh scripts/memory-ctx.sh health [--json] # Unified read-only health probe for PA Memory Gardener routines
sh scripts/memory-ctx.sh stats [--json]  # Read-only repository size, L0 budget, and cold-archive stats
sh scripts/memory-write.sh upsert ...    # Single-step atomic write/update/supersede + optional piggyback session archive
sh scripts/memory-write.sh batch ...     # Multi-record atomic JSON batch write + optional session archive in one lock/commit
sh scripts/memory-write.sh rename-project <old> <new> --commit -m "..." # Atomically rename project slug and all refs
```

Project matching checks `project` records' `repos` field first (exact Git `owner/repo` -> multi-segment path suffix -> bare repo name), then falls back to `<slug>` against the Git root and ancestor directories.

## Stale memory audit and verification

Old open loops and temporary decisions can linger as `active` once a team moves on to other projects. The framework never forgets or auto-archives entries by age; instead it provides a read-only audit:

```bash
sh scripts/memory-ctx.sh stale [--limit 5] [--as-of YYYY-MM-DD]
python3 scripts/build_memory_index.py --stale [--limit 5] [--as-of YYYY-MM-DD]
```

Five priority tiers (measured from `max(updated, verified, created)`; `review_after: never` is permanently exempt; future `review_after` dates snooze the entry):

1. **P1 Review due**: `review_after: YYYY-MM-DD` reached and not yet verified on or after that date.
2. **P2 Overdue open-loop**: `open-loop` untouched for >= 21 days.
3. **P3 Linked paused / stale edge**: active `profile` linked to a paused/on-hold `decision`, or `links` / `people` pointing to a `superseded` record.
4. **P4 Temporary decision / aging journal / aging decision**: temporary/paused `decision` >= 30 days, `journal` >= 45 days, standard `decision` >= 60 days.
5. **P5 Quarterly check**: `profile`, `person`, or `project` >= 90 days.

Four writeback actions after human confirmation:

- Completed or obsolete -> set `status: archived`, update `updated`, and append a one-line note.
- Overturned -> write a new record with `supersedes: <old-id>` and mark the old record `status: superseded`.
- Still valid as-is -> set/refresh `verified: YYYY-MM-DD` (**do not bump `updated`**) and clear/advance any expired `review_after`.
- Explicitly exempt from reminders -> set `review_after: never`.

## Multi-agent isolation and locked commits

Parallel agents, subagents, or worktrees must not write unverified findings directly to `main`. Three primitives prevent pollution and write collisions:

1. **Candidate inbox (`inbox/`, ignored by `.gitignore`)**: parallel agents submit proposals with `sh scripts/memory-inbox.sh propose`. Proposals carry a verification tier (`unverified`, `user-confirmed`, `verified-test`, `merged-commit`, `cross-checked`) and concrete `evidence`. `profile` and `person` proposals require `user-confirmed`. Proposals stay invisible to routine recall; `memory-ctx.sh` only prints a one-line pending count at startup.
2. **Stateless locked merger**: any coordinator, wrap-up session, or periodic sweep runs `list` -> `inspect` (scans `main` for ID conflicts and similar `active` entries) -> `promote --commit` (or `--supersede` / `--contradict` / `drop` / `prune`).
3. **Kernel-locked commit and index rebase self-healing (`scripts/memory-commit.sh`)**: serializes same-host writes with `.memory-lock/write.lock` (`fcntl.flock`), rebuilds `INDEX.md` + `moc/*`, and automatically resolves `DIVERGED` rebases when 100% of conflicts are inside generated index blocks without outer hand-written conflicts. Any content conflict aborts cleanly (`git rebase --abort`) for human review.

## Multi-host synchronization

Run this before reading or writing:

```bash
sh scripts/memory-sync.sh
```

It prints one status tag:

| Tag | Meaning |
|-----|---------|
| `OK` / `SYNCED` | Current and usable |
| `STALE` | Behind; uncommitted changes prevented fast-forward |
| `OFFLINE` | Remote could not be checked |
| `AHEAD` | Local has unpushed commits |
| `DIVERGED` | Local and remote both advanced |
| `SKIP` | Not on `main`, no `origin`, or not a Git repository |

The script never force-pushes, merges, rebases, or edits uncommitted files.

For `DIVERGED`, stop and ask the user. A normal write-flow recovery may run `sh scripts/memory-commit.sh --rebase-only` once (auto-healing generated-index-only conflicts and aborting cleanly on content conflicts); never force-push.

## Validation summary

Hard errors:

- Missing required fields
- Invalid or duplicate ID
- Filename not equal to ID
- Directory/type mismatch
- Invalid type, status, or date (including `verified` and `occurred`)
- `pin` is not `true` or `false`
- `review_after` is neither a valid `YYYY-MM-DD` date nor `never`
- Dangling `links`, `contradicts`, or `supersedes` target
- Unknown project slug
- Marker count not exactly one pair
- Unsafe deletion of a generated project page

Warnings:

- Missing project/person anchor
- `people` entry is not a `person` record
- `repos` specified on a non-`project` record
- Invalid `source`
- `supersedes` target is still active
- Missing `updated`
- Markdown file directly under `projects/`
- Ignored or symbolic-link memory files

`--check` exits with code 2 when generated files are stale.
