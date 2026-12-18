#!/usr/bin/env python3
"""Lightweight startup context, progressive BM25 query, timeline, stale audit, stats, and Hook adapter.

Usage:
  python3 scripts/memory_ctx.py [project-dir] [--sync]
  python3 scripts/memory_ctx.py query [term...] [--all] [--type T] [--project P] [--person ID]
                                      [--since DATE] [--until DATE] [--limit N] [--expand N]
                                      [--snippets] [--timeline] [--include-sessions] [--sync]
  python3 scripts/memory_ctx.py stale [--limit N] [--as-of YYYY-MM-DD] [--sync]
  python3 scripts/memory_ctx.py stats [--json] [--sync]
  python3 scripts/memory_ctx.py health [--limit N] [--dup-threshold F] [--as-of YYYY-MM-DD] [--json] [--sync]
  python3 scripts/memory_ctx.py --hook [auto|agy|claude] [--caller-pwd <dir>]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import date
from pathlib import Path

import build_memory_index as bmi

ROOT = bmi.ROOT
SYNC_TTL_SECONDS = 900      # Cache clean sync status for 15 minutes
OFFLINE_TTL_SECONDS = 60    # Short cache for offline status so recovery is fast
SYNC_TIMEOUT_SECONDS = 4
L2_EXPAND_LIMIT = 3
L1_LIST_LIMIT = 8
TIMELINE_DEFAULT_LIMIT = 20
MAX_NON_GIT_ANCESTORS = 8
BM25_K1 = 1.2
BM25_B = 0.75
CACHE_SCHEMA_VERSION = 1
HEALTH_DUP_THRESHOLD = 55.0
HEALTH_DEFAULT_LIMIT = 5

SECRET_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp)://[^\s:/@\"'`<>)}\],;]+:[^\s/@\"'`<>)}\],;]+@[^\s\"'`<>)}\],;]+"
    ),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"),
    re.compile(r"\bLTAI[0-9A-Za-z]{16,}\b"),
    re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[0-9A-Za-z-]{10,}(?![A-Za-z0-9_-])"),
    re.compile(
        r"(?<![A-Za-z0-9_-])Bearer\s+eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"
    ),
)
REL_PARENT_LINK_RE = re.compile(r"\]\(\.\./")
TOKEN_SPLIT_RE = re.compile(r"[\s()（）/|,，、;；:：]+")
WORD_RE = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*|[\u4e00-\u9fff]+")
STOP_ANCESTOR_NAMES = {"", "users", "home", "volumes", "tmp", "var", "private", "opt"}
EN_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "by", "can",
    "did", "do", "does", "for", "from", "had", "has", "have", "her", "his",
    "how", "in", "into", "is", "it", "its", "just", "me", "my", "no", "not",
    "of", "on", "or", "our", "out", "over", "she", "so", "than", "that", "the",
    "their", "them", "then", "there", "these", "they", "this", "to", "too",
    "up", "us", "was", "we", "were", "what", "when", "where", "which", "who",
    "why", "will", "with", "would", "you", "your",
}

VERIFICATIONS = (
    "unverified",
    "user-confirmed",
    "verified-test",
    "merged-commit",
    "cross-checked",
)
VALID_VERIFIED = set(VERIFICATIONS) - {"unverified"}


def redact_secrets(text: str) -> tuple[str, bool]:
    redacted = False
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            text = pattern.sub("[REDACTED_SECRET]", text)
            redacted = True
    return text, redacted


def git_short_head(repo: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
        return out or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def resolve_git_dir(repo: Path) -> Path | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
        if not out:
            return None
        gd = Path(out)
        return gd if gd.is_absolute() else (repo / gd)
    except (OSError, subprocess.SubprocessError):
        return None


def sync_status(force: bool = False) -> str:
    """Run or reuse the single-line status tag from scripts/memory-sync.sh."""
    git_dir = resolve_git_dir(ROOT)
    cache_file = (git_dir / "memory-ctx-sync.json") if git_dir is not None else None
    head = git_short_head(ROOT)

    if not force and cache_file is not None and cache_file.is_file():
        try:
            age = time.time() - cache_file.stat().st_mtime
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            line = str(data.get("line") or "").strip()
            if line and data.get("head") == head:
                if line.startswith(("OK", "SYNCED", "SKIP")) and 0 <= age < SYNC_TTL_SECONDS:
                    return line
                if line.startswith("OFFLINE") and 0 <= age < OFFLINE_TTL_SECONDS:
                    return line
        except (OSError, ValueError, TypeError):
            pass

    sync_script = ROOT / "scripts" / "memory-sync.sh"
    if not sync_script.is_file():
        return f"SKIP sync script not found; reading local main@{head}"

    cacheable = True
    try:
        proc = subprocess.run(
            ["sh", str(sync_script)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=SYNC_TIMEOUT_SECONDS,
            check=False,
        )
        first_line = (proc.stdout.strip().splitlines() or [""])[0].strip()
        if first_line:
            line = first_line
        elif proc.returncode != 0:
            line = f"SKIP sync script failed (exit {proc.returncode}); reading local main@{head}"
            cacheable = False
        else:
            line = f"OK main@{git_short_head(ROOT)}"
    except subprocess.TimeoutExpired:
        line = f"OFFLINE remote timed out; reading local main@{head} without checking remote"
    except OSError:
        line = f"SKIP could not run sync script; reading local main@{head}"
        cacheable = False

    new_head = git_short_head(ROOT)
    # Never cache STALE, DIVERGED, AHEAD, or uncacheable script errors.
    if cache_file is not None and git_dir is not None and git_dir.is_dir():
        if not cacheable or line.startswith(("DIVERGED", "STALE", "AHEAD")):
            try:
                cache_file.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            try:
                cache_file.write_text(
                    json.dumps({"head": new_head, "line": line}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError:
                pass
    return line


def normalize_remote_url(url: str) -> tuple[str | None, str | None]:
    """Normalize a Git remote URL into lowercase (owner/repo, repo)."""
    u = url.strip().rstrip("/")
    if not u:
        return None, None
    if u.lower().endswith(".git"):
        u = u[:-4].rstrip("/")

    path_part = ""
    if "://" in u:
        after_scheme = u.split("://", 1)[1]
        if "/" in after_scheme:
            path_part = after_scheme.split("/", 1)[1]
    elif ":" in u and not u.startswith("/"):
        path_part = u.split(":", 1)[1]
    else:
        path_part = u

    parts = [seg for seg in path_part.strip("/").split("/") if seg]
    if not parts:
        return None, None
    repo = parts[-1].lower()
    owner_repo = f"{parts[-2].lower()}/{repo}" if len(parts) >= 2 else None
    return owner_repo, repo


def inspect_target_dir(target: Path) -> dict[str, object]:
    """Inspect a working directory for its Git root, remote identities, and ancestors."""
    try:
        resolved = target.expanduser().resolve()
    except OSError:
        resolved = target

    probe_dir = resolved.parent if resolved.is_file() else resolved
    git_root: Path | None = None
    owner_repos: set[str] = set()
    repo_names: set[str] = set()

    if probe_dir.is_dir():
        try:
            top = subprocess.run(
                ["git", "-C", str(probe_dir), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if top.returncode == 0 and top.stdout.strip():
                git_root = Path(top.stdout.strip()).resolve()
                remotes_proc = subprocess.run(
                    ["git", "-C", str(git_root), "remote"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                remotes = [r.strip() for r in remotes_proc.stdout.splitlines() if r.strip()]
                if "origin" in remotes:
                    remotes = ["origin"] + [r for r in remotes if r != "origin"]
                for remote in remotes:
                    url_proc = subprocess.run(
                        ["git", "-C", str(git_root), "remote", "get-url", remote],
                        capture_output=True,
                        text=True,
                        timeout=2,
                        check=False,
                    )
                    if url_proc.returncode == 0:
                        owner_repo, repo = normalize_remote_url(url_proc.stdout)
                        if owner_repo:
                            owner_repos.add(owner_repo)
                        if repo:
                            repo_names.add(repo)
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        home_dir = Path.home().resolve()
    except OSError:
        home_dir = None

    ancestors: list[str] = []
    cur = probe_dir
    depth = 0
    while True:
        if git_root is None and home_dir is not None and cur == home_dir:
            break
        name_lower = cur.name.lower()
        if git_root is None and name_lower in STOP_ANCESTOR_NAMES:
            break
        if name_lower:
            ancestors.append(name_lower)
        if git_root is not None and cur == git_root:
            break
        depth += 1
        if cur.parent == cur or (git_root is None and depth >= MAX_NON_GIT_ANCESTORS):
            break
        cur = cur.parent

    return {
        "resolved": resolved,
        "git_root": git_root,
        "posix_lower": probe_dir.as_posix().lower(),
        "git_root_name": git_root.name.lower() if git_root is not None else "",
        "ancestors": ancestors,  # Ordered nearest to farthest
        "owner_repos": owner_repos,
        "repo_names": repo_names,
    }


def match_project_slug(
    target: Path, entries: list[bmi.Entry], groups: dict[str, list[bmi.Entry]]
) -> str | None:
    """Match a directory to a registered project slug by tiered confidence.

    Returns `'__self__'` when the directory is inside the memory repository itself.
    """
    info = inspect_target_dir(target)
    resolved: Path = info["resolved"]  # type: ignore[assignment]
    git_root: Path | None = info["git_root"]  # type: ignore[assignment]

    try:
        mem_root = ROOT.resolve()
        if resolved == mem_root or git_root == mem_root or resolved.is_relative_to(mem_root):
            return "__self__"
    except OSError:
        pass

    owner_repos: set[str] = info["owner_repos"]  # type: ignore[assignment]
    repo_names: set[str] = info["repo_names"]  # type: ignore[assignment]
    posix_lower: str = info["posix_lower"]  # type: ignore[assignment]
    git_root_name: str = info["git_root_name"]  # type: ignore[assignment]
    ancestors: list[str] = info["ancestors"]  # type: ignore[assignment]

    # Collect explicit `repos:` rules declared on active project records.
    explicit_owner_repos: dict[str, str] = {}
    explicit_path_suffixes: list[tuple[str, str]] = []
    explicit_bare_names: dict[str, str] = {}

    for slug in sorted(groups):
        for entry in groups[slug]:
            if entry.status != "active" or entry.type != "project":
                continue
            for raw_repo in entry.repos:
                norm = raw_repo.strip().strip("/")
                if norm.lower().endswith(".git"):
                    norm = norm[:-4].rstrip("/")
                norm_lower = norm.lower()
                if not norm_lower:
                    continue
                if "://" in norm_lower or norm_lower.startswith("git@"):
                    or_pair, r_only = normalize_remote_url(norm_lower)
                    if or_pair:
                        explicit_owner_repos.setdefault(or_pair, slug)
                    elif r_only:
                        explicit_bare_names.setdefault(r_only, slug)
                elif "/" in norm_lower:
                    explicit_owner_repos.setdefault(norm_lower, slug)
                    explicit_path_suffixes.append((norm_lower, slug))
                else:
                    explicit_bare_names.setdefault(norm_lower, slug)

    # Pass 1 (highest confidence): exact Git remote owner/repo match.
    for or_item in sorted(owner_repos):
        if or_item in explicit_owner_repos:
            return explicit_owner_repos[or_item]

    # Pass 2: explicit multi-segment path suffix (useful for non-Git directories).
    padded_posix = f"{posix_lower}/"
    for suffix, slug in explicit_path_suffixes:
        if f"/{suffix}/" in padded_posix:
            return slug

    # Pass 3: explicit single-segment repo name against Git remote or Git root name.
    for r_name in sorted(repo_names):
        if r_name in explicit_bare_names:
            return explicit_bare_names[r_name]
    if git_root_name and git_root_name in explicit_bare_names:
        return explicit_bare_names[git_root_name]

    # Pass 4: project slug against Git remote name or Git root name.
    active_slugs = {slug.lower(): slug for slug in groups}
    for r_name in sorted(repo_names):
        if r_name in active_slugs:
            return active_slugs[r_name]
    if git_root_name and git_root_name in active_slugs:
        return active_slugs[git_root_name]

    # Pass 5: nearest-to-farthest ancestor directory names (covers non-Git dirs and subdirs).
    for anc in ancestors:
        if anc in explicit_bare_names:
            return explicit_bare_names[anc]
        if anc in active_slugs:
            return active_slugs[anc]

    return None


def proposal_readiness(fields: dict[str, object]) -> tuple[bool, str]:
    """Evaluate whether a candidate proposal passes the verification gate."""
    ver = str(fields.get("verification") or "unverified").strip()
    evidence = str(fields.get("evidence") or "").strip()
    mtype = str(fields.get("type") or "").strip()

    if ver not in VALID_VERIFIED:
        return False, "unverified (verification=unverified)"
    if not evidence:
        return False, "missing evidence"
    if mtype in {"profile", "person"} and ver != "user-confirmed":
        return False, f"{mtype} requires user-confirmed (got {ver})"
    return True, f"verified ({ver})"


def pending_inbox_counts() -> tuple[int, int]:
    """Return (total, ready) proposal counts in local inbox/ with zero cost when absent."""
    inbox_dir = ROOT / "inbox"
    if not inbox_dir.is_dir():
        return 0, 0
    total = 0
    ready = 0
    for path in inbox_dir.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != ".md" or path.name.startswith("."):
            continue
        total += 1
        try:
            fields, _ = bmi.parse_frontmatter(path.read_text(encoding="utf-8"))
            ok, _ = proposal_readiness(fields)
            if ok:
                ready += 1
        except (OSError, UnicodeDecodeError, ValueError):
            continue
    return total, ready


def build_startup_context(
    target_dir: Path, hook_mode: bool = False, force_sync: bool = False
) -> str:
    # Hook mode (new session) bypasses cache to pull fresh main; mid-chat queries reuse cache.
    sync_line = sync_status(force=force_sync or hook_mode)
    errors: list[str] = []
    warnings: list[str] = []
    entries = bmi.load_entries(errors, warnings)
    groups = bmi.project_groups(entries)
    persons = {e.id: e for e in entries if e.type == "person"}

    slug = match_project_slug(target_dir, entries, groups)
    mode_note = " · Hook auto-inject" if hook_mode else ""

    if slug == "__self__":
        match_desc = "Inside the long-term memory repository"
    elif slug:
        match_desc = f"Matched project: {slug} (moc/project-{slug}.md)"
    else:
        match_desc = "No registered project matched"

    out: list[str] = [f"[MEMORY {sync_line}{mode_note}] {match_desc}"]
    if sync_line.startswith("DIVERGED"):
        out.append("WARNING: memory clone diverged from origin/main; confirm with user before overwriting.")
    elif sync_line.startswith("AHEAD"):
        out.append("Note: local memory has unpushed commit(s); push origin/main (when authorized) so other hosts stay synced.")

    for ov in bmi.pin_overflow_report(entries, groups):
        out.append(
            f"WARNING: pinned `{ov['lane']}` ({ov['pinned_count']}) exceeds L0 cap ({ov['limit']}); "
            "oldest pinned items are truncated from radar."
        )

    pending_total, pending_ready = pending_inbox_counts()
    if pending_total > 0:
        out.append(
            f"Note: {pending_total} pending proposal(s) in local inbox/ ({pending_ready} verified & ready); "
            "run `sh scripts/memory-inbox.sh list` to review and consolidate."
        )

    if slug and slug != "__self__" and slug in groups:
        rel = bmi.PROJECT_PAGE.format(slug=slug)
        raw_proj = bmi.project_page_block(
            rel, slug, groups[slug], persons, startup_compact=True
        ).strip()
        proj_block = REL_PARENT_LINK_RE.sub("](", raw_proj)
        if proj_block:
            out.append(f"--- Project memory ({slug}) ---")
            out.append(proj_block)

    radar = bmi.radar_block(entries, groups).strip()
    out.append("--- Memory radar (when a name, project, or topic below comes up, run memory-ctx.sh query <term>) ---")
    out.append(radar)

    final_text, _ = redact_secrets("\n".join(out))
    return final_text


def read_entry_detail(entry: bmi.Entry) -> tuple[str, str]:
    """Read an entry's author and stripped Markdown body."""
    try:
        raw = (ROOT / entry.path).read_text(encoding="utf-8")
        fields, body = bmi.parse_frontmatter(raw)
        author = str(fields.get("author") or "unknown").strip()
        return author, body.strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return "unknown", entry.summary


def split_subtokens(raw_term: str) -> list[str]:
    """Split a compound query phrase into useful subtokens (ignoring single-char ASCII noise)."""
    parts = TOKEN_SPLIT_RE.split(raw_term.strip())
    tokens: list[str] = []
    for part in parts:
        p = part.strip().lower()
        if not p:
            continue
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in p)
        if len(p) >= 2 or has_cjk:
            if p not in tokens:
                tokens.append(p)
    return tokens


def stem_en(word: str) -> str:
    """Lightweight deterministic English suffix normalizer (zero dependencies)."""
    w = word.lower().strip("'")
    if len(w) <= 3 or not w.isascii() or not w.isalpha():
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("ves") and len(w) > 4:
        return w[:-3] + "f"
    if re.search(r"(?:ss|sh|ch|x|z)es$", w) and len(w) > 4:
        return w[:-2]
    if w.endswith("ing") and len(w) > 5:
        base = w[:-3]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        return base
    if w.endswith("ed") and len(w) > 4:
        base = w[:-2]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        return base
    if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3:
        w = w[:-1]
    if w.endswith("e") and len(w) > 4 and w[-2] not in "aeiou":
        # Align `bake`/`baking` -> `bak`, `upgrade`/`upgraded` -> `upgrad`.
        return w[:-1]
    return w


def tokenize_text(text: str, *, drop_stopwords: bool = False) -> list[str]:
    """Tokenize mixed English + CJK text into normalized indexable terms."""
    if not text:
        return []
    tokens: list[str] = []
    for raw in WORD_RE.findall(text.lower()):
        if "\u4e00" <= raw[0] <= "\u9fff":
            if len(raw) <= 2:
                tokens.append(raw)
            else:
                tokens.append(raw)
                for i in range(len(raw) - 1):
                    tokens.append(raw[i : i + 2])
            continue

        # Keep hyphenated compounds whole and also split their parts.
        parts = [raw] + (raw.split("-") if "-" in raw else [])
        for part in parts:
            cleaned = part.strip("'-")
            if not cleaned:
                continue
            if len(cleaned) == 1 and not cleaned.isdigit():
                continue
            if drop_stopwords and cleaned in EN_STOPWORDS:
                continue
            tokens.append(stem_en(cleaned))
    return tokens


def extract_query_tokens(terms: list[str]) -> list[str]:
    """Extract deduplicated normalized query tokens, dropping stopwords only when content terms exist."""
    raw_blob = " ".join(terms)
    filtered = tokenize_text(raw_blob, drop_stopwords=True)
    chosen = filtered if filtered else tokenize_text(raw_blob, drop_stopwords=False)
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in chosen:
        if tok not in seen:
            seen.add(tok)
            ordered.append(tok)
    return ordered


def _cache_file_path() -> Path | None:
    gd = resolve_git_dir(ROOT)
    if gd is None or not gd.is_dir():
        return None
    return gd / "memory-ctx-index.json"


def _load_disk_cache() -> dict[str, dict[str, object]]:
    """Load disposable mtime/size-keyed token+metadata cache from `.git/memory-ctx-index.json`."""
    cpath = _cache_file_path()
    if cpath is None or not cpath.is_file():
        return {}
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == CACHE_SCHEMA_VERSION:
            files = raw.get("files")
            if isinstance(files, dict):
                return files
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save_disk_cache(files_cache: dict[str, dict[str, object]]) -> None:
    """Persist disposable cache atomically; silently ignore read-only or non-Git failures."""
    cpath = _cache_file_path()
    if cpath is None:
        return
    tmp = cpath.with_name(f"{cpath.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        payload = {"version": CACHE_SCHEMA_VERSION, "files": files_cache}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cpath)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _entry_to_cache_dict(entry: bmi.Entry) -> dict[str, object]:
    return {
        "path": entry.path,
        "id": entry.id,
        "type": entry.type,
        "status": entry.status,
        "created": entry.created,
        "updated": entry.updated,
        "title": entry.title,
        "summary": entry.summary,
        "recall_hint": entry.recall_hint,
        "projects": entry.projects,
        "people": entry.people,
        "tags": entry.tags,
        "links": entry.links,
        "contradicts": entry.contradicts,
        "repos": entry.repos,
        "supersedes": entry.supersedes,
        "verified": entry.verified,
        "review_after": entry.review_after,
        "occurred": entry.occurred,
        "pin": entry.pin,
    }


def _entry_from_cache_dict(d: dict[str, object]) -> bmi.Entry:
    return bmi.Entry(
        path=str(d["path"]),
        id=str(d["id"]),
        type=str(d["type"]),
        status=str(d["status"]),
        created=str(d["created"]),
        updated=str(d["updated"]),
        title=str(d["title"]),
        summary=str(d["summary"]),
        recall_hint=str(d["recall_hint"]),
        projects=list(d.get("projects") or []),  # type: ignore[arg-type]
        people=list(d.get("people") or []),  # type: ignore[arg-type]
        tags=list(d.get("tags") or []),  # type: ignore[arg-type]
        links=list(d.get("links") or []),  # type: ignore[arg-type]
        contradicts=list(d.get("contradicts") or []),  # type: ignore[arg-type]
        repos=list(d.get("repos") or []),  # type: ignore[arg-type]
        supersedes=str(d["supersedes"]) if d.get("supersedes") else None,
        verified=str(d["verified"]) if d.get("verified") else None,
        review_after=str(d["review_after"]) if d.get("review_after") else None,
        occurred=str(d["occurred"]) if d.get("occurred") else None,
        pin=bool(d.get("pin", False)),
    )


def _meta_blob_for(entry: bmi.Entry) -> str:
    return " ".join(
        [
            entry.id.replace("-", " "),
            entry.title,
            entry.recall_hint,
            entry.summary,
            " ".join(entry.projects),
            " ".join(entry.people),
            " ".join(entry.tags),
            " ".join(entry.repos),
        ]
    )


def load_entries_with_cache(
    *,
    include_sessions: bool = False,
    sessions_only: bool = False,
    since: str | None = None,
    until: str | None = None,
) -> tuple[list[bmi.Entry], dict[str, dict[str, object]], dict[str, tuple[str, str]]]:
    """Load main entries (and optional pruned `sessions/`) using disposable `.git/` mtime cache.

    Unchanged files are served directly from cache (metadata + token counts) without reading
    their Markdown bodies from disk. Returns (entries, token_stats_by_id, loaded_details_by_id).
    """
    cache = _load_disk_cache()
    visible = bmi.git_visible_files()
    entries: list[bmi.Entry] = []
    token_stats: dict[str, dict[str, object]] = {}
    loaded_details: dict[str, tuple[str, str]] = {}
    seen_ids: set[str] = set()
    dirty = False
    live_paths: set[str] = set()

    def _process_file(path: Path, is_session: bool) -> None:
        nonlocal dirty
        rel = path.relative_to(ROOT).as_posix()
        if path.is_symlink() or path.name.startswith((".", "_")):
            return
        if visible is not None and rel not in visible:
            return
        try:
            st = path.stat()
        except OSError:
            return
        live_paths.add(rel)
        cached = cache.get(rel)
        if (
            isinstance(cached, dict)
            and cached.get("mtime_ns") == st.st_mtime_ns
            and cached.get("size") == st.st_size
            and isinstance(cached.get("entry"), dict)
            and isinstance(cached.get("mc"), dict)
            and isinstance(cached.get("bc"), dict)
        ):
            try:
                entry = _entry_from_cache_dict(cached["entry"])  # type: ignore[arg-type]
                blen_val = int(cached.get("blen", 1))
                author_val = str(cached.get("author") or "unknown")
                if entry.id and entry.id not in seen_ids:
                    seen_ids.add(entry.id)
                    entries.append(entry)
                    token_stats[entry.id] = {
                        "mc": cached["mc"],
                        "bc": cached["bc"],
                        "blen": blen_val,
                        "author": author_val,
                    }
                return
            except (KeyError, TypeError, ValueError):
                pass

        # Cache miss: parse Markdown file from disk and refresh cache entry.
        try:
            raw = path.read_text(encoding="utf-8")
            fields, body = bmi.parse_frontmatter(raw)
        except (OSError, UnicodeDecodeError, ValueError):
            return

        body_stripped = body.strip()
        if is_session:
            sid = str(fields.get("id") or path.stem).strip()
            if not sid:
                return
            sdate = str(fields.get("date") or fields.get("created") or "").strip()
            author = str(fields.get("author") or "unknown").strip()
            entry = bmi.Entry(
                path=rel,
                id=sid,
                type="session",
                status="active",
                created=sdate,
                updated=str(fields.get("updated") or sdate).strip(),
                title=bmi.title_of(body, sid),
                summary=bmi.summary_of(body),
                recall_hint=str(fields.get("recall_hint") or "").strip(),
                projects=bmi.as_list(fields.get("projects")),
                people=bmi.as_list(fields.get("people")),
                tags=bmi.as_list(fields.get("tags")),
                links=bmi.as_list(fields.get("links")),
                contradicts=[],
                repos=[],
                supersedes=None,
                occurred=sdate or None,
            )
        else:
            entry_id = str(fields.get("id") or "").strip()
            if not entry_id:
                return
            entry_type = str(fields.get("type") or "").strip()
            status = str(fields.get("status") or "").strip()
            created = str(fields.get("created") or "").strip()
            updated = str(fields.get("updated") or created).strip()
            author = str(fields.get("author") or "unknown").strip()
            raw_ver = fields.get("verified")
            verified = str(raw_ver).strip() if raw_ver else None
            raw_rev = fields.get("review_after")
            review_after = str(raw_rev).strip() if raw_rev else None
            raw_occ = fields.get("occurred")
            occurred = str(raw_occ).strip() if raw_occ else None
            pin = str(fields.get("pin") or "").strip().lower() == "true"
            sup = fields.get("supersedes")
            entry = bmi.Entry(
                path=rel,
                id=entry_id,
                type=entry_type,
                status=status,
                created=created,
                updated=updated,
                title=bmi.title_of(body, entry_id),
                summary=bmi.summary_of(body),
                recall_hint=str(fields.get("recall_hint") or "").strip(),
                projects=bmi.as_list(fields.get("projects")),
                people=bmi.as_list(fields.get("people")),
                tags=bmi.as_list(fields.get("tags")),
                links=bmi.as_list(fields.get("links")),
                contradicts=bmi.as_list(fields.get("contradicts")),
                repos=bmi.as_list(fields.get("repos")),
                supersedes=str(sup) if sup else None,
                verified=verified if verified and bmi.valid_date(verified) else None,
                review_after=(
                    review_after
                    if review_after and (review_after == "never" or bmi.valid_date(review_after))
                    else None
                ),
                occurred=occurred if occurred and bmi.valid_occurred(occurred) else None,
                pin=pin,
            )

        mc = dict(Counter(tokenize_text(_meta_blob_for(entry))))
        b_toks = tokenize_text(body_stripped)
        bc = dict(Counter(b_toks))
        blen = max(1, len(b_toks))

        cache[rel] = {
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "author": author,
            "entry": _entry_to_cache_dict(entry),
            "mc": mc,
            "bc": bc,
            "blen": blen,
        }
        dirty = True
        if entry.id not in seen_ids:
            seen_ids.add(entry.id)
            entries.append(entry)
            token_stats[entry.id] = {"mc": mc, "bc": bc, "blen": blen, "author": author}
            loaded_details[entry.id] = (author, body_stripped)

    if not sessions_only:
        for dirname in bmi.CONTENT_DIRS:
            base = ROOT / dirname
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.md")):
                _process_file(path, is_session=False)

    if include_sessions or sessions_only:
        sess_base = ROOT / bmi.SESSIONS_DIR
        if sess_base.is_dir():
            since_ym = since[:7] if since and len(since) >= 7 else None
            until_ym = until[:7] if until and len(until) >= 7 else None
            for child in sorted(sess_base.iterdir()):
                if child.is_symlink() or child.name.startswith((".", "_")):
                    continue
                if child.is_dir():
                    # Prune out-of-window YYYY-MM session buckets before scanning files inside.
                    if bmi.YEAR_MONTH_RE.match(child.name):
                        if since_ym and child.name < since_ym:
                            continue
                        if until_ym and child.name > until_ym:
                            continue
                    for path in sorted(child.rglob("*.md")):
                        _process_file(path, is_session=True)
                elif child.is_file() and child.suffix == ".md":
                    _process_file(child, is_session=True)

    # Evict deleted paths from cache within the scanned scope only.
    if not (since or until):
        for stale_rel in list(cache.keys()):
            if stale_rel not in live_paths:
                is_sess_rel = stale_rel.startswith(f"{bmi.SESSIONS_DIR}/")
                if sessions_only and not is_sess_rel:
                    continue
                if not (include_sessions or sessions_only) and is_sess_rel:
                    continue
                del cache[stale_rel]
                dirty = True

    if dirty:
        _save_disk_cache(cache)

    return entries, token_stats, loaded_details


def load_session_entries(
    *, since: str | None = None, until: str | None = None
) -> tuple[list[bmi.Entry], dict[str, tuple[str, str]]]:
    """Load optional cold-archive session notes under `sessions/` (pruning out-of-window YYYY-MM dirs)."""
    all_entries, _, loaded_details = load_entries_with_cache(
        include_sessions=True, since=since, until=until
    )
    sessions = [e for e in all_entries if e.type == "session"]
    details = {
        e.id: loaded_details[e.id] if e.id in loaded_details else read_entry_detail(e)
        for e in sessions
    }
    return sessions, details


def _date_bounds(value: str) -> tuple[str, str]:
    """Convert YYYY-MM-DD or YYYY-MM into inclusive (low, high) YYYY-MM-DD bounds."""
    if len(value) == 7:
        return f"{value}-01", f"{value}-31"
    return value, value


def matches_date_window(entry: bmi.Entry, since: str | None, until: str | None) -> bool:
    if not since and not until:
        return True
    eff = bmi.effective_date(entry)
    if not eff:
        return False
    e_low, e_high = _date_bounds(eff)
    if since:
        s_low, _ = _date_bounds(since)
        if e_high < s_low:
            return False
    if until:
        _, u_high = _date_bounds(until)
        if e_low > u_high:
            return False
    return True


def extract_snippets(
    body: str,
    query_tokens: list[str],
    raw_terms: list[str],
    *,
    max_snippets: int = 2,
    max_chars: int = 160,
) -> tuple[list[str], bool]:
    """Pick the most relevant body lines matching query tokens or raw phrases.

    Redacts secret-like patterns on the full line BEFORE truncation so keys
    spanning the truncation boundary can never leak partially.
    """
    if not body or (not query_tokens and not raw_terms):
        return [], False
    qset = set(query_tokens)
    has_content_terms = any(t.lower() not in EN_STOPWORDS for t in raw_terms)
    raw_lowers: list[str] = []
    for t in raw_terms:
        tl = t.strip().lower()
        if not tl:
            continue
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in tl)
        if not has_cjk and len(tl) < 2:
            continue
        if has_content_terms and tl in EN_STOPWORDS:
            continue
        raw_lowers.append(tl)
    scored_lines: list[tuple[int, int, str, bool]] = []

    for idx, raw_line in enumerate(body.splitlines()):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("```") or line == "---":
            continue
        ll = line.lower()
        line_tokens = set(tokenize_text(line))
        tok_hits = len(qset & line_tokens)
        phrase_hits = sum(1 for rt in raw_lowers if rt in ll)
        score = tok_hits * 3 + phrase_hits * 4
        if score > 0:
            safe_line, had_secret = redact_secrets(re.sub(r"\s+", " ", line))
            if len(safe_line) > max_chars:
                safe_line = safe_line[:max_chars].rstrip() + "…"
            scored_lines.append((score, -idx, safe_line, had_secret))

    scored_lines.sort(reverse=True)
    picked: list[str] = []
    any_secret = False
    for _, _, text, had_s in scored_lines:
        if text not in picked:
            picked.append(text)
            any_secret = any_secret or had_s
        if len(picked) >= max_snippets:
            break
    return picked, any_secret


def score_entry_for_term(entry: bmi.Entry, body_lower: str, term_lower: str) -> int:
    if not term_lower:
        return 0
    score = 0
    id_lower = entry.id.lower()
    title_lower = entry.title.lower()
    if id_lower == term_lower:
        score += 120
    elif term_lower in id_lower:
        score += 45

    if term_lower in {p.lower() for p in entry.projects} or term_lower in {
        p.lower() for p in entry.people
    }:
        score += 70

    if term_lower in title_lower:
        score += 45
    if term_lower in entry.recall_hint.lower():
        score += 35
    if any(term_lower in t.lower() for t in entry.tags):
        score += 35
    if any(term_lower in r.lower() for r in entry.repos):
        score += 35
    if term_lower in entry.summary.lower():
        score += 25
    if not score and term_lower in body_lower:
        score += 10
    return score


def _term_needs_raw_body_scan(term_lower: str) -> bool:
    """Return True when a query term cannot be verified solely from cached BM25 tokens."""
    if not term_lower:
        return False
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in term_lower)
    if has_cjk:
        # Pure 2-char CJK bigrams are directly in token cache; 1-char, 3+ char, or mixed CJK+ASCII terms scan raw body.
        return not (len(term_lower) == 2 and all("\u4e00" <= ch <= "\u9fff" for ch in term_lower))
    # Pure ASCII word/hyphen terms can be substring-matched against cached tokens; anything else scans raw body.
    return not bool(re.fullmatch(r"[a-z0-9-]+", term_lower))


def _compute_bm25_scores(
    pool: list[bmi.Entry],
    details: dict[str, tuple[str, str]],
    clean_terms: list[str],
    query_tokens: list[str],
    *,
    token_stats: dict[str, dict[str, object]] | None = None,
) -> tuple[dict[str, float], list[str]]:
    """Score candidate entries via BM25 + field weighting + exact-phrase bonuses."""
    if not pool:
        return {}, []

    meta_counts: dict[str, dict[str, int]] = {}
    body_counts: dict[str, dict[str, int]] = {}
    body_lens: dict[str, int] = {}
    body_lowers: dict[str, str] = {}
    df: Counter[str] = Counter()

    has_non_stop = any(t.lower() not in EN_STOPWORDS for t in clean_terms)
    active_raw_terms = [
        t.lower() for t in clean_terms if not (has_non_stop and t.lower() in EN_STOPWORDS)
    ]
    need_body_scan = any(_term_needs_raw_body_scan(t) for t in active_raw_terms)

    for entry in pool:
        eid = entry.id
        if token_stats is not None and eid in token_stats:
            ts = token_stats[eid]
            mc = ts["mc"]  # type: ignore[assignment]
            bc = ts["bc"]  # type: ignore[assignment]
            blen = int(ts["blen"])
            if need_body_scan:
                if eid not in details:
                    details[eid] = read_entry_detail(entry)
                body_lowers[eid] = details[eid][1].lower()
            else:
                body_lowers[eid] = ""
        else:
            if eid not in details:
                details[eid] = read_entry_detail(entry)
            _, body = details[eid]
            body_lowers[eid] = body.lower()
            m_toks = tokenize_text(_meta_blob_for(entry))
            b_toks = tokenize_text(body)
            mc = dict(Counter(m_toks))
            bc = dict(Counter(b_toks))
            blen = max(1, len(b_toks))

        meta_counts[eid] = mc  # type: ignore[assignment]
        body_counts[eid] = bc  # type: ignore[assignment]
        body_lens[eid] = blen
        for tok in set(mc.keys()) | set(bc.keys()):  # type: ignore[union-attr]
            df[tok] += 1

    n_docs = len(pool)
    avgdl = sum(body_lens.values()) / max(1, n_docs)

    scores: dict[str, float] = {}
    pinned: list[str] = []
    entry_map = {e.id: e for e in pool}

    # Exact ID matches always pin first; multi-term queries rank by combined BM25 + phrase score
    # while skipping English stopwords whenever content terms exist.
    single_term_query = len(clean_terms) == 1
    for tl in active_raw_terms:
        phrase_hits: dict[str, int] = {}
        term_norm = stem_en(tl) if tl.isascii() and tl.isalpha() else tl
        for entry in pool:
            eid = entry.id
            s = score_entry_for_term(entry, body_lowers[eid], tl)
            if not s and not need_body_scan:
                bc = body_counts[eid]
                if tl in bc or term_norm in bc or any(tl in k or term_norm in k for k in bc):
                    s = 10
            if s > 0:
                phrase_hits[eid] = s
                scores[eid] = scores.get(eid, 0.0) + float(s) * 0.6
                if entry.id.lower() == tl and eid not in pinned:
                    pinned.append(eid)
        if single_term_query and phrase_hits:
            best_id = max(
                phrase_hits,
                key=lambda eid: (phrase_hits[eid], entry_map[eid].updated, eid),
            )
            if best_id not in pinned:
                pinned.append(best_id)

    # BM25 scoring over normalized tokens (handles plurals, tenses, and CJK bigrams).
    if query_tokens:
        for entry in pool:
            eid = entry.id
            mc = meta_counts[eid]
            bc = body_counts[eid]
            dl = body_lens[eid]
            matched_distinct = 0
            bm25_sum = 0.0
            for qtok in query_tokens:
                doc_freq = df.get(qtok, 0)
                if doc_freq == 0:
                    continue
                tf_m = mc.get(qtok, 0)
                tf_b = bc.get(qtok, 0)
                if tf_m == 0 and tf_b == 0:
                    continue
                matched_distinct += 1
                idf = math.log((n_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0)
                if tf_b > 0:
                    denom = tf_b + BM25_K1 * (1.0 - BM25_B + BM25_B * (dl / max(1.0, avgdl)))
                    bm25_sum += idf * ((tf_b * (BM25_K1 + 1.0)) / denom) * 14.0
                if tf_m > 0:
                    # Metadata hits (title/tags/recall_hint/anchors) carry stronger precision weight.
                    bm25_sum += idf * (1.0 + math.log(1.0 + tf_m)) * 22.0

            if matched_distinct > 0:
                coverage_bonus = 25.0 * (matched_distinct - 1) if len(query_tokens) >= 2 else 0.0
                scores[eid] = scores.get(eid, 0.0) + bm25_sum + coverage_bonus

    return scores, pinned


def format_relations(entry: bmi.Entry, by_id: dict[str, bmi.Entry]) -> list[str]:
    rel_lines: list[str] = []
    contradict_ids = list(entry.contradicts)
    for other in by_id.values():
        if entry.id in other.contradicts and other.id not in contradict_ids:
            contradict_ids.append(other.id)
    for cid in contradict_ids:
        target = by_id.get(cid)
        desc = f"{cid} ({target.status}: {target.summary})" if target else cid
        rel_lines.append(f"  ! contradicts: {desc}")

    if entry.supersedes:
        target = by_id.get(entry.supersedes)
        desc = f"{entry.supersedes} ({target.status}: {target.summary})" if target else entry.supersedes
        rel_lines.append(f"  - supersedes: {desc}")
    superseded_by = [other for other in by_id.values() if other.supersedes == entry.id]
    for newer in superseded_by:
        rel_lines.append(f"  ! superseded by: {newer.id} ({newer.status}: {newer.summary})")

    if entry.links:
        linked_parts = []
        for lid in entry.links:
            target = by_id.get(lid)
            if target:
                badge = f", {target.status}" if target.status != "active" else ""
                linked_parts.append(f"{lid}({target.title}{badge})")
            else:
                linked_parts.append(lid)
        rel_lines.append(f"  - links: {', '.join(linked_parts)}")
    return rel_lines


def _parse_filter_types(raw_types: list[str] | None) -> set[str]:
    result: set[str] = set()
    if not raw_types:
        return result
    for raw in raw_types:
        for part in raw.split(","):
            t = part.strip().lower()
            if t:
                result.add(t)
    return result


def _find_cold_session_hint(
    clean_terms: list[str],
    query_tokens: list[str],
    *,
    project_filter: str | None = None,
    person_filter: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> tuple[int, bmi.Entry] | None:
    """Return `(hit_count, top_session_entry)` when cold-archive `sessions/` match a query."""
    if not clean_terms:
        return None
    if not (ROOT / bmi.SESSIONS_DIR).is_dir():
        return None
    sess_entries, sess_stats_map, sess_details = load_entries_with_cache(
        sessions_only=True,
        since=since,
        until=until,
    )
    if not sess_entries:
        return None
    proj_lower = project_filter.strip().lower() if project_filter else ""
    person_lower = person_filter.strip().lower() if person_filter else ""
    pool: list[bmi.Entry] = []
    for entry in sess_entries:
        if not entry.id:
            continue
        if proj_lower and proj_lower not in {p.lower() for p in entry.projects}:
            continue
        if person_lower and person_lower not in {p.lower() for p in entry.people}:
            continue
        if not matches_date_window(entry, since, until):
            continue
        pool.append(entry)
    if not pool:
        return None
    scores, pinned = _compute_bm25_scores(
        pool,
        sess_details,
        clean_terms,
        query_tokens,
        token_stats=sess_stats_map,
    )
    if not scores:
        return None
    by_id = {e.id: e for e in pool}
    ranked = sorted(
        scores,
        key=lambda eid: (scores[eid], bmi.effective_date(by_id[eid]), by_id[eid].updated, eid),
        reverse=True,
    )
    top_id = pinned[0] if pinned and pinned[0] in by_id else ranked[0]
    return len(scores), by_id[top_id]


def _print_cold_session_hint(
    clean_terms: list[str],
    query_tokens: list[str],
    *,
    project_filter: str | None = None,
    person_filter: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> bool:
    """Print a 1-line cold-archive hint when `sessions/` match; returns whether secrets were redacted."""
    sess_hint = _find_cold_session_hint(
        clean_terms,
        query_tokens,
        project_filter=project_filter,
        person_filter=person_filter,
        since=since,
        until=until,
    )
    if sess_hint is None:
        return False
    hit_count, top_sess = sess_hint
    safe_top_sum, had_s = redact_secrets(top_sess.summary)
    print(
        f"Tip: {hit_count} matching cold-archive session note(s) in `sessions/` "
        f"(top: `{top_sess.id}` — {safe_top_sum}); pass `--include-sessions` to search."
    )
    return had_s


def run_query(
    terms: list[str],
    include_all: bool = False,
    force_sync: bool = False,
    *,
    types_filter: list[str] | None = None,
    project_filter: str | None = None,
    person_filter: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    expand_limit: int = L2_EXPAND_LIMIT,
    show_snippets: bool = False,
    timeline: bool = False,
    include_sessions: bool = False,
) -> int:
    clean_terms = [t.strip() for t in terms if t.strip()]
    wanted_types = _parse_filter_types(types_filter)
    allowed_types = bmi.TYPES | {"session"}
    bad_types = wanted_types - allowed_types
    if bad_types:
        print(
            f"error: unknown --type value(s): {', '.join(sorted(bad_types))} "
            f"(expected subset of {sorted(allowed_types)})",
            file=sys.stderr,
        )
        return 2
    if "session" in wanted_types:
        include_sessions = True
    if since and not bmi.valid_occurred(since):
        print(f"error: --since must be YYYY-MM-DD or YYYY-MM; got `{since}`", file=sys.stderr)
        return 2
    if until and not bmi.valid_occurred(until):
        print(f"error: --until must be YYYY-MM-DD or YYYY-MM; got `{until}`", file=sys.stderr)
        return 2
    if limit is not None and limit <= 0:
        print("error: --limit must be a positive integer", file=sys.stderr)
        return 2
    if expand_limit < 0:
        print("error: --expand must be a non-negative integer", file=sys.stderr)
        return 2

    has_filters = any([wanted_types, project_filter, person_filter, since, until, timeline])
    if not clean_terms and not has_filters:
        print(
            "usage: memory-ctx.sh query [term...] [--type T] [--project P] [--since DATE] [--timeline]",
            file=sys.stderr,
        )
        return 2

    sync_line = sync_status(force=force_sync)
    entries, token_stats, details = load_entries_with_cache(
        include_sessions=include_sessions,
        since=since,
        until=until,
    )
    by_id = {e.id: e for e in entries if e.id}
    by_id_lower = {e.id.lower(): e for e in entries if e.id}

    pool = [e for e in entries if e.id and (include_all or e.status == "active")]

    # Apply structural & date-window filters BEFORE reading any raw bodies from disk.
    proj_lower = project_filter.strip().lower() if project_filter else ""
    person_lower = person_filter.strip().lower() if person_filter else ""
    filtered_pool: list[bmi.Entry] = []
    for entry in pool:
        if wanted_types and entry.type not in wanted_types:
            continue
        if proj_lower and proj_lower not in {p.lower() for p in entry.projects}:
            continue
        if person_lower and person_lower not in {p.lower() for p in entry.people} and entry.id.lower() != person_lower:
            continue
        if not matches_date_window(entry, since, until):
            continue
        filtered_pool.append(entry)

    query_tokens = extract_query_tokens(clean_terms)
    filter_parts: list[str] = []
    if wanted_types:
        filter_parts.append(f"type={','.join(sorted(wanted_types))}")
    if project_filter:
        filter_parts.append(f"project={project_filter}")
    if person_filter:
        filter_parts.append(f"person={person_filter}")
    if since or until:
        filter_parts.append(f"date={since or '*'}..{until or '*'}")
    if timeline:
        filter_parts.append("timeline")
    if include_sessions:
        filter_parts.append("+sessions")
    q_label = " ".join(clean_terms) if clean_terms else "(filter-only)"
    f_suffix = f" [{' | '.join(filter_parts)}]" if filter_parts else ""
    print(f"[MEMORY {sync_line}] Query: {q_label}{f_suffix}")

    inactive_exact: list[bmi.Entry] = []
    if not include_all:
        for raw_term in clean_terms:
            hit_inactive = by_id_lower.get(raw_term.lower())
            if hit_inactive and hit_inactive.status != "active" and hit_inactive not in inactive_exact:
                inactive_exact.append(hit_inactive)

    entry_map = {e.id: e for e in filtered_pool}
    if clean_terms:
        total_scores, pinned = _compute_bm25_scores(
            filtered_pool,
            details,
            clean_terms,
            query_tokens,
            token_stats=token_stats,
        )
        ranked_ids = sorted(
            total_scores,
            key=lambda eid: (
                total_scores[eid],
                bmi.effective_date(entry_map[eid]),
                entry_map[eid].updated,
                eid,
            ),
            reverse=True,
        )
        ordered_ids = [eid for eid in pinned if eid in entry_map and eid in total_scores] + [
            eid for eid in ranked_ids if eid not in pinned
        ]
    else:
        ordered_ids = [
            e.id
            for e in sorted(
                filtered_pool,
                key=lambda item: (bmi.effective_date(item), item.updated, item.id),
                reverse=True,
            )
        ]

    if not ordered_ids:
        if inactive_exact:
            for item in inactive_exact:
                print(
                    f"Note: `{item.id}` is `{item.status}` ({item.summary}); pass `--all` to expand historical records."
                )
            return 0
        print(
            "No matching durable memory found (do not invent facts; pass `--all` to include superseded/archived history)."
        )
        if not include_sessions:
            sess_stats = bmi.collect_session_archive_stats()
            if sess_stats["files"] > 0:
                print(
                    f"Tip: {sess_stats['files']} cold-archive session note(s) exist under `sessions/`; "
                    "re-run with `--include-sessions` to search past assistant outputs."
                )
        return 0

    secret_warned = False

    if timeline:
        # Chronological ascending timeline view (effective_date: occurred or created).
        effective_limit = limit if limit is not None else TIMELINE_DEFAULT_LIMIT
        chron_ids = sorted(
            ordered_ids,
            key=lambda eid: (bmi.effective_date(entry_map[eid]), entry_map[eid].created, eid),
        )
        shown_ids = chron_ids[:effective_limit]
        for eid in shown_ids:
            entry = entry_map[eid]
            eff = bmi.effective_date(entry) or "unknown-date"
            date_note = (
                f"{eff} (recorded:{entry.created})"
                if entry.occurred and entry.created and entry.occurred != entry.created
                else eff
            )
            badge = "session / cold-archive" if entry.type == "session" else f"{entry.type}, {entry.status}"
            safe_sum, had_s = redact_secrets(entry.summary)
            secret_warned = secret_warned or had_s
            print(f"- [{date_note}] {entry.id} ({badge}) `{entry.path}` — {safe_sum}")
            if clean_terms:
                if eid not in details:
                    details[eid] = read_entry_detail(entry)
                _, body = details[eid]
                snips, had_sn = extract_snippets(body, query_tokens, clean_terms, max_snippets=2)
                secret_warned = secret_warned or had_sn
                for safe_snip in snips:
                    print(f"    | {safe_snip}")
        if len(chron_ids) > len(shown_ids):
            print(
                f"({len(chron_ids)} total match(es), showing earliest {len(shown_ids)}; pass `--limit N` for more)"
            )
        else:
            print(f"({len(chron_ids)} total match(es) in chronological order)")
        if not include_sessions and clean_terms and not wanted_types:
            secret_warned = secret_warned or _print_cold_session_hint(
                clean_terms,
                query_tokens,
                project_filter=project_filter,
                person_filter=person_filter,
                since=since,
                until=until,
            )
        if secret_warned:
            print("warning: secret-like string detected and redacted; inspect and clean the source file.", file=sys.stderr)
        return 0

    exact_ids = {t.lower() for t in clean_terms}
    if len(ordered_ids) <= expand_limit:
        expand_ids = ordered_ids
    else:
        expand_ids = [eid for eid in ordered_ids if eid.lower() in exact_ids][:expand_limit]
        # When a keyword search has >expand_limit hits, still expand Top-1 to avoid an extra round-trip.
        if not expand_ids and expand_limit > 0 and clean_terms and ordered_ids:
            expand_ids = [ordered_ids[0]]

    if expand_ids:
        for idx, eid in enumerate(expand_ids):
            entry = entry_map[eid]
            if eid not in details:
                details[eid] = read_entry_detail(entry)
            author, body = details[eid]
            safe_body, had_secret = redact_secrets(body)
            secret_warned = secret_warned or had_secret
            if idx > 0:
                print("")
            occ_part = f" / occurred:{entry.occurred}" if entry.occurred and entry.type != "session" else ""
            type_badge = "session / cold-archive" if entry.type == "session" else f"{entry.type} / {entry.status}"
            print(
                f"=== [{entry.id}] ({type_badge}{occ_part} / updated:{entry.updated} / author:{author}) `{entry.path}` ==="
            )
            print(safe_body)
            if entry.type != "session":
                for rline in format_relations(entry, by_id):
                    safe_r, had_s = redact_secrets(rline)
                    secret_warned = secret_warned or had_s
                    print(safe_r)

    remaining = [eid for eid in ordered_ids if eid not in expand_ids]
    if remaining:
        if expand_ids:
            print("\n--- Additional candidates (L1 summaries) ---")
        list_limit = limit if limit is not None else L1_LIST_LIMIT
        shown = remaining[:list_limit]
        for eid in shown:
            entry = entry_map[eid]
            safe_sum, had_s = redact_secrets(entry.summary)
            secret_warned = secret_warned or had_s
            has_conflict = entry.type != "session" and (
                bool(entry.contradicts)
                or any(entry.id in other.contradicts for other in by_id.values())
            )
            conflict_flag = " [!has-contradiction]" if has_conflict else ""
            occ_str = f", occurred:{entry.occurred}" if entry.occurred and entry.type != "session" else ""
            badge = "session, cold-archive" if entry.type == "session" else f"{entry.type}, {entry.status}"
            print(
                f"- {entry.id} [{badge}{occ_str}, updated:{entry.updated}] `{entry.path}`{conflict_flag} — {safe_sum}"
            )
            if clean_terms:
                if eid not in details:
                    details[eid] = read_entry_detail(entry)
                _, body = details[eid]
                max_sn = 2 if show_snippets else 1
                snips, had_sn = extract_snippets(body, query_tokens, clean_terms, max_snippets=max_sn)
                secret_warned = secret_warned or had_sn
                sum_lower = entry.summary.lower()
                for safe_snip in snips:
                    if not show_snippets and safe_snip.lower()[:40] in sum_lower:
                        continue
                    print(f"    | {safe_snip}")
        print(
            f"({len(ordered_ids)} total match(es); expand a specific entry with: memory-ctx.sh query <exact-id>, "
            "or pass `--limit N` / `--timeline`)"
        )

    for item in inactive_exact:
        print(f"Note: exact match `{item.id}` is `{item.status}`; pass `--all` to expand its body.")

    if not include_sessions and clean_terms and not wanted_types:
        secret_warned = secret_warned or _print_cold_session_hint(
            clean_terms,
            query_tokens,
            project_filter=project_filter,
            person_filter=person_filter,
            since=since,
            until=until,
        )

    if secret_warned:
        print("warning: secret-like string detected and redacted; inspect and clean the source file.", file=sys.stderr)
    return 0


def run_stats(as_json: bool = False, force_sync: bool = False) -> int:
    """Print read-only repository size, L0 budget, cold-archive, and scan latency stats."""
    t0 = time.monotonic()
    sync_line = sync_status(force=force_sync)
    errors: list[str] = []
    warnings: list[str] = []
    entries = bmi.load_entries(errors, warnings)
    bmi.validate_relations(entries, errors, warnings)
    if errors:
        print(f"[MEMORY {sync_line}] error: validation failed; cannot compute stats:", file=sys.stderr)
        for err in errors[:5]:
            print(f"  - {err}", file=sys.stderr)
        return 2
    stats = bmi.collect_stats(entries)
    stats["scan_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
    stats["sync"] = sync_line
    if as_json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(f"[MEMORY {sync_line}] Repository stats ({stats['scan_ms']} ms)")
        print(bmi.format_stats_report(stats))
    return 0


def run_stale(limit: int | None = None, as_of: str | None = None, force_sync: bool = False) -> int:
    """Read-only stale memory audit: sync first, then reuse the indexer's 5-tier check."""
    if limit is not None and limit <= 0:
        print("error: --limit must be a positive integer", file=sys.stderr)
        return 2
    ref_day: date | None = None
    if as_of is not None:
        if not bmi.valid_date(as_of):
            print(f"error: --as-of must be a valid YYYY-MM-DD date; got `{as_of}`", file=sys.stderr)
            return 2
        ref_day = date.fromisoformat(as_of)

    sync_line = sync_status(force=force_sync)
    errors: list[str] = []
    warnings: list[str] = []
    entries = bmi.load_entries(errors, warnings)
    bmi.validate_relations(entries, errors, warnings)
    if errors:
        print(f"[MEMORY {sync_line}] error: validation failed; cannot run stale audit:", file=sys.stderr)
        for err in errors[:5]:
            print(f"  - {err}", file=sys.stderr)
        return 2

    print(f"[MEMORY {sync_line}] Stale audit")
    report = bmi.format_stale_report(entries, today=ref_day, limit=limit)
    safe_report, had_secret = redact_secrets(report)
    print(safe_report)
    if had_secret:
        print("warning: secret-like string detected and redacted; inspect and clean the source file.", file=sys.stderr)
    return 0


def _redact_json_values(obj: object) -> tuple[object, bool]:
    """Recursively redact secrets inside string values before JSON serialization."""
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, list):
        out_list: list[object] = []
        any_sec = False
        for item in obj:
            red, had = _redact_json_values(item)
            out_list.append(red)
            any_sec = any_sec or had
        return out_list, any_sec
    if isinstance(obj, dict):
        out_dict: dict[object, object] = {}
        any_sec = False
        for k, v in obj.items():
            red, had = _redact_json_values(v)
            out_dict[k] = red
            any_sec = any_sec or had
        return out_dict, any_sec
    return obj, False


def find_duplicate_pairs(
    entries: list[bmi.Entry],
    token_stats: dict[str, dict[str, object]],
    *,
    threshold: float = HEALTH_DUP_THRESHOLD,
    limit: int = HEALTH_DEFAULT_LIMIT,
) -> list[dict[str, object]]:
    """Zero-model active duplicate detector for the PA Memory Gardener routine."""
    active = [e for e in entries if e.status == "active" and e.type != "project" and e.id]
    if len(active) < 2:
        return []

    stemmed_stops = EN_STOPWORDS | {stem_en(w) for w in EN_STOPWORDS}

    # Build lightweight inverted index over active metadata + title/summary tokens.
    doc_toks: dict[str, set[str]] = {}
    inv: dict[str, list[int]] = {}
    for idx, entry in enumerate(active):
        ts = token_stats.get(entry.id)
        if ts and isinstance(ts.get("mc"), dict):
            toks = set(ts["mc"].keys())  # type: ignore[union-attr]
        else:
            toks = set(tokenize_text(_meta_blob_for(entry), drop_stopwords=True))
        toks = {t for t in toks if t not in stemmed_stops and len(t) >= 2}
        doc_toks[entry.id] = toks
        for tok in toks:
            inv.setdefault(tok, []).append(idx)

    n_docs = len(active)
    pair_shared: dict[tuple[int, int], float] = {}
    for tok, posting in inv.items():
        if len(posting) < 2 or len(posting) > max(20, n_docs // 2):
            continue
        idf = math.log((n_docs - len(posting) + 0.5) / (len(posting) + 0.5) + 1.0)
        for i_pos in range(len(posting)):
            a = posting[i_pos]
            for j_pos in range(i_pos + 1, len(posting)):
                b = posting[j_pos]
                key = (a, b) if a < b else (b, a)
                pair_shared[key] = pair_shared.get(key, 0.0) + idf

    scored: list[tuple[float, bmi.Entry, bmi.Entry, list[str]]] = []
    for (i, j), idf_sum in pair_shared.items():
        ea = active[i]
        eb = active[j]
        # Skip pairs already linked, contradicting, or in a supersede relationship.
        if (
            eb.id in ea.links
            or ea.id in eb.links
            or eb.id in ea.contradicts
            or ea.id in eb.contradicts
            or ea.supersedes == eb.id
            or eb.supersedes == ea.id
        ):
            continue
        ta = doc_toks[ea.id]
        tb = doc_toks[eb.id]
        union_len = max(1, len(ta | tb))
        jaccard = len(ta & tb) / union_len
        score = idf_sum * 12.0 + jaccard * 60.0
        reasons: list[str] = []
        shared_p = sorted(set(ea.projects) & set(eb.projects))
        if shared_p:
            score += 12.0 * len(shared_p)
            reasons.append("project:" + ",".join(shared_p))
        shared_t = sorted({t.lower() for t in ea.tags} & {t.lower() for t in eb.tags})
        if shared_t:
            score += 8.0 * len(shared_t)
            reasons.append("tag:" + ",".join(shared_t[:3]))
        if ea.type == eb.type:
            score += 10.0
            reasons.append(f"same-type:{ea.type}")
        if score >= threshold:
            reasons.append(f"overlap:{round(jaccard * 100)}%")
            scored.append((round(score, 1), ea, eb, reasons))

    scored.sort(key=lambda item: (-item[0], item[1].id, item[2].id))
    return [
        {
            "score": sc,
            "a": {"id": ea.id, "type": ea.type, "path": ea.path, "updated": ea.updated, "summary": ea.summary},
            "b": {"id": eb.id, "type": eb.type, "path": eb.path, "updated": eb.updated, "summary": eb.summary},
            "reasons": reasons,
        }
        for sc, ea, eb, reasons in scored[:limit]
    ]


def run_health(
    *,
    limit: int = HEALTH_DEFAULT_LIMIT,
    dup_threshold: float = HEALTH_DUP_THRESHOLD,
    as_of: str | None = None,
    as_json: bool = False,
    force_sync: bool = False,
) -> int:
    """Unified read-only health probe for Personal Agent (PA) Memory Gardener routines."""
    if limit <= 0:
        print("error: --limit must be a positive integer", file=sys.stderr)
        return 2
    ref_day: date | None = None
    if as_of is not None:
        if not bmi.valid_date(as_of):
            print(f"error: --as-of must be a valid YYYY-MM-DD date; got `{as_of}`", file=sys.stderr)
            return 2
        ref_day = date.fromisoformat(as_of)

    t0 = time.monotonic()
    sync_line = sync_status(force=force_sync)
    val_errors: list[str] = []
    val_warnings: list[str] = []
    entries = bmi.load_entries(val_errors, val_warnings)
    bmi.validate_relations(entries, val_errors, val_warnings)
    if val_errors:
        print(f"[MEMORY {sync_line}] error: validation failed; cannot compute health:", file=sys.stderr)
        for err in val_errors[:5]:
            print(f"  - {err}", file=sys.stderr)
        return 2
    _, token_stats, _ = load_entries_with_cache(include_sessions=False)

    groups = bmi.project_groups(entries)
    stale_all = bmi.collect_stale(entries, today=ref_day)
    stale_items = [
        {
            "priority": h.priority,
            "label": h.label,
            "id": h.entry.id,
            "type": h.entry.type,
            "path": h.entry.path,
            "age_days": h.age_days,
            "last_touch": h.last_touch,
            "summary": h.entry.summary,
            "reasons": h.reasons,
        }
        for h in stale_all[:limit]
    ]
    dup_pairs = find_duplicate_pairs(entries, token_stats, threshold=dup_threshold, limit=limit)
    pin_overflows = bmi.pin_overflow_report(entries, groups)
    bloated_projects = [
        {
            "slug": slug,
            "active_count": sum(1 for m in members if m.status == "active"),
            "total_visible": sum(1 for m in members if m.status != "archived"),
        }
        for slug, members in sorted(groups.items())
        if sum(1 for m in members if m.status == "active") >= bmi.BLOAT_PROJECT_ACTIVE_THRESHOLD
    ]
    bloated_projects.sort(key=lambda x: (-int(x["active_count"]), str(x["slug"])))
    sess_stats = bmi.collect_session_archive_stats(today=ref_day)
    inbox_total, inbox_ready = pending_inbox_counts()
    sync_needs_attention = sync_line.startswith(("DIVERGED", "STALE", "AHEAD"))

    healthy = not any(
        [
            stale_all,
            dup_pairs,
            pin_overflows,
            bloated_projects,
            sess_stats["old_files"] > 0,
            inbox_total > 0,
            sync_needs_attention,
        ]
    )
    payload: dict[str, object] = {
        "healthy": healthy,
        "as_of": (ref_day or date.today()).isoformat(),
        "sync": sync_line,
        "sync_attention": sync_needs_attention,
        "inbox": {"total": inbox_total, "ready": inbox_ready},
        "stale_total": len(stale_all),
        "stale": stale_items,
        "duplicates": dup_pairs,
        "pin_overflow": pin_overflows,
        "bloated_projects": bloated_projects,
        "sessions_archive": sess_stats,
        "total_active": sum(1 for e in entries if e.status == "active"),
        "scan_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }

    if as_json:
        safe_payload, had_s = _redact_json_values(payload)
        print(json.dumps(safe_payload, ensure_ascii=False, indent=2))
        if had_s:
            print("warning: secret-like string detected and redacted.", file=sys.stderr)
        return 0

    if healthy:
        print(
            f"[MEMORY {sync_line}] HEALTHY — 0 action items "
            f"(active={payload['total_active']}, sessions={sess_stats['files']}, {payload['scan_ms']} ms)."
        )
        return 0

    lines = [
        f"[MEMORY {sync_line}] Health report (as of {payload['as_of']}, {payload['scan_ms']} ms):"
    ]
    if sync_needs_attention:
        lines.append(f"- Sync attention: {sync_line}")
    if inbox_total > 0:
        lines.append(
            f"- Inbox: {inbox_total} pending proposal(s) ({inbox_ready} verified & ready) — run `sh scripts/memory-inbox.sh list`"
        )
    if pin_overflows:
        for ov in pin_overflows:
            lines.append(
                f"- Pin overflow: `{ov['lane']}` has {ov['pinned_count']} pinned items (L0 cap {ov['limit']})"
            )
    if bloated_projects:
        for bp in bloated_projects[:limit]:
            lines.append(
                f"- Bloated project: `{bp['slug']}` has {bp['active_count']} active facts "
                f"(threshold {bmi.BLOAT_PROJECT_ACTIVE_THRESHOLD}) — consider distilling old journals/decisions"
            )
    if stale_items:
        lines.append(f"- Stale memories ({len(stale_all)} total, showing top {len(stale_items)}):")
        for item in stale_items:
            lines.append(
                f"  * [{item['label']}] {item['id']} ({item['type']}, {item['age_days']}d idle) — {item['summary']}"
            )
    if dup_pairs:
        lines.append(f"- Similar active pairs (potential duplicates / supersede candidates, top {len(dup_pairs)}):")
        for pair in dup_pairs:
            a = pair["a"]  # type: ignore[index]
            b = pair["b"]  # type: ignore[index]
            reasons = ", ".join(pair["reasons"])  # type: ignore[arg-type]
            lines.append(f"  * {a['id']} <-> {b['id']} [score:{pair['score']}, {reasons}]")
            lines.append(f"    A: {a['summary']} | B: {b['summary']}")
    if sess_stats["old_files"] > 0:
        lines.append(
            f"- Cold archive: {sess_stats['old_files']} session note(s) older than {bmi.OLD_SESSION_DAYS}d "
            f"(total {sess_stats['files']} files, {sess_stats['bytes']} bytes) — promote gems or compact yearly"
        )
    lines.append("Next: confirm actions with user, then apply via `sh scripts/memory-write.sh batch --commit`.")
    safe_out, had_secret = redact_secrets("\n".join(lines))
    print(safe_out)
    if had_secret:
        print("warning: secret-like string detected and redacted.", file=sys.stderr)
    return 0


def run_hook(protocol: str, caller_pwd: str, force_sync: bool = False) -> int:
    """SessionStart Hook adapter: read host payload from stdin and emit matching JSON."""
    try:
        raw_stdin = ""
        if not sys.stdin.isatty():
            raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}

        target_str = ""
        cwd_val = payload.get("cwd")
        ws_val = payload.get("workspacePaths") or payload.get("workspace_paths")
        if isinstance(cwd_val, str) and cwd_val.strip():
            target_str = cwd_val.strip()
        elif isinstance(ws_val, list) and ws_val and isinstance(ws_val[0], str) and ws_val[0].strip():
            target_str = ws_val[0].strip()
        else:
            target_str = caller_pwd or os.getcwd()

        proto = protocol.lower()
        if proto == "auto":
            if "hook_event_name" in payload and "hookEventName" not in payload:
                proto = "claude"
            else:
                proto = "agy"

        context_text = build_startup_context(
            Path(target_str), hook_mode=True, force_sync=force_sync
        )
        if proto == "claude":
            event_name = str(payload.get("hook_event_name") or "SessionStart")
            out = {
                "hookSpecificOutput": {
                    "hookEventName": event_name,
                    "additionalContext": context_text,
                }
            }
        else:
            out = {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": context_text,
                        }
                    }
                ]
            }
        print(json.dumps(out, ensure_ascii=False))
    except Exception:
        print("{}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)

    if args_list and args_list[0] == "query":
        q_parser = argparse.ArgumentParser(
            prog="memory-ctx.sh query",
            description="Progressive BM25 & timeline lookup against durable memory",
        )
        q_parser.add_argument("terms", nargs="*", help="Search terms or exact memory ID (optional with filters)")
        q_parser.add_argument("--all", action="store_true", help="Include superseded and archived records")
        q_parser.add_argument("--type", action="append", dest="types", help="Filter by type (repeatable or comma-separated)")
        q_parser.add_argument("--project", default=None, help="Filter by project slug")
        q_parser.add_argument("--person", default=None, help="Filter by person ID")
        q_parser.add_argument("--since", metavar="DATE", default=None, help="Lower event-date bound (YYYY-MM-DD or YYYY-MM)")
        q_parser.add_argument("--until", metavar="DATE", default=None, help="Upper event-date bound (YYYY-MM-DD or YYYY-MM)")
        q_parser.add_argument("--limit", type=int, default=None, help="Maximum L1/timeline rows to display")
        q_parser.add_argument("--expand", type=int, default=L2_EXPAND_LIMIT, help="Max auto-expanded L2 hits (default 3)")
        q_parser.add_argument("--snippets", action="store_true", help="Show matching context lines for L1 candidates")
        q_parser.add_argument("--timeline", action="store_true", help="Display matches in ascending event-date order")
        q_parser.add_argument(
            "--include-sessions",
            action="store_true",
            help="Also search optional cold-archive notes under sessions/",
        )
        q_parser.add_argument("--sync", action="store_true", help="Bypass cache and sync immediately")
        q_args = q_parser.parse_intermixed_args(args_list[1:])
        return run_query(
            q_args.terms,
            include_all=q_args.all,
            force_sync=q_args.sync,
            types_filter=q_args.types,
            project_filter=q_args.project,
            person_filter=q_args.person,
            since=q_args.since,
            until=q_args.until,
            limit=q_args.limit,
            expand_limit=q_args.expand,
            show_snippets=q_args.snippets,
            timeline=q_args.timeline,
            include_sessions=q_args.include_sessions,
        )

    if args_list and args_list[0] == "stats":
        st_parser = argparse.ArgumentParser(
            prog="memory-ctx.sh stats",
            description="Read-only repository size, L0 budget, and cold-archive stats",
        )
        st_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
        st_parser.add_argument("--sync", action="store_true", help="Bypass cache and sync immediately")
        st_args = st_parser.parse_args(args_list[1:])
        return run_stats(as_json=st_args.json, force_sync=st_args.sync)

    if args_list and args_list[0] == "stale":
        s_parser = argparse.ArgumentParser(
            prog="memory-ctx.sh stale",
            description="Read-only stale memory audit",
        )
        s_parser.add_argument("--limit", type=int, default=None, help="Maximum hits to display (e.g. --limit 5)")
        s_parser.add_argument("--as-of", dest="as_of", metavar="YYYY-MM-DD", default=None, help="Reference date")
        s_parser.add_argument("--sync", action="store_true", help="Bypass cache and sync immediately")
        s_args = s_parser.parse_args(args_list[1:])
        return run_stale(limit=s_args.limit, as_of=s_args.as_of, force_sync=s_args.sync)

    if args_list and args_list[0] == "health":
        h_parser = argparse.ArgumentParser(
            prog="memory-ctx.sh health",
            description="Unified read-only health probe for Personal Agent (PA) Memory Gardener routines",
        )
        h_parser.add_argument("--limit", type=int, default=HEALTH_DEFAULT_LIMIT, help="Max items per category (default 5)")
        h_parser.add_argument(
            "--dup-threshold",
            dest="dup_threshold",
            type=float,
            default=HEALTH_DUP_THRESHOLD,
            help="Minimum similarity score for duplicate pairs (default 55.0)",
        )
        h_parser.add_argument("--as-of", dest="as_of", metavar="YYYY-MM-DD", default=None, help="Reference date")
        h_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
        h_parser.add_argument("--sync", action="store_true", help="Bypass cache and sync immediately")
        h_args = h_parser.parse_args(args_list[1:])
        return run_health(
            limit=h_args.limit,
            dup_threshold=h_args.dup_threshold,
            as_of=h_args.as_of,
            as_json=h_args.json,
            force_sync=h_args.sync,
        )

    parser = argparse.ArgumentParser(
        prog="memory-ctx.sh",
        description="One-step project memory startup context and SessionStart Hook adapter",
    )
    parser.add_argument("target", nargs="?", default=None, help="Target project directory (default: current directory)")
    parser.add_argument("--cwd", dest="cwd_opt", default=None, help="Explicit target project directory")
    parser.add_argument("--caller-pwd", dest="caller_pwd", default="", help="Caller working directory passed by wrapper")
    parser.add_argument("--sync", action="store_true", help="Bypass cache and run memory-sync.sh")
    parser.add_argument(
        "--hook",
        nargs="?",
        const="auto",
        choices=("auto", "agy", "antigravity", "claude"),
        help="Hook mode: read stdin payload and emit JSON (auto detects Antigravity vs Claude Code)",
    )
    args = parser.parse_args(args_list)

    fallback_dir = args.caller_pwd or os.getcwd()
    if args.hook is not None:
        proto = "agy" if args.hook == "antigravity" else args.hook
        return run_hook(proto, caller_pwd=fallback_dir, force_sync=args.sync)

    chosen = args.cwd_opt or args.target or fallback_dir
    print(build_startup_context(Path(chosen), hook_mode=False, force_sync=args.sync))
    return 0


if __name__ == "__main__":
    sys.exit(main())
