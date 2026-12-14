#!/usr/bin/env python3
"""Unit tests verifying chroot_run and chroot_run_criu sanitize env vars."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

CANARY_SECRETS = {
    "SIGNING_KEY": "CANARY_SIGNING_KEY_001",
    "SECUREBOOT_KEY": "CANARY_SECUREBOOT_KEY_002",
    "S3_SECRET_ACCESS_KEY": "CANARY_S3_SECRET_003",
    "S3_RO_SECRET_ACCESS_KEY": "CANARY_S3_RO_SECRET_004",
    "STORAGETO_KEY": "CANARY_STORAGETO_KEY_005",
}

EXPECTED_PATH = (
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)


def _parse_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            result[key] = val
    return result


class TestChrootEnvSanitization(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="chroot-env-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.target_root = self.tmp / "rootfs"
        (self.target_root / "var" / "tmp").mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock(self, name: str, body: str) -> Path:
        path = self.mock_bin / name
        path.write_text(
            f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        env["TERM"] = "xterm-256color"
        env["UNEXPECTED_HOST_VAR"] = "SHOULD_NOT_LEAK"
        env.update(CANARY_SECRETS)
        return env

    def _assert_no_secrets(self, captured: dict[str, str]) -> None:
        for key, canary in CANARY_SECRETS.items():
            self.assertNotIn(key, captured)
            for val in captured.values():
                self.assertNotIn(canary, val)
        self.assertNotIn("UNEXPECTED_HOST_VAR", captured)

    def test_chroot_run_clears_host_secrets_and_sets_allowlist(self) -> None:
        env_out = self.tmp / "chroot.env"
        args_out = self.tmp / "chroot.args"

        self._write_mock(
            "unshare",
            f"""
printf '%s\\n' "$@" > "{args_out}"
# Run the chroot command directly without entering namespaces or /etc/profile
exec /bin/bash -e -c "${{@: -1}}"
""",
        )

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
prepare_chroot_filesystem() {{ :; }}
kill_chroot_processes() {{ :; }}
unset CHROOT_TIMEOUT
chroot_run "{self.target_root}" "env > '{env_out}'"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        captured = _parse_env_file(env_out)
        self._assert_no_secrets(captured)
        self.assertEqual(captured.get("HOME"), "/root")
        self.assertEqual(captured.get("PATH"), EXPECTED_PATH)
        self.assertEqual(captured.get("TERM"), "xterm-256color")

        args_text = args_out.read_text(encoding="utf-8")
        args = args_text.splitlines()
        self.assertEqual(
            args[:7],
            ["--fork", "--ipc", "--mount", "--pid", "--uts", "/bin/bash", "-c"],
        )
        self.assertIn("mount --make-rprivate /", args_text)
        self.assertIn("pivot_root . .oldroot", args_text)
        self.assertIn("mount --types proc proc /proc", args_text)
        self.assertIn("--types devpts devpts /dev/pts", args_text)
        self.assertIn("--types tmpfs tmpfs /run", args_text)
        self.assertIn("--types tmpfs tmpfs /dev/shm", args_text)
        self.assertIn("umount --lazy /.oldroot", args_text)
        self.assertIn('exec /bin/bash --login -e -c "${cmd}"', args_text)

    def test_chroot_run_opt_in_env_passes_only_approved_vars(self) -> None:
        env_out = self.tmp / "optin.env"

        self._write_mock(
            "unshare",
            """
exec /bin/bash -e -c "${@: -1}"
""",
        )

        ssh_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@example"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
prepare_chroot_filesystem() {{ :; }}
kill_chroot_processes() {{ :; }}
unset CHROOT_TIMEOUT
chroot_run \\
    --env "IMAGE_SSH_PUBLIC_KEY={ssh_key}" \\
    --env "IMAGE_USER=admin" \\
    "{self.target_root}" "env > '{env_out}'"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        captured = _parse_env_file(env_out)
        self._assert_no_secrets(captured)
        self.assertEqual(captured.get("IMAGE_USER"), "admin")
        self.assertEqual(captured.get("IMAGE_SSH_PUBLIC_KEY"), ssh_key)

    def test_chroot_run_preserves_stdin_without_password_in_env(self) -> None:
        env_out = self.tmp / "stdin.env"
        pw_out = self.tmp / "stdin.pw"

        self._write_mock(
            "unshare",
            """
exec /bin/bash -e -c "${@: -1}"
""",
        )

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
prepare_chroot_filesystem() {{ :; }}
kill_chroot_processes() {{ :; }}
unset CHROOT_TIMEOUT
PASSWORD="CANARY_INSTALL_PASSWORD_999"
USERNAME="alice"
chroot_run \\
    --env "USERNAME=${{USERNAME}}" \\
    "{self.target_root}" '
    env > "{env_out}"
    cat > "{pw_out}"
    ' < <(printf '%s\\n' "${{PASSWORD}}")
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        captured = _parse_env_file(env_out)
        self._assert_no_secrets(captured)
        self.assertNotIn("PASSWORD", captured)
        self.assertEqual(captured.get("USERNAME"), "alice")
        self.assertEqual(
            pw_out.read_text(encoding="utf-8").strip(),
            "CANARY_INSTALL_PASSWORD_999",
        )

    def test_chroot_run_never_bind_mounts_host_run_or_dev(self) -> None:
        mount_log = self.tmp / "mount.log"
        self._write_mock(
            "mount",
            f'printf "%s\\n" "$*" >> "{mount_log}"',
        )
        self._write_mock("mknod", ":")
        self._write_mock(
            "unshare",
            """
exec /bin/bash -e -c "${@: -1}"
""",
        )

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
kill_chroot_processes() {{ :; }}
unset CHROOT_TIMEOUT
chroot_run "{self.target_root}" "echo inert-chroot-marker"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("inert-chroot-marker", proc.stdout)
        mounts = (
            mount_log.read_text(encoding="utf-8")
            if mount_log.exists()
            else ""
        )
        self.assertNotIn(f"--bind /run {self.target_root}/run", mounts)
        self.assertNotIn(f"--rbind /dev {self.target_root}/dev", mounts)
        self.assertNotIn(f"--rbind /sys {self.target_root}/sys", mounts)

    def test_chroot_run_criu_clears_secrets_and_preserves_tunables(
        self,
    ) -> None:
        unshare_env_out = self.tmp / "unshare.env"
        criu_env_out = self.tmp / "criu.env"
        var_tmp = self.target_root / "var" / "tmp"

        self._write_mock(
            "unshare",
            f"""
env > "{unshare_env_out}"
cmd_file="{var_tmp}/.fluffy-chroot-cmd.sh"
patched="{var_tmp}/.fluffy-chroot-cmd-test.sh"
sed "s|/var/tmp/.fluffy-chroot|{var_tmp}/.fluffy-chroot|g" \\
    "${{cmd_file}}" > "${{patched}}"
chmod 0755 "${{patched}}"
exec /bin/bash "${{patched}}"
""",
        )

        env = self._base_env()
        env["CRIU_CPU_CLAMP"] = "auto"

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{ :; }}
kill_chroot_processes() {{ :; }}
is_chroot_process() {{ return 0; }}
CHROOT_TIMEOUT="10s" chroot_run \\
    --env "EXTRA_OPT=hello" \\
    "{self.target_root}" "env > '{criu_env_out}'"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=env,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        unshare_captured = _parse_env_file(unshare_env_out)
        criu_captured = _parse_env_file(criu_env_out)

        for captured in (unshare_captured, criu_captured):
            self._assert_no_secrets(captured)
            self.assertEqual(captured.get("HOME"), "/root")
            self.assertEqual(captured.get("TERM"), "dumb")
            self.assertEqual(captured.get("EXTRA_OPT"), "hello")

        self.assertEqual(unshare_captured.get("PATH"), EXPECTED_PATH)
        self.assertIn(EXPECTED_PATH, criu_captured.get("PATH", ""))

        if platform.machine() == "x86_64":
            expected_tunables = (
                "glibc.cpu.hwcaps=-AVX512F,-AVX512CD,-AVX512BW,"
                "-AVX512DQ,-AVX512VL,-RTM,-HLE"
            )
            self.assertEqual(
                unshare_captured.get("GLIBC_TUNABLES"), expected_tunables
            )
            self.assertEqual(
                criu_captured.get("GLIBC_TUNABLES"), expected_tunables
            )

    def test_chroot_run_rejects_invalid_env_and_unknown_options(self) -> None:
        bad_invocations = [
            f'chroot_run --env "NO_EQUALS" "{self.target_root}" "true"',
            f'chroot_run --env "1INVALID=val" "{self.target_root}" "true"',
            f'chroot_run --unknown "{self.target_root}" "true"',
            f'chroot_run "{self.target_root}"',
            f'chroot_run_criu --env "BAD" "{self.target_root}" "true"',
            f'chroot_run_criu --unknown "{self.target_root}" "true"',
        ]
        for invocation in bad_invocations:
            with self.subTest(invocation=invocation):
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
{invocation}
"""
                proc = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    env=self._base_env(),
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)

    def test_caller_scripts_use_explicit_env_and_isolate_password(
        self,
    ) -> None:
        install_sh = (REPO_ROOT / "bin" / "install.sh").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("export USERNAME PASSWORD", install_sh)
        self.assertNotIn("export PASSWORD", install_sh)
        self.assertIn('--env "USERNAME=${USERNAME}"', install_sh)
        self.assertIn("< <(printf '%s\\n' \"${PASSWORD}\")", install_sh)
        ansible_pos = install_sh.index("run_verified_ansible")
        passwd_stdin_pos = install_sh.index('passwd --stdin -- "${USERNAME}"')
        split_chroot_pos = install_sh.index('--env "USERNAME=${USERNAME}"')
        self.assertLess(ansible_pos, split_chroot_pos)
        self.assertLess(split_chroot_pos, passwd_stdin_pos)

        for script_name in ("build-gce.sh", "build-oci.sh"):
            content = (REPO_ROOT / "bin" / script_name).read_text(
                encoding="utf-8"
            )
            self.assertNotIn("export IMAGE_USER IMAGE_SSH_PUBLIC_KEY", content)
            self.assertIn(
                '--env "IMAGE_SSH_PUBLIC_KEY=${IMAGE_SSH_PUBLIC_KEY}"', content
            )
            self.assertIn('--env "IMAGE_USER=${IMAGE_USER}"', content)


if __name__ == "__main__":
    unittest.main()
