#!/usr/bin/env python3
"""Lightweight startup context, progressive keyword query, stale audit, and Hook adapter.

Usage:
  python3 scripts/memory_ctx.py [project-dir] [--sync]
  python3 scripts/memory_ctx.py query <term...> [--all] [--sync]
  python3 scripts/memory_ctx.py stale [--limit N] [--as-of YYYY-MM-DD] [--sync]
  python3 scripts/memory_ctx.py --hook [auto|agy|claude] [--caller-pwd <dir>]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import build_memory_index as bmi

ROOT = bmi.ROOT
SYNC_TTL_SECONDS = 900      # Cache clean sync status for 15 minutes
OFFLINE_TTL_SECONDS = 60    # Short cache for offline status so recovery is fast
SYNC_TIMEOUT_SECONDS = 4
L2_EXPAND_LIMIT = 3
L1_LIST_LIMIT = 8
MAX_NON_GIT_ANCESTORS = 8

SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
REL_PARENT_LINK_RE = re.compile(r"\]\(\.\./")
TOKEN_SPLIT_RE = re.compile(r"[\s()（）/|,，、;；:：]+")
STOP_ANCESTOR_NAMES = {"", "users", "home", "volumes", "tmp", "var", "private", "opt"}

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

    pending_total, pending_ready = pending_inbox_counts()
    if pending_total > 0:
        out.append(
            f"Note: {pending_total} pending proposal(s) in local inbox/ ({pending_ready} verified & ready); "
            "run `sh scripts/memory-inbox.sh list` to review and consolidate."
        )

    if slug and slug != "__self__" and slug in groups:
        rel = bmi.PROJECT_PAGE.format(slug=slug)
        raw_proj = bmi.project_page_block(rel, slug, groups[slug], persons).strip()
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


def run_query(terms: list[str], include_all: bool = False, force_sync: bool = False) -> int:
    clean_terms = [t.strip() for t in terms if t.strip()]
    if not clean_terms:
        print("usage: memory-ctx.sh query <term...>", file=sys.stderr)
        return 2

    sync_line = sync_status(force=force_sync)
    errors: list[str] = []
    warnings: list[str] = []
    entries = bmi.load_entries(errors, warnings)
    by_id = {e.id: e for e in entries if e.id}
    by_id_lower = {e.id.lower(): e for e in entries if e.id}

    pool = [e for e in entries if e.id and (include_all or e.status == "active")]
    details: dict[str, tuple[str, str]] = {}
    body_lowers: dict[str, str] = {}
    for entry in pool:
        author, body = read_entry_detail(entry)
        details[entry.id] = (author, body)
        body_lowers[entry.id] = body.lower()

    total_scores: dict[str, int] = {}
    pinned: list[str] = []

    for raw_term in clean_terms:
        tl = raw_term.lower()
        phrase_hits: dict[str, int] = {}
        for entry in pool:
            s = score_entry_for_term(entry, body_lowers[entry.id], tl)
            if s > 0:
                phrase_hits[entry.id] = s

        if phrase_hits:
            for eid, s in phrase_hits.items():
                total_scores[eid] = total_scores.get(eid, 0) + s
            best_id = max(
                phrase_hits,
                key=lambda eid: (phrase_hits[eid], by_id[eid].updated, eid),
            )
            if best_id not in pinned:
                pinned.append(best_id)
            continue

        # Fall back to subtoken scoring for compound phrases (e.g. "sample-app auth").
        subtokens = split_subtokens(raw_term)
        if len(subtokens) <= 1 and subtokens:
            sub_tl = subtokens[0]
            if sub_tl != tl:
                for entry in pool:
                    s = score_entry_for_term(entry, body_lowers[entry.id], sub_tl)
                    if s > 0:
                        total_scores[entry.id] = total_scores.get(entry.id, 0) + s
            continue

        sub_scores: dict[str, int] = {}
        sub_counts: dict[str, int] = {}
        best_per_sub: dict[str, str] = {}
        for sub in subtokens:
            best_sub_tuple: tuple[int, str, str] | None = None
            for entry in pool:
                s = score_entry_for_term(entry, body_lowers[entry.id], sub)
                if s > 0:
                    sub_scores[entry.id] = sub_scores.get(entry.id, 0) + s
                    sub_counts[entry.id] = sub_counts.get(entry.id, 0) + 1
                    cand = (s, entry.updated, entry.id)
                    if best_sub_tuple is None or cand > best_sub_tuple:
                        best_sub_tuple = cand
            if best_sub_tuple is not None:
                best_per_sub[sub] = best_sub_tuple[2]

        if not sub_scores:
            continue

        max_matched = max(sub_counts.values())
        if max_matched >= 2:
            # Prefer records matching multiple subtokens to keep results focused.
            qualified = {eid for eid, cnt in sub_counts.items() if cnt >= 2}
            for eid in qualified:
                bonus = 50 * (sub_counts[eid] - 1)
                total_scores[eid] = total_scores.get(eid, 0) + sub_scores[eid] + bonus
            best_id = max(
                qualified,
                key=lambda eid: (sub_counts[eid], sub_scores[eid], by_id[eid].updated, eid),
            )
            if best_id not in pinned:
                pinned.append(best_id)
        else:
            for eid, s in sub_scores.items():
                total_scores[eid] = total_scores.get(eid, 0) + s
            for sub in subtokens:
                bid = best_per_sub.get(sub)
                if bid and bid not in pinned:
                    pinned.append(bid)

    print(f"[MEMORY {sync_line}] Query: {' '.join(clean_terms)}")

    inactive_exact: list[bmi.Entry] = []
    if not include_all:
        for raw_term in clean_terms:
            hit_inactive = by_id_lower.get(raw_term.lower())
            if hit_inactive and hit_inactive.status != "active" and hit_inactive not in inactive_exact:
                inactive_exact.append(hit_inactive)

    if not total_scores:
        if inactive_exact:
            for item in inactive_exact:
                print(
                    f"Note: `{item.id}` is `{item.status}` ({item.summary}); pass `--all` to expand historical records."
                )
            return 0
        print("No matching durable memory found (do not invent facts; pass `--all` to include superseded/archived history).")
        return 0

    entry_map = {e.id: e for e in pool}
    ranked_ids = sorted(
        total_scores,
        key=lambda eid: (total_scores[eid], entry_map[eid].updated, entry_map[eid].created, eid),
        reverse=True,
    )
    ordered_ids = [eid for eid in pinned if eid in entry_map] + [
        eid for eid in ranked_ids if eid not in pinned
    ]

    exact_ids = {t.lower() for t in clean_terms}
    if len(ordered_ids) <= L2_EXPAND_LIMIT:
        expand_ids = ordered_ids
    else:
        expand_ids = [eid for eid in ordered_ids if eid.lower() in exact_ids][:L2_EXPAND_LIMIT]

    secret_warned = False
    if expand_ids:
        for idx, eid in enumerate(expand_ids):
            entry = entry_map[eid]
            author, body = details[eid]
            safe_body, had_secret = redact_secrets(body)
            secret_warned = secret_warned or had_secret
            if idx > 0:
                print("")
            print(
                f"=== [{entry.id}] ({entry.type} / {entry.status} / updated:{entry.updated} / author:{author}) `{entry.path}` ==="
            )
            print(safe_body)
            for rline in format_relations(entry, by_id):
                safe_r, had_s = redact_secrets(rline)
                secret_warned = secret_warned or had_s
                print(safe_r)

    remaining = [eid for eid in ordered_ids if eid not in expand_ids]
    if remaining:
        if expand_ids:
            print("\n--- Additional candidates (L1 summaries) ---")
        shown = remaining[:L1_LIST_LIMIT]
        for eid in shown:
            entry = entry_map[eid]
            safe_sum, had_s = redact_secrets(entry.summary)
            secret_warned = secret_warned or had_s
            has_conflict = bool(entry.contradicts) or any(
                entry.id in other.contradicts for other in by_id.values()
            )
            conflict_flag = " [!has-contradiction]" if has_conflict else ""
            print(
                f"- {entry.id} [{entry.type}, {entry.status}, updated:{entry.updated}] `{entry.path}`{conflict_flag} — {safe_sum}"
            )
        print(
            f"({len(ordered_ids)} total match(es); expand a specific entry with: memory-ctx.sh query <exact-id>)"
        )

    for item in inactive_exact:
        print(f"Note: exact match `{item.id}` is `{item.status}`; pass `--all` to expand its body.")

    if secret_warned:
        print("warning: secret-like string detected and redacted; inspect and clean the source file.", file=sys.stderr)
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
            description="Progressive keyword lookup against durable memory",
        )
        q_parser.add_argument("terms", nargs="+", help="Search terms or exact memory ID")
        q_parser.add_argument("--all", action="store_true", help="Include superseded and archived records")
        q_parser.add_argument("--sync", action="store_true", help="Bypass cache and sync immediately")
        q_args = q_parser.parse_intermixed_args(args_list[1:])
        return run_query(q_args.terms, include_all=q_args.all, force_sync=q_args.sync)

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
