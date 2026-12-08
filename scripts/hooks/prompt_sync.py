#!/usr/bin/env python3
"""UserPromptSubmit hook: incrementally inject whiteboard updates during an active session.

Reads only the lightweight `board-state.json` revision counter. When nothing
changed since this session's last seen revision, exits immediately with `{}`
(zero token overhead).
"""

import json

from _common import (
    build_board_delta_for_assets,
    build_workspace_board_delta,
    is_antigravity_hook,
    is_workspace_mode,
    log,
    read_hook_input,
    resolve_active_workspace,
    resolve_assets,
    set_repo_root_from_hook_input,
    workspace_to_assets,
)


def _format_output(delta, antigravity=False):
    if not delta:
        return {}
    if antigravity:
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": delta,
                    }
                }
            ]
        }
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": delta,
        }
    }


def main():
    antigravity = False
    try:
        hook_input = read_hook_input()
        antigravity = is_antigravity_hook(hook_input)
        set_repo_root_from_hook_input(hook_input)
        ws = resolve_active_workspace()
        if ws is not None:
            delta = build_board_delta_for_assets(workspace_to_assets(ws), hook_input)
        elif is_workspace_mode():
            delta = build_workspace_board_delta(hook_input)
        else:
            assets = resolve_assets()
            delta = build_board_delta_for_assets(assets, hook_input)
        print(json.dumps(_format_output(delta, antigravity=antigravity), ensure_ascii=False))
        return 0
    except Exception as exc:
        log(f"[dev-memory][UserPromptSubmit] skipped: {exc}")
        print(json.dumps({}, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
