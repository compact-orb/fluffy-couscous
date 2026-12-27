#!/usr/bin/env python3
"""Unit tests for bin/build-install.sh."""

from __future__ import annotations

import shlex
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_INSTALL_SCRIPT = REPO_ROOT / "bin" / "build-install.sh"
BUILD_INSTALL_WORKFLOW = (
    REPO_ROOT / ".github" / "workflows" / "build-install.yml"
)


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


def _find_indented_block(
    lines: list[str], header: str
) -> list[str]:
    """Return lines indented deeper than the first line matching header."""
    for idx, line in enumerate(lines):
        if line.strip() == header:
            header_indent = len(line) - len(line.lstrip(" "))
            block: list[str] = []
            for entry in lines[idx + 1 :]:
                stripped = entry.strip()
                entry_indent = len(entry) - len(entry.lstrip(" "))
                if stripped and entry_indent <= header_indent:
                    break
                block.append(entry)
            return block
    raise AssertionError(f"YAML block {header!r} not found")


def _extract_install_host_packages(workflow_text: str) -> list[str]:
    """Return packages listed in the Install Host Dependencies step."""
    step_block = _find_indented_block(
        workflow_text.splitlines(), "- name: Install Host Dependencies"
    )
    packages_block = _find_indented_block(step_block, "packages: |")
    return [
        line.strip()
        for line in packages_block
        if line.strip() and not line.strip().startswith("#")
    ]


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


class TestBuildInstallIsolationAndWorkflow(unittest.TestCase):
    def test_reexecs_private_mount_namespace_before_mounts(self) -> None:
        script_text = BUILD_INSTALL_SCRIPT.read_text(encoding="utf-8")
        commands = [
            line
            for line in _logical_lines(script_text)
            if line and not line.startswith("#")
        ]
        reexec_cmd = (
            'reexec_private_mount_namespace "_INSTALL_ISO_UNSHARED" "$0" "${@}"'
        )
        self.assertIn(reexec_cmd, commands)

        check_root_idx = commands.index("check_root")
        check_cmds_idx = commands.index("check_required_commands")
        reexec_idx = commands.index(reexec_cmd)
        prepare_idx = next(
            idx
            for idx, line in enumerate(commands)
            if line.startswith("prepare_chroot_environment ")
        )
        managed_mount_idx = next(
            idx
            for idx, line in enumerate(commands)
            if line.startswith("managed_mount ")
        )

        self.assertLess(check_root_idx, reexec_idx)
        self.assertLess(check_cmds_idx, reexec_idx)
        self.assertLess(reexec_idx, prepare_idx)
        self.assertLess(reexec_idx, managed_mount_idx)

    def test_workflow_installs_required_host_packages(self) -> None:
        workflow_text = BUILD_INSTALL_WORKFLOW.read_text(encoding="utf-8")
        packages = _extract_install_host_packages(workflow_text)
        self.assertEqual(
            packages,
            [
                "aria2",
                "btrfs-progs",
                "cryptsetup",
                "curl",
                "dosfstools",
                "fuse3",
                "gawk",
                "git",
                "gnupg",
                "squashfs-tools",
                "udev",
                "unzip",
                "util-linux-extra",
                "xorriso",
                "xz-utils",
                "zstd",
            ],
        )


if __name__ == "__main__":
    unittest.main()
