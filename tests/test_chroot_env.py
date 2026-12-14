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
            "chroot",
            f"""
printf '%s\\n' "$@" > "{args_out}"
shift
# Strip /bin/bash --login -e -c and run command directly without /etc/profile
exec /bin/bash -e -c "${{@: -1}}"
""",
        )

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
mount_chroot_filesystems() {{ :; }}
kill_chroot_processes() {{ :; }}
unmount_chroot_filesystems() {{ :; }}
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

        args = args_out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(args[0], str(self.target_root))
        self.assertEqual(args[1:5], ["/bin/bash", "--login", "-e", "-c"])

    def test_chroot_run_opt_in_env_passes_only_approved_vars(self) -> None:
        env_out = self.tmp / "optin.env"

        self._write_mock(
            "chroot",
            """
shift
exec /bin/bash -e -c "${@: -1}"
""",
        )

        ssh_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@example"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
mount_chroot_filesystems() {{ :; }}
kill_chroot_processes() {{ :; }}
unmount_chroot_filesystems() {{ :; }}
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
            "chroot",
            """
shift
exec /bin/bash -e -c "${@: -1}"
""",
        )

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
mount_chroot_filesystems() {{ :; }}
kill_chroot_processes() {{ :; }}
unmount_chroot_filesystems() {{ :; }}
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

    def test_chroot_run_ignores_untrusted_dot_criu_when_timeout_unset(
        self,
    ) -> None:
        (self.target_root / ".criu").mkdir(parents=True)
        criu_called = self.tmp / "criu.called"
        self._write_mock(
            "criu",
            f'printf "%s\\n" "$*" > "{criu_called}"\nexit 99\n',
        )
        self._write_mock(
            "chroot",
            """
shift
exec /bin/bash -e -c "${@: -1}"
""",
        )

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
mount_chroot_filesystems() {{ :; }}
kill_chroot_processes() {{ :; }}
unmount_chroot_filesystems() {{ :; }}
unset CHROOT_TIMEOUT CHROOT_CRIU_RESUME CRIU_DIR
chroot_run "{self.target_root}" "echo intended-command"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("intended-command", proc.stdout)
        self.assertFalse(criu_called.exists())

    def test_chroot_run_criu_requires_resume_flag_and_uses_sibling_dir(
        self,
    ) -> None:
        sibling_criu = self.tmp / ".rootfs.criu"
        sibling_criu.mkdir(mode=0o700)
        (sibling_criu / "stale.img").write_text("stale\n", encoding="utf-8")
        criu_args = self.tmp / "criu.args"
        unshare_called = self.tmp / "unshare.called"
        exit_file = self.target_root / "var" / "tmp" / ".fluffy-chroot.exit"

        self._write_mock(
            "criu",
            f"""
printf '%s\\n' "$@" > "{criu_args}"
pidfile=""
while (( $# > 0 )); do
    if [[ "$1" == "--pidfile" ]]; then
        pidfile="$2"
        shift 2
    else
        shift
    fi
done
sleep 0.2 &
printf '%s\\n' "$!" > "${{pidfile}}"
printf '0\\n' > "{exit_file}"
""",
        )
        self._write_mock(
            "unshare",
            f"""
printf 'called\\n' > "{unshare_called}"
printf '0\\n' > "{exit_file}"
""",
        )

        fresh_script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{ :; }}
kill_chroot_processes() {{ :; }}
is_chroot_process() {{ return 1; }}
unset CHROOT_CRIU_RESUME CRIU_DIR
CHROOT_TIMEOUT="10s" chroot_run "{self.target_root}" "echo fresh"
"""
        fresh = subprocess.run(
            ["bash", "-c", fresh_script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(fresh.returncode, 0, msg=fresh.stderr)
        self.assertTrue(unshare_called.exists())
        self.assertFalse(criu_args.exists())
        self.assertFalse(sibling_criu.exists())

        sibling_criu.mkdir(mode=0o700)
        resume_script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{ :; }}
kill_chroot_processes() {{ :; }}
unset CHROOT_TIMEOUT CRIU_DIR
CHROOT_CRIU_RESUME=1 chroot_run "{self.target_root}" "echo resumed"
"""
        resumed = subprocess.run(
            ["bash", "-c", resume_script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(resumed.returncode, 0, msg=resumed.stderr)
        args = criu_args.read_text(encoding="utf-8").splitlines()
        self.assertEqual(args[0], "restore")
        img_idx = args.index("--images-dir")
        self.assertEqual(args[img_idx + 1], str(sibling_criu.resolve()))

    def test_chroot_run_criu_rejects_criu_dir_inside_target_root(
        self,
    ) -> None:
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
prepare_criu_chroot_filesystem() {{ :; }}
CRIU_DIR="{self.target_root}/.criu" \\
    chroot_run_criu "{self.target_root}" "echo bad"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("must be outside chroot root", proc.stderr)

    def test_prepare_stage_environment_manages_host_criu_dir(self) -> None:
        stage_dir = self.tmp / "stage"
        stage_dir.mkdir()
        host_criu = self.tmp / ".stage.criu"
        host_criu.mkdir(mode=0o700)
        (stage_dir / ".criu").mkdir()

        fresh_script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
prepare_chroot_environment() {{ :; }}
prepare_stage_environment "{stage_dir}" "gentoo:amd64" 0 ""
"""
        fresh = subprocess.run(
            ["bash", "-c", fresh_script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertEqual(fresh.returncode, 0, msg=fresh.stderr)
        self.assertFalse(host_criu.exists())

        resume_script = f"""
set -euo pipefail
IFS=$'\\n\\t'
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
has_resume_stage() {{ return 0; }}
prepare_stage_environment "{stage_dir}" "gentoo:amd64" 1 "run-123"
"""
        resumed = subprocess.run(
            ["bash", "-c", resume_script],
            capture_output=True,
            env=self._base_env(),
            text=True,
            check=False,
        )
        self.assertNotEqual(resumed.returncode, 0)
        self.assertIn("CRIU checkpoint not found", resumed.stderr)


if __name__ == "__main__":
    unittest.main()
