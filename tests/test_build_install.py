#!/usr/bin/env python3
"""Unit tests for bin/build-install.sh."""

from __future__ import annotations

import shlex
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_INSTALL_SCRIPT = REPO_ROOT / "bin" / "build-install.sh"


def _logical_lines(script_text: str) -> list[str]:
    """Join backslash-continued shell lines into logical lines."""
    logical: list[str] = []
    buf = ""
    for raw_line in script_text.splitlines():
        stripped = raw_line.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            logical.append((buf + raw_line).strip())
            buf = ""
    if buf:
        logical.append(buf.strip())
    return logical


def _find_mksquashfs_tokens(script_text: str) -> list[str]:
    """Return shlex tokens for the mksquashfs invocation."""
    for line in _logical_lines(script_text):
        if line.startswith("#") or not line:
            continue
        if line.startswith("mksquashfs ") or line == "mksquashfs":
            return shlex.split(line)
    raise AssertionError("mksquashfs invocation not found in script")


class TestBuildInstallSquashFS(unittest.TestCase):
    def setUp(self) -> None:
        self.script_text = BUILD_INSTALL_SCRIPT.read_text(encoding="utf-8")

    def test_mksquashfs_uses_zstd_level_9(self) -> None:
        tokens = _find_mksquashfs_tokens(self.script_text)

        self.assertIn("-comp", tokens)
        comp_idx = tokens.index("-comp")
        self.assertEqual(tokens[comp_idx + 1], "zstd")

        self.assertIn("-Xcompression-level", tokens)
        level_idx = tokens.index("-Xcompression-level")
        self.assertEqual(tokens[level_idx + 1], "9")

        self.assertIn("-b", tokens)
        block_idx = tokens.index("-b")
        self.assertEqual(tokens[block_idx + 1], "1M")

        self.assertIn("-noappend", tokens)
        self.assertIn("-wildcards", tokens)

    def test_logs_squashfs_duration_and_size(self) -> None:
        self.assertIn('squashfs_start="$(date +%s)"', self.script_text)
        self.assertIn(
            'squashfs_elapsed="$(( $(date +%s) - squashfs_start ))"',
            self.script_text,
        )
        self.assertIn(
            'du --human-readable "${squashfs_img}"',
            self.script_text,
        )


if __name__ == "__main__":
    unittest.main()
