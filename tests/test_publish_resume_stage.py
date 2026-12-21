#!/usr/bin/env python3
"""Unit tests for publish_resume_stage snapshot publishing."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import REPO_ROOT
except ModuleNotFoundError:
    from helpers import REPO_ROOT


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


if __name__ == "__main__":
    unittest.main()
