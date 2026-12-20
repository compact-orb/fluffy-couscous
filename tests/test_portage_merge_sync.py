#!/usr/bin/env python3
"""Regression tests for build-time -merge-sync and install pre-unmount sync."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "bin" / "install.sh"

EXPECTED_BUILD_FEATURES: dict[Path, list[str]] = {
    REPO_ROOT / "portage" / "stage1" / "make.conf": [
        "-cgroup",
        "-ipc-sandbox",
        "-merge-sync",
        "-mount-sandbox",
        "-network-sandbox",
        "-pid-sandbox",
        "-sandbox",
        "-usersandbox",
    ],
    REPO_ROOT / "portage" / "stage3" / "make.conf": [
        "-cgroup",
        "-gpg-keepalive",
        "-ipc-sandbox",
        "-merge-sync",
        "-mount-sandbox",
        "-network-sandbox",
        "-pid-sandbox",
        "-sandbox",
        "-usersandbox",
        "binpkg-signing",
    ],
    REPO_ROOT / "portage" / "install" / "make.conf": [
        "-merge-sync",
        "-preserve-libs",
    ],
}


def _extract_features(config_path: Path) -> list[str]:
    """Parse space-separated tokens from FEATURES="..." in a make.conf file."""
    content = config_path.read_text(encoding="utf-8")
    match = re.search(r'^FEATURES="([^"]*)"$', content, flags=re.MULTILINE)
    if match is None:
        raise AssertionError(f"Missing FEATURES declaration in {config_path}")
    return match.group(1).split()


class TestPortageMergeSyncConfig(unittest.TestCase):
    def test_build_make_conf_files_disable_merge_sync(self) -> None:
        for config_path, expected_flags in EXPECTED_BUILD_FEATURES.items():
            with self.subTest(config=config_path.relative_to(REPO_ROOT)):
                flags = _extract_features(config_path)
                self.assertIn("-merge-sync", flags)
                self.assertEqual(
                    flags,
                    sorted(flags),
                    f"FEATURES not sorted alphabetically in {config_path}",
                )
                for expected_flag in expected_flags:
                    self.assertIn(expected_flag, flags)


class TestInstallPreUnmountSync(unittest.TestCase):
    def setUp(self) -> None:
        self.script_text = INSTALL_SCRIPT.read_text(encoding="utf-8")

    def test_install_script_requires_sync_command(self) -> None:
        match = re.search(
            r"required_commands=\((.*?)\)",
            self.script_text,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match, "required_commands array not found")
        assert match is not None
        commands = re.findall(r'"([^"]+)"', match.group(1))
        self.assertIn("sync", commands)

    def test_install_script_finalizes_and_syncs_before_unmount(self) -> None:
        lines = [
            line.strip()
            for line in self.script_text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

        finalize_prefix = 'finalize_target_portage "${INSTALL_MOUNT_DIR}"'
        btrfs_sync_cmd = (
            'btrfs filesystem sync "${INSTALL_MOUNT_DIR}" 2> /dev/null || true'
        )
        unmount_cmd = 'managed_unmount_all "_active_install_mounts"'
        crypt_close_cmd = 'managed_cryptsetup close "root"'

        finalize_idx = next(
            (
                idx
                for idx, line in enumerate(lines)
                if line.startswith(finalize_prefix)
            ),
            None,
        )
        btrfs_sync_idx = next(
            (idx for idx, line in enumerate(lines) if line == btrfs_sync_cmd),
            None,
        )
        sync_idx = next(
            (idx for idx, line in enumerate(lines) if line == "sync"),
            None,
        )
        unmount_idx = next(
            (idx for idx, line in enumerate(lines) if line == unmount_cmd),
            None,
        )
        crypt_close_idx = next(
            (idx for idx, line in enumerate(lines) if line == crypt_close_cmd),
            None,
        )

        self.assertIsNotNone(finalize_idx, "finalize_target_portage not found")
        self.assertIsNotNone(btrfs_sync_idx, "btrfs filesystem sync not found")
        self.assertIsNotNone(sync_idx, "sync command not found")
        self.assertIsNotNone(unmount_idx, "managed_unmount_all not found")
        self.assertIsNotNone(
            crypt_close_idx, "managed_cryptsetup close not found"
        )

        assert finalize_idx is not None
        assert btrfs_sync_idx is not None
        assert sync_idx is not None
        assert unmount_idx is not None
        assert crypt_close_idx is not None

        self.assertLess(finalize_idx, btrfs_sync_idx)
        self.assertLess(btrfs_sync_idx, sync_idx)
        self.assertLess(sync_idx, unmount_idx)
        self.assertLess(unmount_idx, crypt_close_idx)

    def test_install_script_gates_cryptsetup_close_on_encrypt(self) -> None:
        unmount_marker = 'managed_unmount_all "_active_install_mounts"'
        unmount_pos = self.script_text.index(unmount_marker)
        tail = self.script_text[unmount_pos + len(unmount_marker) :]
        pattern = re.compile(
            r'if \(\( ENCRYPT \)\); then\n'
            r'    managed_cryptsetup close "root"\n'
            r'fi',
            flags=re.MULTILINE,
        )
        self.assertRegex(
            tail,
            pattern,
            'managed_cryptsetup close "root" must be gated by if (( ENCRYPT ))',
        )


if __name__ == "__main__":
    unittest.main()
