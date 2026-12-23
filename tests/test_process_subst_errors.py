#!/usr/bin/env python3
"""Regression tests for fail-closed process-substitution find helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        bash_prelude,
        generate_gpg_keypair,
        kill_gpg,
        write_mock_executable,
    )
except ModuleNotFoundError:
    from helpers import (
        bash_prelude,
        generate_gpg_keypair,
        kill_gpg,
        write_mock_executable,
    )


class TestProcessSubstErrors(unittest.TestCase):
    """Verify chroot find helpers fail closed on process substitution errors."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fluffy-procsubst-test-"))
        self.target_root = self.tmp / "target"
        self.target_root.mkdir(mode=0o700)
        self._chmod_restore: list[Path] = []
        self._gpg_dirs: list[Path] = []

    def tearDown(self) -> None:
        for path in self._chmod_restore:
            if path.exists():
                path.chmod(0o700)
        for gpg_dir in self._gpg_dirs:
            kill_gpg(gpg_dir)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_strict_norc(
        self,
        body: str,
        *,
        include_build: bool = False,
        mock_bin: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        script = bash_prelude(
            strict=True,
            ifs=True,
            include_build=include_build,
        ) + body
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env.pop("GNUPGHOME", None)
        if mock_bin is not None:
            env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", "--norc", "-euo", "pipefail", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def test_portage_config_tree_rejects_dangling_symlink(self) -> None:
        src_dir = self.tmp / "portage-src"
        (src_dir / "package.mask").mkdir(parents=True)
        (src_dir / "package.mask" / "overlays").symlink_to(
            self.tmp / "nonexistent-target"
        )
        dst_dir = self.target_root / "etc" / "portage"

        res = self._run_strict_norc(
            f'_install_portage_config_tree "{self.target_root}" '
            f'"{src_dir}" "{dst_dir}"\n'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Dangling Portage config symlink", res.stderr)

    def test_portage_config_tree_rejects_symlink_loop(self) -> None:
        src_dir = self.tmp / "portage-loop"
        src_dir.mkdir()
        (src_dir / "a").symlink_to("b")
        (src_dir / "b").symlink_to("a")
        dst_dir = self.target_root / "etc" / "portage"

        res = self._run_strict_norc(
            f'_install_portage_config_tree "{self.target_root}" '
            f'"{src_dir}" "{dst_dir}"\n'
        )
        self.assertNotEqual(res.returncode, 0)

    def test_portage_config_tree_rejects_missing_src_dir(self) -> None:
        missing_src = self.tmp / "does-not-exist"
        dst_dir = self.target_root / "etc" / "portage"

        res = self._run_strict_norc(
            f'_install_portage_config_tree "{self.target_root}" '
            f'"{missing_src}" "{dst_dir}"\n'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Portage configuration directory not found", res.stderr)
        self.assertFalse(dst_dir.exists())

    def test_portage_config_tree_copies_valid_symlink(self) -> None:
        real_file = self.tmp / "shared-mask"
        real_file.write_text("*/*::guru\n", encoding="utf-8")
        src_dir = self.tmp / "portage-valid"
        (src_dir / "package.mask").mkdir(parents=True)
        (src_dir / "package.mask" / "overlays").symlink_to(real_file)
        dst_dir = self.target_root / "etc" / "portage"

        res = self._run_strict_norc(
            f'_install_portage_config_tree "{self.target_root}" '
            f'"{src_dir}" "{dst_dir}"\n'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        installed = dst_dir / "package.mask" / "overlays"
        self.assertTrue(installed.is_file())
        self.assertFalse(installed.is_symlink())
        self.assertEqual(
            installed.read_text(encoding="utf-8"),
            "*/*::guru\n",
        )

    def test_chroot_validate_tree_fails_closed_on_eacces(self) -> None:
        boot_dir = self.target_root / "boot"
        secret_dir = boot_dir / "unreadable"
        secret_dir.mkdir(parents=True)
        mock_bin: Path | None = None
        if os.geteuid() != 0:
            secret_dir.chmod(0o000)
            self._chmod_restore.append(secret_dir)
        else:
            mock_bin = self.tmp / "mock-bin"
            mock_bin.mkdir(mode=0o700)
            write_mock_executable(
                mock_bin,
                "find",
                'echo "find: Permission denied" >&2\nexit 1',
            )

        res = self._run_strict_norc(
            f'chroot_validate_tree "{self.target_root}" "{boot_dir}"\n',
            mock_bin=mock_bin,
        )
        self.assertNotEqual(res.returncode, 0)

    def test_install_portage_gpg_key_fails_on_eacces_and_cleans_up(
        self,
    ) -> None:
        key_dir = self.tmp / "gen-key"
        self._gpg_dirs.append(key_dir)
        keypair = generate_gpg_keypair(
            key_dir,
            "Test Signer <signer@example.invalid>",
            export_secret=True,
            kill_agent=True,
        )
        self.assertIsNotNone(keypair.secret_key)
        assert keypair.secret_key is not None

        (self.target_root / "etc" / "portage").mkdir(parents=True)
        (self.target_root / "etc" / "portage" / "make.conf").write_text(
            "# test\n", encoding="utf-8"
        )
        mock_bin = self.tmp / "mock-bin"
        mock_bin.mkdir(mode=0o700)
        real_find = shutil.which("find")
        self.assertIsNotNone(real_find)
        write_mock_executable(
            mock_bin,
            "find",
            f'if [[ "${{1:-}}" == */private-keys-v1.d ]]; then\n'
            f'    echo "find: \'${{1}}\': Permission denied" >&2\n'
            f"    exit 1\n"
            f"fi\n"
            f'exec "{real_find}" "$@"',
        )

        body = (
            "mount() { :; }\n"
            f'install_portage_gpg_key "{self.target_root}"\n'
        )
        res = self._run_strict_norc(
            body,
            include_build=True,
            mock_bin=mock_bin,
            extra_env={"SIGNING_KEY": keypair.secret_key},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Permission denied", res.stderr)
        self.assertEqual(list(self.tmp.glob("fluffy-portage-sign.*")), [])


if __name__ == "__main__":
    unittest.main()
