#!/usr/bin/env python3
"""Regression tests for failure log collection and chroot env sanitization."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SECRET_ENV_VARS = (
    "SIGNING_KEY",
    "SECUREBOOT_KEY",
    "S3_SECRET_ACCESS_KEY",
    "S3_RO_SECRET_ACCESS_KEY",
    "STORAGETO_KEY",
    "SYNC_FORK_PAT",
)


class TestFailureLogsAndChrootEnv(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fluffy-sec-test-"))
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.fake_stage = self.tmp / "stage"
        self.fake_stage.mkdir()
        if shutil.which("zstd") is None:
            self._write_stub(
                "zstd",
                """
for arg in "$@"; do
    if [[ "${arg}" == "-d" || "${arg}" == "--decompress" ]]; then
        exec gzip -dc
    fi
done
exec gzip -c
""",
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_stub(self, name: str, body: str) -> Path:
        stub = self.bin_dir / name
        stub.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body,
                        encoding="utf-8")
        stub.chmod(0o755)
        return stub

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        if extra:
            env.update(extra)
        return env

    def test_upload_portage_failure_logs_excludes_env_and_skips_storageto(
        self,
    ) -> None:
        canary_temp = (
            self.fake_stage / "var" / "tmp" / "portage" / "app-misc"
            / "canary-1.0" / "temp"
        )
        canary_temp.mkdir(parents=True)
        (canary_temp / "environment").write_text(
            'declare -x SIGNING_KEY="CANARY_SIGNING_KEY_SECRET_MARKER"\n',
            encoding="utf-8",
        )
        (canary_temp / "environment.bz2").write_text(
            "CANARY_BZ2_SECRET_MARKER\n",
            encoding="utf-8",
        )
        (canary_temp / "build.log").write_text(
            "compiling app-misc/canary-1.0\nfailed as expected\n",
            encoding="utf-8",
        )

        storageto_log = self.tmp / "storageto-calls.log"
        rclone_log = self.tmp / "rclone-calls.log"
        captured_archive = self.tmp / "uploaded.tar.zst"

        self._write_stub(
            "storageto",
            f'printf "%s\\n" "$*" >> "{storageto_log}"\n',
        )
        self._write_stub(
            "rclone",
            f"""
printf "%s\\n" "$*" >> "{rclone_log}"
for arg in "$@"; do
    if [[ "${{arg}}" == *.tar.zst && -f "${{arg}}" ]]; then
        cp "${{arg}}" "{captured_archive}"
    fi
done
""",
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

STAGE_DIR="{self.fake_stage}" upload_portage_failure_logs 1
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env({
                "S3_SECRET_ACCESS_KEY": "INERT_S3_TEST_KEY",
                "STORAGETO_KEY": "INERT_STORAGETO_TEST_KEY",
            }),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        # Public storage.to must never be invoked for failure logs.
        self.assertFalse(
            storageto_log.exists(),
            msg="storageto must not be called by upload_portage_failure_logs",
        )

        # Private S3 upload must have received the archive.
        self.assertTrue(rclone_log.exists(), msg="rclone stub was not called")
        self.assertTrue(
            captured_archive.exists(),
            msg="rclone stub did not capture a .tar.zst archive",
        )

        # Inspect archive members and extracted contents.
        list_res = subprocess.run(
            ["tar", "--list", "--use-compress-program=zstd",
             f"--file={captured_archive}"],
            capture_output=True,
            check=True,
            env=self._base_env(),
            text=True,
        )
        members = list_res.stdout.splitlines()
        self.assertTrue(
            any(m.endswith("/canary-1.0/temp/build.log") for m in members),
            msg=f"build.log missing from archive members: {members}",
        )
        self.assertFalse(
            any(m.endswith("/environment") or m.endswith("/environment.bz2")
                for m in members),
            msg=f"environment dump leaked into archive: {members}",
        )

        extract_dir = self.tmp / "extracted"
        extract_dir.mkdir()
        subprocess.run(
            ["tar", "--extract", "--use-compress-program=zstd",
             f"--file={captured_archive}", f"--directory={extract_dir}"],
            check=True,
            env=self._base_env(),
        )
        for path in extract_dir.rglob("*"):
            if path.is_file():
                content = path.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn("CANARY_SIGNING_KEY_SECRET_MARKER", content)
                self.assertNotIn("CANARY_BZ2_SECRET_MARKER", content)

        # build.log tail is still printed to stderr for CI debugging.
        self.assertIn(
            "=== Failed package build.log (app-misc/canary-1.0) ===",
            res.stderr,
        )
        self.assertIn("failed as expected", res.stderr)

    def test_upload_failure_logs_without_build_log_preserves_other_tails(
        self,
    ) -> None:
        canary_temp = (
            self.fake_stage / "var" / "tmp" / "portage" / "app-misc"
            / "nobuildlog-1.0" / "temp"
        )
        canary_temp.mkdir(parents=True)
        (canary_temp / "environment").write_text(
            'declare -x SIGNING_KEY="CANARY_SIGNING_KEY_SECRET_MARKER"\n',
            encoding="utf-8",
        )

        var_log = self.fake_stage / "var" / "log"
        var_log.mkdir(parents=True)
        (var_log / "emerge.log").write_text(
            "emerge failed without build.log\n", encoding="utf-8"
        )
        (self.fake_stage / "var" / "tmp" / ".fluffy-chroot.log").write_text(
            "chroot diagnostic line\n", encoding="utf-8"
        )

        captured_archive = self.tmp / "uploaded-nolog.tar.zst"
        self._write_stub(
            "rclone",
            f"""
for arg in "$@"; do
    if [[ "${{arg}}" == *.tar.zst && -f "${{arg}}" ]]; then
        cp "${{arg}}" "{captured_archive}"
    fi
done
""",
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

STAGE_DIR="{self.fake_stage}" upload_portage_failure_logs 1
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env({"S3_SECRET_ACCESS_KEY": "INERT_S3_TEST_KEY"}),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("=== Last 50 lines of Portage emerge.log ===", res.stderr)
        self.assertIn("emerge failed without build.log", res.stderr)
        self.assertIn("=== Last 100 lines of chroot log ===", res.stderr)
        self.assertIn("chroot diagnostic line", res.stderr)

        list_res = subprocess.run(
            ["tar", "--list", "--use-compress-program=zstd",
             f"--file={captured_archive}"],
            capture_output=True,
            check=True,
            env=self._base_env(),
            text=True,
        )
        members = list_res.stdout.splitlines()
        self.assertTrue(any(m.endswith("emerge.log") for m in members))
        self.assertTrue(any(m.endswith(".fluffy-chroot.log") for m in members))
        self.assertFalse(any("environment" in m for m in members))

    def test_upload_failure_logs_skips_symlink_build_log(self) -> None:
        canary_temp = (
            self.fake_stage / "var" / "tmp" / "portage" / "app-misc"
            / "symlink-1.0" / "temp"
        )
        canary_temp.mkdir(parents=True)
        env_file = canary_temp / "environment"
        env_file.write_text(
            'declare -x SIGNING_KEY="CANARY_SIGNING_KEY_SECRET_MARKER"\n',
            encoding="utf-8",
        )
        (canary_temp / "build.log").symlink_to(env_file)

        rclone_log = self.tmp / "rclone-symlink.log"
        self._write_stub(
            "rclone",
            f'printf "%s\\n" "$*" >> "{rclone_log}"\n',
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

STAGE_DIR="{self.fake_stage}" upload_portage_failure_logs 1
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env({"S3_SECRET_ACCESS_KEY": "INERT_S3_TEST_KEY"}),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(rclone_log.exists())
        self.assertNotIn("CANARY_SIGNING_KEY_SECRET_MARKER", res.stderr)

    def test_chroot_run_strips_ci_secrets_and_preserves_safe_env(self) -> None:
        captured_env = self.tmp / "chroot-env.txt"
        self._write_stub(
            "unshare",
            f'env > "{captured_env}"\n',
        )

        secret_values = {
            name: f"CANARY_{name}_VALUE" for name in SECRET_ENV_VARS
        }
        extra_env = {
            **secret_values,
            "TERM": "xterm-256color",
            "GLIBC_TUNABLES": "glibc.malloc.check=1",
        }

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"

prepare_chroot_filesystem() {{ :; }}
kill_chroot_processes() {{ :; }}

chroot_run "{self.fake_stage}" "echo hello"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(extra_env),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        env_text = captured_env.read_text(encoding="utf-8")
        env_keys = {
            line.split("=", 1)[0]
            for line in env_text.splitlines()
            if "=" in line
        }

        for name, value in secret_values.items():
            self.assertNotIn(name, env_keys)
            self.assertNotIn(value, env_text)

        self.assertIn("HOME=/root", env_text.splitlines())
        self.assertIn("TERM=xterm-256color", env_text.splitlines())
        self.assertNotIn("GLIBC_TUNABLES", env_keys)

    def test_chroot_run_criu_strips_ci_secrets_and_preserves_tunables(
        self,
    ) -> None:
        (self.fake_stage / "var" / "tmp").mkdir(parents=True)
        captured_env = self.tmp / "criu-unshare-env.txt"
        captured_cmd = self.tmp / "criu-cmd.sh"
        cmd_file = self.fake_stage / "var" / "tmp" / ".fluffy-chroot-cmd.sh"
        exit_file = self.fake_stage / "var" / "tmp" / ".fluffy-chroot.exit"

        self._write_stub(
            "unshare",
            f"""
env > "{captured_env}"
cp "{cmd_file}" "{captured_cmd}"
printf '0\\n' > "{exit_file}"
""",
        )

        secret_values = {
            name: f"CANARY_{name}_VALUE" for name in SECRET_ENV_VARS
        }
        extra_env = {
            **secret_values,
            "TERM": "xterm-256color",
            "CRIU_CPU_CLAMP": "auto",
        }

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{
    local -n _d="$2"
    local -n _r="$3"
    _d=()
    _r=()
}}
is_chroot_process() {{ return 1; }}

chroot_run_criu "{self.fake_stage}" "echo criu-ok"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(extra_env),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        env_text = captured_env.read_text(encoding="utf-8")
        env_keys = {
            line.split("=", 1)[0]
            for line in env_text.splitlines()
            if "=" in line
        }

        for name, value in secret_values.items():
            self.assertNotIn(name, env_keys)
            self.assertNotIn(value, env_text)

        self.assertIn("HOME=/root", env_text.splitlines())
        self.assertIn("TERM=dumb", env_text.splitlines())

        cmd_text = captured_cmd.read_text(encoding="utf-8")
        self.assertIn('export TERM="dumb"', cmd_text)
        if platform.machine() == "x86_64":
            self.assertIn("export GLIBC_TUNABLES=", cmd_text)

    def test_upload_failure_logs_skips_leaf_symlinks_to_outside_files(
        self,
    ) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        canaries = {
            "var/log/emerge.log": "CANARY_OUTSIDE_EMERGE_LOG",
            "var/log/emerge-fetch.log": "CANARY_OUTSIDE_FETCH_LOG",
            "var/tmp/.fluffy-chroot.exit": "CANARY_OUTSIDE_EXIT_FILE",
            "var/tmp/.fluffy-chroot.log": "CANARY_OUTSIDE_CHROOT_LOG",
            ".criu/restore.log": "CANARY_OUTSIDE_CRIU_RESTORE",
            ".criu/dump.log": "CANARY_OUTSIDE_CRIU_DUMP",
        }
        for idx, (rel_path, marker) in enumerate(canaries.items()):
            canary_file = outside / f"host_canary_{idx}.txt"
            canary_file.write_text(f"{marker}\n", encoding="utf-8")
            link_path = self.fake_stage / rel_path
            link_path.parent.mkdir(parents=True, exist_ok=True)
            link_path.symlink_to(canary_file)

        rclone_log = self.tmp / "rclone-leaf-symlink.log"
        self._write_stub(
            "rclone",
            f'printf "%s\\n" "$*" >> "{rclone_log}"\n',
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

STAGE_DIR="{self.fake_stage}" upload_portage_failure_logs 1
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env({"S3_SECRET_ACCESS_KEY": "INERT_S3_TEST_KEY"}),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(rclone_log.exists())
        for marker in canaries.values():
            self.assertNotIn(marker, res.stderr)
            self.assertNotIn(marker, res.stdout)
        self.assertIn("Skipping unsafe chroot file:", res.stderr)

    def test_upload_failure_logs_skips_symlinked_parent_dirs(self) -> None:
        sibling = self.tmp / "stage-other"
        (sibling / "portage" / "app-misc" / "evil-1.0" / "temp").mkdir(
            parents=True
        )
        markers = [
            "CANARY_SIBLING_BUILD_LOG",
            "CANARY_SIBLING_EMERGE_LOG",
            "CANARY_SIBLING_FETCH_LOG",
            "CANARY_SIBLING_EXIT_FILE",
            "CANARY_SIBLING_CHROOT_LOG",
        ]
        (
            sibling / "portage" / "app-misc" / "evil-1.0" / "temp"
            / "build.log"
        ).write_text(f"{markers[0]}\n", encoding="utf-8")
        (sibling / "emerge.log").write_text(
            f"{markers[1]}\n", encoding="utf-8"
        )
        (sibling / "emerge-fetch.log").write_text(
            f"{markers[2]}\n", encoding="utf-8"
        )
        (sibling / ".fluffy-chroot.exit").write_text(
            f"{markers[3]}\n", encoding="utf-8"
        )
        (sibling / ".fluffy-chroot.log").write_text(
            f"{markers[4]}\n", encoding="utf-8"
        )

        var_dir = self.fake_stage / "var"
        var_dir.mkdir(parents=True)
        (var_dir / "log").symlink_to(sibling)
        (var_dir / "tmp").symlink_to(sibling)

        rclone_log = self.tmp / "rclone-parent-symlink.log"
        self._write_stub(
            "rclone",
            f'printf "%s\\n" "$*" >> "{rclone_log}"\n',
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

STAGE_DIR="{self.fake_stage}" upload_portage_failure_logs 1
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env({"S3_SECRET_ACCESS_KEY": "INERT_S3_TEST_KEY"}),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(rclone_log.exists())
        for marker in markers:
            self.assertNotIn(marker, res.stderr)
            self.assertNotIn(marker, res.stdout)
        self.assertIn("Skipping unsafe chroot file:", res.stderr)

    def test_chroot_run_criu_rejects_symlinked_logs_and_exit_file(
        self,
    ) -> None:
        (self.fake_stage / "var" / "tmp").mkdir(parents=True)
        outside = self.tmp / "criu-outside"
        outside.mkdir()
        canary_exit = outside / "exit.txt"
        canary_exit.write_text("0\n", encoding="utf-8")
        canary_log = outside / "log.txt"
        canary_log.write_text("CANARY_CRIU_OUTSIDE_LOG\n", encoding="utf-8")
        canary_restore = outside / "restore.txt"
        canary_restore.write_text(
            "CANARY_CRIU_OUTSIDE_RESTORE\n", encoding="utf-8"
        )

        exit_file = self.fake_stage / "var" / "tmp" / ".fluffy-chroot.exit"
        log_file = self.fake_stage / "var" / "tmp" / ".fluffy-chroot.log"
        criu_dir = self.fake_stage / ".criu"

        self._write_stub(
            "unshare",
            f"""
sleep 0.4 &
child_pid="$!"
sleep 0.15
rm -f "{exit_file}" "{log_file}"
ln -s "{canary_exit}" "{exit_file}"
ln -s "{canary_log}" "{log_file}"
mkdir -p "{criu_dir}"
ln -s "{canary_restore}" "{criu_dir}/restore.log"
wait "${{child_pid}}"
""",
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{
    local -n _d="$2"
    local -n _r="$3"
    _d=()
    _r=()
}}
is_chroot_process() {{ return 0; }}
kill_chroot_processes() {{ :; }}

chroot_run_criu "{self.fake_stage}" "echo ignored"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("CANARY_CRIU_OUTSIDE_LOG", res.stdout)
        self.assertNotIn("CANARY_CRIU_OUTSIDE_LOG", res.stderr)
        self.assertNotIn("CANARY_CRIU_OUTSIDE_RESTORE", res.stdout)
        self.assertNotIn("CANARY_CRIU_OUTSIDE_RESTORE", res.stderr)
        self.assertIn("Skipping unsafe chroot file:", res.stderr)

    def test_chroot_run_criu_rejects_non_integer_exit_file(self) -> None:
        (self.fake_stage / "var" / "tmp").mkdir(parents=True)
        exit_file = self.fake_stage / "var" / "tmp" / ".fluffy-chroot.exit"
        pwn_marker = self.tmp / "arith-pwned"

        self._write_stub(
            "unshare",
            f"""
printf 'a[$(touch "{pwn_marker}")]\\n' > "{exit_file}"
""",
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{
    local -n _d="$2"
    local -n _r="$3"
    _d=()
    _r=()
}}
is_chroot_process() {{ return 1; }}
kill_chroot_processes() {{ :; }}

chroot_run_criu "{self.fake_stage}" "echo ignored"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertFalse(pwn_marker.exists())
        self.assertIn("Invalid chroot exit code", res.stderr)

    def test_upload_failure_logs_collects_host_criu_logs_safely(self) -> None:
        outside = self.tmp / "host-criu-outside"
        outside.mkdir()
        canary = outside / "restore-canary.txt"
        canary.write_text("CANARY_HOST_CRIU_SYMLINK\n", encoding="utf-8")

        host_criu = self.tmp / ".stage.criu"
        host_criu.mkdir(mode=0o700)
        (host_criu / "dump.log").write_text("dump ok\n", encoding="utf-8")
        (host_criu / "restore.log").symlink_to(canary)

        captured_archive = self.tmp / "uploaded-criu-logs.tar.zst"
        self._write_stub(
            "rclone",
            f"""
for arg in "$@"; do
    if [[ "${{arg}}" == *.tar.zst && -f "${{arg}}" ]]; then
        cp "${{arg}}" "{captured_archive}"
    fi
done
""",
        )

        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

STAGE_DIR="{self.fake_stage}" upload_portage_failure_logs 1
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env({"S3_SECRET_ACCESS_KEY": "INERT_S3_TEST_KEY"}),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertNotIn("CANARY_HOST_CRIU_SYMLINK", res.stdout)
        self.assertNotIn("CANARY_HOST_CRIU_SYMLINK", res.stderr)
        self.assertIn("Skipping unsafe chroot file:", res.stderr)

        self.assertTrue(captured_archive.is_file())
        listed = subprocess.run(
            [
                "tar",
                "--file",
                str(captured_archive),
                "--list",
                "--use-compress-program=zstd",
            ],
            capture_output=True,
            check=True,
            env=self._base_env(),
            text=True,
        )
        self.assertIn(".stage.criu/dump.log", listed.stdout)
        self.assertNotIn("restore.log", listed.stdout)

    def test_upload_failure_logs_uses_zstd_level_3_and_allows_override(
        self,
    ) -> None:
        var_log = self.fake_stage / "var" / "log"
        var_log.mkdir(parents=True)
        (var_log / "emerge.log").write_text(
            "emerge failure compression test\n", encoding="utf-8"
        )

        real_zstd = shutil.which("zstd") or ""
        for label, extra_env, expected_args in (
            ("default", {}, "--threads=0 -3"),
            (
                "override",
                {"TAR_COMPRESS_PROGRAM": "zstd --threads=0 -6"},
                "--threads=0 -6",
            ),
        ):
            with self.subTest(case=label):
                zstd_log = self.tmp / f"zstd-{label}.log"
                captured = self.tmp / f"failure-{label}.tar.zst"
                self._write_stub(
                    "zstd",
                    f"""
printf '%s\\n' "$*" >> "{zstd_log}"
if [[ -n "{real_zstd}" ]]; then
    exec "{real_zstd}" "$@"
fi
for arg in "$@"; do
    if [[ "${{arg}}" == "-d" || "${{arg}}" == "--decompress" ]]; then
        exec gzip -dc
    fi
done
exec gzip -c
""",
                )
                self._write_stub(
                    "rclone",
                    f"""
for arg in "$@"; do
    if [[ "${{arg}}" == *.tar.zst && -f "${{arg}}" ]]; then
        cp "${{arg}}" "{captured}"
    fi
done
""",
                )
                unset_line = (
                    "unset TAR_COMPRESS_PROGRAM" if not extra_env else ""
                )
                script = f"""
set -euo pipefail
{unset_line}
required_commands=()
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

STAGE_DIR="{self.fake_stage}" upload_portage_failure_logs 1
"""
                run_env = {"S3_SECRET_ACCESS_KEY": "INERT_S3_TEST_KEY"}
                run_env.update(extra_env)
                res = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    check=False,
                    env=self._base_env(run_env),
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertTrue(captured.is_file())
                zstd_calls = zstd_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(zstd_calls, [expected_args])
                self.assertNotIn("--long=31", zstd_calls[0])
                self.assertNotIn("-9", zstd_calls[0])

                extract_dir = self.tmp / f"extract-{label}"
                extract_dir.mkdir()
                extract_script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

tar_extract "{captured}" "{extract_dir}"
"""
                extract_res = subprocess.run(
                    ["bash", "-c", extract_script],
                    capture_output=True,
                    check=False,
                    env=self._base_env(),
                    text=True,
                )
                self.assertEqual(
                    extract_res.returncode, 0, msg=extract_res.stderr
                )
                extracted = list(extract_dir.rglob("emerge.log"))
                self.assertEqual(len(extracted), 1)
                self.assertEqual(
                    extracted[0].read_text(encoding="utf-8"),
                    "emerge failure compression test\n",
                )


if __name__ == "__main__":
    unittest.main()
