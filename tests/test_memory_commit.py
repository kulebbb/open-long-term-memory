from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("build_memory_index.py", "memory-commit.sh", "memory_commit.py")
CONTENT_DIRS = ("profile", "people", "projects", "decisions", "journal", "open-loops", "moc")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _setup_repo_with_remote(root: Path) -> tuple[Path, Path, Path]:
    bare = root / "origin.git"
    _git(root, "init", "--bare", "-q", "-b", "main", str(bare))

    clone_a = root / "clone_a"
    clone_a.mkdir()
    for dirname in CONTENT_DIRS:
        (clone_a / dirname).mkdir(parents=True, exist_ok=True)
    (clone_a / "scripts").mkdir()
    for name in SCRIPTS:
        shutil.copy2(REPO_ROOT / "scripts" / name, clone_a / "scripts" / name)
    (clone_a / ".gitignore").write_text("inbox/\n.memory-lock/\n", encoding="utf-8")

    (clone_a / "projects" / "demo").mkdir(parents=True, exist_ok=True)
    (clone_a / "projects" / "demo" / "project-demo.md").write_text(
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
    subprocess.run(
        [sys.executable, str(clone_a / "scripts" / "build_memory_index.py")],
        cwd=clone_a,
        check=True,
        capture_output=True,
    )
    _git(clone_a, "init", "-q", "-b", "main")
    _git(clone_a, "config", "user.name", "Agent A")
    _git(clone_a, "config", "user.email", "a@example.com")
    _git(clone_a, "add", ".")
    _git(clone_a, "commit", "-q", "-m", "init")
    _git(clone_a, "remote", "add", "origin", str(bare))
    _git(clone_a, "push", "-q", "-u", "origin", "main")

    clone_b = root / "clone_b"
    _git(root, "clone", "-q", "-b", "main", str(bare), str(clone_b))
    _git(clone_b, "config", "user.name", "Agent B")
    _git(clone_b, "config", "user.email", "b@example.com")
    return bare, clone_a, clone_b


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "POSIX shell, fcntl, and git are required")
class MemoryCommitTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.bare, self.clone_a, self.clone_b = _setup_repo_with_remote(self.root)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def run_commit(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(repo / "scripts" / "memory-commit.sh"), *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_atomic_commit_rebuilds_index_and_rejects_unstaged_memory(self) -> None:
        f1 = self.clone_a / "decisions" / "dec-2026-01-12-one.md"
        f2 = self.clone_a / "decisions" / "dec-2026-01-12-two.md"
        for idx, path in enumerate((f1, f2), start=1):
            path.write_text(
                f"---\n"
                f"id: {path.stem}\n"
                f"type: decision\n"
                f"status: active\n"
                f"created: 2026-01-12\n"
                f"updated: 2026-01-12\n"
                f"author: agent-a\n"
                f"projects: [demo]\n"
                f"---\n\n"
                f"# Decision {idx}\n\nConclusion: Fact {idx}.\n",
                encoding="utf-8",
            )

        # Passing only f1 while f2 is unstaged must fail.
        bad = self.run_commit(self.clone_a, "-m", "partial", "decisions/dec-2026-01-12-one.md")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("unstaged memory file", bad.stderr)

        # Passing both commits cleanly and updates INDEX.md.
        ok = self.run_commit(
            self.clone_a,
            "-m",
            "memory(decision): add two facts",
            "decisions/dec-2026-01-12-one.md",
            "decisions/dec-2026-01-12-two.md",
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("OK main@", ok.stdout)
        index_text = (self.clone_a / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("dec-2026-01-12-one", index_text)
        self.assertIn("dec-2026-01-12-two", index_text)

    def test_self_heals_generated_index_divergence_on_rebase(self) -> None:
        # Clone A adds one decision and pushes.
        fa = self.clone_a / "decisions" / "dec-2026-01-15-from-a.md"
        fa.write_text(
            "---\nid: dec-2026-01-15-from-a\ntype: decision\nstatus: active\n"
            "created: 2026-01-15\nupdated: 2026-01-15\nauthor: agent-a\nprojects: [demo]\n---\n\n"
            "# From A\n\nConclusion: Added on host A.\n",
            encoding="utf-8",
        )
        res_a = self.run_commit(
            self.clone_a, "-m", "add from A", "decisions/dec-2026-01-15-from-a.md", "--push"
        )
        self.assertEqual(res_a.returncode, 0, res_a.stderr)

        # Clone B adds a different decision without pulling first -> INDEX.md and moc/* conflict on rebase.
        fb = self.clone_b / "decisions" / "dec-2026-01-15-from-b.md"
        fb.parent.mkdir(parents=True, exist_ok=True)
        fb.write_text(
            "---\nid: dec-2026-01-15-from-b\ntype: decision\nstatus: active\n"
            "created: 2026-01-15\nupdated: 2026-01-15\nauthor: agent-b\nprojects: [demo]\n---\n\n"
            "# From B\n\nConclusion: Added on host B.\n",
            encoding="utf-8",
        )
        res_b = self.run_commit(
            self.clone_b, "-m", "add from B", "decisions/dec-2026-01-15-from-b.md", "--push"
        )
        self.assertEqual(res_b.returncode, 0, res_b.stderr)

        index_b = (self.clone_b / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("dec-2026-01-15-from-a", index_b)
        self.assertIn("dec-2026-01-15-from-b", index_b)

    def test_aborts_cleanly_on_real_content_conflict(self) -> None:
        # Both clones edit the same project file differently.
        pa = self.clone_a / "projects" / "demo" / "project-demo.md"
        pa.write_text(pa.read_text(encoding="utf-8").replace("Demo project.", "Host A change."), encoding="utf-8")
        self.assertEqual(
            self.run_commit(self.clone_a, "-m", "edit A", "projects/demo/project-demo.md", "--push").returncode,
            0,
        )

        pb = self.clone_b / "projects" / "demo" / "project-demo.md"
        pb.write_text(pb.read_text(encoding="utf-8").replace("Demo project.", "Host B change."), encoding="utf-8")
        res_b = self.run_commit(self.clone_b, "-m", "edit B", "projects/demo/project-demo.md")
        self.assertEqual(res_b.returncode, 5)
        self.assertIn("real memory content conflict", res_b.stderr)
        # Rebase must have been aborted cleanly (no leftover rebase-merge dir).
        self.assertFalse((self.clone_b / ".git" / "rebase-merge").exists())

    def test_lock_timeout_when_held_by_another_process(self) -> None:
        lock_dir = self.clone_a / ".memory-lock"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_file = lock_dir / "write.lock"
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = self.run_commit(self.clone_a, "--rebase-only", "--timeout", "1")
            self.assertEqual(res.returncode, 4)
            self.assertIn("timed out waiting for write lock", res.stderr)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_pre_commit_hook_blocks_unstaged_sessions_files(self) -> None:
        hook_dir = self.clone_a / ".githooks"
        hook_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / ".githooks" / "pre-commit", hook_dir / "pre-commit")
        _git(self.clone_a, "config", "core.hooksPath", ".githooks")

        # Stage a valid decision while leaving an unstaged sessions/ note in the worktree.
        dec = self.clone_a / "decisions" / "dec-2026-01-22-hook.md"
        dec.write_text(
            "---\n"
            "id: dec-2026-01-22-hook\n"
            "type: decision\n"
            "status: active\n"
            "created: 2026-01-22\n"
            "updated: 2026-01-22\n"
            "author: test-agent\n"
            "projects: [demo]\n"
            "---\n\n"
            "# Hook test\n\nConclusion: Verify pre-commit monitors sessions/.\n",
            encoding="utf-8",
        )
        _git(self.clone_a, "add", "decisions/dec-2026-01-22-hook.md")

        # First commit while sessions/ does not exist yet must succeed cleanly.
        ci_before_sessions = subprocess.run(
            ["git", "commit", "-m", "commit before sessions dir exists"],
            cwd=self.clone_a,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ci_before_sessions.returncode, 0, ci_before_sessions.stderr)

        # Stage another valid decision while leaving an unstaged sessions/ note in the worktree.
        dec2 = self.clone_a / "decisions" / "dec-2026-01-23-hook.md"
        dec2.write_text(
            dec.read_text(encoding="utf-8").replace("dec-2026-01-22-hook", "dec-2026-01-23-hook"),
            encoding="utf-8",
        )
        _git(self.clone_a, "add", "decisions/dec-2026-01-23-hook.md")

        sess_dir = self.clone_a / "sessions" / "2026-01"
        sess_dir.mkdir(parents=True, exist_ok=True)
        (sess_dir / "session-2026-01-22-notes.md").write_text("# Unstaged session note\n", encoding="utf-8")

        ci_blocked = subprocess.run(
            ["git", "commit", "-m", "should fail with unstaged session"],
            cwd=self.clone_a,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(ci_blocked.returncode, 0)
        self.assertIn("session-2026-01-22-notes.md", ci_blocked.stderr)

        # Once staged, bare git commit passes the hook cleanly.
        _git(self.clone_a, "add", "sessions/2026-01/session-2026-01-22-notes.md")
        ci_ok = subprocess.run(
            ["git", "commit", "-m", "commit with staged session"],
            cwd=self.clone_a,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ci_ok.returncode, 0, ci_ok.stderr)


if __name__ == "__main__":
    unittest.main()
