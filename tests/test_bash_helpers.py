"""Offline unit tests for extracted Bash helpers in lib/{common,build}.sh."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_SH = REPO_ROOT / "lib" / "common.sh"
BUILD_SH = REPO_ROOT / "lib" / "build.sh"


def _run_bash(
    script: str,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy()
    run_env.setdefault("S3_ACCESS_KEY_ID", "test-key")
    run_env.setdefault("S3_BUCKET_NAME", "test-bucket")
    run_env.setdefault("S3_ENDPOINT", "https://s3.example.test")
    run_env.setdefault("S3_REGION", "us-east-1")
    run_env.setdefault("S3_RO_SECRET_ACCESS_KEY", "test-ro-secret")
    if env:
        run_env.update(env)
    cmd = ["bash", "-euo", "pipefail", "-c", script, "test"]
    if args:
        cmd.extend(args)
    return subprocess.run(
        cmd,
        check=False,
        env=run_env,
        text=True,
        capture_output=True,
    )


def _source_common() -> str:
    return (
        f'source "{COMMON_SH}"\n'
        "trap - EXIT\n"
    )


def _source_build() -> str:
    return (
        f'source "{COMMON_SH}"\n'
        f'source "{BUILD_SH}"\n'
        "trap - EXIT\n"
    )


class TestParseChrootRunOptions(unittest.TestCase):
    def test_parses_env_and_double_dash_positional_args(self) -> None:
        script = _source_common() + """
declare -a parsed_env=()
declare -a parsed_args=()
_parse_chroot_run_options "my_caller" parsed_env parsed_args \
    --env FOO=bar --env BAZ=1 -- --weird-root "echo hi"
printf 'env0=%s\\n' "${parsed_env[0]}"
printf 'env1=%s\\n' "${parsed_env[1]}"
printf 'argc=%d\\n' "${#parsed_args[@]}"
printf 'arg0=%s\\n' "${parsed_args[0]}"
printf 'arg1=%s\\n' "${parsed_args[1]}"
"""
        res = _run_bash(script)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("env0=FOO=bar", res.stdout)
        self.assertIn("env1=BAZ=1", res.stdout)
        self.assertIn("argc=2", res.stdout)
        self.assertIn("arg0=--weird-root", res.stdout)
        self.assertIn("arg1=echo hi", res.stdout)

    def test_rejects_invalid_options_with_caller_name(self) -> None:
        cases = [
            ("--env", "my_caller: --env requires a KEY=VALUE argument"),
            ("--env 1BAD=x /root true", "Invalid chroot --env argument"),
            ("--bogus /root true", "my_caller: unknown option: --bogus"),
            ("/root", "my_caller: requires target_root and command arguments"),
        ]
        for raw_args, expected in cases:
            with self.subTest(args=raw_args):
                script = _source_common() + f"""
declare -a parsed_env=()
declare -a parsed_args=()
_parse_chroot_run_options "my_caller" parsed_env parsed_args {raw_args}
"""
                res = _run_bash(script)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected, res.stderr)


class TestParseProfileVars(unittest.TestCase):
    def test_defaults_repo_and_splits_explicit_repo(self) -> None:
        script = _source_common() + """
repo=""
repo_profile=""
parse_profile_vars "default/linux/amd64/23.0" repo repo_profile
printf '%s|%s\\n' "${repo}" "${repo_profile}"
parse_profile_vars "automatic-journey:amd64/x86-64-v3/gnome" repo repo_profile
printf '%s|%s\\n' "${repo}" "${repo_profile}"
"""
        res = _run_bash(script)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            res.stdout.splitlines(),
            [
                "gentoo|default/linux/amd64/23.0",
                "automatic-journey|amd64/x86-64-v3/gnome",
            ],
        )

    def test_rejects_invalid_repo_and_traversal(self) -> None:
        for bad in ("../bad:amd64/v3", "automatic-journey:../escape", ""):
            with self.subTest(profile=bad):
                script = _source_common() + """
repo=""
repo_profile=""
parse_profile_vars "$1" repo repo_profile
"""
                res = _run_bash(script, args=[bad])
                self.assertNotEqual(res.returncode, 0)


class TestAtomicChrootFileWriters(unittest.TestCase):
    def test_all_four_writers_and_error_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            (root / "etc").mkdir(parents=True)
            (root / "etc" / "subdir").mkdir()
            src = Path(tmp) / "src.txt"
            src.write_text("installed-body\n", encoding="utf-8")

            script = _source_common() + """
root="$1"
src="$2"
chroot_create_empty_file "${root}" "${root}/etc/empty" "0600"
chroot_create_file "${root}" "${root}/etc/conf" "line1" "0640"
chroot_append_file "${root}" "${root}/etc/conf" "line2"
chroot_install_file "${root}" "${src}" "${root}/etc/copied" "0644"
"""
            res = _run_bash(script, args=[str(root), str(src)])
            self.assertEqual(res.returncode, 0, res.stderr)

            empty_file = root / "etc" / "empty"
            conf_file = root / "etc" / "conf"
            copied_file = root / "etc" / "copied"

            self.assertEqual(empty_file.read_text(encoding="utf-8"), "")
            self.assertEqual(stat.S_IMODE(empty_file.stat().st_mode), 0o600)
            self.assertEqual(
                conf_file.read_text(encoding="utf-8"), "line1\nline2\n"
            )
            self.assertEqual(stat.S_IMODE(conf_file.stat().st_mode), 0o640)
            self.assertEqual(
                copied_file.read_text(encoding="utf-8"), "installed-body\n"
            )
            self.assertEqual(list((root / "etc").glob(".fluffy-tmp.*")), [])

            # Reject directory overwrite and symlink append.
            link = root / "etc" / "link"
            link.symlink_to("conf")
            fail_dir = _run_bash(
                _source_common()
                + 'chroot_create_file "$1" "$1/etc/subdir" "x"\n',
                args=[str(root)],
            )
            self.assertNotEqual(fail_dir.returncode, 0)
            fail_link = _run_bash(
                _source_common()
                + 'chroot_append_file "$1" "$1/etc/link" "x"\n',
                args=[str(root)],
            )
            self.assertNotEqual(fail_link.returncode, 0)


class TestStreamAndSignAndPublishRollback(unittest.TestCase):
    def test_stream_and_sign_stdin_file_and_sink_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "out.bin"
            sig1 = Path(tmp) / "out.sig"
            sink_out = Path(tmp) / "sink.bin"
            sig2 = Path(tmp) / "sink.sig"

            script = _source_build() + """
sign_file() {
    local sig="$2"
    cat > "${sig}"
}
printf 'hello-file' | _stream_and_sign_stdin "$1" "$2"
printf 'hello-sink' | _stream_and_sign_stdin "$3" "" dd status=none of="$4"
"""
            res = _run_bash(
                script,
                args=[str(sig1), str(out_file), str(sig2), str(sink_out)],
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(out_file.read_text(encoding="utf-8"), "hello-file")
            self.assertEqual(sig1.read_text(encoding="utf-8"), "hello-file")
            self.assertEqual(sink_out.read_text(encoding="utf-8"), "hello-sink")
            self.assertEqual(sig2.read_text(encoding="utf-8"), "hello-sink")

    def test_publish_stage_archive_deletes_remote_object_on_sign_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "file.txt").write_text("payload\n", encoding="utf-8")
            delete_log = Path(tmp) / "deletes.log"
            copy_log = Path(tmp) / "copies.log"

            script = _source_build() + f"""
import_signing_key() {{ :; }}
tar_create() {{ printf 'fake-tar-payload'; }}
sign_file() {{
    cat > /dev/null
    return 1
}}
s3_rclone() {{
    if [[ "$1" == "rcat" ]]; then
        cat > /dev/null
        return 0
    fi
    return 0
}}
s3_rclone_delete_files() {{
    local IFS=" "
    printf '%s\\n' "$*" >> "{delete_log}"
    return 0
}}
s3_rclone_copy_files() {{
    local IFS=" "
    printf '%s\\n' "$*" >> "{copy_log}"
    return 0
}}
publish_stage_archive "$1" "automatic-journey:amd64/v3/test" "stage3"
"""
            res = _run_bash(script, args=[str(root)])
            self.assertNotEqual(res.returncode, 0)
            self.assertTrue(delete_log.exists())
            deletes = delete_log.read_text(encoding="utf-8")
            self.assertIn("stage3-amd64-v3-test.tar.zst", deletes)
            self.assertFalse(copy_log.exists())

    def test_publish_stage_archive_deletes_remote_objects_on_sig_upload_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            delete_log = Path(tmp) / "deletes.log"

            script = _source_build() + f"""
import_signing_key() {{ :; }}
tar_create() {{ printf 'fake-tar-payload'; }}
sign_file() {{
    cat > "$2"
    return 0
}}
s3_rclone() {{
    if [[ "$1" == "rcat" ]]; then
        cat > /dev/null
        return 0
    fi
    return 0
}}
s3_rclone_copy_files() {{
    return 1
}}
s3_rclone_delete_files() {{
    local IFS=" "
    printf '%s\\n' "$*" >> "{delete_log}"
    return 0
}}
publish_stage_archive "$1" "automatic-journey:amd64/v3/test" "stage3"
"""
            res = _run_bash(script, args=[str(root)])
            self.assertNotEqual(res.returncode, 0)
            self.assertTrue(delete_log.exists())
            deletes = delete_log.read_text(encoding="utf-8")
            self.assertIn("stage3-amd64-v3-test.tar.zst", deletes)
            self.assertIn("stage3-amd64-v3-test.tar.zst.sig", deletes)


class TestCriuTailAndParallelHandoffHelpers(unittest.TestCase):
    def test_tail_safe_chroot_file_and_stop_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            safe_log = root / "ok.log"
            safe_log.write_text("lineA\nlineB\n", encoding="utf-8")
            outside = Path(tmp) / "secret.log"
            outside.write_text("TOP_SECRET\n", encoding="utf-8")
            evil_link = root / "evil.log"
            evil_link.symlink_to(outside)

            script = _source_build() + """
root="$1"
_tail_safe_chroot_file "${root}" "${root}/ok.log" 1 "Header line:"
_tail_safe_chroot_file "${root}" "${root}/evil.log" 5 "Should skip:"
_tail_safe_chroot_file "${root}" "${root}/evil.log" 5 "" "CRIU log file"
tail_pid=""
_tail_safe_chroot_file --follow "--lines=0" "${root}" "${root}/ok.log" tail_pid
if [[ -z "${tail_pid}" ]]; then
    echo "missing tail_pid" >&2
    exit 1
fi
sleep 0.1
_stop_chroot_log_tail "${tail_pid}"
if kill -0 "${tail_pid}" 2> /dev/null; then
    echo "tail_pid still running" >&2
    exit 1
fi
"""
            res = _run_bash(script, args=[str(root)])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("Header line:", res.stderr)
            self.assertIn("lineB", res.stderr)
            self.assertNotIn("TOP_SECRET", res.stderr)
            self.assertIn("Skipping unsafe chroot file:", res.stderr)
            self.assertIn("Skipping unsafe CRIU log file:", res.stderr)

    def test_upload_binpkgs_with_publish_success_and_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events = Path(tmp) / "events.log"
            script_ok = _source_build() + f"""
upload_mounted_binary_packages() {{
    printf 'upload\\n' >> "{events}"
    return 0
}}
unmount_binary_packages() {{
    printf 'unmount\\n' >> "{events}"
    return 0
}}
fake_publish() {{
    printf 'publish\\n' >> "{events}"
    return 0
}}
_upload_binpkgs_with_publish "/stage" "gentoo:default/linux/amd64/23.0" \
    "Test publish" fake_publish
"""
            res_ok = _run_bash(script_ok)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            lines = events.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[-1], "unmount")
            self.assertIn("upload", lines)
            self.assertIn("publish", lines)

            events_fail = Path(tmp) / "events_fail.log"
            script_fail = _source_build() + f"""
upload_mounted_binary_packages() {{
    exec sleep 5
}}
cancel_binary_packages_upload() {{
    printf 'cancel\\n' >> "{events_fail}"
    _terminate_background_worker "${{_binpkg_upload_pid}}"
    _binpkg_upload_pid=""
}}
unmount_binary_packages() {{
    printf 'unmount\\n' >> "{events_fail}"
    return 0
}}
fake_publish_fail() {{
    return 7
}}
_upload_binpkgs_with_publish "/stage" "gentoo:default/linux/amd64/23.0" \
    "Test publish" fake_publish_fail
"""
            res_fail = _run_bash(script_fail)
            self.assertEqual(res_fail.returncode, 7)
            self.assertEqual(
                events_fail.read_text(encoding="utf-8").splitlines(),
                ["cancel", "unmount"],
            )


if __name__ == "__main__":
    unittest.main()
