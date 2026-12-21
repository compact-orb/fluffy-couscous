#!/usr/bin/env python3
"""Regression tests for chroot root containment and no-follow operations."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        REPO_ROOT,
        bash_prelude,
        run_bash,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
        run_bash,
    )


class TestChrootRootContainment(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fluffy-contain-test-"))
        self.target_root = self.tmp / "target"
        self.host_outside = self.tmp / "outside"
        self.esp_dest = self.tmp / "esp"
        self.target_root.mkdir()
        self.host_outside.mkdir()
        self.esp_dest.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bash(
        self,
        body: str,
        *,
        source_build: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        script = (
            bash_prelude(strict=True, include_build=source_build)
            + body
        )
        return run_bash(script, strict=False, extra_env=extra_env)

    def test_case1_prepare_criu_blocks_run_lock_and_dev_shm_symlinks(
        self,
    ) -> None:
        for rel_path in ("run/lock", "dev/shm"):
            with self.subTest(rel_path=rel_path):
                root = self.tmp / f"root-{rel_path.replace('/', '-')}"
                (root / Path(rel_path).parent).mkdir(parents=True)
                canary_dir = (
                    self.host_outside
                    / f"canary-{rel_path.replace('/', '-')}"
                )
                canary_dir.mkdir()
                canary_dir.chmod(0o700)
                (root / rel_path).symlink_to(canary_dir)

                res = self._run_bash(
                    f'prepare_criu_chroot_filesystem "{root}"\n',
                    source_build=True,
                )
                self.assertNotEqual(res.returncode, 0)
                mode = stat.S_IMODE(canary_dir.stat().st_mode)
                self.assertEqual(mode, 0o700)

    def test_case2_chroot_run_criu_blocks_cmd_file_symlink(self) -> None:
        (self.target_root / "var" / "tmp").mkdir(parents=True)
        canary_cmd = self.host_outside / "canary-cmd-file"
        canary_cmd.write_text("INERT_ORIGINAL_CMD_CANARY\n", encoding="utf-8")
        canary_cmd.chmod(0o600)
        (
            self.target_root / "var" / "tmp" / ".fluffy-chroot-cmd.sh"
        ).symlink_to(canary_cmd)

        res = self._run_bash(
            f"""
prepare_criu_chroot_filesystem() {{ :; }}
chroot_run_criu "{self.target_root}" "true"
""",
            source_build=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(
            canary_cmd.read_text(encoding="utf-8"),
            "INERT_ORIGINAL_CMD_CANARY\n",
        )
        mode = stat.S_IMODE(canary_cmd.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_case3_generate_target_fstab_blocks_leaf_and_parent_symlinks(
        self,
    ) -> None:
        # Leaf symlink at etc/fstab
        (self.target_root / "etc").mkdir()
        canary_fstab = self.host_outside / "canary-fstab-file"
        canary_fstab.write_text(
            "INERT_ORIGINAL_FSTAB_CANARY\n", encoding="utf-8"
        )
        (self.target_root / "etc" / "fstab").symlink_to(canary_fstab)

        res = self._run_bash(
            f'generate_target_fstab "{self.target_root}"'
            ' "1111-2222" "3333-4444" 0\n'
        )
        self.assertNotEqual(res.returncode, 0)
        content = canary_fstab.read_text(encoding="utf-8")
        self.assertEqual(content, "INERT_ORIGINAL_FSTAB_CANARY\n")
        self.assertNotIn("UUID=1111-2222", content)

        # Parent symlink at etc -> outside dir
        root2 = self.tmp / "target-parent-symlink"
        root2.mkdir()
        outside_etc = self.host_outside / "outside-etc"
        outside_etc.mkdir()
        (root2 / "etc").symlink_to(outside_etc)

        res2 = self._run_bash(
            f'generate_target_fstab "{root2}" "1111-2222" "3333-4444" 0\n'
        )
        self.assertNotEqual(res2.returncode, 0)
        self.assertFalse((outside_etc / "fstab").exists())

    def test_case4_recursive_copy_and_tree_validation_block_boot_leak(
        self,
    ) -> None:
        (self.target_root / "boot").mkdir()
        canary_secret = self.host_outside / "canary-host-secret.txt"
        canary_secret.write_text("INERT_HOST_FILE_MARKER\n", encoding="utf-8")
        (self.target_root / "boot" / "canary-leak.txt").symlink_to(
            canary_secret
        )

        # Direct recursive_copy must not dereference into a regular file.
        res = self._run_bash(
            f'recursive_copy "{self.target_root}/boot/." "{self.esp_dest}"\n'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        copied = self.esp_dest / "canary-leak.txt"
        self.assertTrue(copied.is_symlink())
        self.assertFalse(copied.is_file() and not copied.is_symlink())

        # chroot_validate_tree must reject escaping symlinks in /boot.
        res_validate = self._run_bash(
            f'chroot_validate_tree "{self.target_root}"'
            f' "{self.target_root}/boot"\n'
        )
        self.assertNotEqual(res_validate.returncode, 0)
        self.assertIn("Refusing symlink escaping chroot", res_validate.stderr)

    def test_install_secureboot_cert_blocks_symlinks_and_writes_legit(
        self,
    ) -> None:
        (self.target_root / "boot").mkdir()
        canary_cert = self.host_outside / "canary-cert.der"
        canary_cert.write_text("INERT_CERT_CANARY\n", encoding="utf-8")
        (
            self.target_root / "boot" / "Secure Boot Certificate.der"
        ).symlink_to(canary_cert)

        res_bad = self._run_bash(
            f'install_secureboot_cert "{self.target_root}"\n'
        )
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertEqual(
            canary_cert.read_text(encoding="utf-8"), "INERT_CERT_CANARY\n"
        )

        # Legitimate destination works and has 0644 permissions.
        legit_root = self.tmp / "legit-sb"
        legit_root.mkdir()
        res_ok = self._run_bash(f'install_secureboot_cert "{legit_root}"\n')
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)
        out_cert = legit_root / "boot" / "Secure Boot Certificate.der"
        self.assertTrue(out_cert.is_file() and not out_cert.is_symlink())
        self.assertGreater(out_cert.stat().st_size, 0)
        self.assertEqual(stat.S_IMODE(out_cert.stat().st_mode), 0o644)

    def test_finalize_target_portage_blocks_make_conf_symlink(self) -> None:
        (self.target_root / "etc" / "portage").mkdir(parents=True)
        canary_make = self.host_outside / "canary-make.conf"
        canary_make.write_text("INERT_MAKE_CONF_CANARY\n", encoding="utf-8")
        (self.target_root / "etc" / "portage" / "make.conf").symlink_to(
            canary_make
        )

        res = self._run_bash(
            f"""
remove_portage_configuration() {{ :; }}
configure_portage_profile() {{ :; }}
unmount_repos() {{ :; }}
persist_ebuild_repositories() {{ :; }}
finalize_target_portage "{self.target_root}" "gentoo:default/linux/amd64"
"""
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(
            canary_make.read_text(encoding="utf-8"),
            "INERT_MAKE_CONF_CANARY\n",
        )

    def test_chroot_helpers_legitimate_writes_and_relative_symlinks(
        self,
    ) -> None:
        res = self._run_bash(
            f"""
chroot_create_directory "{self.target_root}" "{self.target_root}/etc/xdg"
chroot_create_file "{self.target_root}" \
    "{self.target_root}/etc/xdg/monitors.xml" "<monitors/>"
chroot_create_file "{self.target_root}" \
    "{self.target_root}/etc/secret.env" "KEY=VAL" "0600"
chroot_create_empty_file "{self.target_root}" \
    "{self.target_root}/etc/machine-id"
chroot_chmod "{self.target_root}" 0750 "{self.target_root}/etc/xdg"
"""
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        monitors = self.target_root / "etc" / "xdg" / "monitors.xml"
        secret = self.target_root / "etc" / "secret.env"
        machine_id = self.target_root / "etc" / "machine-id"
        self.assertEqual(
            monitors.read_text(encoding="utf-8"), "<monitors/>\n"
        )
        self.assertEqual(stat.S_IMODE(monitors.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)
        self.assertEqual(machine_id.read_text(encoding="utf-8"), "")
        self.assertEqual(
            stat.S_IMODE((self.target_root / "etc" / "xdg").stat().st_mode),
            0o750,
        )

        # Legitimate relative symlink staying inside target_root is accepted
        # by chroot_validate_tree and validate_chroot_read_path.
        boot_dir = self.target_root / "boot"
        boot_dir.mkdir()
        (boot_dir / "vmlinuz").write_text("kernel", encoding="utf-8")
        (boot_dir / "vmlinuz-current").symlink_to("vmlinuz")

        res_rel = self._run_bash(
            f"""
chroot_validate_tree "{self.target_root}" "{boot_dir}"
validate_chroot_read_path "{self.target_root}" "{boot_dir}/vmlinuz-current"
"""
        )
        self.assertEqual(res_rel.returncode, 0, msg=res_rel.stderr)

    def test_validate_chroot_path_rejects_dotdot_and_outside_paths(
        self,
    ) -> None:
        res_dotdot = self._run_bash(
            f'validate_chroot_path "{self.target_root}"'
            f' "{self.target_root}/etc/../outside"\n'
        )
        self.assertNotEqual(res_dotdot.returncode, 0)

        res_outside = self._run_bash(
            f'validate_chroot_path "{self.target_root}"'
            f' "{self.host_outside}/file"\n'
        )
        self.assertNotEqual(res_outside.returncode, 0)

    def test_validate_chroot_path_rejects_newline_symlink_and_preserves_canary(
        self,
    ) -> None:
        entries_dir = self.target_root / "boot" / "loader" / "entries"
        entries_dir.mkdir(parents=True)
        canary = self.host_outside / "host-canary.conf"
        canary.write_text("linux /boot/vmlinuz\n", encoding="utf-8")
        symlink_path = entries_dir / "a\nb.conf"
        symlink_path.symlink_to(canary)

        res = self._run_bash(
            f"""
symlink_name=$'a\\nb.conf'
entry_link="{entries_dir}/${{symlink_name}}"
if validate_chroot_path "{self.target_root}" "${{entry_link}}"; then
    sed --in-place 's| /boot/| /|g' "${{entry_link}}"
    exit 42
fi
"""
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(
            canary.read_text(encoding="utf-8"),
            "linux /boot/vmlinuz\n",
        )

    def test_validate_chroot_path_rejects_newline_and_cr_paths(self) -> None:
        cases = (
            ("newline_regular", f'"{self.target_root}/boot/a"$\'\\n\'"b.conf"'),
            (
                "newline_dotdot",
                f'"{self.target_root}/a"$\'\\n\'"/../../outside"',
            ),
            ("cr_regular", f'"{self.target_root}/boot/a"$\'\\r\'"b.conf"'),
        )
        for name, bash_expr in cases:
            with self.subTest(case=name):
                res = self._run_bash(
                    f'validate_chroot_path "{self.target_root}" {bash_expr}\n'
                )
                self.assertNotEqual(res.returncode, 0)

        res_root_nl = self._run_bash(
            f'validate_chroot_path "{self.target_root}"$\'\\n\'"x"'
            f' "{self.target_root}/boot/file"\n'
        )
        self.assertNotEqual(res_root_nl.returncode, 0)

    def test_validate_chroot_read_path_rejects_newline_and_cr(self) -> None:
        boot_dir = self.target_root / "boot"
        boot_dir.mkdir()
        (boot_dir / "a\nb.efi").write_text("efi\n", encoding="utf-8")
        (boot_dir / "a\rb.efi").write_text("efi\n", encoding="utf-8")
        (boot_dir / "ok.efi").write_text("efi\n", encoding="utf-8")

        cases = (
            (
                "newline_path",
                f'"{self.target_root}"',
                f'"{boot_dir}/a"$\'\\n\'"b.efi"',
            ),
            (
                "cr_path",
                f'"{self.target_root}"',
                f'"{boot_dir}/a"$\'\\r\'"b.efi"',
            ),
            (
                "newline_root",
                f'"{self.target_root}"$\'\\n\'"x"',
                f'"{boot_dir}/ok.efi"',
            ),
            (
                "cr_root",
                f'"{self.target_root}"$\'\\r\'"x"',
                f'"{boot_dir}/ok.efi"',
            ),
        )
        for name, root_expr, path_expr in cases:
            with self.subTest(case=name):
                res = self._run_bash(
                    f"validate_chroot_read_path {root_expr} {path_expr}\n"
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(
                    "Refusing chroot path with newline or carriage return",
                    res.stderr,
                )

    def test_chroot_create_directory_rejects_newline_and_cr(self) -> None:
        cases = (
            ("newline", f'"{self.target_root}/dir_a"$\'\\n\'"/sub"'),
            ("cr", f'"{self.target_root}/dir_b"$\'\\r\'"/sub"'),
        )
        for name, bash_expr in cases:
            with self.subTest(case=name):
                res = self._run_bash(
                    f'chroot_create_directory "{self.target_root}"'
                    f" {bash_expr}\n"
                )
                self.assertNotEqual(res.returncode, 0)
        self.assertEqual(list(self.target_root.iterdir()), [])

    def test_chroot_path_helpers_allow_spaces_dots_and_repeated_slashes(
        self,
    ) -> None:
        res = self._run_bash(
            f"""
chroot_create_directory "{self.target_root}" \
    "{self.target_root}//boot///loader/entries/dir with spaces"
validate_chroot_path "{self.target_root}" \
    "{self.target_root}//boot//loader/entries/linux-6.12.conf"
validate_chroot_path "{self.target_root}" \
    "{self.target_root}/boot/loader/entries/..not-dotdot.conf"
"""
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        created = (
            self.target_root
            / "boot"
            / "loader"
            / "entries"
            / "dir with spaces"
        )
        self.assertTrue(created.is_dir())

    def test_build_install_rejects_symlink_and_non_regular_loader_entries(
        self,
    ) -> None:
        build_install = (
            REPO_ROOT / "bin" / "build-install.sh"
        ).read_text(encoding="utf-8")
        self.assertIn('if [[ -L "${entry_conf}" ]]; then', build_install)
        self.assertIn('if [[ ! -f "${entry_conf}" ]]; then', build_install)
        self.assertLess(
            build_install.index('if [[ ! -f "${entry_conf}" ]]; then'),
            build_install.index("sed --in-place 's| /boot/| /|g'"),
        )

    def test_configure_portage_overlay_masks_rejects_symlinks(self) -> None:
        (self.target_root / "etc" / "portage" / "package.mask").mkdir(
            parents=True
        )
        canary_mask = self.host_outside / "canary-mask"
        canary_mask.write_text("CANARY_UNMODIFIED\n", encoding="utf-8")
        (
            self.target_root / "etc" / "portage" / "package.mask" / "overlays"
        ).symlink_to(canary_mask)

        res = self._run_bash(
            f'configure_portage_overlay_masks "{self.target_root}"\n'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(
            canary_mask.read_text(encoding="utf-8"), "CANARY_UNMODIFIED\n"
        )

    def test_install_secureboot_keys_rejects_dir_and_make_conf_symlinks(
        self,
    ) -> None:
        # Case A: both key dir and make.conf are symlinks to host paths.
        host_sb_dir = self.host_outside / "host_sb_dir"
        host_sb_dir.mkdir()
        canary_make = self.host_outside / "canary-sb-make.conf"
        canary_make.write_text("CANARY_UNMODIFIED\n", encoding="utf-8")

        (self.target_root / "var" / "lib" / "portage").mkdir(parents=True)
        (
            self.target_root / "var" / "lib" / "portage" / "secureboot"
        ).symlink_to(host_sb_dir)
        (self.target_root / "etc" / "portage").mkdir(parents=True)
        (self.target_root / "etc" / "portage" / "make.conf").symlink_to(
            canary_make
        )

        res = self._run_bash(
            f'managed_mount() {{ :; }}\n'
            f'install_secureboot_keys "{self.target_root}"\n',
            source_build=True,
            extra_env={"SECUREBOOT_KEY": "INERT_DUMMY_KEY_MARKER"},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(list(host_sb_dir.iterdir()), [])
        self.assertEqual(
            canary_make.read_text(encoding="utf-8"), "CANARY_UNMODIFIED\n"
        )

        # Case B: key dir is legitimate, only make.conf is a symlink ->
        # must abort before writing db.key to disk.
        root2 = self.tmp / "target-sb-make-symlink"
        (root2 / "etc" / "portage").mkdir(parents=True)
        (root2 / "etc" / "portage" / "make.conf").symlink_to(canary_make)

        res2 = self._run_bash(
            f'managed_mount() {{ :; }}\n'
            f'install_secureboot_keys "{root2}"\n',
            source_build=True,
            extra_env={"SECUREBOOT_KEY": "INERT_DUMMY_KEY_MARKER"},
        )
        self.assertNotEqual(res2.returncode, 0)
        sb_key = root2 / "var" / "lib" / "portage" / "secureboot" / "db.key"
        self.assertFalse(sb_key.exists())
        self.assertEqual(
            canary_make.read_text(encoding="utf-8"), "CANARY_UNMODIFIED\n"
        )

    def test_install_portage_gpg_key_rejects_symlinks(self) -> None:
        # Intermediate symlink at var/lib/portage
        host_portage_lib = self.host_outside / "host-var-lib-portage"
        host_portage_lib.mkdir()
        (self.target_root / "var" / "lib").mkdir(parents=True)
        (self.target_root / "var" / "lib" / "portage").symlink_to(
            host_portage_lib
        )

        res = self._run_bash(
            f"""
import_signing_key() {{ _signing_key_fingerprint="DEADBEEF"; }}
managed_mount() {{ :; }}
install_portage_gpg_key "{self.target_root}"
""",
            source_build=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(list(host_portage_lib.iterdir()), [])

        # Symlinked make.conf must abort before importing/mounting keys.
        root2 = self.tmp / "target-gpg-make-symlink"
        (root2 / "etc" / "portage").mkdir(parents=True)
        canary_make = self.host_outside / "canary-gpg-make.conf"
        canary_make.write_text("CANARY_UNMODIFIED\n", encoding="utf-8")
        (root2 / "etc" / "portage" / "make.conf").symlink_to(canary_make)

        res2 = self._run_bash(
            f"""
import_signing_key() {{ _signing_key_fingerprint="DEADBEEF"; }}
managed_mount() {{ :; }}
install_portage_gpg_key "{root2}"
""",
            source_build=True,
        )
        self.assertNotEqual(res2.returncode, 0)
        self.assertEqual(
            canary_make.read_text(encoding="utf-8"), "CANARY_UNMODIFIED\n"
        )
        self.assertFalse(
            (root2 / "var" / "lib" / "portage" / "gnupg-sign").exists()
        )

    def test_remove_portage_configuration_rejects_intermediate_symlink(
        self,
    ) -> None:
        host_etc = self.host_outside / "host_etc"
        (host_etc / "portage").mkdir(parents=True)
        canary_del = host_etc / "portage" / "host_canary_delete.txt"
        canary_del.write_text("CANARY_KEEP\n", encoding="utf-8")
        (self.target_root / "etc").symlink_to(host_etc)

        res = self._run_bash(
            f'remove_portage_configuration "{self.target_root}"\n'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(canary_del.is_file())
        self.assertEqual(
            canary_del.read_text(encoding="utf-8"), "CANARY_KEEP\n"
        )

    def test_mount_repos_rejects_symlink_mountpoint(self) -> None:
        host_repo_dst = self.host_outside / "host-repo-dst"
        host_repo_dst.mkdir()
        (self.target_root / "var" / "db" / "repos").mkdir(parents=True)
        (self.target_root / "var" / "db" / "repos" / "gentoo").symlink_to(
            host_repo_dst
        )
        mount_marker = self.tmp / "mount-called"

        res = self._run_bash(
            f"""
load_ebuild_repositories() {{
    _repo_entries=("gentoo https://example.invalid")
}}
managed_mount() {{ touch "{mount_marker}"; }}
mount_repos "{self.target_root}"
"""
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(mount_marker.exists())

    def test_finish_binary_packages_mount_rejects_symlink(self) -> None:
        host_binpkgs = self.host_outside / "host-binpkgs"
        host_binpkgs.mkdir()
        (self.target_root / "var" / "cache").mkdir(parents=True)
        (self.target_root / "var" / "cache" / "binpkgs").symlink_to(
            host_binpkgs
        )
        mount_marker = self.tmp / "binpkg-mount-called"

        res = self._run_bash(
            f"""
managed_mount() {{ touch "{mount_marker}"; }}
finish_binary_packages_mount "{self.target_root}"
""",
            source_build=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(mount_marker.exists())

    def test_persist_ebuild_repository_rejects_symlinks(self) -> None:
        src_repos = self.tmp / "src-repos"
        (src_repos / "gentoo").mkdir(parents=True)
        (src_repos / "gentoo" / "marker.txt").write_text(
            "repo-data\n", encoding="utf-8"
        )
        host_repo_target = self.host_outside / "host-persist-target"
        host_repo_target.mkdir()
        (self.target_root / "var" / "db" / "repos").mkdir(parents=True)
        (self.target_root / "var" / "db" / "repos" / "gentoo").symlink_to(
            host_repo_target
        )

        for mode in ("move", "copy-reflink", "copy-tar"):
            with self.subTest(mode=mode):
                res = self._run_bash(
                    f"""
chown() {{ :; }}
_persist_ebuild_repository "gentoo" "{src_repos}" \
    "{self.target_root}/var/db/repos" "{mode}" "{self.target_root}"
"""
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(list(host_repo_target.iterdir()), [])

    def test_chroot_remove_unlinks_leaf_symlink_and_blocks_intermediate(
        self,
    ) -> None:
        # Leaf symlink is unlinked without touching its host target.
        (self.target_root / "etc").mkdir()
        canary_file = self.host_outside / "canary-remove-target.txt"
        canary_file.write_text("KEEP_ME\n", encoding="utf-8")
        leaf_link = self.target_root / "etc" / "hostname"
        leaf_link.symlink_to(canary_file)

        res_leaf = self._run_bash(
            f'chroot_remove "{self.target_root}" "{leaf_link}"\n'
        )
        self.assertEqual(res_leaf.returncode, 0, msg=res_leaf.stderr)
        self.assertFalse(leaf_link.exists() or leaf_link.is_symlink())
        self.assertTrue(canary_file.is_file())
        self.assertEqual(canary_file.read_text(encoding="utf-8"), "KEEP_ME\n")

        # Missing target is a no-op returning 0.
        res_missing = self._run_bash(
            f'chroot_remove "{self.target_root}"'
            f' "{self.target_root}/etc/nonexistent"\n'
        )
        self.assertEqual(res_missing.returncode, 0, msg=res_missing.stderr)

        # Intermediate symlink is rejected without modifying host directory.
        host_ssh = self.host_outside / "host-ssh"
        host_ssh.mkdir()
        canary_key = host_ssh / "ssh_host_ed25519_key"
        canary_key.write_text("HOST_SSH_KEY\n", encoding="utf-8")
        (self.target_root / "etc" / "ssh").symlink_to(host_ssh)

        res_inter = self._run_bash(
            f'chroot_remove "{self.target_root}"'
            f' "{self.target_root}/etc/ssh/ssh_host_ed25519_key"\n'
        )
        self.assertNotEqual(res_inter.returncode, 0)
        self.assertTrue(canary_key.is_file())
        self.assertEqual(
            canary_key.read_text(encoding="utf-8"), "HOST_SSH_KEY\n"
        )

    def test_chroot_append_and_symlink_helpers(self) -> None:
        (self.target_root / "etc" / "portage").mkdir(parents=True)
        make_conf = self.target_root / "etc" / "portage" / "make.conf"
        make_conf.write_text("# initial\n", encoding="utf-8")
        make_conf.chmod(0o640)

        res = self._run_bash(
            f"""
chroot_append_file "{self.target_root}" "{make_conf}" 'KEY="VAL"'
chroot_create_symlink "{self.target_root}" "/dev/null" \
    "{self.target_root}/etc/portage/masked"
"""
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(
            make_conf.read_text(encoding="utf-8"), '# initial\nKEY="VAL"\n'
        )
        self.assertEqual(stat.S_IMODE(make_conf.stat().st_mode), 0o640)
        masked_link = self.target_root / "etc" / "portage" / "masked"
        self.assertTrue(masked_link.is_symlink())
        self.assertEqual(os.readlink(masked_link), "/dev/null")

    def test_shell_scripts_pass_bash_syntax_check(self) -> None:
        scripts = [
            REPO_ROOT / "lib" / "common.sh",
            REPO_ROOT / "lib" / "build.sh",
            REPO_ROOT / "bin" / "bootstrap.sh",
            REPO_ROOT / "bin" / "build-install.sh",
            REPO_ROOT / "bin" / "build-gce.sh",
            REPO_ROOT / "bin" / "build-oci.sh",
            REPO_ROOT / "bin" / "build-ps4.sh",
            REPO_ROOT / "bin" / "install.sh",
        ]
        for script in scripts:
            with self.subTest(script=script.name):
                res = subprocess.run(
                    ["bash", "-n", str(script)],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)


if __name__ == "__main__":
    unittest.main()
