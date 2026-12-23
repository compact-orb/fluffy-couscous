"""Shared character-level Bash line scanner and quote-parsing helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

MAX_REPORTED_ERRORS = 50

FUNC_DEF_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\(\)\s*\{")

_COMMENT_PRECEDING_CHARS = frozenset(" \t;|&()<>")
_HEREDOC_RE = re.compile(
    r"<<-?\s*(?:\\|['\"])?([A-Za-z_][A-Za-z0-9_]*)['\"]?"
)


def has_odd_trailing_backslashes(text: str) -> bool:
    """Return True if text ends with an odd number of backslashes."""
    return (len(text) - len(text.rstrip("\\"))) % 2 == 1


def scan_single_quoted(
    text: str, i: int, *, allow_escape: bool
) -> tuple[int, bool]:
    """Scan inside '...' or $'...' from i; return (next_i, closed)."""
    n = len(text)
    while i < n:
        ch = text[i]
        if allow_escape and ch == "\\" and i + 1 < n:
            i += 2
        elif ch == "'":
            return i + 1, True
        else:
            i += 1
    return n, False


def skip_cmd_subst(text: str, i: int) -> int:
    """Advance past a $(...) span starting after '$('."""
    n = len(text)
    depth = 1
    while i < n and depth > 0:
        nxt = skip_quoted_or_escape(text, i)
        if nxt > i:
            i = nxt
            continue
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        i += 1
    return i


def scan_double_quoted(
    text: str, i: int, *, stop_on_cmdsub: bool = False
) -> tuple[int, str]:
    """Scan inside a double-quoted span from i; return (next_i, state)."""
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
        elif (
            ch == "$"
            and text[i : i + 2] == "$("
            and text[i : i + 3] != "$(("
        ):
            if stop_on_cmdsub:
                return i + 2, "cmdsub"
            i = skip_cmd_subst(text, i + 2)
        elif ch == '"':
            return i + 1, "closed"
        else:
            i += 1
    return n, "eof"


def skip_quoted_or_escape(text: str, i: int) -> int:
    """Advance past a backslash escape or quoted span starting at i."""
    n = len(text)
    ch = text[i]
    if ch == "\\" and i + 1 < n:
        return i + 2
    if ch == "$" and i + 1 < n and text[i + 1] == "'":
        return scan_single_quoted(text, i + 2, allow_escape=True)[0]
    if ch == "'":
        return scan_single_quoted(text, i + 1, allow_escape=False)[0]
    if ch == '"':
        return scan_double_quoted(text, i + 1)[0]
    return i


def read_quoted_word_part(
    text: str, i: int, quote: str, out: list[str]
) -> int:
    """Append unquoted chars from a quoted span starting at i to out."""
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == '"' and ch == "\\" and i + 1 < n:
            out.append(text[i + 1])
            i += 2
        elif ch == quote:
            return i + 1
        else:
            out.append(ch)
            i += 1
    return n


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
                i, closed = scan_single_quoted(line, i, allow_escape=False)
                if closed:
                    self.in_single_quote = False
            elif self.in_ansi_c_quote:
                i, closed = scan_single_quoted(line, i, allow_escape=True)
                if closed:
                    self.in_ansi_c_quote = False
            elif self.in_double_quote:
                i, state = scan_double_quoted(line, i, stop_on_cmdsub=True)
                if state == "cmdsub":
                    self._cmdsub_stack.append([1, 1])
                    self.in_double_quote = False
                elif state == "closed":
                    self.in_double_quote = False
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


def scan_bash_lines(lines: Sequence[str]) -> list[ScannedLine]:
    """Scan all lines of a Bash script once with BashLineScanner."""
    scanner = BashLineScanner()
    return [
        scanner.scan_line(lineno, line)
        for lineno, line in enumerate(lines, start=1)
    ]
