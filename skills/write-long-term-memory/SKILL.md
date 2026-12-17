---
name: write-long-term-memory
description: >-
  Use when a durable fact should be saved or updated in this Markdown long-term
  memory repository — proactively at decision lock-in and task wrap-up (creating
  or closing open-loops, updating project facts/repos, recording decisions), or
  with confirmation for standing rules and people facts. Also handles multi-agent
  inbox proposals, locked commits, and stale-review writebacks.
---

# Write long-term memory

Persist durable facts as one Markdown file per fact with YAML frontmatter. Detect proactively at key checkpoints, keep user burden low with tiered confirmation, isolate multi-agent trial-and-error in `inbox/`, and commit serially with `scripts/memory-commit.sh`.

## Proactive checkpoints and tiered confirmation

Check whether memory needs an update at **two mandatory checkpoints** — **(A) when the user locks a decision** and **(B) at task delivery / wrap-up** (compare against the project's `open-loops` loaded at startup):

| Fact class | `type` | Confirmation policy | User feedback |
|------------|--------|---------------------|---------------|
| User locked a technical/product decision | `decision` | Direct write (once authorized for routine memory writes) | 1 line at end of reply: `Saved memory: <id>` |
| New unfinished item with close condition, or completed `open-loop` (`status: archived`) | `open-loop` | Direct write / archive | 1 line at end of reply: `Updated open-loop: <id>` |
| Project milestone, new repo, or `repos:` mapping update | `project` | Direct write | 1 line at end of reply: `Updated project memory: <id>` |
| Cross-project standing preference/rule, person role/judgment, or external voice | `profile` / `person` | Show short draft and ask once ("Save to long-term memory?") | Write & commit only after user confirms |

### Boundary between global instructions (`AGENTS.md`), `profile`, and `decision`

1. Universal coding or delivery red-lines that apply to every repository belong in the agent's global instruction file — do not duplicate them in `profile/`.
2. **`profile` vs `decision`**: ask *"could a later dated fact supersede this?"* No -> `profile`. Yes -> `decision` (dated call with `supersedes` history). Never duplicate the same rule in both types.

## Never write

- One-off instructions, temporary paths, or transient debug notes
- Guesses or unverified inferences
- Duplicates of another system of record unless recording a short pointer
- Secrets (passwords, API keys, tokens, card numbers, private keys)

## Write mode: direct commit vs candidate inbox (multi-agent isolation)

- **Single interactive main session** (user is in the loop and verified the fact): prefer the **single-step atomic CLI `scripts/memory-write.sh`** instead of multi-step manual file edits + `ls`/`rg` + `suggest-links` + `memory-commit`:

  ```bash
  # Create or update a memory in one locked call (checks duplicates, validates schema, updates index, commits)
  sh scripts/memory-write.sh upsert \
    --id dec-2026-01-18-example-stack --type decision --author <agent-name> \
    --projects <slug> --occurred 2026-01-18 --tags <t1,t2> \
    --recall-hint "<natural recall phrase>" \
    --body-file - --commit -m "memory(decision): ..." <<'EOF'
  # Decision title

  Conclusion: ...
  EOF

  # Supersede an older fact in one call (automatically marks <old-id> status: superseded)
  sh scripts/memory-write.sh upsert --id <new-id> --type decision --author <agent-name> \
    --projects <slug> --supersedes <old-id> --body "..." --commit -m "memory(decision): supersede <old-id>"

  # Append a dated update to an existing profile/project without erasing earlier timeline facts
  sh scripts/memory-write.sh upsert --id <existing-id> --type profile --author <agent-name> \
    --append-update "Acquired item B (total now N)" --commit -m "memory(profile): update <existing-id>"

  # Batch multiple writes from one session: pass --no-index on intermediate calls, then --commit --all-memory on the last call.
  # Close an open-loop or confirm a stale-audit item without touching `updated`:
  sh scripts/memory-write.sh archive <id> --note "Completed in PR #12" --commit -m "memory(open-loop): archive <id>"
  sh scripts/memory-write.sh verify <id> --date YYYY-MM-DD --commit -m "memory(verify): confirm <id>"
  ```

- **Optional cold-archive layer for high-value assistant outputs (`sessions/`):** keep the 6 main memory types concise and durable. When a session produces concrete assistant deliverables the user may recall later (recommended URLs, tool comparison tables, troubleshooting checklists, key commands), attach a compact 5–15 line note via `--session-note "..."` (piggybacked in the same `upsert` call with zero extra tool turns) or standalone `sh scripts/memory-write.sh session --slug <slug> --author <agent-name> --body-file - --commit -m "..."`. Notes in `sessions/YYYY-MM/` are excluded from L0 (`INDEX.md` and `moc/radar.md`) and searched on demand via `memory-ctx.sh query --include-sessions`.
- **Parallel agents / subagents / worktree workers / unverified mid-task findings**: **never edit `main` directly.** Submit a candidate proposal to `.gitignore`d `inbox/` instead:

  ```bash
  sh scripts/memory-inbox.sh propose \
    --id <target-id> --type <type> --author <agent-name> \
    --projects <slug> --verification <unverified|user-confirmed|verified-test|merged-commit|cross-checked> \
    --evidence "<commit SHA / test output / user confirmation>" \
    --body-file - <<'EOF'
  # <Title>

  Conclusion: ...
  EOF
  ```

- **Consolidating candidates (Merger role — any coordinator, wrap-up session, or periodic sweep):**
  1. Run `sh scripts/memory-inbox.sh list` to see pending proposals (`memory-ctx.sh` also surfaces a 1-line count when `inbox/` is non-empty).
  2. Run `sh scripts/memory-inbox.sh inspect <proposal_id>` to review evidence and scan `main` for ID conflicts or similar `active` records.
  3. Decide one of four outcomes:
     - **New & verified (or refreshing same ID):** `sh scripts/memory-inbox.sh promote <proposal_id> --commit -m "<message>"` (append `--verify <mode> --evidence "<text>"` if verified at merge time; `profile`/`person` requires `--verify user-confirmed`; updating an existing same-ID record requires `--update`, which preserves original `created`/`verified`).
     - **Supersedes an old fact:** `sh scripts/memory-inbox.sh promote <proposal_id> --supersede <old-id> --commit -m "<message>"` (automatically marks `<old-id>` as `superseded`).
     - **Unresolved conflict:** `sh scripts/memory-inbox.sh promote <proposal_id> --contradict <other-id> --commit -m "<message>"` and surface to the user.
     - **Duplicate / abandoned / unverified trial:** `sh scripts/memory-inbox.sh drop <proposal_id> --reason "<why>"` (or `prune --days 14 --orphaned --apply` for stale leftovers).

## Write workflow (direct mode)

1. **Sync first.** Run `sh scripts/memory-sync.sh` in the memory repo root:
   - `OK` / `SYNCED` -> proceed.
   - `STALE` / `OFFLINE` -> clean worktree or restore connectivity if possible; disclose conflict risk if writing offline.
   - `AHEAD` -> push existing local commits first (when authorized).
   - `DIVERGED` -> run `sh scripts/memory-commit.sh --rebase-only` once (auto-heals generated-index-only conflicts; aborts cleanly on content conflicts for human resolution).
   - `SKIP` -> local copy mode; disclose it is not on shared `main`.

2. **Draft or update the file (`SCHEMA.md`) — prefer `scripts/memory-write.sh`.**
   - Filename must equal `<id>.md` (lowercase letters, digits, hyphens; globally unique).
   - Required frontmatter: `id`, `type`, `status` (`active` | `superseded` | `archived`), `created`, `author`; also include `updated`, `recall_hint`, and optional `occurred` / `pin`.
   - **Signature (`author`) is mandatory:** `author: user` if dictated by the user; otherwise your stable agent short name (never generic `AI`, `assistant`, or `bot`).
   - **Time hygiene (critical for temporal reasoning):**
     - **Anchor relative dates to absolute dates:** whenever a conversation mentions *"yesterday"*, *"last weekend"*, *"two weeks ago"*, or *"next Tuesday"*, resolve it against the session date and write the absolute `YYYY-MM-DD` (e.g. `2026-03-11 (last weekend)`).
     - **Separate event time (`occurred`) from recorded time (`created`):** set `occurred: YYYY-MM-DD` (or `YYYY-MM`) whenever a fact happened on a different day than it was recorded.
     - **Never erase dates inside `profile/`:** when adding a dated milestone or updating a quantity/state on an existing `profile` or `project`, use `--append-update` (dated changelog bullet) or link a dated `journal` instead of silently overwriting earlier history.
   - **State evolution vs contradiction:** when a newer fact replaces or updates an older one, use `--supersedes <old-id>` (which marks the old record `status: superseded`) or `--append-update`. Reserve `contradicts` strictly for unresolved same-time conflicts.
   - **L0 radar hygiene (`pin: true`):** `moc/radar.md` caps each line to top active items; set `pin: true` only on high-frequency standing rules, core projects, or key people that must always stay in L0.
   - **Anchors:** `decision` and `open-loop` should set at least one `projects` (`projects/<slug>/`) or `people` (`person` ID); otherwise they land in `moc/unfiled.md`.
   - **Repo mapping (`project` only):** set `repos: [owner/repo, ...]` when the Git remote or directory name differs from `<slug>` or a project spans multiple repos, so `memory-ctx.sh` auto-matches it.
   - **Closing an `open-loop`, superseding a `decision`, or writing back a confirmed stale audit (`sh scripts/memory-ctx.sh stale`):**
     - Completed or abandoned -> `sh scripts/memory-write.sh archive <id> --note "..." --commit -m "..."` (`status: archived`).
     - Overturned by a new decision -> `sh scripts/memory-write.sh upsert ... --supersedes <old-id> --commit -m "..."`.
     - Temporary or paused decision -> optionally set `review_after: YYYY-MM-DD` so `--stale` surfaces it on schedule; if the user explicitly says not to ask again, set `review_after: never`.
     - Stale audit item confirmed still valid as-is -> `sh scripts/memory-write.sh verify <id> --date YYYY-MM-DD --commit -m "..."` (**preserves `updated`**; pass `--review-after clear` or a future date if needed). Never auto-archive without user confirmation.
   - **Never edit `INDEX.md` or `moc/*.md` by hand** (including `moc/radar.md`).

3. **Offer neighbours once (for new entries).**

   ```bash
   python3 scripts/build_memory_index.py --suggest-links <new-id>
   ```

   For direct-write classes (`decision` / `open-loop` / `project`), add only unambiguous links and commit immediately so the worktree stays clean; mention any optional candidates in the 1-line wrap-up note. For confirm-first classes (`profile` / `person`), include the link question in the single draft confirmation. Never bulk-backfill uncertain edges.

4. **Commit and push.**
   - Prefer `sh scripts/memory-commit.sh -m "<message>" <modified/new memory files...>` over bare `git commit`: it acquires `.memory-lock/`, refuses unstaged memory files, rebuilds `INDEX.md` + `moc/*`, and self-heals `DIVERGED` rebases when conflicts are strictly inside generated index files.
   - Push to `origin/main` (`--push`) only when authorized by the repository owner. Never open a pull request for routine memory writes unless required; never force-push.

## Out of scope

Search and recall belong to the `recall-long-term-memory` skill.
