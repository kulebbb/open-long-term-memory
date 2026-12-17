#!/usr/bin/env python3
"""Single-step atomic memory writer, duplicate/link advisor, and cold-archive session logger.

Collapses the multi-step manual shell workflow (sync -> ls/rg dedup -> draft YAML ->
mark superseded -> suggest links -> rebuild index -> locked commit) into one deterministic
standard-library CLI while preserving strict schema, secret, and lock safety.

Usage:
  python3 scripts/memory_write.py upsert --id <id> --type <type> --author <name> ...
  python3 scripts/memory_write.py archive <id> [--note "<reason>"] [--commit -m "<msg>"]
  python3 scripts/memory_write.py verify <id> [--date YYYY-MM-DD] [--review-after DATE|never|clear] [--commit -m "<msg>"]
  python3 scripts/memory_write.py session --slug <slug> --author <name> [--date YYYY-MM-DD] ...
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
            "reasons": reasons,
            "summary": entry.summary,
        }
        for _, entry, reasons in scored[:DUP_LIMIT]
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

        projects = split_csv_args(args.projects)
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

        dest_path = target_path_for(mtype, target_id, projects)
        append_update = (args.append_update or "").strip()
        if append_update and (args.body is not None or args.body_file is not None):
            raise ValueError("--append-update cannot be combined with --body or --body-file")
        body_in = read_body_input(args.body, args.body_file, required=not bool(append_update))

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
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def _execute() -> tuple[int, dict[str, object]]:
        errors: list[str] = []
        warnings: list[str] = []
        entries = bmi.load_entries(errors, warnings)
        by_id = {e.id: e for e in entries if e.id}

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
        created_parent = not dest_path.parent.exists()

        eff_updated = updated_arg or created_arg or today_str
        eff_created = created_arg or eff_updated

        if dest_backup is not None:
            old_fm, old_body = bmi.parse_frontmatter(dest_backup)
            preserved_created = str(old_fm.get("created") or "").strip()
            preserved_verified = str(old_fm.get("verified") or "").strip()
            preserved_occurred = str(old_fm.get("occurred") or "").strip()
            preserved_review = str(old_fm.get("review_after") or "").strip()
            preserved_pin = str(old_fm.get("pin") or "").strip().lower() == "true"
            raw_confirm = old_fm.get("confirm_required")
            if raw_confirm is not None and str(raw_confirm).strip().lower() in {"true", "false"}:
                confirm_val: bool | None = str(raw_confirm).strip().lower() == "true"
            else:
                confirm_val = True if mtype in {"profile", "person"} else None

            eff_created = preserved_created or eff_created
            verified_val = verified_arg or preserved_verified
            occurred_val = occurred_arg or preserved_occurred
            review_val = review_after_arg or preserved_review
            pin_val = True if args.pin else (False if args.no_pin else preserved_pin)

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
            else:
                projects_use = projects if projects else old_projects
                people_use = people if people else old_people
                tags_use = tags if tags else old_tags
                repos_use = repos if repos else old_repos
                links_use = links if links else old_links
                contradicts_use = contradicts if contradicts else old_contradicts
                final_body = ensure_heading(body_in, args.title, target_id)

            supersedes_use = supersedes or str(old_fm.get("supersedes") or "").strip()
            recall_use = (args.recall_hint or "").strip() or str(old_fm.get("recall_hint") or "").strip()
            source_use = args.source or str(old_fm.get("source") or "chat").strip()
        else:
            verified_val = verified_arg
            occurred_val = occurred_arg
            review_val = review_after_arg
            pin_val = bool(args.pin)
            confirm_val = True if mtype in {"profile", "person"} else None
            projects_use = projects
            people_use = people
            tags_use = tags
            repos_use = repos
            links_use = links
            contradicts_use = contradicts
            supersedes_use = supersedes
            recall_use = (args.recall_hint or "").strip()
            source_use = args.source or "chat"
            final_body = ensure_heading(body_in, args.title, target_id)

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

        # Write target, optional superseded target, and optional piggyback session note atomically.
        session_info: tuple[str, Path, str | None, bool, int] | None = None
        backups: list[tuple[Path, str | None]] = []
        created_dirs: list[Path] = []
        touched_rels: list[str] = []
        index_touched = False

        try:
            if created_parent:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.append(dest_path.parent)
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
                if session_info[3]:
                    created_dirs.append(session_info[1].parent)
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
            sid, dest, backup, created_parent, nbytes = _write_or_append_session(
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
            created_dirs = [dest.parent] if created_parent else []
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

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
