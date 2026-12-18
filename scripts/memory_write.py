#!/usr/bin/env python3
"""Single-step atomic memory writer, duplicate/link advisor, and cold-archive session logger.

Collapses the multi-step manual shell workflow (sync -> ls/rg dedup -> draft YAML ->
mark superseded -> suggest links -> rebuild index -> locked commit) into one deterministic
standard-library CLI while preserving strict schema, secret, and lock safety.

Usage:
  python3 scripts/memory_write.py upsert --id <id> --type <type> --author <name> ...
  python3 scripts/memory_write.py batch [--input-file <path|->] [--commit -m "<msg>"]
  python3 scripts/memory_write.py archive <id> [--note "<reason>"] [--commit -m "<msg>"]
  python3 scripts/memory_write.py verify <id> [--date YYYY-MM-DD] [--review-after DATE|never|clear] [--commit -m "<msg>"]
  python3 scripts/memory_write.py session --slug <slug> --author <name> [--date YYYY-MM-DD] ...
  python3 scripts/memory_write.py rename-project <old-slug> <new-slug> [--commit -m "<msg>"]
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
import memory_commit as mcommit
import memory_ctx as mctx

ROOT = bmi.ROOT
DEFAULT_LOCK_TIMEOUT = mcommit.DEFAULT_LOCK_TIMEOUT
GENERIC_AUTHORS = {"ai", "assistant", "bot", "agent", "llm", "unknown", "model"}
TYPE_DIRS = {
    "profile": "profile",
    "person": "people",
    "decision": "decisions",
    "journal": "journal",
    "open-loop": "open-loops",
}
DUP_LIMIT = 3
SUGGEST_LIMIT = 3
STRICT_DUP_SCORE = 60.0


def normalize_single_line(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


def sanitize_scalar(value: str) -> str:
    """Format a scalar so build_memory_index.parse_frontmatter parses it cleanly."""
    cleaned = normalize_single_line(value)
    if not cleaned:
        return '""'
    needs_quote = (
        any(ch in cleaned for ch in (":", "#", "[", "]", "'", '"', ","))
        or cleaned.lower() in {"null", "~", "true", "false"}
    )
    if needs_quote:
        escaped = cleaned.replace('"', "'")
        return f'"{escaped}"'
    return cleaned


def format_inline_list(items: list[str]) -> str:
    if not items:
        return "[]"
    return "[" + ", ".join(sanitize_scalar(item) for item in items) + "]"


def split_csv_args(values: list[str] | None) -> list[str]:
    result: list[str] = []
    if not values:
        return result
    for raw in values:
        for part in raw.split(","):
            item = part.strip()
            if item and item not in result:
                result.append(item)
    return result


def check_no_secrets(full_text: str) -> None:
    if not full_text:
        return
    _, found = mctx.redact_secrets(full_text)
    if found:
        raise ValueError(
            "secret-like token detected (e.g. sk- / ghp_ / AKIA); refused to write. Redact and retry."
        )


def read_body_input(body: str | None, body_file: str | None, *, required: bool = True) -> str:
    if body_file:
        if body_file == "-":
            raw = sys.stdin.read()
        else:
            raw = Path(body_file).read_text(encoding="utf-8")
        text = raw.strip()
    elif body is not None:
        text = body.strip()
    else:
        if required:
            raise ValueError("provide content via --body or --body-file (`-` reads stdin)")
        return ""
    if required and not text:
        raise ValueError("body content cannot be empty")
    return text


def ensure_heading(body: str, title: str | None, fallback_id: str) -> str:
    """Ensure the body starts with a `# ` heading if `--title` was given or none exists."""
    stripped = body.strip()
    has_h1 = any(
        line.strip().startswith("# ") and not line.strip().startswith("##")
        for line in stripped.splitlines()
    )
    if has_h1:
        return stripped
    heading = normalize_single_line(title) if title else fallback_id
    return f"# {heading}\n\n{stripped}" if stripped else f"# {heading}"


def _assert_safe_repo_path(rel_parts: tuple[str, ...]) -> Path:
    """Reject any symlink along the path chain and ensure target stays under ROOT."""
    root_res = ROOT.resolve()
    cur = ROOT
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing to write through symbolic link: `{cur.relative_to(ROOT)}`")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_res):
        raise ValueError(f"target path escapes repository root: `{resolved}`")
    return resolved


def _infer_project_slugs(mtype: str, target_id: str, projects: list[str]) -> list[str]:
    """Infer a single project slug from `id` when `type=project` omits `projects`."""
    if mtype != "project" or projects or not bmi.ID_RE.match(target_id):
        return projects
    if target_id.startswith("project-"):
        stripped = target_id[len("project-") :]
        if stripped and bmi.ID_RE.match(stripped):
            return [stripped]
    return [target_id]


def target_path_for(mtype: str, target_id: str, projects: list[str]) -> Path:
    if mtype not in bmi.TYPES:
        raise ValueError(f"unsupported memory type: `{mtype}`")
    if not bmi.ID_RE.match(target_id):
        raise ValueError(f"invalid --id `{target_id}`; use lowercase letters, digits, and hyphens")
    if mtype == "project":
        if len(projects) != 1 or not bmi.ID_RE.match(projects[0]):
            raise ValueError("type=project requires a single valid project slug via --projects <slug>")
        rel_parts = ("projects", projects[0], f"{target_id}.md")
        base_dir = _assert_safe_repo_path(("projects", projects[0]))
    else:
        rel_parts = (TYPE_DIRS[mtype], f"{target_id}.md")
        base_dir = _assert_safe_repo_path((TYPE_DIRS[mtype],))
    dest = _assert_safe_repo_path(rel_parts)
    if not dest.is_relative_to(base_dir):
        raise ValueError(f"target path escapes content directory: `{dest}`")
    return dest


def session_path_for(session_date: str, slug: str) -> tuple[str, Path]:
    if not bmi.valid_date(session_date):
        raise ValueError(f"session date must be YYYY-MM-DD; got `{session_date}`")
    clean_slug = slug.strip().lower()
    if not bmi.ID_RE.match(clean_slug):
        raise ValueError(f"invalid session --slug `{slug}`; use lowercase letters, digits, and hyphens")
    ym = session_date[:7]
    sid = f"session-{session_date}-{clean_slug}"
    base_dir = _assert_safe_repo_path((bmi.SESSIONS_DIR, ym))
    dest = _assert_safe_repo_path((bmi.SESSIONS_DIR, ym, f"{sid}.md"))
    if not dest.is_relative_to(base_dir):
        raise ValueError(f"session path escapes sessions/: `{dest}`")
    return sid, dest


def render_memory_markdown(meta: dict[str, object], body: str) -> str:
    mtype = str(meta["type"])
    lines = [
        "---",
        f"id: {meta['id']}",
        f"type: {mtype}",
        f"status: {meta['status']}",
        f"created: {meta['created']}",
        f"updated: {meta['updated']}",
    ]
    if meta.get("occurred"):
        lines.append(f"occurred: {meta['occurred']}")
    if meta.get("verified"):
        lines.append(f"verified: {meta['verified']}")
    if meta.get("review_after"):
        lines.append(f"review_after: {sanitize_scalar(str(meta['review_after']))}")
    if meta.get("pin"):
        lines.append("pin: true")
    lines.append(f"author: {sanitize_scalar(str(meta['author']))}")

    for lk in ("tags", "projects", "people", "repos", "links", "contradicts"):
        items = meta.get(lk)
        if not isinstance(items, list):
            items = []
        if lk == "repos" and mtype != "project":
            continue
        if items:
            lines.append(f"{lk}: {format_inline_list([str(x) for x in items])}")

    if meta.get("supersedes"):
        lines.append(f"supersedes: {meta['supersedes']}")
    if meta.get("source"):
        lines.append(f"source: {sanitize_scalar(str(meta['source']))}")
    if meta.get("recall_hint"):
        lines.append(f"recall_hint: {sanitize_scalar(str(meta['recall_hint']))}")
    if meta.get("confirm_required") is True or (
        meta.get("confirm_required") is None and mtype in {"profile", "person"}
    ):
        lines.append("confirm_required: true")
    elif meta.get("confirm_required") is False:
        lines.append("confirm_required: false")

    lines.append("---")
    lines.append("")
    lines.append(body.strip())
    lines.append("")
    return "\n".join(lines)


def render_session_markdown(
    *,
    sid: str,
    session_date: str,
    author: str,
    title: str,
    body: str,
    projects: list[str],
    tags: list[str],
    people: list[str] | None = None,
    recall_hint: str = "",
) -> str:
    lines = [
        "---",
        f"id: {sid}",
        "type: session",
        f"date: {session_date}",
        f"author: {sanitize_scalar(author)}",
    ]
    if projects:
        lines.append(f"projects: {format_inline_list(projects)}")
    if people:
        lines.append(f"people: {format_inline_list(people)}")
    if tags:
        lines.append(f"tags: {format_inline_list(tags)}")
    if recall_hint:
        lines.append(f"recall_hint: {sanitize_scalar(recall_hint)}")
    lines.append("---")
    lines.append("")
    lines.append(ensure_heading(body, title, sid))
    lines.append("")
    return "\n".join(lines)


def update_frontmatter_fields(
    raw_text: str, updates: dict[str, str | None]
) -> str:
    """Safely update or remove top-level scalar frontmatter keys without rewriting the rest."""
    match = bmi.FM_RE.match(raw_text)
    if not match:
        raise ValueError("target file lacks valid YAML frontmatter")
    fm_lines = match.group(1).splitlines()
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in fm_lines:
        matched_key = None
        for key in updates:
            if re.match(rf"^{re.escape(key)}\s*:", line):
                matched_key = key
                break
        if matched_key is not None:
            seen.add(matched_key)
            val = updates[matched_key]
            if val is not None:
                new_lines.append(f"{matched_key}: {val}")
        else:
            new_lines.append(line)
    for key, val in updates.items():
        if key not in seen and val is not None:
            new_lines.append(f"{key}: {val}")
    return "---\n" + "\n".join(new_lines) + "\n---\n" + raw_text[match.end() :]


def append_dated_update_bullet(base_body: str, note_line: str) -> str:
    """Insert a dated update bullet under `## Updates` (ignoring fenced code blocks)."""
    lines = base_body.strip().splitlines()
    in_fence = False
    updates_idx: int | None = None
    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and re.match(r"^##\s+Updates\s*$", stripped):
            updates_idx = idx
            break

    if updates_idx is None:
        return f"{base_body.strip()}\n\n## Updates\n\n{note_line}"

    # Find end of the `## Updates` section (before next top-level `## ` heading).
    in_fence = False
    insert_idx = len(lines)
    for idx in range(updates_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and re.match(r"^#{1,2}\s+", stripped):
            insert_idx = idx
            break

    # Trim blank lines directly before insert_idx so the bullet sits inside the list.
    pos = insert_idx
    while pos > updates_idx + 1 and not lines[pos - 1].strip():
        pos -= 1
    new_lines = lines[:pos] + [note_line] + lines[pos:]
    return "\n".join(new_lines)


def _merge_unique(existing: list[str], added: list[str]) -> list[str]:
    merged = list(existing)
    for item in added:
        if item not in merged:
            merged.append(item)
    return merged


def _missing_ancestors(target_dir: Path) -> list[Path]:
    """Return missing parent directories under ROOT in top-down creation order."""
    root_res = ROOT.resolve()
    missing: list[Path] = []
    cur = target_dir
    while cur != root_res and cur.is_relative_to(root_res) and not cur.exists():
        missing.append(cur)
        cur = cur.parent
    missing.reverse()
    return missing


def _record_backup(backups_map: dict[Path, str | None], path: Path) -> None:
    """Capture original pre-operation content only on the first touch of `path`."""
    if path not in backups_map:
        backups_map[path] = path.read_text(encoding="utf-8") if path.exists() else None


def _parse_json_str_list(raw: object, field: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return split_csv_args([raw])
    if isinstance(raw, list):
        parts: list[str] = []
        for idx, elem in enumerate(raw):
            if not isinstance(elem, str):
                raise ValueError(f"`{field}[{idx}]` must be a string")
            parts.append(elem)
        return split_csv_args(parts)
    raise ValueError(f"`{field}` must be a list of strings or a comma-separated string")


def _parse_json_str(obj: dict[str, object], key: str, *, default: str = "") -> str:
    if key not in obj or obj[key] is None:
        return default
    val = obj[key]
    if not isinstance(val, str):
        raise ValueError(f"`{key}` must be a string")
    cleaned = val.strip()
    return cleaned if cleaned else default


def _reject_unknown_keys(obj: dict[str, object], allowed: set[str], label: str) -> None:
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        raise ValueError(
            f"{label}: unknown key(s): {', '.join(unknown)} "
            "(use snake_case JSON keys; check `memory-write.sh batch` schema)"
        )


BATCH_TOP_KEYS = {
    "author",
    "date",
    "writes",
    "session",
    "commit",
    "message",
    "push",
    "all_memory",
    "no_index",
    "no_dup_check",
    "reject_similar",
}
BATCH_UPSERT_KEYS = {
    "op",
    "id",
    "type",
    "author",
    "created",
    "updated",
    "occurred",
    "verified",
    "review_after",
    "projects",
    "people",
    "tags",
    "repos",
    "links",
    "contradicts",
    "supersedes",
    "title",
    "body",
    "append_update",
    "update",
    "pin",
    "confirm_required",
    "status",
    "recall_hint",
    "source",
    "session_note",
    "session_slug",
    "session_date",
}
BATCH_ARCHIVE_KEYS = {"op", "id", "date", "note"}
BATCH_VERIFY_KEYS = {"op", "id", "date", "review_after"}
BATCH_SESSION_KEYS = {
    "op",
    "type",
    "id",
    "slug",
    "author",
    "date",
    "title",
    "body",
    "projects",
    "people",
    "tags",
    "recall_hint",
    "append",
}


def _parse_json_bool(obj: dict[str, object], key: str, *, default: bool | None = None) -> bool | None:
    if key not in obj or obj[key] is None:
        return default
    val = obj[key]
    if not isinstance(val, bool):
        raise ValueError(f"`{key}` must be a boolean")
    return val


def _rollback_files_and_index(
    backups: list[tuple[Path, str | None]],
    created_dirs: list[Path],
    touched_rels: list[str],
    *,
    restore_index: bool = False,
) -> None:
    """Restore modified/created files, clear Git staging for touched paths, and optionally rebuild index."""
    for path, original in reversed(backups):
        try:
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(original, encoding="utf-8")
        except OSError:
            pass
    for d in reversed(created_dirs):
        try:
            d.rmdir()
        except OSError:
            pass
    reset_paths = list(touched_rels)
    if restore_index:
        reset_paths.extend(["INDEX.md", "moc"])
    if reset_paths:
        subprocess.run(
            ["git", "reset", "-q", "HEAD", "--", *reset_paths],
            cwd=str(ROOT),
            capture_output=True,
            check=False,
        )
    if restore_index:
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "build_memory_index.py")],
            cwd=str(ROOT),
            capture_output=True,
            check=False,
        )


def find_similar_active(
    target_id: str,
    mtype: str,
    projects: list[str],
    tags: list[str],
    title: str,
    recall_hint: str,
    body: str,
    entries: list[bmi.Entry],
) -> list[dict[str, object]]:
    """Fast BM25 + anchor check for similar active records to reduce manual dedup calls."""
    pool = [e for e in entries if e.status == "active" and e.id != target_id]
    if not pool:
        return []
    details = {e.id: mctx.read_entry_detail(e) for e in pool}
    raw_blob = " ".join([target_id.replace("-", " "), title, recall_hint, bmi.summary_of(body)])
    qtokens = mctx.extract_query_tokens([raw_blob])[:14]
    if not qtokens and not projects and not tags:
        return []

    bm25_scores, _ = mctx._compute_bm25_scores(pool, details, [], qtokens)
    p_set = set(projects)
    t_set = {t.lower() for t in tags}
    scored: list[tuple[float, bmi.Entry, list[str]]] = []
    for entry in pool:
        score = bm25_scores.get(entry.id, 0.0)
        reasons: list[str] = []
        shared_p = p_set & set(entry.projects)
        if shared_p:
            score += 20.0 * len(shared_p)
            reasons.append("project:" + ",".join(sorted(shared_p)))
        shared_t = t_set & {t.lower() for t in entry.tags}
        if shared_t:
            score += 12.0 * len(shared_t)
            reasons.append("tag:" + ",".join(sorted(shared_t)))
        if bm25_scores.get(entry.id, 0.0) >= 25.0:
            reasons.append("text")
        if entry.type == mtype and score > 0:
            score += 8.0
        if score >= 38.0:
            scored.append((score, entry, reasons))

    scored.sort(key=lambda item: (item[0], item[1].updated, item[1].id), reverse=True)
    return [
        {
            "id": entry.id,
            "type": entry.type,
            "path": entry.path,
            "updated": entry.updated,
            "score": round(score, 1),
            "reasons": reasons,
            "summary": entry.summary,
        }
        for score, entry, reasons in scored[:DUP_LIMIT]
    ]


def compute_link_suggestions(entries: list[bmi.Entry], target_id: str) -> list[str]:
    by_id = {e.id: e for e in entries if e.id}
    target = by_id.get(target_id)
    if target is None:
        return []
    linked = set(target.links) | set(target.contradicts)
    if target.supersedes:
        linked.add(target.supersedes)
    for e in entries:
        if target.id in e.links or target.id in e.contradicts or e.supersedes == target.id:
            linked.add(e.id)
    cands: list[tuple[int, str]] = []
    for e in entries:
        if e.id == target.id or e.id in linked or e.status == "archived" or e.type == "project":
            continue
        sp = [s for s in target.projects if s in e.projects]
        st = [t for t in target.tags if t in e.tags and t not in sp]
        score = 2 * len(sp) + len(st)
        if score >= 2:
            cands.append((score, e.id))
    cands.sort(key=lambda x: (-x[0], x[1]))
    return [cid for _, cid in cands[:SUGGEST_LIMIT]]


def _rebuild_index_checked() -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_memory_index.py")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip()
    return True, proc.stdout.strip()


def _write_or_append_session(
    *,
    session_date: str,
    slug: str,
    author: str,
    title: str,
    note_body: str,
    projects: list[str],
    tags: list[str],
    people: list[str] | None = None,
    recall_hint: str,
    append: bool,
) -> tuple[str, Path, str | None, bool, int]:
    """Write or append a cold-archive session note; returns (sid, path, backup, created_parent, nbytes)."""
    sid, dest = session_path_for(session_date, slug)
    backup = dest.read_text(encoding="utf-8") if dest.exists() else None
    created_parent = not dest.parent.exists()

    if backup is not None and append:
        addition = f"\n\n## Update ({session_date})\n\n{note_body.strip()}\n"
        rendered = backup.rstrip() + addition
    else:
        rendered = render_session_markdown(
            sid=sid,
            session_date=session_date,
            author=author,
            title=title or slug.replace("-", " ").title(),
            body=note_body,
            projects=projects,
            people=people,
            tags=tags,
            recall_hint=recall_hint,
        )
    check_no_secrets(rendered)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(rendered, encoding="utf-8")
    return sid, dest, backup, created_parent, len(rendered.encode("utf-8"))


def _validate_author(raw_author: str) -> str:
    author = raw_author.strip()
    if not author or author.lower() in GENERIC_AUTHORS:
        raise ValueError("--author must be `user` or a specific agent name (never generic AI/assistant/bot)")
    return author


def _build_upsert_markdown(
    *,
    target_id: str,
    mtype: str,
    author: str,
    title: str,
    body_in: str,
    append_update: str,
    existing_text: str | None,
    eff_created: str,
    eff_updated: str,
    occurred_arg: str,
    verified_arg: str,
    review_after_arg: str,
    pin_setting: bool | None,
    confirm_required_setting: bool | None = None,
    projects: list[str],
    people: list[str],
    tags: list[str],
    repos: list[str],
    links: list[str],
    contradicts: list[str],
    supersedes: str,
    recall_hint: str,
    source: str,
) -> tuple[str, dict[str, object], str]:
    """Render an upsert markdown file, preserving metadata on update and enforcing secret hygiene."""
    if existing_text is not None:
        old_fm, old_body = bmi.parse_frontmatter(existing_text)
        preserved_created = str(old_fm.get("created") or "").strip()
        preserved_verified = str(old_fm.get("verified") or "").strip()
        preserved_occurred = str(old_fm.get("occurred") or "").strip()
        preserved_review = str(old_fm.get("review_after") or "").strip()
        preserved_pin = str(old_fm.get("pin") or "").strip().lower() == "true"
        raw_confirm = old_fm.get("confirm_required")
        if confirm_required_setting is not None:
            confirm_val: bool | None = confirm_required_setting
        elif raw_confirm is not None and str(raw_confirm).strip().lower() in {"true", "false"}:
            confirm_val = str(raw_confirm).strip().lower() == "true"
        else:
            confirm_val = True if mtype in {"profile", "person"} else None

        eff_created = preserved_created or eff_created
        verified_val = verified_arg or preserved_verified
        occurred_val = occurred_arg or preserved_occurred
        review_val = review_after_arg or preserved_review
        pin_val = preserved_pin if pin_setting is None else pin_setting

        old_projects = bmi.as_list(old_fm.get("projects"))
        old_people = bmi.as_list(old_fm.get("people"))
        old_tags = bmi.as_list(old_fm.get("tags"))
        old_repos = bmi.as_list(old_fm.get("repos"))
        old_links = bmi.as_list(old_fm.get("links"))
        old_contradicts = bmi.as_list(old_fm.get("contradicts"))

        if append_update:
            # Merge list fields on --append-update so adding a link/tag never wipes existing ones.
            projects_use = _merge_unique(old_projects, projects)
            people_use = _merge_unique(old_people, people)
            tags_use = _merge_unique(old_tags, tags)
            repos_use = _merge_unique(old_repos, repos)
            links_use = _merge_unique(old_links, links)
            contradicts_use = _merge_unique(old_contradicts, contradicts)
            note_line = f"- [{eff_updated}] {normalize_single_line(append_update)}"
            final_body = append_dated_update_bullet(old_body, note_line)
        elif not body_in:
            # Metadata/relation-only update preserves body and merges list fields safely.
            projects_use = _merge_unique(old_projects, projects)
            people_use = _merge_unique(old_people, people)
            tags_use = _merge_unique(old_tags, tags)
            repos_use = _merge_unique(old_repos, repos)
            links_use = _merge_unique(old_links, links)
            contradicts_use = _merge_unique(old_contradicts, contradicts)
            final_body = old_body.strip()
        else:
            projects_use = projects if projects else old_projects
            people_use = people if people else old_people
            tags_use = tags if tags else old_tags
            repos_use = repos if repos else old_repos
            links_use = links if links else old_links
            contradicts_use = contradicts if contradicts else old_contradicts
            final_body = ensure_heading(body_in, title, target_id)

        supersedes_use = supersedes or str(old_fm.get("supersedes") or "").strip()
        recall_use = recall_hint or str(old_fm.get("recall_hint") or "").strip()
        source_use = source or str(old_fm.get("source") or "chat").strip()
    else:
        verified_val = verified_arg
        occurred_val = occurred_arg
        review_val = review_after_arg
        pin_val = bool(pin_setting)
        if confirm_required_setting is not None:
            confirm_val = confirm_required_setting
        else:
            confirm_val = True if mtype in {"profile", "person"} else None
        projects_use = projects
        people_use = people
        tags_use = tags
        repos_use = repos
        links_use = links
        contradicts_use = contradicts
        supersedes_use = supersedes
        recall_use = recall_hint
        source_use = source or "chat"
        final_body = ensure_heading(body_in, title, target_id)

    meta: dict[str, object] = {
        "id": target_id,
        "type": mtype,
        "status": "active",
        "created": eff_created,
        "updated": eff_updated,
        "occurred": occurred_val or None,
        "verified": verified_val or None,
        "review_after": review_val or None,
        "pin": pin_val,
        "author": author,
        "tags": tags_use,
        "projects": projects_use,
        "people": people_use,
        "repos": repos_use,
        "links": links_use,
        "contradicts": contradicts_use,
        "supersedes": supersedes_use or None,
        "source": source_use,
        "recall_hint": recall_use,
        "confirm_required": confirm_val,
    }
    rendered = render_memory_markdown(meta, final_body)
    check_no_secrets(rendered)
    return rendered, meta, final_body


def cmd_upsert(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    try:
        target_id = args.id.strip()
        mtype = args.type
        author = _validate_author(args.author)
        today_str = date.today().isoformat()
        created_arg = (args.created or "").strip()
        updated_arg = (args.updated or "").strip()
        occurred_arg = (args.occurred or "").strip()
        verified_arg = (args.verified or "").strip()
        review_after_arg = (args.review_after or "").strip()

        if created_arg and not bmi.valid_date(created_arg):
            raise ValueError(f"--created must be YYYY-MM-DD; got `{created_arg}`")
        if updated_arg and not bmi.valid_date(updated_arg):
            raise ValueError(f"--updated must be YYYY-MM-DD; got `{updated_arg}`")
        if occurred_arg and not bmi.valid_occurred(occurred_arg):
            raise ValueError(f"--occurred must be YYYY-MM-DD or YYYY-MM; got `{occurred_arg}`")
        if verified_arg and not bmi.valid_date(verified_arg):
            raise ValueError(f"--verified must be YYYY-MM-DD; got `{verified_arg}`")
        if review_after_arg and review_after_arg != "never" and not bmi.valid_date(review_after_arg):
            raise ValueError(f"--review-after must be YYYY-MM-DD or `never`; got `{review_after_arg}`")

        projects_arg = split_csv_args(args.projects)
        projects = _infer_project_slugs(mtype, target_id, projects_arg)
        people = split_csv_args(args.people)
        tags = split_csv_args(args.tags)
        repos = split_csv_args(args.repos)
        links = split_csv_args(args.links)
        contradicts = split_csv_args(args.contradicts)
        supersedes = (args.supersedes or "").strip()

        if repos and mtype != "project":
            raise ValueError("--repos is only allowed for type=project")
        if supersedes == target_id or target_id in links or target_id in contradicts:
            raise ValueError(f"relation fields cannot point to self `{target_id}`")

        dest_path_initial = target_path_for(mtype, target_id, projects)
        append_update = (args.append_update or "").strip()
        if append_update and (args.body is not None or args.body_file is not None):
            raise ValueError("--append-update cannot be combined with --body or --body-file")
        body_in = read_body_input(args.body, args.body_file, required=not (bool(append_update) or bool(args.update)))

        # Optional piggyback cold-archive session note
        session_note = ""
        if args.session_note_file:
            session_note = Path(args.session_note_file).read_text(encoding="utf-8").strip()
        elif args.session_note:
            session_note = args.session_note.strip()
        session_date = (args.session_date or updated_arg or created_arg or today_str).strip()
        session_slug = (args.session_slug or target_id).strip()

        if args.commit and not (args.message or "").strip():
            raise ValueError("--commit requires -m \"<message>\"")
        if args.reject_similar and args.no_dup_check:
            raise ValueError("--reject-similar cannot be combined with --no-dup-check")
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def _execute() -> tuple[int, dict[str, object]]:
        errors: list[str] = []
        warnings: list[str] = []
        entries = bmi.load_entries(errors, warnings)
        by_id = {e.id: e for e in entries if e.id}

        dest_path = dest_path_initial
        projects_eff = projects
        if mtype == "project" and not projects_arg and target_id in by_id and by_id[target_id].type == "project":
            existing_entry = by_id[target_id]
            dest_path = _assert_safe_repo_path(Path(existing_entry.path).parts)
            # Pass empty projects so _build_upsert_markdown preserves existing frontmatter projects verbatim.
            projects_eff = []

        is_existing = dest_path.exists() or target_id in by_id
        if is_existing and not (args.update or append_update):
            raise ValueError(
                f"`{target_id}` already exists; pass --update (or --append-update) to refresh it, "
                "or create a new ID with --supersedes"
            )
        if target_id in by_id:
            existing_entry = by_id[target_id]
            existing_abs = (ROOT / existing_entry.path).resolve()
            if existing_abs != dest_path:
                raise ValueError(
                    f"`{target_id}` already exists at `{existing_entry.path}` (type `{existing_entry.type}`); "
                    "cannot update across different type or directory"
                )
            if existing_entry.status != "active":
                raise ValueError(
                    f"`{target_id}` is `{existing_entry.status}`; cannot silently reactivate via upsert "
                    "(create a new record instead)"
                )
        if append_update and not dest_path.exists():
            raise ValueError(f"--append-update requires existing file `{dest_path.relative_to(ROOT)}`")

        old_entry_path: Path | None = None
        if supersedes:
            if supersedes not in by_id:
                raise ValueError(f"--supersedes target `{supersedes}` does not exist")
            if by_id[supersedes].status != "active":
                raise ValueError(
                    f"--supersedes target `{supersedes}` is already `{by_id[supersedes].status}`"
                )
            old_entry_path = (ROOT / by_id[supersedes].path).resolve()

        dest_backup = dest_path.read_text(encoding="utf-8") if dest_path.exists() else None
        if dest_backup is None and not append_update and not body_in:
            raise ValueError("provide content via --body or --body-file (`-` reads stdin) when creating a new record")
        eff_updated = updated_arg or created_arg or today_str
        eff_created = created_arg or eff_updated
        pin_setting: bool | None = True if args.pin else (False if args.no_pin else None)

        rendered, meta, final_body = _build_upsert_markdown(
            target_id=target_id,
            mtype=mtype,
            author=author,
            title=args.title,
            body_in=body_in,
            append_update=append_update,
            existing_text=dest_backup,
            eff_created=eff_created,
            eff_updated=eff_updated,
            occurred_arg=occurred_arg,
            verified_arg=verified_arg,
            review_after_arg=review_after_arg,
            pin_setting=pin_setting,
            projects=projects_eff,
            people=people,
            tags=tags,
            repos=repos,
            links=links,
            contradicts=contradicts,
            supersedes=supersedes,
            recall_hint=(args.recall_hint or "").strip(),
            source=args.source,
        )
        projects_use = list(meta["projects"])  # type: ignore[arg-type]
        tags_use = list(meta["tags"])  # type: ignore[arg-type]
        recall_use = str(meta["recall_hint"] or "")

        similar = (
            find_similar_active(
                target_id,
                mtype,
                projects_use,
                tags_use,
                bmi.title_of(final_body, target_id),
                recall_use,
                final_body,
                entries,
            )
            if not args.no_dup_check
            else []
        )
        if args.reject_similar and dest_backup is None and not supersedes:
            blocking = [
                item
                for item in similar
                if float(item.get("score", 0.0)) >= STRICT_DUP_SCORE
                and "text" in (item.get("reasons") or [])
            ]
            if blocking:
                desc = "; ".join(f"{x['id']} ({x['type']}, score:{x['score']})" for x in blocking)
                return 3, {
                    "error": (
                        f"aborted by --reject-similar: highly similar active record(s) exist: {desc}. "
                        "Use --update, --append-update, or --supersedes instead."
                    )
                }

        # Write target, optional superseded target, and optional piggyback session note atomically.
        session_info: tuple[str, Path, str | None, bool, int] | None = None
        backups: list[tuple[Path, str | None]] = []
        created_dirs: list[Path] = []
        touched_rels: list[str] = []
        index_touched = False

        try:
            missing_dirs = _missing_ancestors(dest_path.parent)
            if missing_dirs:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.extend(missing_dirs)
            backups.append((dest_path, dest_backup))
            dest_path.write_text(rendered, encoding="utf-8")
            touched_rels.append(dest_path.relative_to(ROOT).as_posix())

            if old_entry_path is not None and old_entry_path != dest_path:
                old_entry_backup = old_entry_path.read_text(encoding="utf-8")
                backups.append((old_entry_path, old_entry_backup))
                updated_old = update_frontmatter_fields(
                    old_entry_backup,
                    {"status": "superseded", "updated": eff_updated},
                )
                old_entry_path.write_text(updated_old, encoding="utf-8")
                touched_rels.append(old_entry_path.relative_to(ROOT).as_posix())

            if session_note:
                _, sess_dest = session_path_for(session_date, session_slug)
                sess_missing_dirs = _missing_ancestors(sess_dest.parent)
                session_info = _write_or_append_session(
                    session_date=session_date,
                    slug=session_slug,
                    author=author,
                    title=args.title or bmi.title_of(final_body, session_slug),
                    note_body=session_note,
                    projects=projects_use,
                    tags=tags_use,
                    recall_hint=recall_use,
                    append=True,
                )
                backups.append((session_info[1], session_info[2]))
                created_dirs.extend(sess_missing_dirs)
                touched_rels.append(session_info[1].relative_to(ROOT).as_posix())

            # Validate full repository consistency right away.
            v_errors: list[str] = []
            v_warnings: list[str] = []
            new_entries = bmi.load_entries(v_errors, v_warnings)
            bmi.validate_relations(new_entries, v_errors, v_warnings)
            if v_errors:
                raise ValueError("validation failed:\n  - " + "\n  - ".join(v_errors))

            link_cands = compute_link_suggestions(new_entries, target_id)

            commit_msg = ""
            if args.commit:
                index_touched = True
                res = mcommit.commit_and_sync(
                    message=args.message,
                    files=[] if args.all_memory else touched_rels,
                    stage_all_memory=args.all_memory,
                    do_push=args.push,
                    timeout=args.timeout,
                    lock_already_held=True,
                )
                if not res.ok:
                    if not res.committed:
                        _rollback_files_and_index(
                            backups, created_dirs, touched_rels, restore_index=True
                        )
                        return res.exit_code, {"error": res.message}
                    # Local commit already succeeded; preserve worktree and report remote error.
                    return res.exit_code, {
                        "error": (
                            f"{res.message}\n"
                            "note: local commit was created; worktree preserved without rollback."
                        )
                    }
                commit_msg = res.message
            elif not args.no_index:
                index_touched = True
                ok_idx, idx_out = _rebuild_index_checked()
                if not ok_idx:
                    raise ValueError(f"index rebuild failed:\n{idx_out}")
        except Exception:
            _rollback_files_and_index(
                backups, created_dirs, touched_rels, restore_index=index_touched
            )
            raise

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        payload: dict[str, object] = {
            "action": "updated" if dest_backup is not None else "created",
            "id": target_id,
            "type": mtype,
            "path": dest_path.relative_to(ROOT).as_posix(),
            "bytes": len(rendered.encode("utf-8")),
            "superseded": supersedes if old_entry_path is not None else None,
            "session_archive": (
                {
                    "id": session_info[0],
                    "path": session_info[1].relative_to(ROOT).as_posix(),
                    "bytes": session_info[4],
                }
                if session_info is not None
                else None
            ),
            "similar_active": similar,
            "suggested_links": link_cands,
            "committed": bool(args.commit),
            "commit_result": commit_msg or None,
            "elapsed_ms": elapsed_ms,
        }
        return 0, payload

    try:
        with mcommit.write_lock(timeout=args.timeout):
            code, payload = _execute()
    except TimeoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if code != 0:
        print(str(payload.get("error") or "write failed"), file=sys.stderr)
        return code

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    verb = "UPDATED" if payload["action"] == "updated" else "WROTE"
    sup_note = f" (superseded `{payload['superseded']}`)" if payload["superseded"] else ""
    print(f"{verb} `{payload['id']}` -> `{payload['path']}`{sup_note} [{payload['bytes']}B, {payload['elapsed_ms']}ms]")
    if payload["session_archive"]:
        sa = payload["session_archive"]
        print(f"SESSION_ARCHIVED `{sa['id']}` -> `{sa['path']}` [{sa['bytes']}B, excluded from L0]")
    if payload["similar_active"]:
        print("Similar active records (check for duplicates/supersedes):")
        for item in payload["similar_active"]:
            print(f"  - {item['id']} ({item['type']}, updated:{item['updated']}) — {item['summary']}")
    if payload["suggested_links"]:
        print(f"Suggested links: {', '.join(payload['suggested_links'])}")
    if payload["commit_result"]:
        print(payload["commit_result"])
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    target_id = args.id.strip()
    today_str = (args.date or date.today().isoformat()).strip()
    if not bmi.valid_date(today_str):
        print(f"error: --date must be YYYY-MM-DD; got `{today_str}`", file=sys.stderr)
        return 2
    if args.commit and not (args.message or "").strip():
        print('error: --commit requires -m "<message>"', file=sys.stderr)
        return 2

    try:
        with mcommit.write_lock(timeout=args.timeout):
            errors: list[str] = []
            warnings: list[str] = []
            entries = bmi.load_entries(errors, warnings)
            by_id = {e.id: e for e in entries if e.id}
            if target_id not in by_id:
                print(f"error: id `{target_id}` not found", file=sys.stderr)
                return 2
            entry = by_id[target_id]
            path = ROOT / entry.path
            backup = path.read_text(encoding="utf-8")
            updated_text = update_frontmatter_fields(backup, {"status": "archived", "updated": today_str})
            note = (args.note or "").strip()
            if note:
                check_no_secrets(note)
                updated_text = updated_text.rstrip() + f"\n\n> Archived ({today_str}): {normalize_single_line(note)}\n"
            path.write_text(updated_text, encoding="utf-8")
            index_touched = False

            try:
                if args.commit:
                    index_touched = True
                    res = mcommit.commit_and_sync(
                        message=args.message,
                        files=[entry.path],
                        do_push=args.push,
                        timeout=args.timeout,
                        lock_already_held=True,
                    )
                    if not res.ok:
                        if not res.committed:
                            _rollback_files_and_index(
                                [(path, backup)], [], [entry.path], restore_index=True
                            )
                        else:
                            print(
                                "note: local commit was created; worktree preserved without rollback.",
                                file=sys.stderr,
                            )
                        print(res.message, file=sys.stderr)
                        return res.exit_code
                    commit_out = res.message
                elif not args.no_index:
                    index_touched = True
                    ok_idx, idx_out = _rebuild_index_checked()
                    if not ok_idx:
                        _rollback_files_and_index(
                            [(path, backup)], [], [entry.path], restore_index=True
                        )
                        print(f"error: index rebuild failed:\n{idx_out}", file=sys.stderr)
                        return 2
                    commit_out = ""
                else:
                    commit_out = ""
            except Exception:
                _rollback_files_and_index(
                    [(path, backup)], [], [entry.path], restore_index=index_touched
                )
                raise
    except TimeoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    print(f"ARCHIVED `{target_id}` -> `{entry.path}` [{elapsed_ms}ms]")
    if commit_out:
        print(commit_out)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    target_id = args.id.strip()
    verify_date = (args.date or date.today().isoformat()).strip()
    if not bmi.valid_date(verify_date):
        print(f"error: --date must be YYYY-MM-DD; got `{verify_date}`", file=sys.stderr)
        return 2
    review_after = (args.review_after or "").strip()
    if review_after and review_after not in {"never", "clear"} and not bmi.valid_date(review_after):
        print(
            f"error: --review-after must be YYYY-MM-DD, `never`, or `clear`; got `{review_after}`",
            file=sys.stderr,
        )
        return 2
    if args.commit and not (args.message or "").strip():
        print('error: --commit requires -m "<message>"', file=sys.stderr)
        return 2

    try:
        with mcommit.write_lock(timeout=args.timeout):
            errors: list[str] = []
            warnings: list[str] = []
            entries = bmi.load_entries(errors, warnings)
            by_id = {e.id: e for e in entries if e.id}
            if target_id not in by_id:
                print(f"error: id `{target_id}` not found", file=sys.stderr)
                return 2
            entry = by_id[target_id]
            if entry.status != "active":
                print(
                    f"error: `{target_id}` is `{entry.status}`; only `active` records can be verified",
                    file=sys.stderr,
                )
                return 2
            path = ROOT / entry.path
            backup = path.read_text(encoding="utf-8")
            updates: dict[str, str | None] = {"verified": verify_date}
            if review_after == "clear":
                updates["review_after"] = None
            elif review_after:
                updates["review_after"] = review_after
            # Preserve `updated` untouched per SCHEMA.md stale-verification contract.
            updated_text = update_frontmatter_fields(backup, updates)
            bmi.parse_frontmatter(updated_text)
            path.write_text(updated_text, encoding="utf-8")
            index_touched = False

            try:
                if args.commit:
                    index_touched = True
                    res = mcommit.commit_and_sync(
                        message=args.message,
                        files=[entry.path],
                        do_push=args.push,
                        timeout=args.timeout,
                        lock_already_held=True,
                    )
                    if not res.ok:
                        if not res.committed:
                            _rollback_files_and_index(
                                [(path, backup)], [], [entry.path], restore_index=True
                            )
                        else:
                            print(
                                "note: local commit was created; worktree preserved without rollback.",
                                file=sys.stderr,
                            )
                        print(res.message, file=sys.stderr)
                        return res.exit_code
                    commit_out = res.message
                else:
                    commit_out = ""
            except Exception:
                _rollback_files_and_index(
                    [(path, backup)], [], [entry.path], restore_index=index_touched
                )
                raise
    except TimeoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    print(f"VERIFIED `{target_id}` (verified:{verify_date}, updated preserved) [{elapsed_ms}ms]")
    if commit_out:
        print(commit_out)
    return 0


def cmd_session(args: argparse.Namespace) -> int:
    """Write a standalone cold-archive note under sessions/YYYY-MM/ (excluded from L0)."""
    t0 = time.monotonic()
    try:
        author = _validate_author(args.author)
        session_date = (args.date or date.today().isoformat()).strip()
        body = read_body_input(args.body, args.body_file, required=True)
        projects = split_csv_args(args.projects)
        tags = split_csv_args(args.tags)
        if args.commit and not (args.message or "").strip():
            raise ValueError('--commit requires -m "<message>"')
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        with mcommit.write_lock(timeout=args.timeout):
            _, sess_dest = session_path_for(session_date, args.slug)
            created_dirs = _missing_ancestors(sess_dest.parent)
            sid, dest, backup, _, nbytes = _write_or_append_session(
                session_date=session_date,
                slug=args.slug,
                author=author,
                title=args.title or args.slug.replace("-", " ").title(),
                note_body=body,
                projects=projects,
                tags=tags,
                recall_hint=(args.recall_hint or "").strip(),
                append=args.append,
            )
            rel = dest.relative_to(ROOT).as_posix()
            commit_out = ""
            if args.commit:
                try:
                    res = mcommit.commit_and_sync(
                        message=args.message,
                        files=[rel],
                        do_push=args.push,
                        timeout=args.timeout,
                        lock_already_held=True,
                    )
                    if not res.ok:
                        if not res.committed:
                            _rollback_files_and_index(
                                [(dest, backup)], created_dirs, [rel], restore_index=True
                            )
                        else:
                            print(
                                "note: local commit was created; worktree preserved without rollback.",
                                file=sys.stderr,
                            )
                        print(res.message, file=sys.stderr)
                        return res.exit_code
                    commit_out = res.message
                except Exception:
                    _rollback_files_and_index(
                        [(dest, backup)], created_dirs, [rel], restore_index=True
                    )
                    raise
    except TimeoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    payload = {
        "id": sid,
        "path": rel,
        "bytes": nbytes,
        "committed": bool(args.commit),
        "commit_result": commit_out or None,
        "elapsed_ms": elapsed_ms,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"SESSION_ARCHIVED `{sid}` -> `{rel}` [{nbytes}B, {elapsed_ms}ms, excluded from L0]")
        if commit_out:
            print(commit_out)
    return 0


def _parse_json_multiline(obj: dict[str, object], key: str) -> str:
    if key not in obj or obj[key] is None:
        return ""
    val = obj[key]
    if not isinstance(val, str):
        raise ValueError(f"`{key}` must be a string")
    return val.strip()


def _normalize_batch_ops(
    payload: dict[str, object],
    *,
    default_date: str,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Pre-validate all batch operations before acquiring lock or touching disk."""
    _reject_unknown_keys(payload, BATCH_TOP_KEYS, "batch")
    batch_author_raw = _parse_json_str(payload, "author")
    batch_author = _validate_author(batch_author_raw) if batch_author_raw else ""

    batch_date = _parse_json_str(payload, "date", default=default_date)
    if not bmi.valid_date(batch_date):
        raise ValueError(f"batch `date` must be YYYY-MM-DD; got `{batch_date}`")

    meta_opts: dict[str, object] = {
        "commit": _parse_json_bool(payload, "commit", default=False),
        "push": _parse_json_bool(payload, "push", default=False),
        "all_memory": _parse_json_bool(payload, "all_memory", default=False),
        "no_index": _parse_json_bool(payload, "no_index", default=False),
        "no_dup_check": _parse_json_bool(payload, "no_dup_check", default=False),
        "reject_similar": _parse_json_bool(payload, "reject_similar", default=False),
        "message": _parse_json_str(payload, "message"),
    }

    raw_writes = payload.get("writes")
    if raw_writes is None:
        writes_list: list[object] = []
    elif isinstance(raw_writes, list):
        writes_list = raw_writes
    else:
        raise ValueError("`writes` must be a JSON array of operation objects")

    raw_top_session = payload.get("session")
    if raw_top_session is not None and not isinstance(raw_top_session, dict):
        raise ValueError("`session` must be a JSON object")

    ops: list[dict[str, object]] = []

    def _validate_session_item(item: dict[str, object], label: str, *, default_append: bool) -> dict[str, object]:
        _reject_unknown_keys(item, BATCH_SESSION_KEYS, label)
        stype = _parse_json_str(item, "type").lower()
        if stype and stype != "session":
            raise ValueError(f"{label}: session item `type` must be `session`; got `{stype}`")
        slug = _parse_json_str(item, "slug")
        inferred_date = ""
        if not slug:
            raw_sid = _parse_json_str(item, "id").lower()
            if raw_sid:
                m_date = re.match(r"^session-(\d{4}-\d{2}-\d{2})-(.+)$", raw_sid)
                if m_date and bmi.valid_date(m_date.group(1)):
                    inferred_date = m_date.group(1)
                    slug = m_date.group(2)
                else:
                    slug = re.sub(r"^session-", "", raw_sid)
        if not slug:
            raise ValueError(f"{label}: `slug` is required")
        item_author_raw = _parse_json_str(item, "author") or batch_author
        author = _validate_author(item_author_raw)
        sdate = _parse_json_str(item, "date", default=inferred_date or batch_date)
        body = _parse_json_multiline(item, "body")
        if not body:
            raise ValueError(f"{label}: `body` cannot be empty")
        title = _parse_json_str(item, "title")
        recall_hint = _parse_json_str(item, "recall_hint")
        projects = _parse_json_str_list(item.get("projects"), f"{label}.projects")
        people = _parse_json_str_list(item.get("people"), f"{label}.people")
        tags = _parse_json_str_list(item.get("tags"), f"{label}.tags")
        append_flag = _parse_json_bool(item, "append", default=default_append)
        sid, dest = session_path_for(sdate, slug)
        check_no_secrets("\n".join([title, recall_hint, body, *projects, *people, *tags]))
        return {
            "op": "session",
            "slug": slug,
            "sid": sid,
            "dest": dest,
            "author": author,
            "date": sdate,
            "title": title or slug.replace("-", " ").title(),
            "body": body,
            "projects": projects,
            "people": people,
            "tags": tags,
            "recall_hint": recall_hint,
            "append": bool(append_flag),
        }

    for idx, raw_item in enumerate(writes_list):
        label = f"writes[{idx}]"
        if not isinstance(raw_item, dict):
            raise ValueError(f"{label}: each item must be a JSON object")
        op = _parse_json_str(raw_item, "op", default="upsert").lower()
        if op == "upsert" and _parse_json_str(raw_item, "type").lower() == "session":
            ops.append(_validate_session_item(raw_item, label, default_append=False))
            continue
        if op == "upsert":
            _reject_unknown_keys(raw_item, BATCH_UPSERT_KEYS, label)
            target_id = _parse_json_str(raw_item, "id")
            if not target_id:
                raise ValueError(f"{label}: `id` is required")
            if not bmi.ID_RE.match(target_id):
                raise ValueError(f"{label}: invalid `id` `{target_id}`; use lowercase letters, digits, and hyphens")
            mtype = _parse_json_str(raw_item, "type")
            update_flag = bool(_parse_json_bool(raw_item, "update", default=False))
            append_update = _parse_json_str(raw_item, "append_update")
            if mtype:
                if mtype not in bmi.TYPES:
                    raise ValueError(f"{label}: unsupported `type` `{mtype}`")
            elif not (update_flag or append_update):
                raise ValueError(f"{label}: unsupported `type` `{mtype}`")

            status_val = _parse_json_str(raw_item, "status").lower()
            if status_val and status_val != "active":
                raise ValueError(
                    f'{label}: upsert only writes active records; use op="archive" or `supersedes` '
                    f'instead of status="{status_val}"'
                )
            confirm_required = _parse_json_bool(raw_item, "confirm_required", default=None)

            item_author_raw = _parse_json_str(raw_item, "author") or batch_author
            author = _validate_author(item_author_raw)

            created_arg = _parse_json_str(raw_item, "created")
            updated_arg = _parse_json_str(raw_item, "updated")
            occurred_arg = _parse_json_str(raw_item, "occurred")
            verified_arg = _parse_json_str(raw_item, "verified")
            review_after_arg = _parse_json_str(raw_item, "review_after")

            if created_arg and not bmi.valid_date(created_arg):
                raise ValueError(f"{label}: `created` must be YYYY-MM-DD; got `{created_arg}`")
            if updated_arg and not bmi.valid_date(updated_arg):
                raise ValueError(f"{label}: `updated` must be YYYY-MM-DD; got `{updated_arg}`")
            if occurred_arg and not bmi.valid_occurred(occurred_arg):
                raise ValueError(f"{label}: `occurred` must be YYYY-MM-DD or YYYY-MM; got `{occurred_arg}`")
            if verified_arg and not bmi.valid_date(verified_arg):
                raise ValueError(f"{label}: `verified` must be YYYY-MM-DD; got `{verified_arg}`")
            if review_after_arg and review_after_arg != "never" and not bmi.valid_date(review_after_arg):
                raise ValueError(f"{label}: `review_after` must be YYYY-MM-DD or `never`; got `{review_after_arg}`")

            raw_projects = _parse_json_str_list(raw_item.get("projects"), f"{label}.projects")
            projects = _infer_project_slugs(mtype, target_id, raw_projects)
            people = _parse_json_str_list(raw_item.get("people"), f"{label}.people")
            tags = _parse_json_str_list(raw_item.get("tags"), f"{label}.tags")
            repos = _parse_json_str_list(raw_item.get("repos"), f"{label}.repos")
            links = _parse_json_str_list(raw_item.get("links"), f"{label}.links")
            contradicts = _parse_json_str_list(raw_item.get("contradicts"), f"{label}.contradicts")
            supersedes = _parse_json_str(raw_item, "supersedes")

            if repos and mtype and mtype != "project":
                raise ValueError(f"{label}: `repos` is only allowed for type=project")
            if supersedes == target_id or target_id in links or target_id in contradicts:
                raise ValueError(f"{label}: relation fields cannot point to self `{target_id}`")

            dest_path: Path | None = target_path_for(mtype, target_id, projects) if mtype else None
            body_in = _parse_json_multiline(raw_item, "body")
            if append_update and body_in:
                raise ValueError(f"{label}: `append_update` cannot be combined with `body`")
            if not append_update and not body_in and not update_flag:
                raise ValueError(f"{label}: provide non-empty `body` or `append_update`")

            title = _parse_json_str(raw_item, "title")
            recall_hint = _parse_json_str(raw_item, "recall_hint")
            source = _parse_json_str(raw_item, "source")
            if source not in {"", "chat", "manual", "import"}:
                raise ValueError(f"{label}: invalid `source` `{source}`")
            pin_setting = _parse_json_bool(raw_item, "pin", default=None)

            check_no_secrets("\n".join([title, recall_hint, body_in, append_update, *projects, *people, *tags, *repos]))

            # Optional inline piggyback session_note on an upsert item
            session_note = _parse_json_multiline(raw_item, "session_note")
            session_slug = _parse_json_str(raw_item, "session_slug", default=target_id)
            session_date = _parse_json_str(
                raw_item, "session_date", default=updated_arg or created_arg or batch_date
            )
            if session_note:
                session_path_for(session_date, session_slug)
                check_no_secrets(session_note)

            ops.append(
                {
                    "op": "upsert",
                    "id": target_id,
                    "type": mtype,
                    "author": author,
                    "dest": dest_path,
                    "created": created_arg,
                    "updated": updated_arg,
                    "occurred": occurred_arg,
                    "verified": verified_arg,
                    "review_after": review_after_arg,
                    "projects": projects,
                    "projects_explicit": bool(raw_projects),
                    "people": people,
                    "tags": tags,
                    "repos": repos,
                    "links": links,
                    "contradicts": contradicts,
                    "supersedes": supersedes,
                    "title": title,
                    "body": body_in,
                    "append_update": append_update,
                    "update": update_flag,
                    "pin": pin_setting,
                    "confirm_required": confirm_required,
                    "recall_hint": recall_hint,
                    "source": source,
                    "default_date": batch_date,
                    "session_note": session_note,
                    "session_slug": session_slug,
                    "session_date": session_date,
                }
            )
        elif op == "archive":
            _reject_unknown_keys(raw_item, BATCH_ARCHIVE_KEYS, label)
            target_id = _parse_json_str(raw_item, "id")
            if not target_id or not bmi.ID_RE.match(target_id):
                raise ValueError(f"{label}: valid `id` is required for archive")
            arch_date = _parse_json_str(raw_item, "date", default=batch_date)
            if not bmi.valid_date(arch_date):
                raise ValueError(f"{label}: `date` must be YYYY-MM-DD; got `{arch_date}`")
            note = _parse_json_str(raw_item, "note")
            check_no_secrets(note)
            ops.append({"op": "archive", "id": target_id, "date": arch_date, "note": note})
        elif op == "verify":
            _reject_unknown_keys(raw_item, BATCH_VERIFY_KEYS, label)
            target_id = _parse_json_str(raw_item, "id")
            if not target_id or not bmi.ID_RE.match(target_id):
                raise ValueError(f"{label}: valid `id` is required for verify")
            ver_date = _parse_json_str(raw_item, "date", default=batch_date)
            if not bmi.valid_date(ver_date):
                raise ValueError(f"{label}: `date` must be YYYY-MM-DD; got `{ver_date}`")
            review_after = _parse_json_str(raw_item, "review_after")
            if review_after and review_after not in {"never", "clear"} and not bmi.valid_date(review_after):
                raise ValueError(
                    f"{label}: `review_after` must be YYYY-MM-DD, `never`, or `clear`; got `{review_after}`"
                )
            ops.append(
                {
                    "op": "verify",
                    "id": target_id,
                    "date": ver_date,
                    "review_after": review_after,
                }
            )
        elif op == "session":
            ops.append(_validate_session_item(raw_item, label, default_append=False))
        else:
            raise ValueError(
                f"{label}: unsupported `op` `{op}`; expected upsert, archive, verify, or session"
            )

    if raw_top_session is not None:
        ops.append(_validate_session_item(raw_top_session, "session", default_append=True))

    if not ops:
        raise ValueError("batch payload must contain at least one item in `writes` or a `session` object")

    return ops, meta_opts


def cmd_batch(args: argparse.Namespace) -> int:
    """Apply multiple memory writes + optional session archive atomically under one lock & commit."""
    t0 = time.monotonic()
    try:
        if args.input_file == "-":
            raw_text = sys.stdin.read()
        else:
            raw_text = Path(args.input_file).read_text(encoding="utf-8")
        if not raw_text.strip():
            raise ValueError("batch input JSON is empty")
        decoded = json.loads(raw_text)
        if not isinstance(decoded, dict):
            raise ValueError("batch input must be a JSON object")

        today_str = date.today().isoformat()
        ops, opts = _normalize_batch_ops(decoded, default_date=today_str)

        do_commit = bool(args.commit or opts["commit"])
        do_push = bool(args.push or opts["push"])
        do_all_memory = bool(args.all_memory or opts["all_memory"])
        do_no_index = bool(args.no_index or opts["no_index"])
        do_no_dup_check = bool(args.no_dup_check or opts["no_dup_check"])
        do_reject_similar = bool(args.reject_similar or opts["reject_similar"])
        commit_message = (args.message or "").strip() or str(opts["message"] or "").strip()
        if do_commit and not commit_message:
            raise ValueError('--commit requires -m "<message>" or JSON "message"')
        if do_reject_similar and do_no_dup_check:
            raise ValueError("--reject-similar cannot be combined with --no-dup-check")
    except (ValueError, json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def _execute() -> tuple[int, dict[str, object]]:
        errors: list[str] = []
        warnings: list[str] = []
        initial_entries = bmi.load_entries(errors, warnings)
        live_by_id: dict[str, tuple[Path, tuple[str, ...], str, str]] = {
            e.id: ((ROOT / e.path).resolve(), Path(e.path).parts, e.type, e.status)
            for e in initial_entries
            if e.id
        }

        backups_map: dict[Path, str | None] = {}
        created_dirs: list[Path] = []
        created_dirs_seen: set[Path] = set()
        touched_rels: list[str] = []
        touched_rels_seen: set[str] = set()
        index_touched = False
        needs_index = False

        item_results: list[dict[str, object]] = []
        session_results: list[dict[str, object]] = []
        upserted_ids: list[str] = []
        similar_hints: dict[str, list[dict[str, object]]] = {}

        def _track_dirs(parent: Path) -> None:
            for d in _missing_ancestors(parent):
                if d not in created_dirs_seen:
                    created_dirs_seen.add(d)
                    created_dirs.append(d)

        def _track_rel(path: Path) -> str:
            rel = path.relative_to(ROOT).as_posix()
            if rel not in touched_rels_seen:
                touched_rels_seen.add(rel)
                touched_rels.append(rel)
            return rel

        def _run_session_write(
            *,
            sdate: str,
            slug: str,
            author: str,
            title: str,
            note_body: str,
            projects: list[str],
            tags: list[str],
            people: list[str] | None = None,
            recall_hint: str,
            append: bool,
        ) -> dict[str, object]:
            _, dest = session_path_for(sdate, slug)
            _track_dirs(dest.parent)
            _record_backup(backups_map, dest)
            sid, written_path, _, _, nbytes = _write_or_append_session(
                session_date=sdate,
                slug=slug,
                author=author,
                title=title,
                note_body=note_body,
                projects=projects,
                people=people,
                tags=tags,
                recall_hint=recall_hint,
                append=append,
            )
            rel = _track_rel(written_path)
            return {"id": sid, "path": rel, "bytes": nbytes}

        try:
            for op in ops:
                kind = str(op["op"])
                if kind == "upsert":
                    target_id = str(op["id"])
                    mtype = str(op["type"])
                    dest_opt: Path | None = op["dest"]  # type: ignore[assignment]
                    append_update = str(op["append_update"])
                    update_flag = bool(op["update"])
                    supersedes = str(op["supersedes"])
                    repos_list = list(op["repos"])  # type: ignore[arg-type]

                    projects_list = list(op["projects"])  # type: ignore[arg-type]
                    if not mtype or dest_opt is None:
                        if target_id not in live_by_id:
                            raise ValueError(
                                f"`{target_id}` does not exist; specify `type` when creating a new record"
                            )
                        existing_abs, existing_parts, existing_type, _ = live_by_id[target_id]
                        _assert_safe_repo_path(existing_parts)
                        mtype = existing_type
                        dest_path = existing_abs
                        if repos_list and mtype != "project":
                            raise ValueError(f"`{target_id}`: `repos` is only allowed for type=project")
                    elif (
                        mtype == "project"
                        and not op.get("projects_explicit")
                        and target_id in live_by_id
                        and live_by_id[target_id][2] == "project"
                    ):
                        existing_abs, existing_parts, _, _ = live_by_id[target_id]
                        _assert_safe_repo_path(existing_parts)
                        dest_path = existing_abs
                        # Preserve existing frontmatter projects instead of overwriting with inferred slug.
                        projects_list = []
                    else:
                        dest_path = dest_opt

                    is_existing = dest_path.exists() or target_id in live_by_id
                    if is_existing and not (update_flag or append_update):
                        raise ValueError(
                            f"`{target_id}` already exists; set `\"update\": true` (or `append_update`) "
                            "or create a new ID with `supersedes`"
                        )
                    if target_id in live_by_id:
                        existing_abs, _, existing_type, existing_status = live_by_id[target_id]
                        if existing_abs != dest_path:
                            raise ValueError(
                                f"`{target_id}` already exists at `{existing_abs.relative_to(ROOT).as_posix()}` "
                                f"(type `{existing_type}`); cannot update across different type or directory"
                            )
                        if existing_status != "active":
                            raise ValueError(
                                f"`{target_id}` is `{existing_status}`; cannot silently reactivate via upsert "
                                "(create a new record instead)"
                            )
                    if append_update and not dest_path.exists():
                        raise ValueError(
                            f"`append_update` requires existing file `{dest_path.relative_to(ROOT).as_posix()}`"
                        )

                    old_entry_path: Path | None = None
                    old_entry_parts: tuple[str, ...] = ()
                    if supersedes:
                        if supersedes not in live_by_id:
                            raise ValueError(f"`supersedes` target `{supersedes}` does not exist")
                        sup_path, sup_parts, sup_type, sup_status = live_by_id[supersedes]
                        if sup_status != "active":
                            raise ValueError(f"`supersedes` target `{supersedes}` is already `{sup_status}`")
                        old_entry_path = sup_path
                        old_entry_parts = sup_parts
                    else:
                        sup_type = ""

                    current_text = dest_path.read_text(encoding="utf-8") if dest_path.exists() else None
                    if current_text is None and not append_update and not str(op["body"]):
                        raise ValueError(
                            f"`{target_id}` does not exist; provide non-empty `body` when creating a new record"
                        )
                    eff_updated = str(op["updated"]) or str(op["created"]) or str(op["default_date"])
                    eff_created = str(op["created"]) or eff_updated

                    rendered, meta, final_body = _build_upsert_markdown(
                        target_id=target_id,
                        mtype=mtype,
                        author=str(op["author"]),
                        title=str(op["title"]),
                        body_in=str(op["body"]),
                        append_update=append_update,
                        existing_text=current_text,
                        eff_created=eff_created,
                        eff_updated=eff_updated,
                        occurred_arg=str(op["occurred"]),
                        verified_arg=str(op["verified"]),
                        review_after_arg=str(op["review_after"]),
                        pin_setting=op["pin"],  # type: ignore[arg-type]
                        confirm_required_setting=op["confirm_required"],  # type: ignore[arg-type]
                        projects=projects_list,
                        people=list(op["people"]),  # type: ignore[arg-type]
                        tags=list(op["tags"]),  # type: ignore[arg-type]
                        repos=repos_list,
                        links=list(op["links"]),  # type: ignore[arg-type]
                        contradicts=list(op["contradicts"]),  # type: ignore[arg-type]
                        supersedes=supersedes,
                        recall_hint=str(op["recall_hint"]),
                        source=str(op["source"]),
                    )
                    projects_use = list(meta["projects"])  # type: ignore[arg-type]
                    tags_use = list(meta["tags"])  # type: ignore[arg-type]
                    recall_use = str(meta["recall_hint"] or "")

                    _track_dirs(dest_path.parent)
                    _record_backup(backups_map, dest_path)
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    dest_path.write_text(rendered, encoding="utf-8")
                    rel = _track_rel(dest_path)
                    live_by_id[target_id] = (dest_path, Path(rel).parts, mtype, "active")
                    needs_index = True
                    if target_id not in upserted_ids:
                        upserted_ids.append(target_id)

                    if old_entry_path is not None and old_entry_path != dest_path:
                        _assert_safe_repo_path(old_entry_parts)
                        _record_backup(backups_map, old_entry_path)
                        old_text = old_entry_path.read_text(encoding="utf-8")
                        updated_old = update_frontmatter_fields(
                            old_text, {"status": "superseded", "updated": eff_updated}
                        )
                        old_entry_path.write_text(updated_old, encoding="utf-8")
                        _track_rel(old_entry_path)
                        live_by_id[supersedes] = (old_entry_path, old_entry_parts, sup_type, "superseded")

                    if not do_no_dup_check:
                        active_pool = [
                            e
                            for e in initial_entries
                            if live_by_id.get(e.id, (dest_path, (), "", e.status))[3] == "active"
                        ]
                        sim = [
                            s
                            for s in find_similar_active(
                                target_id,
                                mtype,
                                projects_use,
                                tags_use,
                                bmi.title_of(final_body, target_id),
                                recall_use,
                                final_body,
                                active_pool,
                            )
                            if s["id"] != supersedes
                        ]
                        if do_reject_similar and current_text is None and not supersedes:
                            blocking = [
                                item
                                for item in sim
                                if float(item.get("score", 0.0)) >= STRICT_DUP_SCORE
                                and "text" in (item.get("reasons") or [])
                            ]
                            if blocking:
                                _rollback_files_and_index(
                                    list(backups_map.items()), created_dirs, touched_rels, restore_index=index_touched
                                )
                                desc = "; ".join(f"{x['id']} ({x['type']}, score:{x['score']})" for x in blocking)
                                return 3, {
                                    "error": (
                                        f"aborted by --reject-similar on `{target_id}`: highly similar active "
                                        f"record(s) exist: {desc}."
                                    )
                                }
                        if sim:
                            similar_hints[target_id] = sim

                    item_results.append(
                        {
                            "op": "upsert",
                            "action": "updated" if current_text is not None else "created",
                            "id": target_id,
                            "type": mtype,
                            "path": rel,
                            "bytes": len(rendered.encode("utf-8")),
                            "superseded": supersedes if old_entry_path is not None else None,
                        }
                    )

                    session_note = str(op["session_note"])
                    if session_note:
                        s_info = _run_session_write(
                            sdate=str(op["session_date"]),
                            slug=str(op["session_slug"]),
                            author=str(op["author"]),
                            title=str(op["title"]) or bmi.title_of(final_body, str(op["session_slug"])),
                            note_body=session_note,
                            projects=projects_use,
                            tags=tags_use,
                            recall_hint=recall_use,
                            append=True,
                        )
                        session_results.append(s_info)

                elif kind == "archive":
                    target_id = str(op["id"])
                    if target_id not in live_by_id:
                        raise ValueError(f"archive id `{target_id}` not found")
                    path, rel_parts, existing_type, _ = live_by_id[target_id]
                    _assert_safe_repo_path(rel_parts)
                    _record_backup(backups_map, path)
                    arch_date = str(op["date"])
                    updated_text = update_frontmatter_fields(
                        path.read_text(encoding="utf-8"),
                        {"status": "archived", "updated": arch_date},
                    )
                    note = str(op["note"])
                    if note:
                        updated_text = (
                            updated_text.rstrip()
                            + f"\n\n> Archived ({arch_date}): {normalize_single_line(note)}\n"
                        )
                    path.write_text(updated_text, encoding="utf-8")
                    rel = _track_rel(path)
                    live_by_id[target_id] = (path, rel_parts, existing_type, "archived")
                    needs_index = True
                    item_results.append(
                        {"op": "archive", "action": "archived", "id": target_id, "path": rel}
                    )

                elif kind == "verify":
                    target_id = str(op["id"])
                    if target_id not in live_by_id:
                        raise ValueError(f"verify id `{target_id}` not found")
                    path, rel_parts, _, existing_status = live_by_id[target_id]
                    if existing_status != "active":
                        raise ValueError(
                            f"`{target_id}` is `{existing_status}`; only `active` records can be verified"
                        )
                    _assert_safe_repo_path(rel_parts)
                    _record_backup(backups_map, path)
                    ver_date = str(op["date"])
                    review_after = str(op["review_after"])
                    updates: dict[str, str | None] = {"verified": ver_date}
                    if review_after == "clear":
                        updates["review_after"] = None
                    elif review_after:
                        updates["review_after"] = review_after
                    updated_text = update_frontmatter_fields(path.read_text(encoding="utf-8"), updates)
                    bmi.parse_frontmatter(updated_text)
                    path.write_text(updated_text, encoding="utf-8")
                    rel = _track_rel(path)
                    item_results.append(
                        {
                            "op": "verify",
                            "action": "verified",
                            "id": target_id,
                            "path": rel,
                            "verified": ver_date,
                        }
                    )

                elif kind == "session":
                    s_info = _run_session_write(
                        sdate=str(op["date"]),
                        slug=str(op["slug"]),
                        author=str(op["author"]),
                        title=str(op["title"]),
                        note_body=str(op["body"]),
                        projects=list(op["projects"]),  # type: ignore[arg-type]
                        people=list(op.get("people") or []),  # type: ignore[arg-type]
                        tags=list(op["tags"]),  # type: ignore[arg-type]
                        recall_hint=str(op["recall_hint"]),
                        append=bool(op["append"]),
                    )
                    session_results.append(s_info)

            # Validate full repository consistency once after all writes are staged on disk.
            v_errors: list[str] = []
            v_warnings: list[str] = []
            new_entries = bmi.load_entries(v_errors, v_warnings)
            bmi.validate_relations(new_entries, v_errors, v_warnings)
            if v_errors:
                raise ValueError("validation failed:\n  - " + "\n  - ".join(v_errors))

            suggested_links: dict[str, list[str]] = {}
            for uid in upserted_ids:
                cands = compute_link_suggestions(new_entries, uid)
                if cands:
                    suggested_links[uid] = cands

            commit_msg = ""
            if do_commit:
                index_touched = True
                res = mcommit.commit_and_sync(
                    message=commit_message,
                    files=[] if do_all_memory else touched_rels,
                    stage_all_memory=do_all_memory,
                    do_push=do_push,
                    timeout=args.timeout,
                    lock_already_held=True,
                )
                if not res.ok:
                    if not res.committed:
                        _rollback_files_and_index(
                            list(backups_map.items()), created_dirs, touched_rels, restore_index=True
                        )
                        return res.exit_code, {"error": res.message}
                    return res.exit_code, {
                        "error": (
                            f"{res.message}\n"
                            "note: local commit was created; worktree preserved without rollback."
                        )
                    }
                commit_msg = res.message
            elif needs_index and not do_no_index:
                index_touched = True
                ok_idx, idx_out = _rebuild_index_checked()
                if not ok_idx:
                    raise ValueError(f"index rebuild failed:\n{idx_out}")
        except Exception:
            _rollback_files_and_index(
                list(backups_map.items()), created_dirs, touched_rels, restore_index=index_touched
            )
            raise

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        result: dict[str, object] = {
            "count": len(item_results) + len(session_results),
            "items": item_results,
            "sessions": session_results,
            "touched_files": touched_rels,
            "similar_active": similar_hints,
            "suggested_links": suggested_links,
            "committed": do_commit,
            "commit_result": commit_msg or None,
            "elapsed_ms": elapsed_ms,
        }
        return 0, result

    try:
        with mcommit.write_lock(timeout=args.timeout):
            code, result = _execute()
    except TimeoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if code != 0:
        print(str(result.get("error") or "batch write failed"), file=sys.stderr)
        return code

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(
        f"BATCH_OK ({len(result['items'])} memory op(s), {len(result['sessions'])} session note(s)) "
        f"[{result['elapsed_ms']}ms]"
    )
    for item in result["items"]:  # type: ignore[union-attr]
        op_name = item["op"]
        if op_name == "upsert":
            verb = "UPDATED" if item["action"] == "updated" else "WROTE"
            sup = f" (superseded `{item['superseded']}`)" if item.get("superseded") else ""
            print(f"  - {verb} `{item['id']}` -> `{item['path']}`{sup} [{item['bytes']}B]")
        elif op_name == "archive":
            print(f"  - ARCHIVED `{item['id']}` -> `{item['path']}`")
        elif op_name == "verify":
            print(f"  - VERIFIED `{item['id']}` (verified:{item['verified']}, updated preserved)")
    for s_item in result["sessions"]:  # type: ignore[union-attr]
        print(f"  - SESSION_ARCHIVED `{s_item['id']}` -> `{s_item['path']}` [{s_item['bytes']}B, excluded from L0]")
    if result["similar_active"]:
        print("Similar active records:")
        for uid, items in result["similar_active"].items():  # type: ignore[union-attr]
            ids_str = ", ".join(f"{x['id']}({x['type']})" for x in items)
            print(f"  - {uid}: {ids_str}")
    if result["suggested_links"]:
        print("Suggested links:")
        for uid, cands in result["suggested_links"].items():  # type: ignore[union-attr]
            print(f"  - {uid}: {', '.join(cands)}")
    if result["commit_result"]:
        print(result["commit_result"])
    return 0


def _replace_frontmatter_refs(
    raw_text: str,
    *,
    old_slug: str,
    new_slug: str,
    old_proj_id: str | None = None,
    new_proj_id: str | None = None,
    rename_self_id: bool = False,
) -> tuple[str, bool]:
    """Safely rewrite project slug and primary project ID references inside YAML frontmatter."""
    match = bmi.FM_RE.match(raw_text)
    if not match:
        return raw_text, False
    fm_lines = match.group(1).splitlines()
    new_lines: list[str] = []
    changed = False
    i = 0

    def _replace_list(items: list[str], old_val: str, new_val: str) -> tuple[list[str], bool]:
        if old_val not in items:
            return items, False
        out: list[str] = []
        for item in items:
            rep = new_val if item == old_val else item
            if rep not in out:
                out.append(rep)
        return out, True

    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            new_lines.append(line)
            i += 1
            continue

        key, raw_val = stripped.split(":", 1)
        key_clean = key.strip()

        if rename_self_id and key_clean == "id" and old_proj_id and new_proj_id:
            if bmi.parse_value(raw_val) == old_proj_id:
                new_lines.append(f"id: {new_proj_id}")
                changed = True
                i += 1
                continue

        if key_clean == "supersedes" and old_proj_id and new_proj_id:
            if bmi.parse_value(raw_val) == old_proj_id:
                new_lines.append(f"supersedes: {new_proj_id}")
                changed = True
                i += 1
                continue

        target_pair: tuple[str, str] | None = None
        if key_clean == "projects":
            target_pair = (old_slug, new_slug)
        elif key_clean in {"links", "contradicts"} and old_proj_id and new_proj_id:
            target_pair = (old_proj_id, new_proj_id)

        if target_pair is not None:
            o_val, n_val = target_pair
            parsed = bmi.parse_value(raw_val)
            if isinstance(parsed, list):
                replaced, did = _replace_list([str(x) for x in parsed], o_val, n_val)
                if did:
                    new_lines.append(f"{key_clean}: {format_inline_list(replaced)}")
                    changed = True
                else:
                    new_lines.append(line)
                i += 1
                continue
            if parsed is None and (not raw_val.strip() or raw_val.strip().startswith("#")):
                # Block list: preserve interleaved blank or `#` comment lines.
                raw_block: list[tuple[str, str | None]] = []
                j = i + 1
                while j < len(fm_lines):
                    b_line = fm_lines[j]
                    b_strip = b_line.strip()
                    if b_strip.startswith("- "):
                        b_val = bmi.parse_value(b_strip[2:])
                        raw_block.append((b_line, "" if b_val is None else str(b_val)))
                        j += 1
                    elif not b_strip or b_strip.startswith("#"):
                        raw_block.append((b_line, None))
                        j += 1
                    else:
                        break
                # Trim trailing blank/comment lines that belong to the next key rather than this block.
                while raw_block and raw_block[-1][1] is None:
                    raw_block.pop()
                    j -= 1
                item_vals = [v for _, v in raw_block if v is not None]
                replaced, did = _replace_list(item_vals, o_val, n_val)
                if did:
                    new_lines.append(line)
                    seen_emitted: set[str] = set()
                    for orig_b, maybe_val in raw_block:
                        if maybe_val is None:
                            new_lines.append(orig_b)
                            continue
                        rep = n_val if maybe_val == o_val else maybe_val
                        if rep in seen_emitted:
                            continue
                        seen_emitted.add(rep)
                        indent = orig_b[: len(orig_b) - len(orig_b.lstrip())]
                        new_lines.append(f"{indent}- {sanitize_scalar(rep)}")
                    changed = True
                else:
                    new_lines.append(line)
                    for orig_b, _ in raw_block:
                        new_lines.append(orig_b)
                i = j
                continue
            if isinstance(parsed, str) and parsed == o_val:
                new_lines.append(f"{key_clean}: {sanitize_scalar(n_val)}")
                changed = True
                i += 1
                continue

        new_lines.append(line)
        i += 1

    if not changed:
        return raw_text, False
    return "---\n" + "\n".join(new_lines) + "\n---\n" + raw_text[match.end() :], True


def cmd_rename_project(args: argparse.Namespace) -> int:
    """Atomically rename `projects/<old>` to `projects/<new>` and rewrite all references."""
    t0 = time.monotonic()
    old_slug = args.old_slug.strip()
    new_slug = args.new_slug.strip()
    try:
        if not bmi.ID_RE.match(old_slug) or not bmi.ID_RE.match(new_slug):
            raise ValueError("project slugs must use lowercase letters, digits, and hyphens")
        if old_slug == new_slug:
            raise ValueError("old-slug and new-slug must be different")
        if args.commit and not (args.message or "").strip():
            raise ValueError('--commit requires -m "<message>"')
        old_dir = _assert_safe_repo_path(("projects", old_slug))
        new_dir = _assert_safe_repo_path(("projects", new_slug))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def _execute() -> tuple[int, dict[str, object]]:
        if not old_dir.is_dir():
            raise ValueError(f"source project directory `projects/{old_slug}` does not exist")
        if new_dir.exists():
            raise ValueError(f"target project directory `projects/{new_slug}` already exists")

        errors: list[str] = []
        warnings: list[str] = []
        entries = bmi.load_entries(errors, warnings)
        by_id = {e.id: e for e in entries if e.id}

        old_primary_id = f"project-{old_slug}"
        new_primary_id = f"project-{new_slug}"
        old_primary_file = old_dir / f"{old_primary_id}.md"
        rename_primary = old_primary_file.is_file() and not old_primary_file.is_symlink()
        if rename_primary:
            if new_primary_id in by_id:
                raise ValueError(f"cannot rename `{old_primary_id}` -> `{new_primary_id}`: target ID already exists")
            existing_target = old_dir / f"{new_primary_id}.md"
            if existing_target.exists() or existing_target.is_symlink():
                raise ValueError(
                    f"cannot rename `{old_primary_id}.md` -> `{new_primary_id}.md`: destination file already exists"
                )
        if args.commit:
            dirty_mem = mcommit._unstaged_memory_files()
            if dirty_mem:
                raise ValueError(
                    "unstaged memory file(s) exist before rename-project --commit; commit or stash them first: "
                    + ", ".join(dirty_mem[:5])
                )

        visible = bmi.git_visible_files()
        scan_dirs = list(bmi.CONTENT_DIRS) + [bmi.SESSIONS_DIR]
        backups: list[tuple[Path, str | None]] = []
        updated_rels: list[str] = []
        moved_dir = False
        renamed_primary_paths: tuple[Path, Path] | None = None
        index_touched = False

        def _rollback_rename(restore_index: bool = False) -> None:
            for path, original in reversed(backups):
                try:
                    if original is not None and path.exists():
                        path.write_text(original, encoding="utf-8")
                except OSError:
                    pass
            if renamed_primary_paths is not None:
                src_p, dst_p = renamed_primary_paths
                if dst_p.exists() and not src_p.exists():
                    try:
                        dst_p.rename(src_p)
                    except OSError:
                        pass
            if moved_dir and new_dir.exists() and not old_dir.exists():
                try:
                    new_dir.rename(old_dir)
                except OSError:
                    pass
            if restore_index:
                subprocess.run(
                    ["git", "reset", "-q", "HEAD", "--", *mcommit._memory_dirs(), "INDEX.md", "moc"],
                    cwd=str(ROOT),
                    capture_output=True,
                    check=False,
                )
                subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "build_memory_index.py")],
                    cwd=str(ROOT),
                    capture_output=True,
                    check=False,
                )

        try:
            # 1. Move directory projects/<old> -> projects/<new> and rename primary project file if present.
            old_dir.rename(new_dir)
            moved_dir = True

            if rename_primary:
                moved_old_primary = new_dir / f"{old_primary_id}.md"
                new_primary_file = new_dir / f"{new_primary_id}.md"
                moved_old_primary.rename(new_primary_file)
                renamed_primary_paths = (moved_old_primary, new_primary_file)

            # 2. Rewrite frontmatter references across all content dirs and sessions/.
            for dirname in scan_dirs:
                base = ROOT / dirname
                if base.is_symlink() or not base.is_dir():
                    continue
                for path in sorted(base.rglob("*.md")):
                    if path.is_symlink() or path.name.startswith((".", "_")):
                        continue
                    rel = path.relative_to(ROOT).as_posix()
                    # Newly moved files under projects/<new> won't yet be in pre-move `visible`, so allow them.
                    in_new_dir = path.resolve().is_relative_to(new_dir.resolve())
                    if not in_new_dir and visible is not None and rel not in visible:
                        continue
                    _assert_safe_repo_path(Path(rel).parts)
                    orig = path.read_text(encoding="utf-8")
                    is_self = rename_primary and path.resolve() == (new_dir / f"{new_primary_id}.md").resolve()
                    rewritten, did_change = _replace_frontmatter_refs(
                        orig,
                        old_slug=old_slug,
                        new_slug=new_slug,
                        old_proj_id=old_primary_id if rename_primary else None,
                        new_proj_id=new_primary_id if rename_primary else None,
                        rename_self_id=is_self,
                    )
                    if did_change:
                        backups.append((path, orig))
                        path.write_text(rewritten, encoding="utf-8")
                        updated_rels.append(rel)

            # 3. Validate full repository relations before rebuilding index / committing.
            v_errors: list[str] = []
            v_warnings: list[str] = []
            new_entries = bmi.load_entries(v_errors, v_warnings)
            bmi.validate_relations(new_entries, v_errors, v_warnings)
            if v_errors:
                raise ValueError("validation failed after rename:\n  - " + "\n  - ".join(v_errors))

            commit_msg = ""
            if args.commit:
                index_touched = True
                stage_targets = [f"projects/{old_slug}", f"projects/{new_slug}"]
                for urel in updated_rels:
                    if urel not in stage_targets:
                        stage_targets.append(urel)
                res = mcommit.commit_and_sync(
                    message=args.message,
                    files=stage_targets,
                    do_push=args.push,
                    timeout=args.timeout,
                    lock_already_held=True,
                )
                if not res.ok:
                    if not res.committed:
                        _rollback_rename(restore_index=True)
                        return res.exit_code, {"error": res.message}
                    return res.exit_code, {
                        "error": (
                            f"{res.message}\n"
                            "note: local commit was created; worktree preserved without rollback."
                        )
                    }
                commit_msg = res.message
            else:
                index_touched = True
                ok_idx, idx_out = _rebuild_index_checked()
                if not ok_idx:
                    raise ValueError(f"index rebuild failed:\n{idx_out}")
        except Exception:
            _rollback_rename(restore_index=index_touched)
            raise

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return 0, {
            "old_slug": old_slug,
            "new_slug": new_slug,
            "renamed_primary_id": f"{old_primary_id} -> {new_primary_id}" if rename_primary else None,
            "updated_files": updated_rels,
            "committed": bool(args.commit),
            "commit_result": commit_msg or None,
            "elapsed_ms": elapsed_ms,
        }

    try:
        with mcommit.write_lock(timeout=args.timeout):
            code, payload = _execute()
    except TimeoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if code != 0:
        print(str(payload.get("error") or "rename-project failed"), file=sys.stderr)
        return code

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    id_note = f" ({payload['renamed_primary_id']})" if payload["renamed_primary_id"] else ""
    print(
        f"RENAMED project `{old_slug}` -> `{new_slug}`{id_note} "
        f"[{len(payload['updated_files'])} file(s) updated, {payload['elapsed_ms']}ms]"
    )
    if payload["commit_result"]:
        print(payload["commit_result"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory-write.sh",
        description="Single-step atomic memory writer and optional cold-archive session logger",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # upsert
    p_up = sub.add_parser("upsert", help="Create or update one memory record (with optional piggyback session note)")
    p_up.add_argument("--id", required=True, help="Memory ID (lowercase letters, digits, hyphens)")
    p_up.add_argument("--type", required=True, choices=sorted(bmi.TYPES), help="Memory type")
    p_up.add_argument("--author", required=True, help="`user` or stable agent short name")
    p_up.add_argument("--title", default="", help="Top-level heading if body lacks `# Title`")
    p_up.add_argument("--body", default=None, help="Markdown body text")
    p_up.add_argument("--body-file", default=None, help="Path to body file (`-` reads stdin)")
    p_up.add_argument("--append-update", default="", help="Append one dated update bullet to an existing record")
    p_up.add_argument("--update", action="store_true", help="Allow updating an existing same-ID record")
    p_up.add_argument("--created", default="", help="Creation date YYYY-MM-DD (default: today)")
    p_up.add_argument("--updated", default="", help="Update date YYYY-MM-DD (default: created or today)")
    p_up.add_argument("--occurred", default="", help="Optional event date YYYY-MM-DD or YYYY-MM")
    p_up.add_argument("--verified", default="", help="Optional verification date YYYY-MM-DD")
    p_up.add_argument("--review-after", default="", help="Optional review date YYYY-MM-DD or `never`")
    pin_grp = p_up.add_mutually_exclusive_group()
    pin_grp.add_argument("--pin", action="store_true", help="Pin in L0 radar (`pin: true`)")
    pin_grp.add_argument("--no-pin", action="store_true", help="Unpin when updating an existing record")
    p_up.add_argument("--projects", action="append", help="Project slug(s), repeatable or comma-separated")
    p_up.add_argument("--people", action="append", help="Person ID(s), repeatable or comma-separated")
    p_up.add_argument("--tags", action="append", help="Tag(s), repeatable or comma-separated")
    p_up.add_argument("--repos", action="append", help="Repo mapping(s) (`project` type only)")
    p_up.add_argument("--links", action="append", help="Related memory ID(s)")
    p_up.add_argument("--contradicts", action="append", help="Conflicting memory ID(s)")
    p_up.add_argument("--supersedes", default="", help="Older memory ID replaced by this record (auto-marks superseded)")
    p_up.add_argument("--source", default="", choices=("", "chat", "manual", "import"), help="Source tag")
    p_up.add_argument("--recall-hint", default="", help="Natural recall phrase")
    # Piggyback cold-archive session note
    p_up.add_argument("--session-note", default="", help="Optional concise assistant-output summary for sessions/")
    p_up.add_argument("--session-note-file", default="", help="File containing optional sessions/ summary")
    p_up.add_argument("--session-date", default="", help="Date YYYY-MM-DD for piggyback session note")
    p_up.add_argument("--session-slug", default="", help="Slug for piggyback session note (default: --id)")
    # Index & commit controls
    p_up.add_argument("--no-dup-check", action="store_true", help="Skip active similarity hint scan")
    p_up.add_argument("--reject-similar", action="store_true", help="Abort (exit 3) if a highly similar active record exists")
    p_up.add_argument("--no-index", action="store_true", help="Skip index rebuild when batching multiple writes")
    p_up.add_argument("--commit", action="store_true", help="Rebuild index and commit under write lock")
    p_up.add_argument("--all-memory", action="store_true", help="With --commit, stage all pending memory/session edits")
    p_up.add_argument("-m", "--message", default="", help="Commit message (required with --commit)")
    p_up.add_argument("--push", action="store_true", help="Push origin/main after commit (when authorized)")
    p_up.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock timeout in seconds")
    p_up.add_argument("--json", action="store_true", help="Emit JSON result with latency/size metrics")
    p_up.set_defaults(func=cmd_upsert)

    # archive
    p_ar = sub.add_parser("archive", help="Mark an existing memory record `status: archived`")
    p_ar.add_argument("id", help="Memory ID to archive")
    p_ar.add_argument("--note", default="", help="Optional one-line archive note")
    p_ar.add_argument("--date", default="", help="Archive date YYYY-MM-DD (default: today)")
    p_ar.add_argument("--no-index", action="store_true", help="Skip index rebuild")
    p_ar.add_argument("--commit", action="store_true", help="Rebuild index and commit under write lock")
    p_ar.add_argument("-m", "--message", default="", help="Commit message (required with --commit)")
    p_ar.add_argument("--push", action="store_true", help="Push origin/main after commit")
    p_ar.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock timeout in seconds")
    p_ar.set_defaults(func=cmd_archive)

    # verify
    p_ve = sub.add_parser("verify", help="Refresh `verified` date without changing `updated`")
    p_ve.add_argument("id", help="Memory ID to verify")
    p_ve.add_argument("--date", default="", help="Verification date YYYY-MM-DD (default: today)")
    p_ve.add_argument("--review-after", default="", help="Set YYYY-MM-DD, `never`, or `clear`")
    p_ve.add_argument("--commit", action="store_true", help="Commit under write lock")
    p_ve.add_argument("-m", "--message", default="", help="Commit message (required with --commit)")
    p_ve.add_argument("--push", action="store_true", help="Push origin/main after commit")
    p_ve.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock timeout in seconds")
    p_ve.set_defaults(func=cmd_verify)

    # session
    p_se = sub.add_parser("session", help="Write a standalone cold-archive note under sessions/YYYY-MM/")
    p_se.add_argument("--slug", required=True, help="Short lowercase slug (e.g. posture-video-links)")
    p_se.add_argument("--author", required=True, help="`user` or stable agent short name")
    p_se.add_argument("--date", default="", help="Session date YYYY-MM-DD (default: today)")
    p_se.add_argument("--title", default="", help="Optional heading")
    p_se.add_argument("--body", default=None, help="Concise assistant-output summary")
    p_se.add_argument("--body-file", default=None, help="Path to summary file (`-` reads stdin)")
    p_se.add_argument("--projects", action="append", help="Optional project slug(s)")
    p_se.add_argument("--tags", action="append", help="Optional retrieval tag(s)")
    p_se.add_argument("--recall-hint", default="", help="Optional recall phrase")
    p_se.add_argument("--append", action="store_true", help="Append to existing same-date/same-slug note")
    p_se.add_argument("--commit", action="store_true", help="Commit under write lock")
    p_se.add_argument("-m", "--message", default="", help="Commit message (required with --commit)")
    p_se.add_argument("--push", action="store_true", help="Push origin/main after commit")
    p_se.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock timeout in seconds")
    p_se.add_argument("--json", action="store_true", help="Emit JSON result with latency/size metrics")
    p_se.set_defaults(func=cmd_session)

    # batch
    p_ba = sub.add_parser(
        "batch",
        help="Atomically apply multiple memory ops + optional session archive from JSON under one lock and commit",
    )
    p_ba.add_argument("--input-file", default="-", help="JSON payload path (default: `-` reads stdin)")
    p_ba.add_argument("--no-dup-check", action="store_true", help="Skip active similarity hint scan")
    p_ba.add_argument("--reject-similar", action="store_true", help="Abort (exit 3) if any new item has a highly similar active record")
    p_ba.add_argument("--no-index", action="store_true", help="Skip index rebuild when not committing")
    p_ba.add_argument("--commit", action="store_true", help="Rebuild index and commit all touched files under write lock")
    p_ba.add_argument("--all-memory", action="store_true", help="With --commit, stage all pending memory/session edits")
    p_ba.add_argument("-m", "--message", default="", help="Commit message (required with --commit)")
    p_ba.add_argument("--push", action="store_true", help="Push origin/main after commit (when authorized)")
    p_ba.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock timeout in seconds")
    p_ba.add_argument("--json", action="store_true", help="Emit JSON result with latency/size metrics")
    p_ba.set_defaults(func=cmd_batch)

    # rename-project
    p_rp = sub.add_parser(
        "rename-project",
        help="Atomically rename projects/<old> to projects/<new> and rewrite all references",
    )
    p_rp.add_argument("old_slug", help="Existing project slug")
    p_rp.add_argument("new_slug", help="New project slug")
    p_rp.add_argument("--commit", action="store_true", help="Rebuild index and commit all renamed/updated files")
    p_rp.add_argument("-m", "--message", default="", help="Commit message (required with --commit)")
    p_rp.add_argument("--push", action="store_true", help="Push origin/main after commit")
    p_rp.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock timeout in seconds")
    p_rp.add_argument("--json", action="store_true", help="Emit JSON result")
    p_rp.set_defaults(func=cmd_rename_project)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
