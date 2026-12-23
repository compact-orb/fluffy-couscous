"""Style rule checks (tabs, 80-column limit, and 4-space shell indent)."""

from __future__ import annotations

import sys
from pathlib import Path

from .scanner import BashLineScanner, MAX_REPORTED_ERRORS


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
