#!/usr/bin/env python3
"""Unit tests for resumable workflow structure, exhaustion, and actions."""

from __future__ import annotations

import json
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
        stub_missing_common_commands,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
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
        self.assertIn("runs-on: ubuntu-26.04", setup_block)
        self.assertIn("Generate Profile Matrix", setup_block)

        self.assertIn(
            "if: ${{ inputs.github_hosted && !inputs.use_avrea }}", prune_block
        )
        self.assertIn("runs-on: ubuntu-26.04", prune_block)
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
            PIPELINE_YML,
            PROFILE_YML,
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

    def test_prune_and_cleanup_install_setup_tools_host_deps(self) -> None:
        targets = (
            (PIPELINE_YML, "prune"),
            (PROFILE_YML, "cleanup"),
        )
        for path, job_name in targets:
            with self.subTest(file=path.name, job=job_name):
                block = self._extract_job_block(
                    path.read_text(encoding="utf-8"), job_name
                )
                checkout_marker = "uses: actions/checkout@v7"
                apt_cfg_marker = (
                    "uses: ./.github/actions/configure-apt-retries"
                )
                apt_inst_marker = "uses: eclipse-score/apt-install@"
                setup_tools_marker = "uses: ./.github/actions/setup-tools"
                positions = []
                for marker in (
                    checkout_marker,
                    apt_cfg_marker,
                    apt_inst_marker,
                    setup_tools_marker,
                ):
                    self.assertIn(marker, block)
                    positions.append(block.index(marker))
                self.assertEqual(positions, sorted(positions))

                install_match = re.search(
                    r"- name:\s*Install Host Dependencies\n"
                    r"(?:\s+#.*\n)*"
                    r"\s+uses:\s*eclipse-score/apt-install@[0-9a-f]{40}\n"
                    r"\s+with:\n"
                    r"\s+packages:\s*\|\n"
                    r"((?:\s+[a-z0-9.+-]+\n)+)",
                    block,
                )
                self.assertIsNotNone(install_match)
                pkgs = [
                    line.strip()
                    for line in install_match.group(1).splitlines()
                ]
                self.assertEqual(pkgs, ["aria2", "unzip"])
                self.assertEqual(pkgs, sorted(pkgs))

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
                "clear_resume_stage stage3 stage3-init stage1 seed-ready"
                " seed-update",
                events,
            )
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


class TestResumableProfileSelection(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="profile-select-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _configured_profiles() -> list[str]:
        profiles: list[str] = []
        raw_lines = (REPO_ROOT / "config" / "profiles").read_text(
            encoding="utf-8"
        )
        for raw in raw_lines.splitlines():
            line = raw.split("#", 1)[0].strip()
            if line:
                profiles.append(line.split()[0])
        return profiles

    def _run_generate_matrix(
        self,
        *,
        mode: str,
        input_profile: str = "",
        input_profiles: str = "",
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        pipeline_text = PIPELINE_YML.read_text(encoding="utf-8")
        setup_block = TestResumableWorkflowStructure._extract_job_block(
            pipeline_text, "setup"
        )
        run_script = TestFinalAttemptExhaustion._extract_run_script(
            setup_block, "Generate Profile Matrix"
        )
        gh_out = self.tmp / "github_output"
        gh_out.write_text("", encoding="utf-8")
        env = os.environ.copy()
        env.update(
            {
                "GITHUB_OUTPUT": str(gh_out),
                "INPUT_PROFILE": input_profile,
                "INPUT_PROFILES": input_profiles,
                "MODE": mode,
            }
        )
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", run_script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        return res, gh_out

    def test_build_update_and_pipeline_wire_profiles_input(self) -> None:
        for wf_name in ("build.yml", "update.yml", "_resumable-pipeline.yml"):
            with self.subTest(workflow=wf_name):
                text = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
                inputs_block = text.split("\njobs:\n", 1)[0]
                self.assertRegex(
                    inputs_block,
                    r"(?m)^      profiles:\n"
                    r"        description: >-\n"
                    r"(?:          .+\n)+"
                    r"        required: false\n"
                    r"        type: string\n"
                    r'        default: ""$',
                )
                if wf_name != "_resumable-pipeline.yml":
                    self.assertIn("profiles: ${{ inputs.profiles }}", text)
                else:
                    self.assertIn(
                        "INPUT_PROFILES: ${{ inputs.profiles }}", text
                    )
                    self.assertIn("resolve_profiles", text)

    def test_matrix_defaults_to_all_configured_profiles_when_empty(
        self,
    ) -> None:
        expected = self._configured_profiles()
        self.assertGreaterEqual(len(expected), 4)
        for mode in ("build", "update"):
            for raw_input in ("", "   \t\r\n  "):
                with self.subTest(mode=mode, raw_input=raw_input):
                    res, gh_out = self._run_generate_matrix(
                        mode=mode, input_profiles=raw_input
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    line = gh_out.read_text(encoding="utf-8").strip()
                    self.assertTrue(line.startswith("profiles="), msg=line)
                    self.assertEqual(
                        json.loads(line.removeprefix("profiles=")),
                        expected,
                    )

    def test_matrix_selects_subset_preserves_order_and_deduplicates(
        self,
    ) -> None:
        ps4 = "automatic-journey:amd64/ps4/gnome"
        v3 = "automatic-journey:amd64/x86-64-v3/gnome"
        arm = "automatic-journey:arm64/armv8.2-a/gnome"
        cases = [
            ("build", ps4, [ps4]),
            ("update", f"{ps4}\r", [ps4]),
            ("build", f"  {ps4}   {arm}  ", [ps4, arm]),
            ("build", f"{ps4}\r{arm}", [ps4, arm]),
            ("update", f"{v3}\t{ps4}\r\n{v3}\n{ps4}", [v3, ps4]),
        ]
        for mode, raw_input, expected in cases:
            with self.subTest(mode=mode, raw_input=raw_input):
                res, gh_out = self._run_generate_matrix(
                    mode=mode, input_profiles=raw_input
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                line = gh_out.read_text(encoding="utf-8").strip()
                self.assertEqual(
                    json.loads(line.removeprefix("profiles=")),
                    expected,
                )

    def test_matrix_rejects_unknown_and_injection_profiles(self) -> None:
        canary = self.tmp / "matrix-canary"
        ps4 = "automatic-journey:amd64/ps4/gnome"
        bad_inputs = [
            "automatic-journey:amd64/ps4/gnmoe",
            "automatic-journey:amd64/\rps4/gnome",
            f"{ps4} unknown:amd64/nope/gnome",
            f"{ps4}$(touch {canary})",
            f"{ps4} `touch {canary}`",
            f'{ps4}"; touch {canary}; #',
            f"{ps4}\n$(touch {canary})",
            "\v",
            "\f",
            "  \v  ",
            f"{ps4}\v",
            "#",
            "*",
            ".*",
            "--help",
        ]
        for mode in ("build", "update"):
            for bad in bad_inputs:
                with self.subTest(mode=mode, profiles=bad):
                    res, gh_out = self._run_generate_matrix(
                        mode=mode, input_profiles=bad
                    )
                    self.assertFalse(canary.exists())
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("Unknown profile:", res.stderr)
                    self.assertEqual(gh_out.read_text(encoding="utf-8"), "")

    def test_bootstrap_mode_ignores_profiles_and_uses_profile_input(
        self,
    ) -> None:
        target = "custom-repo:amd64/custom/stage"
        res, gh_out = self._run_generate_matrix(
            mode="bootstrap",
            input_profile=f"{target}\r",
            input_profiles="ignored-invalid-profile",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        line = gh_out.read_text(encoding="utf-8").strip()
        self.assertEqual(
            json.loads(line.removeprefix("profiles=")),
            [target],
        )


class TestAvreaRunnerSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="avrea-switch-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dispatch_workflows_expose_and_forward_use_avrea(self) -> None:
        for wf_name in ("bootstrap.yml", "build.yml", "update.yml"):
            with self.subTest(workflow=wf_name):
                text = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
                inputs_block = text.split("\njobs:\n", 1)[0]
                self.assertRegex(
                    inputs_block,
                    r"(?m)^      use_avrea:\n"
                    r"        description: >-\n"
                    r"(?:          .+\n)+"
                    r"        required: false\n"
                    r"        type: boolean\n"
                    r"        default: false$",
                )
                self.assertIn("use_avrea: ${{ inputs.use_avrea }}", text)
                self.assertNotIn("# For Avrea:", text)
                self.assertNotIn("Disabled for Avrea", text)

    def test_pipeline_and_profile_route_avrea_runners(self) -> None:
        pipeline_text = PIPELINE_YML.read_text(encoding="utf-8")
        pipeline_inputs = pipeline_text.split("\njobs:\n", 1)[0]
        self.assertRegex(
            pipeline_inputs,
            r"(?m)^      arm_runner:\n"
            r"        description: .+\n"
            r"        required: false\n"
            r"        type: string\n"
            r"        default: ubuntu-26\.04-arm$",
        )
        self.assertRegex(
            pipeline_inputs,
            r"(?m)^      use_avrea:\n"
            r"        description: >-\n"
            r"(?:          .+\n)+"
            r"        required: false\n"
            r"        type: boolean\n"
            r"        default: false$",
        )
        profile_block = TestResumableWorkflowStructure._extract_job_block(
            pipeline_text, "profile"
        )
        self.assertIn(
            "${{ inputs.use_avrea && 'avrea-ubuntu-26.04-32-vcpu' || "
            "inputs.runner }}",
            profile_block,
        )
        self.assertIn(
            "${{ inputs.use_avrea && 'avrea-ubuntu-26.04-arm-16-vcpu' ||\n"
            "        inputs.arm_runner }}",
            profile_block,
        )
        self.assertIn(
            "github_hosted: ${{ inputs.github_hosted && !inputs.use_avrea }}",
            profile_block,
        )

        profile_text = PROFILE_YML.read_text(encoding="utf-8")
        self.assertIn("      arm_runner:\n", profile_text)
        for attempt in range(1, 9):
            block = TestResumableWorkflowStructure._extract_job_block(
                profile_text, f"attempt-{attempt}"
            )
            self.assertIn(
                "${{ contains(inputs.profile, 'arm64') && "
                "inputs.arm_runner ||\n      inputs.runner }}",
                block,
            )
            if attempt == 1:
                self.assertIn(
                    "timeout-minutes: "
                    "${{ inputs.github_hosted && 360 || 1440 }}",
                    block,
                )
            else:
                self.assertIn("timeout-minutes: 360", block)
        cleanup_block = TestResumableWorkflowStructure._extract_job_block(
            profile_text, "cleanup"
        )
        self.assertIn("runs-on: ubuntu-26.04", cleanup_block)

    def test_run_attempt_clears_default_timeout_when_use_avrea(self) -> None:
        action_text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        self.assertIn(
            "USE_AVREA: ${{ fromJson(inputs.config).use_avrea }}",
            action_text,
        )

        cases: list[tuple[str | None, str | None, str]] = [
            ("true", "330m", "--timeout="),
            ("true", "330m\r", "--timeout="),
            ("true\r", "330m", "--timeout="),
            ("true", "", "--timeout="),
            ("true", None, "--timeout="),
            ("true", "120m", "--timeout=120m"),
            ("true", "120m\r", "--timeout=120m"),
            ("false", "330m", "--timeout=330m"),
            ("false", None, "--timeout="),
            (None, "330m", "--timeout=330m"),
        ]
        for idx, (use_avrea, build_timeout, expected_arg) in enumerate(cases):
            with self.subTest(
                use_avrea=use_avrea, build_timeout=build_timeout
            ):
                args_log = self.tmp / f"args-{idx}.log"
                gh_out = self.tmp / f"ghout-{idx}.log"
                gh_out.write_text("", encoding="utf-8")
                resume_file = self.tmp / f"resume-{idx}"
                bin_dir = self.tmp / f"bin-{idx}"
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
                env.pop("BUILD_TIMEOUT", None)
                env.pop("USE_AVREA", None)
                env.update(
                    {
                        "ALLOW_RESUME_SAVE": "false",
                        "ATTEMPT_NUM": "1",
                        "BINPKGS_HOST_DIR": "",
                        "BUILD_USEPKG_EXCLUDE": "",
                        "CLEAN_BINPKGS": "false",
                        "CRIU_CPU_CLAMP": "auto",
                        "FIX_BINHOST": "true",
                        "GITHUB_HOSTED": "false",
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
                if build_timeout is not None:
                    env["BUILD_TIMEOUT"] = build_timeout
                if use_avrea is not None:
                    env["USE_AVREA"] = use_avrea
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
                self.assertIn(expected_arg, argv)
                self.assertFalse(
                    any(a.startswith("--resume-id") for a in argv)
                )
                self.assertNotIn("--no-resume-save", argv)


if __name__ == "__main__":
    unittest.main()
