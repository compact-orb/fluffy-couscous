#!/usr/bin/env python3
"""Unit tests for installer CLI validation and secret temp cleanup."""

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
        COMMON_SH,
        REPO_ROOT,
        bash_prelude,
        run_bash,
        write_mock_executable,
    )
except ModuleNotFoundError:
    from helpers import (
        COMMON_SH,
        REPO_ROOT,
        bash_prelude,
        run_bash,
        write_mock_executable,
    )

INSTALL_SCRIPT = REPO_ROOT / "bin" / "install.sh"

REQUIRED_MOCK_TOOLS = (
    "base32",
    "blkid",
    "btrfs",
    "chattr",
    "chmod",
    "chown",
    "cp",
    "cryptsetup",
    "df",
    "dirname",
    "env",
    "find",
    "fold",
    "git",
    "gpg",
    "gpgconf",
    "head",
    "ln",
    "losetup",
    "mkdir",
    "mkfs.btrfs",
    "mkfs.fat",
    "mknod",
    "mktemp",
    "mount",
    "mv",
    "openssl",
    "partx",
    "paste",
    "pivot_root",
    "python3",
    "rclone",
    "readlink",
    "realpath",
    "rm",
    "rmdir",
    "sfdisk",
    "shred",
    "sleep",
    "stat",
    "sync",
    "systemd-cryptenroll",
    "tar",
    "udevadm",
    "umount",
    "unshare",
    "wipefs",
    "zstd",
)


def _find_block_device() -> Path | None:
    """Return any existing block device in /dev for -b symlink checks."""
    dev_dir = Path("/dev")
    if not dev_dir.is_dir():
        return None
    for entry in sorted(dev_dir.iterdir()):
        try:
            if stat.S_ISBLK(entry.stat().st_mode):
                return entry
        except OSError:
            continue
    return None


class TestInstallerValidationAndSecrets(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="install-sec-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.target_root = self.tmp / "target"
        (self.target_root / "etc").mkdir(parents=True)
        self.secrets_dir = self.tmp / "secrets"
        self.secrets_dir.mkdir()
        self.call_log = self.tmp / "calls.log"
        self.fake_drive = self.tmp / "fake-drive"
        self.fake_drive.write_text("", encoding="utf-8")
        blk_dev = _find_block_device()
        if blk_dev is not None:
            for suffix in ("1", "2"):
                (self.tmp / f"fake-drive{suffix}").symlink_to(blk_dev)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self.tmp.exists():
            subprocess.run(
                ["sudo", "-n", "rm", "--force", "--recursive", str(self.tmp)],
                capture_output=True,
                check=False,
            )

    def _write_mock(self, name: str, body: str) -> Path:
        return write_mock_executable(self.mock_bin, name, body)

    def _install_base_mocks(
        self,
        *,
        cryptenroll_body: str = "exit 1",
    ) -> None:
        for tool in REQUIRED_MOCK_TOOLS:
            if shutil.which(tool) is not None:
                continue
            self._write_mock(
                tool,
                f'printf "%s %s\\n" "{tool}" "$*" >> "{self.call_log}"',
            )
        for tool in (
            "wipefs",
            "sfdisk",
            "partx",
            "udevadm",
            "cryptsetup",
            "mkfs.fat",
            "mkfs.btrfs",
            "mount",
            "umount",
            "btrfs",
            "blkid",
        ):
            self._write_mock(
                tool,
                f'printf "%s %s\\n" "{tool}" "$*" >> "{self.call_log}"',
            )
        self._write_mock("systemd-cryptenroll", cryptenroll_body)

    def _run_bash(
        self,
        script: str,
        *,
        args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return run_bash(
            script,
            strict=False,
            args=args,
            mock_bin=self.mock_bin,
            tmpdir=self.secrets_dir,
            extra_env=extra_env,
        )

    def _run_install(
        self,
        cli_args: list[str],
        *,
        as_root: bool = False,
        stdin_text: str = "\n",
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(self.secrets_dir)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        env["_INSTALL_UNSHARED"] = "1"
        if extra_env:
            env.update(extra_env)
        cmd = [str(INSTALL_SCRIPT), *cli_args]
        if as_root:
            can_userns = (
                subprocess.run(
                    ["unshare", "--user", "--map-root-user", "true"],
                    capture_output=True,
                    check=False,
                ).returncode
                == 0
            )
            if can_userns:
                cmd = ["unshare", "--user", "--map-root-user", *cmd]
            else:
                env_args = [
                    f"TMPDIR={env['TMPDIR']}",
                    f"PATH={env['PATH']}",
                    "_INSTALL_UNSHARED=1",
                ]
                if extra_env:
                    env_args.extend(
                        f"{k}={v}" for k, v in extra_env.items()
                    )
                cmd = ["sudo", "-n", "env", *env_args, *cmd]
        return subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            env=env,
            input=stdin_text,
            text=True,
        )

    def test_generate_target_fstab_blocks_swap_cmdi(self) -> None:
        canary = self.tmp / "swap_canary"
        payload = f"IFS[$(touch {canary})]"
        res = self._run_bash(
            bash_prelude()
            + 'generate_target_fstab "$1" "root-uuid" "boot-uuid" "$2"\n',
            args=[str(self.target_root), payload],
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(canary.exists(), "Command substitution executed!")
        self.assertFalse((self.target_root / "etc" / "fstab").exists())
        self.assertIn("Invalid swap size", res.stderr)

    def test_mount_target_subvolumes_blocks_swap_cmdi(self) -> None:
        self._install_base_mocks()
        canary = self.tmp / "mount_swap_canary"
        payload = f"IFS[$(touch {canary})]"
        res = self._run_bash(
            bash_prelude()
            + "_mounts=()\n"
            'mount_target_subvolumes "_mounts" "/dev/null" "" "$1" "$2"\n',
            args=[str(self.target_root), payload],
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(canary.exists(), "Command substitution executed!")
        self.assertFalse(self.call_log.exists())
        self.assertIn("Invalid swap size", res.stderr)

    def test_generate_target_fstab_handles_zero_and_positive_swap(
        self,
    ) -> None:
        res_zero = self._run_bash(
            bash_prelude()
            + 'generate_target_fstab "$1" "root-uuid" "boot-uuid" "0"\n',
            args=[str(self.target_root)],
        )
        self.assertEqual(res_zero.returncode, 0, msg=res_zero.stderr)
        fstab_zero = (self.target_root / "etc" / "fstab").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("/swap/swapfile", fstab_zero)

        res_pos = self._run_bash(
            bash_prelude()
            + 'generate_target_fstab "$1" "root-uuid" "boot-uuid" "08"\n',
            args=[str(self.target_root)],
        )
        self.assertEqual(res_pos.returncode, 0, msg=res_pos.stderr)
        fstab_pos = (self.target_root / "etc" / "fstab").read_text(
            encoding="utf-8"
        )
        self.assertIn("/swap/swapfile none swap defaults 0 0", fstab_pos)

    def test_btrfs_base_opts_uses_heuristic_compression(self) -> None:
        target_text = (REPO_ROOT / "lib" / "common" / "target.sh").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("compress-force", target_text)

        res = self._run_bash(
            bash_prelude()
            + 'printf "BASE=%s\\n" "${BTRFS_BASE_OPTS}"\n'
            'printf "ROOT=%s\\n" "${ROOT_MOUNT_OPTIONS}"\n'
            'printf "HOME=%s\\n" "${HOME_MOUNT_OPTIONS}"\n'
            'printf "VAR_LOG=%s\\n" "${VAR_LOG_MOUNT_OPTIONS}"\n'
            'printf "VAR_TMP=%s\\n" "${VAR_TMP_MOUNT_OPTIONS}"\n'
            'printf "PORTAGE=%s\\n" "${PORTAGE_TMP_MOUNT_OPTIONS}"\n'
            'printf "BINPKGS=%s\\n" "${VAR_CACHE_BINPKGS_MOUNT_OPTIONS}"\n'
            'printf "BINHOST=%s\\n" "${VAR_CACHE_BINHOST_MOUNT_OPTIONS}"\n'
            'printf "SWAP=%s\\n" "${SWAP_MOUNT_OPTIONS}"\n',
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        values = dict(
            line.split("=", 1) for line in res.stdout.strip().splitlines()
        )
        expected_base = "defaults,noatime,compress=zstd:3,discard=async"
        self.assertEqual(values["BASE"], expected_base)
        self.assertEqual(values["ROOT"], expected_base)
        self.assertEqual(values["HOME"], f"{expected_base},nodev,nosuid")
        self.assertEqual(
            values["VAR_LOG"], f"{expected_base},nodev,nosuid,noexec"
        )
        self.assertEqual(
            values["VAR_TMP"], f"{expected_base},nodev,nosuid,noexec"
        )
        self.assertEqual(values["PORTAGE"], f"{expected_base},nodev,nosuid")
        self.assertEqual(
            values["BINPKGS"], f"{expected_base},nodev,nosuid,noexec"
        )
        self.assertEqual(
            values["BINHOST"], f"{expected_base},nodev,nosuid,noexec"
        )
        self.assertNotIn("compress", values["SWAP"])

    def test_mount_target_subvolumes_uses_heuristic_compression(self) -> None:
        self._install_base_mocks()
        self._write_mock("chown", ":")
        res = self._run_bash(
            bash_prelude()
            + "_mounts=()\n"
            'register_mount_array "_mounts"\n'
            'mount_target_subvolumes "_mounts" "/dev/null" "/dev/boot" '
            '"$1" "4"\n',
            args=[str(self.target_root)],
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        mount_calls = [line for line in calls if line.startswith("mount ")]
        self.assertNotIn("compress-force", "\n".join(mount_calls))

        compressed_subvols = (
            "subvol=@ ",
            "subvol=@home ",
            "subvol=@var_log ",
            "subvol=@var_tmp ",
            "subvol=@var_tmp_portage ",
            "subvol=@var_cache_binpkgs ",
            "subvol=@var_cache_binhost ",
        )
        for subvol in compressed_subvols:
            matches = [line for line in mount_calls if subvol in line]
            self.assertEqual(len(matches), 1, msg=f"Missing {subvol}")
            self.assertIn("compress=zstd:3", matches[0])
            self.assertNotIn("compress-force", matches[0])

        swap_matches = [line for line in mount_calls if "subvol=@swap " in line]
        self.assertEqual(len(swap_matches), 1)
        self.assertNotIn("compress", swap_matches[0])

    def test_generate_target_fstab_uses_heuristic_compression(self) -> None:
        res = self._run_bash(
            bash_prelude()
            + 'generate_target_fstab "$1" "root-uuid" "boot-uuid" "4"\n',
            args=[str(self.target_root)],
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        fstab = (self.target_root / "etc" / "fstab").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("compress-force", fstab)

        entries: dict[str, str] = {}
        for line in fstab.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                entries[parts[1]] = parts[3]

        compressed_mounts = tuple(
            f"/{path}"
            for path in (
                "",
                "home",
                "var/log",
                "var/tmp",
                "var/tmp/portage",
                "var/cache/binpkgs",
                "var/cache/binhost",
            )
        )
        for mountpoint in compressed_mounts:
            self.assertIn(mountpoint, entries)
            opts = entries[mountpoint].split(",")
            self.assertIn("compress=zstd:3", opts)
            self.assertNotIn("compress-force=zstd:3", opts)

        self.assertIn("/swap", entries)
        self.assertNotIn("compress", entries["/swap"])

    def test_install_cli_rejects_non_integer_swap(self) -> None:
        self._install_base_mocks()
        canary = self.tmp / "cli_swap_canary"
        invalid_swaps = [
            f"IFS[$(touch {canary})]",
            "-1",
            "4.5",
            "16G",
            "",
            " 4",
        ]
        for bad_swap in invalid_swaps:
            with self.subTest(swap=bad_swap):
                res = self._run_install(
                    [
                        "--profile",
                        "automatic-journey:amd64/x86-64-v3/gnome",
                        "--drive",
                        str(self.fake_drive),
                        "--swap",
                        bad_swap,
                        "--user",
                        "validuser",
                    ]
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Invalid swap size", res.stderr)
        self.assertFalse(canary.exists())
        self.assertFalse(self.call_log.exists())

    def test_install_cli_rejects_invalid_user_before_wipefs(self) -> None:
        self._install_base_mocks()
        invalid_users = [
            "--invalid-user",
            "-u",
            "root",
            "UpperCase",
            "1startsdigit",
            "has space",
            "bad;cmd",
        ]
        for bad_user in invalid_users:
            with self.subTest(user=bad_user):
                res = self._run_install(
                    [
                        "--profile",
                        "automatic-journey:amd64/x86-64-v3/gnome",
                        "--drive",
                        str(self.fake_drive),
                        "--swap",
                        "0",
                        "--user",
                        bad_user,
                        "--password",
                        "dummy",
                    ]
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Invalid username", res.stderr)
        self.assertFalse(self.call_log.exists())

    def test_failed_cryptenroll_shreds_and_removes_temp_secrets(self) -> None:
        observed_log = self.tmp / "cryptenroll.log"
        self._install_base_mocks(
            cryptenroll_body=(
                f'printf "creds=%s\\n" "${{CREDENTIALS_DIRECTORY:-}}" '
                f'>> "{observed_log}"\n'
                'stat -c "%a %n" "${CREDENTIALS_DIRECTORY}" '
                '"${CREDENTIALS_DIRECTORY}/cryptenroll.new-tpm2-pin" '
                f'>> "{observed_log}"\n'
                "exit 1\n"
            ),
        )
        res = self._run_install(
            [
                "--profile",
                "automatic-journey:amd64/x86-64-v3/gnome",
                "--drive",
                str(self.fake_drive),
                "--swap",
                "0",
                "--encrypt",
                "--user",
                "validuser",
                "--password",
                "dummy",
                "--pin",
                "987654",
            ],
            as_root=True,
            stdin_text="\n",
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("WARNING:", res.stderr)
        self.assertIn("--password exposes secret in argv", res.stderr)
        self.assertIn("--pin exposes secret in argv", res.stderr)

        leftover = list(self.secrets_dir.rglob("*"))
        self.assertEqual(leftover, [], msg=f"Leftover temp files: {leftover}")

        observed = observed_log.read_text(encoding="utf-8")
        self.assertIn("700 ", observed)
        self.assertIn("600 ", observed)

    def test_password_file_and_pin_file_avoid_argv_warning(self) -> None:
        pw_file = self.tmp / "pw.txt"
        pin_file = self.tmp / "pin.txt"
        pw_file.write_text("super-secret-pw\n", encoding="utf-8")
        pin_file.write_text("654321\n", encoding="utf-8")
        pw_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
        pin_file.chmod(stat.S_IRUSR | stat.S_IWUSR)

        captured_pin = self.tmp / "captured-pin.txt"
        self._install_base_mocks(
            cryptenroll_body=(
                'cat "${CREDENTIALS_DIRECTORY}/cryptenroll.new-tpm2-pin" '
                f'> "{captured_pin}"\n'
                "exit 1\n"
            ),
        )
        res = self._run_install(
            [
                "--profile",
                "automatic-journey:amd64/x86-64-v3/gnome",
                "--drive",
                str(self.fake_drive),
                "--swap",
                "0",
                "--encrypt",
                "--user",
                "validuser",
                "--password-file",
                str(pw_file),
                "--pin-file",
                str(pin_file),
            ],
            as_root=True,
            stdin_text="\n",
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("exposes secret in argv", res.stderr)
        self.assertEqual(captured_pin.read_text(encoding="utf-8"), "654321")
        self.assertEqual(list(self.secrets_dir.rglob("*")), [])

    def test_cleanup_secret_temp_paths_is_idempotent(self) -> None:
        secret_file = self.secrets_dir / "already-removed"
        secret_file.write_text("secret", encoding="utf-8")
        secret_dir = self.secrets_dir / "dir-with-secret"
        secret_dir.mkdir()
        nested = secret_dir / "nested-pin"
        nested.write_text("1234", encoding="utf-8")

        res = self._run_bash(
            bash_prelude()
            + 'register_secret_temp_file "$1"\n'
            'register_secret_temp_dir "$2"\n'
            'shred --remove "$1"\n'
            "cleanup_secret_temp_paths\n"
            "cleanup_secret_temp_paths\n",
            args=[str(secret_file), str(secret_dir)],
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(secret_file.exists())
        self.assertFalse(secret_dir.exists())

    def test_useradd_and_passwd_use_option_terminators(self) -> None:
        script_text = INSTALL_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('--user-group -- "${USERNAME}"', script_text)
        self.assertIn('passwd --stdin -- "${USERNAME}"', script_text)

    def test_install_uses_shared_namespace_and_partition_wait(self) -> None:
        script_text = INSTALL_SCRIPT.read_text(encoding="utf-8")
        self.assertIn(
            'reexec_private_mount_namespace "_INSTALL_UNSHARED" "$0" "${@}"',
            script_text,
        )
        self.assertNotIn("exec unshare --mount", script_text)
        self.assertIn("wait_for_partition_devices", script_text)
        self.assertLess(
            script_text.index('sfdisk "${INSTALL_DRIVE}"'),
            script_text.index("wait_for_partition_devices"),
        )
        self.assertLess(
            script_text.index("wait_for_partition_devices"),
            script_text.index("cryptsetup luksFormat"),
        )
        self.assertLess(
            script_text.index("wait_for_partition_devices"),
            script_text.index('mkfs.fat -F 32 "${BOOT_PARTITION}"'),
        )

        # Verify mocked run invokes partx --update and fails closed when
        # partition block devices never appear.
        missing_drive = self.tmp / "missing-drive"
        missing_drive.write_text("", encoding="utf-8")
        pw_file = self.tmp / "pw-wait.txt"
        pw_file.write_text("secret-pw\n", encoding="utf-8")
        self._install_base_mocks()
        res = self._run_install(
            [
                "--profile",
                "automatic-journey:amd64/x86-64-v3/gnome",
                "--drive",
                str(missing_drive),
                "--swap",
                "0",
                "--user",
                "validuser",
                "--password-file",
                str(pw_file),
            ],
            as_root=True,
            extra_env={
                "PARTITION_READY_TIMEOUT_SECONDS": "0",
                "_PARTITION_READY_POLL_INTERVAL": "0.05",
            },
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(
            "Timed out waiting for partition block devices", res.stderr
        )
        calls = self.call_log.read_text(encoding="utf-8")
        self.assertIn(f"partx --update {missing_drive}", calls)
        self.assertNotIn("mkfs.fat", calls)
        self.assertNotIn("cryptsetup", calls)


if __name__ == "__main__":
    unittest.main()
