#!/usr/bin/env python3
"""Cross-agent hook: block/skip deploy commands via deploy-gate.

Supports:
  - Claude Code PreToolUse (Bash) — tool_input.command
  - Cursor beforeShellExecution — top-level command
  - Cursor preToolUse (Shell) — tool_input.command / command
  - Hermes pre_tool_call (terminal) — tool args command/cmd

Deny / ALREADY_COVERED → harness-specific deny response with reason.
Non-deploy / allow → allow.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from deploy_gate import check_command, gate_enabled, is_deploy_command  # noqa: E402


def _read_stdin() -> dict:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _extract_command(payload: dict) -> tuple[str, str]:
    """Return (system, command)."""
    event = str(payload.get("hook_event_name") or payload.get("event") or "")
    tool = str(payload.get("tool_name") or payload.get("tool") or "")

    if event == "beforeShellExecution" or (
        "command" in payload and not payload.get("tool_input")
    ):
        cmd = payload.get("command") or ""
        if isinstance(cmd, str) and cmd.strip():
            return "cursor-shell", cmd

    tool_input = payload.get("tool_input") or payload.get("arguments") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    for key in ("command", "cmd", "script"):
        val = tool_input.get(key) or payload.get(key)
        if isinstance(val, str) and val.strip():
            if event == "PreToolUse" or tool in ("Bash", "bash"):
                return "claude-code", val
            if tool.lower() in ("shell", "terminal", "bash"):
                return "cursor-tool", val
            return "generic", val

    if tool in ("terminal", "run_terminal_cmd", "Shell", "Bash"):
        for key in ("command", "cmd"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return "hermes", val

    return "unknown", ""


def _respond_claude(deny: bool, reason: str) -> dict:
    if not deny:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _respond_cursor_shell(deny: bool, reason: str) -> dict:
    if not deny:
        return {"permission": "allow"}
    return {
        "permission": "deny",
        "user_message": "Deploy gate blocked this command.",
        "agent_message": reason,
    }


def _respond_hermes(deny: bool, reason: str) -> dict:
    if not deny:
        return {}
    return {"action": "block", "message": reason}


def main() -> int:
    if not gate_enabled():
        print("{}")
        return 0

    payload = _read_stdin()
    system, command = _extract_command(payload)
    if not command or not is_deploy_command(command):
        if system == "cursor-shell":
            print(json.dumps({"permission": "allow"}))
        else:
            print("{}")
        return 0

    cwd = Path.cwd()
    cwd_raw = payload.get("cwd") or payload.get("working_directory")
    if isinstance(cwd_raw, str) and cwd_raw.strip():
        cwd = Path(cwd_raw)

    result = check_command(command, cwd=cwd)
    deny = result.decision in ("deny", "skip")

    if system == "claude-code":
        out = _respond_claude(deny, result.reason)
    elif system == "cursor-shell":
        out = _respond_cursor_shell(deny, result.reason)
    elif system == "hermes":
        out = _respond_hermes(deny, result.reason)
    else:
        out = (
            _respond_claude(deny, result.reason)
            if deny
            else _respond_cursor_shell(False, "")
        )

    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 — fail open
        print(f"deploy-gate-hook error: {exc}", file=sys.stderr)
        print(json.dumps({"permission": "allow"}))
        raise SystemExit(0)
