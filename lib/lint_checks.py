#!/usr/bin/env python3
"""CLI entrypoint and compatibility facade for lib/lint static checks."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from lint import (  # noqa: E402
    MAX_REPORTED_ERRORS,
    BashLineScanner,
    ScannedLine,
    check_shell_invariants,
    check_style_rules,
    check_workflow_yaml,
    has_odd_trailing_backslashes,
    iter_run_blocks,
)

__all__ = [
    "BashLineScanner",
    "MAX_REPORTED_ERRORS",
    "ScannedLine",
    "check_shell_invariants",
    "check_style_rules",
    "check_workflow_yaml",
    "has_odd_trailing_backslashes",
    "iter_run_blocks",
    "main",
]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Static lint, style, shell invariant, and workflow YAML checks."
        )
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "invariants",
        help=(
            "Check required_commands, EXIT trap, mktemp, errexit "
            "suppression, and process-substitution wait invariants."
        ),
    )
    subparsers.add_parser(
        "style",
        help="Check tabs, 80-column limits, and 4-space shell indentation.",
    )
    subparsers.add_parser(
        "workflow-yaml",
        help="Validate workflow/action YAML files and inline bash run blocks.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch CLI subcommands."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "style":
        return check_style_rules()
    if args.command == "invariants":
        return check_shell_invariants()
    if args.command == "workflow-yaml":
        return check_workflow_yaml()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
