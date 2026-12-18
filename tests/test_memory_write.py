from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = (
    "build_memory_index.py",
    "memory-sync.sh",
    "memory-ctx.sh",
    "memory_ctx.py",
    "memory-commit.sh",
    "memory_commit.py",
    "memory-write.sh",
    "memory_write.py",
)
CONTENT_DIRS = ("profile", "people", "projects", "decisions", "journal", "open-loops", "moc")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(path: Path) -> None:
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "POSIX shell and git are required")
class MemoryWriteTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.mem = self.root / "mem"
        self.mem.mkdir()
        for dirname in CONTENT_DIRS:
            (self.mem / dirname).mkdir(parents=True, exist_ok=True)
        (self.mem / "scripts").mkdir()
        for name in SCRIPTS:
            shutil.copy2(REPO_ROOT / "scripts" / name, self.mem / "scripts" / name)
        (self.mem / ".gitignore").write_text("inbox/\n.memory-lock/\n__pycache__/\n", encoding="utf-8")

        (self.mem / "projects" / "sample-app").mkdir(parents=True, exist_ok=True)
        (self.mem / "projects" / "sample-app" / "project-sample-app.md").write_text(
            "---\n"
            "id: project-sample-app\n"
            "type: project\n"
            "status: active\n"
            "created: 2026-01-10\n"
            "updated: 2026-01-10\n"
            "author: test-agent\n"
            "projects: [sample-app]\n"
            "tags: [web]\n"
            "---\n\n"
            "# Sample App\n\n"
            "Conclusion: Fictional project for memory-write tests.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py")],
            cwd=self.mem,
            check=True,
            capture_output=True,
        )
        _init_git_repo(self.mem)
        _git(self.mem, "add", ".")
        _git(self.mem, "commit", "-q", "-m", "init fixture memory")

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def run_write(self, *args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(self.mem / "scripts" / "memory-write.sh"), *args],
            cwd=self.mem,
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )

    def run_ctx(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(self.mem / "scripts" / "memory-ctx.sh"), *args],
            cwd=self.mem,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_upsert_supersede_piggyback_session_and_commit(self) -> None:
        # 1. Create initial decision with piggyback cold-archive session note in one call.
        r1 = self.run_write(
            "upsert",
            "--id", "dec-2026-01-15-db-choice",
            "--type", "decision",
            "--author", "codex",
            "--projects", "sample-app",
            "--tags", "database,storage",
            "--created", "2026-01-15",
            "--occurred", "2026-01-14",
            "--title", "Use SQLite for local prototype",
            "--body", "Conclusion: Start with SQLite for zero-config local prototyping.",
            "--session-note", "- Compared SQLite vs DuckDB vs Postgres; benchmark URL https://example.com/db-bench",
            "--session-slug", "db-options",
            "--commit", "-m", "memory(decision): prototype sqlite",
            "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        data1 = json.loads(r1.stdout)
        self.assertEqual(data1["action"], "created")
        self.assertTrue(data1["committed"])
        self.assertIsNotNone(data1["session_archive"])
        self.assertIn("elapsed_ms", data1)

        # Verify session note stays out of INDEX.md and radar, but is searchable with --include-sessions.
        self.assertNotIn("db-bench", (self.mem / "INDEX.md").read_text(encoding="utf-8"))
        self.assertNotIn("db-bench", (self.mem / "moc" / "radar.md").read_text(encoding="utf-8"))
        q_sess = self.run_ctx("query", "db-bench", "--include-sessions")
        self.assertEqual(q_sess.returncode, 0, q_sess.stderr)
        self.assertIn("session-2026-01-15-db-options", q_sess.stdout)

        # 2. Supersede in one atomic call — old decision must flip to status: superseded.
        r2 = self.run_write(
            "upsert",
            "--id", "dec-2026-02-01-db-postgres",
            "--type", "decision",
            "--author", "codex",
            "--projects", "sample-app",
            "--tags", "database,storage",
            "--created", "2026-02-01",
            "--supersedes", "dec-2026-01-15-db-choice",
            "--title", "Migrate production storage to Postgres",
            "--body", "Conclusion: Move sample-app storage from SQLite to Postgres.",
            "--commit", "-m", "memory(decision): supersede sqlite with postgres",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("superseded `dec-2026-01-15-db-choice`", r2.stdout)
        old_text = (self.mem / "decisions" / "dec-2026-01-15-db-choice.md").read_text(encoding="utf-8")
        self.assertIn("status: superseded", old_text)

        # Index check must stay clean.
        chk = subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py"), "--check"],
            cwd=self.mem,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_append_update_archive_and_verify_preserve_timestamps(self) -> None:
        # Create a profile record
        r_create = self.run_write(
            "upsert",
            "--id", "profile-reading-list",
            "--type", "profile",
            "--author", "user",
            "--created", "2026-01-10",
            "--pin",
            "--title", "Reading list habits",
            "--body", "Conclusion: Currently tracking 10 books.",
            "--commit", "-m", "memory(profile): add reading list",
        )
        self.assertEqual(r_create.returncode, 0, r_create.stderr)

        # Append a dated update without erasing earlier body or created date
        r_upd = self.run_write(
            "upsert",
            "--id", "profile-reading-list",
            "--type", "profile",
            "--author", "codex",
            "--updated", "2026-01-25",
            "--append-update", "Added 2 new books (total now 12).",
            "--commit", "-m", "memory(profile): append reading update",
        )
        self.assertEqual(r_upd.returncode, 0, r_upd.stderr)
        prof_text = (self.mem / "profile" / "profile-reading-list.md").read_text(encoding="utf-8")
        self.assertIn("created: 2026-01-10", prof_text)
        self.assertIn("updated: 2026-01-25", prof_text)
        self.assertIn("pin: true", prof_text)
        self.assertIn("- [2026-01-25] Added 2 new books (total now 12).", prof_text)

        # Verify refreshes `verified` WITHOUT modifying `updated`
        r_ver = self.run_write(
            "verify",
            "profile-reading-list",
            "--date", "2026-03-01",
            "--review-after", "never",
            "--commit", "-m", "memory(verify): confirm reading list",
        )
        self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
        ver_text = (self.mem / "profile" / "profile-reading-list.md").read_text(encoding="utf-8")
        self.assertIn("verified: 2026-03-01", ver_text)
        self.assertIn("updated: 2026-01-25", ver_text)
        self.assertIn("review_after: never", ver_text)

        # Archive marks status: archived and appends archive note
        r_arch = self.run_write(
            "archive",
            "profile-reading-list",
            "--date", "2026-03-10",
            "--note", "Retired old reading list",
            "--commit", "-m", "memory(profile): archive reading list",
        )
        self.assertEqual(r_arch.returncode, 0, r_arch.stderr)
        arch_text = (self.mem / "profile" / "profile-reading-list.md").read_text(encoding="utf-8")
        self.assertIn("status: archived", arch_text)
        self.assertIn("Retired old reading list", arch_text)

    def test_rejects_secrets_generic_author_and_rolls_back_bad_links(self) -> None:
        # Generic author rejected
        bad_author = self.run_write(
            "upsert",
            "--id", "journal-2026-01-20-bad",
            "--type", "journal",
            "--author", "assistant",
            "--body", "Conclusion: Should fail.",
        )
        self.assertEqual(bad_author.returncode, 2)
        self.assertIn("generic", bad_author.stderr.lower())

        # Secret rejected
        bad_sec = self.run_write(
            "upsert",
            "--id", "journal-2026-01-20-sec",
            "--type", "journal",
            "--author", "codex",
            "--body", "Conclusion: Key sk-1234567890abcdefghijklmnop must be blocked.",
        )
        self.assertEqual(bad_sec.returncode, 2)
        self.assertFalse((self.mem / "journal" / "journal-2026-01-20-sec.md").exists())

        # Dangling link triggers rollback leaving repo clean
        bad_link = self.run_write(
            "upsert",
            "--id", "journal-2026-01-20-dangling",
            "--type", "journal",
            "--author", "codex",
            "--links", "does-not-exist",
            "--body", "Conclusion: Should roll back cleanly.",
        )
        self.assertEqual(bad_link.returncode, 2)
        self.assertFalse((self.mem / "journal" / "journal-2026-01-20-dangling.md").exists())

    def test_standalone_session_and_append(self) -> None:
        s1 = self.run_write(
            "session",
            "--slug", "tools-comparison",
            "--date", "2026-02-20",
            "--author", "codex",
            "--tags", "research,tools",
            "--body", "- Option A: ToolAlpha (https://example.com/alpha)",
            "--commit", "-m", "memory(session): record tool links",
            "--json",
        )
        self.assertEqual(s1.returncode, 0, s1.stderr)
        sdata = json.loads(s1.stdout)
        self.assertEqual(sdata["path"], "sessions/2026-02/session-2026-02-20-tools-comparison.md")

        s2 = self.run_write(
            "session",
            "--slug", "tools-comparison",
            "--date", "2026-02-20",
            "--author", "codex",
            "--append",
            "--body", "- Option B: ToolBeta (https://example.com/beta)",
            "--commit", "-m", "memory(session): append tool beta",
        )
        self.assertEqual(s2.returncode, 0, s2.stderr)
        text = (self.mem / "sessions" / "2026-02" / "session-2026-02-20-tools-comparison.md").read_text(encoding="utf-8")
        self.assertIn("ToolAlpha", text)
        self.assertIn("ToolBeta", text)

    def test_push_failure_preserves_committed_file_and_symlink_or_archived_updates_fail(self) -> None:
        # 1. Local commit succeeds, --push fails (no origin remote): file MUST remain intact in worktree.
        res_push = self.run_write(
            "upsert",
            "--id", "journal-2026-02-21-push-fail",
            "--type", "journal",
            "--author", "codex",
            "--projects", "sample-app",
            "--body", "Conclusion: Committed locally even when remote push fails.",
            "--commit", "--push", "-m", "memory(journal): local commit before push",
        )
        self.assertEqual(res_push.returncode, 5)
        self.assertIn("worktree preserved", res_push.stderr)
        committed_file = self.mem / "journal" / "journal-2026-02-21-push-fail.md"
        self.assertTrue(committed_file.exists())
        status = _git(self.mem, "status", "--porcelain").stdout.strip()
        self.assertEqual(status, "")

        # 2. --append-update merges tags/links and inserts inside `## Updates` before next heading.
        self.run_write(
            "upsert",
            "--id", "profile-section-order",
            "--type", "profile",
            "--author", "user",
            "--tags", "alpha",
            "--body", "# Order test\n\nConclusion: Initial.\n\n## Updates\n\n- [2026-01-01] First.\n\n## Boundaries\n\nKeep me last.\n",
            "--commit", "-m", "memory(profile): seed section order",
        )
        r_app = self.run_write(
            "upsert",
            "--id", "profile-section-order",
            "--type", "profile",
            "--author", "codex",
            "--updated", "2026-02-22",
            "--tags", "beta",
            "--append-update", "Second update.",
            "--commit", "-m", "memory(profile): second update",
        )
        self.assertEqual(r_app.returncode, 0, r_app.stderr)
        body_text = (self.mem / "profile" / "profile-section-order.md").read_text(encoding="utf-8")
        self.assertIn("tags: [alpha, beta]", body_text)
        self.assertLess(body_text.index("Second update."), body_text.index("## Boundaries"))

        # 3. Archived record cannot be silently reactivated via --update or verified.
        self.run_write(
            "archive", "profile-section-order", "--commit", "-m", "memory(profile): archive"
        )
        r_revive = self.run_write(
            "upsert",
            "--id", "profile-section-order",
            "--type", "profile",
            "--author", "codex",
            "--update",
            "--body", "Conclusion: Trying to reactivate.",
        )
        self.assertEqual(r_revive.returncode, 2)
        self.assertIn("archived", r_revive.stderr)

        r_ver_arch = self.run_write("verify", "profile-section-order")
        self.assertEqual(r_ver_arch.returncode, 2)

        # 4. Symlink directory under sessions/ is rejected before writing anything outside repo.
        outside = self.root / "outside"
        outside.mkdir()
        (self.mem / "sessions").symlink_to(outside)
        r_sym = self.run_write(
            "session",
            "--slug", "escape-attempt",
            "--date", "2026-02-22",
            "--author", "codex",
            "--body", "Should never land outside repo.",
        )
        self.assertEqual(r_sym.returncode, 2)
        self.assertIn("symbolic link", r_sym.stderr)
        self.assertEqual(list(outside.iterdir()), [])

    def test_batch_multi_op_intra_links_supersede_archive_verify_and_session(self) -> None:
        # 1. Single atomic batch creating a new project, a decision linked to it,
        #    a profile, an open-loop, and a top-level cold-archive session note.
        rev_before = _git(self.mem, "rev-list", "--count", "HEAD").stdout.strip()
        payload1 = {
            "author": "codex",
            "date": "2026-03-10",
            "writes": [
                {
                    "id": "project-example-beta",
                    "type": "project",
                    "projects": ["example-beta"],
                    "tags": ["launch"],
                    "pin": True,
                    "title": "Example Beta",
                    "body": "Conclusion: Fictional beta workspace for batch tests.",
                },
                {
                    "op": "upsert",
                    "id": "dec-2026-03-10-queue",
                    "type": "decision",
                    "projects": ["example-beta"],
                    "links": ["project-example-beta"],
                    "occurred": "2026-03-09",
                    "tags": ["queue"],
                    "title": "Start with SQLite queue",
                    "body": "Conclusion: Use local SQLite queue during beta.",
                },
                {
                    "op": "upsert",
                    "id": "profile-sample-pref",
                    "type": "profile",
                    "tags": ["tools"],
                    "title": "Sample tool preferences",
                    "body": "Conclusion: Prefer zero-dependency scripts.",
                },
                {
                    "op": "upsert",
                    "id": "loop-2026-03-10-pick-queue",
                    "type": "open-loop",
                    "projects": ["example-beta"],
                    "title": "Finalize queue benchmark",
                    "body": "Conclusion: Compare throughput before GA.",
                },
            ],
            "session": {
                "slug": "beta-queue-notes",
                "title": "Queue Benchmark Links",
                "projects": ["example-beta"],
                "tags": ["queue", "bench"],
                "body": "- Benchmark checklist: https://example.com/queue-bench-42",
            },
        }
        r1 = self.run_write(
            "batch",
            "--commit", "-m", "memory(batch): seed beta project and notes",
            "--json",
            stdin_text=json.dumps(payload1),
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        data1 = json.loads(r1.stdout)
        self.assertEqual(data1["count"], 5)
        self.assertTrue(data1["committed"])
        self.assertEqual(len(data1["items"]), 4)
        self.assertEqual(len(data1["sessions"]), 1)

        # Exactly one commit was created for all 5 writes + index.
        rev_after = _git(self.mem, "rev-list", "--count", "HEAD").stdout.strip()
        self.assertEqual(int(rev_after), int(rev_before) + 1)
        self.assertEqual(_git(self.mem, "status", "--porcelain").stdout.strip(), "")

        # Session archive stays out of L0 but is searchable via --include-sessions.
        self.assertNotIn("queue-bench-42", (self.mem / "INDEX.md").read_text(encoding="utf-8"))
        self.assertNotIn("queue-bench-42", (self.mem / "moc" / "radar.md").read_text(encoding="utf-8"))
        q_sess = self.run_ctx("query", "queue-bench-42", "--include-sessions")
        self.assertEqual(q_sess.returncode, 0, q_sess.stderr)
        self.assertIn("session-2026-03-10-beta-queue-notes", q_sess.stdout)

        # 2. Second batch: supersede decision, append-update profile, archive loop, verify project.
        payload2 = {
            "author": "codex",
            "date": "2026-03-20",
            "commit": True,
            "message": "memory(batch): supersede queue and close loop",
            "writes": [
                {
                    "op": "upsert",
                    "id": "dec-2026-03-20-queue-v2",
                    "type": "decision",
                    "projects": ["example-beta"],
                    "supersedes": "dec-2026-03-10-queue",
                    "title": "Switch queue to Postgres SKIP LOCKED",
                    "body": "Conclusion: Graduate beta queue to Postgres.",
                },
                {
                    "op": "upsert",
                    "id": "profile-sample-pref",
                    "type": "profile",
                    "tags": ["batch"],
                    "append_update": "Prefer batch writes for multi-fact sessions.",
                },
                {
                    "op": "archive",
                    "id": "loop-2026-03-10-pick-queue",
                    "note": "Closed by dec-2026-03-20-queue-v2",
                },
                {
                    "op": "verify",
                    "id": "project-example-beta",
                    "review_after": "never",
                },
            ],
        }
        r2 = self.run_write("batch", stdin_text=json.dumps(payload2))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("BATCH_OK", r2.stdout)
        self.assertIn("superseded `dec-2026-03-10-queue`", r2.stdout)

        old_dec = (self.mem / "decisions" / "dec-2026-03-10-queue.md").read_text(encoding="utf-8")
        self.assertIn("status: superseded", old_dec)
        prof_text = (self.mem / "profile" / "profile-sample-pref.md").read_text(encoding="utf-8")
        self.assertIn("created: 2026-03-10", prof_text)
        self.assertIn("updated: 2026-03-20", prof_text)
        self.assertIn("tags: [tools, batch]", prof_text)
        self.assertIn("- [2026-03-20] Prefer batch writes for multi-fact sessions.", prof_text)
        loop_text = (self.mem / "open-loops" / "loop-2026-03-10-pick-queue.md").read_text(encoding="utf-8")
        self.assertIn("status: archived", loop_text)
        proj_text = (self.mem / "projects" / "example-beta" / "project-example-beta.md").read_text(encoding="utf-8")
        self.assertIn("verified: 2026-03-20", proj_text)
        self.assertIn("updated: 2026-03-10", proj_text)
        self.assertIn("review_after: never", proj_text)

        chk = subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py"), "--check"],
            cwd=self.mem,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_batch_atomic_rollback_secret_guard_and_push_preserve(self) -> None:
        orig_sample = (self.mem / "projects" / "sample-app" / "project-sample-app.md").read_text(encoding="utf-8")

        # 1. Dangling link in 3rd item rolls back earlier new file, new dir, edited file, and session dir.
        bad_batch = {
            "author": "codex",
            "date": "2026-04-01",
            "writes": [
                {
                    "id": "project-rollback-demo",
                    "type": "project",
                    "projects": ["rollback-demo"],
                    "title": "Rollback Demo",
                    "body": "Conclusion: Should be rolled back.",
                },
                {
                    "id": "project-sample-app",
                    "type": "project",
                    "projects": ["sample-app"],
                    "append_update": "Temporary edit that must roll back.",
                },
                {
                    "id": "journal-2026-04-01-bad-link",
                    "type": "journal",
                    "projects": ["rollback-demo"],
                    "links": ["missing-target-id"],
                    "body": "Conclusion: Triggers relation validation failure.",
                },
            ],
            "session": {
                "slug": "rollback-session",
                "body": "- Temporary session note that must roll back.",
            },
        }
        r_bad = self.run_write(
            "batch",
            "--commit", "-m", "memory(batch): should fail",
            stdin_text=json.dumps(bad_batch),
        )
        self.assertEqual(r_bad.returncode, 2)
        self.assertFalse((self.mem / "projects" / "rollback-demo").exists())
        self.assertFalse((self.mem / "sessions" / "2026-04").exists())
        self.assertFalse((self.mem / "sessions").exists())
        self.assertEqual(
            (self.mem / "projects" / "sample-app" / "project-sample-app.md").read_text(encoding="utf-8"),
            orig_sample,
        )
        self.assertEqual(_git(self.mem, "status", "--porcelain").stdout.strip(), "")

        # 2. Secret in any item is blocked before touching disk.
        sec_batch = {
            "author": "codex",
            "date": "2026-04-02",
            "writes": [
                {
                    "id": "journal-2026-04-02-ok",
                    "type": "journal",
                    "projects": ["sample-app"],
                    "body": "Conclusion: Clean first item.",
                },
                {
                    "id": "journal-2026-04-02-sec",
                    "type": "journal",
                    "projects": ["sample-app"],
                    "body": "Conclusion: Token sk-1234567890abcdefghijklmnop leaked.",
                },
            ],
        }
        r_sec = self.run_write("batch", stdin_text=json.dumps(sec_batch))
        self.assertEqual(r_sec.returncode, 2)
        self.assertFalse((self.mem / "journal" / "journal-2026-04-02-ok.md").exists())

        # 2b. Unknown / kebab-case JSON keys are rejected instead of silently dropped.
        typo_batch = {
            "author": "codex",
            "date": "2026-04-02",
            "writes": [
                {
                    "id": "journal-2026-04-02-typo",
                    "type": "journal",
                    "projects": ["sample-app"],
                    "recall-hint": "wrong kebab case key",
                    "body": "Conclusion: Should fail fast on unknown key.",
                }
            ],
        }
        r_typo = self.run_write("batch", stdin_text=json.dumps(typo_batch))
        self.assertEqual(r_typo.returncode, 2)
        self.assertIn("unknown key", r_typo.stderr)
        self.assertFalse((self.mem / "journal" / "journal-2026-04-02-typo.md").exists())

        # 2c. Empty-string optional date placeholder falls back cleanly to default date.
        empty_date_batch = {
            "author": "codex",
            "date": "",
            "writes": [
                {
                    "id": "journal-2026-04-02-default-date",
                    "type": "journal",
                    "projects": ["sample-app"],
                    "body": "Conclusion: Empty date falls back to today.",
                }
            ],
        }
        r_ed = self.run_write(
            "batch",
            "--commit", "-m", "memory(batch): verify default date fallback",
            stdin_text=json.dumps(empty_date_batch),
        )
        self.assertEqual(r_ed.returncode, 0, r_ed.stderr)

        # 3. Local commit succeeds, --push fails (no origin): worktree preserved cleanly.
        push_batch = {
            "author": "codex",
            "date": "2026-04-03",
            "writes": [
                {
                    "id": "journal-2026-04-03-local-ok",
                    "type": "journal",
                    "projects": ["sample-app"],
                    "body": "Conclusion: Local batch commit survives push error.",
                }
            ],
        }
        r_push = self.run_write(
            "batch",
            "--commit", "--push", "-m", "memory(batch): local commit before push",
            stdin_text=json.dumps(push_batch),
        )
        self.assertEqual(r_push.returncode, 5)
        self.assertIn("worktree preserved", r_push.stderr)
        self.assertTrue((self.mem / "journal" / "journal-2026-04-03-local-ok.md").exists())
        self.assertEqual(_git(self.mem, "status", "--porcelain").stdout.strip(), "")

    def test_reject_similar_and_atomic_rename_project(self) -> None:
        # 1. Seed a decision, then test --reject-similar blocks near-duplicate creation cleanly (exit 3).
        r_seed = self.run_write(
            "upsert",
            "--id", "dec-2026-05-01-cache-redis",
            "--type", "decision",
            "--author", "codex",
            "--projects", "sample-app",
            "--tags", "cache,redis",
            "--links", "project-sample-app",
            "--title", "Use Redis for session cache",
            "--body", "Conclusion: Use Redis cluster for distributed session caching.",
            "--session-note", "- Redis sizing notes for sample-app.",
            "--session-slug", "redis-sizing",
            "--commit", "-m", "memory(decision): seed redis cache",
        )
        self.assertEqual(r_seed.returncode, 0, r_seed.stderr)

        r_dup = self.run_write(
            "upsert",
            "--id", "dec-2026-05-02-cache-redis-dup",
            "--type", "decision",
            "--author", "codex",
            "--projects", "sample-app",
            "--tags", "cache,redis",
            "--reject-similar",
            "--title", "Use Redis for session cache",
            "--body", "Conclusion: Use Redis cluster for distributed session caching.",
        )
        self.assertEqual(r_dup.returncode, 3)
        self.assertIn("dec-2026-05-01-cache-redis", r_dup.stderr)
        self.assertFalse((self.mem / "decisions" / "dec-2026-05-02-cache-redis-dup.md").exists())

        # --reject-similar + --no-dup-check is rejected as contradictory.
        r_conflict = self.run_write(
            "upsert",
            "--id", "dec-2026-05-02-conflict",
            "--type", "decision",
            "--author", "codex",
            "--projects", "sample-app",
            "--reject-similar",
            "--no-dup-check",
            "--body", "Conclusion: Contradictory flags.",
        )
        self.assertEqual(r_conflict.returncode, 2)

        # 2. Expanded secret blocking (e.g. credentialed postgres URL) refuses write upfront.
        r_db_sec = self.run_write(
            "upsert",
            "--id", "journal-2026-05-02-db-leak",
            "--type", "journal",
            "--author", "codex",
            "--projects", "sample-app",
            "--body", "Conclusion: Connect via postgres://user:pass123@db.example.com/app",
        )
        self.assertEqual(r_db_sec.returncode, 2)
        self.assertFalse((self.mem / "journal" / "journal-2026-05-02-db-leak.md").exists())

        # 2b. Seed a file with block-list comments & inline comment on supersedes to verify YAML-safe rewrite.
        comment_file = self.mem / "journal" / "journal-2026-05-02-commented-refs.md"
        comment_file.write_text(
            "---\n"
            "id: journal-2026-05-02-commented-refs\n"
            "type: journal\n"
            "status: active\n"
            "created: 2026-05-02\n"
            "updated: 2026-05-02\n"
            "author: codex\n"
            "projects:\n"
            "  # primary project\n"
            "  - sample-app # main slug\n"
            "supersedes: project-sample-app # legacy ref\n"
            "---\n\n# Commented refs\n\nConclusion: Preserve YAML comments during rename.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py")],
            cwd=self.mem,
            check=True,
            capture_output=True,
        )
        # Refuse --commit when unrelated unstaged memory files exist.
        r_dirty = self.run_write(
            "rename-project",
            "sample-app",
            "sample-v2",
            "--commit", "-m", "memory(project): should reject dirty tree",
        )
        self.assertEqual(r_dirty.returncode, 2)
        self.assertTrue((self.mem / "projects" / "sample-app").is_dir())
        _git(self.mem, "add", "-A")
        _git(self.mem, "commit", "-m", "seed commented refs")

        # 3. Atomic rename-project moves directory, rewrites project slug + primary ID + links + sessions, and commits.
        r_ren = self.run_write(
            "rename-project",
            "sample-app",
            "sample-v2",
            "--commit", "-m", "memory(project): rename sample-app to sample-v2",
            "--json",
        )
        self.assertEqual(r_ren.returncode, 0, r_ren.stderr)
        ren_data = json.loads(r_ren.stdout)
        self.assertEqual(ren_data["old_slug"], "sample-app")
        self.assertEqual(ren_data["new_slug"], "sample-v2")
        self.assertTrue(ren_data["committed"])

        self.assertFalse((self.mem / "projects" / "sample-app").exists())
        self.assertTrue((self.mem / "projects" / "sample-v2" / "project-sample-v2.md").is_file())
        self.assertFalse((self.mem / "moc" / "project-sample-app.md").exists())
        self.assertTrue((self.mem / "moc" / "project-sample-v2.md").is_file())

        dec_text = (self.mem / "decisions" / "dec-2026-05-01-cache-redis.md").read_text(encoding="utf-8")
        self.assertIn("projects: [sample-v2]", dec_text)
        self.assertIn("links: [project-sample-v2]", dec_text)
        commented_text = comment_file.read_text(encoding="utf-8")
        self.assertIn("# primary project", commented_text)
        self.assertIn("- sample-v2", commented_text)
        self.assertIn("supersedes: project-sample-v2", commented_text)
        sess_files = list((self.mem / "sessions").rglob("*.md"))
        self.assertTrue(any("projects: [sample-v2]" in p.read_text(encoding="utf-8") for p in sess_files))

        chk = subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py"), "--check"],
            cwd=self.mem,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertEqual(_git(self.mem, "status", "--porcelain").stdout.strip(), "")

    def test_batch_ergonomics_project_slug_metadata_update_and_session_routing(self) -> None:
        # 1. Batch creates project omitting `projects`, sets confirm_required/status, and routes type=session in writes[].
        payload = {
            "author": "codex",
            "date": "2026-04-10",
            "writes": [
                {
                    "id": "project-ergo-demo",
                    "type": "project",
                    "status": "active",
                    "title": "Ergonomics Demo",
                    "body": "Conclusion: Inferred slug from project-ergo-demo.",
                },
                {
                    "id": "person-alice",
                    "type": "person",
                    "status": "active",
                    "confirm_required": False,
                    "title": "Alice",
                    "body": "Conclusion: Collaborator on ergo-demo.",
                },
                {
                    "id": "session-2026-04-10-inline-session",
                    "type": "session",
                    "projects": ["ergo-demo"],
                    "people": ["person-alice"],
                    "tags": ["reference"],
                    "body": "- Concrete deliverable routed from writes[].",
                },
            ],
            "session": {
                "slug": "top-session",
                "projects": ["ergo-demo"],
                "people": ["person-alice"],
                "body": "- Top-level session note with people field.",
            },
        }
        r1 = self.run_write(
            "batch",
            "--commit", "-m", "memory(batch): test v1.2.1 ergonomics",
            "--json",
            stdin_text=json.dumps(payload),
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        data1 = json.loads(r1.stdout)
        self.assertEqual(len(data1["items"]), 2)
        self.assertEqual(len(data1["sessions"]), 2)

        proj_path = self.mem / "projects" / "ergo-demo" / "project-ergo-demo.md"
        self.assertTrue(proj_path.is_file())
        self.assertIn("projects: [ergo-demo]", proj_path.read_text(encoding="utf-8"))
        person_text = (self.mem / "people" / "person-alice.md").read_text(encoding="utf-8")
        self.assertIn("confirm_required: false", person_text)
        s_inline = self.mem / "sessions" / "2026-04" / "session-2026-04-10-inline-session.md"
        self.assertTrue(s_inline.is_file())
        self.assertIn("people: [person-alice]", s_inline.read_text(encoding="utf-8"))

        # 2. Metadata/relation-only update (update: true without body, and omitting type/projects on existing records).
        payload2 = {
            "author": "codex",
            "date": "2026-04-11",
            "writes": [
                {
                    "id": "project-ergo-demo",
                    "type": "project",
                    "update": True,
                    "tags": ["cli"],
                    "links": ["person-alice"],
                },
                {
                    "id": "person-alice",
                    "update": True,
                    "links": ["project-ergo-demo"],
                },
            ],
        }
        r2 = self.run_write(
            "batch",
            "--commit", "-m", "memory(batch): metadata-only link merge",
            stdin_text=json.dumps(payload2),
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        proj_after = proj_path.read_text(encoding="utf-8")
        self.assertIn("Conclusion: Inferred slug from project-ergo-demo.", proj_after)
        self.assertIn("links: [person-alice]", proj_after)
        self.assertIn("tags: [cli]", proj_after)
        alice_after = (self.mem / "people" / "person-alice.md").read_text(encoding="utf-8")
        self.assertIn("Conclusion: Collaborator on ergo-demo.", alice_after)
        self.assertIn("links: [project-ergo-demo]", alice_after)

        # 3. Single-item upsert CLI: project slug inference and metadata-only --update without --body.
        r3 = self.run_write(
            "upsert",
            "--id", "project-cli-infer",
            "--type", "project",
            "--author", "codex",
            "--body", "Conclusion: Created without explicit --projects.",
            "--commit", "-m", "memory(project): cli infer slug",
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertTrue((self.mem / "projects" / "cli-infer" / "project-cli-infer.md").is_file())
        r4 = self.run_write(
            "upsert",
            "--id", "project-cli-infer",
            "--type", "project",
            "--author", "codex",
            "--update",
            "--links", "person-alice",
            "--commit", "-m", "memory(project): metadata-only cli update",
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        cli_proj_text = (self.mem / "projects" / "cli-infer" / "project-cli-infer.md").read_text(encoding="utf-8")
        self.assertIn("Conclusion: Created without explicit --projects.", cli_proj_text)
        self.assertIn("links: [person-alice]", cli_proj_text)

        # 4. Guardrails still reject non-active status in upsert and missing body when creating a new record.
        r_bad_status = self.run_write(
            "batch",
            stdin_text=json.dumps({
                "author": "codex",
                "writes": [{"id": "journal-2026-04-12-bad", "type": "journal", "status": "archived", "body": "x"}],
            }),
        )
        self.assertEqual(r_bad_status.returncode, 2)
        self.assertIn('op="archive"', r_bad_status.stderr)

        r_bad_new = self.run_write(
            "batch",
            stdin_text=json.dumps({
                "author": "codex",
                "writes": [{"id": "journal-2026-04-12-empty", "type": "journal", "update": True, "tags": ["a"]}],
            }),
        )
        self.assertEqual(r_bad_new.returncode, 2)
        self.assertIn("non-empty `body`", r_bad_new.stderr)

        # 5. Updating an existing project under a custom slug preserves its multi-project list and path.
        custom_proj = self.mem / "projects" / "ergo-demo" / "proj-custom-ergo.md"
        custom_proj.write_text(
            "---\nid: proj-custom-ergo\ntype: project\nstatus: active\ncreated: 2026-04-10\n"
            "updated: 2026-04-10\nauthor: codex\nprojects: [ergo-demo, sample-app]\n---\n\n"
            "# Custom Ergo\n\nConclusion: Custom ID under ergo-demo.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py")],
            cwd=self.mem, check=True, capture_output=True,
        )
        _git(self.mem, "add", "-A")
        _git(self.mem, "commit", "-q", "-m", "seed custom project id")

        r_custom_batch = self.run_write(
            "batch",
            "--commit", "-m", "memory(project): update custom id without projects",
            stdin_text=json.dumps({
                "author": "codex",
                "date": "2026-04-12",
                "writes": [
                    {
                        "id": "proj-custom-ergo",
                        "type": "project",
                        "update": True,
                        "body": "Conclusion: Updated body while preserving multi-project list.",
                    },
                    {
                        "id": "session-2026-04-09-dated-from-id",
                        "type": "session",
                        "body": "- Date inferred from session id prefix.",
                    },
                ],
            }),
        )
        self.assertEqual(r_custom_batch.returncode, 0, r_custom_batch.stderr)
        custom_after = custom_proj.read_text(encoding="utf-8")
        self.assertIn("projects: [ergo-demo, sample-app]", custom_after)
        self.assertFalse((self.mem / "projects" / "proj-custom-ergo").exists())
        self.assertTrue((self.mem / "sessions" / "2026-04" / "session-2026-04-09-dated-from-id.md").is_file())

        r_custom_cli = self.run_write(
            "upsert",
            "--id", "proj-custom-ergo",
            "--type", "project",
            "--author", "codex",
            "--update",
            "--tags", "preserved",
            "--commit", "-m", "memory(project): cli update custom id",
        )
        self.assertEqual(r_custom_cli.returncode, 0, r_custom_cli.stderr)
        self.assertIn("projects: [ergo-demo, sample-app]", custom_proj.read_text(encoding="utf-8"))

        # 6. Archived record cannot be reactivated via metadata-only update, and invalid confirm_required is rejected.
        r_arch_upd = self.run_write(
            "batch",
            stdin_text=json.dumps({
                "author": "codex",
                "writes": [
                    {"op": "archive", "id": "project-cli-infer", "note": "done"},
                    {"op": "upsert", "id": "project-cli-infer", "update": True, "tags": ["nope"]},
                ],
            }),
        )
        self.assertEqual(r_arch_upd.returncode, 2)
        self.assertIn("archived", r_arch_upd.stderr)

        r_bad_confirm = self.run_write(
            "batch",
            stdin_text=json.dumps({
                "author": "codex",
                "writes": [{"id": "person-bob", "type": "person", "confirm_required": "false", "body": "Bob."}],
            }),
        )
        self.assertEqual(r_bad_confirm.returncode, 2)
        self.assertIn("boolean", r_bad_confirm.stderr)

        chk2 = subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py"), "--check"],
            cwd=self.mem,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk2.returncode, 0, chk2.stderr)
        self.assertEqual(_git(self.mem, "status", "--porcelain").stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
