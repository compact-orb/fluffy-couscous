#!/usr/bin/env python3
"""Unit tests verifying s3_rclone passes credentials via environment."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CANARY_SECRET = "CANARY_S3_SECRET_KEY_MARKER"
CANARY_RO_SECRET = "CANARY_S3_RO_SECRET_KEY_MARKER"


class TestS3RcloneCredentials(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="s3-rclone-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock_rclone(self, body: str) -> Path:
        path = self.mock_bin / "rclone"
        path.write_text(
            f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        env.pop("S3_SECRET_ACCESS_KEY", None)
        env.pop("S3_RO_SECRET_ACCESS_KEY", None)
        for key in list(env):
            if key.startswith("RCLONE_S3_"):
                env.pop(key, None)
        return env

    def test_secret_absent_from_proc_cmdline_and_present_in_env(self) -> None:
        pid_file = self.tmp / "rclone.pid"
        env_file = self.tmp / "rclone.env"
        args_file = self.tmp / "rclone.args"
        release_file = self.tmp / "release"

        self._write_mock_rclone(
            f"""
printf '%s\\n' "$$" > "{pid_file}"
printf '%s\\n' "$@" > "{args_file}"
printf 'RCLONE_S3_ACCESS_KEY_ID=%s\\n' "${{RCLONE_S3_ACCESS_KEY_ID:-}}" \\
    > "{env_file}"
printf 'RCLONE_S3_ENDPOINT=%s\\n' "${{RCLONE_S3_ENDPOINT:-}}" >> "{env_file}"
printf 'RCLONE_S3_NO_CHECK_BUCKET=%s\\n' "${{RCLONE_S3_NO_CHECK_BUCKET:-}}" \\
    >> "{env_file}"
printf 'RCLONE_S3_PROVIDER=%s\\n' "${{RCLONE_S3_PROVIDER:-}}" >> "{env_file}"
printf 'RCLONE_S3_REGION=%s\\n' "${{RCLONE_S3_REGION:-}}" >> "{env_file}"
printf 'RCLONE_S3_SECRET_ACCESS_KEY=%s\\n' \\
    "${{RCLONE_S3_SECRET_ACCESS_KEY:-}}" >> "{env_file}"
while [[ ! -f "{release_file}" ]]; do
    sleep 0.05
done
"""
        )

        env = self._base_env()
        env["S3_SECRET_ACCESS_KEY"] = CANARY_SECRET
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
s3_rclone version
"""
        proc = subprocess.Popen(
            ["bash", "-c", script],
            env=env,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() or not pid_file.read_text().strip():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)

            stub_pid = int(pid_file.read_text(encoding="utf-8").strip())
            cmdline_bytes = Path(f"/proc/{stub_pid}/cmdline").read_bytes()
            cmdline = cmdline_bytes.replace(b"\x00", b" ").decode(
                "utf-8", errors="replace"
            )
            self.assertNotIn(CANARY_SECRET, cmdline)
            self.assertNotIn("--s3-secret-access-key", cmdline)
        finally:
            release_file.write_text("go\n", encoding="utf-8")
            _, stderr = proc.communicate(timeout=5)

        self.assertEqual(proc.returncode, 0, msg=stderr)

        args = args_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            args,
            [
                "--checkers",
                "16",
                "--contimeout",
                "30s",
                "--low-level-retries",
                "10",
                "--multi-thread-streams",
                "16",
                "--retries",
                "5",
                "--retries-sleep",
                "5s",
                "--s3-chunk-size",
                "32M",
                "--s3-upload-concurrency",
                "8",
                "--timeout",
                "5m",
                "--transfers",
                "16",
                "--verbose",
                "version",
            ],
        )

        captured = dict(
            line.split("=", 1)
            for line in env_file.read_text(encoding="utf-8").splitlines()
        )
        self.assertEqual(captured["RCLONE_S3_SECRET_ACCESS_KEY"], CANARY_SECRET)
        self.assertEqual(captured["RCLONE_S3_NO_CHECK_BUCKET"], "true")
        self.assertEqual(captured["RCLONE_S3_PROVIDER"], "Other")
        self.assertTrue(captured["RCLONE_S3_ACCESS_KEY_ID"])
        self.assertTrue(captured["RCLONE_S3_ENDPOINT"])
        self.assertTrue(captured["RCLONE_S3_REGION"])

    def test_falls_back_to_ro_secret_and_scopes_env_inline(self) -> None:
        env_file = self.tmp / "rclone.env"
        self._write_mock_rclone(
            f"""
printf '%s\\n' "${{RCLONE_S3_SECRET_ACCESS_KEY:-}}" > "{env_file}"
"""
        )

        env = self._base_env()
        env["S3_RO_SECRET_ACCESS_KEY"] = CANARY_RO_SECRET
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
s3_rclone version
if [[ -v RCLONE_S3_SECRET_ACCESS_KEY ]]; then
    printf 'LEAKED\\n'
    exit 1
fi
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertEqual(
            env_file.read_text(encoding="utf-8").strip(), CANARY_RO_SECRET
        )

    def test_retry_command_succeeds_after_transient_failures(self) -> None:
        counter_file = self.tmp / "attempts.txt"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
flaky() {{
    local count=0
    if [[ -f "{counter_file}" ]]; then
        count="$(cat "{counter_file}")"
    fi
    count=$(( count + 1 ))
    printf '%d\\n' "${{count}}" > "{counter_file}"
    if (( count < 3 )); then
        return 7
    fi
    printf 'ok\\n'
}}
retry_command 3 0 flaky
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), "ok")
        self.assertEqual(counter_file.read_text(encoding="utf-8").strip(), "3")
        self.assertIn("attempt 1/3", res.stderr)
        self.assertIn("attempt 2/3", res.stderr)

    def test_retry_command_returns_last_exit_code_on_exhaustion(self) -> None:
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
always_fail() {{ return 42; }}
retry_command 2 0 always_fail
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(res.returncode, 42)
        self.assertIn("attempt 1/2", res.stderr)


class TestS3FailClosedChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="s3-fail-closed-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock_rclone(self, body: str) -> None:
        path = self.mock_bin / "rclone"
        path.write_text(
            f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n",
            encoding="utf-8",
        )
        path.chmod(0o755)

    def _run_bash(self, script: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        env["S3_SECRET_ACCESS_KEY"] = "test-secret"
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def test_has_resume_stage_distinguishes_not_found_from_s3_error(
        self,
    ) -> None:
        profile = "automatic-journey:amd64/x86-64-v3/gnome"
        expected = "stage3-amd64-x86-64-v3-gnome-resume-101.img.tar.zst.gpg"
        cases = [
            ("found", f'printf "%s\\n" "{expected}"', 0, 0, False),
            ("empty_lsf", "", 0, 1, False),
            (
                "rclone_dir_not_found",
                "printf 'dir not found\\n' >&2",
                3,
                1,
                False,
            ),
            (
                "rclone_file_not_found",
                "printf 'not found\\n' >&2",
                4,
                1,
                False,
            ),
            ("s3_auth_error", "printf 'AccessDenied\\n' >&2", 1, 2, True),
            (
                "s3_transport_error",
                "printf 'connection reset\\n' >&2",
                7,
                2,
                True,
            ),
        ]
        for label, body, rclone_rc, expected_rc, expect_err in cases:
            with self.subTest(case=label):
                self._write_mock_rclone(f"{body}\nexit {rclone_rc}")
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

rc=0
has_resume_stage "{profile}" "101" "stage3" || rc="$?"
exit "${{rc}}"
"""
                res = self._run_bash(script)
                self.assertEqual(res.returncode, expected_rc, msg=res.stderr)
                if expect_err:
                    self.assertIn("Failed to check resume stage", res.stderr)
                else:
                    self.assertNotIn("Failed to check resume stage", res.stderr)

    def test_list_and_resolve_propagate_s3_lsf_errors(self) -> None:
        profile = "automatic-journey:amd64/x86-64-v3/gnome"
        # Not-found exit codes (3, 4) yield empty list and resolve rc=1.
        for nf_rc in (3, 4):
            with self.subTest(not_found_rc=nf_rc):
                self._write_mock_rclone(
                    f"printf 'directory not found\\n' >&2\nexit {nf_rc}"
                )
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

out="$(list_resume_objects "202")"
[[ -z "${{out}}" ]]
profiles="$(list_resumable_profiles "202" "stage3" "{profile}")"
[[ -z "${{profiles}}" ]]
rc=0
resolve_resume_stage "{profile}" "202" "stage3" || rc="$?"
exit "${{rc}}"
"""
                res = self._run_bash(script)
                self.assertEqual(res.returncode, 1, msg=res.stderr)
                self.assertNotIn("Failed to list resume objects", res.stderr)

        # Transport/auth errors (e.g. exit 1, 7) propagate rc=2 everywhere.
        for err_rc in (1, 7):
            with self.subTest(error_rc=err_rc):
                self._write_mock_rclone(
                    f"printf 'S3 endpoint unreachable\\n' >&2\nexit {err_rc}"
                )
                for fn_call in (
                    'list_resume_objects "202"',
                    f'resolve_resume_stage "{profile}" "202" "stage3"',
                    f'list_resumable_profiles "202" "stage3" "{profile}"',
                ):
                    script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

rc=0
{fn_call} || rc="$?"
exit "${{rc}}"
"""
                    res = self._run_bash(script)
                    self.assertEqual(res.returncode, 2, msg=res.stderr)
                    self.assertIn("S3 endpoint unreachable", res.stderr)
                    self.assertIn("Failed to list resume objects", res.stderr)

    def test_clear_resume_stage_surfaces_s3_delete_errors(self) -> None:
        self._write_mock_rclone(
            "printf 'AccessDenied on delete\\n' >&2\nexit 1"
        )
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

clear_resume_stage "automatic-journey:amd64/x86-64-v3/gnome" "303" "stage3"
"""
        res = self._run_bash(script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("AccessDenied on delete", res.stderr)
        self.assertIn("Failed to delete resume snapshot(s)", res.stderr)


if __name__ == "__main__":
    unittest.main()
