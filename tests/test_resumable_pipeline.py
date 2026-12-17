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

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
PIPELINE_YML = WORKFLOWS_DIR / "_resumable-pipeline.yml"
PROFILE_YML = WORKFLOWS_DIR / "_resumable-profile.yml"
LEGACY_ATTEMPT_YML = WORKFLOWS_DIR / "_resumable-attempt.yml"
ATTEMPT_ACTION_YML = ACTIONS_DIR / "run-resumable-attempt" / "action.yml"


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
        self.assertIn('":s3:${S3_BUCKET_NAME}/resumes/" || true', prune_block)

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
            'sudo mount --bind /mnt/btrfs/workspace "${GITHUB_WORKSPACE}"',
            text,
        )

    def test_composite_action_preserves_resume_stage_file_and_outputs(
        self,
    ) -> None:
        text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        self.assertIn("using: composite", text)
        self.assertIn(
            "RESUME_STAGE_FILE: ${{ runner.temp }}/resume-stage", text
        )
        self.assertIn("CRIU_CPU_CLAMP,RESUME_STAGE_FILE", text)
        self.assertIn("sudo --preserve-env=${SUDO_PRESERVE_ENV}", text)
        self.assertIn('echo "has_resume=true" >> "${GITHUB_OUTPUT}"', text)
        self.assertIn('echo "has_resume=false" >> "${GITHUB_OUTPUT}"', text)
        self.assertIn(
            'echo "resume_stage=${resume_stage}" >> "${GITHUB_OUTPUT}"', text
        )
        self.assertIn("value: ${{ steps.run.outputs.has_resume }}", text)
        self.assertIn("value: ${{ steps.run.outputs.resume_stage }}", text)
        self.assertNotIn("has_resume_stage", text)
        # Ensure every run: step in the composite action sets shell: bash.
        run_steps = len(re.findall(r"^\s+run:", text, flags=re.MULTILINE))
        shell_steps = len(
            re.findall(r"^\s+shell:\s*bash$", text, flags=re.MULTILINE)
        )
        self.assertEqual(run_steps, shell_steps)

    def test_composite_action_restores_sparse_tar_resume_image(self) -> None:
        text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        self.assertIn(".img.tar.zst.gpg", text)
        self.assertNotIn(".img.zst", text)
        self.assertIn("RESUME_ENCRYPTION_KEY", text)
        self.assertIn("decrypt_resume_file", text)
        self.assertIn('sudo tar --directory="/" --extract', text)
        self.assertIn("--sparse", text)
        self.assertIn('--use-compress-program="zstd"', text)
        self.assertNotIn("zstd --decompress", text)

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

    def test_composite_action_start_time_and_storage_inputs(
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

        storage_match = re.search(
            r"uses:\s*compact-orb/maximize-runner-storage@v4\n"
            r"      with:\n"
            r"        create-filesystem:\s*'false'\n\n",
            text,
        )
        self.assertIsNotNone(storage_match)
        self.assertNotIn("keep-packages", text)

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
            self.assertIn(required_pkg, install_pkgs)


class TestSparseImagePackaging(unittest.TestCase):
    def test_publish_resume_stage_uses_sparse_tar_not_raw_zstd(self) -> None:
        text = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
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
            'package_sparse_image "${RAW_IMAGE}" "${OUTPUT_FILE}"', text
        )
        self.assertNotRegex(text, re.compile(r"^\s*zstd\b", re.MULTILINE))
        self.assertNotIn("${RAW_IMAGE}.zst", text)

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
        (self.repo_dir / "lib").mkdir(parents=True)
        (self.repo_dir / "config").mkdir(parents=True)
        (self.repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.repo_dir / "bin" / "bootstrap.sh",
        )
        shutil.copy2(
            REPO_ROOT / "lib" / "common.sh",
            self.repo_dir / "lib" / "common.sh",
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
copy_file() {{ :; }}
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
mount_binary_packages() {{ _record "mount_binary_packages"; }}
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
        (self.repo_dir / "lib").mkdir(parents=True)
        (self.repo_dir / "config").mkdir(parents=True)
        (self.repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.repo_dir / "bin" / "bootstrap.sh",
        )
        shutil.copy2(
            REPO_ROOT / "lib" / "common.sh",
            self.repo_dir / "lib" / "common.sh",
        )
        shutil.copy2(
            REPO_ROOT / "lib" / "workaround.sh",
            self.repo_dir / "lib" / "workaround.sh",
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
copy_file() {{ :; }}
create_file() {{ :; }}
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


class TestScopedCriuRequirement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="scoped-criu-req-"))
        self.work_dir = self.tmp / "work"
        (self.work_dir / "bin").mkdir(parents=True)
        (self.work_dir / "lib").mkdir(parents=True)
        shutil.copy2(
            REPO_ROOT / "lib" / "common.sh",
            self.work_dir / "lib" / "common.sh",
        )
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
        script = f"""
set -euo pipefail
required_commands=()
source "{REPO_ROOT / "lib" / "common.sh"}"
source "{REPO_ROOT / "lib" / "build.sh"}"
check_root() {{ :; }}
init_timeout_deadline() {{ :; }}
init_build_parallelism() {{ :; }}
prepare_stage_environment() {{ :; }}
check_required_commands() {{
    printf '%s\\n' "${{required_commands[@]}}"
}}
init_stage_build 0 "{timeout}" "" "gentoo:default/linux/amd64/23.0" \
    "{resume}" ""
"""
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


if __name__ == "__main__":
    unittest.main()
