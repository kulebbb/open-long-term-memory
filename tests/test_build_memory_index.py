from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SCRIPT = REPO_ROOT / "scripts" / "build_memory_index.py"
CONTENT_DIRS = ("profile", "people", "projects", "decisions", "journal", "open-loops", "moc")


class MemoryIndexTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        for dirname in CONTENT_DIRS:
            (self.root / dirname).mkdir(parents=True, exist_ok=True)
        (self.root / "scripts").mkdir()
        self.script = self.root / "scripts" / "build_memory_index.py"
        shutil.copy2(SOURCE_SCRIPT, self.script)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def write_memory(
        self,
        relative_path: str,
        body: str = "Conclusion: A synthetic fact for testing.",
        title: str = "Test memory",
        **overrides: object,
    ) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        entry_id = path.stem
        top_dir = relative_path.split("/", 1)[0]
        entry_type = {
            "profile": "profile",
            "people": "person",
            "projects": "project",
            "decisions": "decision",
            "journal": "journal",
            "open-loops": "open-loop",
        }[top_dir]
        values = {
            "id": entry_id,
            "type": entry_type,
            "status": "active",
            "created": "2026-01-15",
            "updated": "2026-01-15",
            "author": "test-agent",
            "tags": ["test"],
            "projects": [],
            "people": [],
            "links": [],
            "contradicts": [],
            "supersedes": "null",
            "source": "manual",
            "recall_hint": "synthetic test memory",
            "confirm_required": "false",
        }
        values.update(overrides)
        lines = ["---"]
        for key, value in values.items():
            if isinstance(value, list):
                rendered = "[" + ", ".join(str(item) for item in value) + "]"
            else:
                rendered = str(value)
            lines.append(f"{key}: {rendered}")
        lines.extend(["---", "", f"# {title}", "", textwrap.dedent(body).strip(), ""])
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def run_indexer(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.script), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    def create_project(self, slug: str = "demo", status: str = "active") -> Path:
        return self.write_memory(
            f"projects/{slug}/project-{slug}.md",
            body=(
                f"Conclusion: The `{slug}` project is a synthetic test fixture.\n"
            ),
            projects=[slug],
            status=status,
        )

    def test_generates_index_and_is_idempotent(self) -> None:
        self.create_project()
        self.write_memory(
            "decisions/dec-2026-01-18-test.md",
            body="Conclusion: Use the deterministic test stack.",
            projects=["demo"],
        )

        first = self.run_indexer()
        self.assertEqual(first.returncode, 0, first.stderr)
        index = (self.root / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("demo", index)
        self.assertIn("dec-2026-01-18-test", index)
        self.assertTrue((self.root / "moc" / "project-demo.md").exists())

        second = self.run_indexer()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already current", second.stdout)

    def test_check_detects_stale_index(self) -> None:
        self.create_project()
        self.assertEqual(self.run_indexer().returncode, 0)
        self.write_memory(
            "journal/journal-2026-01-19-test.md",
            body="Conclusion: A new fact changes the generated index.",
            projects=["demo"],
        )

        result = self.run_indexer("--check")
        self.assertEqual(result.returncode, 2)
        self.assertIn("stale", result.stderr.lower())

    def test_dangling_relation_is_an_error(self) -> None:
        self.create_project()
        self.write_memory(
            "decisions/dec-2026-01-18-dangling.md",
            links=["missing-memory-id"],
            projects=["demo"],
        )

        result = self.run_indexer()
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing id", result.stderr)
        self.assertFalse((self.root / "INDEX.md").exists())

    def test_filename_must_equal_id(self) -> None:
        path = self.create_project()
        content = path.read_text(encoding="utf-8").replace("id: project-demo", "id: project-different")
        path.write_text(content, encoding="utf-8")

        result = self.run_indexer()
        self.assertEqual(result.returncode, 2)
        self.assertIn("filename must equal id", result.stderr)

    def test_strict_upgrades_missing_anchor_to_error(self) -> None:
        self.write_memory("decisions/dec-2026-01-18-unfiled.md")

        normal = self.run_indexer()
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertIn("missing project/person anchor", normal.stderr)
        self.assertIn("dec-2026-01-18-unfiled", (self.root / "moc" / "unfiled.md").read_text())

        strict = self.run_indexer("--strict")
        self.assertEqual(strict.returncode, 2)
        self.assertIn("missing project/person anchor", strict.stderr)

    def test_suggest_links_uses_project_anchor(self) -> None:
        self.create_project()
        self.write_memory(
            "decisions/dec-2026-01-18-target.md",
            projects=["demo"],
            tags=["architecture"],
        )
        self.write_memory(
            "decisions/dec-2026-01-19-candidate.md",
            projects=["demo"],
            tags=["architecture"],
        )

        result = self.run_indexer("--suggest-links", "dec-2026-01-18-target")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dec-2026-01-19-candidate", result.stdout)
        self.assertIn("shared: project demo, tag architecture", result.stdout)

    def test_handwritten_obsolete_project_page_is_preserved(self) -> None:
        project = self.create_project()
        self.assertEqual(self.run_indexer().returncode, 0)
        page = self.root / "moc" / "project-demo.md"
        page.write_text(
            page.read_text(encoding="utf-8") + "\nHand-written note.\n",
            encoding="utf-8",
        )

        content = project.read_text(encoding="utf-8").replace("status: active", "status: archived")
        project.write_text(content, encoding="utf-8")
        result = self.run_indexer()

        self.assertEqual(result.returncode, 2)
        self.assertIn("hand-written content", result.stderr)
        self.assertTrue(page.exists())

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_gitignored_memory_is_not_indexed(self) -> None:
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text("profile/ignored.md\n", encoding="utf-8")
        self.write_memory(
            "profile/profile-visible.md",
            body="Conclusion: This profile may appear in the generated index.",
        )
        self.write_memory(
            "profile/ignored.md",
            body="Conclusion: This ignored profile must never appear in the index.",
        )

        result = self.run_indexer()
        self.assertEqual(result.returncode, 0, result.stderr)
        index = (self.root / "INDEX.md").read_text(encoding="utf-8")
        standing = (self.root / "moc" / "standing-rules.md").read_text(encoding="utf-8")
        self.assertIn("profile-visible", standing)
        self.assertNotIn("ignored", index)
        self.assertNotIn("ignored", standing)

    def test_generates_radar_and_inline_comment_with_hash_in_list(self) -> None:
        self.create_project()
        self.write_memory(
            "people/person-example-alice.md",
            title="Alice Example",
            body="Conclusion: Maintains the synthetic test fixtures.",
            projects=["demo"],
        )
        self.write_memory(
            "profile/profile-global-rule.md",
            title="Global rule",
            body="Conclusion: Applies across all projects.",
        )
        self.write_memory(
            "profile/profile-project-only.md",
            title="Demo-only rule",
            body="Conclusion: Scoped to demo only.",
            projects=["demo"],
        )
        # Verify `#` inside quoted inline list is not treated as a trailing comment.
        special = self.write_memory(
            "decisions/dec-2026-01-20-hash-tag.md",
            projects=["demo"],
        )
        special.write_text(
            special.read_text(encoding="utf-8").replace(
                "tags: [test]", 'tags: ["release #1", stable] # trailing comment'
            ),
            encoding="utf-8",
        )

        result = self.run_indexer()
        self.assertEqual(result.returncode, 0, result.stderr)
        radar = (self.root / "moc" / "radar.md").read_text(encoding="utf-8")
        self.assertIn("People: Alice Example", radar)
        self.assertIn("Projects: demo", radar)
        self.assertIn("Global rule", radar)
        self.assertNotIn("Demo-only rule", radar)

    def test_verified_review_after_and_repos_validation(self) -> None:
        self.create_project()
        self.write_memory(
            "decisions/dec-2026-01-21-bad-dates.md",
            projects=["demo"],
            verified="not-a-date",
            review_after="next-month",
            repos=["org/demo"],
        )

        result = self.run_indexer()
        self.assertEqual(result.returncode, 2)
        self.assertIn("verified must be a valid YYYY-MM-DD", result.stderr)
        self.assertIn("review_after must be a valid YYYY-MM-DD date or `never`", result.stderr)
        self.assertIn("repos is only used on `project` entries", result.stderr)

    def test_stale_audit_five_tiers_exemption_and_limit(self) -> None:
        self.create_project()
        # P1: review_after due
        self.write_memory(
            "profile/profile-due.md",
            updated="2026-02-20",
            review_after="2026-02-25",
        )
        # Exempt via review_after: never
        self.write_memory(
            "open-loops/open-exempt.md",
            projects=["demo"],
            updated="2025-01-01",
            review_after="never",
        )
        # P2: overdue open-loop (>= 21d)
        self.write_memory(
            "open-loops/open-overdue.md",
            projects=["demo"],
            updated="2026-01-15",
        )
        # P3: paused English decision + linked active profile
        self.write_memory(
            "decisions/dec-2026-02-10-paused-feature.md",
            title="Temporary feature rollout on hold",
            body="Conclusion: Paused pending design review.",
            projects=["demo"],
            updated="2026-02-10",
            tags=["paused"],
        )
        self.write_memory(
            "profile/profile-linked-paused.md",
            updated="2026-02-15",
            links=["dec-2026-02-10-paused-feature"],
        )
        # P3: stale edge pointing to superseded record
        self.write_memory(
            "decisions/dec-2026-01-01-old.md",
            projects=["demo"],
            status="superseded",
            updated="2026-01-10",
        )
        self.write_memory(
            "decisions/dec-2026-01-10-new.md",
            projects=["demo"],
            supersedes="dec-2026-01-01-old",
            updated="2026-02-25",
        )
        self.write_memory(
            "journal/journal-2026-02-20-stale-link.md",
            projects=["demo"],
            updated="2026-02-20",
            links=["dec-2026-01-01-old"],
        )
        # Verified recently should suppress aging
        self.write_memory(
            "open-loops/open-verified.md",
            projects=["demo"],
            updated="2026-01-01",
            verified="2026-02-25",
        )

        full = self.run_indexer("--stale", "--as-of", "2026-03-01")
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertIn("[P1 Review due] profile-due", full.stdout)
        self.assertIn("[P2 Overdue open-loop] open-overdue", full.stdout)
        self.assertIn("[P3 Linked paused] profile-linked-paused", full.stdout)
        self.assertIn("[P3 Stale edge] journal-2026-02-20-stale-link", full.stdout)
        self.assertNotIn("open-exempt", full.stdout)
        self.assertNotIn("open-verified", full.stdout)

        limited = self.run_indexer("--stale", "--as-of", "2026-03-01", "--limit", "2")
        self.assertEqual(limited.returncode, 0, limited.stderr)
        self.assertIn("showing top 2", limited.stdout)
        self.assertIn("profile-due", limited.stdout)
        self.assertIn("open-overdue", limited.stdout)

    def test_occurred_and_pin_validation_and_journal_event_order(self) -> None:
        self.create_project()
        self.write_memory(
            "journal/journal-2026-02-01-later-recorded-earlier-event.md",
            created="2026-02-01",
            updated="2026-02-01",
            occurred="2026-01-05",
            projects=["demo"],
        )
        self.write_memory(
            "journal/journal-2026-01-20-later-event.md",
            created="2026-01-20",
            updated="2026-01-20",
            occurred="2026-01-19",
            projects=["demo"],
        )
        self.write_memory(
            "profile/profile-month-occurred.md",
            occurred="2026-01",
            pin="true",
        )
        ok = self.run_indexer()
        self.assertEqual(ok.returncode, 0, ok.stderr)
        journal_moc = (self.root / "moc" / "journal.md").read_text(encoding="utf-8")
        self.assertLess(
            journal_moc.index("journal-2026-01-20-later-event"),
            journal_moc.index("journal-2026-02-01-later-recorded-earlier-event"),
        )

        # Invalid occurred & pin should fail validation
        self.write_memory(
            "journal/journal-2026-02-02-bad-meta.md",
            occurred="2026-13-40",
            pin="maybe",
            projects=["demo"],
        )
        bad = self.run_indexer()
        self.assertEqual(bad.returncode, 2)
        self.assertIn("occurred must be a valid YYYY-MM-DD or YYYY-MM date", bad.stderr)
        self.assertIn("pin must be `true` or `false`", bad.stderr)

    def test_radar_and_index_caps_respect_pin_and_stats_counts_sessions(self) -> None:
        # Create 18 global profiles (limit is 15), pinning the oldest one.
        for i in range(18):
            self.write_memory(
                f"profile/profile-rule-{i:02d}.md",
                title=f"Rule {i:02d}",
                created="2026-01-01",
                updated=f"2026-01-{i + 1:02d}",
                pin="true" if i == 0 else "false",
            )
        # Create 22 active projects (limit is 20), pinning the oldest one.
        for i in range(22):
            self.write_memory(
                f"projects/proj-{i:02d}/project-proj-{i:02d}.md",
                body=f"Conclusion: Synthetic project proj-{i:02d}.",
                projects=[f"proj-{i:02d}"],
                created="2026-01-01",
                updated=f"2026-01-{i + 1:02d}",
                pin="true" if i == 0 else "false",
            )

        # Add a cold-archive session note under sessions/ — must never enter INDEX or radar.
        sess_dir = self.root / "sessions" / "2026-01"
        sess_dir.mkdir(parents=True, exist_ok=True)
        (sess_dir / "session-2026-01-15-links.md").write_text(
            "---\nid: session-2026-01-15-links\ntype: session\ndate: 2026-01-15\nauthor: test-agent\n---\n\n"
            "# Useful links\n\n- SecretSessionMarker https://example.com\n",
            encoding="utf-8",
        )

        res = self.run_indexer()
        self.assertEqual(res.returncode, 0, res.stderr)
        radar = (self.root / "moc" / "radar.md").read_text(encoding="utf-8")
        index_md = (self.root / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("Rule 00", radar)
        self.assertIn("proj-00", radar)
        self.assertIn("proj-00", index_md)
        self.assertIn("(+3 more; query with memory-ctx.sh)", radar)
        self.assertIn("(+2 more; query with memory-ctx.sh)", radar)
        self.assertIn("(+2 more active project(s)", index_md)
        self.assertNotIn("SecretSessionMarker", radar)
        self.assertNotIn("SecretSessionMarker", index_md)

        stats_res = self.run_indexer("--stats", "--json")
        self.assertEqual(stats_res.returncode, 0, stats_res.stderr)
        stats = json.loads(stats_res.stdout)
        self.assertEqual(stats["pinned"], 2)
        self.assertEqual(stats["sessions_archive"]["files"], 1)
        self.assertGreater(stats["l0_budget"]["radar_chars"], 0)


class RepositoryFixtureTest(unittest.TestCase):
    def test_demo_index_is_current(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SOURCE_SCRIPT), "--check"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
