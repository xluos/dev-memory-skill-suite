#!/usr/bin/env python3
"""Manage first-class workspace memory (init / show / primary / unlink)."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dev_memory_common import (  # noqa: E402
    WORKSPACE_CONFIG_NAME,
    detect_workspace_identity,
    get_workspace_links_path,
    get_workspace_storage_root,
    initialize_workspace_assets,
    inspect_workspace_repos,
    list_repos_in_workspace,
    now_iso,
    read_workspace_config,
    read_workspace_links,
    resolve_workspace_target,
    run_git,
    unregister_workspace_links,
    write_workspace_config,
)


def _resolve_workspace_root_arg(args):
    raw = getattr(args, "workspace", None) or getattr(args, "repo", None) or "."
    return Path(raw).expanduser().resolve()


def _is_git_repo_dir(path: Path) -> bool:
    probe = run_git(["rev-parse", "--show-toplevel"], cwd=path, check=False)
    return probe.returncode == 0 and bool(probe.stdout.strip())


def command_init(args):
    ws_root = _resolve_workspace_root_arg(args)
    if not ws_root.exists() or not ws_root.is_dir():
        raise RuntimeError(f"workspace directory does not exist: {ws_root}")
    if _is_git_repo_dir(ws_root):
        raise RuntimeError(
            f"'{ws_root}' is inside a Git repository, not a workspace root. "
            "Run `dev-memory-cli init` for single-repo memory or pass `--workspace <workspace-root>`."
        )

    target = initialize_workspace_assets(
        ws_root,
        context_dir=args.context_dir,
        write_config=True,
    )
    repos_out = [
        {
            "name": r["name"],
            "path": r["path"],
            "realpath": r["realpath"],
            "repo_key": r["repo_key"],
            "branch": r["branch"],
            "repo_dir": r["repo_dir"],
        }
        for r in target["repos"]
    ]
    payload = {
        "mode": "workspace",
        "workspace": str(target["workspace_root"]),
        "workspace_name": target["workspace_name"],
        "workspace_key": target["workspace_key"],
        "workspace_dir": str(target["workspace_dir"]),
        "config_path": target["config_path"],
        "links_path": target["links_result"]["links_path"],
        "registered_links": target["links_result"]["registered"],
        "repos": [r["name"] for r in repos_out],
        "repo_details": repos_out,
        "files": {k: str(v) for k, v in target["paths"].items()},
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def command_show(args):
    ws_root = _resolve_workspace_root_arg(args)
    resolved_ws = resolve_workspace_target(str(ws_root), context_dir=args.context_dir)
    if resolved_ws is not None and _is_git_repo_dir(ws_root):
        # Allow running `workspace show` from inside a linked subrepo.
        ws_root = resolved_ws["workspace_root"]

    config = read_workspace_config(ws_root)
    config_path = ws_root / WORKSPACE_CONFIG_NAME
    repos_info = inspect_workspace_repos(ws_root, context_dir=args.context_dir)
    links_data = read_workspace_links(context_dir=args.context_dir)
    links_map = links_data.get("links") or {}

    cfg_mode = config.get("mode")
    mode = cfg_mode if isinstance(cfg_mode, str) and cfg_mode else "legacy"
    ws_key = None
    ws_dir = None
    initialized = False
    if mode == "workspace" or config.get("workspace_key"):
        identity = detect_workspace_identity(ws_root)
        ws_key = identity["workspace_key"]
        ws_dir = get_workspace_storage_root(args.context_dir) / ws_key
        initialized = ws_dir.is_dir() and (ws_dir / "manifest.json").is_file()
        if initialized and cfg_mode is None:
            mode = "workspace"

    repo_details = []
    for r in repos_info:
        link_entry = links_map.get(r["realpath"]) or links_map.get(r["path"])
        linked = bool(
            isinstance(link_entry, dict)
            and ws_key
            and link_entry.get("workspace_key") == ws_key
        )
        repo_memory_dir = Path(r["repo_dir"]) / "repo"
        repo_details.append({
            "name": r["name"],
            "path": r["path"],
            "realpath": r["realpath"],
            "repo_key": r["repo_key"],
            "branch": r["branch"],
            "repo_dir": r["repo_dir"],
            "linked": linked,
            "repo_memory_exists": repo_memory_dir.is_dir(),
        })

    payload = {
        "workspace": str(ws_root),
        "config_path": str(config_path),
        "mode": mode,
        "workspace_key": ws_key,
        "workspace_dir": str(ws_dir) if ws_dir else None,
        "initialized": initialized,
        "primary_repo": config.get("primary_repo") or config.get("primaryRepo") or None,
        "links_path": str(get_workspace_links_path(args.context_dir)),
        "repos": [r["name"] for r in repo_details],
        "repo_details": repo_details,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def command_primary(args):
    ws_root = _resolve_workspace_root_arg(args)
    repos = list_repos_in_workspace(ws_root)
    repo_names = [p.name for p in repos]
    primary = (args.repo_name or "").strip()
    if not primary:
        raise RuntimeError("workspace primary requires a repo basename")
    if primary not in repo_names:
        raise RuntimeError(
            f"repo '{primary}' not found under {ws_root}. Available: {', '.join(repo_names) or '(none)'}"
        )
    config = read_workspace_config(ws_root)
    config["primary_repo"] = primary
    config["updated_at"] = now_iso()
    config_path = write_workspace_config(ws_root, config)
    print(json.dumps({
        "workspace": str(ws_root),
        "config_path": str(config_path),
        "primary_repo": primary,
    }, ensure_ascii=False, indent=2))
    return 0


def command_unlink(args):
    ws_root = _resolve_workspace_root_arg(args)
    resolved_ws = resolve_workspace_target(str(ws_root), context_dir=args.context_dir)
    if resolved_ws is not None and _is_git_repo_dir(ws_root):
        ws_root = resolved_ws["workspace_root"]

    config = read_workspace_config(ws_root)
    identity = detect_workspace_identity(ws_root)
    ws_key = config.get("workspace_key") or identity["workspace_key"]

    res = unregister_workspace_links(
        workspace_key=ws_key,
        workspace_root=ws_root,
        context_dir=args.context_dir,
    )
    config_updated = False
    config_path = ws_root / WORKSPACE_CONFIG_NAME
    if config_path.is_file() and config.get("mode") == "workspace":
        config["mode"] = "unlinked"
        config["updated_at"] = now_iso()
        write_workspace_config(ws_root, config)
        config_updated = True

    print(json.dumps({
        "workspace": str(ws_root),
        "workspace_key": ws_key,
        "unlinked_count": res["removed"],
        "links_path": res["links_path"],
        "config_path": str(config_path),
        "config_updated": config_updated,
    }, ensure_ascii=False, indent=2))
    return 0


def _add_ws_args(sub):
    sub.add_argument("--workspace", help="Path to the workspace root directory (defaults to cwd)")
    sub.add_argument("--repo", help="Alias for --workspace")
    sub.add_argument("--context-dir", help="Storage root override (defaults to ~/.dev-memory/repos)")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Manage first-class workspace memory for multi-repo workspaces."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize workspace-level memory and link all subrepos")
    _add_ws_args(p_init)

    p_show = sub.add_parser("show", help="Show workspace configuration, memory status, and subrepos")
    _add_ws_args(p_show)

    p_primary = sub.add_parser("primary", help="Set legacy primary_repo for a workspace")
    p_primary.add_argument("repo_name", help="Subrepo directory basename")
    _add_ws_args(p_primary)

    p_unlink = sub.add_parser("unlink", help="Unregister subrepo links and disable workspace mode")
    _add_ws_args(p_unlink)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "init":
            return command_init(args)
        if args.command == "show":
            return command_show(args)
        if args.command == "primary":
            return command_primary(args)
        if args.command == "unlink":
            return command_unlink(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
