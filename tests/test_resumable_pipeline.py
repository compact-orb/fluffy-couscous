#!/usr/bin/env python3
"""Unit tests for per-profile resumable workflows and publish_resume_stage."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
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

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_publish_resume_stage(
        self,
        *,
        stage_type: str = "stage3",
        resume_stage_file: str | None = None,
        fail_on_call: int = 0,
        use_or_list: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

CALL_LOG="{self.call_log}"
TAR_LOG="{self.tar_log}"
FILES_FROM_LOG="{self.files_from_log}"
FAIL_ON_CALL="{fail_on_call}"
RCLONE_CALLS=0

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
    printf 'fake-image' > "${{out}}"
}}
sign_file() {{
    printf 'fake-sig' > "$2"
}}
s3_rclone() {{
    RCLONE_CALLS=$(( RCLONE_CALLS + 1 ))
    local IFS=' '
    printf '%s\\n' "$*" >> "${{CALL_LOG}}"
    local prev=""
    local arg
    for arg in "$@"; do
        if [[ "${{prev}}" == "--files-from-raw" ]]; then
            cat "${{arg}}" >> "${{FILES_FROM_LOG}}"
        fi
        prev="${{arg}}"
    done
    if (( FAIL_ON_CALL > 0 && RCLONE_CALLS == FAIL_ON_CALL )); then
        return 1
    fi
    return 0
}}
"""
        if resume_stage_file is not None:
            script += f'export RESUME_STAGE_FILE="{resume_stage_file}"\n'
        else:
            script += "unset RESUME_STAGE_FILE || true\n"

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
        self.assertEqual(len(calls), 1)
        self.assertIn("--files-from-raw", calls[0])
        self.assertIn("--no-traverse", calls[0])
        uploaded = self.files_from_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            uploaded,
            [
                "stage3-init-default-linux-amd64-23.0-resume-98765.img.tar.zst",
                "stage3-init-default-linux-amd64-23.0-resume-98765"
                ".img.tar.zst.sig",
            ],
        )
        tar_args = self.tar_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("--create", tar_args)
        self.assertIn("--directory=/", tar_args)
        self.assertIn("--sparse", tar_args)
        self.assertIn(
            "--use-compress-program=zstd --fast=1 --threads=0", tar_args
        )
        self.assertEqual(tar_args[-1], "btrfs.img")

    def test_does_not_write_file_when_batched_upload_fails(self) -> None:
        result = self._run_publish_resume_stage(
            stage_type="stage3",
            resume_stage_file=str(self.resume_stage_file),
            fail_on_call=1,
            use_or_list=True,
        )
        self.assertEqual(result.returncode, 42)
        self.assertFalse(self.resume_stage_file.exists())
        calls = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)

    def test_succeeds_when_resume_stage_file_is_unset(self) -> None:
        result = self._run_publish_resume_stage(
            stage_type="stage3",
            resume_stage_file=None,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertFalse(self.resume_stage_file.exists())


class TestResumableWorkflowStructure(unittest.TestCase):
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

    def test_profile_workflow_chains_attempts_and_conditional_cleanup(
        self,
    ) -> None:
        text = PROFILE_YML.read_text(encoding="utf-8")
        self.assertNotIn("  check:", text)
        for attempt in range(1, 9):
            self.assertIn(f"  attempt-{attempt}:", text)
            self.assertIn(f'attempt: "{attempt}"', text)
        for attempt in range(2, 9):
            prev = attempt - 1
            self.assertIn(f"needs: attempt-{prev}", text)
            self.assertIn(
                f"inputs.github_hosted && inputs.max_attempts >= {attempt}",
                text,
            )
            self.assertIn(
                f"needs.attempt-{prev}.outputs.has_resume == 'true'", text
            )
            self.assertIn(
                f"resume_stage: ${{{{ needs.attempt-{prev}.outputs."
                "resume_stage }}",
                text,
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
        self.assertIn(".img.tar.zst", text)
        self.assertNotIn(".img.zst", text)
        self.assertIn('sudo tar --directory="/" --extract', text)
        self.assertIn("--sparse", text)
        self.assertIn('--use-compress-program="zstd"', text)
        self.assertNotIn("zstd --decompress", text)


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
        self.assertIn('package_sparse_image /btrfs.img "${image_file}"', body)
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


if __name__ == "__main__":
    unittest.main()
