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

try:
    from tests.helpers import REPO_ROOT, run_bash, write_mock_executable
except ModuleNotFoundError:
    from helpers import REPO_ROOT, run_bash, write_mock_executable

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
        return write_mock_executable(self.mock_bin, "rclone", body)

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

    def test_missing_or_empty_secrets_log_both_vars_without_rclone(
        self,
    ) -> None:
        called_file = self.tmp / "rclone.called"
        self._write_mock_rclone(f'printf "called\\n" > "{called_file}"\n')

        cases = (
            ("both_unset", {}),
            (
                "both_empty",
                {"S3_SECRET_ACCESS_KEY": "", "S3_RO_SECRET_ACCESS_KEY": ""},
            ),
            ("rw_empty_ro_unset", {"S3_SECRET_ACCESS_KEY": ""}),
            ("rw_unset_ro_empty", {"S3_RO_SECRET_ACCESS_KEY": ""}),
        )
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
s3_rclone version
"""
        for label, extra in cases:
            with self.subTest(case=label):
                called_file.unlink(missing_ok=True)
                env = self._base_env()
                env.update(extra)
                res = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(res.returncode, 1, msg=res.stderr)
                self.assertIn("ERROR:", res.stderr)
                self.assertIn("S3_SECRET_ACCESS_KEY", res.stderr)
                self.assertIn("S3_RO_SECRET_ACCESS_KEY", res.stderr)
                self.assertNotIn("unbound variable", res.stderr)
                self.assertFalse(called_file.exists())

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
        write_mock_executable(self.mock_bin, "rclone", body)

    def _run_bash(self, script: str) -> subprocess.CompletedProcess[str]:
        return run_bash(
            script,
            strict=False,
            mock_bin=self.mock_bin,
            tmpdir=self.tmp,
            extra_env={"S3_SECRET_ACCESS_KEY": "test-secret"},
        )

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

    def test_s3_rclone_batch_op_handles_empty_list_and_cleans_temp(
        self,
    ) -> None:
        call_log = self.tmp / "batch-calls.log"
        files_log = self.tmp / "batch-files.log"
        list_path_log = self.tmp / "batch-list-paths.log"
        self._write_mock_rclone(
            f"""
printf '%s\\n' "$*" >> "{call_log}"
prev=""
for arg in "$@"; do
    if [[ "${{prev}}" == "--files-from-raw" ]]; then
        printf '%s\\n' "${{arg}}" >> "{list_path_log}"
        cat "${{arg}}" >> "{files_log}"
    fi
    prev="${{arg}}"
done
if [[ " $* " == *" delete "* ]]; then
    exit 9
fi
"""
        )
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

_s3_rclone_batch_op copy ":s3:b" "/dst" --
[[ "${{#_active_temp_paths[@]}}" -eq 0 ]]

_s3_rclone_batch_op copy ":s3:b" "/dst" -- "a.tar.zst" "a.tar.zst.sig"
[[ "${{#_active_temp_paths[@]}}" -eq 0 ]]

rc=0
_s3_rclone_batch_op delete ":s3:b/resumes/" -- "old.gpg" || rc="${{?}}"
printf 'delete_rc=%s\\n' "${{rc}}"
printf 'tracked=%s\\n' "${{#_active_temp_paths[@]}}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("delete_rc=9", res.stdout)
        self.assertIn("tracked=0", res.stdout)

        calls = call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 2, msg=calls)
        self.assertIn(" copy --files-from-raw ", calls[0])
        self.assertIn(" --no-traverse :s3:b /dst", calls[0])
        self.assertIn(" delete --files-from-raw ", calls[1])
        self.assertIn(" --no-traverse :s3:b/resumes/", calls[1])
        self.assertEqual(
            files_log.read_text(encoding="utf-8").splitlines(),
            ["a.tar.zst", "a.tar.zst.sig", "old.gpg"],
        )
        for recorded in list_path_log.read_text(encoding="utf-8").splitlines():
            self.assertFalse(Path(recorded).exists())

    def test_s3_rclone_lsf_classifies_not_found_and_replays_errors(
        self,
    ) -> None:
        # Exit 0 returns captured stdout and cleans up stderr temp file.
        work_tmp = self.tmp / "lsf-ok-tmp"
        work_tmp.mkdir()
        self._write_mock_rclone("printf 'file1\\nfile2\\n'")
        script_ok = f"""
set -euo pipefail
IFS=$'\\n\\t'
export TMPDIR="{work_tmp}"
source "{REPO_ROOT}/lib/common.sh"

out=""
_s3_rclone_lsf out --files-only ":s3:bucket"
printf 'OUT:%s\\n' "${{out}}"
printf 'TRACKED:%s\\n' "${{#_active_temp_paths[@]}}"
"""
        res_ok = self._run_bash(script_ok)
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)
        self.assertIn("OUT:file1\nfile2\n", res_ok.stdout)
        self.assertIn("TRACKED:0", res_ok.stdout)
        self.assertEqual(list(work_tmp.iterdir()), [])

        # Exit 3 and 4 return 0 with empty output and no stderr replay.
        for nf_rc in (3, 4):
            with self.subTest(not_found_rc=nf_rc):
                nf_tmp = self.tmp / f"lsf-nf-{nf_rc}"
                nf_tmp.mkdir()
                self._write_mock_rclone(
                    f"printf 'not found msg\\n' >&2\nexit {nf_rc}"
                )
                script_nf = f"""
set -euo pipefail
IFS=$'\\n\\t'
export TMPDIR="{nf_tmp}"
source "{REPO_ROOT}/lib/common.sh"

out="stale"
_s3_rclone_lsf out --files-only ":s3:bucket"
[[ -z "${{out}}" ]]
[[ "${{#_active_temp_paths[@]}}" -eq 0 ]]
"""
                res_nf = self._run_bash(script_nf)
                self.assertEqual(res_nf.returncode, 0, msg=res_nf.stderr)
                self.assertNotIn("not found msg", res_nf.stderr)
                self.assertEqual(list(nf_tmp.iterdir()), [])

        # Exit 1 and 7 replay stderr, propagate exact rc, and clean up temp.
        for err_rc in (1, 7):
            with self.subTest(error_rc=err_rc):
                err_tmp = self.tmp / f"lsf-err-{err_rc}"
                err_tmp.mkdir()
                self._write_mock_rclone(
                    f"printf 'transport failure {err_rc}\\n' >&2\nexit {err_rc}"
                )
                script_err = f"""
set -euo pipefail
IFS=$'\\n\\t'
export TMPDIR="{err_tmp}"
source "{REPO_ROOT}/lib/common.sh"

out="stale"
rc=0
_s3_rclone_lsf out --files-only ":s3:bucket" || rc="${{?}}"
[[ -z "${{out}}" ]]
printf 'RC:%s TRACKED:%s\\n' "${{rc}}" "${{#_active_temp_paths[@]}}"
"""
                res_err = self._run_bash(script_err)
                self.assertEqual(res_err.returncode, 0, msg=res_err.stderr)
                self.assertIn(f"RC:{err_rc} TRACKED:0", res_err.stdout)
                self.assertIn(f"transport failure {err_rc}", res_err.stderr)
                self.assertEqual(list(err_tmp.iterdir()), [])

    def test_s3_stage_helpers_resolve_pointer_and_fallback(self) -> None:
        host_tmp = self.tmp / "stage-helper-tmp"
        host_tmp.mkdir()
        target_root = self.tmp / "stage-helper-root"
        target_root.mkdir()
        slug = "amd64-x86-64-v3-gnome"
        stage_file = f"stage3-{slug}.tar.zst"
        ptr_file = f"stage3-{slug}.latest.asc"
        expected_key = f"stages/{slug}/20260105T120000Z-1-2/{stage_file}"

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
export TMPDIR="{host_tmp}"
source "{REPO_ROOT}/lib/common.sh"

df() {{ printf 'Avail\\n8589934592\\n'; }}
chattr() {{ return 0; }}
verify_clearsigned_text() {{ cat; }}

dl_dir=""
_s3_create_stage_download_dir "{target_root}" dl_dir
[[ "${{dl_dir}}" == "{host_tmp}"/* ]]
[[ -d "${{dl_dir}}" ]]

# Pointer hit path
s3_rclone() {{
    if [[ "$1" == "lsf" ]]; then
        printf '%s\\n' "{ptr_file}"
    elif [[ "$1" == "cat" ]]; then
        printf '%s\\n' "{expected_key}"
    fi
}}
key=""
_s3_resolve_stage_archive_key "${{dl_dir}}" "{slug}" "{stage_file}" \\
    "{ptr_file}" key
printf 'PTR_KEY:%s\\n' "${{key}}"

# Legacy fallback path
s3_rclone() {{
    if [[ "$1" == "lsf" ]]; then
        return 4
    fi
}}
fallback_key=""
_s3_resolve_stage_archive_key "${{dl_dir}}" "{slug}" "{stage_file}" \\
    "{ptr_file}" fallback_key
printf 'FALLBACK_KEY:%s\\n' "${{fallback_key}}"

force_remove "${{dl_dir}}"
unregister_temp_path "${{dl_dir}}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn(f"PTR_KEY:{expected_key}", res.stdout)
        self.assertIn(f"FALLBACK_KEY:{stage_file}", res.stdout)
        self.assertIn("falling back to legacy root archive", res.stderr)

    def test_prune_old_stage_versions_handles_lsf_not_found_and_errors(
        self,
    ) -> None:
        # Not-found exit 3/4 returns 0 silently without warning.
        for nf_rc in (3, 4):
            with self.subTest(not_found_rc=nf_rc):
                self._write_mock_rclone(
                    f"printf 'dir not found\\n' >&2\nexit {nf_rc}"
                )
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

_prune_old_stage_versions "amd64-x86-64-v3-gnome" \\
    "stage3-amd64-x86-64-v3-gnome.tar.zst" "20260105T120000Z-1-2"
"""
                res = self._run_bash(script)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertNotIn(
                    "Failed to list old stage versions", res.stderr
                )
                self.assertNotIn("dir not found", res.stderr)

        # Transport error returns 0 with stderr replayed and warning logged.
        self._write_mock_rclone("printf 'S3 timeout\\n' >&2\nexit 7")
        script_err = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

_prune_old_stage_versions "amd64-x86-64-v3-gnome" \\
    "stage3-amd64-x86-64-v3-gnome.tar.zst" "20260105T120000Z-1-2"
"""
        res_err = self._run_bash(script_err)
        self.assertEqual(res_err.returncode, 0, msg=res_err.stderr)
        self.assertIn("S3 timeout", res_err.stderr)
        self.assertIn(
            "Failed to list old stage versions under", res_err.stderr
        )
        self.assertIn("(exit code 7)", res_err.stderr)


if __name__ == "__main__":
    unittest.main()
