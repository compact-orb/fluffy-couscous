#!/usr/bin/env python3
"""Static lint, style, shell invariant, and workflow YAML checks."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

MAX_REPORTED_ERRORS = 50

_COMMENT_PRECEDING_CHARS = frozenset(" \t;|&()<>")
_HEREDOC_RE = re.compile(
    r"<<-?\s*(?:\\|['\"])?([A-Za-z_][A-Za-z0-9_]*)['\"]?"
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
_FUNC_START_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\(\)\s*\{")
_MKTEMP_ASSIGN_RE = re.compile(
    r"^\s*(?:(?:local|declare|export)\s+)?([A-Za-z_][A-Za-z0-9_]*)="
    r"['\"]?\$\(\s*(?:sudo\s+)?mktemp\b"
)
_TEMP_REG_RE = re.compile(
    r"\bregister_(?:temp_path|secret_temp_file|secret_temp_dir)\s+"
    r"[\"']?\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?"
)
_EXEMPT_MARKER = "lint: allow-untracked-mktemp"
_EXPR_RE = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)


def has_odd_trailing_backslashes(text: str) -> bool:
    """Return True if text ends with an odd number of backslashes."""
    return (len(text) - len(text.rstrip("\\"))) % 2 == 1


@dataclass(frozen=True)
class ScannedLine:
    """Result of scanning one line of a Bash script."""

    lineno: int
    raw: str
    in_heredoc: bool
    is_blank_or_comment: bool
    started_in_single_quote: bool
    ended_in_single_quote: bool
    started_heredoc: bool
    continues_backslash: bool
    continues_operator: bool


class BashLineScanner:
    """Character-level Bash line scanner tracking quotes, comments, heredocs."""

    def __init__(self) -> None:
        self.heredoc_end: str | None = None
        self.in_single_quote: bool = False
        self.in_double_quote: bool = False
        self.in_ansi_c_quote: bool = False
        self._cmdsub_stack: list[list[int]] = []

    def _scan_in_double_quote(self, line: str, i: int) -> int:
        ch = line[i]
        n = len(line)
        if ch == "\\" and i + 1 < n:
            return i + 2
        if ch == "$" and line[i : i + 2] == "$(" and line[i : i + 3] != "$((":
            self._cmdsub_stack.append([1, 1])
            self.in_double_quote = False
            return i + 2
        if ch == '"':
            self.in_double_quote = False
        return i + 1

    def _scan_unquoted_dollar(self, line: str, i: int) -> int:
        if i + 1 >= len(line):
            return i + 1
        nxt = line[i + 1]
        if nxt == "'":
            self.in_ansi_c_quote = True
            return i + 2
        if nxt == "(" and line[i : i + 3] != "$((":
            self._cmdsub_stack.append([0, 1])
            return i + 2
        return i + 1

    def _scan_unquoted_paren(self, ch: str) -> None:
        if not self._cmdsub_stack:
            return
        if ch == "(":
            self._cmdsub_stack[-1][1] += 1
            return
        self._cmdsub_stack[-1][1] -= 1
        if self._cmdsub_stack[-1][1] == 0:
            was_dq, _ = self._cmdsub_stack.pop()
            self.in_double_quote = bool(was_dq)

    def _scan_unquoted(self, line: str, i: int) -> tuple[int, str | None, bool]:
        ch = line[i]
        n = len(line)
        if ch == "\\":
            return (i + 2 if i + 1 < n else i + 1), None, False
        if ch == "#" and (i == 0 or line[i - 1] in _COMMENT_PRECEDING_CHARS):
            return n, None, True
        if ch == "$":
            return self._scan_unquoted_dollar(line, i), None, False
        if ch == "'":
            self.in_single_quote = True
            return i + 1, None, False
        if ch == '"':
            self.in_double_quote = True
            return i + 1, None, False
        if ch in "()":
            self._scan_unquoted_paren(ch)
            return i + 1, None, False
        if ch == "<" and line[i : i + 3] == "<<<":
            return i + 3, None, False
        if ch == "<" and line[i : i + 2] == "<<":
            match = _HEREDOC_RE.match(line, i)
            if match:
                return match.end(), match.group(1), False
        return i + 1, None, False

    def _scan_chars(self, line: str) -> tuple[int | None, str | None]:
        i = 0
        n = len(line)
        comment_start: int | None = None
        heredoc_delim: str | None = None
        while i < n:
            if self.in_single_quote:
                if line[i] == "'":
                    self.in_single_quote = False
                i += 1
            elif self.in_ansi_c_quote:
                if line[i] == "\\" and i + 1 < n:
                    i += 2
                else:
                    if line[i] == "'":
                        self.in_ansi_c_quote = False
                    i += 1
            elif self.in_double_quote:
                i = self._scan_in_double_quote(line, i)
            else:
                next_i, delim, hit_comment = self._scan_unquoted(line, i)
                if hit_comment:
                    comment_start = i
                    break
                if delim is not None and heredoc_delim is None:
                    heredoc_delim = delim
                i = next_i
        return comment_start, heredoc_delim

    def scan_line(self, lineno: int, line: str) -> ScannedLine:
        """Advance scanner state for one line and return its classification."""
        if self.heredoc_end is not None:
            if line.strip() == self.heredoc_end:
                self.heredoc_end = None
            return ScannedLine(
                lineno=lineno,
                raw=line,
                in_heredoc=True,
                is_blank_or_comment=False,
                started_in_single_quote=False,
                ended_in_single_quote=False,
                started_heredoc=False,
                continues_backslash=False,
                continues_operator=False,
            )

        started_sq = self.in_single_quote or self.in_ansi_c_quote
        in_any_quote = started_sq or self.in_double_quote
        stripped = line.strip()
        if not in_any_quote and (not stripped or stripped.startswith("#")):
            return ScannedLine(
                lineno=lineno,
                raw=line,
                in_heredoc=False,
                is_blank_or_comment=True,
                started_in_single_quote=False,
                ended_in_single_quote=False,
                started_heredoc=False,
                continues_backslash=False,
                continues_operator=False,
            )

        comment_start, heredoc_delim = self._scan_chars(line)
        if heredoc_delim is not None:
            self.heredoc_end = heredoc_delim

        ended_sq = self.in_single_quote or self.in_ansi_c_quote
        code = line[:comment_start] if comment_start is not None else line
        continues_bs = (
            comment_start is None and has_odd_trailing_backslashes(line)
        )
        code_stripped = code.strip()
        continues_op = continues_bs or code_stripped.endswith(
            ("&&", "||", "|")
        )
        return ScannedLine(
            lineno=lineno,
            raw=line,
            in_heredoc=False,
            is_blank_or_comment=False,
            started_in_single_quote=started_sq,
            ended_in_single_quote=ended_sq,
            started_heredoc=heredoc_delim is not None,
            continues_backslash=continues_bs,
            continues_operator=continues_op,
        )


def _check_file_style(path: Path, display_path: str) -> list[str]:
    errors: list[str] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    scanner = BashLineScanner()
    prev_continues = False

    for lineno, line in enumerate(lines, start=1):
        if "\t" in line:
            errors.append(f"{display_path}:{lineno}: tab character not allowed")
        if len(line) > 80:
            errors.append(
                f"{display_path}:{lineno}: exceeds 80 columns ({len(line)})"
            )
        if path.suffix != ".sh":
            continue

        scanned = scanner.scan_line(lineno, line)
        if scanned.in_heredoc or scanned.is_blank_or_comment:
            prev_continues = False
            continue

        if not scanned.started_in_single_quote and not prev_continues:
            lead = len(line) - len(line.lstrip(" "))
            if lead % 4 != 0:
                errors.append(
                    f"{display_path}:{lineno}: indentation {lead} is not a "
                    "multiple of 4 spaces"
                )
        prev_continues = scanned.continues_operator

    return errors


def check_style_rules(root: Path = Path(".")) -> int:
    """Enforce zero tabs, <=80 cols on .sh/.py, and 4-space indent on .sh."""
    code_files = sorted(
        p
        for p in root.rglob("*")
        if ".git" not in p.relative_to(root).parts
        and p.is_file()
        and p.suffix in {".sh", ".py"}
    )
    if not code_files:
        print("ERROR: No .sh or .py files found", file=sys.stderr)
        return 1

    errors: list[str] = []
    for path in code_files:
        display_path = path.relative_to(root).as_posix()
        errors.extend(_check_file_style(path, display_path))

    if errors:
        for err in errors[:MAX_REPORTED_ERRORS]:
            print(f"ERROR: {err}", file=sys.stderr)
        if len(errors) > MAX_REPORTED_ERRORS:
            extra = len(errors) - MAX_REPORTED_ERRORS
            print(
                f"ERROR: ... and {extra} more style violations",
                file=sys.stderr,
            )
        return 1

    print(f"Style checks passed for {len(code_files)} files.")
    return 0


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
    lineno: int,
    line: str,
    lines: list[str],
) -> None:
    mk_match = _MKTEMP_ASSIGN_RE.match(line)
    if mk_match:
        prev_line = lines[lineno - 2] if lineno >= 2 else ""
        if _EXEMPT_MARKER not in line and _EXEMPT_MARKER not in prev_line:
            state.mktemp_assigns.append(
                (state.scope_id, lineno, mk_match.group(1))
            )

    for reg_match in _TEMP_REG_RE.finditer(line):
        state.temp_regs.append((state.scope_id, lineno, reg_match.group(1)))


def _process_invariant_line(
    state: _InvariantState,
    scanned: ScannedLine,
    lines: list[str],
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
    if _FUNC_START_RE.match(line):
        state.scope_id = state.next_scope_id
        state.next_scope_id += 1
    elif line.startswith("}"):
        state.scope_id = 0

    _record_mktemp_activity(state, lineno, line, lines)

    if (
        not continues
        or scanned.ended_in_single_quote
        or scanned.started_heredoc
    ):
        state.logical_line = ""


def _check_file_invariants(path: Path, rel_path: str) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    scanner = BashLineScanner()
    state = _InvariantState()

    for lineno, line in enumerate(lines, start=1):
        scanned = scanner.scan_line(lineno, line)
        if (
            scanned.in_heredoc
            or scanned.is_blank_or_comment
            or scanned.started_in_single_quote
        ):
            state.logical_line = ""
            continue
        _process_invariant_line(state, scanned, lines)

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
    """Enforce required_commands, EXIT trap, and mktemp invariants on .sh."""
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
    for path in shell_files:
        rel_path = path.relative_to(root).as_posix()
        errors.extend(_check_file_invariants(path, rel_path))

    if errors:
        for err in errors[:MAX_REPORTED_ERRORS]:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"Shell invariant checks passed for {len(shell_files)} files.")
    return 0


def iter_run_blocks(data: dict[object, object]) -> Iterator[tuple[str, str]]:
    """Yield (label, run_body) pairs from workflow jobs or composite actions."""
    runs = data.get("runs")
    if isinstance(runs, dict):
        for step in runs.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                yield str(step.get("name", "<unnamed>")), step["run"]
    jobs = data.get("jobs")
    if isinstance(jobs, dict):
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                if isinstance(step, dict) and isinstance(step.get("run"), str):
                    step_name = step.get("name", "<unnamed>")
                    yield f"{job_name}/{step_name}", step["run"]


def _check_run_block(rel_path: str, label: str, run_body: str) -> list[str]:
    errors: list[str] = []
    for lineno, line in enumerate(run_body.splitlines(), start=1):
        if "\t" in line:
            errors.append(
                f"{rel_path} [{label}]:L{lineno}: tab character not allowed"
            )
        if len(line) > 80:
            errors.append(
                f"{rel_path} [{label}]:L{lineno}: exceeds 80 columns "
                f"({len(line)})"
            )
    sanitized = _EXPR_RE.sub("EXPR_PLACEHOLDER", run_body)
    proc = subprocess.run(
        ["bash", "-n"],
        input=sanitized,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = proc.stderr.strip().splitlines()[:3]
        errors.append(
            f"{rel_path} [{label}]: bash -n failed: {'; '.join(err_msg)}"
        )
    return errors


def check_workflow_yaml(root: Path = Path(".")) -> int:
    """Validate workflow and action YAML files and inline bash run blocks."""
    try:
        import yaml
    except ModuleNotFoundError:
        print(
            "ERROR: PyYAML (python3-yaml) is required for "
            "workflow-yaml checks",
            file=sys.stderr,
        )
        return 1

    paths = sorted(
        list(root.glob(".github/workflows/*.yml"))
        + list(root.glob(".github/actions/*/action.yml")),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    if not paths:
        print("ERROR: No workflow or action YAML files found", file=sys.stderr)
        return 1

    errors: list[str] = []
    run_count = 0

    for path in paths:
        rel_path = path.relative_to(root).as_posix()
        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
        if not isinstance(data, dict):
            print(
                f"ERROR: {rel_path} did not parse to a YAML mapping",
                file=sys.stderr,
            )
            return 1
        for label, run_body in iter_run_blocks(data):
            run_count += 1
            errors.extend(_check_run_block(rel_path, label, run_body))

    if errors:
        for err in errors[:MAX_REPORTED_ERRORS]:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(
        f"Validated {len(paths)} YAML files and {run_count} inline run blocks."
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Static lint, style, shell invariant, and workflow YAML checks."
        )
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "invariants",
        help="Check required_commands, EXIT trap, and mktemp invariants.",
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
