"""Coverage-aware deploy bulletin for multi-agent laptops."""

from .core import (
    BulletinRecord,
    GateResult,
    check_command,
    coverage_covers,
    finish_command,
    gate_enabled,
    is_deploy_command,
    parse_target,
    show,
    start_command,
)

__all__ = [
    "BulletinRecord",
    "GateResult",
    "check_command",
    "coverage_covers",
    "finish_command",
    "gate_enabled",
    "is_deploy_command",
    "parse_target",
    "show",
    "start_command",
]

__version__ = "0.1.0"
