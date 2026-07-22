"""Deploy bulletin gate — coverage-aware deploy coordination for multi-agent laptops.

Bulletin lives at ``~/.deploy-gate/bulletin/`` (override with
``DEPLOY_BULLETIN_DIR``). See ``bin/deploy-gate`` for the CLI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

Decision = Literal["allow", "deny", "skip"]

DEFAULT_BULLETIN_DIR = Path.home() / ".deploy-gate" / "bulletin"

# Commands that count as "deploy-like" and should be gated.
_HEAVY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"deploy-to-cloud-run\.sh"),
    re.compile(r"deploy-web-client"),
    re.compile(r"deploy-embed"),
    re.compile(r"2\.docker-build"),
    re.compile(r"\bdocker\b[^\n]*\bbuild\b"),
    re.compile(r"\bbuildx\b[^\n]*\bbuild\b"),
    re.compile(r"\bdepot\b[^\n]*\bbuild\b"),
    re.compile(r"\bgcloud\b[^\n]*\brun\b[^\n]*\bdeploy\b"),
    re.compile(r"\bwrangler\b[^\n]*\bdeploy\b"),
    re.compile(r"\bfly\b[^\n]*\bdeploy\b"),
    re.compile(r"\brailway\b[^\n]*\bup\b"),
    re.compile(r"\bkubectl\b[^\n]*\bapply\b"),
    re.compile(r"\bpnpm\b[^\n]*\bdeploy:(dev|staging|production|stage)\b"),
    re.compile(r"\bnpm\b[^\n]*\brun\b[^\n]*\bdeploy\b"),
)

_CLOUD_RUN_RE = re.compile(
    r"deploy-to-cloud-run\.sh\s+(\S+)\s+(\S+)",
)
_WEB_CLIENT_RE = re.compile(
    r"deploy-web-client(?:\.sh)?\s+(\S+)",
)
_EMBED_RE = re.compile(
    r"deploy-embed[^\s]*\s+(\S+)",
)
_WRANGLER_RE = re.compile(
    r"\bwrangler\b[^\n]*\bdeploy\b(?:[^\n]*--env(?:ironment)?[=\s]+(\S+))?",
)
_GCLOUD_RUN_RE = re.compile(
    r"\bgcloud\b[^\n]*\brun\b[^\n]*\bdeploy\b\s+(\S+)",
)


@dataclass
class BulletinRecord:
    target: str
    status: Literal["inflight", "success", "failed"]
    started_at: float
    pid: int
    agent: str = "unknown"
    cmd: str = ""
    cwd: str = ""
    git_sha: str = ""
    git_branch: str = ""
    dirty: bool = False
    files_touched: list[str] = field(default_factory=list)
    message: str = ""
    finished_at: float | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> BulletinRecord:
        return cls(
            target=str(data.get("target") or ""),
            status=data.get("status") or "inflight",  # type: ignore[arg-type]
            started_at=float(data.get("started_at") or 0),
            pid=int(data.get("pid") or 0),
            agent=str(data.get("agent") or "unknown"),
            cmd=str(data.get("cmd") or ""),
            cwd=str(data.get("cwd") or ""),
            git_sha=str(data.get("git_sha") or ""),
            git_branch=str(data.get("git_branch") or ""),
            dirty=bool(data.get("dirty")),
            files_touched=list(data.get("files_touched") or []),
            message=str(data.get("message") or ""),
            finished_at=(
                float(data["finished_at"])
                if data.get("finished_at") is not None
                else None
            ),
        )


@dataclass
class GateResult:
    decision: Decision
    reason: str
    target: str | None = None
    bulletin: BulletinRecord | None = None
    code: str = ""  # ALLOW | DENY | ALREADY_COVERED | NOT_DEPLOY

    def to_json(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "code": self.code,
            "reason": self.reason,
            "target": self.target,
            "bulletin": self.bulletin.to_json() if self.bulletin else None,
        }


def bulletin_dir() -> Path:
    override = os.environ.get("DEPLOY_BULLETIN_DIR", "").strip()
    return Path(override) if override else DEFAULT_BULLETIN_DIR


def gate_enabled() -> bool:
    """Default on for agents; set DEPLOY_GATE=0 to disable (CI)."""
    raw = os.environ.get("DEPLOY_GATE", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def is_deploy_command(command: str) -> bool:
    return any(p.search(command) for p in _HEAVY_PATTERNS)


def normalize_env(env: str) -> str:
    e = env.strip().lower().rstrip("/")
    if e in ("dev", "develop"):
        return "develop"
    if e in ("stage", "staging"):
        return "staging"
    if e in ("prod", "production"):
        return "production"
    return e


def parse_target(command: str) -> str | None:
    """Return a stable target key, or None if not a known deploy shape."""
    m = _CLOUD_RUN_RE.search(command)
    if m:
        service, env = m.group(1), normalize_env(m.group(2))
        return f"cloud-run:{service}:{env}"
    m = _WEB_CLIENT_RE.search(command)
    if m:
        return f"web-client:{normalize_env(m.group(1))}"
    m = _EMBED_RE.search(command)
    if m:
        return f"embed:{normalize_env(m.group(1))}"
    m = _WRANGLER_RE.search(command)
    if m:
        env = normalize_env(m.group(1) or "default")
        return f"wrangler:{env}"
    m = _GCLOUD_RUN_RE.search(command)
    if m:
        return f"gcloud-run:{m.group(1)}"
    # Generic heavy deploy without parseable target — still gate by cmd hash
    if is_deploy_command(command):
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", command.strip())[:80]
        return f"generic:{slug}"
    return None


def _run_git(args: list[str], cwd: Path | None) -> str:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def collect_git_state(cwd: Path | None = None) -> dict[str, Any]:
    root = cwd or Path.cwd()
    sha = _run_git(["rev-parse", "HEAD"], root)
    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], root)
    dirty = bool(_run_git(["status", "--porcelain"], root))
    # Prefer configured base refs, else common defaults.
    base = ""
    configured = [
        r.strip()
        for r in os.environ.get("DEPLOY_GATE_BASE_REFS", "").split(",")
        if r.strip()
    ]
    default_refs = (
        "origin/main",
        "origin/master",
        "origin/preview",
        "main",
        "master",
        "preview",
    )
    for ref in configured or default_refs:
        mb = _run_git(["merge-base", "HEAD", ref], root)
        if mb:
            base = mb
            break
    files: list[str] = []
    if base and sha:
        files = [
            line
            for line in _run_git(["diff", "--name-only", f"{base}..HEAD"], root).splitlines()
            if line.strip()
        ]
    if dirty:
        extra = _run_git(["diff", "--name-only", "HEAD"], root).splitlines()
        staged = _run_git(["diff", "--name-only", "--cached"], root).splitlines()
        files = sorted(set(files) | {f for f in extra + staged if f.strip()})
    return {
        "git_sha": sha,
        "git_branch": branch,
        "dirty": dirty,
        "files_touched": files[:500],
    }


def detect_agent() -> str:
    for key, name in (
        ("CURSOR_AGENT", "cursor"),
        ("CLAUDECODE", "claude"),
        ("CLAUDE_CODE", "claude"),
        ("HERMES_SESSION_ID", "hermes"),
        ("OMNIGENT_SESSION_ID", "omnigent"),
        ("_OMNIGENT_SESSION_ID", "omnigent"),
    ):
        if os.environ.get(key):
            return name
    # Heuristics from parent process names are fragile; leave unknown.
    return os.environ.get("DEPLOY_GATE_AGENT", "unknown").strip() or "unknown"


def _active_path(target: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._:-]+", "_", target)
    return bulletin_dir() / "active" / f"{safe}.json"


def _history_path() -> Path:
    return bulletin_dir() / "history.jsonl"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists but we can't signal it (e.g. pid 1 on macOS) — treat as alive.
        return True
    except OSError:
        return False
    return True


def read_active(target: str) -> BulletinRecord | None:
    path = _active_path(target)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rec = BulletinRecord.from_json(data)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if rec.status == "inflight" and not _pid_alive(rec.pid):
        # Stale — clear
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    return rec


def write_active(rec: BulletinRecord) -> None:
    path = _active_path(rec.target)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rec.to_json(), indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _bulletin_lock_path() -> Path:
    d = bulletin_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / ".gate.lock"


def with_bulletin_lock(fn):  # type: ignore[no-untyped-def]
    """Serialize check/start across agents (fcntl on bulletin dir)."""
    import fcntl

    def _wrapped(*args, **kwargs):  # type: ignore[no-untyped-def]
        lock_path = _bulletin_lock_path()
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fn(*args, **kwargs)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    return _wrapped


def clear_active(target: str) -> None:
    try:
        _active_path(target).unlink(missing_ok=True)
    except OSError:
        pass


def append_history(rec: BulletinRecord) -> None:
    path = _history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec.to_json()) + "\n")


def is_ancestor(ancestor: str, descendant: str, cwd: Path | None = None) -> bool:
    """True if ``ancestor`` is an ancestor of (or equal to) ``descendant``."""
    if not ancestor or not descendant:
        return False
    if ancestor == descendant:
        return True
    out = _run_git(["merge-base", "--is-ancestor", ancestor, descendant], cwd)
    # git merge-base --is-ancestor returns exit 0 via _run_git only on success;
    # our helper returns stdout. Re-run with returncode.
    try:
        completed = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, descendant],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def coverage_covers(
    bulletin: BulletinRecord,
    *,
    cwd: Path | None = None,
    needed_files: list[str] | None = None,
) -> bool:
    """
    Conservative coverage: bulletin sha is ancestor of HEAD, and needed files
    are a subset of bulletin.files_touched. Dirty trees never auto-skip.
    """
    state = collect_git_state(cwd)
    if state["dirty"] or bulletin.dirty:
        return False
    head = state["git_sha"]
    if not head or not bulletin.git_sha:
        return False
    if not is_ancestor(bulletin.git_sha, head, cwd):
        return False
    needed = needed_files if needed_files is not None else state["files_touched"]
    if not needed:
        # No file delta since bulletin base — HEAD is covered by ancestry alone.
        return True
    covered = set(bulletin.files_touched)
    if not covered:
        # Bulletin didn't record files — ancestry alone is not enough to skip
        # when we have a needed file set.
        return False
    return set(needed).issubset(covered)


def format_bulletin(rec: BulletinRecord) -> str:
    files = rec.files_touched
    file_preview = ", ".join(files[:12])
    if len(files) > 12:
        file_preview += f" … (+{len(files) - 12} more)"
    lines = [
        f"  target: {rec.target}",
        f"  status: {rec.status}",
        f"  holder: pid={rec.pid} agent={rec.agent}",
        f"  sha: {rec.git_sha[:12] if rec.git_sha else '(unknown)'} "
        f"branch={rec.git_branch or '?'} dirty={rec.dirty}",
        f"  cmd: {rec.cmd[:200]}",
        f"  files ({len(files)}): {file_preview or '(none recorded)'}",
    ]
    if rec.message:
        lines.append(f"  message: {rec.message}")
    return "\n".join(lines)


def check_command(
    command: str,
    *,
    cwd: Path | None = None,
    agent: str | None = None,
) -> GateResult:
    if not gate_enabled():
        return GateResult(
            decision="allow",
            code="ALLOW",
            reason="DEPLOY_GATE disabled",
            target=None,
        )
    if not is_deploy_command(command):
        return GateResult(
            decision="allow",
            code="NOT_DEPLOY",
            reason="Not a deploy command",
            target=None,
        )
    target = parse_target(command)
    if not target:
        return GateResult(
            decision="allow",
            code="ALLOW",
            reason="Deploy-like but no target parsed; allowing",
            target=None,
        )

    active = read_active(target)
    if active is None:
        return GateResult(
            decision="allow",
            code="ALLOW",
            reason=f"No in-flight deploy for {target}",
            target=target,
        )

    # Same process re-check (deploy script calling check after start) — allow.
    if active.pid == os.getpid():
        return GateResult(
            decision="allow",
            code="ALLOW",
            reason="Caller already holds the in-flight bulletin",
            target=target,
            bulletin=active,
        )

    agent_name = agent or detect_agent()
    if coverage_covers(active, cwd=cwd):
        reason = (
            f"DEPLOY_GATE ALREADY_COVERED: skip deploy\n"
            f"  bulletin sha={active.git_sha[:12]} covers your HEAD (ancestor).\n"
            f"  No second deploy needed for {target}.\n"
            f"{format_bulletin(active)}\n"
            f"  (checked by agent={agent_name})"
        )
        return GateResult(
            decision="skip",
            code="ALREADY_COVERED",
            reason=reason,
            target=target,
            bulletin=active,
        )

    reason = (
        f"DEPLOY_GATE DENY: in-flight {target}\n"
        f"{format_bulletin(active)}\n"
        f"  Your changes are NOT covered by this bulletin.\n"
        f"  Wait for it to finish, then re-check:\n"
        f"    ./scripts/deploy-gate show --target {target}\n"
        f"  If still needed, re-run your deploy after the lock clears."
    )
    return GateResult(
        decision="deny",
        code="DENY",
        reason=reason,
        target=target,
        bulletin=active,
    )


@with_bulletin_lock
def start_command(
    command: str,
    *,
    cwd: Path | None = None,
    agent: str | None = None,
    message: str = "",
    pid: int | None = None,
) -> BulletinRecord:
    """Atomically re-check then write the in-flight bulletin."""
    pre = check_command(command, cwd=cwd, agent=agent)
    if pre.decision == "deny":
        raise RuntimeError(pre.reason)
    if pre.decision == "skip":
        raise RuntimeError(pre.reason)
    target = parse_target(command)
    if not target:
        raise ValueError(f"Cannot parse deploy target from: {command!r}")
    state = collect_git_state(cwd)
    rec = BulletinRecord(
        target=target,
        status="inflight",
        started_at=time.time(),
        pid=pid if pid is not None else os.getpid(),
        agent=agent or detect_agent(),
        cmd=command.strip(),
        cwd=str(cwd or Path.cwd()),
        git_sha=state["git_sha"],
        git_branch=state["git_branch"],
        dirty=state["dirty"],
        files_touched=state["files_touched"],
        message=message,
    )
    write_active(rec)
    return rec


def finish_command(
    *,
    target: str | None = None,
    command: str | None = None,
    status: Literal["success", "failed"] = "success",
) -> BulletinRecord | None:
    if not target and command:
        target = parse_target(command)
    if not target:
        return None
    active = read_active(target)
    if active is None:
        return None
    active.status = status
    active.finished_at = time.time()
    append_history(active)
    clear_active(target)
    return active


def show(target: str | None = None, history_n: int = 10) -> str:
    lines: list[str] = []
    active_dir = bulletin_dir() / "active"
    if target:
        rec = read_active(target)
        if rec:
            lines.append("ACTIVE:")
            lines.append(format_bulletin(rec))
        else:
            lines.append(f"No active bulletin for {target}")
    elif active_dir.exists():
        lines.append("ACTIVE:")
        found = False
        for path in sorted(active_dir.glob("*.json")):
            try:
                rec = BulletinRecord.from_json(
                    json.loads(path.read_text(encoding="utf-8"))
                )
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                continue
            if rec.status == "inflight" and not _pid_alive(rec.pid):
                continue
            found = True
            lines.append(format_bulletin(rec))
            lines.append("")
        if not found:
            lines.append("  (none)")
    else:
        lines.append("ACTIVE: (none)")

    hist = _history_path()
    if hist.exists():
        rows = hist.read_text(encoding="utf-8").splitlines()
        recent = rows[-history_n:]
        lines.append("")
        lines.append(f"HISTORY (last {len(recent)}):")
        for row in recent:
            try:
                rec = BulletinRecord.from_json(json.loads(row))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if target and rec.target != target:
                continue
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rec.started_at))
            lines.append(
                f"  [{ts}] {rec.status} {rec.target} sha={rec.git_sha[:10]} "
                f"agent={rec.agent}"
            )
    return "\n".join(lines).rstrip() + "\n"
