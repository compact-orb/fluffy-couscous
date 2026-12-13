#!/usr/bin/env python3
"""Unit tests verifying /var/cache/distfiles is created for Portage chroots."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestChrootDistfilesDirectory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="chroot-distfiles-test-"))
        self.target_root = self.tmp / "rootfs"
        self.target_root.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bash(self, script: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def test_prepare_criu_chroot_filesystem_creates_distfiles_dir(
        self,
    ) -> None:
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
mknod() {{ :; }}
prepare_criu_chroot_filesystem "{self.target_root}"
prepare_criu_chroot_filesystem "{self.target_root}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(
            (self.target_root / "var" / "cache" / "binpkgs").is_dir()
        )
        self.assertTrue(
            (self.target_root / "var" / "cache" / "distfiles").is_dir()
        )

    def test_mount_chroot_filesystems_creates_distfiles_dir(self) -> None:
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
managed_mount() {{ :; }}
mount() {{ :; }}
mount_chroot_filesystems "{self.target_root}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(
            (self.target_root / "var" / "cache" / "distfiles").is_dir()
        )

    def test_configure_portage_creates_distfiles_dir(self) -> None:
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
configure_ebuild_repositories() {{ :; }}
chroot_run() {{ :; }}
gpg() {{ :; }}
gpgconf() {{ :; }}
configure_portage "{self.target_root}" \\
    "gentoo:default/linux/amd64/23.0" "stage3"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(
            (self.target_root / "var" / "cache" / "distfiles").is_dir()
        )

    def test_publish_stage_archive_keeps_var_cache_excluded(self) -> None:
        text = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        match = re.search(
            r"^publish_stage_archive\(\) \{.*?^\}",
            text,
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match)
        self.assertIn('--exclude="./var/cache/*"', match.group(0))


if __name__ == "__main__":
    unittest.main()
