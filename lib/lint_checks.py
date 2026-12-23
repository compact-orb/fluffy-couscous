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
_ALLOW_UNCHECKED_MARKER = "lint: allow-unchecked"
_EXPR_RE = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
_FUNC_NAME_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\(\)\s*\{")
_VAR_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")
_CASE_ARM_RE = re.compile(r"^[^#;()]+?\)(?:\s|$)")
_BENIGN_COMMANDS = frozenset({
    ":",
    "break",
    "continue",
    "declare",
    "exit",
    "export",
    "local",
    "log_debug",
    "log_error",
    "log_info",
    "log_warn",
    "normalize_target_root",
    "readonly",
    "register_mount_array",
    "register_secret_temp_dir",
    "register_secret_temp_file",
    "register_temp_path",
    "return",
    "set",
    "shift",
    "sleep",
    "trap",
    "true",
    "typeset",
    "unregister_temp_path",
    "unset",
})
_CALLBACK_WRAPPERS = frozenset({
    "_run_repo_worker_pool",
    "_upload_binpkgs_with_publish",
    "retry_command",
})
_STRUCTURAL_TOKENS = frozenset({
    "(",
    ")",
    ";;",
    "do",
    "done",
    "else",
    "esac",
    "fi",
    "then",
    "{",
    "}",
})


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
    code: str = ""
    ended_in_quote: bool = False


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
        ended_quote = ended_sq or self.in_double_quote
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
            code=code,
            ended_in_quote=ended_quote,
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


@dataclass
class _LogicalStmt:
    lineno: int
    end_lineno: int
    code: str
    exempt: bool


@dataclass
class _FuncDef:
    name: str
    rel_path: str
    start_line: int
    stmts: list[_LogicalStmt] = field(default_factory=list)


def _unquoted_paren_delta(code: str) -> int:
    """Return net unquoted '(' minus ')' outside quotes and comments."""
    in_sq = False
    in_dq = False
    in_ac = False
    delta = 0
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
        elif in_ac:
            if ch == "\\" and i + 1 < n:
                i += 2
            else:
                if ch == "'":
                    in_ac = False
                i += 1
        elif in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
            elif ch == '"':
                in_dq = False
                i += 1
            else:
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
            elif ch == "$" and i + 1 < n and code[i + 1] == "'":
                in_ac = True
                i += 2
            elif ch == "'":
                in_sq = True
                i += 1
            elif ch == '"':
                in_dq = True
                i += 1
            elif ch == "(":
                delta += 1
                i += 1
            elif ch == ")":
                delta -= 1
                i += 1
            else:
                i += 1
    return delta


def _contains_cmd_subst(text: str) -> bool:
    """Return True if text contains $(...) or `...` outside single quotes."""
    in_sq = False
    in_dq = False
    in_ac = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
        elif in_ac:
            if ch == "\\" and i + 1 < n:
                i += 2
            else:
                if ch == "'":
                    in_ac = False
                i += 1
        elif in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
            elif (
                ch == "$"
                and text[i : i + 2] == "$("
                and text[i : i + 3] != "$(("
            ):
                return True
            elif ch == "`":
                return True
            elif ch == '"':
                in_dq = False
                i += 1
            else:
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
            elif ch == "$" and i + 1 < n and text[i + 1] == "'":
                in_ac = True
                i += 2
            elif ch == "'":
                in_sq = True
                i += 1
            elif ch == '"':
                in_dq = True
                i += 1
            elif (
                ch == "$"
                and text[i : i + 2] == "$("
                and text[i : i + 3] != "$(("
            ):
                return True
            elif ch == "`":
                return True
            else:
                i += 1
    return False


def _split_top_level(
    text: str, ops: tuple[str, ...]
) -> list[tuple[str, str]]:
    """Split text on top-level ops outside quotes/[[...]]/((...))/$(...)."""
    parts: list[tuple[str, str]] = []
    in_sq = False
    in_dq = False
    in_ac = False
    paren_depth = 0
    bracket_depth = 0
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
        elif in_ac:
            if ch == "\\" and i + 1 < n:
                i += 2
            else:
                if ch == "'":
                    in_ac = False
                i += 1
        elif in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
            elif ch == '"':
                in_dq = False
                i += 1
            else:
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$" and i + 1 < n and text[i + 1] == "'":
                in_ac = True
                i += 2
                continue
            if ch == "'":
                in_sq = True
                i += 1
                continue
            if ch == '"':
                in_dq = True
                i += 1
                continue
            if text[i : i + 2] == "[[" and (
                i == 0 or text[i - 1] in " \t;|&("
            ):
                bracket_depth += 1
                i += 2
                continue
            if text[i : i + 2] == "]]" and bracket_depth > 0:
                bracket_depth -= 1
                i += 2
                continue
            if ch == "(":
                paren_depth += 1
                i += 1
                continue
            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                i += 1
                continue
            if paren_depth == 0 and bracket_depth == 0:
                matched_op: str | None = None
                for op in ops:
                    if text.startswith(op, i):
                        if op == "|" and text.startswith("||", i):
                            continue
                        if op == "&" and (
                            text.startswith("&&", i)
                            or text.startswith("&>", i)
                            or (i > 0 and text[i - 1] in "><")
                        ):
                            continue
                        if op == ";" and text.startswith(";;", i):
                            continue
                        matched_op = op
                        break
                if matched_op is not None:
                    parts.append((text[start:i].strip(), matched_op))
                    i += len(matched_op)
                    start = i
                    continue
            i += 1
    parts.append((text[start:].strip(), ""))
    return parts


def _extract_file_units(
    path: Path, rel_path: str
) -> tuple[list[_FuncDef], list[_LogicalStmt]]:
    """Extract function definitions and top-level logical statements."""
    lines = path.read_text(encoding="utf-8").splitlines()
    scanner = BashLineScanner()
    funcs: list[_FuncDef] = []
    top_stmts: list[_LogicalStmt] = []
    cur_func: _FuncDef | None = None
    buf_codes: list[str] = []
    buf_start = 0
    buf_end = 0
    buf_exempt = False
    array_depth = 0

    def flush_stmt() -> None:
        nonlocal buf_codes, buf_start, buf_end, buf_exempt, array_depth
        if not buf_codes:
            return
        code = " ".join(part for part in buf_codes if part).strip()
        if code:
            stmt = _LogicalStmt(buf_start, buf_end, code, buf_exempt)
            if cur_func is not None:
                cur_func.stmts.append(stmt)
            else:
                top_stmts.append(stmt)
        buf_codes = []
        buf_start = 0
        buf_end = 0
        buf_exempt = False
        array_depth = 0

    for lineno, line in enumerate(lines, start=1):
        scanned = scanner.scan_line(lineno, line)
        if scanned.in_heredoc:
            continue
        if scanned.is_blank_or_comment:
            if not scanned.ended_in_quote and array_depth == 0:
                flush_stmt()
            continue

        if cur_func is None:
            func_match = _FUNC_NAME_RE.match(line)
            if func_match:
                flush_stmt()
                cur_func = _FuncDef(func_match.group(1), rel_path, lineno)
                funcs.append(cur_func)
                continue
        elif line.startswith("}") and not scanned.started_in_single_quote:
            flush_stmt()
            cur_func = None
            continue

        piece = scanned.code
        if scanned.continues_backslash and piece.endswith("\\"):
            piece = piece[:-1]
        if not buf_codes:
            buf_start = lineno
            prev_line = lines[lineno - 2] if lineno >= 2 else ""
            if _ALLOW_UNCHECKED_MARKER in prev_line:
                buf_exempt = True
        buf_end = lineno
        if _ALLOW_UNCHECKED_MARKER in line:
            buf_exempt = True
        buf_codes.append(piece.strip())

        if array_depth > 0:
            array_depth = max(0, array_depth + _unquoted_paren_delta(piece))
        elif (
            _VAR_ASSIGN_RE.match(piece.strip())
            or re.match(
                r"^(?:local|declare|readonly|export)\s+.*=\(", piece.strip()
            )
            or "<(" in piece
            or ">(" in piece
        ):
            delta = _unquoted_paren_delta(piece)
            if delta > 0:
                array_depth = delta

        if (
            not scanned.continues_operator
            and not scanned.ended_in_quote
            and array_depth == 0
        ):
            flush_stmt()

    flush_stmt()
    return funcs, top_stmts


def _strip_redirs_and_prefixes(cmd: str) -> list[str]:
    """Return unquoted words from a simple command, skipping env assignments."""
    words: list[str] = []
    cur: list[str] = []
    in_sq = False
    in_dq = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                cur.append(ch)
            i += 1
        elif in_dq:
            if ch == "\\" and i + 1 < n:
                cur.append(cmd[i + 1])
                i += 2
            elif ch == '"':
                in_dq = False
                i += 1
            else:
                cur.append(ch)
                i += 1
        else:
            if ch in " \t":
                if cur:
                    words.append("".join(cur))
                    cur = []
                i += 1
            elif ch == "'":
                in_sq = True
                i += 1
            elif ch == '"':
                in_dq = True
                i += 1
            elif ch == "\\" and i + 1 < n:
                cur.append(cmd[i + 1])
                i += 2
            elif ch in "><":
                if cur:
                    words.append("".join(cur))
                    cur = []
                while i < n and cmd[i] in "><&0123456789-":
                    i += 1
                while i < n and cmd[i] in " \t":
                    i += 1
                while i < n and cmd[i] not in " \t":
                    if cmd[i] == '"':
                        i += 1
                        while i < n and cmd[i] != '"':
                            i += 1
                    elif cmd[i] == "'":
                        i += 1
                        while i < n and cmd[i] != "'":
                            i += 1
                    i += 1
            else:
                cur.append(ch)
                i += 1
    if cur:
        words.append("".join(cur))
    idx = 0
    while idx < len(words):
        w = words[idx]
        if w in ("!", "time") or _VAR_ASSIGN_RE.match(w):
            idx += 1
            continue
        break
    return words[idx:]


def _commands_in_pipeline(
    seg: str, known_funcs: set[str]
) -> list[str]:
    """Return function names invoked in a pipeline segment (incl. callbacks)."""
    found: list[str] = []
    text = seg.strip()
    while text.startswith(("{", "(")) and text.endswith(("}", ")")):
        text = text[1:-1].strip().rstrip(";").strip()
    for stage, _ in _split_top_level(text, ("|",)):
        words = _strip_redirs_and_prefixes(stage)
        if not words:
            continue
        cmd = words[0]
        if cmd in known_funcs:
            found.append(cmd)
        if cmd in _CALLBACK_WRAPPERS:
            for arg in words[1:]:
                if arg in known_funcs:
                    found.append(arg)
        if _contains_cmd_subst(stage):
            for match in re.finditer(
                r"\$\(\s*([A-Za-z_][A-Za-z0-9_]*)\b", stage
            ):
                if match.group(1) in known_funcs:
                    found.append(match.group(1))
    return found


def _extract_suppressed_calls(
    stmt_code: str, known_funcs: set[str]
) -> set[str]:
    """Return function names invoked in errexit-suppressed positions."""
    suppressed: set[str] = set()
    for sub, _ in _split_top_level(stmt_code, (";",)):
        text = sub.strip()
        if not text:
            continue
        is_cond = False
        for kw in ("if ", "elif ", "while ", "until "):
            if text.startswith(kw):
                text = text[len(kw) :].strip()
                is_cond = True
                break
        if text.startswith("then "):
            text = text[5:].strip()
        if text.startswith("do "):
            text = text[3:].strip()
        if text.startswith("else "):
            text = text[5:].strip()
        if _CASE_ARM_RE.match(text):
            idx = text.find(")")
            text = text[idx + 1 :].strip().rstrip(";").strip()
        if not text or text in _STRUCTURAL_TOKENS:
            continue
        list_parts = _split_top_level(text, ("||", "&&"))
        for idx, (seg, op) in enumerate(list_parts):
            seg_s = seg.strip()
            if not seg_s:
                continue
            negated = seg_s.startswith("! ") or seg_s == "!"
            if is_cond or op in ("||", "&&") or negated:
                suppressed.update(_commands_in_pipeline(seg_s, known_funcs))
            else:
                for stage, _ in _split_top_level(seg_s, ("|",)):
                    words = _strip_redirs_and_prefixes(stage)
                    if words and words[0] in _CALLBACK_WRAPPERS:
                        for arg in words[1:]:
                            if arg in known_funcs:
                                suppressed.add(arg)
    return suppressed


def _extract_all_calls(stmt_code: str, known_funcs: set[str]) -> set[str]:
    """Return all known function names called anywhere in stmt_code."""
    calls: set[str] = set()
    for sub, _ in _split_top_level(stmt_code, (";",)):
        text = sub.strip()
        for kw in ("if ", "elif ", "while ", "until ", "then ", "do ", "else "):
            if text.startswith(kw):
                text = text[len(kw) :].strip()
        if _CASE_ARM_RE.match(text):
            text = text[text.find(")") + 1 :].strip().rstrip(";").strip()
        for seg, _ in _split_top_level(text, ("||", "&&")):
            calls.update(_commands_in_pipeline(seg, known_funcs))
    return calls


def _stmt_block_action(code: str) -> tuple[str, str]:
    """Classify control-flow block opens/closes for tail-position tracking."""
    first = code.split(None, 1)[0] if code.split() else ""
    if first == "if":
        if re.search(r"(?:^|[\s;])fi$", code):
            return "none", ""
        return "open", "if"
    if first == "elif":
        return "branch", "if"
    if first == "else":
        return "branch", "if"
    if first == "fi":
        return "close", "if"
    if first in ("for", "while", "until"):
        if re.search(r"(?:^|[\s;])done$", code):
            return "none", ""
        return "open", "loop"
    if first == "done":
        return "close", "loop"
    if first == "case":
        return "open", "case"
    if first == "esac":
        return "close", "case"
    if code == ";;" or code.endswith(";;"):
        return "branch", "case"
    if first == "(" and code == "(":
        return "open", "subshell"
    if first == ")":
        return "close", "subshell"
    return "none", ""


def _compute_tail_indices(stmts: list[_LogicalStmt]) -> set[int]:
    """Return indices of statements in tail position (not inside loops)."""
    n = len(stmts)
    blocks: list[list[str]] = []
    stack: list[str] = []
    for stmt in stmts:
        action, kind = _stmt_block_action(stmt.code)
        if action == "close" and stack:
            stack.pop()
        blocks.append(list(stack))
        if action == "open":
            stack.append(kind)

    tail: set[int] = set()
    for i, stmt in enumerate(stmts):
        code = stmt.code.strip()
        if code in _STRUCTURAL_TOKENS or _CASE_ARM_RE.match(code):
            continue
        action, _ = _stmt_block_action(code)
        if action in ("open", "close", "branch"):
            continue
        if (
            blocks[i]
            and blocks[i][-1] == "subshell"
            and i + 1 < n
            and _stmt_block_action(stmts[i + 1].code.strip())
            == ("close", "subshell")
        ):
            tail.add(i)
            continue
        if "loop" in blocks[i]:
            continue
        depth = len(blocks[i])
        is_tail = True
        j = i + 1
        cur_depth = depth
        skipping_sibling = False
        while j < n:
            nxt_code = stmts[j].code.strip()
            nxt_act, nxt_kind = _stmt_block_action(nxt_code)
            nxt_depth = len(blocks[j])
            if skipping_sibling:
                if nxt_act == "close" and nxt_depth < cur_depth:
                    cur_depth = nxt_depth
                    skipping_sibling = False
                j += 1
                continue
            if nxt_act == "branch" and nxt_depth == cur_depth:
                skipping_sibling = True
                j += 1
                continue
            if nxt_act == "close":
                cur_depth = nxt_depth
                j += 1
                continue
            if nxt_code in _STRUCTURAL_TOKENS or nxt_code == ";;":
                j += 1
                continue
            if nxt_kind == "case" and nxt_act == "branch":
                skipping_sibling = True
                j += 1
                continue
            is_tail = False
            break
        if is_tail:
            tail.add(i)
    return tail


def _is_benign_or_checked_stmt(stmt_code: str) -> bool:
    """Return True if a statement is benign, structural, or error-checked."""
    text = stmt_code.strip()
    if not text or text in _STRUCTURAL_TOKENS:
        return True
    first = text.split(None, 1)[0]
    if first in ("if", "elif", "while", "until", "for", "case", "fi",
                 "done", "esac", "else", "then", "do"):
        return True
    if _CASE_ARM_RE.match(text):
        rest = text[text.find(")") + 1 :].strip()
        if rest.endswith(";;"):
            rest = rest[:-2].strip()
        if not rest:
            return True
        return _is_benign_or_checked_stmt(rest)
    if text.endswith(";;"):
        text = text[:-2].strip()
        if not text:
            return True
    if text.endswith("&") and not text.endswith("&&"):
        return True

    parts = _split_top_level(text, ("||", "&&"))
    if any(op == "||" for _, op in parts):
        return True
    last_seg = parts[-1][0].strip()
    if not last_seg:
        return True
    if last_seg.startswith("[[") or last_seg.startswith("(("):
        return True
    if last_seg.startswith("exec ") and "{proc_fd}" in last_seg:
        return True

    if _VAR_ASSIGN_RE.match(last_seg):
        if not _contains_cmd_subst(last_seg):
            return True
        return False

    words = _strip_redirs_and_prefixes(last_seg)
    if not words:
        return True
    cmd = words[0]
    if cmd in _BENIGN_COMMANDS:
        if cmd in ("local", "declare", "export", "readonly", "typeset"):
            return not _contains_cmd_subst(last_seg)
        return True
    if cmd == "printf" and ">" not in last_seg:
        return not _contains_cmd_subst(last_seg)
    return False


def _resolve_func_defs(
    name: str,
    caller_path: str,
    by_name: dict[str, list[_FuncDef]],
) -> list[_FuncDef]:
    defs = by_name.get(name, [])
    if len(defs) <= 1:
        return defs
    same_file = [d for d in defs if d.rel_path == caller_path]
    if same_file:
        return same_file
    lib_defs = [d for d in defs if d.rel_path.startswith("lib/")]
    return lib_defs or defs


def _check_errexit_suppression(
    shell_files: list[Path], root: Path
) -> list[str]:
    """Flag unchecked commands in functions reachable under errexit disable."""
    all_funcs: list[_FuncDef] = []
    file_top_stmts: list[tuple[str, list[_LogicalStmt]]] = []
    for path in shell_files:
        rel_path = path.relative_to(root).as_posix()
        funcs, top_stmts = _extract_file_units(path, rel_path)
        all_funcs.extend(funcs)
        file_top_stmts.append((rel_path, top_stmts))

    by_name: dict[str, list[_FuncDef]] = {}
    for func in all_funcs:
        by_name.setdefault(func.name, []).append(func)
    known_funcs = set(by_name)

    suppressed: dict[tuple[str, str], _FuncDef] = {}
    worklist: list[_FuncDef] = []

    def mark_suppressed(name: str, caller_path: str) -> None:
        for fdef in _resolve_func_defs(name, caller_path, by_name):
            key = (fdef.rel_path, fdef.name)
            if key not in suppressed:
                suppressed[key] = fdef
                worklist.append(fdef)

    for rel_path, top_stmts in file_top_stmts:
        for stmt in top_stmts:
            for callee in _extract_suppressed_calls(stmt.code, known_funcs):
                mark_suppressed(callee, rel_path)
    for func in all_funcs:
        for stmt in func.stmts:
            for callee in _extract_suppressed_calls(stmt.code, known_funcs):
                mark_suppressed(callee, func.rel_path)

    while worklist:
        cur = worklist.pop()
        for stmt in cur.stmts:
            for callee in _extract_all_calls(stmt.code, known_funcs):
                mark_suppressed(callee, cur.rel_path)

    errors: list[str] = []
    for key in sorted(suppressed):
        func = suppressed[key]
        tail_indices = _compute_tail_indices(func.stmts)
        for idx, stmt in enumerate(func.stmts):
            if stmt.exempt or idx in tail_indices:
                continue
            if _is_benign_or_checked_stmt(stmt.code):
                continue
            errors.append(
                f"{func.rel_path}:{stmt.lineno}: unchecked command in "
                f"errexit-suppressed function '{func.name}': "
                "add '|| return 1' or '# lint: allow-unchecked'"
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
    for path in shell_files:
        rel_path = path.relative_to(root).as_posix()
        errors.extend(_check_file_invariants(path, rel_path))
    errors.extend(_check_errexit_suppression(shell_files, root))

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
