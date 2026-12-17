from __future__ import annotations

import os
import re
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
    "memory-inbox.sh",
    "memory_inbox.py",
)
CONTENT_DIRS = ("profile", "people", "projects", "decisions", "journal", "open-loops", "moc")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "POSIX shell, fcntl, and git are required")
class MemoryInboxTestCase(unittest.TestCase):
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
        (self.mem / ".gitignore").write_text("inbox/\n.memory-lock/\n", encoding="utf-8")

        (self.mem / "projects" / "demo").mkdir(parents=True, exist_ok=True)
        (self.mem / "projects" / "demo" / "project-demo.md").write_text(
            "---\n"
            "id: project-demo\n"
            "type: project\n"
            "status: active\n"
            "created: 2026-01-10\n"
            "updated: 2026-01-10\n"
            "author: test-agent\n"
            "projects: [demo]\n"
            "---\n\n"
            "# Demo\n\nConclusion: Demo project.\n",
            encoding="utf-8",
        )
        (self.mem / "decisions" / "dec-2026-01-10-old.md").write_text(
            "---\n"
            "id: dec-2026-01-10-old\n"
            "type: decision\n"
            "status: active\n"
            "created: 2026-01-10\n"
            "updated: 2026-01-10\n"
            "verified: 2026-01-12\n"
            "author: test-agent\n"
            "projects: [demo]\n"
            "tags: [cache]\n"
            "---\n\n"
            "# Old caching decision\n\nConclusion: Use in-memory cache.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py")],
            cwd=self.mem,
            check=True,
            capture_output=True,
        )
        _git(self.mem, "init", "-q", "-b", "main")
        _git(self.mem, "config", "user.name", "Test User")
        _git(self.mem, "config", "user.email", "test@example.com")
        _git(self.mem, "add", ".")
        _git(self.mem, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def run_inbox(self, *args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(self.mem / "scripts" / "memory-inbox.sh"), *args],
            cwd=self.mem,
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )

    def _extract_pid(self, stdout: str) -> str:
        match = re.search(r"PROPOSED\s+(prop-[0-9a-z-]+)", stdout)
        self.assertIsNotNone(match, f"missing proposal_id in: {stdout}")
        assert match is not None
        return match.group(1)

    def test_propose_rejects_secrets_and_generic_authors(self) -> None:
        bad_author = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-20-x",
            "--type", "decision",
            "--author", "AI",
            "--projects", "demo",
            "--body", "# Title\n\nConclusion: test",
        )
        self.assertEqual(bad_author.returncode, 2)
        self.assertIn("--author", bad_author.stderr)

        secret = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-20-secret",
            "--type", "decision",
            "--author", "worker-1",
            "--projects", "demo",
            "--body", "# Leak\n\nConclusion: ghp_1234567890abcdefghijklmno",
        )
        self.assertEqual(secret.returncode, 2)
        self.assertIn("secret-like token", secret.stderr)

    def test_propose_inspect_promote_supersede_and_commit(self) -> None:
        prop = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-20-redis",
            "--type", "decision",
            "--author", "worker-cache",
            "--projects", "demo",
            "--tags", "cache",
            "--verification", "unverified",
            "--body-file", "-",
            stdin_text="# Switch to Redis cache\n\nConclusion: Replace in-memory cache with Redis.\n",
        )
        self.assertEqual(prop.returncode, 0, prop.stderr)
        pid = self._extract_pid(prop.stdout)

        # Unverified proposal cannot be promoted directly.
        blocked = self.run_inbox("promote", pid, "--commit")
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("verification gate failed", blocked.stderr)

        # Inspect finds similar active record `dec-2026-01-10-old`.
        insp = self.run_inbox("inspect", pid)
        self.assertEqual(insp.returncode, 0, insp.stderr)
        self.assertIn("dec-2026-01-10-old", insp.stdout)

        # Promote with verification + --supersede + --commit.
        prom = self.run_inbox(
            "promote",
            pid,
            "--verify", "verified-test",
            "--evidence", "benchmark suite passed",
            "--supersede", "dec-2026-01-10-old",
            "--commit",
            "-m", "memory(decision): switch to redis cache",
        )
        self.assertEqual(prom.returncode, 0, prom.stderr)
        self.assertIn("PROMOTED", prom.stdout)

        # Proposal removed, new file exists, old file marked superseded, index current.
        self.assertFalse((self.mem / "inbox" / f"{pid}.md").exists())
        new_file = self.mem / "decisions" / "dec-2026-01-20-redis.md"
        self.assertTrue(new_file.is_file())
        self.assertIn("Verification (verified-test): benchmark suite passed", new_file.read_text(encoding="utf-8"))
        old_text = (self.mem / "decisions" / "dec-2026-01-10-old.md").read_text(encoding="utf-8")
        self.assertIn("status: superseded", old_text)

        chk = subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py"), "--check"],
            cwd=self.mem,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_profile_requires_user_confirmed_and_update_preserves_created_verified(self) -> None:
        # Profile with verified-test must be rejected; user-confirmed passes.
        prop_p = self.run_inbox(
            "propose",
            "--id", "profile-tone",
            "--type", "profile",
            "--author", "worker-1",
            "--verification", "verified-test",
            "--evidence", "passed lint",
            "--body", "# Tone\n\nConclusion: Prefer direct wording.",
        )
        self.assertEqual(prop_p.returncode, 0, prop_p.stderr)
        pid_p = self._extract_pid(prop_p.stdout)

        blocked = self.run_inbox("promote", pid_p)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("profile requires user-confirmed", blocked.stderr)

        ok_p = self.run_inbox("promote", pid_p, "--verify", "user-confirmed", "--evidence", "user said yes")
        self.assertEqual(ok_p.returncode, 0, ok_p.stderr)

        # Updating an existing entry with --update preserves original created and verified.
        prop_u = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-10-old",
            "--type", "decision",
            "--author", "worker-1",
            "--projects", "demo",
            "--verification", "merged-commit",
            "--evidence", "commit abc1234",
            "--body", "# Old caching decision\n\nConclusion: Refined in-memory cache sizing.",
        )
        pid_u = self._extract_pid(prop_u.stdout)
        upd = self.run_inbox("promote", pid_u, "--update")
        self.assertEqual(upd.returncode, 0, upd.stderr)
        updated_text = (self.mem / "decisions" / "dec-2026-01-10-old.md").read_text(encoding="utf-8")
        self.assertIn("created: 2026-01-10", updated_text)
        self.assertIn("verified: 2026-01-12", updated_text)

    def test_drop_and_prune_dry_run_and_apply(self) -> None:
        p1 = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-21-dropme",
            "--type", "decision",
            "--author", "worker-1",
            "--projects", "demo",
            "--body", "# Drop\n\nConclusion: Duplicate idea.",
        )
        pid1 = self._extract_pid(p1.stdout)
        dropped = self.run_inbox("drop", pid1, "--reason", "duplicate")
        self.assertEqual(dropped.returncode, 0, dropped.stderr)
        self.assertIn("DROPPED", dropped.stdout)

        p2 = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-21-oldprop",
            "--type", "decision",
            "--author", "worker-1",
            "--projects", "demo",
            "--body", "# Old\n\nConclusion: Stale proposal.",
        )
        pid2 = self._extract_pid(p2.stdout)
        # Age the proposal date so prune --days 14 picks it up.
        prop_file = self.mem / "inbox" / f"{pid2}.md"
        prop_file.write_text(
            re.sub(r"created:\s*\d{4}-\d{2}-\d{2}", "created: 2020-01-01", prop_file.read_text(encoding="utf-8")),
            encoding="utf-8",
        )

        dry = self.run_inbox("prune", "--days", "14")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("Dry-run", dry.stdout)
        self.assertTrue(prop_file.exists())

        applied = self.run_inbox("prune", "--days", "14", "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("Pruned", applied.stdout)
        self.assertFalse(prop_file.exists())

    def test_invariants_no_resurrection_linear_supersede_symlink_index_and_metadata(self) -> None:
        # V5: propose with --occurred & --pin, promote without --commit (V4: index must stay current!)
        p_init = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-25-pinned",
            "--type", "decision",
            "--author", "worker-1",
            "--projects", "demo",
            "--occurred", "2026-01-24",
            "--pin",
            "--review-after", "2026-06-01",
            "--verification", "verified-test",
            "--evidence", "unit test green",
            "--body", "# Pinned decision\n\nConclusion: Keep v1.1 metadata intact.",
        )
        self.assertEqual(p_init.returncode, 0, p_init.stderr)
        pid_init = self._extract_pid(p_init.stdout)

        r_nocommit = self.run_inbox("promote", pid_init)
        self.assertEqual(r_nocommit.returncode, 0, r_nocommit.stderr)
        chk = subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py"), "--check"],
            cwd=self.mem,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, f"V4 failed: index stale after promote without --commit: {chk.stderr}")

        # V5: updating via promote --update must preserve occurred, pin, and review_after.
        p_upd = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-25-pinned",
            "--type", "decision",
            "--author", "worker-2",
            "--projects", "demo",
            "--verification", "merged-commit",
            "--evidence", "commit def5678",
            "--body", "# Pinned decision\n\nConclusion: Updated wording only.",
        )
        pid_upd = self._extract_pid(p_upd.stdout)
        r_upd = self.run_inbox("promote", pid_upd, "--update")
        self.assertEqual(r_upd.returncode, 0, r_upd.stderr)
        pinned_text = (self.mem / "decisions" / "dec-2026-01-25-pinned.md").read_text(encoding="utf-8")
        self.assertIn("occurred: 2026-01-24", pinned_text)
        self.assertIn("pin: true", pinned_text)
        self.assertIn("review_after: 2026-06-01", pinned_text)

        # Supersede dec-2026-01-25-pinned once with dec-2026-02-01-next.
        p_sup1 = self.run_inbox(
            "propose",
            "--id", "dec-2026-02-01-next",
            "--type", "decision",
            "--author", "worker-2",
            "--projects", "demo",
            "--verification", "verified-test",
            "--evidence", "bench ok",
            "--body", "# Next decision\n\nConclusion: Replaces pinned.",
        )
        pid_sup1 = self._extract_pid(p_sup1.stdout)
        self.assertEqual(
            self.run_inbox("promote", pid_sup1, "--supersede", "dec-2026-01-25-pinned").returncode,
            0,
        )

        # V2: double-superseding an already superseded record MUST fail.
        p_sup2 = self.run_inbox(
            "propose",
            "--id", "dec-2026-02-02-fork",
            "--type", "decision",
            "--author", "worker-3",
            "--projects", "demo",
            "--verification", "verified-test",
            "--evidence", "bench ok",
            "--body", "# Forked decision\n\nConclusion: Must not supersede twice.",
        )
        pid_sup2 = self._extract_pid(p_sup2.stdout)
        r_fork = self.run_inbox("promote", pid_sup2, "--supersede", "dec-2026-01-25-pinned")
        self.assertEqual(r_fork.returncode, 2)
        self.assertIn("already `superseded`", r_fork.stderr)
        self.assertFalse((self.mem / "decisions" / "dec-2026-02-02-fork.md").exists())

        # V1: resurrecting a superseded record via promote --update MUST fail.
        p_zombie = self.run_inbox(
            "propose",
            "--id", "dec-2026-01-25-pinned",
            "--type", "decision",
            "--author", "worker-3",
            "--projects", "demo",
            "--verification", "verified-test",
            "--evidence", "zombie attempt",
            "--body", "# Zombie\n\nConclusion: Must stay superseded.",
        )
        pid_zombie = self._extract_pid(p_zombie.stdout)
        r_zombie = self.run_inbox("promote", pid_zombie, "--update")
        self.assertEqual(r_zombie.returncode, 2)
        self.assertIn("superseded", r_zombie.stderr)
        self.assertIn(
            "status: superseded",
            (self.mem / "decisions" / "dec-2026-01-25-pinned.md").read_text(encoding="utf-8"),
        )

        # V3: internal symlinked content subdir (projects/sym-proj -> docs) MUST be rejected.
        docs_dir = self.mem / "docs"
        docs_dir.mkdir()
        (self.mem / "projects" / "sym-proj").symlink_to(docs_dir)
        p_sym = self.run_inbox(
            "propose",
            "--id", "project-sym-proj",
            "--type", "project",
            "--projects", "sym-proj",
            "--author", "worker-3",
            "--verification", "verified-test",
            "--evidence", "symlink check",
            "--body", "# Symlink escape\n\nConclusion: Must never land in docs.",
        )
        pid_sym = self._extract_pid(p_sym.stdout)
        r_sym = self.run_inbox("promote", pid_sym)
        self.assertEqual(r_sym.returncode, 2)
        self.assertIn("symbolic link", r_sym.stderr)
        self.assertFalse((docs_dir / "project-sym-proj.md").exists())


if __name__ == "__main__":
    unittest.main()
