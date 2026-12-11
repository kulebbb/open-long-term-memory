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
SCRIPTS = ("build_memory_index.py", "memory-sync.sh", "memory-ctx.sh", "memory_ctx.py")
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
class MemoryCtxTestCase(unittest.TestCase):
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

        self._write_fixture_memories()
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

    def _write_fixture_memories(self) -> None:
        (self.mem / "projects" / "sample-app").mkdir(parents=True, exist_ok=True)
        (self.mem / "projects" / "sample-app" / "project-sample-app.md").write_text(
            "---\n"
            "id: project-sample-app\n"
            "type: project\n"
            "status: active\n"
            "created: 2026-01-10\n"
            "updated: 2026-01-15\n"
            "author: test-agent\n"
            "projects: [sample-app]\n"
            "repos: [example-org/sample-web, local-group/billing]\n"
            "tags: [web]\n"
            "---\n\n"
            "# Sample App\n\n"
            "Conclusion: Fictional project for testing context matching.\n",
            encoding="utf-8",
        )
        (self.mem / "decisions" / "dec-2026-01-16-auth.md").write_text(
            "---\n"
            "id: dec-2026-01-16-auth\n"
            "type: decision\n"
            "status: active\n"
            "created: 2026-01-16\n"
            "updated: 2026-01-16\n"
            "author: test-agent\n"
            "projects: [sample-app]\n"
            "tags: [auth, oauth]\n"
            "recall_hint: \"login flow oauth\"\n"
            "---\n\n"
            "# Sample App OAuth choice\n\n"
            "Conclusion: Use PKCE OAuth with short-lived access tokens.\n",
            encoding="utf-8",
        )
        (self.mem / "profile" / "profile-global-style.md").write_text(
            "---\n"
            "id: profile-global-style\n"
            "type: profile\n"
            "status: active\n"
            "created: 2026-01-10\n"
            "updated: 2026-01-10\n"
            "author: user\n"
            "tags: [style]\n"
            "---\n\n"
            "# Concise summaries\n\n"
            "Conclusion: Keep status updates short and concrete.\n",
            encoding="utf-8",
        )
        (self.mem / "open-loops" / "open-example-wait.md").write_text(
            "---\n"
            "id: open-example-wait\n"
            "type: open-loop\n"
            "status: active\n"
            "created: 2026-01-01\n"
            "updated: 2026-01-01\n"
            "author: test-agent\n"
            "projects: [sample-app]\n"
            "---\n\n"
            "# Waiting on sample docs\n\n"
            "Conclusion: Waiting for documentation sign-off.\n",
            encoding="utf-8",
        )

    def run_ctx(
        self, *args: str, cwd: Path | None = None, stdin_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(self.mem / "scripts" / "memory-ctx.sh"), *args],
            cwd=cwd or self.mem,
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_matches_project_by_git_remote_and_path_suffix(self) -> None:
        # Match via Git remote owner/repo (`example-org/sample-web`)
        work_git = self.root / "unrelated-folder-name"
        work_git.mkdir()
        _init_git_repo(work_git)
        _git(work_git, "remote", "add", "origin", "git@github.com:example-org/sample-web.git")

        res = self.run_ctx(str(work_git))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Matched project: sample-app", res.stdout)
        self.assertIn("Project memory (sample-app)", res.stdout)
        self.assertIn("Concise summaries", res.stdout)

        # Match via multi-segment non-Git path suffix (`local-group/billing`)
        work_dir = self.root / "local-group" / "billing" / "nested"
        work_dir.mkdir(parents=True)
        res2 = self.run_ctx(str(work_dir))
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("Matched project: sample-app", res2.stdout)

    def test_surfaces_pending_inbox_count_at_startup(self) -> None:
        inbox = self.mem / "inbox"
        inbox.mkdir()
        (inbox / "prop-20260120-000001-aaaa1111.md").write_text(
            "---\n"
            "proposal_id: prop-20260120-000001-aaaa1111\n"
            "target_id: dec-2026-01-20-trial\n"
            "type: decision\n"
            "verification: verified-test\n"
            "evidence: unit tests passed\n"
            "---\n\n"
            "# Trial\n\nConclusion: Ready proposal.\n",
            encoding="utf-8",
        )
        res = self.run_ctx(str(self.mem))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("1 pending proposal(s) in local inbox/ (1 verified & ready)", res.stdout)

    def test_query_expands_entry_and_redacts_secrets(self) -> None:
        (self.mem / "journal" / "journal-2026-01-19-leak.md").write_text(
            "---\n"
            "id: journal-2026-01-19-leak\n"
            "type: journal\n"
            "status: active\n"
            "created: 2026-01-19\n"
            "updated: 2026-01-19\n"
            "author: test-agent\n"
            "projects: [sample-app]\n"
            "tags: [token-test]\n"
            "---\n\n"
            "# Token test\n\n"
            "Conclusion: Accidental key sk-1234567890abcdefghijklmno should be redacted.\n",
            encoding="utf-8",
        )
        res = self.run_ctx("query", "token-test")
        self.assertEqual(res.returncode, 0)
        self.assertIn("[REDACTED_SECRET]", res.stdout)
        self.assertNotIn("sk-1234567890abcdefghijklmno", res.stdout)
        self.assertIn("secret-like string detected", res.stderr)

    def test_stale_cli_subcommand(self) -> None:
        res = self.run_ctx("stale", "--as-of", "2026-02-15", "--limit", "1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Stale audit", res.stdout)
        self.assertIn("open-example-wait", res.stdout)

    def test_hook_auto_detects_claude_and_antigravity_and_fails_open(self) -> None:
        claude_in = json.dumps({"hook_event_name": "SessionStart", "cwd": str(self.mem)})
        claude_res = self.run_ctx("--hook", stdin_text=claude_in)
        self.assertEqual(claude_res.returncode, 0)
        claude_json = json.loads(claude_res.stdout)
        self.assertEqual(claude_json["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Hook auto-inject", claude_json["hookSpecificOutput"]["additionalContext"])

        agy_in = json.dumps({"workspacePaths": [str(self.mem)]})
        agy_res = self.run_ctx("--hook", stdin_text=agy_in)
        self.assertEqual(agy_res.returncode, 0)
        agy_json = json.loads(agy_res.stdout)
        injected = agy_json["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Hook auto-inject", injected)

        # Malformed stdin still fails open with valid JSON and exit code 0.
        bad_res = self.run_ctx("--hook", stdin_text="{not-valid-json")
        self.assertEqual(bad_res.returncode, 0)
        self.assertEqual(json.loads(bad_res.stdout), {})

    def test_hook_bypasses_sync_cache_and_ahead_is_not_cached(self) -> None:
        bare = self.root / "origin.git"
        _git(self.root, "init", "--bare", "-q", "-b", "main", str(bare))
        _git(self.mem, "remote", "add", "origin", str(bare))
        _git(self.mem, "push", "-q", "-u", "origin", "main")

        # Populate OK cache
        ok_res = self.run_ctx(str(self.mem))
        self.assertIn("OK main@", ok_res.stdout)
        cache_file = self.mem / ".git" / "memory-ctx-sync.json"
        self.assertTrue(cache_file.is_file())

        # Advance origin from a second clone; Hook mode must see SYNCED immediately (bypass cache).
        other = self.root / "other"
        _git(self.root, "clone", "-q", "-b", "main", str(bare), str(other))
        _git(other, "config", "user.name", "Other")
        _git(other, "config", "user.email", "other@example.com")
        (other / "profile" / "profile-remote-new.md").write_text(
            "---\n"
            "id: profile-remote-new\n"
            "type: profile\n"
            "status: active\n"
            "created: 2026-01-20\n"
            "updated: 2026-01-20\n"
            "author: user\n"
            "---\n\n"
            "# Remote rule\n\nConclusion: Added on another host.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(other / "scripts" / "build_memory_index.py")],
            cwd=other,
            check=True,
            capture_output=True,
        )
        _git(other, "add", ".")
        _git(other, "commit", "-q", "-m", "remote commit")
        _git(other, "push", "-q", "origin", "main")

        hook_res = self.run_ctx("--hook", stdin_text=json.dumps({"cwd": str(self.mem)}))
        self.assertEqual(hook_res.returncode, 0)
        self.assertIn("SYNCED main@", hook_res.stdout)

        # Create a local unpushed commit -> AHEAD must not be cached.
        (self.mem / "profile" / "profile-local-ahead.md").write_text(
            "---\n"
            "id: profile-local-ahead\n"
            "type: profile\n"
            "status: active\n"
            "created: 2026-01-21\n"
            "updated: 2026-01-21\n"
            "author: user\n"
            "---\n\n"
            "# Local ahead\n\nConclusion: Local unpushed rule.\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(self.mem / "scripts" / "build_memory_index.py")],
            cwd=self.mem,
            check=True,
            capture_output=True,
        )
        _git(self.mem, "add", ".")
        _git(self.mem, "commit", "-q", "-m", "local ahead")
        ahead_res = self.run_ctx(str(self.mem))
        self.assertIn("AHEAD main@", ahead_res.stdout)
        self.assertFalse(cache_file.exists())


if __name__ == "__main__":
    unittest.main()
