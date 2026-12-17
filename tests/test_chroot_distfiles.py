#!/usr/bin/env python3
"""Unit tests verifying /var/cache/distfiles is created for Portage chroots."""

from __future__ import annotations

import os
import re
import shutil
import stat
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
        chown_log = self.tmp / "chown.log"
        distfiles_dir = self.target_root / "var" / "cache" / "distfiles"
        portage_tmp = self.target_root / "var" / "tmp" / "portage"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
chown() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chown_log}"; }}
mknod() {{ :; }}
prepare_criu_chroot_filesystem "{self.target_root}"
prepare_criu_chroot_filesystem "{self.target_root}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(
            (self.target_root / "var" / "cache" / "binpkgs").is_dir()
        )
        self.assertTrue(distfiles_dir.is_dir())
        self.assertTrue(portage_tmp.is_dir())
        self.assertEqual(stat.S_IMODE(distfiles_dir.stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE(portage_tmp.stat().st_mode), 0o775)
        self.assertEqual(
            self._read_lines(chown_log),
            [
                f"250:250 {distfiles_dir}",
                f"250:250 {portage_tmp}",
                f"250:250 {distfiles_dir}",
                f"250:250 {portage_tmp}",
            ],
        )

    def test_prepare_chroot_filesystem_creates_distfiles_dir(self) -> None:
        chown_log = self.tmp / "chown.log"
        distfiles_dir = self.target_root / "var" / "cache" / "distfiles"
        portage_tmp = self.target_root / "var" / "tmp" / "portage"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
chown() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chown_log}"; }}
mknod() {{ :; }}
prepare_chroot_filesystem "{self.target_root}"
prepare_chroot_filesystem "{self.target_root}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(distfiles_dir.is_dir())
        self.assertTrue(portage_tmp.is_dir())
        self.assertEqual(stat.S_IMODE(distfiles_dir.stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE(portage_tmp.stat().st_mode), 0o775)
        self.assertEqual(
            stat.S_IMODE((self.target_root / "var" / "tmp").stat().st_mode),
            0o1777,
        )
        self.assertEqual(
            self._read_lines(chown_log),
            [
                f"250:250 {distfiles_dir}",
                f"250:250 {portage_tmp}",
                f"250:250 {distfiles_dir}",
                f"250:250 {portage_tmp}",
            ],
        )

    def test_configure_portage_creates_distfiles_dir(self) -> None:
        chown_log = self.tmp / "chown.log"
        distfiles_dir = self.target_root / "var" / "cache" / "distfiles"
        portage_tmp = self.target_root / "var" / "tmp" / "portage"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
chown() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chown_log}"; }}
configure_ebuild_repositories() {{ :; }}
chroot_run() {{ :; }}
gpg() {{ :; }}
gpgconf() {{ :; }}
configure_portage "{self.target_root}" \\
    "gentoo:default/linux/amd64/23.0" "stage3"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(distfiles_dir.is_dir())
        self.assertTrue(portage_tmp.is_dir())
        self.assertEqual(stat.S_IMODE(distfiles_dir.stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE(portage_tmp.stat().st_mode), 0o775)
        self.assertEqual(
            self._read_lines(chown_log),
            [f"250:250 {distfiles_dir}", f"250:250 {portage_tmp}"],
        )

    def _read_lines(self, path: Path) -> list[str]:
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def _prepare_isolated_workspace(self) -> Path:
        work = self.tmp / "work"
        (work / "lib").mkdir(parents=True)
        for name in ("common.sh", "build.sh"):
            shutil.copy2(REPO_ROOT / "lib" / name, work / "lib" / name)
        for name in ("config", "keys", "portage"):
            (work / name).symlink_to(REPO_ROOT / name)
        return work

    def test_create_nocow_directory_applies_chattr_on_empty_dirs(self) -> None:
        chattr_log = self.tmp / "chattr.log"
        new_dir = self.tmp / "new-empty"
        existing_dir = self.tmp / "existing-empty"
        existing_dir.mkdir()
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
chattr() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chattr_log}"; }}
create_nocow_directory "{new_dir}"
create_nocow_directory "{existing_dir}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(new_dir.is_dir())
        self.assertEqual(
            self._read_lines(chattr_log),
            [f"+C {new_dir}", f"+C {existing_dir}"],
        )

    def test_create_nocow_directory_skips_non_empty_dirs(self) -> None:
        chattr_log = self.tmp / "chattr.log"
        regular_dir = self.tmp / "non-empty"
        regular_dir.mkdir()
        (regular_dir / "pkg.gpkg.tar").write_text("data", encoding="utf-8")
        dotfile_dir = self.tmp / "dotfile-only"
        dotfile_dir.mkdir()
        (dotfile_dir / ".keep").write_text("", encoding="utf-8")
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
chattr() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chattr_log}"; }}
create_nocow_directory "{regular_dir}"
create_nocow_directory "{dotfile_dir}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(self._read_lines(chattr_log), [])

    def test_create_nocow_directory_ignores_chattr_failures(self) -> None:
        target_dir = self.tmp / "non-btrfs"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
chattr() {{
    echo "chattr: Operation not supported" >&2
    return 1
}}
create_nocow_directory "{target_dir}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertTrue(target_dir.is_dir())

    def test_prepare_criu_chroot_filesystem_sets_nocow_on_distfiles(
        self,
    ) -> None:
        chattr_log = self.tmp / "chattr.log"
        distfiles_dir = self.target_root / "var" / "cache" / "distfiles"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
chown() {{ :; }}
mknod() {{ :; }}
chattr() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chattr_log}"; }}
prepare_criu_chroot_filesystem "{self.target_root}"
: > "{distfiles_dir}/source.tar.xz"
prepare_criu_chroot_filesystem "{self.target_root}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            self._read_lines(chattr_log),
            [f"+C {distfiles_dir}"],
        )

    def test_prepare_chroot_filesystem_sets_nocow_on_distfiles(self) -> None:
        chattr_log = self.tmp / "chattr.log"
        distfiles_dir = self.target_root / "var" / "cache" / "distfiles"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
chown() {{ :; }}
mknod() {{ :; }}
chattr() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chattr_log}"; }}
prepare_chroot_filesystem "{self.target_root}"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            self._read_lines(chattr_log),
            [f"+C {distfiles_dir}"],
        )

    def test_configure_portage_sets_nocow_on_distfiles(self) -> None:
        chattr_log = self.tmp / "chattr.log"
        distfiles_dir = self.target_root / "var" / "cache" / "distfiles"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
chown() {{ :; }}
configure_ebuild_repositories() {{ :; }}
chroot_run() {{ :; }}
gpg() {{ :; }}
gpgconf() {{ :; }}
chattr() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chattr_log}"; }}
configure_portage "{self.target_root}" \\
    "gentoo:default/linux/amd64/23.0" "stage3"
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            self._read_lines(chattr_log),
            [f"+C {distfiles_dir}"],
        )

    def test_start_binary_packages_mount_sets_nocow_on_upper_and_work(
        self,
    ) -> None:
        work = self._prepare_isolated_workspace()
        chattr_log = self.tmp / "chattr.log"
        binpkgs_base = self.tmp / "host-binpkgs"
        lowerdir = binpkgs_base / "lower"
        upperdir = binpkgs_base / "upper"
        workdir = binpkgs_base / "work"
        mergeddir = binpkgs_base / "merged"
        proc_mounts = self.tmp / "mounts"
        proc_mounts.write_text(
            f"s3 {lowerdir} fuse.rclone ro 0 0\n",
            encoding="utf-8",
        )
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
BINPKGS_HOST_DIR="{binpkgs_base}"
source "{work}/lib/common.sh"
source "{work}/lib/build.sh"
_PROC_MOUNTS_FILE="{proc_mounts}"
s3_rclone() {{ :; }}
rclone() {{ :; }}
managed_unmount_all() {{
    declare -n _arr="${{1}}"
    _arr=()
}}
cleanup_binary_packages_dir() {{ :; }}
umount() {{ :; }}
chattr() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chattr_log}"; }}
start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
wait "${{_binpkg_refresh_pid}}" || true
unmount_binary_packages
: > "{upperdir}/Packages"
start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
wait "${{_binpkg_refresh_pid}}" || true
"""
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertTrue(upperdir.is_dir())
        self.assertTrue(workdir.is_dir())
        self.assertTrue(mergeddir.is_dir())
        self.assertFalse((work / "build" / "binpkgs").exists())
        self.assertEqual(
            self._read_lines(chattr_log),
            [
                f"+C {upperdir}",
                f"+C {workdir}",
                f"+C {workdir}",
            ],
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
