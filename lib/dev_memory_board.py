#!/usr/bin/env python3
"""Real-time collaborative whiteboard (hot layer) for dev-memory.

Stores structured state in `board-state.json` (with monotonic `revision` and
flock-protected atomic writes) and renders a compact human/agent-readable view
into `board.md` inside the current repo+branch memory directory.
"""

import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dev_memory_common import (  # noqa: E402
    DEV_MEMORY_ID_FILE,
    LEGACY_ID_FILE,
    append_log_event,
    asset_paths,
    atomic_write_text,
    detect_no_git_mode,
    detect_workspace_mode,
    ensure_branch_paths_exist,
    ensure_workspace_paths_exist,
    get_branch_paths,
    now_iso,
    resolve_workspace_target,
)

SCHEMA_VERSION = 1
VALID_KINDS = ("note", "decision-draft", "blocker", "comms")
VALID_STATUSES = ("active", "resolved", "promoted")
MAX_RENDERED_ITEMS = 30
MAX_ITEM_TEXT_CHARS = 600
DEFAULT_TTL_HOURS = 48
STALE_CLAIM_HOURS = 12
HEARTBEAT_QUIET_SECONDS = 300

KIND_LABELS = {
    "note": "进展",
    "decision-draft": "临时决策",
    "blocker": "阻塞/待决",
    "comms": "对外同步",
}


def _default_state():
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "updated_at": None,
        "last_digested_rev": 0,
        "last_digested_at": None,
        "claims": [],
        "items": [],
    }


def _parse_iso(ts):
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _short_time(ts):
    if not ts or not isinstance(ts, str):
        return "-"
    # ISO 8601 -> MM-DD HH:MM
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%m-%d %H:%M")
    except ValueError:
        return ts[:16]


def _normalize_text(text, max_chars=MAX_ITEM_TEXT_CHARS):
    cleaned = " ".join((text or "").strip().splitlines()).strip()
    if max_chars and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


def _normalize_files(files):
    if not files:
        return []
    if isinstance(files, str):
        raw = [part.strip() for part in files.split(",")]
    else:
        raw = [str(part).strip() for part in files]
    dedup = []
    seen = set()
    for item in raw:
        if item and item not in seen:
            seen.add(item)
            dedup.append(item)
    return dedup[:12]


@contextlib.contextmanager
def _board_lock(branch_dir: Path):
    branch_dir.mkdir(parents=True, exist_ok=True)
    lock_path = branch_dir / ".board.lock"
    stream = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        stream.close()


def read_board_state(board_state_path: Path):
    path = Path(board_state_path)
    if not path.is_file():
        return _default_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _default_state()
    if not isinstance(data, dict):
        return _default_state()
    state = _default_state()
    state.update(data)
    if not isinstance(state.get("claims"), list):
        state["claims"] = []
    if not isinstance(state.get("items"), list):
        state["items"] = []
    try:
        state["revision"] = int(state.get("revision") or 0)
    except (TypeError, ValueError):
        state["revision"] = 0
    try:
        state["last_digested_rev"] = int(state.get("last_digested_rev") or 0)
    except (TypeError, ValueError):
        state["last_digested_rev"] = 0
    return state


def get_board_revision(board_state_path: Path) -> int:
    return read_board_state(board_state_path)["revision"]


def _is_claim_active(claim, now_epoch=None):
    if not isinstance(claim, dict) or claim.get("status", "active") != "active":
        return False
    now = time.time() if now_epoch is None else float(now_epoch)
    updated = _parse_iso(claim.get("updated_at") or claim.get("created_at"))
    if updated is not None and (now - updated) > STALE_CLAIM_HOURS * 3600:
        return False
    return True


def _is_item_visible(item, *, include_resolved=False):
    if not isinstance(item, dict):
        return False
    status = item.get("status", "active")
    if include_resolved:
        return True
    return status == "active"


def render_board_markdown(state, branch_name=None, *, include_resolved=False, now_epoch=None):
    rev = int(state.get("revision") or 0)
    updated = _short_time(state.get("updated_at"))
    branch_label = branch_name or "no-git"

    active_claims = [c for c in state.get("claims", []) if _is_claim_active(c, now_epoch=now_epoch)]
    active_claims.sort(key=lambda c: c.get("updated_at") or "", reverse=True)

    visible_items = [it for it in state.get("items", []) if _is_item_visible(it, include_resolved=include_resolved)]
    visible_items.sort(key=lambda it: (int(it.get("rev") or 0), it.get("updated_at") or ""), reverse=True)
    visible_items = visible_items[:MAX_RENDERED_ITEMS]

    notes = [it for it in visible_items if it.get("kind") in ("note", "decision-draft")]
    blockers = [it for it in visible_items if it.get("kind") == "blocker"]
    comms = [it for it in visible_items if it.get("kind") == "comms"]

    lines = [
        f"# 实时协同白板（{branch_label}）",
        "",
        f"> revision: `{rev}` | updated: `{updated}` | active_claims: `{len(active_claims)}` | active_items: `{len(visible_items)}`",
        "",
        "## 正在进行（Active Claims）",
    ]
    if active_claims:
        for claim in active_claims[:10]:
            cid = claim.get("id", "-")
            actor = claim.get("actor") or "agent"
            scope = claim.get("scope") or ""
            summary = claim.get("summary") or ""
            files = claim.get("files") or []
            ts = _short_time(claim.get("updated_at"))
            parts = [f"`{cid}`", f"**[{actor}]**"]
            if scope:
                parts.append(f"`{scope}`")
            if summary:
                parts.append(summary)
            if files and not scope:
                parts.append("files: " + ", ".join(f"`{f}`" for f in files[:4]))
            elif files:
                parts.append("(" + ", ".join(f"`{f}`" for f in files[:4]) + ")")
            parts.append(f"_{ts}_")
            lines.append("- " + " ".join(parts))
    else:
        lines.append("- （暂无活跃认领）")

    def _fmt_item(item):
        iid = item.get("id", "-")
        actor = item.get("actor") or "agent"
        kind_label = KIND_LABELS.get(item.get("kind"), item.get("kind") or "note")
        text = item.get("text") or ""
        status = item.get("status", "active")
        ts = _short_time(item.get("updated_at"))
        tag = f"[{actor}/{kind_label}]"
        suffix = ""
        if status == "resolved":
            note = f": {item['resolved_note']}" if item.get("resolved_note") else ""
            suffix = f" [已解决{note}]"
        elif status == "promoted":
            suffix = " [已沉淀]"
        return f"- `{iid}` **{tag}** {text}{suffix} _{ts}_"

    lines.extend(["", "## 实时进展与临时决策"])
    if notes:
        lines.extend(_fmt_item(it) for it in notes)
    else:
        lines.append("- （暂无）")

    lines.extend(["", "## 待确认与阻塞"])
    if blockers:
        lines.extend(_fmt_item(it) for it in blockers)
    else:
        lines.append("- （暂无）")

    lines.extend(["", "## 已对外同步"])
    if comms:
        lines.extend(_fmt_item(it) for it in comms)
    else:
        lines.append("- （暂无）")

    lines.append("")
    return "\n".join(lines)


def render_board_delta(state, since_rev: int, *, now_epoch=None):
    """Render only claims/items changed after `since_rev` for lightweight prompt injection."""
    rev = int(state.get("revision") or 0)
    if rev <= int(since_rev or 0):
        return ""

    changed_claims = [
        c for c in state.get("claims", [])
        if int(c.get("rev") or 0) > since_rev and _is_claim_active(c, now_epoch=now_epoch)
    ]
    changed_items = [
        it for it in state.get("items", [])
        if int(it.get("rev") or 0) > since_rev
    ]
    if not changed_claims and not changed_items:
        return ""

    changed_claims.sort(key=lambda c: int(c.get("rev") or 0))
    changed_items.sort(key=lambda it: int(it.get("rev") or 0))

    lines = [f"[dev-memory 实时白板增量更新 rev {since_rev} -> {rev}]"]
    for claim in changed_claims[-5:]:
        actor = claim.get("actor") or "agent"
        scope = claim.get("scope") or ""
        summary = claim.get("summary") or ""
        files = claim.get("files") or []
        detail = " ".join(p for p in (f"`{scope}`" if scope else "", summary) if p)
        if files:
            detail = (detail + " " if detail else "") + "(" + ", ".join(f"`{f}`" for f in files[:4]) + ")"
        lines.append(f"- [认领/{actor}] `{claim.get('id')}` {detail}".rstrip())

    for item in changed_items[-10:]:
        actor = item.get("actor") or "agent"
        kind_label = KIND_LABELS.get(item.get("kind"), item.get("kind") or "note")
        status = item.get("status", "active")
        status_note = ""
        if status == "resolved":
            extra = f": {item['resolved_note']}" if item.get("resolved_note") else ""
            status_note = f" [已解决{extra}]"
        elif status == "promoted":
            status_note = " [已沉淀]"
        lines.append(f"- [{kind_label}/{actor}] `{item.get('id')}` {item.get('text', '')}{status_note}")

    return "\n".join(lines)


def _save_state_and_markdown(paths, state, branch_name):
    atomic_write_text(paths["board_state"], json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    rendered = render_board_markdown(state, branch_name=branch_name)
    atomic_write_text(paths["board"], rendered)
    return rendered


def _workspace_resolved_dict(ws):
    return {
        "mode": "workspace",
        "workspace": ws,
        "workspace_key": ws["workspace_key"],
        "workspace_dir": ws["workspace_dir"],
        "current_repo": ws.get("current_repo"),
        "repo_root": ws["workspace_root"],
        "branch_name": f"workspace:{ws['workspace_name']}",
        "branch_key": ws["workspace_key"],
        "storage_root": ws["storage_root"],
        "repo_key": ws["workspace_key"],
        "repo_dir": ws["workspace_dir"],
        "branch_dir": ws["workspace_dir"],
        "paths": ws["paths"],
    }


def _resolve_read_only(repo, context_dir=None, branch=None):
    if branch is None:
        ws = resolve_workspace_target(repo, context_dir=context_dir)
        if ws is not None:
            return _workspace_resolved_dict(ws)
    repo_path = Path(repo).expanduser().resolve()
    if detect_no_git_mode(repo_path) and not (
        (repo_path / DEV_MEMORY_ID_FILE).exists()
        or (repo_path / LEGACY_ID_FILE).exists()
    ):
        return None
    if detect_workspace_mode(repo_path):
        try:
            repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir = get_branch_paths(
                repo, context_dir, branch
            )
        except RuntimeError:
            return None
    else:
        repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir = get_branch_paths(
            repo, context_dir, branch
        )
    paths = asset_paths(repo_dir, branch_dir)
    return {
        "mode": "no-git" if branch_name is None else "branch",
        "workspace": None,
        "current_repo": None,
        "repo_root": repo_root,
        "branch_name": branch_name,
        "branch_key": branch_key,
        "storage_root": storage_root,
        "repo_key": repo_key,
        "repo_dir": repo_dir,
        "branch_dir": branch_dir,
        "paths": paths,
    }


def _resolve_for_write(repo, context_dir=None, branch=None):
    if branch is None:
        ws = resolve_workspace_target(repo, context_dir=context_dir)
        if ws is not None:
            if not ws["initialized"]:
                ensure_workspace_paths_exist(ws["workspace_root"], context_dir=context_dir)
                refreshed = resolve_workspace_target(repo, context_dir=context_dir)
                if refreshed is not None:
                    ws = refreshed
            return _workspace_resolved_dict(ws)
    repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir, paths = ensure_branch_paths_exist(
        repo, context_dir, branch
    )
    return {
        "mode": "no-git" if branch_name is None else "branch",
        "workspace": None,
        "current_repo": None,
        "repo_root": repo_root,
        "branch_name": branch_name,
        "branch_key": branch_key,
        "storage_root": storage_root,
        "repo_key": repo_key,
        "repo_dir": repo_dir,
        "branch_dir": branch_dir,
        "paths": paths,
    }


def board_claim(
    paths,
    branch_dir: Path,
    branch_name,
    *,
    actor: str,
    scope: str = "",
    summary: str = "",
    files=None,
    session_id: str = "",
    heartbeat_only: bool = False,
):
    actor_clean = (actor or "agent").strip() or "agent"
    scope_clean = _normalize_text(scope, max_chars=160)
    summary_clean = _normalize_text(summary, max_chars=240)
    files_norm = _normalize_files(files)
    session_clean = (session_id or "").strip()

    with _board_lock(branch_dir):
        state = read_board_state(paths["board_state"])
        now_ts = now_iso()
        now_epoch = time.time()

        # Match existing active claim by session_id (if given) or (actor + scope).
        existing = None
        for claim in state["claims"]:
            if claim.get("status", "active") != "active":
                continue
            if session_clean and claim.get("session_id") == session_clean:
                existing = claim
                break
            if not session_clean and claim.get("actor") == actor_clean and (claim.get("scope") or "") == scope_clean:
                existing = claim
                break

        materially_changed = True
        if existing is not None:
            prev_files = existing.get("files") or []
            prev_scope = existing.get("scope") or ""
            prev_summary = existing.get("summary") or ""
            new_scope = scope_clean or prev_scope
            new_summary = summary_clean or prev_summary
            new_files = files_norm if files_norm else prev_files
            if heartbeat_only and new_scope == prev_scope and new_summary == prev_summary and new_files == prev_files:
                prev_ts = _parse_iso(existing.get("updated_at")) or 0
                if (now_epoch - prev_ts) < HEARTBEAT_QUIET_SECONDS:
                    materially_changed = False
            existing["scope"] = new_scope
            existing["summary"] = new_summary
            existing["files"] = new_files
            existing["actor"] = actor_clean
            existing["updated_at"] = now_ts
            if materially_changed:
                state["revision"] += 1
                existing["rev"] = state["revision"]
                state["updated_at"] = now_ts
            target_claim = existing
        else:
            state["revision"] += 1
            target_claim = {
                "id": f"clm_{uuid.uuid4().hex[:8]}",
                "actor": actor_clean,
                "session_id": session_clean,
                "scope": scope_clean,
                "summary": summary_clean,
                "files": files_norm,
                "status": "active",
                "created_at": now_ts,
                "updated_at": now_ts,
                "rev": state["revision"],
            }
            state["claims"].append(target_claim)
            state["updated_at"] = now_ts

        if materially_changed:
            _save_state_and_markdown(paths, state, branch_name)
        return {
            "revision": state["revision"],
            "changed": materially_changed,
            "claim": target_claim,
            "board_path": str(paths["board"]),
        }


def board_post(
    paths,
    branch_dir: Path,
    branch_name,
    *,
    text: str,
    kind: str = "note",
    actor: str = "agent",
    session_id: str = "",
    ttl_hours: int = DEFAULT_TTL_HOURS,
):
    if kind not in VALID_KINDS:
        raise ValueError(f"invalid board kind '{kind}'; expected one of {', '.join(VALID_KINDS)}")
    cleaned = _normalize_text(text)
    if not cleaned:
        raise ValueError("board post text cannot be empty")
    actor_clean = (actor or "agent").strip() or "agent"

    with _board_lock(branch_dir):
        state = read_board_state(paths["board_state"])
        now_ts = now_iso()
        # Dedup exact same active text+kind to avoid noisy retries.
        for existing in state["items"]:
            if (
                existing.get("status") == "active"
                and existing.get("kind") == kind
                and existing.get("text") == cleaned
            ):
                return {
                    "revision": state["revision"],
                    "deduped": True,
                    "item": existing,
                    "board_path": str(paths["board"]),
                }

        state["revision"] += 1
        item = {
            "id": f"brd_{uuid.uuid4().hex[:8]}",
            "kind": kind,
            "actor": actor_clean,
            "session_id": (session_id or "").strip(),
            "text": cleaned,
            "status": "active",
            "created_at": now_ts,
            "updated_at": now_ts,
            "resolved_at": None,
            "resolved_note": None,
            "promoted_at": None,
            "ttl_hours": max(1, int(ttl_hours or DEFAULT_TTL_HOURS)),
            "rev": state["revision"],
        }
        state["items"].append(item)
        state["updated_at"] = now_ts
        _save_state_and_markdown(paths, state, branch_name)
        append_log_event(
            paths["log"],
            "board-post",
            kind=kind,
            summary=f"[{actor_clean}] {cleaned[:120]}",
            details=[("target", "board.md"), ("id", item["id"])],
        )
        return {
            "revision": state["revision"],
            "deduped": False,
            "item": item,
            "board_path": str(paths["board"]),
        }


def board_resolve(
    paths,
    branch_dir: Path,
    branch_name,
    *,
    target_id: str,
    note: str = "",
    actor: str = "agent",
):
    tid = (target_id or "").strip()
    if not tid:
        raise ValueError("target id is required")
    note_clean = _normalize_text(note, max_chars=240)

    with _board_lock(branch_dir):
        state = read_board_state(paths["board_state"])
        now_ts = now_iso()
        matched_kind = None
        matched = None

        for claim in state["claims"]:
            if claim.get("id") == tid:
                claim["status"] = "resolved"
                claim["updated_at"] = now_ts
                claim["resolved_at"] = now_ts
                if note_clean:
                    claim["resolved_note"] = note_clean
                state["revision"] += 1
                claim["rev"] = state["revision"]
                matched_kind = "claim"
                matched = claim
                break

        if matched is None:
            for item in state["items"]:
                if item.get("id") == tid:
                    item["status"] = "resolved"
                    item["updated_at"] = now_ts
                    item["resolved_at"] = now_ts
                    if note_clean:
                        item["resolved_note"] = note_clean
                    state["revision"] += 1
                    item["rev"] = state["revision"]
                    matched_kind = "item"
                    matched = item
                    break

        if matched is None:
            raise ValueError(f"board entry not found: {tid}")

        state["updated_at"] = now_ts
        _save_state_and_markdown(paths, state, branch_name)
        append_log_event(
            paths["log"],
            "board-resolve",
            kind=matched_kind,
            summary=f"[{actor}] resolved {matched_kind} {tid}" + (f": {note_clean}" if note_clean else ""),
            details=[("target", "board.md"), ("id", tid)],
        )
        return {
            "revision": state["revision"],
            "kind": matched_kind,
            "entry": matched,
            "board_path": str(paths["board"]),
        }


def board_mark_digested(
    paths,
    branch_dir: Path,
    branch_name,
    *,
    digested_rev: int,
    promoted_ids=None,
):
    promoted_set = {str(x).strip() for x in (promoted_ids or []) if str(x).strip()}
    with _board_lock(branch_dir):
        state = read_board_state(paths["board_state"])
        now_ts = now_iso()
        promoted_count = 0
        for item in state["items"]:
            if item.get("id") in promoted_set and item.get("status") == "active":
                item["status"] = "promoted"
                item["promoted_at"] = now_ts
                item["updated_at"] = now_ts
                promoted_count += 1
        state["last_digested_rev"] = max(int(state.get("last_digested_rev") or 0), int(digested_rev or 0))
        state["last_digested_at"] = now_ts
        if promoted_count:
            state["revision"] += 1
            state["updated_at"] = now_ts
        _save_state_and_markdown(paths, state, branch_name)
        return {
            "revision": state["revision"],
            "last_digested_rev": state["last_digested_rev"],
            "promoted_count": promoted_count,
            "board_path": str(paths["board"]),
        }


def board_prune(
    paths,
    branch_dir: Path,
    branch_name,
    *,
    max_age_hours: float = DEFAULT_TTL_HOURS,
    include_promoted: bool = True,
    dry_run: bool = False,
    now_epoch=None,
):
    now = time.time() if now_epoch is None else float(now_epoch)
    cutoff_seconds = max(0.0, float(max_age_hours)) * 3600.0

    with _board_lock(branch_dir):
        state = read_board_state(paths["board_state"])
        kept_claims = []
        removed_claims = []
        for claim in state["claims"]:
            updated = _parse_iso(claim.get("updated_at") or claim.get("created_at")) or 0
            expired = (now - updated) > STALE_CLAIM_HOURS * 3600
            if claim.get("status") != "active" or expired:
                removed_claims.append(claim)
            else:
                kept_claims.append(claim)

        kept_items = []
        removed_items = []
        for item in state["items"]:
            status = item.get("status", "active")
            updated = _parse_iso(item.get("updated_at") or item.get("created_at")) or 0
            ttl = float(item.get("ttl_hours") or max_age_hours) * 3600.0
            expired = (now - updated) > min(cutoff_seconds, ttl) if cutoff_seconds > 0 else False
            if status == "resolved" or (include_promoted and status == "promoted") or (status == "active" and expired):
                removed_items.append(item)
            else:
                kept_items.append(item)

        if not dry_run and (removed_claims or removed_items):
            state["claims"] = kept_claims
            state["items"] = kept_items
            state["revision"] += 1
            state["updated_at"] = now_iso()
            _save_state_and_markdown(paths, state, branch_name)

        return {
            "revision": state["revision"],
            "dry_run": bool(dry_run),
            "removed_claims": len(removed_claims),
            "removed_items": len(removed_items),
            "remaining_claims": len(kept_claims),
            "remaining_items": len(kept_items),
            "board_path": str(paths["board"]),
        }


def pending_undigested_items(board_state_path: Path):
    """Return board state + active/resolved items created/updated after `last_digested_rev`."""
    state = read_board_state(board_state_path)
    last_rev = int(state.get("last_digested_rev") or 0)
    undigested = [
        it for it in state.get("items", [])
        if int(it.get("rev") or 0) > last_rev and it.get("status") in ("active", "resolved")
    ]
    return state, undigested


def _read_text_input(text_arg, file_arg):
    if file_arg:
        return Path(file_arg).read_text(encoding="utf-8")
    return text_arg or ""


def command_show(args):
    resolved = _resolve_read_only(args.repo, args.context_dir, args.branch)
    if resolved is None or not resolved["branch_dir"].exists():
        payload = {
            "initialized": False,
            "revision": 0,
            "delta": "",
            "markdown": "",
            "claims": [],
            "items": [],
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif not args.since_rev:
            print("当前仓库+分支尚未初始化 dev-memory 实时白板。")
        return 0

    state = read_board_state(resolved["paths"]["board_state"])
    if args.since_rev is not None:
        delta = render_board_delta(state, int(args.since_rev))
        if args.json:
            print(json.dumps({
                "initialized": True,
                "revision": state["revision"],
                "since_rev": int(args.since_rev),
                "has_updates": bool(delta),
                "delta": delta,
                "board_path": str(resolved["paths"]["board"]),
            }, ensure_ascii=False, indent=2))
        elif delta:
            print(delta)
        return 0

    markdown = render_board_markdown(
        state,
        branch_name=resolved["branch_name"],
        include_resolved=bool(args.include_resolved),
    )
    if args.json:
        payload = {
            "initialized": True,
            "mode": resolved.get("mode", "branch"),
            "repo_root": str(resolved["repo_root"]),
            "branch": resolved["branch_name"],
            "board_path": str(resolved["paths"]["board"]),
            "board_state_path": str(resolved["paths"]["board_state"]),
            "state": state,
            "markdown": markdown,
        }
        if resolved.get("mode") == "workspace":
            payload["workspace_key"] = resolved["workspace_key"]
            payload["workspace_dir"] = str(resolved["workspace_dir"])
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(markdown)
    return 0


def command_claim(args):
    resolved = _resolve_for_write(args.repo, args.context_dir, args.branch)
    scope = (args.scope or "").strip()
    if not scope and resolved.get("mode") == "workspace" and resolved.get("current_repo"):
        scope = resolved["current_repo"]["name"]
    result = board_claim(
        resolved["paths"],
        resolved["branch_dir"],
        resolved["branch_name"],
        actor=args.actor,
        scope=scope,
        summary=args.summary or "",
        files=args.files,
        session_id=args.session_id or "",
        heartbeat_only=bool(args.heartbeat),
    )
    if resolved.get("mode") == "workspace":
        result["mode"] = "workspace"
        result["workspace_key"] = resolved["workspace_key"]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def command_post(args):
    resolved = _resolve_for_write(args.repo, args.context_dir, args.branch)
    text = _read_text_input(args.text, args.text_file)
    result = board_post(
        resolved["paths"],
        resolved["branch_dir"],
        resolved["branch_name"],
        text=text,
        kind=args.kind,
        actor=args.actor,
        session_id=args.session_id or "",
        ttl_hours=args.ttl_hours,
    )
    if resolved.get("mode") == "workspace":
        result["mode"] = "workspace"
        result["workspace_key"] = resolved["workspace_key"]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def command_resolve(args):
    resolved = _resolve_for_write(args.repo, args.context_dir, args.branch)
    result = board_resolve(
        resolved["paths"],
        resolved["branch_dir"],
        resolved["branch_name"],
        target_id=args.id,
        note=args.note or "",
        actor=args.actor,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def command_prune(args):
    resolved = _resolve_for_write(args.repo, args.context_dir, args.branch)
    result = board_prune(
        resolved["paths"],
        resolved["branch_dir"],
        resolved["branch_name"],
        max_age_hours=args.max_age_hours,
        include_promoted=not bool(args.keep_promoted),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def command_mark_digested(args):
    resolved = _resolve_for_write(args.repo, args.context_dir, args.branch)
    promoted_ids = [x.strip() for x in (args.item_ids or "").split(",") if x.strip()]
    result = board_mark_digested(
        resolved["paths"],
        resolved["branch_dir"],
        resolved["branch_name"],
        digested_rev=args.rev,
        promoted_ids=promoted_ids,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _add_common_args(sub):
    sub.add_argument("--repo", default=".", help="Path inside the target Git repository")
    sub.add_argument("--context-dir", help="Storage root. Defaults to ~/.dev-memory/repos")
    sub.add_argument("--branch", help="Branch name. Defaults to the current checked-out branch")


def build_parser():
    parser = argparse.ArgumentParser(description="Manage the real-time collaborative whiteboard for dev-memory.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    show = subparsers.add_parser("show", help="Display current whiteboard or delta since a revision")
    _add_common_args(show)
    show.add_argument("--since-rev", type=int, help="Only return changes newer than this revision")
    show.add_argument("--include-resolved", action="store_true", help="Include resolved and promoted items")
    show.add_argument("--json", action="store_true", help="Output JSON")

    claim = subparsers.add_parser("claim", help="Claim or refresh active work on the whiteboard")
    _add_common_args(claim)
    claim.add_argument("--actor", default="agent", help="Client/session label (e.g. paseo, botmux, codex)")
    claim.add_argument("--scope", default="", help="Module, feature, or area being worked on")
    claim.add_argument("--summary", default="", help="Short summary of current work")
    claim.add_argument("--files", default="", help="Comma-separated relative file paths being touched")
    claim.add_argument("--session-id", default="", help="Optional session ID for claim deduplication")
    claim.add_argument("--heartbeat", action="store_true", help="Quiet refresh mode (skip rev bump if unchanged)")

    post = subparsers.add_parser("post", help="Post a live note, blocker, draft decision, or external comms entry")
    _add_common_args(post)
    post.add_argument("--kind", choices=VALID_KINDS, default="note")
    post.add_argument("--actor", default="agent", help="Client/session label")
    post.add_argument("--session-id", default="", help="Optional session ID")
    post.add_argument("--text", default="", help="Concise note content")
    post.add_argument("--text-file", help="Read note content from file")
    post.add_argument("--ttl-hours", type=int, default=DEFAULT_TTL_HOURS, help="Auto-prune TTL in hours")

    resolve = subparsers.add_parser("resolve", help="Mark a whiteboard claim or item as resolved")
    _add_common_args(resolve)
    resolve.add_argument("--id", required=True, help="Claim or item ID (clm_... / brd_...)")
    resolve.add_argument("--note", default="", help="Optional resolution note")
    resolve.add_argument("--actor", default="agent", help="Client/session label")

    prune = subparsers.add_parser("prune", help="Remove resolved, promoted, or expired whiteboard entries")
    _add_common_args(prune)
    prune.add_argument("--max-age-hours", type=float, default=DEFAULT_TTL_HOURS)
    prune.add_argument("--keep-promoted", action="store_true")
    prune.add_argument("--dry-run", action="store_true")

    digest = subparsers.add_parser("mark-digested", help="Advance digested revision and optionally mark items promoted")
    _add_common_args(digest)
    digest.add_argument("--rev", type=int, required=True)
    digest.add_argument("--item-ids", default="", help="Comma-separated item IDs promoted into long-term memory")

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "show":
            return command_show(args)
        if args.command == "claim":
            return command_claim(args)
        if args.command == "post":
            return command_post(args)
        if args.command == "resolve":
            return command_resolve(args)
        if args.command == "prune":
            return command_prune(args)
        if args.command == "mark-digested":
            return command_mark_digested(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
