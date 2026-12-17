#!/usr/bin/env python3
"""Multi-agent candidate memory inbox (`inbox/`) and stateless locked merger.

Isolates concurrent agent trial-and-error from durable `main` memory:
  - Parallel agents / worktrees / subagents treat `main` as read-only and submit
    unverified findings into `.gitignore`d `inbox/` via `propose` (lock-free).
  - Any merger role (coordinator, wrap-up session, or periodic sweep) inspects
    candidates against similar `active` records in `main`, checks verification
    evidence, and serially promotes or drops them under the write lock.

Usage:
  python3 scripts/memory_inbox.py propose --id <id> --type <type> --author <name> ...
  python3 scripts/memory_inbox.py list [--project <slug>] [--ready-only]
  python3 scripts/memory_inbox.py inspect <proposal_id>
  python3 scripts/memory_inbox.py promote <proposal_id> [--supersede <old>] [--contradict <other>] [--commit]
  python3 scripts/memory_inbox.py drop <proposal_id> [--reason "<reason>"]
  python3 scripts/memory_inbox.py prune [--days 14] [--orphaned] [--apply]
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import build_memory_index as bmi
import memory_commit as mcommit
import memory_ctx as mctx

ROOT = bmi.ROOT
INBOX_DIR = ROOT / "inbox"
DEFAULT_LOCK_TIMEOUT = mcommit.DEFAULT_LOCK_TIMEOUT

VERIFICATIONS = mctx.VERIFICATIONS
VALID_VERIFIED = mctx.VALID_VERIFIED
GENERIC_AUTHORS = {"ai", "assistant", "bot", "agent", "llm", "unknown", "model"}

TYPE_DIRS = {
    "profile": "profile",
    "person": "people",
    "decision": "decisions",
    "journal": "journal",
    "open-loop": "open-loops",
}

SIMILAR_LIMIT = 5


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


def parse_proposal_file(path: Path) -> tuple[dict[str, object], str]:
    raw = path.read_text(encoding="utf-8")
    fields, body = bmi.parse_frontmatter(raw)
    return fields, body.strip()


def as_list(val: object) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    s = str(val).strip()
    return [s] if s else []


def as_str(val: object) -> str:
    if val is None:
        return ""
    return str(val).strip()


def detect_git_provenance(cwd_str: str) -> tuple[str, str]:
    """Best-effort detection of the caller's Git root and branch."""
    if not cwd_str:
        return "", ""
    target = Path(cwd_str)
    if not target.exists():
        return "", ""
    try:
        top = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
        branch = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
        return top, branch
    except (OSError, subprocess.SubprocessError):
        return "", ""


def check_source_branch_status(source_repo: str, source_branch: str) -> str:
    """Check whether a non-main source branch still exists in its local repo."""
    if not source_repo or not source_branch or source_branch in {"main", "master", "HEAD"}:
        return ""
    repo_path = Path(source_repo)
    if not repo_path.exists():
        return "source-repo-missing"
    try:
        exists = (
            subprocess.run(
                ["git", "-C", str(repo_path), "show-ref", "--verify", "--quiet", f"refs/heads/{source_branch}"],
                capture_output=True,
                timeout=2,
                check=False,
            ).returncode
            == 0
        )
        return "branch-active" if exists else "branch-deleted"
    except (OSError, subprocess.SubprocessError):
        return ""


def list_proposal_paths() -> list[Path]:
    if not INBOX_DIR.is_dir():
        return []
    paths = [
        p
        for p in INBOX_DIR.iterdir()
        if not p.is_symlink() and p.is_file() and p.suffix == ".md" and not p.name.startswith(".")
    ]
    return sorted(paths, key=lambda p: p.name)


def resolve_proposal_path(proposal_ref: str) -> Path:
    ref = proposal_ref.strip()
    if not ref:
        raise ValueError("missing proposal_id")
    if "/" in ref or "\\" in ref or ref.startswith("."):
        raise ValueError(f"invalid proposal_id: `{ref}`")
    name = ref if ref.endswith(".md") else f"{ref}.md"
    exact = INBOX_DIR / name
    if exact.is_file() and not exact.is_symlink():
        return exact
    matches = [p for p in list_proposal_paths() if p.stem.startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(p.stem for p in matches[:5])
        raise ValueError(f"prefix `{ref}` matched multiple proposals; use the full ID: {names}")
    raise FileNotFoundError(f"proposal `{proposal_ref}` not found in inbox/")


def check_no_secrets(full_text: str) -> None:
    """Scan the entire rendered document to reject secrets in any field or body."""
    if not full_text:
        return
    _, found = mctx.redact_secrets(full_text)
    if found:
        raise ValueError(
            "secret-like token detected (e.g. sk- / ghp_ / AKIA); refused to write. Redact and retry."
        )


def render_proposal_markdown(meta: dict[str, object], body: str) -> str:
    lines = ["---"]
    scalar_order = (
        "proposal_id",
        "target_id",
        "type",
        "created",
        "occurred",
        "pin",
        "author",
        "verification",
        "evidence",
        "source",
        "source_repo",
        "source_branch",
        "recall_hint",
        "supersedes",
        "review_after",
    )
    list_order = ("projects", "people", "repos", "tags", "links", "contradicts")

    for k in scalar_order:
        val = meta.get(k)
        if val is None or val == "":
            continue
        if k == "pin":
            if str(val).strip().lower() == "true":
                lines.append("pin: true")
            elif str(val).strip().lower() == "false":
                lines.append("pin: false")
            continue
        lines.append(f"{k}: {sanitize_scalar(str(val))}")
    for k in list_order:
        items = as_list(meta.get(k))
        if items:
            lines.append(f"{k}: {format_inline_list(items)}")
    lines.append("---")
    lines.append("")
    lines.append(body.strip())
    lines.append("")
    return "\n".join(lines)


def render_target_markdown(
    fields: dict[str, object],
    body: str,
    today_str: str,
    *,
    preserved_created: str = "",
    preserved_verified: str = "",
    preserved_occurred: str = "",
    preserved_review_after: str = "",
    preserved_pin: bool = False,
    preserved_confirm: bool | None = None,
) -> str:
    mtype = as_str(fields["type"])
    created_val = preserved_created or as_str(fields.get("created")) or today_str
    occurred_raw = as_str(fields.get("occurred"))
    occurred_val = occurred_raw or preserved_occurred
    review_after = as_str(fields.get("review_after")) or preserved_review_after

    raw_pin = as_str(fields.get("pin")).lower()
    if raw_pin == "true":
        pin_val = True
    elif raw_pin == "false":
        pin_val = False
    else:
        pin_val = preserved_pin

    lines = [
        "---",
        f"id: {as_str(fields['target_id'])}",
        f"type: {mtype}",
        "status: active",
        f"created: {created_val}",
        f"updated: {today_str}",
    ]
    if occurred_val and bmi.valid_occurred(occurred_val):
        lines.append(f"occurred: {occurred_val}")
    if preserved_verified and bmi.valid_date(preserved_verified):
        lines.append(f"verified: {preserved_verified}")
    if review_after:
        lines.append(f"review_after: {sanitize_scalar(review_after)}")
    if pin_val:
        lines.append("pin: true")
    lines.append(f"author: {sanitize_scalar(as_str(fields['author']))}")

    for lk in ("tags", "projects", "people", "repos", "links", "contradicts"):
        items = as_list(fields.get(lk))
        if lk == "repos" and mtype != "project":
            continue
        if items:
            lines.append(f"{lk}: {format_inline_list(items)}")

    supersedes = as_str(fields.get("supersedes"))
    if supersedes:
        lines.append(f"supersedes: {supersedes}")

    source = as_str(fields.get("source")) or "chat"
    lines.append(f"source: {sanitize_scalar(source)}")

    recall_hint = as_str(fields.get("recall_hint"))
    if recall_hint:
        lines.append(f"recall_hint: {sanitize_scalar(recall_hint)}")

    if preserved_confirm is True or (preserved_confirm is None and mtype in {"profile", "person"}):
        lines.append("confirm_required: true")
    elif preserved_confirm is False:
        lines.append("confirm_required: false")

    lines.append("---")
    lines.append("")
    body_clean = body.strip()
    evidence = normalize_single_line(as_str(fields.get("evidence")))
    ver = as_str(fields.get("verification"))
    if evidence and evidence not in body_clean:
        body_clean = f"{body_clean}\n\n> Verification ({ver}): {evidence}"
    lines.append(body_clean)
    lines.append("")
    return "\n".join(lines)


def _assert_safe_repo_path(rel_parts: tuple[str, ...]) -> Path:
    """Reject any symbolic link along the path chain and ensure target stays under ROOT."""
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


def target_path_for(fields: dict[str, object], override_project: str = "") -> Path:
    mtype = as_str(fields.get("type"))
    target_id = as_str(fields.get("target_id"))
    if mtype not in bmi.TYPES:
        raise ValueError(f"unsupported memory type: `{mtype}`")
    if not bmi.ID_RE.match(target_id):
        raise ValueError(f"invalid target_id `{target_id}`; use lowercase letters, digits, and hyphens")

    if mtype == "project":
        projects = as_list(fields.get("projects"))
        slug = override_project.strip() or (projects[0] if len(projects) == 1 else "")
        if not slug or not bmi.ID_RE.match(slug):
            raise ValueError("type=project requires a single valid project slug (--projects <slug>)")
        base_dir = _assert_safe_repo_path(("projects", slug))
        dest = _assert_safe_repo_path(("projects", slug, f"{target_id}.md"))
    else:
        base_dir = _assert_safe_repo_path((TYPE_DIRS[mtype],))
        dest = _assert_safe_repo_path((TYPE_DIRS[mtype], f"{target_id}.md"))

    if not dest.is_relative_to(base_dir):
        raise ValueError(f"target path escapes content directory: `{dest}`")
    return dest


def mark_entry_superseded(old_path: Path, today_str: str) -> str:
    """Update an existing entry's status to superseded and return its original text."""
    original = old_path.read_text(encoding="utf-8")
    match = bmi.FM_RE.match(original)
    if not match:
        raise ValueError(f"existing entry lacks valid frontmatter: {old_path}")
    fm_lines = match.group(1).splitlines()
    new_lines: list[str] = []
    saw_status = False
    saw_updated = False
    for line in fm_lines:
        if re.match(r"^\s*status\s*:", line):
            new_lines.append("status: superseded")
            saw_status = True
        elif re.match(r"^\s*updated\s*:", line):
            new_lines.append(f"updated: {today_str}")
            saw_updated = True
        else:
            new_lines.append(line)
    if not saw_status:
        new_lines.append("status: superseded")
    if not saw_updated:
        new_lines.append(f"updated: {today_str}")
    updated_text = "---\n" + "\n".join(new_lines) + "\n---\n" + original[match.end() :]
    old_path.write_text(updated_text, encoding="utf-8")
    return original


def find_similar_active_entries(
    fields: dict[str, object], body: str, entries: list[bmi.Entry]
) -> list[tuple[int, bmi.Entry, list[str]]]:
    """Rank active entries in main that overlap by ID, anchor, tag, or keywords."""
    active = [e for e in entries if e.status == "active"]
    if not active:
        return []

    p_projects = set(as_list(fields.get("projects")))
    p_tags = {t.lower() for t in as_list(fields.get("tags"))}
    p_target_id = as_str(fields.get("target_id")).lower()
    p_type = as_str(fields.get("type"))
    p_hint = as_str(fields.get("recall_hint"))
    p_title = bmi.title_of(body, "")
    p_summary = bmi.summary_of(body)

    raw_blob = " ".join([p_target_id.replace("-", " "), p_hint, p_title, p_summary])
    tokens: list[str] = []
    for tok in mctx.TOKEN_SPLIT_RE.split(raw_blob):
        t = tok.strip().lower()
        if len(t) >= 2 and t not in tokens:
            tokens.append(t)
    tokens = tokens[:12]

    scored: list[tuple[int, bmi.Entry, list[str]]] = []
    for entry in active:
        score = 0
        reasons: list[str] = []
        if entry.id.lower() == p_target_id:
            score += 500
            reasons.append("same-id")
        shared_proj = p_projects & set(entry.projects)
        if shared_proj:
            score += 40 * len(shared_proj)
            reasons.append("project:" + ",".join(sorted(shared_proj)))
        shared_tags = p_tags & {t.lower() for t in entry.tags}
        if shared_tags:
            score += 20 * len(shared_tags)
            reasons.append("tags:" + ",".join(sorted(shared_tags)))

        _, e_body = mctx.read_entry_detail(entry)
        e_body_lower = e_body.lower()
        kw_hits = 0
        for tok in tokens:
            s = mctx.score_entry_for_term(entry, e_body_lower, tok)
            if s > 0:
                score += min(s, 30)
                kw_hits += 1
        if kw_hits:
            reasons.append(f"keywords:{kw_hits}")
        if entry.type == p_type and score > 0:
            score += 10
        if score >= 30:
            scored.append((score, entry, reasons))

    scored.sort(key=lambda item: (item[0], item[1].updated, item[1].id), reverse=True)
    return scored[:SIMILAR_LIMIT]


def _write_unique_proposal(content_builder) -> tuple[str, Path]:
    """Create a proposal atomically via O_CREAT|O_EXCL to prevent same-second collisions."""
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    for _ in range(16):
        rand = secrets.token_hex(4)
        proposal_id = f"prop-{ts}-{rand}"
        final_path = INBOX_DIR / f"{proposal_id}.md"
        content = content_builder(proposal_id)
        try:
            fd = os.open(str(final_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            return proposal_id, final_path
        except Exception:
            final_path.unlink(missing_ok=True)
            raise
    raise RuntimeError("failed to allocate a unique proposal_id; retry")


def cmd_propose(args: argparse.Namespace) -> int:
    target_id = args.id.strip()
    if not bmi.ID_RE.match(target_id):
        print(f"error: invalid --id `{target_id}`; use lowercase letters, digits, and hyphens", file=sys.stderr)
        return 2

    mtype = args.type
    if mtype not in bmi.TYPES:
        print(f"error: invalid --type `{mtype}`", file=sys.stderr)
        return 2

    author = args.author.strip()
    if not author or author.lower() in GENERIC_AUTHORS:
        print(
            "error: --author must be `user` or a specific agent name (never generic AI/assistant/bot)",
            file=sys.stderr,
        )
        return 2

    ver = args.verification
    evidence = normalize_single_line(args.evidence or "")
    if ver != "unverified" and not evidence:
        print(f"error: verification={ver} requires --evidence", file=sys.stderr)
        return 2

    if args.review_after and args.review_after != "never" and not bmi.valid_date(args.review_after):
        print(f"error: --review-after must be YYYY-MM-DD or `never`; got `{args.review_after}`", file=sys.stderr)
        return 2

    occurred = (args.occurred or "").strip()
    if occurred and not bmi.valid_occurred(occurred):
        print(f"error: --occurred must be YYYY-MM-DD or YYYY-MM; got `{occurred}`", file=sys.stderr)
        return 2

    projects = split_csv_args(args.projects)
    if mtype == "project":
        if len(projects) != 1 or not bmi.ID_RE.match(projects[0]):
            print("error: type=project requires a single valid slug via --projects <slug>", file=sys.stderr)
            return 2

    repos = split_csv_args(args.repos)
    if repos and mtype != "project":
        print("error: --repos is only allowed for type=project", file=sys.stderr)
        return 2

    supersedes = (args.supersedes or "").strip()
    links = split_csv_args(args.links)
    contradicts = split_csv_args(args.contradicts)
    if supersedes == target_id or target_id in links or target_id in contradicts:
        print(f"error: relation fields cannot point to self `{target_id}`", file=sys.stderr)
        return 2

    body = ""
    if args.body_file:
        try:
            if args.body_file == "-":
                body = sys.stdin.read()
            else:
                body = Path(args.body_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"error: failed to read --body-file: {exc}", file=sys.stderr)
            return 2
    elif args.body:
        body = args.body
    else:
        print("error: provide body content via --body or --body-file (`-` reads stdin)", file=sys.stderr)
        return 2

    body = body.strip()
    if not body:
        print("error: proposal body cannot be empty", file=sys.stderr)
        return 2

    src_cwd = args.source_cwd or args.caller_pwd or ""
    det_repo, det_branch = detect_git_provenance(src_cwd)
    src_branch = (args.source_branch or det_branch).strip()

    base_meta: dict[str, object] = {
        "target_id": target_id,
        "type": mtype,
        "created": date.today().isoformat(),
        "occurred": occurred,
        "pin": "true" if args.pin else "",
        "author": author,
        "verification": ver,
        "evidence": evidence,
        "source": args.source,
        "source_repo": det_repo,
        "source_branch": src_branch,
        "recall_hint": (args.recall_hint or "").strip(),
        "supersedes": supersedes,
        "review_after": (args.review_after or "").strip(),
        "projects": projects,
        "people": split_csv_args(args.people),
        "repos": repos,
        "tags": split_csv_args(args.tags),
        "links": links,
        "contradicts": contradicts,
    }

    preview = render_proposal_markdown({**base_meta, "proposal_id": "prop-preview"}, body)
    try:
        check_no_secrets(preview)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def _build(pid: str) -> str:
        return render_proposal_markdown({**base_meta, "proposal_id": pid}, body)

    proposal_id, _ = _write_unique_proposal(_build)
    ok, status_desc = mctx.proposal_readiness(base_meta)
    flag = "ready" if ok else "needs-verification"
    print(f"PROPOSED {proposal_id} -> target:{target_id} [{mtype} | {flag}: {status_desc}] `inbox/{proposal_id}.md`")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    paths = list_proposal_paths()
    if not paths:
        print("[INBOX] No pending proposals.")
        return 0

    rows: list[tuple[bool, str]] = []
    ready_cnt = 0
    for path in paths:
        try:
            fields, body = parse_proposal_file(path)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            rows.append((False, f"- {path.stem} [parse-error] — {exc}"))
            continue

        projects = as_list(fields.get("projects"))
        if args.project and args.project not in projects:
            continue

        ok, status_desc = mctx.proposal_readiness(fields)
        if args.ready_only and not ok:
            continue
        if ok:
            ready_cnt += 1

        br_state = check_source_branch_status(
            as_str(fields.get("source_repo")), as_str(fields.get("source_branch"))
        )
        br_note = " [!source-branch-deleted]" if br_state == "branch-deleted" else ""
        pid = as_str(fields.get("proposal_id")) or path.stem
        tid = as_str(fields.get("target_id"))
        mtype = as_str(fields.get("type"))
        author = as_str(fields.get("author"))
        created = as_str(fields.get("created"))
        proj_str = f" proj:{','.join(projects)}" if projects else ""
        summary = bmi.summary_of(body) or bmi.title_of(body, tid)
        tag = "ready" if ok else "needs-verification"
        rows.append(
            (
                ok,
                f"- {pid} [{tag} | {mtype} | {status_desc}]{br_note} -> `{tid}` ({author}, {created}{proj_str}) — {summary}",
            )
        )

    if not rows:
        print("[INBOX] No proposals matched the filter.")
        return 0

    print(f"[INBOX] {len(rows)} pending proposal(s) ({ready_cnt} ready to promote):")
    for _, line in sorted(rows, key=lambda item: (not item[0], item[1])):
        print(line)
    print("Next: run `sh scripts/memory-inbox.sh inspect <proposal_id>` before promote or drop.")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    try:
        path = resolve_proposal_path(args.proposal_id)
        fields, body = parse_proposal_file(path)
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    pid = as_str(fields.get("proposal_id")) or path.stem
    tid = as_str(fields.get("target_id"))
    mtype = as_str(fields.get("type"))
    author = as_str(fields.get("author"))
    created = as_str(fields.get("created"))
    evidence = as_str(fields.get("evidence")) or "(none)"
    src_branch = as_str(fields.get("source_branch"))
    src_repo = as_str(fields.get("source_repo"))
    ok, status_desc = mctx.proposal_readiness(fields)
    br_state = check_source_branch_status(src_repo, src_branch)

    print(f"=== Proposal [{pid}] -> target: `{tid}` ({mtype}) ===")
    print(f"Author: {author} | Created: {created} | Gate: {'[READY]' if ok else '[BLOCKED]'} {status_desc}")
    print(f"Evidence: {evidence}")
    if src_branch:
        br_extra = f" ({br_state})" if br_state else ""
        print(f"Origin: branch `{src_branch}`{br_extra} @ `{src_repo or 'unknown'}`")
    for lk in ("projects", "people", "tags", "links", "contradicts"):
        vals = as_list(fields.get(lk))
        if vals:
            print(f"{lk}: {', '.join(vals)}")
    if as_str(fields.get("supersedes")):
        print(f"supersedes: {as_str(fields.get('supersedes'))}")
    print("\n--- Proposal body ---")
    safe_body, had_secret = mctx.redact_secrets(body)
    print(safe_body)
    if had_secret:
        print("warning: secret-like string detected; clean before promoting!", file=sys.stderr)

    errors: list[str] = []
    warnings: list[str] = []
    entries = bmi.load_entries(errors, warnings)
    by_id = {e.id: e for e in entries}

    print("\n--- Conflict & similarity scan against main ---")
    if tid in by_id:
        existing = by_id[tid]
        print(
            f"[ID-CONFLICT] `{existing.id}` already exists [{existing.status}, updated:{existing.updated}] "
            f"`{existing.path}` — {existing.summary}"
        )
    similar = find_similar_active_entries(fields, body, entries)
    if not similar:
        print("No closely similar active records found (likely a new fact).")
    else:
        for _, entry, reasons in similar:
            reason_str = " / ".join(reasons)
            print(
                f"- {entry.id} [{entry.type}, updated:{entry.updated}] `{entry.path}` "
                f"(match: {reason_str}) — {entry.summary}"
            )

    print("\n--- Resolution commands ---")
    print(f"  1) New & verified: sh scripts/memory-inbox.sh promote {pid} --commit")
    print(f"  2) Supersedes old: sh scripts/memory-inbox.sh promote {pid} --supersede <old-id> --commit")
    print(f"  3) Mark conflict:  sh scripts/memory-inbox.sh promote {pid} --contradict <other-id> --commit")
    print(f'  4) Discard:        sh scripts/memory-inbox.sh drop {pid} --reason "<why>"')
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    try:
        with mcommit.write_lock(timeout=args.timeout):
            prop_path = resolve_proposal_path(args.proposal_id)
            fields, body = parse_proposal_file(prop_path)

            if args.verify:
                fields["verification"] = args.verify
            if args.evidence:
                fields["evidence"] = normalize_single_line(args.evidence)
            if args.supersede:
                fields["supersedes"] = args.supersede.strip()
            if args.contradict:
                merged_c = as_list(fields.get("contradicts"))
                for cid in split_csv_args(args.contradict):
                    if cid not in merged_c:
                        merged_c.append(cid)
                fields["contradicts"] = merged_c
            if args.link:
                merged_l = as_list(fields.get("links"))
                for lid in split_csv_args(args.link):
                    if lid not in merged_l:
                        merged_l.append(lid)
                fields["links"] = merged_l

            mtype = as_str(fields.get("type"))
            target_id = as_str(fields.get("target_id"))
            author = as_str(fields.get("author"))

            if mtype not in bmi.TYPES:
                raise ValueError(f"invalid proposal type: `{mtype}`")
            if not bmi.ID_RE.match(target_id):
                raise ValueError(f"invalid target_id `{target_id}`; use lowercase letters, digits, and hyphens")
            if not author or author.lower() in GENERIC_AUTHORS:
                raise ValueError("proposal author is missing or generic (AI/assistant/bot)")
            occurred_raw = as_str(fields.get("occurred"))
            if occurred_raw and not bmi.valid_occurred(occurred_raw):
                raise ValueError(f"proposal `occurred` must be YYYY-MM-DD or YYYY-MM; got `{occurred_raw}`")
            pin_raw = as_str(fields.get("pin")).lower()
            if pin_raw and pin_raw not in {"true", "false"}:
                raise ValueError(f"proposal `pin` must be `true` or `false`; got `{pin_raw}`")

            if args.project:
                if mtype != "project":
                    raise ValueError("--project is only valid for type=project proposals")
                proj_slug = args.project.strip()
                if not bmi.ID_RE.match(proj_slug):
                    raise ValueError(f"invalid --project slug `{proj_slug}`")
                fields["projects"] = [proj_slug]

            ok, status_desc = mctx.proposal_readiness(fields)
            if not ok:
                print(f"error: verification gate failed — {status_desc}", file=sys.stderr)
                print(
                    'hint: supply `--verify <mode> --evidence "<details>"` once verified, or discard with `drop`.',
                    file=sys.stderr,
                )
                return 2

            supersede_id = as_str(fields.get("supersedes"))
            contradicts = as_list(fields.get("contradicts"))
            links = as_list(fields.get("links"))
            if supersede_id == target_id or target_id in contradicts or target_id in links:
                raise ValueError(f"relation fields cannot point to self `{target_id}`")

            today_str = date.today().isoformat()
            errors: list[str] = []
            warnings: list[str] = []
            entries = bmi.load_entries(errors, warnings)
            by_id = {e.id: e for e in entries}

            dest_path = target_path_for(fields, override_project=args.project or "")

            if target_id in by_id:
                existing_entry = by_id[target_id]
                if not args.update:
                    print(
                        f"error: `{target_id}` already exists in main ({existing_entry.path}); "
                        "pass --update to refresh it, or choose a new ID with --supersede.",
                        file=sys.stderr,
                    )
                    return 2
                existing_abs = (ROOT / existing_entry.path).resolve()
                if existing_abs != dest_path:
                    print(
                        f"error: `{target_id}` already exists at `{existing_entry.path}` "
                        f"(type `{existing_entry.type}`); cannot update across different type or directory.",
                        file=sys.stderr,
                    )
                    return 2
                if existing_entry.status != "active":
                    print(
                        f"error: `{target_id}` is `{existing_entry.status}`; cannot silently reactivate "
                        "via promote --update (create a new record instead).",
                        file=sys.stderr,
                    )
                    return 2

            old_entry_path: Path | None = None
            old_entry_backup: str | None = None
            if supersede_id:
                if supersede_id not in by_id:
                    raise ValueError(f"--supersede target `{supersede_id}` does not exist")
                if by_id[supersede_id].status != "active":
                    raise ValueError(
                        f"--supersede target `{supersede_id}` is already `{by_id[supersede_id].status}`"
                    )
                old_entry_path = _assert_safe_repo_path(Path(by_id[supersede_id].path).parts)

            for cid in contradicts:
                if cid not in by_id:
                    raise ValueError(f"--contradict target `{cid}` does not exist")

            if dest_path.exists() and not args.update:
                print(
                    f"error: destination already exists `{dest_path.relative_to(ROOT)}`; pass --update to overwrite",
                    file=sys.stderr,
                )
                return 2

            dest_backup = dest_path.read_text(encoding="utf-8") if dest_path.exists() else None
            preserved_created = ""
            preserved_verified = ""
            preserved_occurred = ""
            preserved_review_after = ""
            preserved_pin = False
            preserved_confirm: bool | None = None
            if dest_backup is not None and args.update:
                try:
                    old_fm, _ = bmi.parse_frontmatter(dest_backup)
                    old_status = as_str(old_fm.get("status"))
                    if old_status and old_status != "active":
                        print(
                            f"error: `{target_id}` is `{old_status}`; cannot silently reactivate "
                            "via promote --update (create a new record instead).",
                            file=sys.stderr,
                        )
                        return 2
                    preserved_created = as_str(old_fm.get("created"))
                    preserved_verified = as_str(old_fm.get("verified"))
                    preserved_occurred = as_str(old_fm.get("occurred"))
                    preserved_review_after = as_str(old_fm.get("review_after"))
                    preserved_pin = as_str(old_fm.get("pin")).lower() == "true"
                    raw_confirm = old_fm.get("confirm_required")
                    if raw_confirm is not None and str(raw_confirm).strip().lower() in {"true", "false"}:
                        preserved_confirm = str(raw_confirm).strip().lower() == "true"
                except ValueError:
                    pass

            rendered = render_target_markdown(
                fields,
                body,
                today_str,
                preserved_created=preserved_created,
                preserved_verified=preserved_verified,
                preserved_occurred=preserved_occurred,
                preserved_review_after=preserved_review_after,
                preserved_pin=preserved_pin,
                preserved_confirm=preserved_confirm,
            )
            check_no_secrets(rendered)

            created_dirs = _missing_ancestors(dest_path.parent)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            touched_rels = [dest_path.relative_to(ROOT).as_posix()]
            if old_entry_path is not None and old_entry_path != dest_path:
                touched_rels.append(old_entry_path.relative_to(ROOT).as_posix())

            def _rollback_files(restore_index: bool = False, unstage: bool = False) -> None:
                if dest_backup is None:
                    dest_path.unlink(missing_ok=True)
                    for d in reversed(created_dirs):
                        try:
                            d.rmdir()
                        except OSError:
                            pass
                else:
                    dest_path.write_text(dest_backup, encoding="utf-8")
                if old_entry_path is not None and old_entry_backup is not None:
                    old_entry_path.write_text(old_entry_backup, encoding="utf-8")
                if unstage:
                    reset_paths = list(touched_rels)
                    if restore_index:
                        reset_paths.extend(["INDEX.md", "moc"])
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

            try:
                dest_path.write_text(rendered, encoding="utf-8")
                if old_entry_path is not None and old_entry_path != dest_path:
                    old_entry_backup = mark_entry_superseded(old_entry_path, today_str)

                val_errors: list[str] = []
                val_warnings: list[str] = []
                new_entries = bmi.load_entries(val_errors, val_warnings)
                bmi.validate_relations(new_entries, val_errors, val_warnings)
                if val_errors:
                    raise ValueError("schema validation failed:\n  - " + "\n  - ".join(val_errors))
            except Exception:
                _rollback_files()
                raise

            if args.commit:
                commit_msg = (args.message or "").strip() or f"memory({mtype}): promote {target_id}"
                res = mcommit.commit_and_sync(
                    message=commit_msg,
                    files=touched_rels,
                    do_push=args.push,
                    timeout=args.timeout,
                    lock_already_held=True,
                )
                if not res.committed:
                    _rollback_files(restore_index=True, unstage=True)
                    print(res.message, file=sys.stderr)
                    print(
                        "note: commit did not complete; target file(s) rolled back and inbox proposal preserved.",
                        file=sys.stderr,
                    )
                    return res.exit_code
                prop_path.unlink(missing_ok=True)
                if not res.ok:
                    print(res.message, file=sys.stderr)
                    print(
                        f"note: proposal {prop_path.stem} was promoted and committed locally "
                        f"({', '.join(touched_rels)}), but remote rebase or push did not finish.",
                        file=sys.stderr,
                    )
                    return res.exit_code
                print(res.message)
            else:
                if not args.no_index:
                    rebuild = subprocess.run(
                        [sys.executable, str(ROOT / "scripts" / "build_memory_index.py")],
                        cwd=str(ROOT),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if rebuild.returncode != 0:
                        _rollback_files(restore_index=True)
                        detail = (rebuild.stderr or rebuild.stdout).strip()
                        print(f"error: index rebuild failed:\n{detail}", file=sys.stderr)
                        print(
                            "note: target file(s) rolled back and inbox proposal preserved.",
                            file=sys.stderr,
                        )
                        return 2
                prop_path.unlink(missing_ok=True)

            print(f"PROMOTED {prop_path.stem} -> {', '.join(touched_rels)} ({status_desc})")
            for w in val_warnings[:3]:
                print(f"warning: {w}", file=sys.stderr)
            return 0
    except (FileNotFoundError, TimeoutError, ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def cmd_drop(args: argparse.Namespace) -> int:
    try:
        with mcommit.write_lock(timeout=args.timeout):
            prop_path = resolve_proposal_path(args.proposal_id)
            prop_path.unlink(missing_ok=True)
    except (FileNotFoundError, TimeoutError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    reason = f" (reason: {args.reason.strip()})" if args.reason else ""
    print(f"DROPPED {prop_path.stem}{reason}")
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    if args.days < 0:
        print("error: --days cannot be negative", file=sys.stderr)
        return 2

    def _run() -> int:
        today = date.today()
        candidates: list[tuple[Path, str]] = []
        for path in list_proposal_paths():
            try:
                fields, _ = parse_proposal_file(path)
            except (OSError, UnicodeDecodeError, ValueError):
                candidates.append((path, "corrupted/unparseable"))
                continue

            reasons: list[str] = []
            created_s = as_str(fields.get("created"))
            ref_date: date | None = None
            if bmi.valid_date(created_s):
                ref_date = date.fromisoformat(created_s)
            else:
                try:
                    ref_date = date.fromtimestamp(path.stat().st_mtime)
                except OSError:
                    ref_date = None
            if ref_date is not None:
                age = (today - ref_date).days
                if age >= args.days:
                    reasons.append(f"idle {age}d")

            if args.orphaned:
                br_state = check_source_branch_status(
                    as_str(fields.get("source_repo")), as_str(fields.get("source_branch"))
                )
                if br_state == "branch-deleted" and as_str(fields.get("verification")) == "unverified":
                    reasons.append("source branch deleted & unverified")
            if reasons:
                candidates.append((path, " / ".join(reasons)))

        if not candidates:
            print("[INBOX] No expired or orphaned proposals to prune.")
            return 0

        mode_label = "Pruned" if args.apply else "Dry-run (pass --apply to delete)"
        print(f"[INBOX] {mode_label} {len(candidates)} proposal(s):")
        for path, reason in candidates:
            print(f"- {path.stem} — {reason}")
            if args.apply:
                path.unlink(missing_ok=True)
        return 0

    try:
        if args.apply:
            with mcommit.write_lock(timeout=args.timeout):
                return _run()
        return _run()
    except (TimeoutError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory-inbox.sh",
        description="Multi-agent candidate memory inbox (inbox/) and locked merger",
    )
    parser.add_argument("--caller-pwd", dest="caller_pwd", default="", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prop = sub.add_parser("propose", help="Submit a candidate proposal into inbox/ (lock-free)")
    p_prop.add_argument("--id", required=True, help="Target memory ID (lowercase letters, digits, hyphens)")
    p_prop.add_argument("--type", required=True, choices=sorted(bmi.TYPES), help="Memory type")
    p_prop.add_argument("--author", required=True, help="Author (`user` or specific agent name)")
    p_prop.add_argument("--verification", default="unverified", choices=VERIFICATIONS, help="Verification tier")
    p_prop.add_argument("--evidence", default="", help="Verification evidence (commit SHA, test output, user quote)")
    p_prop.add_argument("--projects", action="append", help="Project anchor(s) (comma-separated or repeatable)")
    p_prop.add_argument("--people", action="append", help="Person anchor(s)")
    p_prop.add_argument("--repos", action="append", help="Project repo mapping(s) (type=project only)")
    p_prop.add_argument("--tags", action="append", help="Tag(s)")
    p_prop.add_argument("--links", action="append", help="Related memory ID(s)")
    p_prop.add_argument("--supersedes", default="", help="Existing memory ID to supersede")
    p_prop.add_argument("--contradicts", action="append", help="Conflicting memory ID(s)")
    p_prop.add_argument("--recall-hint", dest="recall_hint", default="", help="Recall hint phrase")
    p_prop.add_argument("--occurred", default="", help="Optional event date YYYY-MM-DD or YYYY-MM")
    p_prop.add_argument("--pin", action="store_true", help="Pin in L0 radar (`pin: true`)")
    p_prop.add_argument("--review-after", dest="review_after", default="", help="Review date YYYY-MM-DD or `never`")
    p_prop.add_argument("--source", default="chat", choices=sorted(bmi.SOURCES), help="Source kind")
    p_prop.add_argument("--source-cwd", dest="source_cwd", default="", help="Source directory for branch provenance")
    p_prop.add_argument("--source-branch", dest="source_branch", default="", help="Explicit source branch name")
    p_prop.add_argument("--body", default="", help="Markdown body text")
    p_prop.add_argument("--body-file", dest="body_file", default="", help="Read body from file (`-` for stdin)")
    p_prop.set_defaults(func=cmd_propose)

    p_list = sub.add_parser("list", help="List pending proposals in inbox/")
    p_list.add_argument("--project", default="", help="Filter by project anchor")
    p_list.add_argument("--ready-only", action="store_true", help="Show only proposals passing verification gate")
    p_list.set_defaults(func=cmd_list)

    p_insp = sub.add_parser("inspect", help="Inspect a proposal and scan main for conflicts/similar entries")
    p_insp.add_argument("proposal_id", help="Proposal ID (unique prefix allowed)")
    p_insp.set_defaults(func=cmd_inspect)

    p_prom = sub.add_parser("promote", help="Promote a verified proposal into main under the write lock")
    p_prom.add_argument("proposal_id", help="Proposal ID (unique prefix allowed)")
    p_prom.add_argument(
        "--verify", "--verification", dest="verify", choices=sorted(VALID_VERIFIED), default=None,
        help="Upgrade verification tier at merge time",
    )
    p_prom.add_argument("--evidence", default="", help="Supply or refine verification evidence")
    p_prom.add_argument(
        "--supersede", "--supersedes", dest="supersede", default="",
        help="Supersede an existing entry (marks it `status: superseded`)",
    )
    p_prom.add_argument("--contradict", "--contradicts", dest="contradict", action="append", help="Add contradicts ID")
    p_prom.add_argument("--link", "--links", dest="link", action="append", help="Add links ID")
    p_prom.add_argument("--project", "--projects", dest="project", default="", help="Override project slug (type=project)")
    p_prom.add_argument("--update", action="store_true", help="Allow updating an existing same-ID entry")
    p_prom.add_argument("--no-index", action="store_true", help="Skip index rebuild when promoting without --commit")
    p_prom.add_argument("--commit", action="store_true", help="Commit atomically via memory-commit.sh")
    p_prom.add_argument("-m", "--message", default="", help="Commit message for --commit")
    p_prom.add_argument("--push", action="store_true", help="Push origin/main after --commit (when authorized)")
    p_prom.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock wait timeout in seconds")
    p_prom.set_defaults(func=cmd_promote)

    p_drop = sub.add_parser("drop", help="Discard a duplicate, stale, or rejected proposal")
    p_drop.add_argument("proposal_id", help="Proposal ID (unique prefix allowed)")
    p_drop.add_argument("--reason", default="", help="Reason for discarding")
    p_drop.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock wait timeout in seconds")
    p_drop.set_defaults(func=cmd_drop)

    p_prune = sub.add_parser("prune", help="Preview or delete expired/orphaned proposals")
    p_prune.add_argument("--days", type=int, default=14, help="Age threshold in days (default 14)")
    p_prune.add_argument("--orphaned", action="store_true", help="Include unverified proposals whose branch was deleted")
    p_prune.add_argument("--apply", action="store_true", help="Delete matched proposals (default: dry-run)")
    p_prune.add_argument("--timeout", type=int, default=DEFAULT_LOCK_TIMEOUT, help="Lock wait timeout in seconds")
    p_prune.set_defaults(func=cmd_prune)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
