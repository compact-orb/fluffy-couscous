#!/usr/bin/env python3
"""Tests verifying workflow secret scoping, permissions, and action pinning."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
ATTEMPT_ACTION_YML = ACTIONS_DIR / "run-resumable-attempt" / "action.yml"

EXPECTED_WORKFLOWS = (
    "_resumable-pipeline.yml",
    "_resumable-profile.yml",
    "bootstrap.yml",
    "build-gce.yml",
    "build-install.yml",
    "build-oci.yml",
    "build-ps4.yml",
    "build.yml",
    "ci.yml",
    "sync.yml",
    "update.yml",
)

PIPELINE_WORKFLOWS = (
    "bootstrap.yml",
    "build.yml",
    "update.yml",
)

IMAGE_WORKFLOWS = (
    "build-gce.yml",
    "build-install.yml",
    "build-oci.yml",
    "build-ps4.yml",
)

DISPATCH_WORKFLOWS = (
    *PIPELINE_WORKFLOWS,
    *IMAGE_WORKFLOWS,
    "sync.yml",
)

REUSABLE_WORKFLOWS = (
    "_resumable-pipeline.yml",
    "_resumable-profile.yml",
)

TRUSTED_TAG_PREFIXES = ("compact-orb/", "actions/")
HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
VERSION_TAG_RE = re.compile(r"^v\d+$")


def _all_yaml_files() -> list[Path]:
    workflows = sorted(WORKFLOWS_DIR.glob("*.yml"))
    actions = sorted(ACTIONS_DIR.glob("*/action.yml"))
    return [*workflows, *actions]


def _collect_block(
    lines: list[str], start: int, parent_indent: int
) -> list[str]:
    block: list[str] = []
    for line in lines[start:]:
        if line.strip() == "":
            block.append("")
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= parent_indent:
            break
        block.append(line)
    return block


def _extract_concurrency(text: str) -> dict[str, str] | None:
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if re.match(r"^concurrency:\s*$", line):
            block = _collect_block(lines, idx + 1, 0)
            result: dict[str, str] = {}
            for entry in block:
                stripped = entry.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if ":" in stripped:
                    key, value = stripped.split(":", 1)
                    result[key.strip()] = value.strip().strip("\"'")
            return result
    return None


def _apply_step_field(step: dict[str, object], text: str) -> None:
    if text.startswith("name:"):
        step["name"] = text
    elif text.startswith("uses:"):
        step["uses"] = text


def _collect_steps_block(
    lines: list[str], start: int, steps_indent: int
) -> list[tuple[int, str]]:
    block: list[tuple[int, str]] = []
    for idx in range(start, len(lines)):
        line = lines[idx]
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if indent <= steps_indent and not stripped.startswith("- "):
            break
        block.append((idx + 1, line))
    return block


def _parse_step_entries(
    block: list[tuple[int, str]],
) -> list[dict[str, object]]:
    steps: list[dict[str, object]] = []
    step_indent: int | None = None
    for lineno, line in block:
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped.startswith("- ") and step_indent in (None, indent):
            step_indent = indent
            cur_step: dict[str, object] = {
                "line": lineno,
                "name": None,
                "uses": None,
            }
            _apply_step_field(cur_step, stripped[2:].strip())
            steps.append(cur_step)
        elif step_indent is not None and indent == step_indent + 2:
            _apply_step_field(steps[-1], stripped)
    return steps


def _iter_file_steps(path: Path) -> list[dict[str, object]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    steps: list[dict[str, object]] = []
    for idx, line in enumerate(lines):
        stripped = line.lstrip(" ")
        if re.match(r"^steps:\s*$", stripped):
            steps_indent = len(line) - len(stripped)
            block = _collect_steps_block(lines, idx + 1, steps_indent)
            steps.extend(_parse_step_entries(block))
    return steps


def _extract_jobs(text: str) -> dict[str, list[str]]:
    lines = text.splitlines()
    jobs_start = None
    for idx, line in enumerate(lines):
        if re.match(r"^jobs:\s*$", line):
            jobs_start = idx + 1
            break
    if jobs_start is None:
        return {}
    jobs_block = _collect_block(lines, jobs_start, 0)
    jobs: dict[str, list[str]] = {}
    for idx, line in enumerate(jobs_block):
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            jobs[match.group(1)] = _collect_block(jobs_block, idx + 1, 2)
    return jobs


def _job_timeout_minutes(
    job_lines: list[str],
) -> tuple[int, int | None] | None:
    for line in job_lines:
        static_match = re.match(r"^    timeout-minutes:\s*(\d+)\s*$", line)
        if static_match:
            return (int(static_match.group(1)), None)
        cond_match = re.match(
            r"^    timeout-minutes:\s*\$\{\{\s*"
            r"inputs\.github_hosted\s*&&\s*(\d+)\s*\|\|\s*(\d+)\s*"
            r"\}\}\s*$",
            line,
        )
        if cond_match:
            return (int(cond_match.group(1)), int(cond_match.group(2)))
    return None


def _declares_boolean_github_hosted_input(text: str) -> bool:
    header_lines = text.split("\njobs:\n", 1)[0].splitlines()
    for idx, line in enumerate(header_lines):
        if not re.match(r"^    inputs:\s*$", line):
            continue
        inputs_block = _collect_block(header_lines, idx + 1, 4)
        for in_idx, in_line in enumerate(inputs_block):
            if not re.match(r"^      github_hosted:\s*$", in_line):
                continue
            gh_block = _collect_block(inputs_block, in_idx + 1, 6)
            if any(
                re.match(r"^        type:\s*boolean(?:\s+#.*|\s*)$", field)
                for field in gh_block
            ):
                return True
    return False


def _job_has_static_github_hosted_runner(job_lines: list[str]) -> bool:
    for line in job_lines:
        match = re.match(r"^    runs-on:\s*([^\s#]+)\s*(?:#.*)?$", line)
        if match:
            runner = match.group(1).strip("\"'")
            return runner.startswith("ubuntu-")
    return False


class TestWorkflowSecurity(unittest.TestCase):
    def test_all_workflows_declare_least_privilege_permissions(
        self,
    ) -> None:
        workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertEqual(
            tuple(wf.name for wf in workflow_files), EXPECTED_WORKFLOWS
        )
        for wf in workflow_files:
            with self.subTest(workflow=wf.name):
                text = wf.read_text(encoding="utf-8")
                self.assertRegex(
                    text,
                    r"(?m)^permissions:\n  contents: read\n",
                    msg=f"{wf.name} must declare permissions: contents: read",
                )
                self.assertNotRegex(
                    text,
                    r":\s*write\b",
                    msg=f"{wf.name} must not grant write permissions",
                )

    def test_no_secrets_in_workflow_or_job_env(self) -> None:
        for wf in sorted(WORKFLOWS_DIR.glob("*.yml")):
            lines = wf.read_text(encoding="utf-8").splitlines()
            for idx, line in enumerate(lines):
                # Top-level (indent 0) or job-level (indent 4) env: blocks.
                match = re.match(r"^(|    )env:\s*$", line)
                if not match:
                    continue
                indent = len(match.group(1))
                block = "\n".join(_collect_block(lines, idx + 1, indent))
                with self.subTest(workflow=wf.name, line=idx + 1):
                    self.assertNotIn(
                        "secrets.",
                        block,
                        msg=(
                            f"{wf.name}:{idx + 1} exposes secrets in "
                            "workflow/job env"
                        ),
                    )

    def test_no_secrets_inherit(self) -> None:
        for wf in sorted(WORKFLOWS_DIR.glob("*.yml")):
            with self.subTest(workflow=wf.name):
                text = wf.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"secrets:\s*inherit\b")

    def test_all_checkouts_disable_persist_credentials(self) -> None:
        for path in _all_yaml_files():
            lines = path.read_text(encoding="utf-8").splitlines()
            for idx, line in enumerate(lines):
                match = re.match(
                    r"^(\s*)(-\s+)?uses:\s*actions/checkout@", line
                )
                if not match:
                    continue
                # For "- uses:", siblings like "with:" are indented past "-".
                # For "  uses:" under "- name:", siblings share "uses:" indent.
                leading = len(match.group(1))
                parent_indent = leading if match.group(2) else leading - 2
                block = "\n".join(
                    _collect_block(lines, idx + 1, parent_indent)
                )
                with self.subTest(file=path.name, line=idx + 1):
                    self.assertRegex(
                        block,
                        r"persist-credentials:\s*false\b",
                        msg=(
                            f"{path.name}:{idx + 1} actions/checkout "
                            "must set persist-credentials: false"
                        ),
                    )

    def test_action_pinning_policy(self) -> None:
        for path in _all_yaml_files():
            lines = path.read_text(encoding="utf-8").splitlines()
            for idx, line in enumerate(lines):
                match = re.match(r"^\s*(?:-\s+)?uses:\s*(\S+)", line)
                if not match:
                    continue
                ref = match.group(1)
                if ref.startswith("./"):
                    continue
                with self.subTest(file=path.name, line=idx + 1, uses=ref):
                    self.assertIn("@", ref)
                    action_name, target = ref.split("@", 1)
                    if action_name.startswith(TRUSTED_TAG_PREFIXES):
                        self.assertRegex(
                            target,
                            VERSION_TAG_RE,
                            msg=(
                                f"{ref} must stay on a version tag, "
                                "not a commit SHA"
                            ),
                        )
                    else:
                        self.assertRegex(
                            target,
                            HEX_SHA_RE,
                            msg=(
                                f"Third-party action {ref} must be pinned "
                                "to a 40-char commit SHA"
                            ),
                        )

    def test_resumable_attempt_scopes_secrets_to_execution_steps(
        self,
    ) -> None:
        text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        marker = "    - name: Download & Mount Resume Filesystem"
        self.assertIn(marker, text)
        setup_part, exec_part = text.split(marker, 1)

        for secret_input in (
            "inputs.signing_key",
            "inputs.s3_secret_access_key",
            "inputs.secureboot_key",
            "inputs.storageto_key",
            "inputs.resume_encryption_key",
        ):
            self.assertNotIn(
                secret_input,
                setup_part,
                msg=f"Setup steps must not reference {secret_input}",
            )

        run_marker = "    - name: Run ${{ fromJson(inputs.config).mode }}.sh"
        self.assertIn(run_marker, exec_part)
        download_part, run_part = exec_part.split(run_marker, 1)

        self.assertIn("inputs.s3_secret_access_key", download_part)
        self.assertIn("inputs.resume_encryption_key", download_part)
        self.assertNotIn("inputs.signing_key", download_part)
        self.assertNotIn("inputs.secureboot_key", download_part)
        self.assertNotIn("inputs.storageto_key", download_part)

        self.assertNotIn("inputs.storageto_key", text)
        self.assertNotIn("storageto_key", text)
        self.assertNotIn("STORAGETO_KEY", text)

        for secret_input in (
            "inputs.signing_key",
            "inputs.s3_secret_access_key",
            "inputs.secureboot_key",
            "inputs.resume_encryption_key",
        ):
            self.assertIn(secret_input, run_part)

    def test_resumable_workflows_omit_unused_storageto_key(self) -> None:
        resumable_files = [
            *(WORKFLOWS_DIR / name for name in PIPELINE_WORKFLOWS),
            *(WORKFLOWS_DIR / name for name in REUSABLE_WORKFLOWS),
            ATTEMPT_ACTION_YML,
        ]
        for path in resumable_files:
            with self.subTest(file=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("STORAGETO_KEY", text)
                self.assertNotIn("storageto_key", text)

        for name in IMAGE_WORKFLOWS:
            with self.subTest(image_workflow=name):
                text = (WORKFLOWS_DIR / name).read_text(encoding="utf-8")
                self.assertIn("STORAGETO_KEY", text)
                self.assertIn("config/profiles", text)

    def test_all_uses_steps_have_explicit_names(self) -> None:
        for path in _all_yaml_files():
            for step in _iter_file_steps(path):
                if step["uses"] and not step["name"]:
                    self.fail(
                        f"{path.name}:{step['line']} omits name: "
                        f"on {step['uses']}"
                    )

    def test_dispatch_workflows_declare_queued_concurrency(self) -> None:
        pipeline_groups: set[str] = set()
        for name in DISPATCH_WORKFLOWS:
            wf = WORKFLOWS_DIR / name
            with self.subTest(workflow=name):
                text = wf.read_text(encoding="utf-8")
                concurrency = _extract_concurrency(text)
                self.assertIsNotNone(
                    concurrency,
                    msg=f"{name} must declare top-level concurrency",
                )
                assert concurrency is not None
                self.assertEqual(
                    concurrency.get("cancel-in-progress"),
                    "false",
                    msg=f"{name} must set cancel-in-progress: false",
                )
                group = concurrency.get("group", "")
                self.assertTrue(
                    group,
                    msg=f"{name} must declare a non-empty concurrency group",
                )
                if name in PIPELINE_WORKFLOWS:
                    pipeline_groups.add(group)
                elif name in IMAGE_WORKFLOWS:
                    target = name.removesuffix(".yml")
                    self.assertEqual(
                        group,
                        f"{target}-${{{{ inputs.profile }}}}",
                        msg=(
                            f"{name} must scope concurrency group by target "
                            "and inputs.profile"
                        ),
                    )
                elif name == "sync.yml":
                    self.assertEqual(group, "sync-overlays")

        self.assertEqual(
            pipeline_groups,
            {"s3-binhost-pipeline"},
            msg=(
                "bootstrap.yml, build.yml, and update.yml must share the "
                "s3-binhost-pipeline concurrency group"
            ),
        )

    def test_reusable_workflows_omit_concurrency(self) -> None:
        for name in REUSABLE_WORKFLOWS:
            wf = WORKFLOWS_DIR / name
            with self.subTest(workflow=name):
                text = wf.read_text(encoding="utf-8")
                self.assertNotRegex(
                    text,
                    r"(?m)^\s*concurrency:",
                    msg=(
                        f"Reusable workflow {name} must not declare "
                        "workflow-level or job-level concurrency"
                    ),
                )

    def test_configure_apt_retries_action_has_no_secrets_and_sets_shell(
        self,
    ) -> None:
        apt_action = ACTIONS_DIR / "configure-apt-retries" / "action.yml"
        self.assertTrue(apt_action.is_file())
        text = apt_action.read_text(encoding="utf-8")
        self.assertNotIn("secrets.", text)
        self.assertIn("shell: bash", text)
        self.assertIn('Acquire::Retries "5";', text)
        self.assertIn('Acquire::http::Timeout "30";', text)
        self.assertIn('Acquire::https::Timeout "30";', text)
        self.assertIn('DPkg::Lock::Timeout "60";', text)

    def test_ci_workflow_declares_pr_scoped_concurrency(self) -> None:
        text = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
        concurrency = _extract_concurrency(text)
        self.assertIsNotNone(concurrency)
        assert concurrency is not None
        self.assertEqual(
            concurrency.get("group"),
            "${{ github.workflow }}-"
            "${{ github.event.pull_request.number || github.ref }}",
        )
        self.assertEqual(
            concurrency.get("cancel-in-progress"),
            "${{ github.event_name == 'pull_request' }}",
        )

    def test_all_execution_jobs_declare_timeout_minutes(self) -> None:
        for wf in sorted(WORKFLOWS_DIR.glob("*.yml")):
            text = wf.read_text(encoding="utf-8")
            has_gh_hosted_input = _declares_boolean_github_hosted_input(text)
            jobs = _extract_jobs(text)
            for job_id, job_lines in jobs.items():
                if any(
                    re.match(r"^    uses:\s*", line) for line in job_lines
                ):
                    continue
                with self.subTest(workflow=wf.name, job=job_id):
                    timeout = _job_timeout_minutes(job_lines)
                    self.assertIsNotNone(
                        timeout,
                        msg=(
                            f"{wf.name} job {job_id} must declare "
                            "timeout-minutes"
                        ),
                    )
                    assert timeout is not None
                    hosted_timeout, non_hosted_timeout = timeout
                    self.assertGreater(hosted_timeout, 0)
                    self.assertLessEqual(hosted_timeout, 360)
                    if non_hosted_timeout is not None:
                        self.assertTrue(
                            has_gh_hosted_input,
                            msg=(
                                f"{wf.name} job {job_id} uses conditional "
                                "inputs.github_hosted timeout without "
                                "declaring boolean github_hosted input"
                            ),
                        )
                        self.assertGreater(non_hosted_timeout, 0)
                        self.assertLessEqual(non_hosted_timeout, 1440)
                        if non_hosted_timeout > 360:
                            self.assertFalse(
                                _job_has_static_github_hosted_runner(
                                    job_lines
                                ),
                                msg=(
                                    f"{wf.name} job {job_id} allows >360m "
                                    "timeout on a static ubuntu-* runner"
                                ),
                            )

    def test_job_timeout_minutes_parser_edges(self) -> None:
        self.assertEqual(
            _job_timeout_minutes(["    timeout-minutes: 360"]), (360, None)
        )
        self.assertEqual(
            _job_timeout_minutes(
                [
                    "    timeout-minutes: "
                    "${{ inputs.github_hosted && 360 || 1440 }}"
                ]
            ),
            (360, 1440),
        )
        self.assertIsNone(
            _job_timeout_minutes(
                ["    timeout-minutes: ${{ inputs.timeout }}"]
            )
        )
        self.assertIsNone(
            _job_timeout_minutes(
                [
                    "    timeout-minutes: "
                    "${{ inputs.github_hosted && 360 || inputs.timeout }}"
                ]
            )
        )
        self.assertIsNone(
            _job_timeout_minutes(["    runs-on: ubuntu-26.04"])
        )

        self.assertTrue(
            _declares_boolean_github_hosted_input(
                "on:\n  workflow_call:\n    inputs:\n"
                "      github_hosted:\n        type: boolean\n"
                "        required: true\njobs:\n"
            )
        )
        self.assertTrue(
            _declares_boolean_github_hosted_input(
                "on:\n  workflow_call:\n    inputs:\n"
                "      github_hosted:\n        description: >-\n"
                "          line 1\n\n          line 2\n"
                "        type: boolean\njobs:\n"
            )
        )
        self.assertFalse(
            _declares_boolean_github_hosted_input(
                "on:\n  workflow_call:\n    inputs:\n"
                "      github_hosted:\n        type: string\njobs:\n"
            )
        )
        self.assertFalse(
            _declares_boolean_github_hosted_input(
                "on:\n  workflow_call:\n    secrets:\n"
                "      github_hosted:\n        description: fake\n"
                "        type: boolean\njobs:\n"
            )
        )

        self.assertTrue(
            _job_has_static_github_hosted_runner(
                ["    runs-on: ubuntu-26.04"]
            )
        )
        self.assertTrue(
            _job_has_static_github_hosted_runner(
                ["    runs-on: ubuntu-26.04-arm"]
            )
        )
        self.assertFalse(
            _job_has_static_github_hosted_runner(
                ["    runs-on: >-", "      ${{ inputs.runner }}"]
            )
        )

    def test_ci_workflow_configures_apt_retries_and_noninteractive(
        self,
    ) -> None:
        text = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
        retry_marker = "uses: ./.github/actions/configure-apt-retries"
        apt_marker = "sudo apt-get update"
        self.assertIn(retry_marker, text)
        self.assertIn(apt_marker, text)
        self.assertLess(
            text.index(retry_marker),
            text.index(apt_marker),
            msg=(
                "ci.yml must run configure-apt-retries before apt-get update"
            ),
        )
        self.assertIn("DEBIAN_FRONTEND=noninteractive", text)


if __name__ == "__main__":
    unittest.main()
