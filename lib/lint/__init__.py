"""Modular static lint, style, shell invariant, and workflow YAML checks."""

from __future__ import annotations

from .invariants import check_shell_invariants
from .scanner import (
    MAX_REPORTED_ERRORS,
    BashLineScanner,
    ScannedLine,
    has_odd_trailing_backslashes,
)
from .style import check_style_rules
from .workflow_yaml import check_workflow_yaml, iter_run_blocks

__all__ = [
    "BashLineScanner",
    "MAX_REPORTED_ERRORS",
    "ScannedLine",
    "check_shell_invariants",
    "check_style_rules",
    "check_workflow_yaml",
    "has_odd_trailing_backslashes",
    "iter_run_blocks",
]
