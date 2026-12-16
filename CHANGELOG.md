# Changelog

All notable changes to this project are documented here.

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
