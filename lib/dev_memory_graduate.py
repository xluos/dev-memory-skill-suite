#!/usr/bin/env python3
"""
dev-memory-graduate: harvest cross-branch reusable knowledge from a branch's
v2 memory, then archive the branch dir under `branches/_archived/`.

In v2, the harvest source is preferentially `pending-promotion.md` (content
that capture auto-staged as cross-branch-reusable) plus `decisions.md`. We
still dump progress/risks/glossary in dry-run so the human can spot anything
the heuristic missed, but the primary signal is pending-promotion.
"""

import argparse
import contextlib
import fcntl
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dev_memory_common import (
    ARCHIVE_INDEX_NAME,
    WORKSPACE_CONFIG_NAME,
    append_archive_index,
    append_log_event,
    append_to_section,
    archive_branch_dir,
    archive_root_dir,
    asset_paths,
    build_archive_summary,
    build_workspace_archive_summary,
    detect_no_git_mode,
    ensure_repo_shared_layer,
    get_branch_paths,
    git_lines,
    git_stdout,
    now_iso,
    read_json,
    read_workspace_config,
    resolve_memory_target,
    resolve_workspace_target,
    split_sections,
    unregister_workspace_links,
    upsert_markdown_section,
    workspace_archive_root_dir,
    write_workspace_config,
)


def _read_sections(path):
    if not path.exists():
        return []
    content = path.read_text(encoding="utf-8")
    _, sections = split_sections(content)
    return [{"title": title, "body": body} for title, body in sections]


def _git_status(repo_root, default_base):
    if default_base is None:
        return {"ahead": None, "uncommitted": None, "default_base": None}
    raw = git_stdout(["rev-list", "--count", f"{default_base}..HEAD"], cwd=repo_root, check=False)
    try:
        ahead = int(raw)
    except (TypeError, ValueError):
        ahead = None
    uncommitted = bool(git_lines(["status", "--porcelain"], cwd=repo_root, check=False))
    return {"ahead": ahead, "uncommitted": uncommitted, "default_base": default_base}


def _maybe_workspace_target(args):
    ws_dir_arg = getattr(args, "workspace_dir", None)
    if ws_dir_arg:
        return resolve_memory_target(args.repo, args.context_dir, args.branch, workspace_dir=ws_dir_arg, create=False)
    if args.branch is None:
        ws = resolve_workspace_target(args.repo, context_dir=args.context_dir)
        if ws is not None:
            return resolve_memory_target(args.repo, args.context_dir, None, create=False)
    return None


def command_dry_run(args):
    ws_target = _maybe_workspace_target(args)
    if ws_target is not None:
        ws = ws_target["workspace"]
        ws_dir = ws["workspace_dir"]
        if not ws_dir.exists():
            print(json.dumps({"error": f"workspace memory not initialized: {ws_dir}"}, ensure_ascii=False))
            return 1
        paths = ws["paths"]
        repos_shared = {}
        for r in ws.get("repos") or []:
            rpaths = r.get("repo_paths") or {}
            repos_shared[r["name"]] = {
                "repo_key": r["repo_key"],
                "branch": r["branch"],
                "repo_dir": r["repo_dir"],
                "overview.md": _read_sections(rpaths["repo_overview"]),
                "decisions.md": _read_sections(rpaths["repo_decisions"]),
                "glossary.md": _read_sections(rpaths["repo_glossary"]),
            }
        date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
        payload = {
            "mode": "workspace",
            "workspace_root": str(ws["workspace_root"]),
            "workspace_name": ws["workspace_name"],
            "workspace_key": ws["workspace_key"],
            "workspace_dir": str(ws_dir),
            "branch_dir": str(ws_dir),
            "archive_destination": str(
                workspace_archive_root_dir(ws["workspace_storage_root"]) / f"{ws['workspace_key']}__{date_tag}"
            ),
            "primary_sources": {
                "pending-promotion.md": _read_sections(paths["pending_promotion"]),
                "decisions.md": _read_sections(paths["decisions"]),
            },
            "cross_check_sources": {
                "board.md": _read_sections(paths["board"]),
                "progress.md": _read_sections(paths["progress"]),
                "risks.md": _read_sections(paths["risks"]),
                "glossary.md": _read_sections(paths["glossary"]),
                "overview.md": _read_sections(paths["overview"]),
            },
            "repos_shared": repos_shared,
            "repo_targets_available": [r["name"] for r in ws.get("repos") or []],
            "harvest_targets": {
                "repo_targets": {
                    "<repo_name>": {
                        "repo_overview": ["长期目标与边界", "仓库级关键约束"],
                        "repo_decisions": ["跨分支通用决策"],
                        "repo_glossary": ["长期有效背景", "共享入口", "共享注意点"],
                    }
                }
            },
            "instructions": (
                "优先读 primary_sources（并抽查 cross_check_sources 中的 board.md）提炼可复用知识，"
                "按目标子仓写入 harvest.json 的 repo_targets: {\"<repo_name>\": {\"repo_decisions\": [...], ...}}。"
                "确认无误后跑 graduate apply 归档工作区并清理链接索引。"
            ),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if detect_no_git_mode(args.repo):
        print(json.dumps({"error": "no-git mode: graduate has nothing to archive (no branches exist)"}, ensure_ascii=False))
        return 1

    repo_root, branch_name, branch_key, _, repo_key, repo_dir, branch_dir = get_branch_paths(args.repo, args.context_dir, args.branch)

    if not branch_dir.exists():
        print(json.dumps({"error": f"branch memory not initialized: {branch_dir}"}, ensure_ascii=False))
        return 1

    paths = asset_paths(repo_dir, branch_dir)
    branch_manifest = read_json(paths["manifest"])
    repo_manifest = read_json(paths["repo_manifest"])
    default_base = branch_manifest.get("default_base") or repo_manifest.get("default_base")

    payload = {
        "repo_root": str(repo_root),
        "repo_key": repo_key,
        "branch": branch_name,
        "branch_key": branch_key,
        "branch_dir": str(branch_dir),
        "archive_destination": str(archive_root_dir(repo_dir) / f"{branch_key}__{datetime.now(timezone.utc).strftime('%Y%m%d')}"),
        "git_status": _git_status(repo_root, default_base),
        # v2: primary harvest source is pending-promotion.md (capture-staged
        # cross-branch candidates) plus decisions.md. Progress/risks/glossary
        # are dumped only for human cross-check.
        "primary_sources": {
            "pending-promotion.md": _read_sections(paths["pending_promotion"]),
            "decisions.md": _read_sections(paths["decisions"]),
        },
        "cross_check_sources": {
            "board.md": _read_sections(paths["board"]),
            "progress.md": _read_sections(paths["progress"]),
            "risks.md": _read_sections(paths["risks"]),
            "glossary.md": _read_sections(paths["glossary"]),
            "overview.md": _read_sections(paths["overview"]),
        },
        "repo_files": {
            "overview.md": _read_sections(paths["repo_overview"]),
            "decisions.md": _read_sections(paths["repo_decisions"]),
            "glossary.md": _read_sections(paths["repo_glossary"]),
        },
        "harvest_targets": {
            "repo_overview": ["长期目标与边界", "仓库级关键约束"],
            "repo_decisions": ["跨分支通用决策"],
            "repo_glossary": ["长期有效背景", "共享入口", "共享注意点"],
        },
        "instructions": (
            "优先读 primary_sources 抓取通用知识（剥离业务名词后），按 harvest-schema.md 写出 harvest.json。"
            "cross_check_sources 只做漏网之鱼检查，不是主源。确认无误后跑 graduate apply。"
        ),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _apply_entries(target_path, entries):
    n = 0
    for entry in entries or []:
        section = entry.get("section")
        body = entry.get("body", "")
        mode = entry.get("mode", "append")
        if not section:
            raise ValueError(f"harvest entry missing 'section': {entry}")
        if mode == "append":
            append_to_section(target_path, section, body, max_entries=20)
        elif mode == "replace":
            upsert_markdown_section(target_path, section, body)
        else:
            raise ValueError(f"harvest entry has unknown mode '{mode}': {entry}")
        n += 1
    return n


def _load_harvest(harvest_file):
    harvest_path = Path(harvest_file)
    harvest = read_json(harvest_path)
    if not harvest:
        raise ValueError(f"harvest file empty or missing: {harvest_file}")

    # Reject unknown top-level keys explicitly. The most common failure mode
    # is a pre-v2 harvest.json still using repo_context / repo_sources —
    # without this check those entries would be silently dropped while
    # archive=true still mv'd the branch away, leaving the shared layer
    # un-updated with no visible error.
    known_keys = {"repo_overview", "repo_decisions", "repo_glossary", "repo_targets", "notes", "archive"}
    unknown_keys = sorted(k for k in harvest.keys() if k not in known_keys)
    if unknown_keys:
        legacy_hint = ""
        if any(k in {"repo_context", "repo_sources"} for k in unknown_keys):
            legacy_hint = (
                " (v1 schema? repo_context → repo_decisions or repo_glossary; "
                "repo_sources → repo_glossary; see references/harvest-schema.md)"
            )
        raise ValueError(f"unknown harvest key(s): {unknown_keys}{legacy_hint}")
    repo_targets = harvest.get("repo_targets")
    if repo_targets is not None:
        if not isinstance(repo_targets, dict):
            raise ValueError("harvest 'repo_targets' must be an object mapping repo_name -> patch")
        allowed_repo_keys = {"repo_overview", "repo_decisions", "repo_glossary"}
        for repo_name, patch in repo_targets.items():
            if not isinstance(patch, dict):
                raise ValueError(f"harvest repo_targets['{repo_name}'] must be an object")
            bad = sorted(k for k in patch.keys() if k not in allowed_repo_keys)
            if bad:
                raise ValueError(f"unknown harvest key(s) under repo_targets['{repo_name}']: {bad}")
    return harvest


def _resolve_apply_context(args):
    ws_target = _maybe_workspace_target(args)
    if ws_target is not None:
        ws = ws_target["workspace"]
        ws_dir = ws["workspace_dir"]
        if not ws_dir.exists():
            raise ValueError(f"workspace memory not initialized: {ws_dir}")
        return {
            "mode": "workspace",
            "workspace": ws,
            "workspace_dir": ws_dir,
            "lock_dir": ws["workspace_storage_root"],
            "context_dir": args.context_dir,
        }

    if detect_no_git_mode(args.repo):
        raise ValueError("no-git mode: graduate has nothing to archive")

    repo_root, branch_name, branch_key, _, repo_key, repo_dir, branch_dir = get_branch_paths(
        args.repo,
        args.context_dir,
        args.branch,
    )
    if not branch_dir.exists():
        raise ValueError(f"branch memory not initialized: {branch_dir}")

    return {
        "mode": "branch",
        "repo_root": repo_root,
        "branch_name": branch_name,
        "branch_key": branch_key,
        "repo_key": repo_key,
        "repo_dir": repo_dir,
        "branch_dir": branch_dir,
        "lock_dir": repo_dir,
    }


def _graduate_apply_lock_path(repo_dir):
    return Path(repo_dir) / "jobs" / "graduate-apply.lock"


@contextlib.contextmanager
def _graduate_apply_queue(repo_dir):
    """Serialize graduate apply per repo memory directory.

    Pre-flight validation happens before this context. The lock only protects
    repo-shared writes + branch archive moves, so independent invocations can
    still fail fast on bad harvest files before waiting behind a long apply.
    """
    lock_path = _graduate_apply_lock_path(repo_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        waited = False
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            waited = True
            print(
                f"[dev-memory][graduate] another apply is running; queued on {lock_path}",
                file=sys.stderr,
            )
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield waited
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _apply_validated(context, harvest, *, queue_waited=False):
    repo_root = context["repo_root"]
    branch_name = context["branch_name"]
    branch_key = context["branch_key"]
    repo_dir = context["repo_dir"]
    branch_dir = context["branch_dir"]

    # The branch may have been archived by an earlier queued apply while this
    # process was waiting. Re-check inside the critical section before writing.
    if not branch_dir.exists():
        raise ValueError(f"branch memory not initialized: {branch_dir}")

    paths = asset_paths(repo_dir, branch_dir)

    # v2: the harvest target keys match the new repo-shared files.
    applied = {
        "repo_overview": _apply_entries(paths["repo_overview"], harvest.get("repo_overview")),
        "repo_decisions": _apply_entries(paths["repo_decisions"], harvest.get("repo_decisions")),
        "repo_glossary": _apply_entries(paths["repo_glossary"], harvest.get("repo_glossary")),
    }
    total = sum(applied.values())

    branch_manifest = read_json(paths["manifest"])
    default_base = branch_manifest.get("default_base")
    git_log = []
    if default_base:
        git_log = git_lines(["log", "--oneline", f"{default_base}..HEAD"], cwd=repo_root, check=False)

    summary_md = build_archive_summary(branch_manifest, git_log, harvest_notes=harvest.get("notes"))
    summary_path = branch_dir / "archive_summary.md"
    summary_path.write_text(summary_md, encoding="utf-8")

    do_archive = harvest.get("archive", True)
    archive_dst = None
    if do_archive:
        date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
        archive_dst = archive_root_dir(repo_dir) / f"{branch_key}__{date_tag}"
        archive_branch_dir(branch_dir, archive_dst)
        head = branch_manifest.get("last_seen_head") or "<unknown>"
        notes_short = (harvest.get("notes") or "").splitlines()[0][:80] if harvest.get("notes") else ""
        index_line = f"- {date_tag[:4]}-{date_tag[4:6]}-{date_tag[6:8]} {branch_name} (HEAD {head}) → harvested {total} entries: {notes_short}"
        append_archive_index(archive_root_dir(repo_dir) / ARCHIVE_INDEX_NAME, index_line)

    # Event log: graduate is a repo-layer event (the branch log is gone with
    # the archive move). One row in repo/log.md captures the harvest + archive
    # destination so future readers can scan the timeline.
    log_summary = f"branch={branch_name} harvested={total}"
    log_details = [
        ("harvested_total", total),
        ("repo_overview", applied["repo_overview"]),
        ("repo_decisions", applied["repo_decisions"]),
        ("repo_glossary", applied["repo_glossary"]),
        ("archived_to", archive_dst.name if archive_dst else "no"),
    ]
    if harvest.get("notes"):
        log_details.append(("notes", (harvest["notes"] or "").splitlines()[0][:120]))
    append_log_event(
        paths.get("repo_log"),
        "graduate",
        kind="apply",
        summary=log_summary,
        details=log_details,
    )

    print(json.dumps({
        "branch": branch_name,
        "harvested": applied,
        "harvested_total": total,
        "archive_summary": str((archive_dst or branch_dir) / "archive_summary.md"),
        "archived_to": str(archive_dst) if archive_dst else None,
        "queue_waited": queue_waited,
    }, ensure_ascii=False, indent=2))
    return 0


def _apply_workspace_validated(context, harvest, *, queue_waited=False):
    ws = context["workspace"]
    ws_dir = context["workspace_dir"]
    if not ws_dir.exists():
        raise ValueError(f"workspace memory not initialized: {ws_dir}")

    repos = ws.get("repos") or []
    repos_by_name = {r["name"]: r for r in repos}
    repos_by_key = {r["repo_key"]: r for r in repos}

    # Combine repo_targets with optional top-level repo_* entries.
    patches_by_repo = {}
    for target_name, patch in (harvest.get("repo_targets") or {}).items():
        patches_by_repo[target_name] = {
            "repo_overview": list(patch.get("repo_overview") or []),
            "repo_decisions": list(patch.get("repo_decisions") or []),
            "repo_glossary": list(patch.get("repo_glossary") or []),
        }

    top_level_has_entries = any(
        bool(harvest.get(k)) for k in ("repo_overview", "repo_decisions", "repo_glossary")
    )
    if top_level_has_entries:
        chosen = None
        if ws.get("current_repo"):
            chosen = ws["current_repo"]["name"]
        elif len(repos) == 1:
            chosen = repos[0]["name"]
        if not chosen:
            raise ValueError(
                "workspace graduate with multiple repos requires 'repo_targets': "
                '{"<repo_name>": {"repo_decisions": [...], ...}} instead of top-level repo_* keys'
            )
        slot = patches_by_repo.setdefault(
            chosen, {"repo_overview": [], "repo_decisions": [], "repo_glossary": []}
        )
        for k in ("repo_overview", "repo_decisions", "repo_glossary"):
            slot[k].extend(harvest.get(k) or [])

    # Validate all target repos exist before mutating anything.
    resolved_targets = []
    for target_name, patch in patches_by_repo.items():
        subrepo = repos_by_name.get(target_name) or repos_by_key.get(target_name)
        if subrepo is None:
            raise ValueError(
                f"unknown workspace repo target '{target_name}'; available: {sorted(repos_by_name.keys())}"
            )
        resolved_targets.append((subrepo, patch))

    harvested_by_repo = {}
    total = 0
    for subrepo, patch in resolved_targets:
        _, _, rpaths = ensure_repo_shared_layer(
            subrepo.get("realpath") or subrepo.get("path"),
            context_dir=context.get("context_dir"),
        )
        applied_repo = {
            "repo_overview": _apply_entries(rpaths["repo_overview"], patch.get("repo_overview")),
            "repo_decisions": _apply_entries(rpaths["repo_decisions"], patch.get("repo_decisions")),
            "repo_glossary": _apply_entries(rpaths["repo_glossary"], patch.get("repo_glossary")),
        }
        repo_total = sum(applied_repo.values())
        harvested_by_repo[subrepo["name"]] = applied_repo
        total += repo_total
        if repo_total:
            append_log_event(
                rpaths.get("repo_log"),
                "graduate",
                kind="workspace-apply",
                summary=f"workspace={ws['workspace_name']} harvested={repo_total}",
                details=[
                    ("workspace_key", ws["workspace_key"]),
                    ("repo_overview", applied_repo["repo_overview"]),
                    ("repo_decisions", applied_repo["repo_decisions"]),
                    ("repo_glossary", applied_repo["repo_glossary"]),
                ],
            )

    ws_manifest = read_json(ws["paths"]["manifest"])
    summary_md = build_workspace_archive_summary(ws_manifest, harvest_notes=harvest.get("notes"))
    (ws_dir / "archive_summary.md").write_text(summary_md, encoding="utf-8")

    do_archive = harvest.get("archive", True)
    archive_dst = None
    unlinked_count = 0
    if do_archive:
        date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
        archive_root = workspace_archive_root_dir(ws["workspace_storage_root"])
        archive_dst = archive_root / f"{ws['workspace_key']}__{date_tag}"
        archive_branch_dir(ws_dir, archive_dst)
        notes_short = (harvest.get("notes") or "").splitlines()[0][:80] if harvest.get("notes") else ""
        index_line = (
            f"- {date_tag[:4]}-{date_tag[4:6]}-{date_tag[6:8]} workspace:{ws['workspace_name']} "
            f"({ws['workspace_key']}) → harvested {total} entries: {notes_short}"
        )
        append_archive_index(archive_root / ARCHIVE_INDEX_NAME, index_line)
        unlink_res = unregister_workspace_links(
            workspace_key=ws["workspace_key"],
            workspace_root=ws["workspace_root"],
            context_dir=context.get("context_dir"),
        )
        unlinked_count = unlink_res["removed"]
        cfg_path = ws["workspace_root"] / WORKSPACE_CONFIG_NAME
        if cfg_path.is_file():
            cfg = read_workspace_config(ws["workspace_root"])
            if cfg.get("mode") == "workspace":
                cfg["mode"] = "archived"
                cfg["archived_at"] = now_iso()
                cfg["archived_to"] = str(archive_dst)
                write_workspace_config(ws["workspace_root"], cfg)

    print(json.dumps({
        "mode": "workspace",
        "workspace_name": ws["workspace_name"],
        "workspace_key": ws["workspace_key"],
        "harvested_by_repo": harvested_by_repo,
        "harvested_total": total,
        "archive_summary": str((archive_dst or ws_dir) / "archive_summary.md"),
        "archived_to": str(archive_dst) if archive_dst else None,
        "unlinked_count": unlinked_count,
        "queue_waited": queue_waited,
    }, ensure_ascii=False, indent=2))
    return 0


def command_apply(args):
    # Pre-flight first: bad input should return immediately even if another
    # session is currently applying a valid graduate harvest.
    context = _resolve_apply_context(args)
    harvest = _load_harvest(args.harvest_file)
    with _graduate_apply_queue(context["lock_dir"]) as waited:
        if context.get("mode") == "workspace":
            return _apply_workspace_validated(context, harvest, queue_waited=waited)
        return _apply_validated(context, harvest, queue_waited=waited)


def command_index(args):
    ws_target = _maybe_workspace_target(args)
    if ws_target is not None:
        ws = ws_target["workspace"]
        index_path = workspace_archive_root_dir(ws["workspace_storage_root"]) / ARCHIVE_INDEX_NAME
        if not index_path.exists():
            print(json.dumps({"mode": "workspace", "index_path": str(index_path), "exists": False, "entries": []}, ensure_ascii=False))
            return 0
        text = index_path.read_text(encoding="utf-8")
        entries = [line for line in text.splitlines() if line.startswith("- ")]
        print(json.dumps({
            "mode": "workspace",
            "index_path": str(index_path),
            "exists": True,
            "entries": entries,
        }, ensure_ascii=False, indent=2))
        return 0

    if detect_no_git_mode(args.repo):
        print(json.dumps({"error": "no-git mode: no archive index"}, ensure_ascii=False))
        return 1

    repo_root, _, _, _, _, repo_dir, _ = get_branch_paths(args.repo, args.context_dir, args.branch or "HEAD")
    index_path = archive_root_dir(repo_dir) / ARCHIVE_INDEX_NAME
    if not index_path.exists():
        print(json.dumps({"index_path": str(index_path), "exists": False, "entries": []}, ensure_ascii=False))
        return 0
    text = index_path.read_text(encoding="utf-8")
    entries = [line for line in text.splitlines() if line.startswith("- ")]
    print(json.dumps({
        "index_path": str(index_path),
        "exists": True,
        "entries": entries,
    }, ensure_ascii=False, indent=2))
    return 0


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=".", help="Path inside the target Git repository")
    common.add_argument("--context-dir", help="User-home storage root override")
    common.add_argument("--branch", help="Branch name override (defaults to current)")
    common.add_argument("--workspace-dir", help="Explicit workspace memory directory override")

    parser = argparse.ArgumentParser(description="Graduate a branch's dev-memory: harvest reusable knowledge, then archive.")
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    p_dry = sub.add_parser("dry-run", parents=[common], help="Dump branch + repo sections for harvest review")
    p_dry.set_defaults(func=command_dry_run)

    p_apply = sub.add_parser("apply", parents=[common], help="Apply harvest patch and archive branch dir")
    p_apply.add_argument("--harvest-file", required=True, help="Path to harvest.json")
    p_apply.set_defaults(func=command_apply)

    p_idx = sub.add_parser("index", parents=[common], help="List archived branches")
    p_idx.set_defaults(func=command_index)

    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
