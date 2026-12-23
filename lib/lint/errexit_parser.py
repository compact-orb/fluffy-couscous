"""Shell statement parsing and unit extraction for errexit analysis."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Sequence

from .scanner import (
    FUNC_DEF_RE,
    ScannedLine,
    read_quoted_word_part,
    scan_single_quoted,
    skip_cmd_subst,
    skip_quoted_or_escape,
)

ALLOW_UNCHECKED_MARKER = "lint: allow-unchecked"
VAR_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")
CASE_ARM_RE = re.compile(r"^[^#;()]+?\)(?:\s|$)")


@dataclass
class LogicalStmt:
    """One logical Bash statement spanning one or more source lines."""

    lineno: int
    end_lineno: int
    code: str
    exempt: bool


@dataclass
class FuncDef:
    """A parsed shell function definition and its logical statements."""

    name: str
    rel_path: str
    start_line: int
    stmts: list[LogicalStmt] = field(default_factory=list)


def unquoted_paren_delta(code: str) -> int:
    """Return net unquoted '(' minus ')' outside quotes and comments."""
    delta = 0
    i = 0
    n = len(code)
    while i < n:
        nxt = skip_quoted_or_escape(code, i)
        if nxt > i:
            i = nxt
            continue
        if code[i] == "(":
            delta += 1
        elif code[i] == ")":
            delta -= 1
        i += 1
    return delta


def is_cmd_subst_at(text: str, i: int) -> bool:
    """Return True if text[i:] starts a $(...) or backtick substitution."""
    ch = text[i]
    if ch == "`":
        return True
    return (
        ch == "$"
        and text[i : i + 2] == "$("
        and text[i : i + 3] != "$(("
    )


def _double_quoted_has_cmd_subst(text: str, i: int) -> tuple[bool, int]:
    """Scan a double-quoted span from i; return (found_cmd_subst, end_i)."""
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
        elif is_cmd_subst_at(text, i):
            return True, i
        elif ch == '"':
            return False, i + 1
        else:
            i += 1
    return False, n


def contains_cmd_subst(text: str) -> bool:
    """Return True if text contains $(...) or `...` outside single quotes."""
    i = 0
    n = len(text)
    while i < n:
        if text[i] == '"':
            found, i = _double_quoted_has_cmd_subst(text, i + 1)
            if found:
                return True
            continue
        nxt = skip_quoted_or_escape(text, i)
        if nxt > i:
            i = nxt
            continue
        if is_cmd_subst_at(text, i):
            return True
        i += 1
    return False


def extract_cmd_subst_bodies(text: str) -> list[str]:
    """Return balanced $(...) bodies outside single quotes."""
    bodies: list[str] = []
    i = 0
    n = len(text)
    in_dq = False
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if not in_dq and ch == "$" and i + 1 < n and text[i + 1] == "'":
            i = scan_single_quoted(text, i + 2, allow_escape=True)[0]
            continue
        if not in_dq and ch == "'":
            i = scan_single_quoted(text, i + 1, allow_escape=False)[0]
            continue
        if ch == '"':
            in_dq = not in_dq
            i += 1
            continue
        if (
            ch == "$"
            and text[i : i + 2] == "$("
            and text[i : i + 3] != "$(("
        ):
            end = skip_cmd_subst(text, i + 2)
            body_end = (
                end - 1 if end > i + 2 and text[end - 1] == ")" else end
            )
            bodies.append(text[i + 2 : body_end])
            i = end
            continue
        i += 1
    return bodies


def _is_non_bg_amp(text: str, i: int) -> bool:
    """Return True if '&' at i is part of && or a redirection."""
    return (
        text.startswith("&&", i)
        or text.startswith("&>", i)
        or (i > 0 and text[i - 1] in "><")
    )


def _match_top_level_op(
    text: str, i: int, ops: tuple[str, ...]
) -> str | None:
    """Return the matching top-level operator at text[i:], or None."""
    for op in ops:
        if not text.startswith(op, i):
            continue
        if op == "|" and text.startswith("||", i):
            continue
        if op == ";" and text.startswith(";;", i):
            continue
        if op == "&" and _is_non_bg_amp(text, i):
            continue
        return op
    return None


def _step_nesting(
    text: str, i: int, paren: int, bracket: int
) -> tuple[int, int, int]:
    """Advance i if text[i:] opens or closes [[...]] or (...)."""
    if text[i : i + 2] == "[[" and (i == 0 or text[i - 1] in " \t;|&("):
        return i + 2, paren, bracket + 1
    if text[i : i + 2] == "]]" and bracket > 0:
        return i + 2, paren, bracket - 1
    if text[i] == "(":
        return i + 1, paren + 1, bracket
    if text[i] == ")" and paren > 0:
        return i + 1, paren - 1, bracket
    return i, paren, bracket


def split_top_level(
    text: str, ops: tuple[str, ...]
) -> list[tuple[str, str]]:
    """Split text on top-level ops outside quotes/[[...]]/((...))/$(...)."""
    parts: list[tuple[str, str]] = []
    paren = 0
    bracket = 0
    start = 0
    i = 0
    n = len(text)
    while i < n:
        nxt = skip_quoted_or_escape(text, i)
        if nxt > i:
            i = nxt
            continue
        nxt, paren, bracket = _step_nesting(text, i, paren, bracket)
        if nxt > i:
            i = nxt
            continue
        if paren == 0 and bracket == 0:
            matched_op = _match_top_level_op(text, i, ops)
            if matched_op is not None:
                parts.append((text[start:i].strip(), matched_op))
                i += len(matched_op)
                start = i
                continue
        i += 1
    parts.append((text[start:].strip(), ""))
    return parts


def update_array_depth(piece: str, array_depth: int) -> int:
    """Update open parenthesis depth for multi-line array/proc-subst."""
    if array_depth > 0:
        return max(0, array_depth + unquoted_paren_delta(piece))
    stripped = piece.strip()
    starts_array = bool(
        VAR_ASSIGN_RE.match(stripped)
        or re.match(r"^(?:local|declare|readonly|export)\s+.*=\(", stripped)
        or "<(" in piece
        or ">(" in piece
    )
    if starts_array:
        delta = unquoted_paren_delta(piece)
        if delta > 0:
            return delta
    return 0


@dataclass
class _StmtBuffer:
    codes: list[str] = field(default_factory=list)
    start: int = 0
    end: int = 0
    exempt: bool = False
    array_depth: int = 0

    def flush(
        self,
        cur_func: FuncDef | None,
        top_stmts: list[LogicalStmt],
    ) -> None:
        if not self.codes:
            return
        code = " ".join(part for part in self.codes if part).strip()
        if code:
            stmt = LogicalStmt(self.start, self.end, code, self.exempt)
            target = cur_func.stmts if cur_func is not None else top_stmts
            target.append(stmt)
        self.codes = []
        self.start = 0
        self.end = 0
        self.exempt = False
        self.array_depth = 0

    def append_line(
        self,
        lineno: int,
        line: str,
        prev_line: str,
        scanned: ScannedLine,
    ) -> None:
        piece = scanned.code
        if scanned.continues_backslash and piece.endswith("\\"):
            piece = piece[:-1]
        if not self.codes:
            self.start = lineno
            if ALLOW_UNCHECKED_MARKER in prev_line:
                self.exempt = True
        self.end = lineno
        if ALLOW_UNCHECKED_MARKER in line:
            self.exempt = True
        self.codes.append(piece.strip())
        self.array_depth = update_array_depth(piece, self.array_depth)

    def is_complete(self, scanned: ScannedLine) -> bool:
        return (
            not scanned.continues_operator
            and not scanned.ended_in_quote
            and self.array_depth == 0
        )


def _step_func_boundary(
    line: str,
    lineno: int,
    rel_path: str,
    scanned: ScannedLine,
    cur_func: FuncDef | None,
    funcs: list[FuncDef],
    buf: _StmtBuffer,
    top_stmts: list[LogicalStmt],
) -> tuple[FuncDef | None, bool]:
    """Handle function start/end lines; return (cur_func, handled)."""
    if cur_func is None:
        func_match = FUNC_DEF_RE.match(line)
        if func_match:
            buf.flush(cur_func, top_stmts)
            new_func = FuncDef(func_match.group(1), rel_path, lineno)
            funcs.append(new_func)
            return new_func, True
    elif line.startswith("}") and not scanned.started_in_single_quote:
        buf.flush(cur_func, top_stmts)
        return None, True
    return cur_func, False


def extract_file_units(
    scanned_lines: Sequence[ScannedLine], rel_path: str
) -> tuple[list[FuncDef], list[LogicalStmt]]:
    """Extract function definitions and top-level logical statements."""
    funcs: list[FuncDef] = []
    top_stmts: list[LogicalStmt] = []
    cur_func: FuncDef | None = None
    buf = _StmtBuffer()

    for scanned in scanned_lines:
        lineno = scanned.lineno
        line = scanned.raw
        if scanned.in_heredoc:
            continue
        if scanned.is_blank_or_comment:
            if not scanned.ended_in_quote and buf.array_depth == 0:
                buf.flush(cur_func, top_stmts)
            continue

        cur_func, handled = _step_func_boundary(
            line, lineno, rel_path, scanned, cur_func, funcs, buf, top_stmts
        )
        if handled:
            continue

        prev_line = scanned_lines[lineno - 2].raw if lineno >= 2 else ""
        buf.append_line(lineno, line, prev_line, scanned)
        if buf.is_complete(scanned):
            buf.flush(cur_func, top_stmts)

    buf.flush(cur_func, top_stmts)
    return funcs, top_stmts


def _skip_redirection(cmd: str, i: int) -> int:
    """Skip a redirection operator and its target word starting at i."""
    n = len(cmd)
    while i < n and cmd[i] in "><&0123456789-":
        i += 1
    while i < n and cmd[i] in " \t":
        i += 1
    while i < n and cmd[i] not in " \t":
        nxt = skip_quoted_or_escape(cmd, i)
        if nxt > i:
            i = nxt
        else:
            i += 1
    return i


def _drop_cmd_prefixes(words: list[str]) -> list[str]:
    """Strip leading '!', 'time', and env-var assignment words."""
    idx = 0
    while idx < len(words):
        w = words[idx]
        if w in ("!", "time") or VAR_ASSIGN_RE.match(w):
            idx += 1
            continue
        break
    return words[idx:]


def strip_redirs_and_prefixes(cmd: str) -> list[str]:
    """Return unquoted words from a simple command, skipping env assignments."""
    words: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch in " \t":
            if cur:
                words.append("".join(cur))
                cur = []
            i += 1
        elif ch in ("'", '"'):
            i = read_quoted_word_part(cmd, i + 1, ch, cur)
        elif ch == "\\" and i + 1 < n:
            cur.append(cmd[i + 1])
            i += 2
        elif ch in "><":
            if cur:
                words.append("".join(cur))
                cur = []
            i = _skip_redirection(cmd, i)
        else:
            cur.append(ch)
            i += 1
    if cur:
        words.append("".join(cur))
    return _drop_cmd_prefixes(words)


def strip_substmt_prefix(sub: str) -> tuple[str, bool]:
    """Strip leading control keyword/case arm; return (text, is_cond)."""
    text = sub.strip()
    is_cond = False
    for kw in ("if ", "elif ", "while ", "until "):
        if text.startswith(kw):
            text = text[len(kw) :].strip()
            is_cond = True
            break
    for kw in ("then ", "do ", "else "):
        if text.startswith(kw):
            text = text[len(kw) :].strip()
    if CASE_ARM_RE.match(text):
        idx = text.find(")")
        text = text[idx + 1 :].strip().rstrip(";").strip()
    return text, is_cond
