import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_JS = REPO_ROOT / "bin" / "dev-memory.js"
sys.path.insert(0, str(REPO_ROOT / "lib"))

import dev_memory_common as common_mod
import dev_memory_daily as daily_mod
import dev_memory_session_scan as scanner_mod


def _init_git_repo(path: Path, branch: str = "main", remote: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True)
    if remote:
        subprocess.run(["git", "remote", "add", "origin", remote], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text(f"# {path.name}\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def _add_worktree(main_repo: Path, wt_path: Path, branch: str) -> Path:
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(wt_path)],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    return wt_path


def _run_cli(args, *, cwd, env, stdin_text=None):
    return subprocess.run(
        ["node", str(CLI_JS), *args],
        cwd=cwd,
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _setup_featspace_fixture(tmp_path):
    """Create a realistic featspace workspace with symlinked git worktrees."""
    storage = tmp_path / "mem" / "repos"
    dev_home = tmp_path / "mem"
    env = {
        **os.environ,
        "DEV_MEMORY_ROOT": str(storage),
        "DEV_MEMORY_HOME": str(dev_home),
    }

    repos_origin = tmp_path / "origins"
    fe_main = _init_git_repo(repos_origin / "baike_community", branch="main", remote="git@code.example.com:fe/baike_community.git")
    be_main = _init_git_repo(repos_origin / "ip_wiki", branch="main", remote="git@code.example.com:be/ip_wiki.git")

    wt_fe = _add_worktree(fe_main, tmp_path / "worktrees" / "baike_community" / "worldbook-mix", "feature/worldbook-mix")
    wt_be = _add_worktree(be_main, tmp_path / "worktrees" / "ip_wiki" / "worldbook-mix", "feature/worldbook-mix")

    ws_root = tmp_path / "featspace" / "active" / "worldbook-mix"
    ws_root.mkdir(parents=True, exist_ok=True)
    sym_fe = ws_root / "baike_community"
    sym_be = ws_root / "ip_wiki"
    sym_fe.symlink_to(wt_fe)
    sym_be.symlink_to(wt_be)

    return {
        "storage": storage,
        "dev_home": dev_home,
        "env": env,
        "ws_root": ws_root,
        "sym_fe": sym_fe,
        "sym_be": sym_be,
        "wt_fe": wt_fe,
        "wt_be": wt_be,
        "fe_main": fe_main,
        "be_main": be_main,
    }


def test_workspace_init_symlinks_shared_board_and_realtime_hooks(tmp_path):
    fx = _setup_featspace_fixture(tmp_path)
    env = fx["env"]
    ws_root = fx["ws_root"]
    sym_fe = fx["sym_fe"]
    wt_be = fx["wt_be"]

    # Seed repo-level shared decisions for baike_community so SessionStart surfaces subrepo repo/ summary.
    _, _, fe_rpaths = common_mod.ensure_repo_shared_layer(fx["wt_fe"], context_dir=str(fx["storage"]))
    common_mod.append_to_section(
        fe_rpaths["repo_decisions"],
        "跨分支通用决策",
        "- 前端组件一律走统一 Design Token，不要硬编码色值",
    )

    # 1. Initialize workspace (no primary_repo required).
    init_res = _run_cli(["workspace", "init", "--workspace", str(ws_root)], cwd=ws_root, env=env)
    assert init_res.returncode == 0, init_res.stderr
    init_data = json.loads(init_res.stdout)
    assert init_data["mode"] == "workspace"
    assert set(init_data["repos"]) == {"baike_community", "ip_wiki"}
    ws_dir = Path(init_data["workspace_dir"])
    assert (ws_dir / "manifest.json").is_file()
    cfg = json.loads((ws_root / ".dev-memory-workspace.json").read_text(encoding="utf-8"))
    assert cfg["mode"] == "workspace"
    assert "primary_repo" not in cfg

    # workspace show reports mode + linked subrepos.
    show_res = _run_cli(["workspace", "show", "--workspace", str(ws_root)], cwd=ws_root, env=env)
    assert show_res.returncode == 0, show_res.stderr
    show_data = json.loads(show_res.stdout)
    assert show_data["mode"] == "workspace"
    assert show_data["initialized"] is True
    assert all(r["linked"] is True for r in show_data["repo_details"])

    # 2. Board claim from symlink path auto-tags subrepo as scope, writes to workspace board.
    c_fe = _run_cli(
        [
            "board", "claim", "--repo", str(sym_fe),
            "--actor", "paseo", "--session-id", "sess-fe",
            "--summary", "调整百科编辑器弹窗",
        ],
        cwd=sym_fe,
        env=env,
    )
    assert c_fe.returncode == 0, c_fe.stderr
    c_fe_data = json.loads(c_fe.stdout)
    assert c_fe_data["mode"] == "workspace"
    assert c_fe_data["claim"]["scope"] == "baike_community"
    assert Path(c_fe_data["board_path"]).parent == ws_dir

    # 3. Board post from physical realpath worktree writes to the exact same workspace board.
    p_be = _run_cli(
        [
            "board", "post", "--repo", str(wt_be),
            "--kind", "decision-draft", "--actor", "codex",
            "--text", "后端字段 worldbook_id 统一使用 int64 字符串序列化",
        ],
        cwd=wt_be,
        env=env,
    )
    assert p_be.returncode == 0, p_be.stderr
    p_be_data = json.loads(p_be.stdout)
    assert p_be_data["mode"] == "workspace"
    assert p_be_data["revision"] == 2
    assert Path(p_be_data["board_path"]).parent == ws_dir

    # 4. SessionStart from workspace root injects <live_board> + subrepo repo/ shared layer.
    root_hook_in = json.dumps({"session_id": "sess-root", "cwd": str(ws_root)})
    start_root = _run_cli(["hook", "session-start"], cwd=ws_root, env=env, stdin_text=root_hook_in)
    assert start_root.returncode == 0, start_root.stderr
    ctx_root = json.loads(start_root.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "<live_board>" in ctx_root
    assert "worldbook_id 统一使用 int64 字符串序列化" in ctx_root
    assert "前端组件一律走统一 Design Token" in ctx_root
    assert "工作区需求层" in ctx_root

    # SessionStart from physical worktree path also loads the unified workspace context!
    be_hook_in = json.dumps({"session_id": "sess-be", "cwd": str(wt_be)})
    start_be = _run_cli(["hook", "session-start"], cwd=wt_be, env=env, stdin_text=be_hook_in)
    assert start_be.returncode == 0, start_be.stderr
    ctx_be = json.loads(start_be.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "<live_board>" in ctx_be
    assert "调整百科编辑器弹窗" in ctx_be
    assert "当前所在子仓：`ip_wiki`" in ctx_be

    # 5. UserPromptSubmit incremental sync across root & subrepos.
    # No changes since SessionStart -> zero overhead {}.
    sync_noop = _run_cli(["hook", "prompt-sync"], cwd=ws_root, env=env, stdin_text=root_hook_in)
    assert json.loads(sync_noop.stdout) == {}

    # Post from symlink FE -> root & physical BE both get only the new delta!
    assert _run_cli(
        [
            "board", "post", "--repo", str(sym_fe),
            "--kind", "blocker", "--actor", "botmux",
            "--text", "等待 IDL 合入后联调世界观接口",
        ],
        cwd=sym_fe,
        env=env,
    ).returncode == 0

    sync_root = _run_cli(["hook", "prompt-sync"], cwd=ws_root, env=env, stdin_text=root_hook_in)
    delta_root = json.loads(sync_root.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "等待 IDL 合入后联调世界观接口" in delta_root
    assert "worldbook_id 统一使用 int64" not in delta_root

    sync_be = _run_cli(["hook", "prompt-sync"], cwd=wt_be, env=env, stdin_text=be_hook_in)
    delta_be = json.loads(sync_be.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "等待 IDL 合入后联调世界观接口" in delta_be

    # Subsequent prompt-sync is quiet again.
    assert json.loads(_run_cli(["hook", "prompt-sync"], cwd=wt_be, env=env, stdin_text=be_hook_in).stdout) == {}

    # 6. Stop hook from physical BE refreshes claim with <repo_name>/<rel_path>.
    (wt_be / "handler.go").write_text("package main\n", encoding="utf-8")
    stop_res = _run_cli(
        ["hook", "stop", "--client", "codex"],
        cwd=wt_be,
        env=env,
        stdin_text=json.dumps({"session_id": "sess-be-stop", "cwd": str(wt_be)}),
    )
    assert stop_res.returncode == 0, stop_res.stderr
    board_after = json.loads(_run_cli(["board", "show", "--repo", str(ws_root), "--json"], cwd=ws_root, env=env).stdout)
    assert any("ip_wiki/handler.go" in (c.get("files") or []) for c in board_after["state"]["claims"])


def test_legacy_workspace_safety_and_compat(tmp_path):
    storage = tmp_path / "mem" / "repos"
    env = {**os.environ, "DEV_MEMORY_ROOT": str(storage)}

    ws = tmp_path / "legacy-ws"
    ws.mkdir()
    repo_a = _init_git_repo(ws / "repo-a", branch="feature/a")
    _init_git_repo(ws / "repo-b", branch="feature/b")

    # Without mode: workspace and without primary_repo -> board post refuses and NEVER creates .dev-memory-id!
    bad = _run_cli(
        ["board", "post", "--repo", str(ws), "--text", "should fail"],
        cwd=ws,
        env=env,
    )
    assert bad.returncode != 0
    assert "workspace init" in bad.stderr
    assert not (ws / ".dev-memory-id").exists()

    # With legacy primary_repo only (no mode: workspace) -> routes cleanly to repo-a!
    (ws / ".dev-memory-workspace.json").write_text(
        json.dumps({"primary_repo": "repo-a"}) + "\n",
        encoding="utf-8",
    )
    ok = _run_cli(
        ["board", "post", "--repo", str(ws), "--text", "legacy primary post"],
        cwd=ws,
        env=env,
    )
    assert ok.returncode == 0, ok.stderr
    ok_data = json.loads(ok.stdout)
    assert "workspaces" not in ok_data["board_path"]
    assert not (ws / ".dev-memory-id").exists()

    # Running `dev-memory-cli init` directly in an unmarked workspace root initializes first-class workspace mode.
    ws2 = tmp_path / "auto-init-ws"
    ws2.mkdir()
    _init_git_repo(ws2 / "svc-a", branch="main")
    _init_git_repo(ws2 / "svc-b", branch="main")
    auto_init = _run_cli(["init", "--repo", str(ws2)], cwd=ws2, env=env)
    assert auto_init.returncode == 0, auto_init.stderr
    auto_data = json.loads(auto_init.stdout)
    assert auto_data["mode"] == "workspace"
    assert set(auto_data["repos"]) == {"svc-a", "svc-b"}


def test_hub_no_git_isolation_and_explicit_marker_prevents_drift(tmp_path, monkeypatch):
    storage = tmp_path / "mem" / "repos"
    dev_home = tmp_path / "mem"
    env = {
        **os.environ,
        "DEV_MEMORY_ROOT": str(storage),
        "DEV_MEMORY_HOME": str(dev_home),
    }

    # 1. Create Hub dir ~/work/ initialized in no-git mode (.dev-memory-id).
    hub = tmp_path / "work"
    hub.mkdir()
    hub_init = _run_cli(["init", "--repo", str(hub)], cwd=hub, env=env)
    assert hub_init.returncode == 0, hub_init.stderr
    assert (hub / ".dev-memory-id").is_file()

    assert _run_cli(
        ["capture", "record", "--repo", str(hub), "--kind", "decision", "--content", "Hub 全局备忘：周报每周五发"],
        cwd=hub,
        env=env,
    ).returncode == 0

    # 2. User later clones a small git repo directly under Hub (level-1 child `.git`!)
    # AND nests a specialized multi-repo workspace under Hub/spaces/active/feat-alpha/.
    quick_tool = _init_git_repo(hub / "quick-tool", branch="main")

    nested_ws = hub / "spaces" / "active" / "feat-alpha"
    nested_ws.mkdir(parents=True)
    nested_fe = _init_git_repo(nested_ws / "fe", branch="feature/alpha")
    nested_be = _init_git_repo(nested_ws / "be", branch="feature/alpha")
    ws_init = _run_cli(["workspace", "init", "--workspace", str(nested_ws)], cwd=nested_ws, env=env)
    assert ws_init.returncode == 0, ws_init.stderr
    assert _run_cli(
        ["capture", "record", "--repo", str(nested_ws), "--kind", "decision", "--content", "Alpha 专项：接口走 gRPC"],
        cwd=nested_ws,
        env=env,
    ).returncode == 0

    # 3. Verify Hub NEVER drifts into workspace mode even though hub/quick-tool/.git exists!
    monkeypatch.setenv("DEV_MEMORY_ROOT", str(storage))
    monkeypatch.setenv("DEV_MEMORY_HOME", str(dev_home))
    assert common_mod.detect_no_git_mode(hub) is True
    assert common_mod.detect_workspace_mode(hub) is False
    assert common_mod.resolve_workspace_target(hub) is None

    # Hub SessionStart & read show ONLY see Hub memory, never feat-alpha or quick-tool.
    hub_read = json.loads(_run_cli(["read", "show", "--repo", str(hub)], cwd=hub, env=env).stdout)
    assert hub_read["mode"] == "no-git"
    hub_start = _run_cli(
        ["hook", "session-start"],
        cwd=hub,
        env=env,
        stdin_text=json.dumps({"session_id": "hub-sess-1", "cwd": str(hub)}),
    )
    assert hub_start.returncode == 0, hub_start.stderr
    hub_ctx = json.loads(hub_start.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Hub 全局备忘：周报每周五发" in hub_ctx
    assert "Alpha 专项" not in hub_ctx

    # session-scan resolve_target on Hub resolves cleanly to Hub no-git (never workspace_primary_required).
    hub_target, hub_err = scanner_mod.resolve_target(str(hub))
    assert hub_err is None
    assert hub_target["mode"] == "no-git"

    # 4. Nested workspace & its subrepos ONLY see feat-alpha workspace memory, never Hub!
    fe_read = json.loads(_run_cli(["read", "show", "--repo", str(nested_fe)], cwd=nested_fe, env=env).stdout)
    assert fe_read["mode"] == "workspace"
    assert fe_read["workspace_name"] == "feat-alpha"
    fe_start = _run_cli(
        ["hook", "session-start"],
        cwd=nested_fe,
        env=env,
        stdin_text=json.dumps({"session_id": "fe-sess-1", "cwd": str(nested_fe)}),
    )
    fe_ctx = json.loads(fe_start.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Alpha 专项：接口走 gRPC" in fe_ctx
    assert "Hub 全局备忘" not in fe_ctx

    # 5. Standalone quick-tool under Hub stays an independent single git repo!
    assert common_mod.resolve_workspace_target(quick_tool) is None
    qt_init = _run_cli(["init", "--repo", str(quick_tool)], cwd=quick_tool, env=env)
    assert qt_init.returncode == 0, qt_init.stderr
    qt_data = json.loads(qt_init.stdout)
    assert qt_data["mode"] == "init"
    assert qt_data["branch"] == "main"

    # 6. Explicit `--mode no-git` override works even on an uninitialized dir that already contains a git repo.
    pre_hub = tmp_path / "pre-populated-hub"
    pre_hub.mkdir()
    _init_git_repo(pre_hub / "existing-repo", branch="main")
    explicit_no_git = _run_cli(["init", "--repo", str(pre_hub), "--mode", "no-git"], cwd=pre_hub, env=env)
    assert explicit_no_git.returncode == 0, explicit_no_git.stderr
    assert json.loads(explicit_no_git.stdout)["mode"] == "no-git"
    assert (pre_hub / ".dev-memory-id").is_file()
    assert common_mod.detect_no_git_mode(pre_hub) is True
    assert common_mod.detect_workspace_mode(pre_hub) is False


def test_workspace_read_capture_scan_daily_tidy_graduate_and_unlink(tmp_path, monkeypatch):
    fx = _setup_featspace_fixture(tmp_path)
    env = fx["env"]
    ws_root = fx["ws_root"]
    sym_fe = fx["sym_fe"]
    wt_be = fx["wt_be"]
    storage = fx["storage"]
    dev_home = fx["dev_home"]

    init_data = json.loads(_run_cli(["workspace", "init", "--workspace", str(ws_root)], cwd=ws_root, env=env).stdout)
    ws_dir = Path(init_data["workspace_dir"])
    ws_key = init_data["workspace_key"]

    # Seed subrepo repo/ glossary so read search covers both workspace + mounted subrepos.
    _, _, be_rpaths = common_mod.ensure_repo_shared_layer(wt_be, context_dir=str(storage))
    common_mod.append_to_section(
        be_rpaths["repo_glossary"],
        "共享入口",
        "- RPC 服务 PSM: toutiao.baike.ip_wiki",
    )

    # 1. Capture from physical worktree path writes to workspace decisions.md.
    cap = _run_cli(
        ["capture", "record", "--repo", str(wt_be), "--kind", "decision", "--content", "全栈联调统一走 ppe_worldbook_mix 泳道"],
        cwd=wt_be,
        env=env,
    )
    assert cap.returncode == 0, cap.stderr
    assert "ppe_worldbook_mix" in (ws_dir / "decisions.md").read_text(encoding="utf-8")

    # 2. Read show & search from symlink FE sees both workspace decisions and BE's repo/ glossary!
    read_show = json.loads(_run_cli(["read", "show", "--repo", str(sym_fe)], cwd=sym_fe, env=env).stdout)
    assert read_show["mode"] == "workspace"
    assert len(read_show["mounted_repos"]) == 2
    read_search = json.loads(
        _run_cli(
            ["read", "search", "--repo", str(sym_fe), "--query", "ppe_worldbook_mix", "--query", "toutiao.baike.ip_wiki"],
            cwd=sym_fe,
            env=env,
        ).stdout
    )
    assert read_search["hit_count"] >= 2
    hit_texts = "\n".join(h["text"] for h in read_search["hits"])
    assert "ppe_worldbook_mix" in hit_texts
    assert "toutiao.baike.ip_wiki" in hit_texts

    # 3. session-scan resolve_target works on root, symlink FE, and realpath BE (no workspace_primary_required!).
    monkeypatch.setenv("DEV_MEMORY_ROOT", str(storage))
    monkeypatch.setenv("DEV_MEMORY_HOME", str(dev_home))
    for path in (ws_root, sym_fe, wt_be):
        target, err = scanner_mod.resolve_target(str(path))
        assert err is None, f"failed for {path}: {err}"
        assert target["mode"] == "workspace"
        assert target["workspace_key"] == ws_key

    # 4. Board digest discovers & digests workspace whiteboard items into workspace decisions.md.
    p_res = _run_cli(
        [
            "board", "post", "--repo", str(sym_fe),
            "--kind", "decision-draft", "--actor", "paseo",
            "--text", "缓存失效时间统一设为 300s 防止穿透",
        ],
        cwd=sym_fe,
        env=env,
    )
    assert p_res.returncode == 0, p_res.stderr

    monkeypatch.setattr(scanner_mod, "SCAN_ROOT", dev_home / "jobs" / "session-scan")
    monkeypatch.setattr(scanner_mod, "choose_executor", lambda cfg: ("claude", {"command": "claude"}))
    monkeypatch.setattr(
        scanner_mod,
        "run_executor_with_retries",
        lambda *args, **kwargs: (
            {
                "title": "工作区白板消化",
                "entries": [{"kind": "decision", "content": "缓存失效时间统一设为 300s 防止穿透"}],
            },
            [],
        ),
    )
    cfg = scanner_mod.default_scan_config()
    digest_report = scanner_mod.digest_pending_boards(cfg, storage_root=storage, force=True)
    assert digest_report["done_count"] == 1, json.dumps(digest_report, ensure_ascii=False)
    assert "缓存失效时间统一设为 300s 防止穿透" in (ws_dir / "decisions.md").read_text(encoding="utf-8")

    # 5. daily prune_stale_boards & discover_changed_tidy_targets cover workspaces/.
    prune_rep = daily_mod.prune_stale_boards(storage)
    assert prune_rep["removed_items"] == 1  # promoted item pruned

    # Add enough blocks to cross min_blocks for tidy target discovery.
    for i in range(6):
        _run_cli(
            ["capture", "record", "--repo", str(ws_root), "--kind", "risk", "--content", f"联调风险点 {i}：需要确认降级开关"],
            cwd=ws_root,
            env=env,
        )
    tidy_targets, _ = daily_mod.discover_changed_tidy_targets(storage, {}, min_blocks=4, force=True)
    assert any(t.get("mode") == "workspace" and t["repo_key"] == ws_key for t in tidy_targets)

    # 6. tidy prepare works on workspace target.
    prep = _run_cli(["tidy", "prepare", "--repo", str(sym_fe)], cwd=sym_fe, env=env)
    assert prep.returncode == 0, prep.stderr
    prep_data = json.loads(prep.stdout)
    assert prep_data["entry_count"] >= 6
    assert prep_data["board_summary"] is not None

    # 7. graduate dry-run + apply with repo_targets harvests into each subrepo's repo/, archives workspace, and cleans links!
    dry = _run_cli(["graduate", "dry-run", "--repo", str(ws_root)], cwd=ws_root, env=env)
    assert dry.returncode == 0, dry.stderr
    dry_data = json.loads(dry.stdout)
    assert dry_data["mode"] == "workspace"
    assert "board.md" in dry_data["cross_check_sources"]
    assert set(dry_data["repos_shared"].keys()) == {"baike_community", "ip_wiki"}

    harvest_file = tmp_path / "harvest.json"
    harvest_file.write_text(
        json.dumps(
            {
                "repo_targets": {
                    "baike_community": {
                        "repo_decisions": [
                            {"section": "跨分支通用决策", "body": "- 编辑器弹窗状态机统一由 store 管理", "mode": "append"}
                        ]
                    },
                    "ip_wiki": {
                        "repo_glossary": [
                            {"section": "共享注意点", "body": "- worldbook_id 跨端序列化必须转 string", "mode": "append"}
                        ]
                    },
                },
                "notes": "worldbook-mix 需求已上线归档",
                "archive": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    apply_res = _run_cli(
        ["graduate", "apply", "--repo", str(ws_root), "--harvest-file", str(harvest_file)],
        cwd=ws_root,
        env=env,
    )
    assert apply_res.returncode == 0, apply_res.stderr
    apply_data = json.loads(apply_res.stdout)
    assert apply_data["mode"] == "workspace"
    assert apply_data["harvested_total"] == 2
    assert apply_data["unlinked_count"] >= 2
    archived_path = Path(apply_data["archived_to"])
    assert archived_path.is_dir()
    assert not ws_dir.exists()
    assert (archived_path / "archive_summary.md").is_file()

    # Check harvested entries landed in each subrepo's repo/ shared layer!
    _, _, fe_rpaths = common_mod.ensure_repo_shared_layer(fx["wt_fe"], context_dir=str(storage))
    assert "编辑器弹窗状态机统一由 store 管理" in fe_rpaths["repo_decisions"].read_text(encoding="utf-8")
    assert "worldbook_id 跨端序列化必须转 string" in be_rpaths["repo_glossary"].read_text(encoding="utf-8")

    # After archive, workspace-links.json is cleaned and subrepos fall back to standalone single-repo mode!
    links_after = common_mod.read_workspace_links(context_dir=str(storage))["links"]
    assert str(wt_be.resolve()) not in links_after
    assert common_mod.resolve_workspace_target(wt_be, context_dir=str(storage)) is None
    assert common_mod.resolve_workspace_target(sym_fe, context_dir=str(storage)) is None

    # Archived workspaces are skipped by daily tidy discovery.
    tidy_after, _ = daily_mod.discover_changed_tidy_targets(storage, {}, min_blocks=1, force=True)
    assert not any(t["repo_key"] == ws_key for t in tidy_after)

    # 8. Test workspace unlink directly on a fresh workspace.
    ws_unlink = tmp_path / "unlink-ws"
    ws_unlink.mkdir()
    u_repo = _init_git_repo(ws_unlink / "solo", branch="main")
    assert _run_cli(["workspace", "init", "--workspace", str(ws_unlink)], cwd=ws_unlink, env=env).returncode == 0
    assert common_mod.resolve_workspace_target(u_repo, context_dir=str(storage)) is not None

    ul_res = _run_cli(["workspace", "unlink", "--workspace", str(ws_unlink)], cwd=ws_unlink, env=env)
    assert ul_res.returncode == 0, ul_res.stderr
    assert json.loads(ul_res.stdout)["unlinked_count"] >= 1
    assert common_mod.resolve_workspace_target(u_repo, context_dir=str(storage)) is None
    assert common_mod.resolve_workspace_target(ws_unlink, context_dir=str(storage)) is None
