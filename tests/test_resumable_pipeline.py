#!/usr/bin/env python3
"""Unit tests for per-profile resumable workflows and publish_resume_stage."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        REPO_ROOT,
        bash_prelude,
        generate_gpg_keypair,
        kill_gpg,
        stub_missing_common_commands,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
        generate_gpg_keypair,
        kill_gpg,
        stub_missing_common_commands,
    )

WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
PIPELINE_YML = WORKFLOWS_DIR / "_resumable-pipeline.yml"
PROFILE_YML = WORKFLOWS_DIR / "_resumable-profile.yml"
LEGACY_ATTEMPT_YML = WORKFLOWS_DIR / "_resumable-attempt.yml"
ATTEMPT_ACTION_DIR = ACTIONS_DIR / "run-resumable-attempt"
ATTEMPT_ACTION_YML = ATTEMPT_ACTION_DIR / "action.yml"
INIT_BTRFS_SH = ATTEMPT_ACTION_DIR / "init-btrfs.sh"
RESTORE_RESUME_SH = ATTEMPT_ACTION_DIR / "restore-resume.sh"
RUN_ATTEMPT_SH = ATTEMPT_ACTION_DIR / "run-attempt.sh"
BINPKGS_LIB_SH = REPO_ROOT / "lib" / "build" / "binpkgs-mount.sh"


class TestPublishResumeStage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="publish-resume-test-"))
        self.target_root = self.tmp / "stage"
        self.target_root.mkdir()
        self.resume_stage_file = self.tmp / "runner-temp" / "resume-stage"
        self.call_log = self.tmp / "calls.log"
        self.tar_log = self.tmp / "tar.log"

        self.files_from_log = self.tmp / "files-from.log"
        self.delete_files_log = self.tmp / "delete-files.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_publish_resume_stage(
        self,
        *,
        stage_type: str = "stage3",
        resume_stage_file: str | None = None,
        resume_encryption_key: str | None = "test-ci-resume-key",
        fail_on_call: int = 0,
        use_or_list: bool = False,
        upload_capture_dir: Path | None = None,
        extra_stubs: str = "",
    ) -> subprocess.CompletedProcess[str]:
        rcat_capture = "cat > /dev/null"
        copy_capture = ""
        if upload_capture_dir is not None:
            rcat_capture = (
                f'local obj_name="${{2##*/}}"\n'
                f'        cat > "{upload_capture_dir}/${{obj_name}}"'
            )
            copy_capture = f"""
        local src_dir=""
        for arg in "$@"; do
            if [[ -d "${{arg}}" ]]; then
                src_dir="${{arg}}"
                break
            fi
        done
        if [[ -n "${{src_dir}}" ]]; then
            cp "${{src_dir}}"/* "{upload_capture_dir}/"
        fi
"""
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

CALL_LOG="{self.call_log}"
TAR_LOG="{self.tar_log}"
FILES_FROM_LOG="{self.files_from_log}"
DELETE_FILES_LOG="{self.delete_files_log}"
FAIL_ON_CALL="{fail_on_call}"

import_signing_key() {{ :; }}
fstrim() {{ :; }}
btrfs() {{ :; }}
sync() {{ :; }}
mount() {{ :; }}
tar() {{
    printf '%s\\n' "$@" >> "${{TAR_LOG}}"
    local out=""
    for arg in "$@"; do
        case "${{arg}}" in
            --file=*) out="${{arg#--file=}}" ;;
        esac
    done
    if [[ "${{out}}" == "-" ]]; then
        printf 'fake-criu-memory-image'
    else
        printf 'fake-criu-memory-image' > "${{out}}"
    fi
}}
sign_file() {{
    if [[ "$1" == "-" ]]; then
        local digest
        digest="$(sha256sum | awk '{{print $1}}')"
        printf 'fake-sig-sha256:%s' "${{digest}}" > "$2"
    else
        printf 'fake-sig:%s' "$(basename "$1")" > "$2"
    fi
}}
s3_rclone() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{CALL_LOG}}"
    local call_num
    call_num="$(wc --lines < "${{CALL_LOG}}")"
    local subcmd="${{1:-}}"
    local prev=""
    local arg
    if [[ "${{subcmd}}" == "rcat" ]]; then
        if (( FAIL_ON_CALL > 0 && call_num == FAIL_ON_CALL )); then
            return 1
        fi
        {rcat_capture}
    elif [[ "${{subcmd}}" == "copy" ]]; then
        for arg in "$@"; do
            if [[ "${{prev}}" == "--files-from-raw" ]]; then
                cat "${{arg}}" >> "${{FILES_FROM_LOG}}"
            fi
            prev="${{arg}}"
        done
{copy_capture}
    elif [[ "${{subcmd}}" == "delete" ]]; then
        for arg in "$@"; do
            if [[ "${{prev}}" == "--files-from-raw" ]]; then
                cat "${{arg}}" >> "${{DELETE_FILES_LOG}}"
            fi
            prev="${{arg}}"
        done
    fi
    if (( FAIL_ON_CALL > 0 && call_num == FAIL_ON_CALL )); then
        return 1
    fi
    return 0
}}
{extra_stubs}
"""
        if resume_stage_file is not None:
            script += f'export RESUME_STAGE_FILE="{resume_stage_file}"\n'
        else:
            script += "unset RESUME_STAGE_FILE || true\n"
        if resume_encryption_key is not None:
            script += (
                f'export RESUME_ENCRYPTION_KEY="{resume_encryption_key}"\n'
            )
        else:
            script += "unset RESUME_ENCRYPTION_KEY || true\n"

        call_cmd = (
            f'publish_resume_stage "{self.target_root}" '
            f'"gentoo:default/linux/amd64/23.0" "98765" "{stage_type}"'
        )
        if use_or_list:
            script += f"{call_cmd} || exit 42\n"
        else:
            script += f"{call_cmd}\n"

        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def test_writes_stage_type_after_batched_upload_succeeds(self) -> None:
        result = self._run_publish_resume_stage(
            stage_type="stage3-init",
            resume_stage_file=str(self.resume_stage_file),
            use_or_list=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue(self.resume_stage_file.is_file())
        self.assertEqual(
            self.resume_stage_file.read_text(encoding="utf-8").strip(),
            "stage3-init",
        )
        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 2)
        enc_name = (
            "stage3-init-default-linux-amd64-23.0-resume-98765.img.tar.zst.gpg"
        )
        self.assertTrue(calls[0].startswith("rcat "), msg=calls[0])
        self.assertTrue(calls[0].endswith(f"/resumes/{enc_name}"), msg=calls[0])
        self.assertTrue(calls[1].startswith("copy "), msg=calls[1])
        self.assertIn("--files-from-raw", calls[1])
        self.assertIn("--no-traverse", calls[1])
        uploaded = self.files_from_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(uploaded, [f"{enc_name}.sig"])
        tar_args = self.tar_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("--create", tar_args)
        self.assertIn("--directory=/", tar_args)
        self.assertIn("--file=-", tar_args)
        self.assertIn("--sparse", tar_args)
        self.assertIn(
            "--use-compress-program=zstd --fast=1 --threads=0", tar_args
        )
        self.assertEqual(tar_args[-1], "btrfs.img")

    def test_does_not_write_file_when_batched_upload_fails(self) -> None:
        enc_name = (
            "stage3-default-linux-amd64-23.0-resume-98765.img.tar.zst.gpg"
        )
        for label, fail_call, expected_cmds in (
            ("rcat", 1, ["rcat", "delete"]),
            ("sig_copy", 2, ["rcat", "copy", "delete"]),
        ):
            with self.subTest(failure=label):
                self.call_log.unlink(missing_ok=True)
                self.files_from_log.unlink(missing_ok=True)
                self.delete_files_log.unlink(missing_ok=True)
                self.resume_stage_file.unlink(missing_ok=True)
                result = self._run_publish_resume_stage(
                    stage_type="stage3",
                    resume_stage_file=str(self.resume_stage_file),
                    fail_on_call=fail_call,
                    use_or_list=True,
                )
                self.assertEqual(result.returncode, 42, msg=result.stderr)
                self.assertFalse(self.resume_stage_file.exists())
                calls = self.call_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(
                    [c.split()[0] for c in calls], expected_cmds, msg=calls
                )
                deleted = self.delete_files_log.read_text(
                    encoding="utf-8"
                ).splitlines()
                self.assertEqual(deleted, [enc_name])
                self.assertEqual(list(self.tmp.glob("tmp.*")), [])

    def test_succeeds_when_resume_stage_file_is_unset(self) -> None:
        result = self._run_publish_resume_stage(
            stage_type="stage3",
            resume_stage_file=None,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertFalse(self.resume_stage_file.exists())

    def test_fails_closed_when_resume_encryption_key_is_unset(self) -> None:
        result = self._run_publish_resume_stage(
            stage_type="stage3",
            resume_stage_file=str(self.resume_stage_file),
            resume_encryption_key=None,
            use_or_list=True,
        )
        self.assertEqual(result.returncode, 42)
        self.assertIn("RESUME_ENCRYPTION_KEY", result.stderr)
        self.assertFalse(self.call_log.exists())
        self.assertFalse(self.resume_stage_file.exists())

    def test_uploads_ciphertext_requiring_ci_key_to_decrypt(self) -> None:
        capture_dir = self.tmp / "uploaded"
        capture_dir.mkdir()
        key = "ci-only-resume-secret-98765"
        result = self._run_publish_resume_stage(
            stage_type="stage3",
            resume_encryption_key=key,
            upload_capture_dir=capture_dir,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        enc_name = (
            "stage3-default-linux-amd64-23.0-resume-98765.img.tar.zst.gpg"
        )
        enc_path = capture_dir / enc_name
        sig_path = capture_dir / f"{enc_name}.sig"
        self.assertTrue(enc_path.is_file())
        self.assertTrue(sig_path.is_file())
        # Plaintext must not appear in the uploaded object.
        ciphertext = enc_path.read_bytes()
        self.assertNotIn(b"fake-criu-memory-image", ciphertext)
        # Signature was generated over the exact ciphertext bytes.
        expected_sig = (
            f"fake-sig-sha256:{hashlib.sha256(ciphertext).hexdigest()}"
        )
        self.assertEqual(sig_path.read_text(encoding="utf-8"), expected_sig)

        # Decrypting with the wrong key fails.
        bad_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
RESUME_ENCRYPTION_KEY="wrong-key" decrypt_resume_file "{enc_path}"
"""
        bad = subprocess.run(
            ["bash", "-c", bad_script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(bad.returncode, 0)

        # Decrypting with the CI key recovers the exact original archive.
        good_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
RESUME_ENCRYPTION_KEY="{key}" decrypt_resume_file "{enc_path}"
"""
        good = subprocess.run(
            ["bash", "-c", good_script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(good.returncode, 0, msg=good.stderr)
        self.assertEqual(good.stdout, "fake-criu-memory-image")

    def test_never_materializes_plaintext_archive_on_disk(self) -> None:
        disk_archive_log = self.tmp / "disk-archive-check.log"
        stubs = f"""
sign_file() {{
    find "${{TMPDIR}}" \\( -name '*.img.tar.zst' \\
        -o -name '*.img.tar.zst.gpg' \\) >> "{disk_archive_log}"
    local digest
    digest="$(sha256sum | awk '{{print $1}}')"
    printf 'fake-sig-sha256:%s' "${{digest}}" > "$2"
}}
s3_rclone() {{
    find "${{TMPDIR}}" \\( -name '*.img.tar.zst' \\
        -o -name '*.img.tar.zst.gpg' \\) >> "{disk_archive_log}"
    if [[ "${{1:-}}" == "rcat" ]]; then
        cat > /dev/null
    fi
    return 0
}}
"""
        result = self._run_publish_resume_stage(
            stage_type="stage3",
            extra_stubs=stubs,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(
            disk_archive_log.read_text(encoding="utf-8").strip(), ""
        )
        self.assertEqual(list(self.tmp.glob("tmp.*")), [])

    def test_aborts_before_rcat_when_btrfs_sync_or_remount_ro_fails(
        self,
    ) -> None:
        cases = (
            (
                "btrfs_sync",
                "btrfs() { return 1; }",
                "Failed to sync /mnt/btrfs",
            ),
            (
                "remount_ro",
                "mount() { return 1; }",
                "Failed to remount /mnt/btrfs read-only",
            ),
        )
        for label, stub, expected_msg in cases:
            with self.subTest(failure=label):
                self.call_log.unlink(missing_ok=True)
                self.resume_stage_file.unlink(missing_ok=True)
                result = self._run_publish_resume_stage(
                    stage_type="stage3",
                    resume_stage_file=str(self.resume_stage_file),
                    use_or_list=True,
                    extra_stubs=stub,
                )
                self.assertEqual(result.returncode, 42, msg=result.stderr)
                self.assertIn(expected_msg, result.stderr)
                self.assertFalse(self.call_log.exists())
                self.assertFalse(self.resume_stage_file.exists())

    def test_fstrim_failure_warns_and_continues(self) -> None:
        result = self._run_publish_resume_stage(
            stage_type="stage3",
            resume_stage_file=str(self.resume_stage_file),
            extra_stubs="fstrim() { return 1; }",
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("fstrim /mnt/btrfs failed", result.stderr)
        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual([c.split()[0] for c in calls], ["rcat", "copy"])

    def test_rollback_delete_failure_logs_warning(self) -> None:
        cases = (
            (
                "rcat_and_delete_fail",
                1,
                "Failed to remove partial resume object",
            ),
            (
                "sig_copy_and_delete_fail",
                2,
                "Failed to remove orphaned resume object",
            ),
        )
        for label, fail_call, expected_warn in cases:
            with self.subTest(case=label):
                self.call_log.unlink(missing_ok=True)
                self.resume_stage_file.unlink(missing_ok=True)
                stubs = """
s3_rclone_delete_files() {
    printf 'delete-failed\\n' >&2
    return 1
}
"""
                result = self._run_publish_resume_stage(
                    stage_type="stage3",
                    resume_stage_file=str(self.resume_stage_file),
                    fail_on_call=fail_call,
                    use_or_list=True,
                    extra_stubs=stubs,
                )
                self.assertEqual(result.returncode, 42, msg=result.stderr)
                self.assertIn(expected_warn, result.stderr)
                self.assertFalse(self.resume_stage_file.exists())

    def test_handle_build_failure_logs_clear_error_without_blocking_uploads(
        self,
    ) -> None:
        events_log = self.tmp / "failure-events.log"
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

clear_resume_stage() {{
    printf 'clear_resume_stage\\n' >> "{events_log}"
    return 1
}}
upload_mounted_binary_packages() {{
    printf 'upload_binpkgs\\n' >> "{events_log}"
}}
unmount_binary_packages() {{ :; }}
unmount_repos() {{ :; }}
unmount_signing_keys() {{ :; }}
remove_portage_configuration() {{ :; }}
upload_portage_failure_logs() {{
    printf 'upload_logs:%s\\n' "$1" >> "{events_log}"
}}
force_remove() {{ :; }}
_failure_hooks=()

handle_build_failure "{self.target_root}" \
    "automatic-journey:amd64/x86-64-v3/gnome" "55555" "13"
"""
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 13, msg=res.stderr)
        self.assertIn("Failed to clear stage3 resume snapshot", res.stderr)
        events = events_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            events,
            ["clear_resume_stage", "upload_binpkgs", "upload_logs:13"],
        )

    def test_fails_closed_on_pipeline_stage_errors(self) -> None:
        enc_name = (
            "stage3-default-linux-amd64-23.0-resume-98765.img.tar.zst.gpg"
        )
        stage_cases = (
            ("package_sparse_image", "package_sparse_image() { return 1; }", 0),
            ("encrypt_resume_file", "encrypt_resume_file() { return 1; }", 0),
            ("tee", "tee() { return 1; }", 0),
            ("s3_rclone_rcat", "", 1),
            ("sign_file", "sign_file() { return 1; }", 0),
        )
        for stage, stub, fail_call in stage_cases:
            with self.subTest(stage=stage):
                self.call_log.unlink(missing_ok=True)
                self.files_from_log.unlink(missing_ok=True)
                self.delete_files_log.unlink(missing_ok=True)
                self.resume_stage_file.unlink(missing_ok=True)
                result = self._run_publish_resume_stage(
                    stage_type="stage3",
                    resume_stage_file=str(self.resume_stage_file),
                    fail_on_call=fail_call,
                    use_or_list=True,
                    extra_stubs=stub,
                )
                self.assertEqual(result.returncode, 42, msg=result.stderr)
                calls = self.call_log.read_text(encoding="utf-8").splitlines()
                cmds = [c.split()[0] for c in calls]
                self.assertNotIn("copy", cmds, msg=calls)
                self.assertIn("delete", cmds, msg=calls)
                deleted = self.delete_files_log.read_text(
                    encoding="utf-8"
                ).splitlines()
                self.assertEqual(deleted, [enc_name])
                self.assertFalse(self.resume_stage_file.exists())
                self.assertEqual(list(self.tmp.glob("tmp.*")), [])
                self.assertEqual(list(self.tmp.rglob("sign.fifo")), [])

    def test_encrypt_resume_file_supports_streaming_and_file_modes(
        self,
    ) -> None:
        plain_file = self.tmp / "plain.bin"
        enc_file = self.tmp / "file.gpg"
        stream_enc = self.tmp / "stream.gpg"
        plain_file.write_text("stream-and-file-payload", encoding="utf-8")
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
export RESUME_ENCRYPTION_KEY="unit-test-key"
encrypt_resume_file "{plain_file}" "{enc_file}"
encrypt_resume_file - - < "{plain_file}" > "{stream_enc}"
dec_file="$(decrypt_resume_file "{enc_file}")"
dec_stream="$(decrypt_resume_file "{stream_enc}")"
[[ "${{dec_file}}" == "stream-and-file-payload" ]]
[[ "${{dec_stream}}" == "stream-and-file-payload" ]]
"""
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_encrypt_resume_file_uses_aead_ocb_and_decrypts_legacy_cfb(
        self,
    ) -> None:
        key = "ocb-regression-key-12345"
        plain_file = self.tmp / "plain.bin"
        ocb_file = self.tmp / "ocb.gpg"
        tampered_file = self.tmp / "tampered.gpg"
        legacy_file = self.tmp / "legacy-cfb.gpg"
        gnupg_dir = self.tmp / "inspect-gnupg"
        gnupg_dir.mkdir(mode=0o700)
        payload = b"aead-ocb-regression-payload\n" * 64
        plain_file.write_bytes(payload)

        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env["RESUME_ENCRYPTION_KEY"] = key

        try:
            enc = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"; '
                    f'encrypt_resume_file - - < "{plain_file}" '
                    f'> "{ocb_file}"',
                ],
                capture_output=True,
                check=False,
                env=env,
                text=True,
            )
            self.assertEqual(enc.returncode, 0, msg=enc.stderr)

            inspect = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'gpg --batch --homedir "{gnupg_dir}" --list-packets '
                    f"--no-symkey-cache --passphrase-fd 3 "
                    f'--pinentry-mode loopback -- "{ocb_file}" '
                    f'3<<< "${{RESUME_ENCRYPTION_KEY}}"',
                ],
                capture_output=True,
                check=False,
                env=env,
                text=True,
            )
            self.assertEqual(inspect.returncode, 0, msg=inspect.stderr)
            self.assertIn("aead 2", inspect.stdout)
            self.assertIn(
                ":aead encrypted packet: cipher=9 aead=2 cb=16",
                inspect.stdout,
            )
            self.assertNotIn("mdc_method: 2", inspect.stdout)

            dec_stream = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"; '
                    f'decrypt_resume_file - < "{ocb_file}"',
                ],
                capture_output=True,
                check=False,
                env=env,
            )
            self.assertEqual(dec_stream.returncode, 0, msg=dec_stream.stderr)
            self.assertEqual(dec_stream.stdout, payload)

            wrong_env = env.copy()
            wrong_env["RESUME_ENCRYPTION_KEY"] = "wrong-resume-key"
            wrong = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"; '
                    f'decrypt_resume_file "{ocb_file}"',
                ],
                capture_output=True,
                check=False,
                env=wrong_env,
            )
            self.assertNotEqual(wrong.returncode, 0)

            tampered = bytearray(ocb_file.read_bytes())
            tampered[-1] ^= 0xFF
            tampered_file.write_bytes(bytes(tampered))
            bad_ct = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"; '
                    f'decrypt_resume_file "{tampered_file}"',
                ],
                capture_output=True,
                check=False,
                env=env,
            )
            self.assertNotEqual(bad_ct.returncode, 0)

            legacy_enc = subprocess.run(
                [
                    "bash",
                    "-c",
                    f"gpg --batch --cipher-algo AES256 --compress-algo none "
                    f'--homedir "{gnupg_dir}" --no-symkey-cache '
                    f'--output "{legacy_file}" --passphrase-fd 3 '
                    f"--pinentry-mode loopback --symmetric --yes "
                    f'-- "{plain_file}" 3<<< "${{RESUME_ENCRYPTION_KEY}}"',
                ],
                capture_output=True,
                check=False,
                env=env,
                text=True,
            )
            self.assertEqual(legacy_enc.returncode, 0, msg=legacy_enc.stderr)

            legacy_dec = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"; '
                    f'decrypt_resume_file "{legacy_file}"',
                ],
                capture_output=True,
                check=False,
                env=env,
            )
            self.assertEqual(legacy_dec.returncode, 0, msg=legacy_dec.stderr)
            self.assertEqual(legacy_dec.stdout, payload)
        finally:
            subprocess.run(
                ["gpgconf", "--homedir", str(gnupg_dir), "--kill", "all"],
                capture_output=True,
                check=False,
            )


class TestResumableWorkflowStructure(unittest.TestCase):
    @staticmethod
    def _extract_job_block(workflow_text: str, job_name: str) -> str:
        match = re.search(
            rf"^  {re.escape(job_name)}:\n(.*?)(?=^  [a-z0-9_-]+:\n|\Z)",
            workflow_text,
            flags=re.MULTILINE | re.DOTALL,
        )
        if match is None:
            raise AssertionError(f"Job {job_name!r} not found")
        return match.group(0)

    def test_legacy_resumable_attempt_workflow_removed(self) -> None:
        self.assertFalse(LEGACY_ATTEMPT_YML.exists())

    def test_pipeline_uses_matrix_profile_reusable_workflow(self) -> None:
        text = PIPELINE_YML.read_text(encoding="utf-8")
        self.assertIn("uses: ./.github/workflows/_resumable-profile.yml", text)
        self.assertIn(
            "profile: ${{ fromJson(needs.setup.outputs.profiles) }}", text
        )
        self.assertNotIn("_resumable-attempt.yml", text)
        self.assertNotIn("  cleanup:", text)
        self.assertNotIn("  check:", text)

    def test_pipeline_decouples_setup_and_parallel_prune(self) -> None:
        text = PIPELINE_YML.read_text(encoding="utf-8")
        setup_block = self._extract_job_block(text, "setup")
        prune_block = self._extract_job_block(text, "prune")
        profile_block = self._extract_job_block(text, "profile")

        self.assertRegex(
            setup_block,
            r"sparse-checkout:\s*\|\s*\n"
            r"\s*config\s*\n"
            r"\s*lib\s*\n"
            r"\s*persist-credentials:\s*false",
        )
        self.assertNotIn("optimize-runner-network", setup_block)
        self.assertNotIn("setup-tools", setup_block)
        self.assertNotIn("Prune Stale Snapshots", setup_block)
        self.assertNotIn("s3_rclone", setup_block)
        self.assertIn("Generate Profile Matrix", setup_block)

        self.assertIn("if: ${{ inputs.github_hosted }}", prune_block)
        self.assertNotIn("needs:", prune_block)
        self.assertIn("compact-orb/optimize-runner-network@v1", prune_block)
        self.assertRegex(
            prune_block,
            r"sparse-checkout:\s*\|\s*\n"
            r"\s*\.github/actions\s*\n"
            r"\s*config\s*\n"
            r"\s*lib\s*\n"
            r"\s*persist-credentials:\s*false",
        )
        self.assertRegex(
            prune_block,
            r"uses:\s*\./\.github/actions/setup-tools\s*\n"
            r"\s*with:\s*\n"
            r'\s*storageto:\s*"false"',
        )
        self.assertIn('s3_rclone delete --min-age="24h"', prune_block)
        self.assertIn('":s3:${S3_BUCKET_NAME}/resumes/"', prune_block)
        self.assertNotIn("|| true", prune_block)

        self.assertIn("needs: setup", profile_block)
        self.assertNotIn("prune", profile_block)

    def test_profile_workflow_chains_attempts_and_conditional_cleanup(
        self,
    ) -> None:
        text = PROFILE_YML.read_text(encoding="utf-8")
        self.assertNotIn("  check:", text)
        for attempt in range(1, 9):
            self.assertIn(f"  attempt-{attempt}:", text)
            self.assertIn(f'attempt: "{attempt}"', text)
        attempt1_block = self._extract_job_block(text, "attempt-1")
        self.assertEqual(attempt1_block.count("uses: actions/checkout@v7"), 1)
        self.assertIn("sparse-checkout: .github/actions", attempt1_block)
        self.assertIn("persist-credentials: false", attempt1_block)
        for attempt in range(2, 9):
            prev = attempt - 1
            block = self._extract_job_block(text, f"attempt-{attempt}")
            self.assertEqual(block.count("uses: actions/checkout@v7"), 1)
            self.assertRegex(
                block,
                r"sparse-checkout:\s*\|\s*\n"
                r"\s*\.github/actions\s*\n"
                r"\s*config\s*\n"
                r"\s*keys\s*\n"
                r"\s*lib\s*\n"
                r"\s*persist-credentials:\s*false",
            )
            self.assertIn(f"needs: attempt-{prev}", block)
            self.assertIn(
                f"inputs.github_hosted && inputs.max_attempts >= {attempt}",
                block,
            )
            self.assertIn(
                f"needs.attempt-{prev}.outputs.has_resume == 'true'", block
            )
            self.assertIn(
                f"resume_stage: ${{{{ needs.attempt-{prev}.outputs."
                "resume_stage }}",
                block,
            )

        self.assertIn("  cleanup:", text)
        self.assertIn("always() && inputs.github_hosted && (", text)
        self.assertIn("cancelled() ||", text)
        self.assertIn("contains(needs.*.result, 'failure')", text)
        self.assertIn("contains(needs.*.outputs.has_resume, 'true')", text)
        self.assertRegex(
            text,
            r"sparse-checkout:\s*\|\s*\n"
            r"\s*\.github/actions\s*\n"
            r"\s*config\s*\n"
            r"\s*lib",
        )
        self.assertIn(
            'include="stage3-${profile_slug}-resume-${{ github.run_id }}.*"',
            text,
        )
        self.assertIn(
            'include="*-${profile_slug}-resume-${{ github.run_id }}.*"', text
        )
        cleanup_block = self._extract_job_block(text, "cleanup")
        self.assertIn('":s3:${S3_BUCKET_NAME}/resumes/"', cleanup_block)
        self.assertNotIn("|| true", cleanup_block)

    def test_composite_action_single_checkout_and_unshadowed_tools(
        self,
    ) -> None:
        text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        self.assertEqual(text.count("uses: actions/checkout@v7"), 1)
        self.assertNotIn("Checkout Resume Helpers", text)
        self.assertRegex(
            text,
            r"name:\s*Checkout Repository\s*\n"
            r"\s*if:\s*\$\{\{\s*inputs\.attempt == '1'\s*\}\}\s*\n"
            r"\s*uses:\s*actions/checkout@v7",
        )
        self.assertEqual(
            text.count("uses: ./.github/actions/setup-tools"), 1
        )
        self.assertRegex(
            text,
            r"uses:\s*\./\.github/actions/setup-tools\s*\n"
            r"\s*with:\s*\n"
            r'\s*storageto:\s*"false"',
        )
        self.assertNotIn("Reinstall Verified Tools", text)
        self.assertNotIn("/mnt/btrfs/usr/local", text)
        self.assertIn(
            '"${{ github.action_path }}/init-btrfs.sh"', text
        )
        self.assertIn(
            '"${{ github.action_path }}/restore-resume.sh"', text
        )
        self.assertIn(
            '"${{ github.action_path }}/run-attempt.sh"', text
        )
        for script_path in (INIT_BTRFS_SH, RESTORE_RESUME_SH):
            script_text = script_path.read_text(encoding="utf-8")
            self.assertIn(
                'sudo mount --bind /mnt/btrfs/workspace "${GITHUB_WORKSPACE}"',
                script_text,
            )

    def test_composite_action_preserves_resume_stage_file_and_outputs(
        self,
    ) -> None:
        text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        run_text = RUN_ATTEMPT_SH.read_text(encoding="utf-8")
        self.assertIn("using: composite", text)
        self.assertIn(
            "RESUME_STAGE_FILE: ${{ runner.temp }}/resume-stage", text
        )
        self.assertIn("GITHUB_RUN_ID: ${{ github.run_id }}", text)
        self.assertIn("CRIU_CPU_CLAMP,RESUME_STAGE_FILE", text)
        self.assertIn('sudo --preserve-env="${SUDO_PRESERVE_ENV}"', run_text)
        self.assertIn('echo "has_resume=true" >> "${GITHUB_OUTPUT}"', run_text)
        self.assertIn(
            'echo "has_resume=false" >> "${GITHUB_OUTPUT}"', run_text
        )
        self.assertIn(
            'echo "resume_stage=${resume_stage}" >> "${GITHUB_OUTPUT}"',
            run_text,
        )
        self.assertIn("value: ${{ steps.run.outputs.has_resume }}", text)
        self.assertIn("value: ${{ steps.run.outputs.resume_stage }}", text)
        self.assertNotIn("has_resume_stage", text)
        self.assertNotIn("has_resume_stage", run_text)
        # Ensure every run: step in the composite action sets shell: bash.
        run_steps = len(re.findall(r"^\s+run:", text, flags=re.MULTILINE))
        shell_steps = len(
            re.findall(r"^\s+shell:\s*bash$", text, flags=re.MULTILINE)
        )
        self.assertEqual(run_steps, shell_steps)

    def test_composite_action_restores_sparse_tar_resume_image(self) -> None:
        action_text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        text = RESTORE_RESUME_SH.read_text(encoding="utf-8")
        binpkgs_text = BINPKGS_LIB_SH.read_text(encoding="utf-8")
        self.assertIn("RESUME_ENCRYPTION_KEY", action_text)
        self.assertIn("GITHUB_RUN_ID: ${{ github.run_id }}", action_text)
        self.assertIn(".img.tar.zst.gpg", text)
        self.assertNotIn(".img.zst", text)
        self.assertIn("decrypt_resume_file -", text)
        self.assertIn("s3_rclone cat", text)
        self.assertIn("mkfifo --mode=0600", text)
        self.assertIn(
            'sudo tar --directory="/tmp/resume-extract" --extract', text
        )
        self.assertIn("--sparse", text)
        self.assertIn('--use-compress-program="zstd --threads=0"', text)
        self.assertIn("BINPKGS_HOST_DIR", text)
        self.assertIn("prewarm_binary_packages_mount", text)
        self.assertIn("register_exit_hook cleanup_resume_restore", text)
        self.assertNotIn("trap cleanup_resume_restore EXIT", text)
        self.assertNotIn("zstd --decompress", text)
        self.assertNotIn("s3_rclone mount", text)
        self.assertIn("--daemon", binpkgs_text)
        self.assertIn('"_async=true"', binpkgs_text)

        profile_text = PROFILE_YML.read_text(encoding="utf-8")
        self.assertIn(
            "resume_encryption_key: ${{ secrets.RESUME_ENCRYPTION_KEY }}",
            profile_text,
        )
        for wf_name in (
            "_resumable-pipeline.yml",
            "bootstrap.yml",
            "build.yml",
            "update.yml",
        ):
            wf_text = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
            self.assertIn(
                "RESUME_ENCRYPTION_KEY: ${{ secrets.RESUME_ENCRYPTION_KEY }}",
                wf_text,
            )
        build_install_text = (
            REPO_ROOT / "bin" / "build-install.sh"
        ).read_text(encoding="utf-8")
        self.assertNotIn("RESUME_ENCRYPTION_KEY", build_install_text)

    def test_composite_action_preserves_host_packages_and_start_time(
        self,
    ) -> None:
        text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        first_step = re.search(
            r"^  steps:\n    - name: Record Job Start Time\n"
            r"      shell: bash\n"
            r"      run: \|\n"
            r"        printf \"JOB_START_TIME=%s\\n\"",
            text,
            flags=re.MULTILINE,
        )
        self.assertIsNotNone(first_step)

        keep_match = re.search(
            r"uses:\s*compact-orb/maximize-runner-storage@v4\n"
            r"      with:\n"
            r"        create-filesystem:\s*'false'\n"
            r"        keep-packages:\s*\|\n"
            r"((?:          [a-z0-9.+-]+\n)+)",
            text,
        )
        self.assertIsNotNone(keep_match)
        keep_pkgs = [
            line.strip() for line in keep_match.group(1).splitlines()
        ]

        install_match = re.search(
            r"name:\s*Install Host Dependencies\n"
            r"(?:      #.*\n)*"
            r"      uses:\s*eclipse-score/apt-install@[^\n]+\n"
            r"      with:\n"
            r"        packages:\s*\|\n"
            r"((?:          [a-z0-9.+-]+\n)+)",
            text,
        )
        self.assertIsNotNone(install_match)
        install_pkgs = [
            line.strip() for line in install_match.group(1).splitlines()
        ]

        self.assertEqual(keep_pkgs, install_pkgs)
        for required_pkg in (
            "btrfs-progs",
            "curl",
            "fuse3",
            "gawk",
            "git",
            "gnupg",
            "unzip",
            "xz-utils",
        ):
            self.assertIn(required_pkg, keep_pkgs)

    def test_configure_apt_retries_runs_before_apt_install(self) -> None:
        targets = [
            ATTEMPT_ACTION_YML,
            WORKFLOWS_DIR / "build-oci.yml",
            WORKFLOWS_DIR / "build-gce.yml",
            WORKFLOWS_DIR / "build-install.yml",
            WORKFLOWS_DIR / "build-ps4.yml",
        ]
        for path in targets:
            with self.subTest(file=path.name):
                text = path.read_text(encoding="utf-8")
                apt_cfg = "uses: ./.github/actions/configure-apt-retries"
                apt_inst = "uses: eclipse-score/apt-install@"
                self.assertIn(apt_cfg, text)
                self.assertIn(apt_inst, text)
                self.assertLess(text.index(apt_cfg), text.index(apt_inst))

    def test_composite_action_uses_heuristic_btrfs_compression(self) -> None:
        action_text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        self.assertNotIn("compress-force", action_text)
        for script_path in (INIT_BTRFS_SH, RESTORE_RESUME_SH):
            with self.subTest(script=script_path.name):
                script_text = script_path.read_text(encoding="utf-8")
                self.assertIn(
                    "--options=loop,noatime,compress=zstd:3", script_text
                )
                self.assertNotIn("compress-force", script_text)

    def test_workaround_input_descriptions_match_bootstrap(self) -> None:
        workflow_expectations = (
            (WORKFLOWS_DIR / "bootstrap.yml", False),
            (PIPELINE_YML, True),
        )
        for path, require_mode_suffix in workflow_expectations:
            with self.subTest(file=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("instead of full rebuild", text)
                match = re.search(
                    r"^      workaround:\n"
                    r"        description: >-\n"
                    r"((?:          .+\n)+)"
                    r"        required: false\n"
                    r"        type: boolean\n"
                    r"        default: false\n",
                    text,
                    flags=re.MULTILINE,
                )
                self.assertIsNotNone(match)
                desc = " ".join(
                    line.strip() for line in match.group(1).splitlines()
                )
                self.assertIn("clang/lld/aria2", desc)
                self.assertIn("seed_stage", desc)
                self.assertNotIn("instead of full rebuild", desc)
                if require_mode_suffix:
                    self.assertTrue(desc.endswith("(bootstrap)"))


class TestSparseImagePackaging(unittest.TestCase):
    def test_publish_resume_stage_uses_sparse_tar_not_raw_zstd(self) -> None:
        text = (REPO_ROOT / "lib" / "build" / "stages.sh").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"^publish_resume_stage\(\) \{.*?^\}",
            text,
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match)
        body = match.group(0)
        self.assertIn("package_sparse_image /btrfs.img -", body)
        self.assertIn("s3_rclone rcat", body)
        self.assertNotIn("${image_file}", body)
        self.assertNotIn("${encrypted_file}", body)
        self.assertNotRegex(body, r"\bzstd\b")
        self.assertNotIn(".img.zst", text)

    def test_build_ps4_uses_sparse_tar_not_raw_zstd(self) -> None:
        text = (REPO_ROOT / "bin" / "build-ps4.sh").read_text(encoding="utf-8")
        self.assertIn('OUTPUT_FILE="${PS4_DIR}/linux.img.tar.zst"', text)
        self.assertIn(
            'write_and_sign_stream "${OUTPUT_FILE}" "${OUTPUT_SIG_FILE}" \\\n'
            '    package_sparse_image "${RAW_IMAGE}" -',
            text,
        )
        self.assertNotIn('sign_file "${OUTPUT_FILE}"', text)
        self.assertNotRegex(text, re.compile(r"^\s*zstd\b", re.MULTILINE))
        self.assertNotIn("${RAW_IMAGE}.zst", text)

    def test_build_gce_uses_single_pass_write_and_sign_stream(self) -> None:
        text = (REPO_ROOT / "bin" / "build-gce.sh").read_text(encoding="utf-8")
        self.assertIn(
            'write_and_sign_stream "${image_file}" "${image_sig_file}" \\\n'
            '    tar --create --directory="${RAW_DIR}" --file=- \\\n'
            '    --format=oldgnu "${tar_compress_args[@]}" "disk.raw"',
            text,
        )
        self.assertNotIn('sign_file "${image_file}"', text)

    def test_readme_matches_ps4_artifact_and_sparse_tar_extraction(
        self,
    ) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("linux.img.tar.zst", readme)
        self.assertNotIn("linux.img.zst", readme)
        self.assertIn(
            'tar --extract --file="linux.img.tar.zst" --sparse', readme
        )
        self.assertIn('--use-compress-program="zstd"', readme)


class TestBootstrapStage3InitHandoff(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bootstrap-handoff-test-"))
        self.repo_dir = self.tmp / "repo"
        (self.repo_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", self.repo_dir / "lib")
        (self.repo_dir / "config").mkdir(parents=True)
        (self.repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.repo_dir / "bin" / "bootstrap.sh",
        )
        shutil.copy2(
            REPO_ROOT / "config" / "env",
            self.repo_dir / "config" / "env",
        )
        self.events_log = self.tmp / "events.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bootstrap(
        self,
        *,
        timeout: str,
        start_time: int,
        stage3_exit: int = 0,
        resume_id: str = "12345",
    ) -> subprocess.CompletedProcess[str]:
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = f"""
EVENTS_LOG="{self.events_log}"
STAGE3_EXIT="{stage3_exit}"

_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}

check_root() {{ :; }}
check_required_commands() {{ :; }}
chroot_install_file() {{ :; }}
prepare_chroot_environment() {{
    local target_dir="${{!#}}"
    mkdir --parents "${{BUILD_DIR}}/seed/tmp/stage/var/cache/edb"
    _record "prepare_chroot_environment"
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{
    _record "configure_portage" "$3"
}}
install_secureboot_keys() {{ :; }}
install_portage_gpg_key() {{ :; }}
mount_repos() {{ :; }}
unmount_repos() {{ _record "unmount_repos"; }}
unmount_signing_keys() {{ _record "unmount_signing_keys"; }}
start_binary_packages_mount() {{ _record "start_binary_packages_mount"; }}
finish_binary_packages_mount() {{ _record "finish_binary_packages_mount"; }}
chroot_run() {{
    local target_dir="$1"
    if [[ "${{target_dir}}" == "${{STAGE_DIR}}" ]]; then
        _record "chroot_run" "stage3" "${{CHROOT_TIMEOUT:-}}"
        return "${{STAGE3_EXIT}}"
    fi
    mkdir --parents "${{SEED_STAGE_BIND_DIR}}/var/cache/edb"
    _record "chroot_run" "stage1"
    return 0
}}
publish_resume_stage() {{
    _record "publish_resume_stage" "$4"
}}
clear_resume_stage() {{
    shift 2
    _record "clear_resume_stage" "$@"
}}
handle_build_timeout() {{
    _record "handle_build_timeout" "$4"
    exit 0
}}
handle_build_failure() {{
    _record "handle_build_failure" "$4"
    exit "$4"
}}
finish_stage_build() {{
    shift 3
    _record "finish_stage_build" "$@"
}}
"""
        (self.repo_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )

        cmd = [
            "bash",
            str(self.repo_dir / "bin" / "bootstrap.sh"),
            "--profile",
            "gentoo:default/linux/amd64/23.0",
            "--seed-stage",
            "gentoo:default/linux/amd64/23.0",
            "--timeout",
            timeout,
            "--start-time",
            str(start_time),
        ]
        if resume_id:
            cmd.extend(["--resume-id", resume_id])

        return subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            text=True,
        )

    def test_continues_directly_into_stage3_when_over_600s_remain(
        self,
    ) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="330m",
            start_time=now - 60,
            stage3_exit=0,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertNotIn("publish_resume_stage stage3-init", events)
        self.assertIn("configure_portage stage3", events)
        self.assertTrue(
            any(e.startswith("chroot_run stage3 ") for e in events),
            msg=events,
        )
        self.assertIn(
            "finish_stage_build stage3 stage3-init stage1 seed-ready"
            " seed-update",
            events,
        )
        self.assertNotIn(
            "clear_resume_stage stage3-init stage1 seed-ready seed-update",
            events,
        )
        build_dir = self.repo_dir / "build"
        self.assertFalse((build_dir / "seed").exists())
        self.assertTrue((build_dir / "stage").is_dir())
        self.assertFalse(
            (build_dir / "stage" / "var" / "cache" / "edb").exists()
        )

    def test_uploads_stage3_init_and_exits_when_600s_or_less_remain(
        self,
    ) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="10m",
            start_time=now - 1,
            stage3_exit=0,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        combined = result.stdout + result.stderr
        self.assertIn("Stage 1 finished with <= 10m remaining;", combined)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("publish_resume_stage stage3-init", events)
        self.assertIn(
            "clear_resume_stage stage1 seed-ready seed-update", events
        )
        self.assertNotIn("configure_portage stage3", events)
        self.assertFalse(
            any(e.startswith("chroot_run stage3 ") for e in events),
            msg=events,
        )
        build_dir = self.repo_dir / "build"
        self.assertFalse((build_dir / "seed").exists())
        self.assertTrue((build_dir / "stage").is_dir())
        self.assertFalse(
            (build_dir / "stage" / "var" / "cache" / "edb").exists()
        )

    def test_stage3_timeout_clears_all_prior_snapshots(self) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="330m",
            start_time=now - 60,
            stage3_exit=124,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        clear_event = (
            "clear_resume_stage stage3-init stage1 seed-ready seed-update"
        )
        self.assertIn(clear_event, events)
        self.assertIn("handle_build_timeout 12345", events)
        self.assertLess(
            events.index(clear_event),
            events.index("handle_build_timeout 12345"),
        )

    def test_stage3_failure_clears_all_prior_snapshots(self) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="330m",
            start_time=now - 60,
            stage3_exit=2,
        )
        self.assertEqual(result.returncode, 2, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        clear_event = (
            "clear_resume_stage stage3-init stage1 seed-ready seed-update"
        )
        self.assertIn(clear_event, events)
        self.assertIn("handle_build_failure 2", events)
        self.assertLess(
            events.index(clear_event),
            events.index("handle_build_failure 2"),
        )


class TestBootstrapSeedPortageOrdering(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bootstrap-seed-order-"))
        self.repo_dir = self.tmp / "repo"
        (self.repo_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", self.repo_dir / "lib")
        (self.repo_dir / "config").mkdir(parents=True)
        (self.repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.repo_dir / "bin" / "bootstrap.sh",
        )
        shutil.copy2(
            REPO_ROOT / "config" / "env",
            self.repo_dir / "config" / "env",
        )
        self.events_log = self.tmp / "events.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bootstrap(
        self,
        *,
        extra_args: list[str] | None = None,
        seed_update_exit: int = 0,
        resume_stage: str = "",
        timeout: str = "330m",
        start_time: int | None = None,
        resume_id: str = "12345",
    ) -> subprocess.CompletedProcess[str]:
        self.events_log.unlink(missing_ok=True)
        if start_time is None:
            start_time = int(time.time()) - 60

        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = f"""
EVENTS_LOG="{self.events_log}"
SEED_UPDATE_EXIT="{seed_update_exit}"
MOCK_RESUME_STAGE="{resume_stage}"

_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}

check_root() {{ :; }}
check_required_commands() {{ :; }}
chroot_create_file() {{ :; }}
chroot_install_file() {{ :; }}
chroot_create_directory() {{
    mkdir --parents "$2"
}}
resolve_resume_stage() {{
    if [[ -n "${{MOCK_RESUME_STAGE}}" ]]; then
        if [[ "${{MOCK_RESUME_STAGE}}" != "seed-ready" ]]; then
            mkdir --parents "${{SEED_CRIU_DIR}}"
        fi
        printf '%s\\n' "${{MOCK_RESUME_STAGE}}"
        return 0
    fi
    return 1
}}
prepare_chroot_environment() {{
    mkdir --parents "${{BUILD_DIR}}/seed/tmp/stage/var/cache/edb"
    _record "prepare_chroot_environment"
}}
remove_portage_configuration() {{
    _record "remove_portage_configuration"
}}
configure_portage() {{
    _record "configure_portage" "$3"
}}
install_secureboot_keys() {{
    _record "install_secureboot_keys"
}}
install_portage_gpg_key() {{ :; }}
mount_repos() {{ :; }}
unmount_repos() {{ _record "unmount_repos"; }}
unmount_signing_keys() {{ _record "unmount_signing_keys"; }}
start_binary_packages_mount() {{ :; }}
finish_binary_packages_mount() {{ :; }}
chroot_run() {{
    local target_dir="$1"
    local cmd="${{2:-}}"
    if [[ "${{target_dir}}" == "${{STAGE_DIR}}" ]]; then
        _record "chroot_run" "stage3"
        return 0
    fi
    if [[ "${{cmd}}" == *"/tmp/build.py"* ]]; then
        mkdir --parents "${{SEED_STAGE_BIND_DIR}}/var/cache/edb"
        _record "chroot_run" "stage1"
        return 0
    fi
    if [[ "${{cmd}}" == *"sys-apps/baselayout"* ]]; then
        _record "chroot_run" "stage1-baselayout"
        return 0
    fi
    if [[ "${{cmd}}" == *"dev-lang/perl"* ]]; then
        _record "chroot_run" "workaround-seed-update" \
            "${{CHROOT_CRIU_RESUME:-0}}"
        return "${{SEED_UPDATE_EXIT}}"
    fi
    if [[ "${{cmd}}" == *"--getbinpkg"* && "${{cmd}}" == *"@world"* ]]; then
        if (( WORKAROUND == 1 )); then
            _record "chroot_run" "workaround-world"
            return 0
        fi
        _record "chroot_run" "seed-update" "${{CHROOT_CRIU_RESUME:-0}}"
        return "${{SEED_UPDATE_EXIT}}"
    fi
    if [[ -z "${{cmd}}" && "${{CHROOT_CRIU_RESUME:-0}}" == "1" ]]; then
        _record "chroot_run" "seed-update" "${{CHROOT_CRIU_RESUME:-0}}"
        return "${{SEED_UPDATE_EXIT}}"
    fi
    _record "chroot_run" "workaround-prep"
    return 0
}}
publish_resume_stage() {{
    _record "publish_resume_stage" "$4"
}}
clear_resume_stage() {{
    shift 2
    _record "clear_resume_stage" "$@"
}}
finish_stage_build() {{
    _record "finish_stage_build" "$4"
}}
"""
        (self.repo_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )

        cmd = [
            "bash",
            str(self.repo_dir / "bin" / "bootstrap.sh"),
            "--profile",
            "automatic-journey:amd64/x86-64-v3/gnome",
            "--timeout",
            timeout,
            "--start-time",
            str(start_time),
        ]
        if resume_id:
            cmd.extend(["--resume-id", resume_id])
        if extra_args:
            cmd.extend(extra_args)

        return subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            text=True,
        )

    def test_default_seed_runs_binpkg_update_before_stage1_portage(
        self,
    ) -> None:
        result = self._run_bootstrap()
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        seed_idx = events.index("chroot_run seed-update 0")
        rm_idx = events.index("remove_portage_configuration")
        cfg_idx = events.index("configure_portage stage1")
        sb_idx = events.index("install_secureboot_keys")
        baselayout_idx = events.index("chroot_run stage1-baselayout")
        stage1_idx = events.index("chroot_run stage1")

        self.assertLess(seed_idx, rm_idx, msg=events)
        self.assertLess(rm_idx, cfg_idx, msg=events)
        self.assertLess(cfg_idx, sb_idx, msg=events)
        self.assertLess(sb_idx, baselayout_idx, msg=events)
        self.assertLess(baselayout_idx, stage1_idx, msg=events)
        self.assertEqual(events.count("configure_portage stage1"), 1)

    def test_seed_update_timeout_and_resume_preserves_portage_order(
        self,
    ) -> None:
        first = self._run_bootstrap(seed_update_exit=124)
        self.assertEqual(first.returncode, 0, msg=first.stderr)

        first_events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("chroot_run seed-update 0", first_events)
        self.assertIn("publish_resume_stage seed-update", first_events)
        self.assertNotIn("remove_portage_configuration", first_events)
        self.assertNotIn("configure_portage stage1", first_events)
        self.assertNotIn("install_secureboot_keys", first_events)

        resumed = self._run_bootstrap(
            extra_args=["--resume"],
            resume_stage="seed-update",
            seed_update_exit=0,
        )
        self.assertEqual(resumed.returncode, 0, msg=resumed.stderr)

        resumed_events = self.events_log.read_text(
            encoding="utf-8"
        ).splitlines()
        seed_idx = resumed_events.index("chroot_run seed-update 1")
        rm_idx = resumed_events.index("remove_portage_configuration")
        cfg_idx = resumed_events.index("configure_portage stage1")
        sb_idx = resumed_events.index("install_secureboot_keys")
        baselayout_idx = resumed_events.index("chroot_run stage1-baselayout")
        stage1_idx = resumed_events.index("chroot_run stage1")

        self.assertLess(seed_idx, rm_idx, msg=resumed_events)
        self.assertLess(rm_idx, cfg_idx, msg=resumed_events)
        self.assertLess(cfg_idx, sb_idx, msg=resumed_events)
        self.assertLess(sb_idx, baselayout_idx, msg=resumed_events)
        self.assertLess(baselayout_idx, stage1_idx, msg=resumed_events)
        self.assertEqual(resumed_events.count("configure_portage stage1"), 1)

    def test_seed_stage_applies_stage1_portage_immediately(self) -> None:
        result = self._run_bootstrap(
            extra_args=[
                "--seed-stage",
                "gentoo:default/linux/amd64/23.0",
            ],
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertFalse(
            any(e.startswith("chroot_run seed-update") for e in events),
            msg=events,
        )
        prep_idx = events.index("prepare_chroot_environment")
        rm_idx = events.index("remove_portage_configuration")
        cfg_idx = events.index("configure_portage stage1")
        sb_idx = events.index("install_secureboot_keys")
        baselayout_idx = events.index("chroot_run stage1-baselayout")

        self.assertLess(prep_idx, rm_idx, msg=events)
        self.assertLess(rm_idx, cfg_idx, msg=events)
        self.assertLess(cfg_idx, sb_idx, msg=events)
        self.assertLess(sb_idx, baselayout_idx, msg=events)
        self.assertEqual(events.count("configure_portage stage1"), 1)

    def test_workaround_applies_stage1_portage_before_workaround_update(
        self,
    ) -> None:
        result = self._run_bootstrap(extra_args=["--workaround"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        world_idx = events.index("chroot_run workaround-world")
        rm_idx = events.index("remove_portage_configuration")
        cfg_idx = events.index("configure_portage stage1")
        sb_idx = events.index("install_secureboot_keys")
        seed_idx = events.index("chroot_run workaround-seed-update 0")

        self.assertLess(world_idx, rm_idx, msg=events)
        self.assertLess(rm_idx, cfg_idx, msg=events)
        self.assertLess(cfg_idx, sb_idx, msg=events)
        self.assertLess(sb_idx, seed_idx, msg=events)
        self.assertEqual(events.count("configure_portage stage1"), 1)

    def test_resume_distinguishes_s3_error_from_missing_snapshot(
        self,
    ) -> None:
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        cases = (
            (
                "missing_snapshot",
                4,
                1,
                "No resume snapshot found",
            ),
            (
                "s3_outage",
                7,
                2,
                "Failed to query S3 for resume snapshots",
            ),
        )
        for label, rclone_rc, expected_rc, expected_msg in cases:
            with self.subTest(case=label):
                stubs = f"""
check_root() {{ :; }}
check_required_commands() {{ :; }}
s3_rclone() {{
    printf 'simulated rclone rc %d\\n' "{rclone_rc}" >&2
    return {rclone_rc}
}}
"""
                (self.repo_dir / "lib" / "build.sh").write_text(
                    build_sh + "\n" + stubs, encoding="utf-8"
                )
                env = os.environ.copy()
                env["TMPDIR"] = str(self.tmp)
                res = subprocess.run(
                    [
                        "bash",
                        str(self.repo_dir / "bin" / "bootstrap.sh"),
                        "--profile=automatic-journey:amd64/x86-64-v3/gnome",
                        "--resume",
                        "--resume-id=12345",
                    ],
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(res.returncode, expected_rc, msg=res.stderr)
                self.assertIn(expected_msg, res.stderr)


class TestStreamingResumeRestore(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._gpg_tmp = Path(tempfile.mkdtemp(prefix="stream-restore-gpg-"))
        cls.gnupg = cls._gpg_tmp / "gnupg"
        cls.gnupg.mkdir(mode=0o700)
        cls.other_gnupg = cls._gpg_tmp / "other-gnupg"
        cls.other_gnupg.mkdir(mode=0o700)
        cls.pub_key = cls._gpg_tmp / "signing.asc"
        cls.other_pub_key = cls._gpg_tmp / "other.asc"
        try:
            generate_gpg_keypair(
                cls.gnupg,
                "Test Signer <signer@example.invalid>",
                pub_path=cls.pub_key,
            )
            generate_gpg_keypair(
                cls.other_gnupg,
                "Other Signer <other@example.invalid>",
                pub_path=cls.other_pub_key,
            )
        except Exception:
            kill_gpg(cls.gnupg)
            kill_gpg(cls.other_gnupg)
            shutil.rmtree(cls._gpg_tmp, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        kill_gpg(cls.gnupg)
        kill_gpg(cls.other_gnupg)
        shutil.rmtree(cls._gpg_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="stream-restore-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_signed_encrypted_archive(
        self,
        *,
        out_dir: Path,
        image_filename: str,
        key: str = "test-resume-key",
        payload: bytes = b"btrfs-image-payload-bytes",
        sign_homedir: Path | None = None,
    ) -> tuple[Path, Path]:
        if sign_homedir is None:
            sign_homedir = self.gnupg
        raw_tar = self.tmp / "raw.tar"
        img_src = self.tmp / "btrfs.img"
        img_src.write_bytes(payload)
        subprocess.run(
            [
                "tar",
                "--create",
                "--file",
                str(raw_tar),
                "-C",
                str(self.tmp),
                "btrfs.img",
            ],
            check=True,
            capture_output=True,
        )
        enc_path = out_dir / image_filename
        sig_path = out_dir / f"{image_filename}.sig"
        enc_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
export RESUME_ENCRYPTION_KEY="{key}"
encrypt_resume_file "{raw_tar}" "{enc_path}"
"""
        subprocess.run(
            ["bash", "-c", enc_script],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--homedir",
                str(sign_homedir),
                "--detach-sign",
                "--output",
                str(sig_path),
                "--yes",
                str(enc_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return enc_path, sig_path

    def test_verify_file_and_decrypt_resume_file_stdin_modes(self) -> None:
        payload = self.tmp / "payload.bin"
        payload.write_text(
            "stream-verify-and-decrypt-payload", encoding="utf-8"
        )
        enc_file = self.tmp / "payload.gpg"
        sig_file = self.tmp / "payload.gpg.sig"

        enc_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
export RESUME_ENCRYPTION_KEY="stream-secret"
encrypt_resume_file - - < "{payload}" > "{enc_file}"
"""
        res = subprocess.run(
            ["bash", "-c", enc_script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        subprocess.run(
            [
                "gpg",
                "--batch",
                "--homedir",
                str(self.gnupg),
                "--detach-sign",
                "--output",
                str(sig_file),
                "--yes",
                str(enc_file),
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        # Valid stdin verify and decrypt succeed.
        ok_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
export RESUME_ENCRYPTION_KEY="stream-secret"
verify_file "{sig_file}" - "{self.pub_key}" < "{enc_file}"
out="$(decrypt_resume_file - < "{enc_file}")"
[[ "${{out}}" == "stream-verify-and-decrypt-payload" ]]
"""
        ok_res = subprocess.run(
            ["bash", "-c", ok_script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)

        # Tampered stdin fails verify_file.
        tampered = self.tmp / "tampered.gpg"
        data = bytearray(enc_file.read_bytes())
        data[-1] ^= 0xFF
        tampered.write_bytes(bytes(data))
        bad_verify = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                f'source "{REPO_ROOT}/lib/common.sh"\n'
                f'verify_file "{sig_file}" - "{self.pub_key}" < "{tampered}"',
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(bad_verify.returncode, 0)

        # Wrong public key fails fingerprint pinning in verify_file stdin mode.
        wrong_key = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                f'source "{REPO_ROOT}/lib/common.sh"\n'
                f'verify_file "{sig_file}" - "{self.other_pub_key}"'
                f' < "{enc_file}"',
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(wrong_key.returncode, 0)

        # Wrong passphrase fails decrypt_resume_file stdin mode.
        wrong_pass = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                f'source "{REPO_ROOT}/lib/common.sh"\n'
                'RESUME_ENCRYPTION_KEY="wrong" decrypt_resume_file -'
                f' < "{enc_file}"',
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(wrong_pass.returncode, 0)

    def _run_action_download_step(
        self,
        *,
        mode: str = "build",
        resume_stage: str = "stage3",
        profile: str = "automatic-journey:amd64/x86-64-v3/gnome",
        run_id: str = "55555",
        tamper_stream: bool = False,
        sign_with_other_key: bool = False,
        fail_stage: str = "",
        fail_cat_times: int = 0,
        stream_sleep: float = 0.0,
        verify_sleep: float = 0.0,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Path]]:
        case_dir = Path(tempfile.mkdtemp(dir=self.tmp, prefix="case-"))
        s3_dir = case_dir / "s3"
        s3_dir.mkdir()
        root_dir = case_dir / "root"
        tmp_dir = root_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        resume_dir = tmp_dir / "resume"
        resume_extract_dir = tmp_dir / "resume-extract"
        workspace = case_dir / "workspace"
        workspace.mkdir()
        github_env = case_dir / "github_env"
        github_env.write_text("", encoding="utf-8")
        events_log = case_dir / "events.log"
        resume_dir_listing = case_dir / "resume_listing.log"
        cat_attempts_file = case_dir / "cat_attempts.txt"
        bin_dir = case_dir / "bin"
        bin_dir.mkdir()

        repo_profile = profile.split(":", 1)[1]
        stage_prefix = f"{resume_stage}-{repo_profile.replace('/', '-')}"
        image_filename = f"{stage_prefix}-resume-{run_id}.img.tar.zst.gpg"
        if verify_sleep > 0:
            # Write raw uncompressed tar directly into s3_dir so the
            # pass-through decrypt_resume_file stub feeds tar cleanly.
            raw_tar = case_dir / "raw.tar"
            img_src = case_dir / "btrfs.img"
            img_src.write_bytes(b"btrfs-image-payload-bytes")
            subprocess.run(
                [
                    "tar",
                    "--create",
                    "--file",
                    str(raw_tar),
                    "-C",
                    str(case_dir),
                    "btrfs.img",
                ],
                check=True,
                capture_output=True,
            )
            shutil.copy2(raw_tar, s3_dir / image_filename)
            (s3_dir / f"{image_filename}.sig").write_text(
                "mock-sig", encoding="utf-8"
            )
            enc_path = s3_dir / image_filename
        else:
            enc_path, _ = self._create_signed_encrypted_archive(
                out_dir=s3_dir,
                image_filename=image_filename,
                sign_homedir=(
                    self.other_gnupg if sign_with_other_key else self.gnupg
                ),
            )
        if tamper_stream:
            buf = bytearray(enc_path.read_bytes())
            buf[0] ^= 0xFF
            enc_path.write_bytes(bytes(buf))

        # Provide a zstd shim that passes through uncompressed test tar data.
        zstd_shim = bin_dir / "zstd"
        zstd_shim.write_text("#!/usr/bin/env bash\ncat\n", encoding="utf-8")
        zstd_shim.chmod(0o755)

        # Provide a sudo shim that strips sudo flags and executes commands.
        sudo_shim = bin_dir / "sudo"
        sudo_shim.write_text(
            """#!/usr/bin/env bash
while [[ "${1:-}" == -* ]]; do
  shift
done
exec "$@"
""",
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)

        # Provide an rclone shim for mount --daemon, rc vfs/refresh, copy, cat.
        rclone_shim = bin_dir / "rclone"
        rclone_shim.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
args=("$@")
subcmd=""
for a in "${{args[@]}}"; do
  case "$a" in
    mount|rc|copy|cat) subcmd="$a"; break ;;
  esac
done
case "$subcmd" in
  mount)
    printf 'rclone_mount %s\\n' "$*" >> "{events_log}"
    if [[ "{fail_stage}" == "rclone_mount" ]]; then
      exit 1
    fi
    target="${{args[${{#args[@]}}-1]}}"
    mkdir --parents "${{target}}"
    : > "${{target}}/.mounted"
    exit 0
    ;;
  rc)
    printf 'rclone_rc %s\\n' "$*" >> "{events_log}"
    if [[ "{fail_stage}" == "rclone_rc" ]]; then
      exit 1
    fi
    if [[ " $* " == *" core/pid "* ]]; then
      printf '{{"pid": 4321}}\\n'
    else
      printf '{{"jobid": 7}}\\n'
    fi
    exit 0
    ;;
  copy)
    printf 'rclone_copy %s\\n' "$*" >> "{events_log}"
    files_list=""
    prev=""
    for a in "${{args[@]}}"; do
      if [[ "$prev" == "--files-from-raw" ]]; then
        files_list="$a"
        break
      fi
      prev="$a"
    done
    dst="${{args[${{#args[@]}}-1]}}"
    while IFS= read -r fname; do
      cp "{s3_dir}/${{fname}}" "${{dst}}/${{fname}}"
    done < "${{files_list}}"
    exit 0
    ;;
  cat)
    printf 'rclone_cat_start %s\\n' "$*" >> "{events_log}"
    ls -A "{resume_dir}" >> "{resume_dir_listing}" 2>/dev/null || true
    cat_count=0
    if [[ -f "{cat_attempts_file}" ]]; then
      cat_count="$(cat "{cat_attempts_file}")"
    fi
    cat_count=$(( cat_count + 1 ))
    printf '%d\\n' "${{cat_count}}" > "{cat_attempts_file}"
    if [[ "{fail_stage}" == "s3_rclone_cat" ]] \
      || (( {fail_cat_times} > 0 && cat_count <= {fail_cat_times} )); then
      : > "{resume_extract_dir}/partial.stale"
      exit 1
    fi
    if [[ "{stream_sleep}" != "0.0" ]]; then
      sleep {stream_sleep}
    fi
    obj="${{args[${{#args[@]}}-1]##*/}}"
    cat "{s3_dir}/${{obj}}"
    printf 'rclone_cat_end\\n' >> "{events_log}"
    exit 0
    ;;
esac
exit 1
""",
            encoding="utf-8",
        )
        rclone_shim.chmod(0o755)

        if fail_stage == "tar":
            tar_shim = bin_dir / "tar"
            tar_shim.write_text(
                "#!/usr/bin/env bash\nexit 1\n", encoding="utf-8"
            )
            tar_shim.chmod(0o755)

        for cmd_name in ("mount", "umount", "chown", "git"):
            shim = bin_dir / cmd_name
            if cmd_name == "mount":
                body = f"""#!/usr/bin/env bash
printf 'mount %s\\n' "$*" >> "{events_log}"
if [[ "{fail_stage}" == "mount" ]]; then
  exit 1
fi
exit 0
"""
            elif cmd_name == "umount":
                body = f"""#!/usr/bin/env bash
printf 'umount %s\\n' "$*" >> "{events_log}"
exit 0
"""
            else:
                body = f"""#!/usr/bin/env bash
printf '{cmd_name} %s\\n' "$*" >> "{events_log}"
exit 0
"""
            shim.write_text(body, encoding="utf-8")
            shim.chmod(0o755)
        stub_missing_common_commands(bin_dir)

        raw_script = RESTORE_RESUME_SH.read_text(encoding="utf-8")
        # Rewrite host paths (/tmp/resume, /tmp/resume-extract, /btrfs.img,
        # /mnt/btrfs, --tmpdir="/tmp") into the isolated case root_dir.
        host_tmp = f"{os.sep}tmp"
        rewritten = (
            raw_script.replace(
                f"{host_tmp}/resume-extract", str(resume_extract_dir)
            )
            .replace(f"{host_tmp}/resume", str(resume_dir))
            .replace("/mnt/btrfs", str(root_dir / "mnt" / "btrfs"))
            .replace(f'--tmpdir="{host_tmp}"', f'--tmpdir="{tmp_dir}"')
            .replace(
                '"${SIGNING_PUBLIC_KEY_FILE}"',
                f'"{self.pub_key}"',
            )
        )
        rewritten = re.sub(
            r"(?<=[\s\"'])/btrfs\.img\b", f"{root_dir}/btrfs.img", rewritten
        )

        extra_overrides = ""
        if verify_sleep > 0:
            extra_overrides += f"""
verify_file() {{
    printf 'verify_start\\n' >> "{events_log}"
    sleep {verify_sleep}
    cat > /dev/null
    printf 'verify_end\\n' >> "{events_log}"
    return 0
}}
decrypt_resume_file() {{
    cat
}}
"""
        if fail_stage == "decrypt":
            extra_overrides += "decrypt_resume_file() { return 1; }\n"
        elif fail_stage == "tee":
            extra_overrides += "tee() { return 1; }\n"

        if extra_overrides:
            rewritten = rewritten.replace(
                "source lib/common.sh\n",
                f"source lib/common.sh\n{extra_overrides}\n",
                1,
            )

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["S3_SECRET_ACCESS_KEY"] = "test-s3-secret"
        env["RESUME_ENCRYPTION_KEY"] = "test-resume-key"
        env["MODE"] = mode
        env["TARGET_PROFILE"] = profile
        env["RESUME_STAGE"] = resume_stage
        env["SUDO_PRESERVE_ENV"] = "S3_SECRET_ACCESS_KEY,RESUME_ENCRYPTION_KEY"
        env["GITHUB_WORKSPACE"] = str(workspace)
        env["GITHUB_ENV"] = str(github_env)
        env["GITHUB_RUN_ID"] = run_id
        env["RESUME_RETRY_DELAY"] = "0"

        proc = subprocess.run(
            ["bash", "-e", "-c", rewritten],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            check=False,
            text=True,
        )
        paths = {
            "case_dir": case_dir,
            "root_dir": root_dir,
            "github_env": github_env,
            "events_log": events_log,
            "resume_listing": resume_dir_listing,
        }
        return proc, paths

    def test_streaming_restore_prewarms_fuse_for_binpkg_modes(self) -> None:
        for mode, stage in (
            ("build", "stage3"),
            ("update", "stage3"),
            ("bootstrap", "stage3"),
            ("bootstrap", "stage3-init"),
        ):
            with self.subTest(mode=mode, stage=stage):
                proc, paths = self._run_action_download_step(
                    mode=mode, resume_stage=stage
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                events = paths["events_log"].read_text(encoding="utf-8")
                self.assertIn("rclone_mount ", events)
                self.assertIn("--daemon", events)
                self.assertIn("--rc-job-expire-duration 1h", events)
                self.assertIn("rclone_rc ", events)
                self.assertIn("core/pid", events)
                self.assertIn("vfs/refresh recursive=true _async=true", events)
                self.assertIn("rclone_cat_start ", events)
                # Ensure rclone_mount and vfs/refresh started before streaming.
                self.assertLess(
                    events.index("rclone_mount "),
                    events.index("rclone_cat_start "),
                )
                self.assertLess(
                    events.index("rclone_rc "),
                    events.index("rclone_cat_start "),
                )
                # /tmp/resume must never contain the encrypted archive.
                listing = paths["resume_listing"].read_text(encoding="utf-8")
                self.assertNotRegex(listing, r"\.img\.tar\.zst\.gpg$")
                # btrfs.img moved to root and staging dirs removed.
                self.assertTrue((paths["root_dir"] / "btrfs.img").is_file())
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume").exists()
                )
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume-extract").exists()
                )
                # BINPKGS_HOST_DIR exported to GITHUB_ENV with saved job ID.
                gh_env = paths["github_env"].read_text(encoding="utf-8").strip()
                self.assertTrue(
                    gh_env.startswith("BINPKGS_HOST_DIR="), msg=gh_env
                )
                binpkg_dir = Path(gh_env.split("=", 1)[1])
                self.assertTrue(binpkg_dir.is_dir())
                self.assertEqual(
                    (binpkg_dir / "rclone-mount.pid")
                    .read_text(encoding="utf-8")
                    .strip(),
                    "4321",
                )
                self.assertEqual(
                    (binpkg_dir / "vfs-refresh.jobid")
                    .read_text(encoding="utf-8")
                    .strip(),
                    "7",
                )

    def test_early_bootstrap_phases_skip_fuse_prewarm(self) -> None:
        for stage in ("seed-update", "seed-ready", "stage1"):
            with self.subTest(stage=stage):
                proc, paths = self._run_action_download_step(
                    mode="bootstrap", resume_stage=stage
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                events = paths["events_log"].read_text(encoding="utf-8")
                self.assertNotIn("rclone_mount ", events)
                self.assertNotIn("rclone_rc ", events)
                self.assertIn("rclone_cat_start ", events)
                self.assertTrue((paths["root_dir"] / "btrfs.img").is_file())
                self.assertEqual(
                    paths["github_env"].read_text(encoding="utf-8").strip(), ""
                )

    def test_tampered_or_failed_stream_fails_closed_and_cleans_prewarm(
        self,
    ) -> None:
        cases = (
            ("tampered_archive", {"tamper_stream": True}),
            ("wrong_signing_key", {"sign_with_other_key": True}),
            ("s3_cat_error", {"fail_stage": "s3_rclone_cat"}),
            ("tee_error", {"fail_stage": "tee"}),
            ("decrypt_error", {"fail_stage": "decrypt"}),
            ("tar_error", {"fail_stage": "tar"}),
            ("mount_error", {"fail_stage": "mount"}),
        )
        for label, kwargs in cases:
            with self.subTest(case=label):
                proc, paths = self._run_action_download_step(
                    mode="build", resume_stage="stage3", **kwargs
                )
                self.assertNotEqual(proc.returncode, 0, msg=proc.stdout)
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume").exists()
                )
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume-extract").exists()
                )
                if label != "mount_error":
                    self.assertFalse(
                        (paths["root_dir"] / "btrfs.img").exists()
                    )
                events = paths["events_log"].read_text(encoding="utf-8")
                self.assertIn("umount ", events)
                self.assertEqual(
                    list((paths["root_dir"] / "tmp").glob("fluffy-binpkgs.*")),
                    [],
                )
                self.assertEqual(
                    paths["github_env"].read_text(encoding="utf-8").strip(), ""
                )

    def test_verify_and_stream_overlap_concurrently(self) -> None:
        phase_sleep = 0.60
        start = time.monotonic()
        proc, paths = self._run_action_download_step(
            mode="build",
            resume_stage="stage3",
            stream_sleep=phase_sleep,
            verify_sleep=phase_sleep,
        )
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        events = paths["events_log"].read_text(encoding="utf-8").splitlines()
        self.assertIn("verify_start", events)
        self.assertIn("rclone_cat_end", events)
        self.assertLess(
            events.index("verify_start"),
            events.index("rclone_cat_end"),
            msg=f"verify_file did not start concurrently with stream: {events}",
        )
        # Verify and stream both sleep 0.60s; sequential would take >= 1.20s.
        self.assertLess(
            elapsed,
            phase_sleep * 1.9,
            msg=f"Expected overlapped verify+stream, got {elapsed:.2f}s",
        )

    def test_streaming_restore_retries_transient_s3_cat_and_cleans_extract(
        self,
    ) -> None:
        proc, paths = self._run_action_download_step(
            mode="build",
            resume_stage="stage3",
            fail_cat_times=2,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        events = paths["events_log"].read_text(encoding="utf-8").splitlines()
        cat_starts = [e for e in events if e.startswith("rclone_cat_start ")]
        self.assertEqual(len(cat_starts), 3)
        self.assertTrue((paths["root_dir"] / "btrfs.img").is_file())
        self.assertFalse(
            (paths["root_dir"] / "tmp" / "resume-extract").exists()
        )


class TestScopedCriuRequirement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="scoped-criu-req-"))
        self.work_dir = self.tmp / "work"
        (self.work_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", self.work_dir / "lib")
        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.work_dir / "bin" / "bootstrap.sh",
        )
        for name in ("config", "keys", "portage"):
            os.symlink(REPO_ROOT / name, self.work_dir / name)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_init_stage_build_cmds(
        self,
        *,
        timeout: str = "",
        resume: str = "0",
        env_extra: dict[str, str] | None = None,
    ) -> list[str]:
        script = (
            bash_prelude(strict=True, include_build=True)
            + f"""
check_root() {{ :; }}
init_timeout_deadline() {{ :; }}
init_build_parallelism() {{ :; }}
prepare_stage_environment() {{ :; }}
check_required_commands() {{
    printf '%s\\n' "${{required_commands[@]}}"
}}
init_stage_build 0 "{timeout}" "" "gentoo:default/linux/amd64/23.0" \\
    "{resume}" ""
"""
        )
        env = os.environ.copy()
        env.pop("CHROOT_TIMEOUT", None)
        env.pop("CRIU_DIR", None)
        if env_extra:
            env.update(env_extra)
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        return [line for line in res.stdout.splitlines() if line]

    def _run_bootstrap_cmds(
        self,
        extra_args: list[str] | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> list[str]:
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = """
check_root() { :; }
check_required_commands() {
    printf '%s\\n' "${required_commands[@]}"
    exit 0
}
"""
        (self.work_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )
        cmd = [
            "bash",
            str(self.work_dir / "bin" / "bootstrap.sh"),
            "--profile",
            "automatic-journey:amd64/server",
        ]
        if extra_args:
            cmd.extend(extra_args)
        env = os.environ.copy()
        env.pop("CHROOT_TIMEOUT", None)
        env.pop("CRIU_DIR", None)
        if env_extra:
            env.update(env_extra)
        res = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        return [line for line in res.stdout.splitlines() if line]

    def test_init_stage_build_requires_criu_only_when_enabled(self) -> None:
        base_cmds = self._run_init_stage_build_cmds()
        self.assertNotIn("criu", base_cmds)
        self.assertNotIn("storageto", base_cmds)

        self.assertIn(
            "criu", self._run_init_stage_build_cmds(timeout="30m")
        )
        self.assertIn(
            "criu", self._run_init_stage_build_cmds(resume="1")
        )
        self.assertIn(
            "criu",
            self._run_init_stage_build_cmds(
                env_extra={"CHROOT_TIMEOUT": "10m"}
            ),
        )
        self.assertIn(
            "criu",
            self._run_init_stage_build_cmds(
                env_extra={"CRIU_DIR": str(self.tmp / "criu")}
            ),
        )

    def test_bootstrap_requires_criu_only_when_enabled(self) -> None:
        base_cmds = self._run_bootstrap_cmds()
        self.assertNotIn("criu", base_cmds)
        self.assertNotIn("storageto", base_cmds)

        self.assertIn(
            "criu", self._run_bootstrap_cmds(extra_args=["--timeout", "30m"])
        )
        self.assertIn(
            "criu", self._run_bootstrap_cmds(extra_args=["--resume"])
        )
        self.assertIn(
            "criu",
            self._run_bootstrap_cmds(env_extra={"CHROOT_TIMEOUT": "10m"}),
        )
        self.assertIn(
            "criu",
            self._run_bootstrap_cmds(
                env_extra={"CRIU_DIR": str(self.tmp / "criu")}
            ),
        )


class TestFinalAttemptExhaustion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="final-attempt-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _extract_run_script(block: str, step_name: str) -> str:
        match = re.search(
            rf"name:\s*{re.escape(step_name)}\n.*?run:\s*\|\n"
            r"((?:[ ]{6,}.*\n|\n)+)",
            block,
            flags=re.DOTALL,
        )
        if match is None:
            raise AssertionError(f"Step {step_name!r} run block not found")
        lines = match.group(1).splitlines()
        indents = [
            len(line) - len(line.lstrip(" "))
            for line in lines
            if line.strip()
        ]
        min_indent = min(indents)
        return "\n".join(
            line[min_indent:] if len(line) >= min_indent else ""
            for line in lines
        )

    def test_profile_workflow_passes_allow_resume_save_and_fails_cleanup(
        self,
    ) -> None:
        text = PROFILE_YML.read_text(encoding="utf-8")
        for attempt in range(1, 8):
            block = TestResumableWorkflowStructure._extract_job_block(
                text, f"attempt-{attempt}"
            )
            self.assertIn(
                f"allow_resume_save: ${{{{ inputs.max_attempts > {attempt}"
                " }}",
                block,
            )
        attempt8 = TestResumableWorkflowStructure._extract_job_block(
            text, "attempt-8"
        )
        self.assertIn('allow_resume_save: "false"', attempt8)

        cleanup = TestResumableWorkflowStructure._extract_job_block(
            text, "cleanup"
        )
        self.assertIn("EXHAUSTED:", cleanup)
        for attempt in range(1, 8):
            self.assertIn(f"inputs.max_attempts == {attempt} &&", cleanup)
            self.assertIn(
                f"needs.attempt-{attempt}.outputs.has_resume == 'true'",
                cleanup,
            )
        self.assertIn("inputs.max_attempts >= 8 &&", cleanup)
        self.assertIn("needs.attempt-8.outputs.has_resume == 'true'", cleanup)
        self.assertIn('if [[ "${EXHAUSTED}" == "true" ]]; then', cleanup)
        self.assertIn("exit 1", cleanup)

    def test_cleanup_step_exits_nonzero_on_defensive_exhaustion(self) -> None:
        text = PROFILE_YML.read_text(encoding="utf-8")
        cleanup = TestResumableWorkflowStructure._extract_job_block(
            text, "cleanup"
        )
        run_script = self._extract_run_script(cleanup, "Purge Run Snapshots")
        run_script = run_script.replace("${{ github.run_id }}", "77777")

        for exhausted, expected_rc in (("true", 1), ("false", 0)):
            with self.subTest(exhausted=exhausted):
                calls_log = self.tmp / f"cleanup-calls-{exhausted}.log"
                wrapper = (
                    "set -euo pipefail\n"
                    f'cd "{REPO_ROOT}"\n'
                    "s3_rclone() {\n"
                    f'    printf "%s\\n" "$*" >> "{calls_log}"\n'
                    "}\n"
                    + run_script
                )
                # Override s3_rclone after sourcing lib/build.sh.
                wrapper = wrapper.replace(
                    "source lib/build.sh",
                    "source lib/build.sh\n"
                    "s3_rclone() {\n"
                    f'    printf "%s\\n" "$*" >> "{calls_log}"\n'
                    "}",
                )
                env = os.environ.copy()
                env.update(
                    {
                        "EXHAUSTED": exhausted,
                        "MODE": "update",
                        "S3_SECRET_ACCESS_KEY": "dummy",
                        "TARGET_PROFILE": (
                            "automatic-journey:amd64/x86-64-v3/gnome"
                        ),
                    }
                )
                res = subprocess.run(
                    ["bash", "-c", wrapper],
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(res.returncode, expected_rc, msg=res.stderr)
                calls = calls_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(calls), 1, msg=calls)
                self.assertIn(
                    "stage3-amd64-x86-64-v3-gnome-resume-77777.*", calls[0]
                )
                if exhausted == "true":
                    self.assertIn("exhausted max_attempts", res.stderr)

    def test_composite_action_arg_gating_for_hosted_and_self_hosted(
        self,
    ) -> None:
        text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        self.assertIn("allow_resume_save:", text)
        self.assertIn(
            "ALLOW_RESUME_SAVE: ${{ inputs.allow_resume_save }}", text
        )
        self.assertIn("GITHUB_RUN_ID: ${{ github.run_id }}", text)
        self.assertIn('"${{ github.action_path }}/run-attempt.sh"', text)

        cases = [
            ("build", "true", "true", "1", True, False, False),
            ("build", "true", "false", "8", True, True, True),
            ("update", "true", "false", "4", True, True, True),
            ("bootstrap", "true", "false", "1", True, True, False),
            ("build", "false", "true", "1", False, False, False),
            ("update", "false", "false", "1", False, False, False),
            ("bootstrap", "false", "false", "1", False, False, False),
        ]
        for (
            mode,
            github_hosted,
            allow_save,
            attempt_num,
            expect_resume_id,
            expect_no_save,
            expect_resume,
        ) in cases:
            with self.subTest(
                mode=mode,
                github_hosted=github_hosted,
                allow_save=allow_save,
                attempt_num=attempt_num,
            ):
                args_log = self.tmp / (
                    f"args-{mode}-{github_hosted}-{allow_save}"
                    f"-{attempt_num}.log"
                )
                gh_out = self.tmp / (
                    f"ghout-{mode}-{github_hosted}-{allow_save}"
                    f"-{attempt_num}.log"
                )
                gh_out.write_text("", encoding="utf-8")
                resume_file = self.tmp / "resume-stage"
                resume_file.unlink(missing_ok=True)
                bin_dir = self.tmp / (
                    f"bin-{mode}-{github_hosted}-{allow_save}-{attempt_num}"
                )
                bin_dir.mkdir(exist_ok=True)
                sudo_shim = bin_dir / "sudo"
                sudo_shim.write_text(
                    "#!/usr/bin/env bash\n"
                    'if [[ "${1:-}" == "mkdir" ]]; then exit 0; fi\n'
                    'if [[ "${1:-}" == --preserve-env=* ]]; then shift; fi\n'
                    f'printf "%s\\n" "$@" > "{args_log}"\n',
                    encoding="utf-8",
                )
                sudo_shim.chmod(0o755)
                stub_missing_common_commands(bin_dir)
                env = os.environ.copy()
                env.update(
                    {
                        "ALLOW_RESUME_SAVE": allow_save,
                        "ATTEMPT_NUM": attempt_num,
                        "BINPKGS_HOST_DIR": "",
                        "BUILD_TIMEOUT": "330m",
                        "BUILD_USEPKG_EXCLUDE": "",
                        "CLEAN_BINPKGS": "false",
                        "CRIU_CPU_CLAMP": "auto",
                        "FIX_BINHOST": "true",
                        "GITHUB_HOSTED": github_hosted,
                        "GITHUB_OUTPUT": str(gh_out),
                        "GITHUB_RUN_ID": "55555",
                        "INPUT_PACKAGES": "",
                        "INPUT_PRE_PACKAGES": "",
                        "JOB_START_TIME": "1700000000",
                        "MODE": mode,
                        "NO_JOBS": "false",
                        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                        "RESUME_ENCRYPTION_KEY": "k",
                        "RESUME_STAGE_FILE": str(resume_file),
                        "S3_SECRET_ACCESS_KEY": "k",
                        "SECUREBOOT_KEY": "k",
                        "SEED_ARCH": "",
                        "SEED_NAME": "",
                        "SEED_STAGE": "",
                        "SIGNING_KEY": "k",
                        "SKIP_SYSTEM": "false",
                        "SUDO_PRESERVE_ENV": (
                            "SIGNING_KEY,S3_SECRET_ACCESS_KEY,SECUREBOOT_KEY,"
                            "RESUME_ENCRYPTION_KEY,"
                            "CRIU_CPU_CLAMP,RESUME_STAGE_FILE,BINPKGS_HOST_DIR"
                        ),
                        "TARGET_PROFILE": (
                            "automatic-journey:amd64/x86-64-v3/gnome"
                        ),
                        "WORKAROUND": "false",
                    }
                )
                res = subprocess.run(
                    [str(RUN_ATTEMPT_SH)],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                argv = args_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(argv[0], f"bin/{mode}.sh")
                if expect_resume_id:
                    self.assertIn("--resume-id=55555", argv)
                else:
                    self.assertFalse(
                        any(a.startswith("--resume-id") for a in argv),
                        msg=argv,
                    )
                if expect_no_save:
                    self.assertIn("--no-resume-save", argv)
                else:
                    self.assertNotIn("--no-resume-save", argv)
                if expect_resume:
                    self.assertIn("--resume", argv)
                else:
                    self.assertNotIn("--resume", argv)

    def test_run_attempt_skips_unset_preserve_env_vars(self) -> None:
        env_log = self.tmp / "unset-binpkgs-env.log"
        gh_out = self.tmp / "unset-binpkgs-ghout.log"
        gh_out.write_text("", encoding="utf-8")
        resume_file = self.tmp / "unset-binpkgs-resume-stage"
        resume_file.unlink(missing_ok=True)
        bin_dir = self.tmp / "bin-unset-binpkgs"
        bin_dir.mkdir(exist_ok=True)
        sudo_shim = bin_dir / "sudo"
        sudo_shim.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == "mkdir" ]]; then exit 0; fi\n'
            'if [[ -v BINPKGS_HOST_DIR ]]; then\n'
            '    binpkgs_state="set:${BINPKGS_HOST_DIR}"\n'
            "else\n"
            '    binpkgs_state="unset"\n'
            "fi\n"
            f'printf "BINPKGS_HOST_DIR=%s\\nSIGNING_KEY=%s\\n" \\\n'
            f'    "${{binpkgs_state}}" "${{SIGNING_KEY}}" > "{env_log}"\n',
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)
        stub_missing_common_commands(bin_dir)
        env = os.environ.copy()
        env.pop("BINPKGS_HOST_DIR", None)
        env.update(
            {
                "ALLOW_RESUME_SAVE": "true",
                "ATTEMPT_NUM": "1",
                "BUILD_TIMEOUT": "330m",
                "BUILD_USEPKG_EXCLUDE": "",
                "CLEAN_BINPKGS": "false",
                "CRIU_CPU_CLAMP": "auto",
                "FIX_BINHOST": "true",
                "GITHUB_HOSTED": "true",
                "GITHUB_OUTPUT": str(gh_out),
                "GITHUB_RUN_ID": "55555",
                "INPUT_PACKAGES": "",
                "INPUT_PRE_PACKAGES": "",
                "JOB_START_TIME": "1700000000",
                "MODE": "build",
                "NO_JOBS": "false",
                "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                "RESUME_ENCRYPTION_KEY": "k",
                "RESUME_STAGE_FILE": str(resume_file),
                "S3_SECRET_ACCESS_KEY": "k",
                "SECUREBOOT_KEY": "k",
                "SEED_ARCH": "",
                "SEED_NAME": "",
                "SEED_STAGE": "",
                "SIGNING_KEY": "line1\r\nline2\r",
                "SKIP_SYSTEM": "false",
                "SUDO_PRESERVE_ENV": (
                    "SIGNING_KEY,S3_SECRET_ACCESS_KEY,SECUREBOOT_KEY,"
                    "RESUME_ENCRYPTION_KEY,"
                    "CRIU_CPU_CLAMP,RESUME_STAGE_FILE,BINPKGS_HOST_DIR"
                ),
                "TARGET_PROFILE": "automatic-journey:amd64/x86-64-v3/gnome",
                "WORKAROUND": "false",
            }
        )
        res = subprocess.run(
            [str(RUN_ATTEMPT_SH)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        raw = env_log.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertEqual(
            raw.decode("utf-8"),
            "BINPKGS_HOST_DIR=unset\nSIGNING_KEY=line1\nline2\n",
        )

    def test_handle_build_timeout_no_resume_save_and_self_hosted(self) -> None:
        for label, resume_id, no_resume_save, expect_clear in (
            ("hosted_final_attempt", "98765", "1", True),
            ("self_hosted_no_resume_id", "", "0", False),
        ):
            with self.subTest(case=label):
                events_log = self.tmp / f"timeout-events-{label}.log"
                resume_file = self.tmp / f"resume-stage-{label}"
                stage_dir = self.tmp / f"stage-{label}"
                stage_dir.mkdir()
                script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

export RESUME_STAGE_FILE="{resume_file}"
EVENTS_LOG="{events_log}"
_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}

unmount_binary_packages_chroot() {{ _record "unmount_binpkgs_chroot"; }}
unmount_repos() {{ _record "unmount_repos"; }}
publish_resume_stage() {{ _record "publish_resume_stage" "$@"; }}
clear_resume_stage() {{
    shift 2
    _record "clear_resume_stage" "$@"
}}
upload_mounted_binary_packages() {{ _record "upload_binpkgs"; }}
unmount_binary_packages() {{ _record "unmount_binpkgs"; }}
s3_rclone_copy_files() {{ _record "failure_log_upload"; }}

handle_build_timeout "{stage_dir}" "gentoo:default/linux/amd64/23.0" \
    "330m" "{resume_id}" "{no_resume_save}"
"""
                res = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(res.returncode, 124, msg=res.stderr)
                self.assertFalse(resume_file.exists())
                events = events_log.read_text(encoding="utf-8").splitlines()
                self.assertFalse(
                    any(e.startswith("publish_resume_stage") for e in events),
                    msg=events,
                )
                self.assertNotIn("failure_log_upload", events)
                self.assertIn("upload_binpkgs", events)
                self.assertIn("unmount_binpkgs", events)
                if expect_clear:
                    self.assertIn("clear_resume_stage stage3", events)
                    self.assertIn(
                        "Final attempt timed out; skipping resume snapshot",
                        res.stderr,
                    )
                else:
                    self.assertFalse(
                        any(
                            e.startswith("clear_resume_stage") for e in events
                        ),
                        msg=events,
                    )

    def _run_stage_script(
        self,
        script_name: str,
        *,
        chroot_exit: int,
        extra_args: list[str],
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        repo_dir = self.tmp / f"repo-{script_name}-{chroot_exit}"
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        (repo_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", repo_dir / "lib")
        (repo_dir / "config").mkdir(parents=True)
        (repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / script_name, repo_dir / "bin" / script_name
        )
        shutil.copy2(
            REPO_ROOT / "config" / "env", repo_dir / "config" / "env"
        )
        events_log = self.tmp / f"events-{script_name}-{chroot_exit}.log"
        events_log.unlink(missing_ok=True)
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = f"""
EVENTS_LOG="{events_log}"
_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}
init_stage_build() {{
    STAGE_DIR="${{BUILD_DIR}}/stage"
    mkdir --parents "${{STAGE_DIR}}"
    cpus=2
    make_jobs=2
    emerge_jobs=2
    _record "init_stage_build" "$5" "$6"
}}
get_remaining_timeout() {{ printf '300s\\n'; }}
chroot_run() {{
    _record "chroot_run"
    return {chroot_exit}
}}
unmount_binary_packages_chroot() {{ _record "unmount_binpkgs_chroot"; }}
unmount_repos() {{ _record "unmount_repos"; }}
publish_resume_stage() {{ _record "publish_resume_stage" "$4"; }}
clear_resume_stage() {{
    shift 2
    _record "clear_resume_stage" "$@"
}}
upload_mounted_binary_packages() {{ _record "upload_binpkgs"; }}
unmount_binary_packages() {{ _record "unmount_binpkgs"; }}
finish_stage_build() {{
    _record "finish_stage_build" "$3" "$4"
}}
"""
        (repo_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )
        cmd = [
            "bash",
            str(repo_dir / "bin" / script_name),
            "--profile",
            "gentoo:default/linux/amd64/23.0",
            "--packages",
            "app-misc/hello",
            "--timeout",
            "330m",
            "--resume",
            "--resume-id",
            "98765",
            *extra_args,
        ]
        res = subprocess.run(
            cmd, capture_output=True, check=False, text=True
        )
        events = (
            events_log.read_text(encoding="utf-8").splitlines()
            if events_log.exists()
            else []
        )
        return res, events

    def test_build_and_update_no_resume_save_timeout_and_success(self) -> None:
        for script_name in ("build.sh", "update.sh"):
            with self.subTest(script=script_name, outcome="timeout"):
                res, events = self._run_stage_script(
                    script_name,
                    chroot_exit=124,
                    extra_args=["--no-resume-save"],
                )
                self.assertEqual(res.returncode, 124, msg=res.stderr)
                self.assertIn("init_stage_build 1 98765", events)
                self.assertIn("clear_resume_stage stage3", events)
                self.assertIn("upload_binpkgs", events)
                self.assertIn("unmount_binpkgs", events)
                self.assertFalse(
                    any(e.startswith("publish_resume_stage") for e in events),
                    msg=events,
                )

            with self.subTest(script=script_name, outcome="success"):
                res, events = self._run_stage_script(
                    script_name,
                    chroot_exit=0,
                    extra_args=["--no-resume-save"],
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertIn("init_stage_build 1 98765", events)
                self.assertTrue(
                    any(
                        e.startswith("finish_stage_build 98765")
                        for e in events
                    ),
                    msg=events,
                )

    def _run_bootstrap_exhaustion(
        self,
        *,
        seed_exit: int = 0,
        stage1_exit: int = 0,
        stage3_exit: int = 0,
        clear_exit: int = 0,
        timeout: str = "330m",
        start_time: int | None = None,
        use_seed_stage: bool = False,
        extra_args: list[str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        if start_time is None:
            start_time = int(time.time()) - 60
        repo_dir = self.tmp / (
            f"bootstrap-{seed_exit}-{stage1_exit}-{stage3_exit}-"
            f"{clear_exit}-{int(use_seed_stage)}-{timeout}"
        )
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        (repo_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", repo_dir / "lib")
        (repo_dir / "config").mkdir(parents=True)
        (repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            repo_dir / "bin" / "bootstrap.sh",
        )
        shutil.copy2(
            REPO_ROOT / "config" / "env", repo_dir / "config" / "env"
        )
        events_log = repo_dir / "events.log"
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = f"""
EVENTS_LOG="{events_log}"
SEED_CALL=0
_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}
check_root() {{ :; }}
check_required_commands() {{ :; }}
chroot_install_file() {{ :; }}
chroot_create_directory() {{ mkdir --parents "$2"; }}
prepare_chroot_environment() {{
    mkdir --parents "${{BUILD_DIR}}/seed/tmp/stage/var/cache/edb"
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{ :; }}
install_secureboot_keys() {{ :; }}
install_portage_gpg_key() {{ :; }}
mount_repos() {{ :; }}
unmount_repos() {{ _record "unmount_repos"; }}
unmount_signing_keys() {{ _record "unmount_signing_keys"; }}
start_binary_packages_mount() {{ :; }}
finish_binary_packages_mount() {{ :; }}
unmount_binary_packages_chroot() {{ _record "unmount_binpkgs_chroot"; }}
upload_mounted_binary_packages() {{ _record "upload_binpkgs"; }}
unmount_binary_packages() {{ _record "unmount_binpkgs"; }}
chroot_run() {{
    local target_dir="$1"
    local cmd="$2"
    if [[ "${{target_dir}}" == "${{STAGE_DIR}}" ]]; then
        _record "chroot_run" "stage3"
        return {stage3_exit}
    fi
    if [[ "${{cmd}}" == *"--getbinpkg"* ]]; then
        _record "chroot_run" "seed-update"
        return {seed_exit}
    fi
    if [[ "${{cmd}}" == *"baselayout"* ]]; then
        return 0
    fi
    mkdir --parents "${{SEED_STAGE_BIND_DIR}}/var/cache/edb"
    _record "chroot_run" "stage1"
    return {stage1_exit}
}}
publish_resume_stage() {{ _record "publish_resume_stage" "$4"; }}
clear_resume_stage() {{
    shift 2
    _record "clear_resume_stage" "$@"
    return {clear_exit}
}}
finish_stage_build() {{
    shift 3
    _record "finish_stage_build" "$@"
}}
"""
        (repo_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )
        seed_args = (
            ["--seed-stage", "gentoo:default/linux/amd64/23.0"]
            if use_seed_stage
            else ["--arch", "amd64"]
        )
        cmd = [
            "bash",
            str(repo_dir / "bin" / "bootstrap.sh"),
            "--profile",
            "gentoo:default/linux/amd64/23.0",
            *seed_args,
            "--timeout",
            timeout,
            "--start-time",
            str(start_time),
            "--resume-id",
            "12345",
            *(extra_args or []),
        ]
        res = subprocess.run(cmd, capture_output=True, check=False, text=True)
        events = (
            events_log.read_text(encoding="utf-8").splitlines()
            if events_log.exists()
            else []
        )
        return res, events

    def test_bootstrap_no_resume_save_skips_low_budget_and_exits_124(
        self,
    ) -> None:
        now = int(time.time())
        with self.subTest(case="skips_low_budget_stops"):
            res, events = self._run_bootstrap_exhaustion(
                timeout="10m",
                start_time=now - 1,
                extra_args=["--no-resume-save"],
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertFalse(
                any(e.startswith("publish_resume_stage") for e in events),
                msg=events,
            )
            self.assertIn("chroot_run seed-update", events)
            self.assertIn("chroot_run stage1", events)
            self.assertIn("chroot_run stage3", events)
            self.assertIn(
                "finish_stage_build stage3 stage3-init stage1 seed-ready"
                " seed-update",
                events,
            )

        with self.subTest(case="seed_update_timeout"):
            res, events = self._run_bootstrap_exhaustion(
                seed_exit=124,
                extra_args=["--no-resume-save"],
            )
            self.assertEqual(res.returncode, 124, msg=res.stderr)
            self.assertFalse(
                any(e.startswith("publish_resume_stage") for e in events),
                msg=events,
            )
            self.assertIn("clear_resume_stage seed-update", events)

        with self.subTest(case="stage1_timeout"):
            res, events = self._run_bootstrap_exhaustion(
                stage1_exit=124,
                extra_args=["--no-resume-save"],
            )
            self.assertEqual(res.returncode, 124, msg=res.stderr)
            self.assertFalse(
                any(e.startswith("publish_resume_stage") for e in events),
                msg=events,
            )
            self.assertIn(
                "clear_resume_stage stage1 seed-ready seed-update", events
            )

        with self.subTest(case="stage3_timeout"):
            res, events = self._run_bootstrap_exhaustion(
                stage3_exit=124,
                extra_args=["--no-resume-save"],
            )
            self.assertEqual(res.returncode, 124, msg=res.stderr)
            self.assertFalse(
                any(e.startswith("publish_resume_stage") for e in events),
                msg=events,
            )
            self.assertIn(
                "clear_resume_stage stage3-init stage1 seed-ready seed-update",
                events,
            )
            self.assertIn("clear_resume_stage stage3", events)
            self.assertIn("upload_binpkgs", events)
            self.assertIn("unmount_binpkgs", events)

    def test_handle_build_timeout_no_resume_save_clear_error_continues(
        self,
    ) -> None:
        events_log = self.tmp / "timeout-clear-fail.log"
        stage_dir = self.tmp / "stage-clear-fail"
        stage_dir.mkdir()
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

EVENTS_LOG="{events_log}"
_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}

unmount_binary_packages_chroot() {{ _record "unmount_binpkgs_chroot"; }}
unmount_repos() {{ _record "unmount_repos"; }}
publish_resume_stage() {{ _record "publish_resume_stage" "$@"; }}
clear_resume_stage() {{
    _record "clear_resume_stage" "$3"
    return 1
}}
upload_mounted_binary_packages() {{ _record "upload_binpkgs"; }}
unmount_binary_packages() {{ _record "unmount_binpkgs"; }}

handle_build_timeout "{stage_dir}" "gentoo:default/linux/amd64/23.0" \
    "330m" "98765" "1"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(res.returncode, 124, msg=res.stderr)
        self.assertIn("Failed to clear stage3 resume snapshot", res.stderr)
        events = events_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            events,
            [
                "unmount_binpkgs_chroot",
                "unmount_repos",
                "clear_resume_stage stage3",
                "upload_binpkgs",
                "unmount_binpkgs",
            ],
        )

    def test_bootstrap_handoff_clear_error_warns_and_exits_zero(
        self,
    ) -> None:
        now = int(time.time())
        cases = (
            (
                "seed-ready",
                {
                    "clear_exit": 1,
                    "timeout": "10m",
                    "start_time": now - 1,
                },
                "publish_resume_stage seed-ready",
                "clear_resume_stage seed-update",
                "continuing seed-ready handoff",
            ),
            (
                "stage1",
                {
                    "stage1_exit": 124,
                    "clear_exit": 1,
                },
                "publish_resume_stage stage1",
                "clear_resume_stage seed-ready seed-update",
                "continuing stage1 handoff",
            ),
            (
                "stage3-init",
                {
                    "clear_exit": 1,
                    "timeout": "10m",
                    "start_time": now - 1,
                    "use_seed_stage": True,
                },
                "publish_resume_stage stage3-init",
                "clear_resume_stage stage1 seed-ready seed-update",
                "continuing stage3-init handoff",
            ),
        )
        for label, kwargs, expected_pub, expected_clear, expected_warn in cases:
            with self.subTest(handoff=label):
                res, events = self._run_bootstrap_exhaustion(**kwargs)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertIn(expected_pub, events)
                self.assertIn(expected_clear, events)
                self.assertIn(expected_warn, res.stderr)


class TestWorkaroundHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fluffy-workaround-test-"))
        self.seed_dir = self.tmp / "seed"
        self.seed_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_direct_execution_fails_without_log_error(self) -> None:
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "lib" / "workaround.sh")],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("ERROR:", res.stderr)
        self.assertIn("must be sourced", res.stderr)
        self.assertNotIn("command not found", res.stderr)

    def test_missing_required_globals_fail_with_and_without_log_error(
        self,
    ) -> None:
        base_vars = {
            "SEED_DIR": str(self.seed_dir),
            "PROFILE": "automatic-journey:amd64/x86-64-v3/gnome",
            "make_jobs": "4",
            "emerge_jobs": "4",
            "cpus": "4",
        }
        for missing in base_vars:
            for source_common in (False, True):
                with self.subTest(missing=missing, common=source_common):
                    assignments = "\n".join(
                        f'{k}="{v}"'
                        for k, v in base_vars.items()
                        if k != missing
                    )
                    header = (
                        f'source "{REPO_ROOT}/lib/common.sh"\n'
                        if source_common
                        else ""
                    )
                    script = (
                        "set -euo pipefail\n"
                        f"{header}"
                        f"{assignments}\n"
                        f'source "{REPO_ROOT}/lib/workaround.sh"\n'
                    )
                    res = subprocess.run(
                        ["bash", "-c", script],
                        capture_output=True,
                        check=False,
                        text=True,
                    )
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("ERROR:", res.stderr)
                    self.assertNotIn("command not found", res.stderr)

    def test_uses_chroot_create_file_and_handles_extra_packages(self) -> None:
        cases = [
            ("default_aria2", None, "net-misc/aria2", True),
            ("empty_skips_extra", "", "net-misc/aria2", False),
            (
                "custom_override",
                "app-misc/foo net-misc/bar",
                "app-misc/foo net-misc/bar",
                True,
            ),
        ]
        for label, extra_val, needle, expect_present in cases:
            with self.subTest(case=label):
                seed = self.tmp / f"seed-{label}"
                seed.mkdir()
                cmds_log = self.tmp / f"cmds-{label}.log"
                extra_line = (
                    f'WORKAROUND_EXTRA_PACKAGES="{extra_val}"\n'
                    if extra_val is not None
                    else "unset WORKAROUND_EXTRA_PACKAGES\n"
                )
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
SEED_DIR="{seed}"
PROFILE="automatic-journey:arm64/armv8.2-a/gnome"
make_jobs=4
emerge_jobs=4
cpus=4
{extra_line}
chroot_run() {{
    printf '%s\\n' "$2" >> "{cmds_log}"
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{ :; }}
install_secureboot_keys() {{ :; }}
source "{REPO_ROOT}/lib/workaround.sh"
"""
                res = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                pkg_use = seed / "etc" / "portage" / "package.use"
                self.assertEqual(
                    (pkg_use / "clang-common").read_text(encoding="utf-8"),
                    "llvm-core/clang-common default-lld\n",
                )
                self.assertEqual(
                    (pkg_use / "clang-runtime").read_text(encoding="utf-8"),
                    "llvm-runtimes/clang-runtime default-lld polly\n",
                )
                logged = cmds_log.read_text(encoding="utf-8")
                if expect_present:
                    self.assertIn(needle, logged)
                else:
                    self.assertNotIn(needle, logged)

    def test_rejects_invalid_workaround_extra_packages(self) -> None:
        cmds_log = self.tmp / "invalid-extra-cmds.log"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
SEED_DIR="{self.seed_dir}"
PROFILE="automatic-journey:arm64/armv8.2-a/gnome"
make_jobs=4
emerge_jobs=4
cpus=4
WORKAROUND_EXTRA_PACKAGES="net-misc/aria2; echo pwned"
chroot_run() {{
    printf '%s\\n' "$2" >> "{cmds_log}"
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{ :; }}
install_secureboot_keys() {{ :; }}
source "{REPO_ROOT}/lib/workaround.sh"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Invalid WORKAROUND_EXTRA_PACKAGES", res.stderr)
        self.assertFalse(cmds_log.exists())

    def test_llvm_major_and_bin_dir_validation(self) -> None:
        # Extract the amd64/x86 symlink chroot script from workaround.sh via
        # a stubbed chroot_run and execute it with mocked clang output.
        cases = [
            ("non_numeric_version", "bad.version", False, 1, "Invalid LLVM"),
            ("empty_version", "", False, 1, "Invalid LLVM"),
            ("missing_bin_dir", "19.1.7", False, 1, "LLVM bin directory"),
            ("valid_version_and_dir", "19.1.7", True, 0, ""),
        ]
        for label, dump_ver, create_dir, expected_rc, err_msg in cases:
            with self.subTest(case=label):
                fake_root = self.tmp / f"llvm-{label}"
                fake_bin = fake_root / "bin"
                fake_bin.mkdir(parents=True)
                clang_mock = fake_bin / "clang"
                clang_mock.write_text(
                    f"#!/usr/bin/env bash\nprintf '%s\\n' '{dump_ver}'\n",
                    encoding="utf-8",
                )
                clang_mock.chmod(0o755)
                llvm_dir = fake_root / "usr" / "lib" / "llvm" / "19" / "bin"
                if create_dir:
                    llvm_dir.mkdir(parents=True)
                captured = self.tmp / f"captured-{label}.sh"
                seed = self.tmp / f"seed-llvm-{label}"
                seed.mkdir()
                capture_script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
SEED_DIR="{seed}"
PROFILE="automatic-journey:amd64/x86-64-v3/gnome"
make_jobs=4
emerge_jobs=4
cpus=4
WORKAROUND_EXTRA_PACKAGES=""
chroot_run() {{
    if [[ "$2" == *"clang -dumpversion"* ]]; then
        printf '%s\\n' "$2" > "{captured}"
    fi
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{ :; }}
install_secureboot_keys() {{ :; }}
source "{REPO_ROOT}/lib/workaround.sh"
"""
                cap_res = subprocess.run(
                    ["bash", "-c", capture_script],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(cap_res.returncode, 0, msg=cap_res.stderr)
                inner_cmd = captured.read_text(encoding="utf-8").replace(
                    "/usr/lib/llvm/", f"{fake_root}/usr/lib/llvm/"
                )
                env = os.environ.copy()
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                run_res = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", inner_cmd],
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(
                    run_res.returncode, expected_rc, msg=run_res.stderr
                )
                if err_msg:
                    self.assertIn(err_msg, run_res.stderr)
                else:
                    self.assertEqual(
                        os.readlink(
                            llvm_dir / "i686-pc-linux-gnu-clang-19"
                        ),
                        "clang-19",
                    )
                    self.assertEqual(
                        os.readlink(
                            llvm_dir / "i686-pc-linux-gnu-clang++-19"
                        ),
                        "clang++-19",
                    )


class TestResumableActionHardening(unittest.TestCase):
    """Verify exit hooks, command checks, and CR stripping in action scripts."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="resumable-hardening-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _build_restricted_path(
        dest_dir: Path,
        *,
        omit: set[str],
    ) -> str:
        """Populate dest_dir with symlinks/stubs for commands except omit."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Provide real binaries for core commands needed to source lib/common.sh
        for cmd in (
            "awk",
            "basename",
            "bash",
            "cat",
            "chmod",
            "chown",
            "cp",
            "dirname",
            "env",
            "find",
            "git",
            "gpg",
            "gpgconf",
            "id",
            "ln",
            "mkdir",
            "mkfifo",
            "mktemp",
            "mv",
            "openssl",
            "python3",
            "readlink",
            "realpath",
            "rm",
            "rmdir",
            "sed",
            "shred",
            "sleep",
            "stat",
            "tar",
            "tee",
            "tr",
        ):
            if cmd in omit:
                continue
            resolved = shutil.which(cmd)
            if resolved:
                target = dest_dir / cmd
                if not target.exists():
                    target.symlink_to(resolved)
        stub_missing_common_commands(
            dest_dir,
            extra=(
                "chmod",
                "chown",
                "id",
                "mkdir",
                "mkfifo",
                "mount",
                "sed",
                "sudo",
                "tee",
                "tr",
                "umount",
            ),
        )
        for cmd in omit:
            (dest_dir / cmd).unlink(missing_ok=True)
        return str(dest_dir)

    def test_restore_resume_runs_managed_cleanup_all_on_failure(self) -> None:
        root_dir = self.tmp / "restore-fail"
        bin_dir = root_dir / "bin"
        bin_dir.mkdir(parents=True)
        resume_dir = root_dir / "resume"
        resume_extract_dir = root_dir / "resume-extract"
        secret_file = root_dir / "secret.key"
        secret_file.write_text("secret-data\n", encoding="utf-8")
        events_log = root_dir / "events.log"

        sudo_shim = bin_dir / "sudo"
        sudo_shim.write_text(
            "#!/usr/bin/env bash\n"
            'exec "$@"\n',
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)
        stub_missing_common_commands(bin_dir)

        host_tmp = f"{os.sep}tmp"
        raw_script = RESTORE_RESUME_SH.read_text(encoding="utf-8")
        rewritten = (
            raw_script.replace(
                f"{host_tmp}/resume-extract", str(resume_extract_dir)
            )
            .replace(f"{host_tmp}/resume", str(resume_dir))
            .replace(
                "register_exit_hook cleanup_resume_restore\n",
                "register_exit_hook cleanup_resume_restore\n"
                f'register_secret_temp_file "{secret_file}"\n'
                "cleanup_ephemeral_gnupghome() {\n"
                f'    printf "ephemeral_gpg_cleaned\\n" >> "{events_log}"\n'
                "}\n"
                "s3_rclone_copy_files() { return 1; }\n",
            )
        )
        script_path = root_dir / "restore-resume.sh"
        script_path.write_text(rewritten, encoding="utf-8")

        env = os.environ.copy()
        env.update(
            {
                "GITHUB_ENV": str(root_dir / "gh.env"),
                "GITHUB_RUN_ID": "4242",
                "GITHUB_WORKSPACE": str(root_dir / "ws"),
                "MODE": "bootstrap",
                "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                "RESUME_ENCRYPTION_KEY": "k",
                "RESUME_STAGE": "stage1",
                "S3_SECRET_ACCESS_KEY": "k",
                "SUDO_PRESERVE_ENV": (
                    "S3_SECRET_ACCESS_KEY,RESUME_ENCRYPTION_KEY"
                ),
                "TARGET_PROFILE": "automatic-journey:amd64/x86-64-v3/gnome",
            }
        )
        res = subprocess.run(
            ["bash", str(script_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(secret_file.exists())
        self.assertFalse(resume_dir.exists())
        self.assertFalse(resume_extract_dir.exists())
        self.assertIn(
            "ephemeral_gpg_cleaned",
            events_log.read_text(encoding="utf-8"),
        )

    def test_restore_resume_enforces_check_required_commands(self) -> None:
        restricted_bin = self.tmp / "restore-missing-chown"
        restricted_path = self._build_restricted_path(
            restricted_bin, omit={"chown"}
        )
        env = os.environ.copy()
        env.update(
            {
                "PATH": restricted_path,
                "SUDO_PRESERVE_ENV": "S3_SECRET_ACCESS_KEY",
            }
        )
        res = subprocess.run(
            ["bash", str(RESTORE_RESUME_SH)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Missing required commands:", res.stderr)
        self.assertIn("chown", res.stderr)

    def test_run_attempt_enforces_check_required_commands(self) -> None:
        restricted_bin = self.tmp / "run-attempt-missing-mkdir"
        restricted_path = self._build_restricted_path(
            restricted_bin, omit={"mkdir"}
        )
        env = os.environ.copy()
        env.update(
            {
                "PATH": restricted_path,
                "SUDO_PRESERVE_ENV": "SIGNING_KEY",
            }
        )
        res = subprocess.run(
            ["bash", str(RUN_ATTEMPT_SH)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Missing required commands:", res.stderr)
        self.assertIn("mkdir", res.stderr)

    def test_strip_env_carriage_returns_strips_multiple_vars(self) -> None:
        script = (
            bash_prelude(strict=True)
            + """
VAR_A=$'hello\\r\\nworld\\r'
VAR_B=$'clean\\rvalue'
unset VAR_UNSET || true
strip_env_carriage_returns " VAR_A , , VAR_UNSET , VAR_B "
printf 'A=[%s]\\nB=[%s]\\n' "${VAR_A}" "${VAR_B}"
if [[ -v VAR_UNSET ]]; then
    echo "UNSET_WAS_SET"
    exit 1
fi
"""
        )
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertNotIn("\r", res.stdout)
        self.assertEqual(res.stdout, "A=[hello\nworld]\nB=[cleanvalue]\n")


if __name__ == "__main__":
    unittest.main()
