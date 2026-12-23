#!/usr/bin/env python3
"""Unit and regression tests for batched native S3, aria2c, and storageto."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        REPO_ROOT,
        generate_gpg_keypair,
        kill_gpg,
        run_bash,
        write_mock_executable,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        generate_gpg_keypair,
        kill_gpg,
        run_bash,
        write_mock_executable,
    )

ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
ATTEMPT_ACTION_YML = ACTIONS_DIR / "run-resumable-attempt" / "action.yml"
BOOTSTRAP_SH = REPO_ROOT / "bin" / "bootstrap.sh"
IMAGE_SCRIPTS = [
    REPO_ROOT / "bin" / "build-gce.sh",
    REPO_ROOT / "bin" / "build-oci.sh",
    REPO_ROOT / "bin" / "build-ps4.sh",
    REPO_ROOT / "bin" / "build-install.sh",
]


class TestBatchTransfers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._gpg_tmp = Path(tempfile.mkdtemp(prefix="batch-transfers-gpg-"))
        cls._keygen_home = cls._gpg_tmp / "keygen-gnupg"
        try:
            cls._gpg_keypair = generate_gpg_keypair(
                cls._keygen_home,
                "Stage Stream Test <stage-stream@example.invalid>",
                export_secret=True,
                pub_path=cls._gpg_tmp / "signing-pub.asc",
            )
        except Exception:
            kill_gpg(cls._keygen_home)
            shutil.rmtree(cls._gpg_tmp, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        kill_gpg(cls._keygen_home)
        shutil.rmtree(cls._gpg_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="batch-transfers-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.call_log = self.tmp / "calls.log"
        self.order_log = self.tmp / "order.log"
        self.files_from_log = self.tmp / "files-from.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock_executable(self, name: str, body: str) -> Path:
        return write_mock_executable(self.mock_bin, name, body)

    def _run_bash(
        self, script: str, *, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = {"S3_SECRET_ACCESS_KEY": "test-secret"}
        if extra_env:
            env.update(extra_env)
        return run_bash(
            script,
            strict=False,
            mock_bin=self.mock_bin,
            tmpdir=self.tmp,
            extra_env=env,
        )

    def _install_mock_rclone(
        self,
        *,
        lsf_output: str = "",
        lsf_rc: int = 0,
        cat_output: str = "",
        cat_rc: int = 4,
        rcat_out: Path | None = None,
        copy_capture_dir: Path | None = None,
        fail_subcmd: str = "",
        fail_copy_call: int = 0,
        check_no_tar_zst: bool = False,
    ) -> None:
        lsf_file = self.tmp / "lsf-output.txt"
        lsf_file.write_text(lsf_output, encoding="utf-8")
        cat_file = self.tmp / "cat-output.txt"
        cat_file.write_text(cat_output, encoding="utf-8")
        copy_count_file = self.tmp / "copy-count.txt"
        copy_count_file.write_text("0\n", encoding="utf-8")
        rcat_target = str(rcat_out) if rcat_out is not None else "/dev/null"
        capture_dir = str(copy_capture_dir) if copy_capture_dir else ""
        check_flag = "1" if check_no_tar_zst else "0"
        self._write_mock_executable(
            "rclone",
            f"""
printf '%s\\n' "$*" >> "{self.call_log}"
printf 'rclone\\n' >> "{self.order_log}"
prev=""
subcmd=""
files_list=""
positional=()
for arg in "$@"; do
    if [[ "${{prev}}" == "--files-from-raw" ]]; then
        files_list="${{arg}}"
        cat "${{arg}}" >> "{self.files_from_log}"
    elif [[ "${{prev}}" == "--checkers" || \\
        "${{prev}}" == "--include" || \\
        "${{prev}}" == "--max-depth" || \\
        "${{prev}}" == "--multi-thread-streams" || \\
        "${{prev}}" == "--s3-chunk-size" || \\
        "${{prev}}" == "--s3-upload-concurrency" || \\
        "${{prev}}" == "--transfers" ]]; then
        :
    elif [[ -z "${{subcmd}}" && ( "${{arg}}" == "copy" || \\
        "${{arg}}" == "delete" || "${{arg}}" == "lsf" || \\
        "${{arg}}" == "rcat" || "${{arg}}" == "cat" ) ]]; then
        subcmd="${{arg}}"
    elif [[ -n "${{subcmd}}" && "${{arg}}" != -* ]]; then
        positional+=("${{arg}}")
    fi
    prev="${{arg}}"
done
if [[ "{check_flag}" == "1" ]]; then
    if [[ -n "$(find "${{TMPDIR}}" -name '*.tar.zst')" ]]; then
        printf 'FAIL: .tar.zst materialized on disk\\n' >&2
        exit 99
    fi
fi
if [[ -n "{fail_subcmd}" && "${{subcmd}}" == "{fail_subcmd}" ]]; then
    exit 1
fi
if [[ "${{subcmd}}" == "copy" ]]; then
    count="$(cat "{copy_count_file}")"
    count=$((count + 1))
    printf '%s\\n' "${{count}}" > "{copy_count_file}"
    if (( {fail_copy_call} > 0 && count == {fail_copy_call} )); then
        exit 1
    fi
fi
if [[ "${{subcmd}}" == "lsf" ]]; then
    if (( {lsf_rc} != 0 )); then
        printf 'lsf error\\n' >&2
        exit {lsf_rc}
    fi
    cat "{lsf_file}"
elif [[ "${{subcmd}}" == "cat" ]]; then
    if (( {cat_rc} != 0 )); then
        printf 'object not found\\n' >&2
        exit {cat_rc}
    fi
    cat "{cat_file}"
elif [[ "${{subcmd}}" == "rcat" ]]; then
    cat > "{rcat_target}"
elif [[ "${{subcmd}}" == "copy" && -n "{capture_dir}" && \\
    -n "${{files_list}}" && "${{#positional[@]}}" -ge 1 ]]; then
    src_dir="${{positional[0]}}"
    while IFS= read -r rel_file; do
        mkdir --parents "$(dirname "{capture_dir}/${{rel_file}}")"
        cp "${{src_dir}}/${{rel_file}}" "{capture_dir}/${{rel_file}}"
    done < "${{files_list}}"
fi
""",
        )

    def test_fetch_project_stage_batches_download_before_verify(self) -> None:
        cases = [
            ("empty_lsf_exit_0", "", 0),
            (
                "other_root_files_exit_0",
                "stage3-amd64-x86-64-v3-gnome.tar.zst\n"
                "stage3-amd64-x86-64-v3-gnome.latest.asc.bak\n",
                0,
            ),
            ("lsf_not_found_exit_3", "", 3),
            ("lsf_not_found_exit_4", "", 4),
        ]
        for label, lsf_output, lsf_rc in cases:
            with self.subTest(case=label):
                self._reset_logs()
                self._install_mock_rclone(
                    lsf_output=lsf_output, lsf_rc=lsf_rc, cat_rc=0
                )
                target_root = self.tmp / f"stage-{label}"
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

verify_file() {{
    printf 'verify:%s:%s:%s\\n' "$(basename "$1")" "$(basename "$2")" \\
        "$(basename "$3")" >> "{self.order_log}"
}}
tar_extract() {{
    printf 'extract:%s\\n' "$(basename "$1")" >> "{self.order_log}"
}}

fetch_project_stage "{target_root}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
                res = self._run_bash(script)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertIn("falling back to legacy root archive", res.stderr)

                calls = self.call_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(calls), 2, msg=calls)
                self.assertIn(" lsf --files-only --max-depth 1 ", calls[0])
                self.assertNotIn(" cat ", "\n".join(calls))
                self.assertIn("--checkers 16", calls[1])
                self.assertIn("--multi-thread-streams 16", calls[1])
                self.assertIn("--s3-chunk-size 32M", calls[1])
                self.assertIn("--s3-upload-concurrency 8", calls[1])
                self.assertIn("--transfers 16", calls[1])
                self.assertIn(" copy ", calls[1])
                self.assertIn("--files-from-raw", calls[1])
                self.assertIn("--no-traverse", calls[1])

                files = self.files_from_log.read_text(
                    encoding="utf-8"
                ).splitlines()
                self.assertEqual(
                    files,
                    [
                        "stage3-amd64-x86-64-v3-gnome.tar.zst",
                        "stage3-amd64-x86-64-v3-gnome.tar.zst.sig",
                    ],
                )

                order = self.order_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(
                    order,
                    [
                        "rclone",
                        "rclone",
                        "verify:stage3-amd64-x86-64-v3-gnome.tar.zst.sig:"
                        "stage3-amd64-x86-64-v3-gnome.tar.zst:signing.asc",
                        "extract:stage3-amd64-x86-64-v3-gnome.tar.zst",
                    ],
                )

    def _install_mock_df(
        self, avail_output: str, *, exit_code: int = 0
    ) -> Path:
        df_log = self.tmp / "df.log"
        self._write_mock_executable(
            "df",
            f"""
printf '%s\\n' "$*" >> "{df_log}"
if (( {exit_code} != 0 )); then
    exit {exit_code}
fi
printf 'Avail\\n%s\\n' "{avail_output}"
""",
        )
        return df_log

    def _install_mock_chattr(self, *, exit_code: int = 0) -> Path:
        chattr_log = self.tmp / "chattr.log"
        self._write_mock_executable(
            "chattr",
            f"""
printf '%s\\n' "$*" >> "{chattr_log}"
printf 'chattr\\n' >> "{self.order_log}"
exit {exit_code}
""",
        )
        return chattr_log

    def _install_mock_rclone_stage(
        self, *, exit_code: int = 0, lsf_rc: int = 0, cat_rc: int = 4
    ) -> Path:
        dst_log = self.tmp / "rclone-dst.log"
        self._write_mock_executable(
            "rclone",
            f"""
printf '%s\\n' "$*" >> "{self.call_log}"
for arg in "$@"; do
    if [[ "${{arg}}" == "lsf" ]]; then
        exit {lsf_rc}
    elif [[ "${{arg}}" == "cat" ]]; then
        exit {cat_rc}
    fi
done
printf 'rclone\\n' >> "{self.order_log}"
dst="${{@: -1}}"
printf '%s\\n' "${{dst}}" >> "{dst_log}"
prev=""
for arg in "$@"; do
    if [[ "${{prev}}" == "--files-from-raw" ]]; then
        while IFS= read -r fname; do
            mkdir --parents "$(dirname "${{dst}}/${{fname}}")"
            printf 'dummy' > "${{dst}}/${{fname}}"
        done < "${{arg}}"
    fi
    prev="${{arg}}"
done
exit {exit_code}
""",
        )
        return dst_log

    def _reset_logs(self) -> None:
        for name in (
            "calls.log",
            "order.log",
            "files-from.log",
            "df.log",
            "chattr.log",
            "rclone-dst.log",
        ):
            log_path = self.tmp / name
            if log_path.exists():
                log_path.unlink()

    def test_fetch_project_stage_uses_host_tmp_and_chattr_when_space_ok(
        self,
    ) -> None:
        host_tmp = self.tmp / "host-tmp"
        host_tmp.mkdir()
        target_root = self.tmp / "stage-host"

        df_log = self._install_mock_df("4294967296")
        chattr_log = self._install_mock_chattr(exit_code=0)
        dst_log = self._install_mock_rclone_stage(exit_code=0)

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

verify_file() {{
    printf 'verify:%s:%s\\n' "$(basename "$1")" "$(basename "$2")" \
        >> "{self.order_log}"
}}
tar_extract() {{
    printf 'extract:%s\\n' "$(basename "$1")" >> "{self.order_log}"
}}

fetch_project_stage "{target_root}" \
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
        res = self._run_bash(script, extra_env={"TMPDIR": str(host_tmp)})
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        df_calls = df_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(df_calls), 1)
        self.assertIn("--block-size=1 --output=avail", df_calls[0])
        self.assertIn(str(host_tmp), df_calls[0])

        dst_dir = Path(dst_log.read_text(encoding="utf-8").strip())
        self.assertEqual(dst_dir.parent, host_tmp)
        self.assertFalse(dst_dir.exists())
        self.assertEqual(list(host_tmp.iterdir()), [])
        self.assertFalse((target_root / "var" / "tmp").exists())

        chattr_calls = chattr_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(chattr_calls, [f"+C {dst_dir}"])

        order = self.order_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            order,
            [
                "chattr",
                "rclone",
                "verify:stage3-amd64-x86-64-v3-gnome.tar.zst.sig:"
                "stage3-amd64-x86-64-v3-gnome.tar.zst",
                "extract:stage3-amd64-x86-64-v3-gnome.tar.zst",
            ],
        )

    def test_fetch_project_stage_falls_back_to_target_var_tmp(self) -> None:
        cases = [
            ("low_space", "4294967295", 0),
            ("empty_df", "", 0),
            ("non_numeric_df", "invalid", 0),
            ("df_error", "8589934592", 1),
        ]
        for label, avail, df_rc in cases:
            with self.subTest(case=label):
                self._reset_logs()
                host_tmp = self.tmp / f"host-{label}"
                host_tmp.mkdir()
                target_root = self.tmp / f"stage-{label}"

                self._install_mock_df(avail, exit_code=df_rc)
                chattr_log = self._install_mock_chattr(exit_code=0)
                dst_log = self._install_mock_rclone_stage(exit_code=0)

                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

verify_file() {{
    printf 'verify\\n' >> "{self.order_log}"
}}
tar_extract() {{
    printf 'extract\\n' >> "{self.order_log}"
}}

fetch_project_stage "{target_root}" \
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
                res = self._run_bash(
                    script, extra_env={"TMPDIR": str(host_tmp)}
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

                dst_dir = Path(dst_log.read_text(encoding="utf-8").strip())
                self.assertEqual(dst_dir.parent, target_root / "var" / "tmp")
                self.assertFalse(dst_dir.exists())
                self.assertEqual(list(host_tmp.iterdir()), [])

                chattr_calls = chattr_log.read_text(
                    encoding="utf-8"
                ).splitlines()
                self.assertEqual(chattr_calls, [f"+C {dst_dir}"])

                order = self.order_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(
                    order, ["chattr", "rclone", "verify", "extract"]
                )

    def test_fetch_project_stage_ignores_chattr_failure_on_non_btrfs(
        self,
    ) -> None:
        host_tmp = self.tmp / "host-non-btrfs"
        host_tmp.mkdir()
        target_root = self.tmp / "stage-non-btrfs"

        self._install_mock_df("8589934592")
        chattr_log = self._install_mock_chattr(exit_code=1)
        dst_log = self._install_mock_rclone_stage(exit_code=0)

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

verify_file() {{
    printf 'verify\\n' >> "{self.order_log}"
}}
tar_extract() {{
    printf 'extract\\n' >> "{self.order_log}"
}}

fetch_project_stage "{target_root}" \
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
        res = self._run_bash(script, extra_env={"TMPDIR": str(host_tmp)})
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        dst_dir = Path(dst_log.read_text(encoding="utf-8").strip())
        self.assertEqual(dst_dir.parent, host_tmp)
        self.assertFalse(dst_dir.exists())
        chattr_calls = chattr_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(chattr_calls, [f"+C {dst_dir}"])
        order = self.order_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(order, ["chattr", "rclone", "verify", "extract"])

    def test_fetch_project_stage_cleans_up_download_dir_on_failure(
        self,
    ) -> None:
        cases = [
            ("rclone_host_tmp", "8589934592", 23, 0, 0, ["chattr", "rclone"]),
            (
                "verify_host_tmp",
                "8589934592",
                0,
                17,
                0,
                ["chattr", "rclone", "verify"],
            ),
            (
                "extract_fallback",
                "1024",
                0,
                0,
                19,
                ["chattr", "rclone", "verify", "extract"],
            ),
        ]
        for (
            label,
            avail,
            rclone_rc,
            verify_rc,
            extract_rc,
            expected_order,
        ) in cases:
            with self.subTest(case=label):
                self._reset_logs()
                host_tmp = self.tmp / f"host-{label}"
                host_tmp.mkdir()
                target_root = self.tmp / f"stage-{label}"

                self._install_mock_df(avail)
                self._install_mock_chattr(exit_code=0)
                dst_log = self._install_mock_rclone_stage(exit_code=rclone_rc)

                expected_rc = rclone_rc or verify_rc or extract_rc
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

verify_file() {{
    printf 'verify\\n' >> "{self.order_log}"
    return {verify_rc}
}}
tar_extract() {{
    printf 'extract\\n' >> "{self.order_log}"
    return {extract_rc}
}}

fetch_project_stage "{target_root}" \
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
                res = self._run_bash(
                    script, extra_env={"TMPDIR": str(host_tmp)}
                )
                self.assertEqual(res.returncode, expected_rc)

                dst_dir = Path(dst_log.read_text(encoding="utf-8").strip())
                self.assertFalse(dst_dir.exists())
                order = self.order_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(order, expected_order)

    def test_common_required_commands_includes_df_sorted(self) -> None:
        common_text = (REPO_ROOT / "lib" / "common.sh").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"required_commands\+=\(\n(.*?)\n\)", common_text, flags=re.DOTALL
        )
        self.assertIsNotNone(match)
        commands = re.findall(r'"([^"]+)"', match.group(1))
        self.assertIn("df", commands)
        self.assertEqual(commands, sorted(commands))

    def test_publish_stage_archive_signs_then_batches_upload(self) -> None:
        capture_dir = self.tmp / "captured"
        capture_dir.mkdir()
        rcat_out = capture_dir / "stage3-amd64-x86-64-v3-gnome.tar.zst"
        self._install_mock_rclone(
            rcat_out=rcat_out,
            copy_capture_dir=capture_dir,
            check_no_tar_zst=True,
        )
        target_root = self.tmp / "stage"
        target_root.mkdir()
        work_tmp = self.tmp / "work-tmp"
        work_tmp.mkdir()
        tar_arg_log = self.tmp / "tar-arg.log"
        sign_arg_log = self.tmp / "sign-arg.log"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

import_signing_key() {{ :; }}
tar_create() {{
    printf '%s\\n' "$1" > "{tar_arg_log}"
    printf 'streamed-archive-bytes'
}}
sign_file() {{
    printf '%s\\n' "$1" > "{sign_arg_log}"
    local payload
    payload="$(cat)"
    printf 'sig:%s' "${{payload}}" > "$2"
}}
clearsign_text() {{
    local payload
    payload="$(cat)"
    printf 'clearsigned:%s\\n' "${{payload}}" > "$1"
}}

publish_stage_archive "{target_root}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
        res = self._run_bash(script, extra_env={"TMPDIR": str(work_tmp)})
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        self.assertEqual(
            tar_arg_log.read_text(encoding="utf-8").strip(), "-"
        )
        self.assertEqual(
            sign_arg_log.read_text(encoding="utf-8").strip(), "-"
        )

        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 4, msg=calls)
        for call in calls:
            self.assertIn("--checkers 16", call)
            self.assertIn("--multi-thread-streams 16", call)
            self.assertIn("--s3-chunk-size 32M", call)
            self.assertIn("--s3-upload-concurrency 8", call)
            self.assertIn("--transfers 16", call)
        self.assertIn(" rcat ", calls[0])
        self.assertRegex(
            calls[0],
            r"/stages/amd64-x86-64-v3-gnome/[0-9TZ-]+/"
            r"stage3-amd64-x86-64-v3-gnome\.tar\.zst$",
        )
        self.assertIn(" copy ", calls[1])
        self.assertIn("--files-from-raw", calls[1])
        self.assertIn("--no-traverse", calls[1])
        self.assertIn("/stages/amd64-x86-64-v3-gnome/", calls[1])
        self.assertIn(" copy ", calls[2])
        self.assertIn("--files-from-raw", calls[2])
        self.assertIn("--no-traverse", calls[2])
        self.assertIn(" lsf --dirs-only ", calls[3])

        files = self.files_from_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            files,
            [
                "stage3-amd64-x86-64-v3-gnome.tar.zst.sig",
                "stage3-amd64-x86-64-v3-gnome.latest.asc",
            ],
        )
        self.assertEqual(
            rcat_out.read_text(encoding="utf-8"),
            "streamed-archive-bytes",
        )
        sig_out = capture_dir / "stage3-amd64-x86-64-v3-gnome.tar.zst.sig"
        self.assertEqual(
            sig_out.read_text(encoding="utf-8"),
            "sig:streamed-archive-bytes",
        )
        ptr_out = capture_dir / "stage3-amd64-x86-64-v3-gnome.latest.asc"
        self.assertRegex(
            ptr_out.read_text(encoding="utf-8").strip(),
            r"^clearsigned:stages/amd64-x86-64-v3-gnome/[0-9TZ-]+/"
            r"stage3-amd64-x86-64-v3-gnome\.tar\.zst$",
        )
        self.assertEqual(list(work_tmp.rglob("*.tar.zst")), [])
        self.assertEqual(list(work_tmp.glob("tmp.*")), [])
        self.assertEqual(list(work_tmp.rglob("sign.fifo")), [])

    def test_publish_stage_archive_streams_and_verifies_gpg_signature(
        self,
    ) -> None:
        capture_dir = self.tmp / "captured-gpg"
        capture_dir.mkdir()
        stage_name = "stage3-amd64-x86-64-v3-gnome.tar.zst"
        pointer_name = "stage3-amd64-x86-64-v3-gnome.latest.asc"
        rcat_out = capture_dir / stage_name
        self._install_mock_rclone(
            rcat_out=rcat_out,
            copy_capture_dir=capture_dir,
            check_no_tar_zst=True,
        )
        target_root = self.tmp / "stage-root"
        (target_root / "etc").mkdir(parents=True)
        (target_root / "etc" / "os-release").write_text(
            "NAME=Gentoo\n", encoding="utf-8"
        )
        work_tmp = self.tmp / "gpg-work-tmp"
        work_tmp.mkdir()

        sec_key = self._gpg_keypair.secret_key
        assert sec_key is not None
        pub_key_file = self._gpg_keypair.pub_file

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

export TAR_COMPRESS_PROGRAM="gzip"
publish_stage_archive "{target_root}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
verify_file "{capture_dir}/{stage_name}.sig" \\
    "{capture_dir}/{stage_name}" "{pub_key_file}"
verified_key="$(verify_clearsigned_text "{pub_key_file}" \\
    < "{capture_dir}/{pointer_name}")"
printf '%s\\n' "${{verified_key}}" > "{capture_dir}/verified-key.txt"
"""
        res = self._run_bash(
            script,
            extra_env={
                "TMPDIR": str(work_tmp),
                "SIGNING_KEY": sec_key,
            },
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertTrue(rcat_out.is_file())
        self.assertTrue((capture_dir / f"{stage_name}.sig").is_file())
        self.assertTrue((capture_dir / pointer_name).is_file())
        verified_key = (capture_dir / "verified-key.txt").read_text(
            encoding="utf-8"
        ).strip()
        self.assertRegex(
            verified_key,
            r"^stages/amd64-x86-64-v3-gnome/[0-9TZ-]+/"
            r"stage3-amd64-x86-64-v3-gnome\.tar\.zst$",
        )
        self.assertEqual(list(work_tmp.rglob("*.tar.zst")), [])
        self.assertEqual(list(work_tmp.glob("tmp.*")), [])
        self.assertEqual(list(work_tmp.rglob("sign.fifo")), [])

    def test_publish_stage_archive_fails_closed_on_stage_errors(
        self,
    ) -> None:
        target_root = self.tmp / "stage-fail"
        target_root.mkdir()
        work_tmp = self.tmp / "fail-work-tmp"
        work_tmp.mkdir()
        cases = [
            (
                "tar_create",
                'tar_create() { printf "partial-bytes"; return 1; }',
                "",
                0,
                0,
            ),
            (
                "tee",
                "tee() { return 1; }",
                "",
                0,
                0,
            ),
            (
                "rclone_rcat",
                "",
                "rcat",
                0,
                0,
            ),
            (
                "sign_file",
                "sign_file() { return 1; }",
                "",
                0,
                0,
            ),
            (
                "rclone_copy_sig",
                "",
                "",
                1,
                1,
            ),
            (
                "clearsign_text",
                "clearsign_text() { return 1; }",
                "",
                0,
                1,
            ),
            (
                "rclone_copy_pointer",
                "",
                "",
                2,
                2,
            ),
        ]
        for (
            stage,
            extra_stub,
            fail_subcmd,
            fail_copy_call,
            expected_copy_calls,
        ) in cases:
            with self.subTest(stage=stage):
                self.call_log.unlink(missing_ok=True)
                self.files_from_log.unlink(missing_ok=True)
                self.order_log.unlink(missing_ok=True)
                self._install_mock_rclone(
                    fail_subcmd=fail_subcmd, fail_copy_call=fail_copy_call
                )
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

import_signing_key() {{ :; }}
tar_create() {{ printf 'archive-bytes'; }}
sign_file() {{ cat > /dev/null; printf 'sig' > "$2"; }}
clearsign_text() {{ cat > "$1"; }}
{extra_stub}

if publish_stage_archive "{target_root}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"; then
    exit 0
fi
exit 42
"""
                res = self._run_bash(
                    script, extra_env={"TMPDIR": str(work_tmp)}
                )
                self.assertEqual(res.returncode, 42, msg=res.stderr)
                calls = (
                    self.call_log.read_text(encoding="utf-8").splitlines()
                    if self.call_log.exists()
                    else []
                )
                copy_calls = [c for c in calls if " copy " in c]
                self.assertEqual(
                    len(copy_calls), expected_copy_calls, msg=calls
                )
                # Partial immutable objects are cleaned up via delete.
                delete_calls = [c for c in calls if " delete " in c]
                self.assertEqual(len(delete_calls), 1, msg=calls)
                self.assertIn("/stages/amd64-x86-64-v3-gnome/", delete_calls[0])
                self.assertEqual(list(work_tmp.glob("tmp.*")), [])
                self.assertEqual(list(work_tmp.rglob("sign.fifo")), [])
                self.assertEqual(list(work_tmp.rglob("*.sig")), [])
                self.assertEqual(list(work_tmp.rglob("*.tar.zst")), [])

    def test_publish_stage_archive_prunes_old_versions_keeping_previous(
        self,
    ) -> None:
        existing_versions = "\n".join(
            [
                "20260101T000000Z-00001-00001/",
                "20260102T000000Z-00002-00002/",
                "20260103T000000Z-00003-00003/",
                "99991231T235959Z-99999-99999/",
            ]
        ) + "\n"
        self._install_mock_rclone(lsf_output=existing_versions)
        target_root = self.tmp / "stage-prune"
        target_root.mkdir()
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

import_signing_key() {{ :; }}
tar_create() {{ printf 'archive-bytes'; }}
sign_file() {{ cat > /dev/null; printf 'sig' > "$2"; }}
clearsign_text() {{ cat > "$1"; }}

publish_stage_archive "{target_root}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        delete_calls = [c for c in calls if " delete " in c]
        self.assertEqual(len(delete_calls), 1, msg=calls)
        self.assertTrue(
            delete_calls[0].endswith("/stages/amd64-x86-64-v3-gnome/")
        )
        files = self.files_from_log.read_text(encoding="utf-8").splitlines()
        pruned = [f for f in files if f.startswith("202601")]
        self.assertEqual(
            pruned,
            [
                "20260101T000000Z-00001-00001/"
                "stage3-amd64-x86-64-v3-gnome.tar.zst",
                "20260101T000000Z-00001-00001/"
                "stage3-amd64-x86-64-v3-gnome.tar.zst.sig",
                "20260102T000000Z-00002-00002/"
                "stage3-amd64-x86-64-v3-gnome.tar.zst",
                "20260102T000000Z-00002-00002/"
                "stage3-amd64-x86-64-v3-gnome.tar.zst.sig",
            ],
        )

    def test_fetch_project_stage_resolves_verified_pointer(self) -> None:
        pointer_name = "stage3-amd64-x86-64-v3-gnome.latest.asc"
        archive_key = (
            "stages/amd64-x86-64-v3-gnome/20260105T120000Z-11111-22222/"
            "stage3-amd64-x86-64-v3-gnome.tar.zst"
        )
        self._install_mock_rclone(
            lsf_output=f"other.tar.zst\r\n{pointer_name}\r\n",
            lsf_rc=0,
            cat_output=f"{archive_key}\n",
            cat_rc=0,
        )
        target_root = self.tmp / "stage-ptr"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

verify_clearsigned_text() {{
    printf 'verify_ptr:%s\\n' "$(basename "$1")" >> "{self.order_log}"
    cat
}}
verify_file() {{
    printf 'verify_file:%s:%s\\n' "$(basename "$1")" "$(basename "$2")" \\
        >> "{self.order_log}"
}}
tar_extract() {{
    printf 'extract:%s\\n' "$(basename "$1")" >> "{self.order_log}"
}}

fetch_project_stage "{target_root}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 3, msg=calls)
        self.assertIn(" lsf --files-only --max-depth 1 ", calls[0])
        self.assertIn(" cat ", calls[1])
        self.assertTrue(calls[1].endswith(f"/{pointer_name}"))
        self.assertIn(" copy ", calls[2])
        files = self.files_from_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(files, [archive_key, f"{archive_key}.sig"])
        order = self.order_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            order,
            [
                "rclone",
                "rclone",
                "verify_ptr:signing.asc",
                "rclone",
                "verify_file:stage3-amd64-x86-64-v3-gnome.tar.zst.sig:"
                "stage3-amd64-x86-64-v3-gnome.tar.zst",
                "extract:stage3-amd64-x86-64-v3-gnome.tar.zst",
            ],
        )

    def test_fetch_project_stage_fails_closed_on_pointer_errors(self) -> None:
        profile = "automatic-journey:amd64/x86-64-v3/gnome"
        pointer_name = "stage3-amd64-x86-64-v3-gnome.latest.asc"
        pointer_listing = f"{pointer_name}\n"
        cases = [
            ("lsf_transport_error", 7, "", 0, "", "", 7, 1),
            ("lsf_auth_error", 1, "", 0, "", "", 1, 1),
            ("cat_transport_error", 0, pointer_listing, 7, "", "", 7, 2),
            ("cat_auth_error", 0, pointer_listing, 1, "", "", 1, 2),
            ("cat_not_found_after_lsf", 0, pointer_listing, 4, "", "", 4, 2),
            ("empty_existing_pointer", 0, pointer_listing, 0, "", "", None, 2),
            (
                "bad_gpg_signature",
                0,
                pointer_listing,
                0,
                "unsigned-payload\n",
                "",
                None,
                2,
            ),
            (
                "path_traversal_key",
                0,
                pointer_listing,
                0,
                "stages/amd64-x86-64-v3-gnome/../../etc/passwd\n",
                "verify_clearsigned_text() { cat; }",
                None,
                2,
            ),
            (
                "wrong_profile_key",
                0,
                pointer_listing,
                0,
                "stages/other-profile/v1/"
                "stage3-amd64-x86-64-v3-gnome.tar.zst\n",
                "verify_clearsigned_text() { cat; }",
                None,
                2,
            ),
            (
                "multiline_key",
                0,
                pointer_listing,
                0,
                "stages/amd64-x86-64-v3-gnome/v1/"
                "stage3-amd64-x86-64-v3-gnome.tar.zst\nextra\n",
                "verify_clearsigned_text() { cat; }",
                None,
                2,
            ),
        ]
        for (
            label,
            lsf_rc,
            lsf_output,
            cat_rc,
            cat_output,
            extra_stub,
            expected_rc,
            expected_calls,
        ) in cases:
            with self.subTest(case=label):
                self.call_log.unlink(missing_ok=True)
                self.files_from_log.unlink(missing_ok=True)
                self._install_mock_rclone(
                    lsf_output=lsf_output,
                    lsf_rc=lsf_rc,
                    cat_output=cat_output,
                    cat_rc=cat_rc,
                )
                target_root = self.tmp / f"stage-fail-{label}"
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
{extra_stub}

fetch_project_stage "{target_root}" "{profile}" "stage3"
"""
                res = self._run_bash(script)
                if expected_rc is not None:
                    self.assertEqual(
                        res.returncode, expected_rc, msg=res.stderr
                    )
                else:
                    self.assertNotEqual(res.returncode, 0)
                calls = self.call_log.read_text(encoding="utf-8").splitlines()
                # Must never fall back to legacy root keys via rclone copy.
                self.assertEqual(len(calls), expected_calls, msg=calls)
                self.assertIn(" lsf --files-only --max-depth 1 ", calls[0])
                if expected_calls == 2:
                    self.assertIn(" cat ", calls[1])
                self.assertNotIn(" copy ", "\n".join(calls))

    def test_clear_resume_stage_batches_three_stages_in_one_delete(
        self,
    ) -> None:
        self._install_mock_rclone()
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

clear_resume_stage "automatic-journey:amd64/x86-64-v3/gnome" "55555" \
    "stage1" "seed-ready" "seed-update"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)
        self.assertIn("--checkers 16", calls[0])
        self.assertIn("--multi-thread-streams 16", calls[0])
        self.assertIn("--s3-chunk-size 32M", calls[0])
        self.assertIn("--s3-upload-concurrency 8", calls[0])
        self.assertIn("--transfers 16", calls[0])
        self.assertIn(" delete ", calls[0])
        self.assertIn("--files-from-raw", calls[0])
        self.assertIn("--no-traverse", calls[0])
        self.assertNotIn("--include", calls[0])

        expected_files: list[str] = []
        for stage in ("stage1", "seed-ready", "seed-update"):
            base = (
                f"{stage}-amd64-x86-64-v3-gnome-resume-55555.img.tar.zst.gpg"
            )
            expected_files.extend([base, f"{base}.sig"])
        files = self.files_from_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(files, expected_files)

    def test_s3_rclone_delete_files_cleans_up_temp_file_on_failure(
        self,
    ) -> None:
        list_path_file = self.tmp / "delete-files-list-path.txt"
        self._write_mock_executable(
            "rclone",
            f"""
prev=""
for arg in "$@"; do
    if [[ "${{prev}}" == "--files-from-raw" ]]; then
        printf '%s\\n' "${{arg}}" > "{list_path_file}"
    fi
    prev="${{arg}}"
done
exit 7
""",
        )
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

s3_rclone_delete_files ":s3:${{S3_BUCKET_NAME}}/resumes/" \
    "stage1-resume-1.img.tar.zst" "stage1-resume-1.img.tar.zst.sig"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 7, msg=res.stderr)
        recorded = list_path_file.read_text(encoding="utf-8").strip()
        self.assertTrue(recorded)
        self.assertFalse(Path(recorded).exists())

    def test_s3_rclone_delete_files_skips_rclone_with_zero_files(
        self,
    ) -> None:
        self._install_mock_rclone()
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

s3_rclone_delete_files ":s3:${{S3_BUCKET_NAME}}/resumes/"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(self.call_log.exists())

    def test_resolve_resume_stage_uses_one_lsf_and_exact_priority(
        self,
    ) -> None:
        lsf_entries = "\n".join(
            [
                "seed-update-amd64-x86-64-v3-gnome-resume-777.img.tar.zst.gpg",
                "stage1-amd64-x86-64-v3-gnome-resume-777.img.tar.zst.gpg",
                "seed-ready-amd64-x86-64-v3-gnome-resume-777.img.tar.zst.gpg",
            ]
        ) + "\n"
        self._install_mock_rclone(lsf_output=lsf_entries)
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

resolve_resume_stage "automatic-journey:amd64/x86-64-v3/gnome" "777" \
    "stage3" "stage3-init" "stage1" "seed-ready" "seed-update"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), "stage1")

        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)
        self.assertIn(" lsf ", calls[0])
        self.assertIn("--files-only", calls[0])
        self.assertIn("--include *-resume-777.img.tar.zst.gpg", calls[0])

    def test_resolve_resume_stage_returns_nonzero_when_missing(self) -> None:
        self._install_mock_rclone(lsf_output="")
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

resolve_resume_stage "automatic-journey:amd64/x86-64-v3/gnome" "777" \
    "stage3" "stage3-init" "stage1" "seed-ready" "seed-update"
"""
        res = self._run_bash(script)
        self.assertNotEqual(res.returncode, 0)
        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)

    def test_fetch_seed_stage_omits_force_sequential(self) -> None:
        self._write_mock_executable(
            "curl", "printf '20260101/stage3-amd64-systemd.tar.xz 123\\n'"
        )
        self._write_mock_executable(
            "aria2c",
            f"""
printf '%s\\n' "$*" >> "{self.call_log}"
printf 'aria2c\\n' >> "{self.order_log}"
""",
        )
        out_dir = self.tmp / "seed"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

verify_clearsigned_text() {{
    cat
}}
verify_file() {{
    printf 'verify:%s\\n' "$(basename "$3")" >> "{self.order_log}"
}}
tar_extract() {{
    printf 'extract\\n' >> "{self.order_log}"
}}
remove_file() {{ :; }}

fetch_seed_stage "{out_dir}" "amd64" "stage3-amd64-systemd"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--force-sequential", calls[0])
        self.assertIn("--max-concurrent-downloads=4", calls[0])

        order = self.order_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            order, ["aria2c", "verify:gentoo-release.asc", "extract"]
        )

    def test_upload_to_storageto_uploads_each_file_with_one_token_dir(
        self,
    ) -> None:
        token_dirs_log = self.tmp / "token-dirs.log"
        self._write_mock_executable(
            "storageto",
            f"""
printf '%s\\n' "$*" >> "{self.call_log}"
printf '%s\\n' "${{XDG_CONFIG_HOME:-}}" >> "{token_dirs_log}"
printf 'https://storage.to/fake\\n'
""",
        )
        img = self.tmp / "image.tar.gz"
        sig = self.tmp / "image.tar.gz.sig"
        img.write_text("img", encoding="utf-8")
        sig.write_text("sig", encoding="utf-8")

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/storageto.sh"

upload_to_storageto "{img}" "{sig}"
"""
        res = self._run_bash(script, extra_env={"STORAGETO_KEY": "tok-123"})
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            calls,
            [f"upload --expire=7d {img}", f"upload --expire=7d {sig}"],
        )

        token_dirs = token_dirs_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(token_dirs), 2)
        self.assertEqual(len(set(token_dirs)), 1)
        self.assertTrue(token_dirs[0])

    def test_upload_to_storageto_retries_with_single_token_dir_and_shreds(
        self,
    ) -> None:
        token_dirs_log = self.tmp / "token-dirs.log"
        shred_log = self.tmp / "shred.log"
        attempts_file = self.tmp / "attempts.txt"
        self._write_mock_executable(
            "storageto",
            f"""
count=0
if [[ -f "{attempts_file}" ]]; then
    count="$(cat "{attempts_file}")"
fi
count=$(( count + 1 ))
printf '%d\\n' "${{count}}" > "{attempts_file}"
printf '%s\\n' "${{XDG_CONFIG_HOME:-}}" >> "{token_dirs_log}"
if (( count < 3 )); then
    printf 'Uploading 50%%\\r'
    exit 7
fi
printf 'Uploading 100%%\\rhttps://storage.to/ok\\n'
""",
        )
        self._write_mock_executable(
            "shred",
            f"""
printf '%s\\n' "$*" >> "{shred_log}"
for arg in "$@"; do
    if [[ -f "${{arg}}" ]]; then
        rm --force -- "${{arg}}"
    fi
done
""",
        )
        img = self.tmp / "image.tar.gz"
        img.write_text("img", encoding="utf-8")

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/storageto.sh"

upload_to_storageto "{img}"
"""
        res = self._run_bash(
            script,
            extra_env={
                "STORAGETO_KEY": "tok-retry-123",
                "STORAGETO_RETRY_DELAY": "0",
                "STORAGETO_RETRY_MAX_ATTEMPTS": "3",
            },
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("https://storage.to/ok", res.stdout)
        self.assertIn("attempt 1/3", res.stderr)
        self.assertIn("attempt 2/3", res.stderr)

        token_dirs = token_dirs_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(token_dirs), 3)
        self.assertEqual(len(set(token_dirs)), 1)
        self.assertFalse(Path(token_dirs[0]).exists())
        shred_calls = shred_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(shred_calls), 1)
        self.assertIn(f"{token_dirs[0]}/storageto/token", shred_calls[0])

    def test_upload_to_storageto_propagates_exit_code_and_shreds_on_failure(
        self,
    ) -> None:
        token_dirs_log = self.tmp / "token-dirs.log"
        shred_log = self.tmp / "shred.log"
        self._write_mock_executable(
            "storageto",
            f"""
printf '%s\\n' "${{XDG_CONFIG_HOME:-}}" >> "{token_dirs_log}"
printf 'Uploading 10%%\\r'
exit 23
""",
        )
        self._write_mock_executable(
            "shred",
            f"""
printf '%s\\n' "$*" >> "{shred_log}"
for arg in "$@"; do
    if [[ -f "${{arg}}" ]]; then
        rm --force -- "${{arg}}"
    fi
done
""",
        )
        img = self.tmp / "image.tar.gz"
        img.write_text("img", encoding="utf-8")

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/storageto.sh"

upload_to_storageto "{img}"
"""
        res = self._run_bash(
            script,
            extra_env={
                "STORAGETO_KEY": "tok-fail-123",
                "STORAGETO_RETRY_DELAY": "0",
                "STORAGETO_RETRY_MAX_ATTEMPTS": "2",
            },
        )
        self.assertEqual(res.returncode, 23, msg=res.stderr)
        token_dirs = token_dirs_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(token_dirs), 2)
        self.assertEqual(len(set(token_dirs)), 1)
        self.assertFalse(Path(token_dirs[0]).exists())
        shred_calls = shred_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(shred_calls), 1)
        self.assertIn(f"{token_dirs[0]}/storageto/token", shred_calls[0])

    def test_image_scripts_call_upload_to_storageto_once_with_pair(
        self,
    ) -> None:
        for script_path in IMAGE_SCRIPTS:
            text = script_path.read_text(encoding="utf-8")
            matches = re.findall(
                r"^upload_to_storageto\s+.+$", text, flags=re.MULTILINE
            )
            self.assertEqual(
                len(matches),
                1,
                msg=f"{script_path.name} should call upload_to_storageto once",
            )
            self.assertEqual(
                len(matches[0].split()),
                3,
                msg=f"{script_path.name} should pass image and signature",
            )

    def test_bootstrap_and_attempt_action_avoid_sequential_waterfalls(
        self,
    ) -> None:
        bootstrap_text = BOOTSTRAP_SH.read_text(encoding="utf-8")
        self.assertNotIn("has_resume_stage", bootstrap_text)
        self.assertIn(
            'resolve_resume_stage "${PROFILE}" \\\n'
            '        "${RESUME_ID}" "stage3" "stage3-init" "stage1" \\\n'
            '        "seed-ready" "seed-update"',
            bootstrap_text,
        )

        restore_text = (
            ATTEMPT_ACTION_YML.parent / "restore-resume.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("s3_rclone_copy_files", restore_text)
        self.assertIn("s3_rclone cat", restore_text)
        self.assertNotIn(
            'for file in "${image_filename}" "${sig_filename}"', restore_text
        )
        copy_pos = restore_text.index("s3_rclone_copy_files")
        verify_pos = restore_text.index("verify_file")
        extract_pos = restore_text.index(
            'sudo tar --directory="/tmp/resume-extract" --extract'
        )
        move_pos = restore_text.index(
            "sudo mv --force /tmp/resume-extract/btrfs.img /btrfs.img"
        )
        self.assertLess(copy_pos, verify_pos)
        self.assertLess(verify_pos, extract_pos)
        self.assertLess(extract_pos, move_pos)

    def _install_logging_zstd(self, zstd_log: Path) -> None:
        real_zstd = shutil.which("zstd") or ""
        self._write_mock_executable(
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

    def test_tar_create_defaults_to_zstd_level_3_and_extracts_cleanly(
        self,
    ) -> None:
        zstd_log = self.tmp / "zstd-default.log"
        self._install_logging_zstd(zstd_log)
        src_dir = self.tmp / "tar-src"
        (src_dir / "etc").mkdir(parents=True)
        (src_dir / "etc" / "hello.txt").write_text(
            "gentoo-stage-data\n", encoding="utf-8"
        )
        archive = self.tmp / "stage3.tar.zst"
        dst_dir = self.tmp / "tar-dst"
        dst_dir.mkdir()

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
unset TAR_COMPRESS_PROGRAM
source "{REPO_ROOT}/lib/common.sh"

tar_create "{archive}" "{src_dir}" .
tar_extract "{archive}" "{dst_dir}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        zstd_calls = zstd_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(zstd_calls), 2)
        self.assertEqual(zstd_calls[0], "--threads=0 -3")
        self.assertNotIn("--long=31", zstd_calls[0])
        self.assertNotIn("-9", zstd_calls[0])
        self.assertEqual(zstd_calls[1], "--long=31 -d")
        self.assertEqual(
            (dst_dir / "etc" / "hello.txt").read_text(encoding="utf-8"),
            "gentoo-stage-data\n",
        )

    def test_tar_create_respects_tar_compress_program_override(self) -> None:
        zstd_log = self.tmp / "zstd-override.log"
        self._install_logging_zstd(zstd_log)
        src_dir = self.tmp / "tar-override-src"
        src_dir.mkdir()
        (src_dir / "marker.txt").write_text("override-ok\n", encoding="utf-8")
        archive = self.tmp / "override.tar.zst"
        dst_dir = self.tmp / "tar-override-dst"
        dst_dir.mkdir()

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

tar_create "{archive}" "{src_dir}" .
tar_extract "{archive}" "{dst_dir}"
"""
        res = self._run_bash(
            script,
            extra_env={"TAR_COMPRESS_PROGRAM": "zstd --threads=0 -6"},
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        zstd_calls = zstd_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(zstd_calls), 2)
        self.assertEqual(zstd_calls[0], "--threads=0 -6")
        self.assertEqual(zstd_calls[1], "--long=31 -d")
        self.assertEqual(
            (dst_dir / "marker.txt").read_text(encoding="utf-8"),
            "override-ok\n",
        )


if __name__ == "__main__":
    unittest.main()
