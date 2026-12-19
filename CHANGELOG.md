# Changelog

All notable changes to this project are documented here.

## 1.2.1 - 2026-12-19

Includes all changes merged into `main` since `1.0.0` (PR #8–#12 and the v1.2.1 evaluation docs):

- **Retrieval & bounded L0 indexes**: Replaced substring search in `scripts/memory_ctx.py` with zero-dependency BM25 (English stemming and CJK bigrams), structured filters (`--type`, `--project`, `--person`, `--since`, `--until`), `--timeline`, secret-redacted `--snippets`, `stats [--json]`, Top-1 auto-expand (`--expand 0` to opt out), and optional `occurred` / `pin: true` frontmatter fields with pinned-first caps on `moc/radar.md` and `INDEX.md`.
- **Single-step & atomic batch writes**: Added `scripts/memory-write.sh` (`upsert`, `batch`, `archive`, `verify`, `session`, and `rename-project`) with upfront validation, intra-batch linking/superseding, strict rollback on failure, and optional `--reject-similar` duplicate write guards.
- **Optional `sessions/` cold archive**: Added `sessions/YYYY-MM/` cold-archive notes excluded from L0 startup context and searched via `--include-sessions`; `memory-ctx.sh query` also appends a lightweight cold-archive `Tip` when matching cold sessions exist alongside non-empty main hits.
- **v1.2 lifetime architecture**: Added O(1) bounded startup project views, expanded secret blocking and redaction (PEM keys, credentialed URLs, Google/Alibaba/Slack tokens, Bearer JWTs), read-only Memory Gardener health probe (`scripts/memory-ctx.sh health`), disposable `.git/memory-ctx-index.json` incremental cache, and `--agent antigravity` support in `scripts/install-agent-skills.sh`.
- **State-machine & write-ergonomics hardening**: Hardened `scripts/memory_inbox.py` and `.githooks/pre-commit` (no resurrecting archived/superseded records, linear `supersedes` chains, symlink containment, `sessions/` unstaged checks) and reduced `memory-write.sh` validation friction (`type=project` slug inference, metadata-only `--update`, `confirm_required` / `status: "active"` compatibility, and `type: "session"` routing in `batch`).
- **Evaluation & docs**: Updated `README.md` and `README.zh-CN.md` with the third-party reproducible LongMemEval-S v1.2.1 full benchmark result (**91.0%, 455/500**, +3.80pp vs. v1.0, McNemar *p* = 0.0110) and aligned bilingual schema, agent integration docs, skills, templates, and standard-library tests (55 tests).

## 1.0.0 - 2026-12-16

- Relicensed the project from the MIT License to the Apache License 2.0.
- Added one-step startup context, progressive keyword query, 3-line memory radar (`moc/radar.md`), and SessionStart Hook adapter (`scripts/memory-ctx.sh`, `scripts/memory_ctx.py`) with `project` `repos:` auto-matching.
- Added read-only 5-tier stale memory audit (`--stale`, `scripts/memory-ctx.sh stale`), optional `verified` / `review_after` frontmatter fields, and Personal Agent (Grok Bot / OpenClaw) periodic review guidance.
- Added multi-agent candidate memory isolation (`inbox/`, `scripts/memory-inbox.sh`, `scripts/memory_inbox.py`) and POSIX kernel-locked commits with generated-index rebase self-healing (`scripts/memory-commit.sh`, `scripts/memory_commit.py`).
- Fixed inline comment stripping in frontmatter parsing so `#` inside quotes or inline lists is preserved.
- Updated bundled recall/write Agent Skills, installer global instruction block, bilingual docs, Hook setup guide, and standard-library tests.
- Added an idempotent Agent Skill installer for Codex, Claude Code, and generic agents.
- Added symlink-based installation, managed global instruction blocks, dry-run, uninstall, and conflict protection.

## 0.1.0 - 2026-10-30

- Initial public framework extracted from a private production workflow.
- Added Markdown memory schema, generated indexes, project aggregation pages, relation validation, and link suggestions.
- Added recall/write Agent Skills.
- Added fast-forward-only multi-host synchronization.
- Added pre-commit and GitHub Actions validation.
- Added fictional seed data, templates, documentation, and standard-library tests.
