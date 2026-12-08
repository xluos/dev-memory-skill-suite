#!/usr/bin/env python3
"""
dev-memory-setup: initialize the skeleton AND merge any unsorted.md content
into the structured v2 files. In v2, setup is no longer a gate — capture
lazy-inits files on first write. Setup's job is now:

  1. Ensure skeleton exists (idempotent).
  2. Scan unsorted.md and present each entry to the user for classification.
  3. Route user's choices into decisions/risks/glossary/shared-*.
  4. Mark manifest.setup_completed = true.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dev_memory_common import (
    asset_paths,
    detect_workspace_mode,
    ensure_branch_paths_exist,
    get_no_git_paths,
    get_setup_completed,
    initialize_assets,
    initialize_workspace_assets,
    mark_setup_completed,
    resolve_memory_target,
    resolve_workspace_target,
    run_git,
    split_sections,
    upsert_markdown_section,
)


def _extract_unsorted_entries(unsorted_path):
    """Parse unsorted.md into a list of individual entries. Each entry is a
    bullet line or a paragraph; we split on top-level bullets to give the
    user one-at-a-time classification. Returns [] if empty or only
    placeholder text.
    """
    if not unsorted_path.exists():
        return []
    content = unsorted_path.read_text(encoding="utf-8")
    _, sections = split_sections(content)
    entries = []
    for _, body in sections:
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped in ("- 待补充", "- 待刷新"):
                continue
            # Only include top-level bullets; nested lines get combined.
            if stripped.startswith("- "):
                entries.append(stripped[2:].strip())
            elif entries:
                # Continuation of the previous bullet.
                entries[-1] = entries[-1] + " " + stripped
    return entries


def _report_skeleton(paths, setup_completed):
    """Build the `files` key for the setup output."""
    return {
        "setup_completed": setup_completed,
        "files": {key: str(value) for key, value in paths.items()},
    }


def command_init(args):
    explicit_mode = getattr(args, "mode", None) or "auto"
    if explicit_mode == "no-git":
        target_dir = Path(args.repo).expanduser().resolve()
        probe = run_git(["rev-parse", "--show-toplevel"], cwd=target_dir, check=False)
        if probe.returncode == 0 and probe.stdout.strip():
            raise RuntimeError(f"'{target_dir}' is inside a Git repository; cannot initialize with --mode no-git")
        repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir = get_no_git_paths(
            str(target_dir), args.context_dir
        )
        paths = initialize_assets(repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir)
        report = _report_skeleton(paths, get_setup_completed(paths["manifest"]))
        unsorted_entries = _extract_unsorted_entries(paths["unsorted"])
        report.update(
            {
                "repo_root": str(repo_root),
                "repo_key": repo_key,
                "branch": branch_name,
                "storage_root": str(storage_root),
                "repo_dir": str(repo_dir),
                "branch_dir": str(branch_dir),
                "unsorted_entries": unsorted_entries,
                "unsorted_count": len(unsorted_entries),
                "mode": "no-git",
            }
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if explicit_mode == "workspace":
        target_dir = Path(args.repo).expanduser().resolve()
        probe = run_git(["rev-parse", "--show-toplevel"], cwd=target_dir, check=False)
        if probe.returncode == 0 and probe.stdout.strip():
            raise RuntimeError(f"'{target_dir}' is inside a Git repository; cannot initialize with --mode workspace")
        ws = initialize_workspace_assets(target_dir, context_dir=args.context_dir, write_config=True)
        paths = ws["paths"]
        report = _report_skeleton(paths, get_setup_completed(paths["manifest"]))
        unsorted_entries = _extract_unsorted_entries(paths["unsorted"])
        report.update(
            {
                "mode": "workspace",
                "workspace": str(ws["workspace_root"]),
                "workspace_name": ws["workspace_name"],
                "workspace_key": ws["workspace_key"],
                "workspace_dir": str(ws["workspace_dir"]),
                "config_path": ws.get("config_path"),
                "links_path": (ws.get("links_result") or {}).get("links_path"),
                "repos": [r["name"] for r in ws["repos"]],
                "repo_root": str(ws["workspace_root"]),
                "repo_key": ws["workspace_key"],
                "branch": f"workspace:{ws['workspace_name']}",
                "storage_root": str(ws["workspace_storage_root"]),
                "repo_dir": str(ws["workspace_dir"]),
                "branch_dir": str(ws["workspace_dir"]),
                "unsorted_entries": unsorted_entries,
                "unsorted_count": len(unsorted_entries),
            }
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.branch is None:
        ws_existing = resolve_workspace_target(args.repo, context_dir=args.context_dir)
        if ws_existing is not None or detect_workspace_mode(args.repo):
            ws_root = ws_existing["workspace_root"] if ws_existing is not None else Path(args.repo).expanduser().resolve()
            ws = initialize_workspace_assets(ws_root, context_dir=args.context_dir, write_config=True)
            paths = ws["paths"]
            report = _report_skeleton(paths, get_setup_completed(paths["manifest"]))
            unsorted_entries = _extract_unsorted_entries(paths["unsorted"])
            report.update(
                {
                    "mode": "workspace",
                    "workspace": str(ws["workspace_root"]),
                    "workspace_name": ws["workspace_name"],
                    "workspace_key": ws["workspace_key"],
                    "workspace_dir": str(ws["workspace_dir"]),
                    "config_path": ws.get("config_path"),
                    "links_path": (ws.get("links_result") or {}).get("links_path"),
                    "repos": [r["name"] for r in ws["repos"]],
                    "repo_root": str(ws["workspace_root"]),
                    "repo_key": ws["workspace_key"],
                    "branch": f"workspace:{ws['workspace_name']}",
                    "storage_root": str(ws["workspace_storage_root"]),
                    "repo_dir": str(ws["workspace_dir"]),
                    "branch_dir": str(ws["workspace_dir"]),
                    "unsorted_entries": unsorted_entries,
                    "unsorted_count": len(unsorted_entries),
                }
            )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0

    repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir, paths = ensure_branch_paths_exist(
        args.repo, args.context_dir, args.branch
    )
    report = _report_skeleton(paths, get_setup_completed(paths["manifest"]))

    unsorted_entries = _extract_unsorted_entries(paths["unsorted"])
    report.update(
        {
            "repo_root": str(repo_root),
            "repo_key": repo_key,
            "branch": branch_name,
            "storage_root": str(storage_root),
            "repo_dir": str(repo_dir),
            "branch_dir": str(branch_dir),
            "unsorted_entries": unsorted_entries,
            "unsorted_count": len(unsorted_entries),
            "mode": "init",
        }
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


# Merge plan: the caller (agent) receives unsorted entries from `init`,
# asks the user (or classifies with LLM) which bucket each goes to, then
# submits the classification as a JSON file to `merge-unsorted`.
#
# plan.json format:
# {
#   "classifications": [
#     {"entry": "original bullet text", "kind": "decision|risk|glossary|source|shared-*|skip"},
#     ...
#   ],
#   "clear_unsorted_on_done": true
# }
#
# The kind values match dev-memory-capture's KIND_MAP.

_SETUP_KIND_TO_TARGET = {
    "decision": ("decisions", "关键决策与原因"),
    "risk": ("risks", "阻塞与注意点"),
    "glossary": ("glossary", "当前有效上下文"),
    "source": ("glossary", "分支源资料入口"),
    "shared-decision": ("repo_decisions", "跨分支通用决策"),
    "shared-context": ("repo_glossary", "长期有效背景"),
    "shared-source": ("repo_glossary", "共享入口"),
}


def _apply_classifications(paths, classifications):
    """Group classifications by target section, then upsert-merge each group
    into the target file. Returns a per-section tally.
    """
    groups = {}  # (file_key, section) -> list of entry strings
    skipped = 0
    for item in classifications or []:
        entry = (item.get("entry") or "").strip()
        kind = (item.get("kind") or "").strip()
        if not entry:
            continue
        if kind == "skip" or not kind:
            skipped += 1
            continue
        target = _SETUP_KIND_TO_TARGET.get(kind)
        if not target:
            skipped += 1
            continue
        groups.setdefault(target, []).append(entry)

    tally = {}
    for (file_key, section), entries in groups.items():
        # Append to existing section rather than replace — preserves whatever
        # was already in decisions/progress/etc. before setup merge ran.
        from dev_memory_common import append_to_section
        body = "\n".join(f"- {e}" for e in entries)
        if file_key not in paths:
            file_key = "pending_promotion"
            section = "候选条目"
        path = paths[file_key]
        append_to_section(
            path,
            section,
            body,
            max_entries=20 if file_key.startswith("repo_") else None,
        )
        tally[f"{file_key}:{section}"] = len(entries)
    return {"applied": tally, "skipped": skipped}


def _clear_unsorted(unsorted_path):
    """After merge, reset unsorted.md to its placeholder template."""
    from dev_memory_common import template_unsorted
    unsorted_path.write_text(template_unsorted(), encoding="utf-8")


def command_merge_unsorted(args):
    target = resolve_memory_target(args.repo, args.context_dir, args.branch, create=True)
    repo_root = target["repo_root"]
    branch_name = target["branch_name"]
    repo_key = target["repo_key"]
    branch_dir = target["branch_dir"]
    paths = target["paths"]

    plan = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
    classifications = plan.get("classifications") or []
    clear_on_done = plan.get("clear_unsorted_on_done", True)

    result = _apply_classifications(paths, classifications)

    if clear_on_done and result["applied"]:
        _clear_unsorted(paths["unsorted"])

    mark_setup_completed(paths["manifest"])

    print(
        json.dumps(
            {
                "repo_root": str(repo_root),
                "repo_key": repo_key,
                "branch": branch_name,
                "branch_dir": str(branch_dir),
                "mode": "merge-unsorted",
                "applied": result["applied"],
                "skipped": result["skipped"],
                "unsorted_cleared": clear_on_done and bool(result["applied"]),
                "setup_completed": True,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def command_mark_completed(args):
    """Just flip setup_completed to true without touching unsorted. Use when
    there's nothing to merge but the user wants to formally mark setup done
    so classifier defaults shift from unsorted to progress."""
    target = resolve_memory_target(args.repo, args.context_dir, args.branch, create=True)
    branch_name = target["branch_name"]
    branch_dir = target["branch_dir"]
    paths = target["paths"]
    mark_setup_completed(paths["manifest"])
    print(
        json.dumps(
            {
                "branch": branch_name,
                "branch_dir": str(branch_dir),
                "mode": "mark-completed",
                "setup_completed": True,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _add_common_args(p):
    p.add_argument("--repo", default=".", help="Path inside the target Git repository")
    p.add_argument("--context-dir", help="User-home storage root. Defaults to ~/.dev-memory/repos")
    p.add_argument("--branch", help="Branch name. Defaults to the current checked-out branch")


def main():
    parser = argparse.ArgumentParser(
        description="Initialize repo+branch dev-memory skeleton, merge unsorted content, and mark setup done.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Ensure skeleton exists, return paths + unsorted entries for review")
    _add_common_args(p_init)
    p_init.add_argument(
        "--mode",
        choices=("auto", "workspace", "no-git"),
        default="auto",
        help="Explicitly override initialization mode (auto, workspace, or no-git)",
    )

    p_merge = sub.add_parser("merge-unsorted", help="Apply a classification plan over unsorted entries")
    _add_common_args(p_merge)
    p_merge.add_argument("--plan-file", required=True, help="Path to JSON plan with classifications")

    p_mark = sub.add_parser("mark-completed", help="Flip manifest.setup_completed = true without merging")
    _add_common_args(p_mark)

    # Backward-compat: old callers ran `init_dev_memory.py --repo X` with no
    # subcommand. If argv starts with a flag (not a known subcommand or help),
    # inject `init` so the legacy invocation still works.
    argv = sys.argv[1:]
    known_cmds = {"init", "merge-unsorted", "mark-completed"}
    if argv and argv[0] not in known_cmds and argv[0] not in ("-h", "--help"):
        argv = ["init"] + argv

    args = parser.parse_args(argv)
    try:
        return {
            "init": command_init,
            "merge-unsorted": command_merge_unsorted,
            "mark-completed": command_mark_completed,
        }[args.command](args)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
