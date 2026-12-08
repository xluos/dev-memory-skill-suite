import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_JS = REPO_ROOT / "bin" / "dev-memory.js"
if str(REPO_ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "lib"))

import dev_memory_daily as daily
import dev_memory_session_scan as scan


def _line(obj):
    return json.dumps(obj, ensure_ascii=False) + "\n"


def test_codex_parser_retains_failed_tool_errors_and_excludes_success(tmp_path):
    transcript = tmp_path / "rollout.jsonl"
    rows = [
        _line({"type": "session_meta", "payload": {"id": "s-1", "cwd": str(tmp_path)}}),
        _line({
            "type": "response_item",
            "timestamp": "2026-12-08T01:00:00Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "帮我跑单测"}],
            },
        }),
        _line({
            "type": "response_item",
            "timestamp": "2026-12-08T01:00:01Z",
            "payload": {
                "type": "function_call",
                "call_id": "call-ok",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "echo hello"}),
            },
        }),
        _line({
            "type": "response_item",
            "timestamp": "2026-12-08T01:00:02Z",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-ok",
                "output": "Process exited with code 0\nOutput:\nhello\n",
            },
        }),
        _line({
            "type": "response_item",
            "timestamp": "2026-12-08T01:00:03Z",
            "payload": {
                "type": "function_call",
                "call_id": "call-fail",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "pytest -q"}),
            },
        }),
        _line({
            "type": "response_item",
            "timestamp": "2026-12-08T01:00:04Z",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-fail",
                "output": "Process exited with code 127\nOutput:\nbash: pytest: command not found\n",
            },
        }),
        # Consecutive duplicate should be deduplicated
        _line({
            "type": "response_item",
            "timestamp": "2026-12-08T01:00:05Z",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-fail",
                "output": "Process exited with code 127\nOutput:\nbash: pytest: command not found\n",
            },
        }),
        _line({
            "type": "response_item",
            "timestamp": "2026-12-08T01:00:06Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "phase": "final",
                "content": [{"type": "output_text", "text": "已改用 venv 里的 pytest 跑通"}],
            },
        }),
    ]
    transcript.write_text("".join(rows), encoding="utf-8")

    parsed = scan.parse_codex_session(transcript)
    roles = [m["role"] for m in parsed["messages"]]
    assert roles == ["user", "tool_error", "assistant"]
    err_msg = parsed["messages"][1]["text"]
    assert "[tool_error]" in err_msg
    assert "exec_command: pytest -q" in err_msg
    assert "command not found" in err_msg


def test_claude_parser_retains_failed_tool_results_only(tmp_path):
    transcript = tmp_path / "claude-session.jsonl"
    rows = [
        _line({
            "type": "user",
            "sessionId": "c-1",
            "cwd": str(tmp_path),
            "timestamp": "2026-12-08T01:00:00Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "检查配置"}]},
        }),
        _line({
            "type": "assistant",
            "timestamp": "2026-12-08T01:00:01Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "ls /ok"}},
                    {"type": "tool_use", "id": "tu-2", "name": "Bash", "input": {"command": "npm run build"}},
                ],
            },
        }),
        _line({
            "type": "user",
            "timestamp": "2026-12-08T01:00:02Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu-1", "is_error": False, "content": "ok"},
                    {"type": "tool_result", "tool_use_id": "tu-2", "is_error": True, "content": "Error: missing env TOKEN"},
                ],
            },
        }),
    ]
    transcript.write_text("".join(rows), encoding="utf-8")

    parsed = scan.parse_claude_session(transcript)
    roles = [m["role"] for m in parsed["messages"]]
    assert roles == ["user", "tool_error"]
    assert "Bash: npm run build" in parsed["messages"][1]["text"]
    assert "missing env TOKEN" in parsed["messages"][1]["text"]


def test_antigravity_parser_retains_failed_generic_tool_outputs(tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    rows = [
        _line({
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-12-08T01:00:00Z",
            "content": "<USER_REQUEST>运行测试</USER_REQUEST>",
        }),
        _line({
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-08T01:00:01Z",
            "tool_calls": [
                {"name": "run_command", "arguments": {"CommandLine": "echo ok"}},
                {"name": "run_command", "arguments": {"CommandLine": "pytest -q"}},
            ],
        }),
        _line({
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-08T01:00:02Z",
            "content": "Command exited with code 0.\n\nCommand output:\nok\n",
        }),
        _line({
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-08T01:00:03Z",
            "content": "Created At: 2026-12-08T15:44:39+08:00\nCommand exited with code 127.\n\nCommand output:\nbash: pytest: command not found\n",
        }),
        _line({
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-08T01:00:04Z",
            "content": "改用 venv pytest 完成验证",
        }),
    ]
    transcript.write_text("".join(rows), encoding="utf-8")

    parsed = scan.parse_antigravity_session(transcript)
    roles = [m["role"] for m in parsed["messages"]]
    assert roles == ["user", "tool_error", "assistant"]
    assert "run_command: pytest -q" in parsed["messages"][1]["text"]
    assert "pytest: command not found" in parsed["messages"][1]["text"]


def test_has_conversational_messages_ignores_orphan_tool_errors():
    assert scan._has_conversational_messages([{"role": "tool_error", "text": "err"}]) is False
    assert scan._has_conversational_messages([{"role": "tool_error", "text": "err"}, {"role": "user", "text": "hi"}]) is True


def test_agentic_summary_prompt_supports_focus_note_and_negative_gates(tmp_path):
    branch_dir = tmp_path / "branch"
    repo_dir = tmp_path / "repo"
    branch_dir.mkdir()
    (repo_dir / "repo").mkdir(parents=True)
    target = {
        "mode": "repo",
        "branch_dir": str(branch_dir),
        "repo_dir": str(repo_dir),
    }
    transcript = tmp_path / "semantic.md"
    transcript.write_text("# test\n", encoding="utf-8")

    prompt = scan._agentic_summary_prompt(
        target,
        transcript,
        3,
        120,
        focus="badcase",
        focus_note="重点关注权限校验遗漏",
    )
    assert "Badcase 专项模式" in prompt
    assert "补充提炼要求：重点关注权限校验遗漏" in prompt
    assert "只发生一次且无法复现" in prompt
    assert "[valid-until: YYYY-MM-DD]" in prompt
    assert '"focus": "badcase"' in prompt


def test_session_scan_cli_parser_accepts_focus_flags():
    parser = scan.build_parser()
    run_args = parser.parse_args(["run", "--focus", "pitfall", "--focus-note", "关注环境坑点"])
    assert run_args.focus == "pitfall"
    assert run_args.focus_note == "关注环境坑点"

    replay_args = parser.parse_args([
        "replay", "--run-id", "r1", "--session-id", "s1", "--focus", "goodcase", "--focus-note", "提炼 SOP",
    ])
    assert replay_args.focus == "goodcase"
    assert replay_args.focus_note == "提炼 SOP"


def test_maintain_distill_cli_supports_focus_and_rejects_unknown():
    ok = subprocess.run(
        ["node", str(CLI_JS), "maintain", "distill", "--print-prompt", "--focus", "habit", "--focus-note", "只看评审口径"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0
    assert "提炼焦点：habit" in ok.stdout
    assert "补充提炼要求：只看评审口径" in ok.stdout
    assert "不适合沉淀的情况" in ok.stdout

    bad = subprocess.run(
        ["node", str(CLI_JS), "maintain", "distill", "--print-prompt", "--focus", "unknown-focus"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert "unsupported distill focus" in bad.stderr


def test_daily_auto_tidy_parses_valid_until_and_marks_expiry():
    assert daily._parse_valid_until("临时绕法 [valid-until: 2026-11-01]") == "2026-11-01"
    assert daily._parse_valid_until("说明 [until: 2027-02-01]") == "2027-02-01"
    assert daily._parse_valid_until("无效日期 [valid-until: 2026-99-99]") is None

    prompt = daily._auto_tidy_batch_prompt(
        target={},
        group_name="risks",
        batch_entries=[
            {"id": "e1", "kind": "risk", "text": "临时开关 [valid-until: 2026-11-01]"},
            {"id": "e2", "kind": "risk", "text": "长期兼容 [valid-until: 2027-01-15]"},
            {"id": "e3", "kind": "risk", "text": "普通风险"},
        ],
        today_str="2026-12-08",
        internal_marker="MARKER",
    )
    assert '"id": "e1"' in prompt
    assert '"valid_until": "2026-11-01", "expired": true' in prompt
    assert '"valid_until": "2027-01-15", "expired": false' in prompt
    assert "有效期规则" in prompt
