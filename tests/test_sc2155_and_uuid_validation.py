#!/usr/bin/env python3
"""Offline tests for SC2155 separation, UUID checks, and keygen guards."""

from __future__ import annotations

import os
import re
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
        prepare_isolated_workdir,
        write_mock_executable,
    )
except ModuleNotFoundError:
    from helpers import (
        COMMON_SH,
        REPO_ROOT,
        bash_prelude,
        prepare_isolated_workdir,
        write_mock_executable,
    )

DECL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:readonly|local|export|declare)\b[^#]*="
)
HEREDOC_RE = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")

COMMON_MOCK_TOOLS = (
    "aria2c",
    "awk",
    "base32",
    "basename",
    "blkid",
    "btrfs",
    "chattr",
    "chmod",
    "chown",
    "cp",
    "cryptsetup",
    "curl",
    "date",
    "df",
    "dirname",
    "dmesg",
    "du",
    "env",
    "find",
    "fold",
    "fstrim",
    "fusermount3",
    "git",
    "gpg",
    "gpgconf",
    "grep",
    "head",
    "ln",
    "losetup",
    "mkdir",
    "mkfifo",
    "mkfs.btrfs",
    "mkfs.fat",
    "mknod",
    "mktemp",
    "mount",
    "mv",
    "nproc",
    "openssl",
    "partx",
    "paste",
    "pivot_root",
    "python3",
    "qemu-img",
    "rclone",
    "readlink",
    "realpath",
    "rm",
    "rmdir",
    "sed",
    "setsid",
    "sfdisk",
    "shred",
    "sleep",
    "stat",
    "storageto",
    "sync",
    "systemd-cryptenroll",
    "tail",
    "tar",
    "tee",
    "tr",
    "truncate",
    "udevadm",
    "umount",
    "unshare",
    "wipefs",
    "xz",
    "zstd",
)


def _strip_single_quoted(text: str) -> str:
    """Replace single-quoted string contents while preserving double quotes."""
    out: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            if not in_single:
                out.append(ch)
            continue
        if ch == "\\" and not in_single:
            escaped = True
            out.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
            continue
        if not in_single:
            out.append(ch)
    return "".join(out)


def _has_command_substitution(text: str) -> bool:
    """Return True if text contains unescaped $(...) or backticks."""
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == "`":
            return True
        if ch == "$" and idx + 1 < length and text[idx + 1] == "(":
            if idx + 2 < length and text[idx + 2] == "(":
                idx += 3
                continue
            return True
        idx += 1
    return False


def _join_logical_lines(source_text: str) -> list[tuple[int, str]]:
    """Join backslash-continued lines, skipping heredoc bodies."""
    raw_lines = source_text.splitlines()
    logical: list[tuple[int, str]] = []
    heredoc_delim: str | None = None
    idx = 0
    while idx < len(raw_lines):
        if heredoc_delim is not None:
            if raw_lines[idx].lstrip("\t") == heredoc_delim:
                heredoc_delim = None
            idx += 1
            continue
        start_line = idx + 1
        stmt = raw_lines[idx]
        while stmt.endswith("\\") and idx + 1 < len(raw_lines):
            idx += 1
            stmt = stmt[:-1] + raw_lines[idx]
        idx += 1
        logical.append((start_line, stmt))
        match = HEREDOC_RE.search(_strip_single_quoted(stmt))
        if match is not None and not stmt.lstrip().startswith("#"):
            heredoc_delim = match.group(1)
    return logical


def find_sc2155_violations(source_text: str) -> list[tuple[int, str]]:
    """Detect readonly/local/export/declare combined with command subst."""
    violations: list[tuple[int, str]] = []
    for line_no, stmt in _join_logical_lines(source_text):
        stripped = stmt.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        cleaned = _strip_single_quoted(stripped)
        if DECL_RE.search(cleaned) and _has_command_substitution(cleaned):
            violations.append((line_no, stripped))
    return violations


class TestSC2155StaticCheck(unittest.TestCase):
    def test_detector_flags_combined_declarations(self) -> None:
        sample = "\n".join(
            [
                'readonly A="$(false)"',
                "readonly B=\\",
                '"prefix-$(date +%s)"',
                '    local c="$(( TIMEOUT - $(date +%s) ))"',
                "    export D=`uname -m`",
                '    declare E="$(echo hi)"',
            ]
        )
        hits = find_sc2155_violations(sample)
        self.assertEqual([line for line, _ in hits], [1, 2, 4, 5, 6])

    def test_detector_allows_separated_and_pure_arithmetic(self) -> None:
        sample = "\n".join(
            [
                'A="$(false)"',
                "readonly A",
                "local x",
                'x="$(basename "$1")"',
                "local bytes=$((4 * 1024 * 1024))",
                '# readonly COMMENT="$(false)"',
                "readonly LITERAL='$(not_executed)'",
            ]
        )
        self.assertEqual(find_sc2155_violations(sample), [])

    def test_no_sc2155_in_bin_or_lib(self) -> None:
        shell_files = sorted(
            list((REPO_ROOT / "bin").glob("*.sh"))
            + list((REPO_ROOT / "lib").rglob("*.sh"))
        )
        self.assertTrue(shell_files, "Expected bin/*.sh and lib/*.sh files")
        all_violations: list[str] = []
        for path in shell_files:
            rel = path.relative_to(REPO_ROOT)
            text = path.read_text(encoding="utf-8")
            for line_no, stmt in find_sc2155_violations(text):
                all_violations.append(f"{rel}:{line_no}: {stmt}")
        self.assertEqual(
            all_violations,
            [],
            msg="SC2155 violations found:\n" + "\n".join(all_violations),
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


class TestFstabAndScriptValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sc2155-test-"))
        self.mock_bin = self.tmp / "mock_bin"
        self.mock_bin.mkdir()
        self.call_log = self.tmp / "calls.log"
        self.secrets_dir = self.tmp / "secrets"
        self.secrets_dir.mkdir()
        self.target_root = self.tmp / "target"
        (self.target_root / "etc").mkdir(parents=True)
        self.fake_drive = self.tmp / "fake-drive"
        self.fake_drive.write_text("", encoding="utf-8")
        self.fake_loop = self.tmp / "loop99"
        blk_dev = _find_block_device()
        if blk_dev is not None:
            for suffix in ("p1", "p2"):
                (self.tmp / f"loop99{suffix}").symlink_to(blk_dev)
            for suffix in ("1", "2"):
                (self.tmp / f"fake-drive{suffix}").symlink_to(blk_dev)
        self.work_dir = self._create_isolated_work_dir()
        self.binpkgs_dir = self.tmp / "binpkgs"
        (self.binpkgs_dir / "lower").mkdir(parents=True)
        self.proc_mounts = self.tmp / "proc_mounts"
        self.proc_mounts.write_text(
            f"remote {self.binpkgs_dir / 'lower'} fuse.rclone ro 0 0\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self.tmp.exists():
            subprocess.run(
                ["sudo", "-n", "rm", "--force", "--recursive", str(self.tmp)],
                capture_output=True,
                check=False,
            )

    def _create_isolated_work_dir(self) -> Path:
        build_dir, _, _ = prepare_isolated_workdir(self.tmp)
        work = build_dir.parent
        (work / "bin").mkdir(parents=True)
        for name in (
            "build-gce.sh",
            "build-oci.sh",
            "build-ps4.sh",
            "install.sh",
        ):
            dst = work / "bin" / name
            shutil.copy2(REPO_ROOT / "bin" / name, dst)
            dst.chmod(0o755)
        return work

    def _write_mock(self, name: str, body: str) -> Path:
        return write_mock_executable(self.mock_bin, name, body)

    def _install_base_mocks(self) -> None:
        for tool in COMMON_MOCK_TOOLS:
            if shutil.which(tool) is not None:
                continue
            self._write_mock(
                tool,
                f'printf "%s %s\\n" "{tool}" "$*" >> "{self.call_log}"',
            )
        for tool in (
            "blkid",
            "btrfs",
            "cryptsetup",
            "mkfs.btrfs",
            "mkfs.fat",
            "mount",
            "partx",
            "sfdisk",
            "systemd-cryptenroll",
            "truncate",
            "udevadm",
            "umount",
            "wipefs",
        ):
            self._write_mock(
                tool,
                f'printf "%s %s\\n" "{tool}" "$*" >> "{self.call_log}"',
            )
        self._write_mock(
            "losetup",
            f'printf "losetup %s\\n" "$*" >> "{self.call_log}"\n'
            'if [[ "$*" == *"--find"* ]]; then\n'
            f'    printf "%s\\n" "{self.fake_loop}"\n'
            "fi",
        )

    def _run_as_root(
        self,
        script_path: Path,
        cli_args: list[str],
        extra_env: dict[str, str],
        stdin_text: str = "\n",
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(self.secrets_dir)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        env.update(extra_env)
        cmd = [str(script_path), *cli_args]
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
            env_args = [f"{k}={v}" for k, v in extra_env.items()]
            env_args.extend(
                [f"TMPDIR={env['TMPDIR']}", f"PATH={env['PATH']}"]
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

    def _run_fstab(
        self, root_uuid: str, boot_uuid: str, swap_gib: str = "0"
    ) -> subprocess.CompletedProcess[str]:
        script = (
            bash_prelude()
            + 'generate_target_fstab "$1" "$2" "$3" "$4"\n'
        )
        return subprocess.run(
            [
                "bash",
                "-c",
                script,
                "test-fstab",
                str(self.target_root),
                root_uuid,
                boot_uuid,
                swap_gib,
            ],
            capture_output=True,
            check=False,
            text=True,
        )

    def test_generate_target_fstab_rejects_empty_root_uuid(self) -> None:
        res = self._run_fstab("", "BOOT-1234", "0")
        self.assertEqual(res.returncode, 1)
        self.assertIn("Root filesystem UUID must not be empty", res.stderr)
        self.assertFalse((self.target_root / "etc" / "fstab").exists())

    def test_generate_target_fstab_allows_empty_boot_uuid_for_ps4(
        self,
    ) -> None:
        res = self._run_fstab("ROOT-1234", "", "0")
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        fstab = (self.target_root / "etc" / "fstab").read_text(
            encoding="utf-8"
        )
        self.assertIn("UUID=ROOT-1234 / btrfs", fstab)
        self.assertNotIn(" /boot ", fstab)

    def test_generate_target_fstab_writes_root_and_boot_uuids(self) -> None:
        res = self._run_fstab("ROOT-1234", "BOOT-5678", "0")
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        fstab = (self.target_root / "etc" / "fstab").read_text(
            encoding="utf-8"
        )
        self.assertIn("UUID=ROOT-1234 / btrfs", fstab)
        self.assertIn("UUID=BOOT-5678 /boot vfat", fstab)

    def _install_secret_files(self) -> tuple[Path, Path]:
        pw_file = self.secrets_dir / "pw"
        pin_file = self.secrets_dir / "pin"
        pw_file.write_text("test-pass\n", encoding="utf-8")
        pin_file.write_text("123456\n", encoding="utf-8")
        return pw_file, pin_file

    def test_install_fails_before_luksformat_on_keygen_error(self) -> None:
        self._install_base_mocks()
        self._write_mock("base32", "exit 1")
        pw_file, pin_file = self._install_secret_files()
        res = self._run_as_root(
            self.work_dir / "bin" / "install.sh",
            [
                "--drive",
                str(self.fake_drive),
                "--encrypt",
                "--password-file",
                str(pw_file),
                "--pin-file",
                str(pin_file),
                "--profile",
                "automatic-journey:amd64/x86-64-v3/gnome",
                "--swap",
                "0",
                "--user",
                "testuser",
            ],
            {"_INSTALL_UNSHARED": "1"},
        )
        self.assertNotEqual(res.returncode, 0)
        calls = (
            self.call_log.read_text(encoding="utf-8")
            if self.call_log.exists()
            else ""
        )
        self.assertNotIn("cryptsetup", calls)

    def test_install_fails_before_luksformat_on_empty_recovery_key(
        self,
    ) -> None:
        self._install_base_mocks()
        self._write_mock("paste", "cat > /dev/null\nexit 0")
        pw_file, pin_file = self._install_secret_files()
        res = self._run_as_root(
            self.work_dir / "bin" / "install.sh",
            [
                "--drive",
                str(self.fake_drive),
                "--encrypt",
                "--password-file",
                str(pw_file),
                "--pin-file",
                str(pin_file),
                "--profile",
                "automatic-journey:amd64/x86-64-v3/gnome",
                "--swap",
                "0",
                "--user",
                "testuser",
            ],
            {"_INSTALL_UNSHARED": "1"},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Failed to generate LUKS2 recovery key", res.stderr)
        calls = (
            self.call_log.read_text(encoding="utf-8")
            if self.call_log.exists()
            else ""
        )
        self.assertNotIn("cryptsetup", calls)

    def test_install_fails_on_blkid_error_and_empty_uuid(self) -> None:
        pw_file, _ = self._install_secret_files()
        args = [
            "--drive",
            str(self.fake_drive),
            "--password-file",
            str(pw_file),
            "--profile",
            "automatic-journey:amd64/x86-64-v3/gnome",
            "--swap",
            "0",
            "--user",
            "testuser",
        ]
        for label, blkid_body, expected_err in (
            ("blkid-exit-2", "exit 2", ""),
            (
                "empty-boot",
                'printf ""',
                "Failed to determine boot UUID",
            ),
            (
                "empty-root",
                'if [[ "$*" == *1 ]]; then printf "BOOT-1\\n"; fi',
                "Failed to determine root UUID",
            ),
        ):
            with self.subTest(case=label):
                self.call_log.unlink(missing_ok=True)
                self._install_base_mocks()
                self._write_mock("blkid", blkid_body)
                res = self._run_as_root(
                    self.work_dir / "bin" / "install.sh",
                    args,
                    {"_INSTALL_UNSHARED": "1"},
                )
                self.assertNotEqual(res.returncode, 0)
                if expected_err:
                    self.assertIn(expected_err, res.stderr)
                lines = self.call_log.read_text(encoding="utf-8").splitlines()
                self.assertFalse(
                    any(line.startswith("btrfs ") for line in lines)
                )

    def _run_image_builder(
        self, script_name: str, unshared_var: str, blkid_body: str
    ) -> subprocess.CompletedProcess[str]:
        self.call_log.unlink(missing_ok=True)
        self._install_base_mocks()
        self._write_mock(
            "blkid",
            f'printf "blkid %s\\n" "$*" >> "{self.call_log}"\n{blkid_body}',
        )
        env = {
            unshared_var: "1",
            "BINPKGS_HOST_DIR": str(self.binpkgs_dir),
            "_PROC_MOUNTS_FILE": str(self.proc_mounts),
            "IMAGE_USER": "testuser",
            "IMAGE_SSH_PUBLIC_KEY": "ssh-ed25519 AAAA test@host",
        }
        return self._run_as_root(
            self.work_dir / "bin" / script_name,
            ["--profile", "automatic-journey:amd64/x86-64-v3/gnome"],
            env,
        )

    def test_image_builders_fail_on_blkid_error_and_empty_uuid(self) -> None:
        builders = (
            ("build-gce.sh", "_GCE_UNSHARED"),
            ("build-oci.sh", "_OCI_UNSHARED"),
            ("build-ps4.sh", "_PS4_UNSHARED"),
        )
        for script_name, unshared_var in builders:
            for label, blkid_body in (
                ("blkid-exit-2", "exit 2"),
                ("empty-uuid", 'printf ""'),
            ):
                with self.subTest(script=script_name, case=label):
                    res = self._run_image_builder(
                        script_name, unshared_var, blkid_body
                    )
                    self.assertNotEqual(res.returncode, 0)
                    lines = self.call_log.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    self.assertTrue(
                        any(line.startswith("blkid ") for line in lines),
                        msg=f"blkid not invoked; stderr={res.stderr}",
                    )
                    self.assertFalse(
                        any(line.startswith("btrfs ") for line in lines)
                    )

    def test_build_ps4_runs_udevadm_settle_between_mkfs_and_blkid(
        self,
    ) -> None:
        res = self._run_image_builder(
            "build-ps4.sh", "_PS4_UNSHARED", 'printf ""'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Failed to determine root UUID", res.stderr)
        lines = self.call_log.read_text(encoding="utf-8").splitlines()
        mkfs_idx = next(
            i for i, line in enumerate(lines) if line.startswith("mkfs.btrfs ")
        )
        blkid_idx = next(
            i for i, line in enumerate(lines) if line.startswith("blkid ")
        )
        between = lines[mkfs_idx + 1 : blkid_idx]
        self.assertIn("udevadm settle", between)


if __name__ == "__main__":
    unittest.main()
