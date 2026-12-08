import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_JS = REPO_ROOT / "bin" / "dev-memory.js"
sys.path.insert(0, str(REPO_ROOT / "lib"))

import dev_memory_board as board_mod
import dev_memory_daily as daily_mod
import dev_memory_session_scan as scanner_mod


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "feature/board-demo"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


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


def test_board_cli_lifecycle_and_heartbeat(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    storage = tmp_path / "storage"
    env = {**os.environ, "DEV_MEMORY_ROOT": str(storage)}

    # Uninitialized read-only show does not create files.
    res = _run_cli(["board", "show", "--repo", str(repo), "--json"], cwd=repo, env=env)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["initialized"] is False

    # Claim + quiet heartbeat dedup.
    c1 = _run_cli(
        [
            "board", "claim", "--repo", str(repo),
            "--actor", "paseo", "--session-id", "sess-a",
            "--scope", "bridge", "--summary", "修复游标推进", "--files", "a.py,b.py",
        ],
        cwd=repo,
        env=env,
    )
    assert c1.returncode == 0, c1.stderr
    c1_data = json.loads(c1.stdout)
    assert c1_data["revision"] == 1
    assert c1_data["changed"] is True

    # Identical heartbeat should not bump revision.
    hb = _run_cli(
        [
            "board", "claim", "--repo", str(repo),
            "--actor", "paseo", "--session-id", "sess-a",
            "--files", "a.py,b.py", "--heartbeat",
        ],
        cwd=repo,
        env=env,
    )
    assert hb.returncode == 0, hb.stderr
    hb_data = json.loads(hb.stdout)
    assert hb_data["revision"] == 1
    assert hb_data["changed"] is False

    # Post entries of different kinds + exact dedup.
    p1 = _run_cli(
        [
            "board", "post", "--repo", str(repo),
            "--kind", "decision-draft", "--actor", "botmux",
            "--text", "超时阈值统一改为 15 秒",
        ],
        cwd=repo,
        env=env,
    )
    assert p1.returncode == 0, p1.stderr
    p1_data = json.loads(p1.stdout)
    assert p1_data["revision"] == 2
    assert p1_data["deduped"] is False
    item_id = p1_data["item"]["id"]

    p1_dup = _run_cli(
        [
            "board", "post", "--repo", str(repo),
            "--kind", "decision-draft", "--actor", "botmux",
            "--text", "超时阈值统一改为 15 秒",
        ],
        cwd=repo,
        env=env,
    )
    assert json.loads(p1_dup.stdout)["deduped"] is True
    assert json.loads(p1_dup.stdout)["revision"] == 2

    # Delta since rev 1 contains only the post.
    delta_res = _run_cli(["board", "show", "--repo", str(repo), "--since-rev", "1", "--json"], cwd=repo, env=env)
    delta_data = json.loads(delta_res.stdout)
    assert delta_data["has_updates"] is True
    assert "超时阈值统一改为 15 秒" in delta_data["delta"]

    # Resolve + prune.
    r1 = _run_cli(
        ["board", "resolve", "--repo", str(repo), "--id", item_id, "--note", "已落地"],
        cwd=repo,
        env=env,
    )
    assert r1.returncode == 0, r1.stderr
    assert json.loads(r1.stdout)["entry"]["status"] == "resolved"

    pruned = _run_cli(["board", "prune", "--repo", str(repo)], cwd=repo, env=env)
    assert pruned.returncode == 0, pruned.stderr
    assert json.loads(pruned.stdout)["removed_items"] == 1


def test_session_start_and_prompt_sync_incremental_injection(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    storage = tmp_path / "storage"
    dev_home = tmp_path / "dev-home"
    env = {**os.environ, "DEV_MEMORY_ROOT": str(storage), "DEV_MEMORY_HOME": str(dev_home)}

    assert _run_cli(["init", "--repo", str(repo)], cwd=repo, env=env).returncode == 0
    assert _run_cli(
        ["board", "post", "--repo", str(repo), "--kind", "blocker", "--actor", "botmux", "--text", "等待字段确认"],
        cwd=repo,
        env=env,
    ).returncode == 0

    # SessionStart injects <live_board> and records initial board_rev=1.
    hook_in = json.dumps({"session_id": "conv-1", "cwd": str(repo)})
    start_res = _run_cli(["hook", "session-start", "--repo", str(repo)], cwd=repo, env=env, stdin_text=hook_in)
    assert start_res.returncode == 0, start_res.stderr
    start_payload = json.loads(start_res.stdout)
    ctx = start_payload["hookSpecificOutput"]["additionalContext"]
    assert "<live_board>" in ctx
    assert "等待字段确认" in ctx

    # Immediately running prompt-sync with no new board changes returns empty {}.
    sync0 = _run_cli(["hook", "prompt-sync", "--repo", str(repo)], cwd=repo, env=env, stdin_text=hook_in)
    assert sync0.returncode == 0, sync0.stderr
    assert json.loads(sync0.stdout) == {}

    # Another session posts a live update.
    assert _run_cli(
        ["board", "post", "--repo", str(repo), "--kind", "comms", "--actor", "lark-bot", "--text", "已在群里同步 20:00 联调"],
        cwd=repo,
        env=env,
    ).returncode == 0

    # Next prompt-sync injects only the delta, then goes quiet again.
    sync1 = _run_cli(["hook", "prompt-sync", "--repo", str(repo)], cwd=repo, env=env, stdin_text=hook_in)
    assert sync1.returncode == 0, sync1.stderr
    p1 = json.loads(sync1.stdout)
    delta_text = p1["hookSpecificOutput"]["additionalContext"]
    assert "已在群里同步 20:00 联调" in delta_text
    assert "等待字段确认" not in delta_text

    sync2 = _run_cli(["hook", "prompt-sync", "--repo", str(repo)], cwd=repo, env=env, stdin_text=hook_in)
    assert json.loads(sync2.stdout) == {}

    # Antigravity output format check.
    ag_in = json.dumps({"conversationId": "ag-conv-1", "cwd": str(repo)})
    ag_sync = _run_cli(
        ["hook", "prompt-sync", "--repo", str(repo), "--client", "antigravity"],
        cwd=repo,
        env=env,
        stdin_text=ag_in,
    )
    assert ag_sync.returncode == 0, ag_sync.stderr
    ag_payload = json.loads(ag_sync.stdout)
    assert "injectSteps" in ag_payload
    assert "已在群里同步 20:00 联调" in ag_payload["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_stop_hook_updates_dirty_file_claim_and_tidy_graduate_include_board(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    storage = tmp_path / "storage"
    dev_home = tmp_path / "dev-home"
    env = {**os.environ, "DEV_MEMORY_ROOT": str(storage), "DEV_MEMORY_HOME": str(dev_home)}

    assert _run_cli(["init", "--repo", str(repo)], cwd=repo, env=env).returncode == 0
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")

    stop_in = json.dumps({"session_id": "sess-stop-1", "cwd": str(repo)})
    stop_res = _run_cli(["hook", "stop", "--repo", str(repo), "--client", "codex"], cwd=repo, env=env, stdin_text=stop_in)
    assert stop_res.returncode == 0, stop_res.stderr

    shown = json.loads(_run_cli(["board", "show", "--repo", str(repo), "--json"], cwd=repo, env=env).stdout)
    assert shown["state"]["revision"] >= 1
    assert any("app.py" in (c.get("files") or []) for c in shown["state"]["claims"])

    assert _run_cli(
        ["board", "post", "--repo", str(repo), "--kind", "note", "--actor", "paseo", "--text", "确认 app.py 为新入口"],
        cwd=repo,
        env=env,
    ).returncode == 0

    # tidy prepare surfaces board_summary and appends live board to annotated_md.
    prep = _run_cli(["tidy", "prepare", "--repo", str(repo)], cwd=repo, env=env)
    assert prep.returncode == 0, prep.stderr
    prep_data = json.loads(prep.stdout)
    assert prep_data["board_summary"]["active_items"] == 1
    annotated_text = Path(prep_data["annotated_md"]).read_text(encoding="utf-8")
    assert "确认 app.py 为新入口" in annotated_text

    # graduate dry-run exposes board.md in cross_check_sources.
    grad = _run_cli(["graduate", "dry-run", "--repo", str(repo)], cwd=repo, env=env)
    assert grad.returncode == 0, grad.stderr
    grad_data = json.loads(grad.stdout)
    assert "board.md" in grad_data["cross_check_sources"]

    # daily prune_stale_boards clears resolved entries.
    item_id = shown_after = json.loads(_run_cli(["board", "show", "--repo", str(repo), "--json"], cwd=repo, env=env).stdout)["state"]["items"][0]["id"]
    assert _run_cli(["board", "resolve", "--repo", str(repo), "--id", item_id], cwd=repo, env=env).returncode == 0
    prune_report = daily_mod.prune_stale_boards(storage)
    assert prune_report["removed_items"] == 1


def test_session_scan_claude_parser_board_digest_and_linux_schedulers(tmp_path, monkeypatch):
    repo = _init_git_repo(tmp_path / "repo")
    storage = tmp_path / "storage"
    dev_home = tmp_path / "dev-home"
    claude_home = tmp_path / "claude"
    env = {**os.environ, "DEV_MEMORY_ROOT": str(storage), "DEV_MEMORY_HOME": str(dev_home)}

    assert _run_cli(["init", "--repo", str(repo)], cwd=repo, env=env).returncode == 0
    assert _run_cli(
        ["board", "post", "--repo", str(repo), "--kind", "decision-draft", "--actor", "paseo", "--text", "采用双进程只读共享 SQLite 避免写锁竞争"],
        cwd=repo,
        env=env,
    ).returncode == 0

    # 1) Claude transcript parser test.
    claude_proj = claude_home / "projects" / "-tmp-repo"
    claude_proj.mkdir(parents=True)
    transcript = claude_proj / "claude-sess-1.jsonl"
    transcript.write_text(
        "\n".join([
            json.dumps({
                "type": "user",
                "sessionId": "claude-sess-1",
                "cwd": str(repo),
                "timestamp": "2026-12-03T10:00:00Z",
                "message": {"role": "user", "content": "把超时时间改成 15s"},
            }),
            json.dumps({
                "type": "assistant",
                "sessionId": "claude-sess-1",
                "cwd": str(repo),
                "timestamp": "2026-12-03T10:00:05Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Edit", "input": {}},
                        {"type": "text", "text": "已将超时阈值统一改为 15s。"},
                    ],
                    "usage": {"input_tokens": 120, "cache_read_input_tokens": 30, "output_tokens": 45},
                },
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    parsed = scanner_mod.parse_claude_session(transcript)
    assert parsed["meta"]["cwd"] == str(repo)
    assert len(parsed["messages"]) == 2
    assert parsed["messages"][1]["text"] == "已将超时阈值统一改为 15s。"
    assert parsed["session_usage"]["total_tokens"] == 165

    # 2) Board digest promotes items into decisions.md and marks items promoted.
    monkeypatch.setenv("DEV_MEMORY_ROOT", str(storage))
    monkeypatch.setattr(scanner_mod, "SCAN_ROOT", dev_home / "jobs" / "session-scan")
    monkeypatch.setattr(scanner_mod, "choose_executor", lambda cfg: ("claude", {"command": "claude"}))
    monkeypatch.setattr(
        scanner_mod,
        "run_executor_with_retries",
        lambda *args, **kwargs: (
            {
                "title": "白板消化",
                "entries": [{"kind": "decision", "content": "采用双进程只读共享 SQLite 避免写锁竞争"}],
            },
            [],
        ),
    )
    cfg = scanner_mod.default_scan_config()
    digest_report = scanner_mod.digest_pending_boards(cfg, storage_root=storage, force=True)
    assert digest_report["done_count"] == 1
    shown = json.loads(_run_cli(["board", "show", "--repo", str(repo), "--json"], cwd=repo, env=env).stdout)
    assert shown["state"]["last_digested_rev"] >= 1
    assert shown["state"]["items"][0]["status"] == "promoted"

    # 3) Linux cron block generation and strip idempotency.
    block = scanner_mod._cron_block("/usr/local/bin/dev-memory-cli", 5, Path("/tmp/cron.log"))
    assert scanner_mod.CRON_BEGIN_MARKER in block
    assert "*/5 * * * *" in block
    combined = "0 1 * * * echo keep\n" + block
    assert scanner_mod._strip_cron_block(combined).strip() == "0 1 * * * echo keep"
