# Agent integration

Open Long-Term Memory works with Codex, Claude Code, Gemini CLI, Antigravity, and always-on personal agent bots (such as Grok Bot or OpenClaw) that can read local files and run shell commands.

## 1. Automatic Skill and instruction install

From the memory repository clone:

```bash
# Codex
sh scripts/install-agent-skills.sh --agent codex

# Claude Code
sh scripts/install-agent-skills.sh --agent claude

# Antigravity
sh scripts/install-agent-skills.sh --agent antigravity

# Other platforms (for example Gemini CLI or custom agents)
sh scripts/install-agent-skills.sh \
  --agent generic \
  --skills-dir <skills-dir> \
  --instructions-file <agent-instructions-file>
```

The installer symlinks both Skill directories (`recall-long-term-memory` and `write-long-term-memory`) into the platform's Skills directory and adds one idempotent instruction block directing the agent to:

1. Run `sh "<clone>/scripts/memory-ctx.sh" "$PWD"` at startup if no `[MEMORY ` Hook block was injected.
2. Run `sh "<clone>/scripts/memory-ctx.sh" query "<term>"` whenever a person, project, or topic from the 3-line radar appears in conversation.
3. Follow `write-long-term-memory` when locking a decision or wrapping up a task — preferring `scripts/memory-write.sh batch --commit` / `upsert --commit` (or `scripts/memory-commit.sh` for manual edits), and isolating parallel/unverified agent findings in `inbox/` via `scripts/memory-inbox.sh propose`.

Run the installer once per machine and agent platform. Subsequent `git pull` updates reach the symlinked Skills automatically. Restart the agent session after installation.

## 2. SessionStart Hook configuration (recommended)

Instead of asking the agent to remember to run `memory-ctx.sh` on its first turn, Hook-capable platforms can auto-inject the matched project MOC and 3-line memory radar at session startup (~200–600 tokens, zero `SKILL.md` overhead).

How `sh "<clone>/scripts/memory-ctx.sh" --hook` behaves:

- **Fresh sync on new sessions**: bypasses the 15-minute cache and runs `memory-sync.sh` once (4-second timeout; falls back to local `OFFLINE` read if unreachable).
- **Workspace detection**: reads `cwd`, `workspacePaths`, or `workspace_paths` from `stdin` JSON and matches against `project` `repos:` or `<slug>`.
- **Protocol auto-detection**: automatically returns Claude Code / Gemini CLI JSON (`hookSpecificOutput.additionalContext`) when `hook_event_name` is present, or Antigravity JSON (`injectSteps[].systemMessage`) otherwise. You can also force a protocol with `--hook claude` or `--hook agy`.
- **Fail-open safety**: if Python is missing or anything fails, the shell wrapper outputs `{}` and exits `0` so a memory error never blocks your agent from starting.
- **Quotes matter**: if `<clone>` contains spaces, keep double quotes around `"<clone>/scripts/memory-ctx.sh"`.

> Note: `scripts/install-agent-skills.sh` deliberately does **not** edit your external JSON settings files (`settings.json` / `hooks.json`) so it never breaks other plugins. Merge the snippet below manually or let your agent merge it safely.

### Claude Code / Gemini CLI

Merge into `~/.claude/settings.json` (Claude Code), `~/.gemini/settings.json` (Gemini CLI), or a plugin's `hooks/hooks.json`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume",
        "hooks": [
          {
            "type": "command",
            "command": "sh \"<clone>/scripts/memory-ctx.sh\" --hook",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

### Antigravity

Merge into `~/.gemini/config/hooks.json` (global) or `.agents/hooks.json` (per workspace):

```json
{
  "long-term-memory": {
    "enabled": true,
    "SessionStart": [
      {
        "type": "command",
        "command": "sh \"<clone>/scripts/memory-ctx.sh\" --hook",
        "timeout": 10
      }
    ]
  }
}
```

### Platforms without a SessionStart Hook (Codex CLI, Cursor, custom runners)

No Hook file is required. The global instruction block installed in step 1 checks whether `[MEMORY ` already exists in context; when absent, the agent runs `sh "<clone>/scripts/memory-ctx.sh" "$PWD"` on its first shell call and gets the exact same project context and 3-line radar.

### Verifying your Hook locally (no host restart needed)

Simulate the host JSON payload on `stdin` from any terminal:

```bash
# Test Claude Code / Gemini CLI output
printf '{"hook_event_name":"SessionStart","cwd":"/path/to/your-project"}\n' \
  | sh "<clone>/scripts/memory-ctx.sh" --hook

# Test Antigravity output
printf '{"workspacePaths":["/path/to/your-project"]}\n' \
  | sh "<clone>/scripts/memory-ctx.sh" --hook
```

You should see a single JSON line containing `[MEMORY OK ... · Hook auto-inject]`, your matched project block (if registered), and the 3-line radar.

## 3. Periodic stale-memory audit with a Personal Agent (Grok Bot, OpenClaw, etc.)

IDE and coding agents stay focused on whichever repository you currently have open, so old `open-loops`, temporary/paused decisions, and superseded links from other projects silently pile up as `active`.

An always-on personal assistant bot with scheduled routines / cron / heartbeat and local shell access — such as **Grok Bot**, **OpenClaw**, or a custom Telegram/Slack/Feishu assistant — is the ideal place to run periodic memory hygiene.

### Recommended operating rules

1. **Cadence**: run **monthly** (for example, the first Monday of each month at 09:00) or **bi-weekly**. Avoid daily pings.
2. **Cap batch size**: always pass `--limit 5` so each review fits on one phone screen.
3. **Silent when clean**: if `--stale` reports zero hits (and `inbox/` has no pending proposals), skip messaging the user.
4. **Never auto-archive**: the audit command is strictly read-only. The bot proposes an action per item and writes back **only after the user replies**.
5. **Preserve business timestamps**: when the user confirms a memory is still valid, update `verified: YYYY-MM-DD` and **do not bump `updated`**.

### Step A — Schedule trigger

Configure a recurring job in your personal agent tool (for example, in Grok Bot / OpenClaw cron/routines):

- **Schedule**: `0 9 1-7 * 1` (or "First Monday of every month at 09:00 local time"; verify whether your scheduler uses AND or OR for day-of-month + day-of-week — if standard cron OR semantics apply, run weekly on Monday `0 9 * * 1` and gate on `day <= 7` in the prompt or wrapper).
- **Working directory / access**: local clone `<clone>` with Git push access only if you explicitly authorize the bot to push.

### Step B — Copyable Memory Gardener routine prompt for your Personal Agent (Sleep-Time Consolidation)

Use `memory-ctx.sh health` as a single read-only probe so your PA (Grok Bot / OpenClaw / scheduled agent) handles stale items, near-duplicate active records, `pin` overflow, bloated projects (>=40 active facts), pending `inbox/` proposals, and year-old `sessions/` compaction — without adding any external model to the repository:

```text
Run my periodic long-term memory gardener check in "<clone>":

1. Execute:
   sh "<clone>/scripts/memory-ctx.sh" health --limit 5 --sync
2. If health prints "HEALTHY — 0 action items", stop silently and do not message me.
3. Otherwise, inspect the flagged records (at most 5 per category) and send ONE concise message grouping actionable proposals:
   - [Archive] completed open-loops or obsolete decisions -> status: archived
   - [Keep & Verify] still true -> refresh verified: YYYY-MM-DD (do NOT change updated)
   - [Consolidate / Dedupe] near-duplicate active pairs or bloated project journals -> distill into 1 clean record and supersede/archive the redundant ones
   - [Unpin / Compact] fix pinned radar overflow or promote/compact >1-year cold-archive notes
   - [Inbox] 1-line summary of pending inbox/ proposals (if any)
4. Ask me to confirm in one reply (e.g. "apply all", or "1 keep, 2 archive, 3 merge").
5. NEVER modify, archive, or commit any memory file until I explicitly confirm.
6. After I confirm, apply all approved edits in ONE atomic call:
   sh "<clone>/scripts/memory-write.sh" batch --commit -m "memory(hygiene): periodic gardener consolidation" <<'EOF'
   { ... }
   EOF
```

### Step C — Fallback without a personal agent scheduler (`crontab` / `launchd`)

If you do not run an always-on bot, run a read-only local job that writes a report or sends a desktop notification only when hits exist:

```bash
# Example: every Monday at 09:00 on days 1-7 (first Monday of the month)
0 9 * * 1 [ "$(date +\%d)" -le 7 ] && sh "<clone>/scripts/memory-ctx.sh" stale --limit 5 --sync > /tmp/memory-stale-report.txt
```

Then ask your coding agent in your next session: *"Review `/tmp/memory-stale-report.txt` and propose actions for each item."*

## 4. Multi-agent parallel isolation (`inbox/` + locked commits)

When running multiple agents in parallel (subagents, Git worktrees, or concurrent IDE windows):

- **Parallel workers** read `main` via `memory-ctx.sh` and submit unverified findings to `inbox/` via `sh scripts/memory-inbox.sh propose ...`. They never edit `main` directly.
- **Any merger session** (coordinator, wrap-up window, or periodic sweep) runs:

  ```bash
  sh scripts/memory-inbox.sh list
  sh scripts/memory-inbox.sh inspect <proposal_id>
  sh scripts/memory-inbox.sh promote <proposal_id> --commit -m "memory(decision): ..."
  ```

- **Single-session direct writes** commit via `sh scripts/memory-commit.sh -m "<message>" <files...>` so same-host writes serialize cleanly under `.memory-lock/write.lock` and generated-index rebase conflicts self-heal automatically.

## 5. Minimal manual fallback (no installer)

If your platform cannot run `install-agent-skills.sh`, add this block to its global instructions (replacing `<clone>` with the actual absolute path):

```text
Long-term memory (clone: "<clone>"):
- Startup: if no `[MEMORY ` block was injected by a Hook, run `sh "<clone>/scripts/memory-ctx.sh" "$PWD"`.
- Mid-chat lookup: run `sh "<clone>/scripts/memory-ctx.sh" query "<term>"` when radar entities or topics come up.
- Recall skill (deep tracing): "<clone>/skills/recall-long-term-memory/SKILL.md".
- Write skill (decisions / wrap-up / multi-agent inbox): "<clone>/skills/write-long-term-memory/SKILL.md".
- Never load the whole memory repository into context.
```
