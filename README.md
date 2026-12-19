# Open Long-Term Memory

English | [简体中文](README.zh-CN.md)

**Long-term memory for AI agents — readable, portable, and stored as plain Markdown.**

> **LongMemEval-S (500 questions) — 91.0% (455/500) overall accuracy** · **92.92%** task-averaged (**+3.80pp / +19 questions** vs. v1.0 baseline, McNemar *p* = 0.0110) — third-party reproducible eval on `v1.2.1` (`03157e7`) ([breakdown & methodology](#evaluation)).

No database, no vector store, no runtime dependencies. Open Long-Term Memory is a small, auditable framework for durable facts that you can read in any editor, version with Git, and sync across machines. Set it up with one prompt for Codex, Claude Code, or other agents that can read files or run shell commands.

The core rule is simple: **one fact per file**. YAML frontmatter is the source of truth; indexes and maps of content are generated projections.

## Evaluation

On the full LongMemEval-S benchmark (500 questions), a third-party reproducible evaluation of **v1.2.1 (`03157e7`)** scored **91.0% (455/500)** overall accuracy (**92.92%** task-averaged; **83.33%**, 25/30 on the abstention subset). Under the exact same model, prompts, dataset, and judge, this is a **+3.80pp (+19 questions)** gain over the v1.0 baseline (`c6d6e4b`, 87.2%, 436/500; 35 gains / 16 regressions, two-sided exact McNemar *p* = 0.0110).

| Question type / Metric | Questions | v1.2.1 (`03157e7`) | v1.0 (`c6d6e4b`) | Delta |
|---|---:|---:|---:|---:|
| **Overall** | 500 | **455 (91.00%)** | 436 (87.20%) | **+3.80pp** |
| **Task-averaged** | 6 types | **92.92%** | 89.07% | **+3.84pp** |
| single-session-user | 70 | 68 (97.14%) | 68 (97.14%) | 0.00pp |
| single-session-preference | 30 | 30 (100%) | 30 (100%) | 0.00pp |
| single-session-assistant | 56 | **52 (92.86%)** | 43 (76.79%) | **+16.07pp** |
| multi-session | 133 | **110 (82.71%)** | 105 (78.95%) | +3.76pp |
| temporal-reasoning | 133 | **123 (92.48%)** | 117 (87.97%) | +4.51pp |
| knowledge-update | 78 | 72 (92.31%) | 73 (93.59%) | -1.28pp |

18 of the 19 net gains come from the 200 questions where the agent invoked `memory-ctx.sh query` during answering (81.5% → 90.5%, +9.00pp, *p* = 0.00053), with the largest jump on `single-session-assistant` (+16.07pp) driven by the `sessions/` cold archive and retrieval improvements.

The evaluation is third-party and reproducible (pi + open-long-term-memory + DeepSeek V4.1 Flash, judged by GLM-5.4). It is not an official leaderboard or GPT-4o judge score, and the result reflects the full evaluated setup rather than the framework alone. See the [evaluation repository](https://github.com/kulebbb/open-long-term-memory-eval) and the [v1.2.1 full comparison report](https://github.com/kulebbb/open-long-term-memory-eval/blob/main/results/v1.2.1_full/report_v1.2.1_full.html) for methodology, telemetry, and limitations.

## Why this exists

- **Human-readable**: every memory is a normal Markdown file.
- **Progressive disclosure**: agents start from small indexes instead of loading the whole repository into context.
- **Auditable**: Git records who changed which fact and when.
- **Agent-friendly**: one-step CLI (`scripts/memory-ctx.sh`), SessionStart Hook auto-injection, and bundled Skills for recall and write.
- **Multi-host & multi-agent safe**: fast-forward sync, `.gitignore`d candidate `inbox/` isolation for parallel agents, and kernel-locked commits with generated-index rebase self-healing.
- **Stale memory hygiene**: read-only 5-tier `--stale` audit (never auto-forgets), ready for monthly review by a personal agent (such as Grok Bot or OpenClaw).
- **Zero runtime dependencies**: Python 3.9+ standard library and POSIX `sh`.
- **Obsidian-compatible**: file names equal memory IDs, so `[[id]]` links become graph edges.

## How it works

Recall follows three levels:

| Level | Read this | Purpose |
|-------|-----------|---------|
| L0 | `sh scripts/memory-ctx.sh "$PWD"` (or `SessionStart` Hook) -> project MOC + 3-line `moc/radar.md` | One-step startup context (~200–600 tokens) |
| L1 | `sh scripts/memory-ctx.sh query <term>` candidate summaries / frontmatter | Decide whether a radar topic or entity applies |
| L2 | Auto-expanded 1–3 matching files with `supersedes` / `contradicts` / `links` | Load only the evidence needed |

Agents should never dump the entire memory repository into a prompt. When running multiple agents in parallel, workers write unverified findings into `.gitignore`d `inbox/` via `scripts/memory-inbox.sh propose` instead of editing `main` directly.

## Quick start

Requirements:

- Python 3.9 or newer
- Git
- A POSIX-compatible shell for `scripts/memory-sync.sh`

```bash
git clone https://github.com/kulebbb/open-long-term-memory.git
cd open-long-term-memory

# Enable automatic index rebuilds before each commit.
git config core.hooksPath .githooks

# Verify the demo data and generated index.
python3 -m unittest discover -s tests -v
python3 scripts/build_memory_index.py --check
```

The repository ships with a fictional `sample-app` dataset so every index page has useful content. Replace or remove the `example-*` records when starting your own memory store.

## One-prompt agent setup

Copy the entire block below into an agent that can use a terminal and edit files. If you do not include a repository URL, the agent must ask for it before installing or changing anything.

```text
You are installing and enabling Open Long-Term Memory on my computer.

Before making changes, confirm that I supplied a GitHub repository URL. If I did not, stop and ask me for:
- the full GitHub URL of my long-term-memory repository; real personal memory must use a private repository;
- the local installation path (default: ~/open-long-term-memory).

If I do not have a repository yet, guide me to create a new empty private GitHub repository and send you its URL. Use my existing Git or GitHub authentication; do not ask me to paste an access token into chat.

Then complete the setup end to end:

1. Check that git, python3 (3.9 or newer), and a POSIX-compatible sh are available.
2. Never overwrite, delete, reset, or force-push an existing directory or repository. Inspect existing content and ask before modifying it.
3. If my repository already contains SCHEMA.md, INDEX.md, scripts/, and skills/, clone it.
4. If my repository is empty or lacks this framework, bootstrap it from https://github.com/kulebbb/open-long-term-memory.git. Preserve the framework, license, scripts, tests, and Agent Skills. Remove the fictional sample-* and example-* data only after I confirm. Set my GitHub URL as origin, create a focused commit, and push only after I confirm.
5. In the clone, run:
   git config core.hooksPath .githooks
   python3 -m unittest discover -s tests -v
   python3 scripts/build_memory_index.py --check
   sh scripts/memory-sync.sh
6. Install and enable the bundled skills with the repository installer. Choose the mode that matches the platform you are running on:
   sh "<absolute-clone-path>/scripts/install-agent-skills.sh" --agent codex

   Use --agent claude for Claude Code. For another platform, use:
   sh "<absolute-clone-path>/scripts/install-agent-skills.sh" --agent generic --skills-dir <skills-dir> --instructions-file <agent-instructions-file>

   The installer creates symlinks to this clone and maintains an idempotent instruction block. If it refuses because a path already exists, stop and ask me instead of overwriting it.
7. If the host supports SessionStart Hooks (Claude Code, Gemini CLI, or Antigravity), inspect its existing settings/hooks JSON file and ask me before merging the `SessionStart` Hook snippet from docs/agent-integration.md (`sh "<absolute-clone-path>/scripts/memory-ctx.sh" --hook`). Verify it with a stdin test payload without breaking existing config.
8. If the repository is public, warn me that generated indexes can expose personal data, and help me move the real memory store to a private repository before writing any personal fact.
9. Finish by reporting the repository URL, local path, branch and commit, test and sync results, whether the pre-commit hook, SessionStart Hook, and skills are enabled, and ask me for one recall test.

Never print secrets, never force-push, and never invent a repository URL.
```

## Connect an agent

### Automatic install

Keep this repository as a separate clone, then run the installer for your agent platform:

```bash
# Codex
sh scripts/install-agent-skills.sh --agent codex

# Claude Code
sh scripts/install-agent-skills.sh --agent claude

# Other agents
sh scripts/install-agent-skills.sh \
  --agent generic \
  --skills-dir <skills-dir> \
  --instructions-file <agent-instructions-file>

# Inspect first, or remove managed links later
sh scripts/install-agent-skills.sh --agent codex --dry-run
sh scripts/install-agent-skills.sh --agent codex --uninstall
```

The default installation creates symlinks, so updates from `git pull` reach both the Skill files and the global instruction pointer without maintaining a second copy. The installer refuses to overwrite unrelated files, directories, or symlinks.

Run the installer once per machine and agent platform. Subsequent `git pull` operations do not need to run it again because the symlinks and instruction paths continue to point at the updated clone. Re-run it only when the clone path, agent platform, Skill directory names, or installation layout changes. No `post-merge` or `post-checkout` hook invokes the installer automatically.

### SessionStart Hook (optional, recommended)

For Hook-capable agents, auto-inject project memory and the 3-line radar at session startup with `sh "<clone>/scripts/memory-ctx.sh" --hook` (fresh sync on new sessions, auto-detects Claude Code / Gemini CLI vs Antigravity JSON, fails open with `{}`):

- **Claude Code / Gemini CLI** (`~/.claude/settings.json` or `~/.gemini/settings.json`): add a `hooks.SessionStart` command entry running `sh "<clone>/scripts/memory-ctx.sh" --hook`.
- **Antigravity** (`~/.gemini/config/hooks.json` or `.agents/hooks.json`): add a `SessionStart` command entry running `sh "<clone>/scripts/memory-ctx.sh" --hook`.
- **Other agents (Codex CLI, Cursor, etc.)**: no Hook needed; the installed global instruction block falls back to running `sh "<clone>/scripts/memory-ctx.sh" "$PWD"` whenever `[MEMORY ` is not yet in context.

Full copyable JSON snippets and local `stdin` verification commands: [Agent integration](docs/agent-integration.md#2-sessionstart-hook-configuration-recommended).

### Periodic stale-memory check with a Personal Agent (Grok Bot, OpenClaw, etc.)

Coding agents only see the repo you currently have open. To prevent old `open-loops`, paused decisions, and superseded links from sitting `active` forever without auto-forgetting anything, wire a **monthly read-only audit** into an always-on personal assistant bot (such as **Grok Bot** or **OpenClaw**):

1. Schedule a monthly check (e.g. first Monday at 09:00) running `sh "<clone>/scripts/memory-ctx.sh" stale --limit 5 --sync` (plus optional `sh "<clone>/scripts/memory-inbox.sh" list`).
2. Stay silent if there are zero hits; otherwise send one concise message with up to 5 items and a recommended action per item (`Archive` / `Keep & refresh verified` / `Exempt with review_after: never`).
3. Wait for one human confirmation reply before editing any file or committing via `scripts/memory-commit.sh`.

Copyable routine prompt template and local `crontab` fallback: [Agent integration](docs/agent-integration.md#3-periodic-stale-memory-audit-with-a-personal-agent-grok-bot-openclaw-etc).

### Manual fallback

If your platform cannot use the installer, add a pointer to the agent's global instructions using the actual local clone path:

```text
Long-term memory (clone: "<clone>"):
- Startup: if no `[MEMORY ` block was injected by a Hook, run `sh "<clone>/scripts/memory-ctx.sh" "$PWD"`.
- Mid-chat lookup: run `sh "<clone>/scripts/memory-ctx.sh" query "<term>"` when radar items come up.
- Recall skill: <clone>/skills/recall-long-term-memory/SKILL.md.
- Write skill: <clone>/skills/write-long-term-memory/SKILL.md.
```

The manual pointer has the same single-source-of-truth benefit; most users should prefer the installer because it also registers the Skill directories.

More detail: [Agent integration](docs/agent-integration.md).

## Daily commands

```bash
# One-step startup context (project MOC + 3-line memory radar)
sh scripts/memory-ctx.sh "$PWD"

# Progressive BM25 lookup (supports --all, --since/--until, --timeline, --snippets, --include-sessions)
sh scripts/memory-ctx.sh query <term...>

# Read-only PA health probe (Memory Gardener), stale audit & repository/L0 budget stats
sh scripts/memory-ctx.sh health [--limit 5] [--json]
sh scripts/memory-ctx.sh stale --limit 5
sh scripts/memory-ctx.sh stats [--json]

# Single-step or batch atomic write / supersede / archive / verify / sessions/ cold archive / project rename
sh scripts/memory-write.sh upsert --id <id> --type <type> --author <name> --body "..." --commit -m "memory(...): ..."
sh scripts/memory-write.sh batch --commit -m "memory(session): ..." < payload.json
sh scripts/memory-write.sh session --slug <slug> --author <name> --body "..." --commit -m "memory(session): ..."
sh scripts/memory-write.sh rename-project <old-slug> <new-slug> --commit -m "memory(project): rename <old> to <new>"

# Locked atomic commit (rebuilds index & self-heals generated-index rebase conflicts)
sh scripts/memory-commit.sh -m "memory(decision): ..." <memory-files...>

# Multi-agent candidate inbox (propose / list / inspect / promote / drop / prune)
sh scripts/memory-inbox.sh list
sh scripts/memory-inbox.sh inspect <proposal_id>

# Rebuild or validate INDEX.md and moc/*.md (including moc/radar.md)
python3 scripts/build_memory_index.py
python3 scripts/build_memory_index.py --check
python3 scripts/build_memory_index.py --suggest-links <id>

# Check whether this clone is current
sh scripts/memory-sync.sh

# Run all tests and syntax checks
make check
```

The `pre-commit` hook rebuilds generated files whenever memory changes are committed. GitHub Actions repeats the checks so bypassed hooks cannot silently publish a stale index.

## Layout

| Path | Purpose |
|------|---------|
| `profile/` | Stable identity, preferences, and standing rules |
| `people/` | People, roles, and relationships |
| `projects/<slug>/` | Facts about one product, team, or initiative |
| `decisions/` | Dated decisions, ADR-lite |
| `journal/` | Time-bound notes that may later be archived |
| `open-loops/` | Unfinished work with explicit close conditions |
| `moc/` | Generated maps of content (including `moc/radar.md` and `moc/project-<slug>.md`) |
| `skills/` | Agent workflows for recall and write |
| `scripts/` | Indexer, multi-host sync, `memory-ctx`, single-step `memory-write`, multi-agent `memory-inbox`, locked `memory-commit`, and Skill installer |
| `sessions/` | Optional cold archive (`sessions/YYYY-MM/`) for concise assistant outputs, excluded from L0 and searched via `--include-sessions` |
| `inbox/` | Local `.gitignore`d candidate proposal pool for parallel agents (created on demand) |
| `templates/` | Copyable frontmatter templates |
| `tests/` | Standard-library test suite |
| `INDEX.md` | Generated top-level index |

`profile` answers "what remains true until explicitly changed?"

`decision` answers "what was decided at a point in time, and may later be superseded?"

See [SCHEMA.md](SCHEMA.md) for frontmatter fields, relation rules, validation behavior, and generated-page semantics. A Chinese translation is available at [SCHEMA.zh-CN.md](SCHEMA.zh-CN.md).

## Multi-host synchronization

Every machine keeps its own clone. Run `sh scripts/memory-sync.sh` before reading or writing memory. The script only fetches and fast-forwards; it never merges, rebases, or touches uncommitted files.

| Tag | Meaning | Recommended action |
|-----|---------|--------------------|
| `OK` / `SYNCED` | Current | Continue |
| `STALE` | Behind, but local changes prevented a pull | Read with a freshness warning; clean before writing |
| `OFFLINE` | Remote unavailable | Read local data and disclose that it was not checked |
| `AHEAD` | Local commits are not pushed | Push before writing elsewhere |
| `DIVERGED` | Both sides advanced | Stop and ask the user; never force-push |
| `SKIP` | Not on `main`, no remote, or no Git repository | Treat as a local copy and say so |

## Privacy and security

This framework is safe to open source as a **template**. A real memory repository usually should not be public.

- Never store passwords, API keys, access tokens, card numbers, or private keys.
- Treat personal data, customer data, internal URLs, and proprietary decisions as sensitive.
- Keep the real memory repository private unless every contributor has reviewed its contents for publication.
- Generated indexes include memory summaries. Files ignored by `.gitignore` and symbolic links are excluded from indexing to reduce accidental disclosure.
- The bundled demo records are fictional. Do not contribute real personal or organizational memory to the public template.

See [SECURITY.md](SECURITY.md) for reporting and operational guidance.

Deployment, backup, recovery, and project-retirement procedures are documented in [Operations](docs/operations.md).

## Extending the framework

The default model deliberately keeps a small set of types:

- `profile`
- `person`
- `project`
- `decision`
- `journal`
- `open-loop`

If you add a new type, update `SCHEMA.md`, `scripts/build_memory_index.py`, templates, and tests together. Generated indexes are never hand-edited; run the indexer instead.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Contributions must use synthetic examples and must not include secrets or real personal data.

## License

Licensed under the Apache License 2.0. See [LICENSE](LICENSE).
