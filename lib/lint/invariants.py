"""Shell invariant checks (required_commands, EXIT traps, mktemp, errexit)."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .errexit import check_errexit_suppression
from .scanner import (
    FUNC_DEF_RE,
    MAX_REPORTED_ERRORS,
    ScannedLine,
    scan_bash_lines,
)

_REQ_DECL_RE = re.compile(r"^\s*required_commands=\(")
_REQ_CALL_RE = re.compile(
    r"\b(?:check_required_commands|init_stage_build)\b"
)
_SOURCE_COMMON_RE = re.compile(
    r"(?:^|\s)(?:source|\.)\s+.*lib/common\.sh"
)
_TOP_TRAP_EXIT_RE = re.compile(
    r"^trap\s+.*(?:^|[\s\"'])EXIT(?:[\s\"']|$)"
)
_MKTEMP_ASSIGN_RE = re.compile(
    r"^\s*(?:(?:local|declare|export)\s+)?([A-Za-z_][A-Za-z0-9_]*)="
    r"['\"]?\$\(\s*(?:sudo\s+)?mktemp\b"
)
_TEMP_REG_RE = re.compile(
    r"\bregister_(?:temp_path|secret_temp_file|secret_temp_dir)\s+"
    r"[\"']?\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?"
)
_EXEMPT_MARKER = "lint: allow-untracked-mktemp"


@dataclass
class _InvariantState:
    declares_req_line: int | None = None
    calls_req_check: bool = False
    sources_common: bool = False
    scope_id: int = 0
    next_scope_id: int = 1
    logical_line: str = ""
    trap_exit_lines: list[int] = field(default_factory=list)
    mktemp_assigns: list[tuple[int, int, str]] = field(default_factory=list)
    temp_regs: list[tuple[int, int, str]] = field(default_factory=list)


def _record_mktemp_activity(
    state: _InvariantState,
    scanned: ScannedLine,
    prev_line: str,
) -> None:
    lineno = scanned.lineno
    mk_match = _MKTEMP_ASSIGN_RE.match(scanned.code)
    if mk_match:
        if (
            _EXEMPT_MARKER not in scanned.raw
            and _EXEMPT_MARKER not in prev_line
        ):
            state.mktemp_assigns.append(
                (state.scope_id, lineno, mk_match.group(1))
            )

    for reg_match in _TEMP_REG_RE.finditer(scanned.code):
        state.temp_regs.append((state.scope_id, lineno, reg_match.group(1)))


def _process_invariant_line(
    state: _InvariantState,
    scanned: ScannedLine,
    prev_line: str,
) -> None:
    line = scanned.raw
    lineno = scanned.lineno
    continues = scanned.continues_backslash
    state.logical_line += line[:-1] if continues else line

    if state.declares_req_line is None and _REQ_DECL_RE.search(line):
        state.declares_req_line = lineno
    if _REQ_CALL_RE.search(line):
        state.calls_req_check = True
    if _SOURCE_COMMON_RE.search(state.logical_line):
        state.sources_common = True
    if _TOP_TRAP_EXIT_RE.search(line):
        state.trap_exit_lines.append(lineno)
    if FUNC_DEF_RE.match(line):
        state.scope_id = state.next_scope_id
        state.next_scope_id += 1
    elif line.startswith("}"):
        state.scope_id = 0

    _record_mktemp_activity(state, scanned, prev_line)

    if (
        not continues
        or scanned.ended_in_single_quote
        or scanned.started_heredoc
    ):
        state.logical_line = ""


def check_file_invariants(
    scanned_lines: Sequence[ScannedLine], rel_path: str
) -> list[str]:
    """Check required_commands, EXIT trap, and mktemp invariants on one file."""
    state = _InvariantState()

    for scanned in scanned_lines:
        if (
            scanned.in_heredoc
            or scanned.is_blank_or_comment
            or scanned.started_in_single_quote
        ):
            state.logical_line = ""
            continue
        prev_line = (
            scanned_lines[scanned.lineno - 2].raw
            if scanned.lineno >= 2
            else ""
        )
        _process_invariant_line(state, scanned, prev_line)

    errors: list[str] = []
    if state.declares_req_line is not None and not state.calls_req_check:
        errors.append(
            f"{rel_path}:{state.declares_req_line}: declares "
            "required_commands=( without calling check_required_commands"
        )

    if state.sources_common and rel_path != "lib/common.sh":
        for lineno in state.trap_exit_lines:
            errors.append(
                f"{rel_path}:{lineno}: top-level EXIT trap overwrites"
                " lib/common.sh; use register_exit_hook"
            )

    if rel_path.startswith("lib/") or state.sources_common:
        for assign_scope, assign_line, var_name in state.mktemp_assigns:
            registered = any(
                reg_scope == assign_scope
                and reg_var == var_name
                and reg_line > assign_line
                and (assign_scope != 0 or reg_line <= assign_line + 10)
                for reg_scope, reg_line, reg_var in state.temp_regs
            )
            if not registered:
                errors.append(
                    f"{rel_path}:{assign_line}: mktemp assignment '{var_name}'"
                    " is not registered; call register_temp_path/"
                    "register_secret_temp_{file,dir} or add "
                    "'# lint: allow-untracked-mktemp'"
                )
    return errors


def check_shell_invariants(root: Path = Path(".")) -> int:
    """Enforce required_commands, EXIT trap, mktemp, and errexit invariants."""
    shell_files = sorted(
        p
        for p in root.rglob("*.sh")
        if ".git" not in p.relative_to(root).parts
        and "tests" not in p.relative_to(root).parts
        and p.is_file()
    )
    if not shell_files:
        print("ERROR: No .sh files found", file=sys.stderr)
        return 1

    errors: list[str] = []
    scanned_files: list[tuple[str, list[ScannedLine]]] = []
    for path in shell_files:
        rel_path = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        scanned_lines = scan_bash_lines(lines)
        errors.extend(check_file_invariants(scanned_lines, rel_path))
        scanned_files.append((rel_path, scanned_lines))
    errors.extend(check_errexit_suppression(scanned_files))

    if errors:
        for err in errors[:MAX_REPORTED_ERRORS]:
            print(f"ERROR: {err}", file=sys.stderr)
        if len(errors) > MAX_REPORTED_ERRORS:
            extra = len(errors) - MAX_REPORTED_ERRORS
            print(
                f"ERROR: ... and {extra} more invariant violations",
                file=sys.stderr,
            )
        return 1

    print(f"Shell invariant checks passed for {len(shell_files)} files.")
    return 0
