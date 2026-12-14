#!/usr/bin/env python3
"""Regression tests for stage3 binary package zstd compression settings."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGE3_MAKE_CONF = REPO_ROOT / "portage" / "stage3" / "make.conf"


def _extract_make_conf_var(content: str, name: str) -> str:
    """Return the double-quoted value of a make.conf variable."""
    pattern = rf'^{re.escape(name)}="([^"]*)"$'
    match = re.search(pattern, content, flags=re.MULTILINE)
    if match is None:
        raise AssertionError(f"Missing {name} declaration in make.conf")
    return match.group(1)


def _validate_binpkg_compress(content: str) -> None:
    """Assert that make.conf uses multi-threaded zstd level 9 for binpkgs."""
    compress = _extract_make_conf_var(content, "BINPKG_COMPRESS")
    if compress != "zstd":
        raise AssertionError(
            f"Expected BINPKG_COMPRESS='zstd', got {compress!r}"
        )

    flags = _extract_make_conf_var(content, "BINPKG_COMPRESS_FLAGS")
    if flags != "-9 --threads=0":
        raise AssertionError(
            f"Expected BINPKG_COMPRESS_FLAGS='-9 --threads=0', got {flags!r}"
        )


class TestStage3BinpkgCompress(unittest.TestCase):
    def setUp(self) -> None:
        self.content = STAGE3_MAKE_CONF.read_text(encoding="utf-8")

    def test_stage3_make_conf_uses_zstd_level_9_multithreaded(self) -> None:
        _validate_binpkg_compress(self.content)
        self.assertEqual(
            _extract_make_conf_var(self.content, "BINPKG_COMPRESS"),
            "zstd",
        )
        self.assertEqual(
            _extract_make_conf_var(self.content, "BINPKG_COMPRESS_FLAGS"),
            "-9 --threads=0",
        )
        self.assertEqual(
            _extract_make_conf_var(self.content, "BINPKG_GPG_SIGNING_GPG_HOME"),
            "/var/lib/portage/gnupg-sign",
        )
        features = _extract_make_conf_var(self.content, "FEATURES").split()
        self.assertIn("binpkg-signing", features)

    def test_rejects_level_19_regression(self) -> None:
        regressed = self.content.replace(
            'BINPKG_COMPRESS_FLAGS="-9 --threads=0"',
            'BINPKG_COMPRESS_FLAGS="-19 --threads=0"',
        )
        with self.assertRaises(AssertionError):
            _validate_binpkg_compress(regressed)

    def test_rejects_missing_threads_flag(self) -> None:
        regressed = self.content.replace(
            'BINPKG_COMPRESS_FLAGS="-9 --threads=0"',
            'BINPKG_COMPRESS_FLAGS="-9"',
        )
        with self.assertRaises(AssertionError):
            _validate_binpkg_compress(regressed)


if __name__ == "__main__":
    unittest.main()
