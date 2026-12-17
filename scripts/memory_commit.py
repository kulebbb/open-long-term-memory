#!/usr/bin/env python3
"""Kernel-locked atomic commit and generated-index rebase self-healing engine.

Solves two classes of concurrent write collisions:
  1. Same-host concurrent agents: serializes writes with a persistent lock file
     and kernel-level `fcntl.flock` (no TOCTOU directory lock race; kernel
     releases the lock immediately even on SIGKILL).
  2. Multi-host divergence (DIVERGED): when rebasing onto `origin/main`, if 100%
     of conflicts fall inside generated index blocks (`INDEX.md` / `moc/*.md`)
     and no hand-written text outside the markers conflicts, regenerates the
     index automatically and continues. Any real memory-content or hand-written
     text conflict aborts cleanly (`git rebase --abort`) for human resolution.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

import build_memory_index as bmi

ROOT = bmi.ROOT
LOCK_DIR = ROOT / ".memory-lock"
LOCK_FILE = LOCK_DIR / "write.lock"
DEFAULT_LOCK_TIMEOUT = 15
MAX_REBASE_STEPS = 20
GENERATED_MOC_RE = re.compile(r"^moc/[^/]+\.md$")


@dataclass
class CommitResult:
    ok: bool
    committed: bool
    rebased: bool
    pushed: bool
    exit_code: int
    message: str


def _git(
    args: list[str],
    *,
    check: bool = False,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=check,
    )


def _git_dir() -> Path:
    proc = _git(["rev-parse", "--git-dir"], check=True)
    raw = Path(proc.stdout.strip())
    return raw if raw.is_absolute() else (ROOT / raw)


def is_rebasing() -> bool:
    gd = _git_dir()
    return (gd / "rebase-merge").is_dir() or (gd / "rebase-apply").is_dir()


def _abort_rebase_quiet() -> None:
    if is_rebasing():
        _git(["rebase", "--abort"])


@contextmanager
def write_lock(timeout: int = DEFAULT_LOCK_TIMEOUT):
    """Exclusive same-host write lock backed by POSIX fcntl.flock.

    The lock file is never unlinked so concurrent callers always lock the same
    inode without TOCTOU races.
    """
    if timeout <= 0:
        raise ValueError("--timeout must be a positive integer")
    if fcntl is None:
        raise RuntimeError("POSIX fcntl file locking is required for memory_commit.py")
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    try:
                        holder = LOCK_FILE.read_text(encoding="utf-8").replace("\n", " ").strip()
                    except OSError:
                        holder = "unknown"
                    raise TimeoutError(f"timed out waiting for write lock ({timeout}s); holder: {holder}")
                time.sleep(0.15)
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        meta = f"pid={os.getpid()}\nhost={socket.gethostname()}\nts={int(time.time())}\n"
        os.write(fd, meta.encode("utf-8"))
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _is_generated_index_path(rel_path: str) -> bool:
    return rel_path == "INDEX.md" or bool(GENERATED_MOC_RE.match(rel_path))


def _strip_generated_block(text: str) -> str | None:
    """Replace the generated block between markers while keeping hand-written outer text."""
    begins = list(re.finditer(r"(?m)^<!-- moc:begin -->$", text))
    ends = list(re.finditer(r"(?m)^<!-- moc:end -->$", text))
    if len(begins) != 1 or len(ends) != 1 or begins[0].start() >= ends[0].start():
        return None
    before = text[: begins[0].start()]
    after = text[ends[0].end() :]
    return before + "\n<MOC_GENERATED>\n" + after


def _stage_blob(stage: int, rel_path: str) -> str | None:
    proc = _git(["show", f":{stage}:{rel_path}"])
    if proc.returncode != 0:
        return None
    return proc.stdout


def _safe_to_auto_rebuild_index_file(rel_path: str) -> tuple[bool, str]:
    """Verify no hand-written text outside the generated markers is in conflict."""
    ours = _stage_blob(2, rel_path)
    theirs = _stage_blob(3, rel_path)

    if ours is not None and theirs is not None:
        ours_shell = _strip_generated_block(ours)
        theirs_shell = _strip_generated_block(theirs)
        if ours_shell is None or theirs_shell is None:
            return False, f"`{rel_path}` lacks a valid marker pair"
        if ours_shell != theirs_shell:
            return False, f"`{rel_path}` has conflicting hand-written edits outside markers"
        return True, ""

    # One-sided add/delete: verify no hand-written text exists outside generated markers.
    existing = ours if ours is not None else theirs
    if existing is None:
        return True, ""
    if _strip_generated_block(existing) is None:
        return False, f"`{rel_path}` lacks a valid marker pair"
    match = bmi.BLOCK_RE.search(existing)
    if (
        match is None
        or existing[: match.start(1)] != bmi.header_for(rel_path) + bmi.MARK_BEGIN + "\n"
        or existing[match.end() :] != "\n"
    ):
        return False, f"`{rel_path}` contains hand-written content outside markers"
    return True, ""


def rebase_onto_origin_main() -> tuple[bool, str]:
    """Rebase main onto origin/main while holding the write lock.

    Auto-heals conflicts only when 100% of unmerged files are generated index
    files without hand-written outer conflicts; aborts cleanly otherwise.
    """
    dirty = _git(["status", "--porcelain", "--untracked-files=no"]).stdout.strip()
    if dirty:
        return False, "worktree has uncommitted tracked changes; clean it before rebasing onto origin/main."

    if _git(["fetch", "--quiet", "--prune", "origin", "main"]).returncode != 0:
        return True, "warning: could not reach origin/main; skipped remote alignment (local commit preserved)."

    if _git(["rev-parse", "--verify", "--quiet", "origin/main"]).returncode != 0:
        return True, ""

    local_sha = _git(["rev-parse", "HEAD"], check=True).stdout.strip()
    remote_sha = _git(["rev-parse", "origin/main"], check=True).stdout.strip()
    if local_sha == remote_sha:
        return True, ""

    behind = int(_git(["rev-list", "--count", f"{local_sha}..{remote_sha}"], check=True).stdout.strip() or "0")
    if behind == 0:
        return True, ""

    ahead = int(_git(["rev-list", "--count", f"{remote_sha}..{local_sha}"], check=True).stdout.strip() or "0")
    if ahead == 0:
        ff = _git(["merge", "--ff-only", "--quiet", "origin/main"])
        if ff.returncode != 0:
            return False, f"fast-forward onto origin/main failed: {ff.stderr.strip()}"
        return True, ""

    rb = _git(["rebase", "origin/main"])
    if rb.returncode == 0:
        return True, ""

    try:
        step = 0
        while is_rebasing():
            step += 1
            if step > MAX_REBASE_STEPS:
                _abort_rebase_quiet()
                return False, f"rebase exceeded {MAX_REBASE_STEPS} steps; aborted cleanly."

            unmerged_raw = _git(["diff", "--name-only", "--diff-filter=U"]).stdout
            unmerged = [line for line in unmerged_raw.splitlines() if line.strip()]
            if not unmerged:
                _abort_rebase_quiet()
                return False, "rebase paused without standard unmerged paths; aborted cleanly."

            non_gen = [f for f in unmerged if not _is_generated_index_path(f)]
            if non_gen:
                _abort_rebase_quiet()
                listing = "\n".join(f"  - {f}" for f in non_gen)
                return False, (
                    "rebase hit real memory content conflict(s) and aborted cleanly "
                    f"(local commits preserved); resolve manually:\n{listing}"
                )

            for f in unmerged:
                safe, reason = _safe_to_auto_rebuild_index_file(f)
                if not safe:
                    _abort_rebase_quiet()
                    return False, (
                        f"rebase hit hand-written content conflict outside markers ({reason}); "
                        "aborted cleanly for manual resolution."
                    )

            # All conflicts are verified generated-index-only: clear conflict markers and rebuild.
            for f in unmerged:
                has_head = _git(["cat-file", "-e", f"HEAD:{f}"]).returncode == 0
                if has_head:
                    co = _git(["checkout", "--ours", "--", f])
                    if co.returncode != 0:
                        _abort_rebase_quiet()
                        return False, f"failed to reset generated file `{f}`: {co.stderr.strip()}"
                else:
                    rm = _git(["rm", "-f", "--quiet", "--", f])
                    if rm.returncode != 0:
                        (ROOT / f).unlink(missing_ok=True)

            rebuild = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "build_memory_index.py")],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            if rebuild.returncode != 0:
                _abort_rebase_quiet()
                detail = (rebuild.stderr or rebuild.stdout).strip()
                return False, f"index rebuild failed during rebase; aborted cleanly:\n{detail}"

            add_idx = _git(["add", "INDEX.md", "moc"])
            if add_idx.returncode != 0:
                _abort_rebase_quiet()
                return False, f"failed to stage rebuilt index: {add_idx.stderr.strip()}"

            if _git(["diff", "--cached", "--quiet"]).returncode == 0:
                cont = _git(["rebase", "--skip"], extra_env={"GIT_EDITOR": "true"})
            else:
                cont = _git(["rebase", "--continue"], extra_env={"GIT_EDITOR": "true"})

            if cont.returncode == 0:
                break
            if not is_rebasing():
                return False, f"rebase --continue failed: {cont.stderr.strip()}"
        return True, ""
    except BaseException:
        _abort_rebase_quiet()
        raise


def _memory_dirs() -> list[str]:
    dirs = list(bmi.CONTENT_DIRS)
    sess = getattr(bmi, "SESSIONS_DIR", "")
    if sess and sess not in dirs:
        dirs.append(sess)
    return [d for d in dirs if (ROOT / d).exists()]


def _unstaged_memory_files() -> list[str]:
    existing_dirs = _memory_dirs()
    if not existing_dirs:
        return []
    diff_out = _git(["diff", "--name-only", "--", *existing_dirs]).stdout.splitlines()
    untracked_out = _git(
        ["ls-files", "--others", "--exclude-standard", "--", *existing_dirs]
    ).stdout.splitlines()
    found: list[str] = []
    for raw in diff_out + untracked_out:
        p = raw.strip()
        if not p:
            continue
        base = Path(p).name
        if base.endswith(".md") and not base.startswith((".", "_")):
            if p not in found:
                found.append(p)
    return found


def commit_and_sync(
    *,
    message: str = "",
    files: list[str] | None = None,
    stage_all_memory: bool = False,
    rebase_only: bool = False,
    do_push: bool = False,
    timeout: int = DEFAULT_LOCK_TIMEOUT,
    lock_already_held: bool = False,
) -> CommitResult:
    """Execute a locked atomic commit and optional remote rebase/push."""
    if not rebase_only and not message.strip():
        return CommitResult(False, False, False, False, 2, 'error: commit mode requires -m "<message>"')

    if _git(["rev-parse", "--show-toplevel"]).returncode != 0:
        return CommitResult(False, False, False, False, 1, "error: current directory is not a Git repository")

    def _run_locked() -> CommitResult:
        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        has_origin = _git(["remote", "get-url", "origin"]).returncode == 0
        committed = False
        rebased = False
        pushed = False
        notes: list[str] = []

        if rebase_only:
            if branch != "main" or not has_origin:
                reason = f"current branch is {branch} (not main)" if branch != "main" else "no origin remote"
                return CommitResult(True, False, False, False, 0, f"SKIP {reason}; remote rebase skipped")
            ok_rb, rb_msg = rebase_onto_origin_main()
            if not ok_rb:
                return CommitResult(False, False, False, False, 5, f"error: {rb_msg}")
            rebased = True
            if rb_msg:
                notes.append(rb_msg)
        else:
            pre_staged = [
                f for f in _git(["diff", "--cached", "--name-only"]).stdout.splitlines() if f.strip()
            ]
            pre_staged_set = set(pre_staged)
            newly_staged: list[str] = []

            def _normalize_repo_rel(raw_path: str) -> str:
                p = Path(raw_path)
                try:
                    resolved = (p if p.is_absolute() else (ROOT / p)).resolve()
                    if resolved.is_relative_to(ROOT.resolve()):
                        return resolved.relative_to(ROOT.resolve()).as_posix()
                except OSError:
                    pass
                return p.as_posix()

            def _unstage_newly_added() -> None:
                if newly_staged:
                    _git(["reset", "-q", "HEAD", "--", *newly_staged])

            target_files = [f for f in (files or []) if f.strip()]
            if target_files:
                norm_targets = {_normalize_repo_rel(f) for f in target_files}
                stray_staged = [
                    f for f in pre_staged
                    if f not in norm_targets and not _is_generated_index_path(f)
                ]
                if stray_staged:
                    listing = ", ".join(stray_staged[:5])
                    return CommitResult(
                        False, False, False, False, 2,
                        f"error: unrelated file(s) already staged ({listing}); clear the index before committing."
                    )
                add_res = _git(["add", "--", *target_files])
                if add_res.returncode != 0:
                    return CommitResult(False, False, False, False, 2, f"error: git add failed: {add_res.stderr.strip()}")
                newly_staged = [f for f in sorted(norm_targets) if f not in pre_staged_set]
            elif stage_all_memory:
                existing_dirs = _memory_dirs()
                if existing_dirs:
                    add_res = _git(["add", "--", *existing_dirs])
                    if add_res.returncode != 0:
                        return CommitResult(False, False, False, False, 2, f"error: git add failed: {add_res.stderr.strip()}")
                    post_staged = [
                        f for f in _git(["diff", "--cached", "--name-only"]).stdout.splitlines() if f.strip()
                    ]
                    newly_staged = [f for f in post_staged if f not in pre_staged_set]

            unstaged = _unstaged_memory_files()
            if unstaged:
                _unstage_newly_added()
                listing = "\n".join(f"  - {f}" for f in unstaged)
                return CommitResult(
                    False, False, False, False, 2,
                    f"error: unstaged memory file(s) present; pass them explicitly or stash them first:\n{listing}"
                )

            if _git(["diff", "--cached", "--quiet"]).returncode == 0:
                return CommitResult(False, False, False, False, 2, "error: nothing staged to commit.")

            rebuild = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "build_memory_index.py")],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            if rebuild.returncode != 0:
                _unstage_newly_added()
                detail = (rebuild.stderr or rebuild.stdout).strip()
                return CommitResult(False, False, False, False, 2, f"error: index generation/validation failed:\n{detail}")

            add_idx = _git(["add", "INDEX.md", "moc"])
            if add_idx.returncode != 0:
                _unstage_newly_added()
                _git(["reset", "-q", "HEAD", "--", "INDEX.md", "moc"])
                return CommitResult(False, False, False, False, 2, f"error: failed to stage index: {add_idx.stderr.strip()}")

            ci = _git(["commit", "-m", message.strip()])
            if ci.returncode != 0:
                _unstage_newly_added()
                _git(["reset", "-q", "HEAD", "--", "INDEX.md", "moc"])
                detail = (ci.stderr or ci.stdout).strip()
                return CommitResult(False, False, False, False, 2, f"error: git commit failed:\n{detail}")
            committed = True

            if branch == "main" and has_origin:
                other_dirty = _git(["status", "--porcelain", "--untracked-files=no"]).stdout.strip()
                if other_dirty:
                    notes.append("note: local commit succeeded, but other tracked changes exist; skipped remote rebase.")
                else:
                    ok_rb, rb_msg = rebase_onto_origin_main()
                    if not ok_rb:
                        return CommitResult(False, True, False, False, 5, f"error: {rb_msg}")
                    rebased = True
                    if rb_msg:
                        notes.append(rb_msg)

        if do_push:
            if branch != "main":
                return CommitResult(
                    False, committed, rebased, False, 2,
                    f"error: --push is only allowed on branch main (current: {branch})"
                )
            ps = _git(["push", "origin", "main"])
            if ps.returncode != 0:
                return CommitResult(
                    False, committed, rebased, False, 5,
                    f"error: git push origin main failed: {ps.stderr.strip()}"
                )
            pushed = True

        short_sha = _git(["rev-parse", "--short=7", "HEAD"]).stdout.strip()
        summary = f"OK {branch}@{short_sha}"
        if notes:
            summary = "\n".join(notes) + "\n" + summary
        return CommitResult(True, committed, rebased, pushed, 0, summary)

    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(signum, frame):
        _abort_rebase_quiet()
        sys.exit(143)

    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        if lock_already_held:
            return _run_locked()
        with write_lock(timeout=timeout):
            return _run_locked()
    except TimeoutError as exc:
        return CommitResult(False, False, False, False, 4, f"error: {exc}")
    except (ValueError, RuntimeError) as exc:
        return CommitResult(False, False, False, False, 2, f"error: {exc}")
    except KeyboardInterrupt:
        _abort_rebase_quiet()
        return CommitResult(False, False, False, False, 130, "error: interrupted; aborted cleanly.")
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)


def _default_timeout() -> int:
    raw = os.environ.get("MEMORY_LOCK_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_LOCK_TIMEOUT
    try:
        val = int(raw)
        return val if val > 0 else DEFAULT_LOCK_TIMEOUT
    except ValueError:
        return DEFAULT_LOCK_TIMEOUT


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory-commit.sh",
        description="Kernel-locked atomic commit and generated-index rebase self-healing",
    )
    parser.add_argument("-m", "--message", default="", help="Commit message (required for commits)")
    parser.add_argument("--all-memory", action="store_true", help="Stage changes across all memory content directories")
    parser.add_argument(
        "--rebase-only",
        action="store_true",
        help="Do not create a commit; only rebase onto origin/main and self-heal generated index conflicts",
    )
    parser.add_argument("--push", action="store_true", help="Push origin/main after commit/rebase (when authorized)")
    parser.add_argument(
        "--timeout",
        type=int,
        default=_default_timeout(),
        help="Write lock wait timeout in seconds (positive integer, default 15)",
    )
    parser.add_argument("files", nargs="*", help="Memory file paths to stage and commit")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_intermixed_args(argv)
    res = commit_and_sync(
        message=args.message,
        files=args.files,
        stage_all_memory=args.all_memory,
        rebase_only=args.rebase_only,
        do_push=args.push,
        timeout=args.timeout,
    )
    stream = sys.stdout if res.ok else sys.stderr
    print(res.message, file=stream)
    return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
