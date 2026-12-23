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

    def test_parse_chroot_segments_preserves_bang_and_rejects_unsafe(
        self,
    ) -> None:
        (self.target_root / "etc" / "portage").mkdir(parents=True)
        body = (
            "sleep 0.2 &\n"
            'bg_pid="${!}"\n'
            f'validate_chroot_path "{self.target_root}" '
            f'"{self.target_root}//etc///portage"\n'
            'after_bang="${!}"\n'
            'wait "${bg_pid}" || true\n'
            'if [[ "${after_bang}" != "${bg_pid}" ]]; then\n'
            '    echo "bang clobbered: ${bg_pid} -> ${after_bang}" >&2\n'
            "    exit 1\n"
            "fi\n"
            f'if validate_chroot_path "{self.target_root}" '
            f'"{self.target_root}/etc/../portage"; then\n'
            "    exit 1\n"
            "fi\n"
            f'if validate_chroot_path "{self.target_root}" '
            f'"{self.target_root}///"; then\n'
            "    exit 1\n"
            "fi\n"
        )
        res = self._run_strict_norc(body)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_portage_config_tree_multi_iteration_symlink_loop(self) -> None:
        src_dir = self.tmp / "portage-multi-loop"
        (src_dir / "sub").mkdir(parents=True)
        (src_dir / "sub" / "a").symlink_to("b")
        (src_dir / "sub" / "b").symlink_to("a")
        dst_dir = self.target_root / "etc" / "portage"

        res = self._run_strict_norc(
            f'_install_portage_config_tree "{self.target_root}" '
            f'"{src_dir}" "{dst_dir}"\n'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue((dst_dir / "sub").is_dir())

    def test_portage_config_tree_multi_iteration_file_find_eacces(
        self,
    ) -> None:
        src_dir = self.tmp / "portage-multi-eacces"
        (src_dir / "package.use").mkdir(parents=True)
        (src_dir / "package.use" / "00-ok").write_text(
            "sys-apps/foo bar\n", encoding="utf-8"
        )
        dst_dir = self.target_root / "etc" / "portage"

        mock_bin = self.tmp / "mock-bin"
        mock_bin.mkdir(mode=0o700)
        real_find = shutil.which("find")
        self.assertIsNotNone(real_find)
        write_mock_executable(
            mock_bin,
            "find",
            'if [[ " $* " == *" -type f "* ]]; then\n'
            "    printf './package.use/00-ok\\0'\n"
            '    echo "find: Permission denied" >&2\n'
            "    exit 1\n"
            "fi\n"
            f'exec "{real_find}" "$@"',
        )

        res = self._run_strict_norc(
            f'_install_portage_config_tree "{self.target_root}" '
            f'"{src_dir}" "{dst_dir}"\n',
            mock_bin=mock_bin,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Permission denied", res.stderr)
        self.assertTrue((dst_dir / "package.use" / "00-ok").is_file())

    def test_chroot_validate_tree_multi_iteration_eacces(self) -> None:
        boot_dir = self.target_root / "boot"
        boot_dir.mkdir(parents=True)
        (boot_dir / "vmlinuz").write_text("kernel\n", encoding="utf-8")
        valid_link = boot_dir / "current"
        valid_link.symlink_to("vmlinuz")

        mock_bin = self.tmp / "mock-bin"
        mock_bin.mkdir(mode=0o700)
        write_mock_executable(
            mock_bin,
            "find",
            f"printf '%s\\0' \"{valid_link}\"\n"
            'echo "find: Permission denied" >&2\n'
            "exit 1",
        )

        res = self._run_strict_norc(
            f'chroot_validate_tree "{self.target_root}" "{boot_dir}"\n',
            mock_bin=mock_bin,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Permission denied", res.stderr)

    def test_install_portage_gpg_key_multi_iteration_eacces_cleans_up(
        self,
    ) -> None:
        key_dir = self.tmp / "gen-key-multi"
        self._gpg_dirs.append(key_dir)
        keypair = generate_gpg_keypair(
            key_dir,
            "Test Signer Multi <signer-multi@example.invalid>",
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
            'if [[ "${1:-}" == */private-keys-v1.d ]]; then\n'
            f'    first="$("{real_find}" "${{1}}" -mindepth 1 -maxdepth 1 '
            '-type f -print -quit)"\n'
            '    if [[ -n "${first}" ]]; then\n'
            '        printf \'%s\\0\' "${first}"\n'
            "    fi\n"
            '    echo "find: \'${1}\': Permission denied" >&2\n'
            "    exit 1\n"
            "fi\n"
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
        priv_dst = (
            self.target_root
            / "var"
            / "lib"
            / "portage"
            / "gnupg-sign"
            / "private-keys-v1.d"
        )
        self.assertTrue(any(priv_dst.glob("*.key")))
        self.assertEqual(list(self.tmp.glob("fluffy-portage-sign.*")), [])


if __name__ == "__main__":
    unittest.main()
