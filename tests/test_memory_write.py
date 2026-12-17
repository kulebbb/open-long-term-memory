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


if __name__ == "__main__":
    unittest.main()
