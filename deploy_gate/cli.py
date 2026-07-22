#!/usr/bin/env python3
"""CLI for the deploy bulletin gate.

Usage:
  deploy-gate check -- <command...>
  deploy-gate start -- <command...>
  deploy-gate finish --status success|failed [--target KEY] [-- <command...>]
  deploy-gate show [--target KEY]

Exit codes for ``check`` / ``start``:
  0  allow (or success)
  2  deny (in-flight, not covered)
  3  already covered — skip deploy
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from deploy_gate.core import (
    check_command,
    finish_command,
    gate_enabled,
    show,
    start_command,
)


def _split_cmd(argv: list[str]) -> tuple[list[str], list[str]]:
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1 :]
    return argv, []


def _usage() -> None:
    print(__doc__.strip(), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        _usage()
        return 2
    cmd = argv[0]
    rest = argv[1:]

    if cmd == "check":
        flags, command_argv = _split_cmd(rest)
        if not command_argv:
            print("deploy-gate check: missing command after --", file=sys.stderr)
            return 2
        command = " ".join(command_argv)
        cwd = Path.cwd()
        for i, f in enumerate(flags):
            if f == "--cwd" and i + 1 < len(flags):
                cwd = Path(flags[i + 1])
        result = check_command(command, cwd=cwd)
        print(json.dumps(result.to_json(), indent=2))
        print(result.reason, file=sys.stderr)
        if result.decision == "allow":
            return 0
        if result.decision == "skip":
            return 3
        return 2

    if cmd == "start":
        if not gate_enabled():
            print(json.dumps({"ok": True, "skipped": True, "reason": "DEPLOY_GATE=0"}))
            return 0
        flags, command_argv = _split_cmd(rest)
        if not command_argv:
            print("deploy-gate start: missing command after --", file=sys.stderr)
            return 2
        command = " ".join(command_argv)
        cwd = Path.cwd()
        message = ""
        for i, f in enumerate(flags):
            if f == "--cwd" and i + 1 < len(flags):
                cwd = Path(flags[i + 1])
            if f == "--message" and i + 1 < len(flags):
                message = flags[i + 1]
        try:
            rec = start_command(command, cwd=cwd, message=message)
        except RuntimeError as exc:
            text = str(exc)
            code = "ALREADY_COVERED" if "ALREADY_COVERED" in text else "DENY"
            print(
                json.dumps(
                    {
                        "decision": "skip" if code == "ALREADY_COVERED" else "deny",
                        "code": code,
                        "reason": text,
                    },
                    indent=2,
                )
            )
            print(text, file=sys.stderr)
            return 3 if code == "ALREADY_COVERED" else 2
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(rec.to_json(), indent=2))
        return 0

    if cmd == "finish":
        status = "success"
        target = None
        flags, command_argv = _split_cmd(rest)
        i = 0
        while i < len(flags):
            f = flags[i]
            if f == "--status" and i + 1 < len(flags):
                status = flags[i + 1]
                i += 2
                continue
            if f == "--target" and i + 1 < len(flags):
                target = flags[i + 1]
                i += 2
                continue
            i += 1
        if status not in ("success", "failed"):
            print("deploy-gate finish: --status must be success|failed", file=sys.stderr)
            return 2
        command = " ".join(command_argv) if command_argv else None
        rec = finish_command(target=target, command=command, status=status)  # type: ignore[arg-type]
        if rec is None:
            print(json.dumps({"ok": True, "note": "no active bulletin"}))
            return 0
        print(json.dumps(rec.to_json(), indent=2))
        return 0

    if cmd == "show":
        target = None
        i = 0
        while i < len(rest):
            if rest[i] == "--target" and i + 1 < len(rest):
                target = rest[i + 1]
                i += 2
                continue
            i += 1
        sys.stdout.write(show(target=target))
        return 0

    print(f"Unknown subcommand: {cmd}", file=sys.stderr)
    _usage()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
