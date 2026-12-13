#!/usr/bin/env python3
"""Tests verifying workflow_dispatch profile env passing and validation."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
PROFILES_FILE = REPO_ROOT / "config" / "profiles"

TARGET_WORKFLOWS = (
    ("build-install.yml", "Run build-install.sh", "bin/build-install.sh"),
    ("build-gce.yml", "Run build-gce.sh", "bin/build-gce.sh"),
    ("build-oci.yml", "Run build-oci.sh", "bin/build-oci.sh"),
    ("build-ps4.yml", "Run build-ps4.sh", "bin/build-ps4.sh"),
)


def _extract_run_blocks(workflow_text: str) -> list[str]:
    """Extract all `run:` script bodies (inline or block scalar) from YAML."""
    blocks: list[str] = []
    lines = workflow_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^(\s*(?:-\s+)?)run:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        key_indent = len(m.group(1))
        rest = m.group(2).strip()
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            i += 1
            body_lines: list[str] = []
            while i < len(lines):
                curr = lines[i]
                if curr.strip() == "":
                    body_lines.append("")
                    i += 1
                    continue
                curr_indent = len(curr) - len(curr.lstrip(" "))
                if curr_indent <= key_indent:
                    break
                body_lines.append(curr)
                i += 1
            blocks.append(textwrap.dedent("\n".join(body_lines)))
        else:
            blocks.append(rest)
            i += 1
    return blocks


def _extract_step_env_and_run(
    workflow_text: str, step_name: str
) -> tuple[dict[str, str], str]:
    """Extract step-level env mapping and run script for a named step."""
    lines = workflow_text.splitlines()
    step_start = None
    step_indent = 0
    for idx, line in enumerate(lines):
        m = re.match(r"^(\s*)-\s+name:\s*(.+?)\s*$", line)
        if m and m.group(2).strip("\"'") == step_name:
            step_start = idx
            step_indent = len(m.group(1))
            break

    if step_start is None:
        raise AssertionError(f"Step {step_name!r} not found")

    # Collect lines belonging to this step.
    step_lines: list[str] = []
    for line in lines[step_start + 1 :]:
        if line.strip() == "":
            step_lines.append(line)
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= step_indent:
            break
        step_lines.append(line)

    env_vars: dict[str, str] = {}
    run_script = ""
    i = 0
    while i < len(step_lines):
        line = step_lines[i]
        env_match = re.match(r"^(\s*)env:\s*$", line)
        if env_match:
            env_indent = len(env_match.group(1))
            i += 1
            while i < len(step_lines):
                curr = step_lines[i]
                if curr.strip() == "":
                    i += 1
                    continue
                curr_indent = len(curr) - len(curr.lstrip(" "))
                if curr_indent <= env_indent:
                    break
                kv = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", curr)
                if kv:
                    env_vars[kv.group(1)] = kv.group(2)
                i += 1
            continue

        run_match = re.match(r"^(\s*)run:\s*([|>][-+]?)\s*$", line)
        if run_match:
            run_indent = len(run_match.group(1))
            i += 1
            body_lines: list[str] = []
            while i < len(step_lines):
                curr = step_lines[i]
                if curr.strip() == "":
                    body_lines.append("")
                    i += 1
                    continue
                curr_indent = len(curr) - len(curr.lstrip(" "))
                if curr_indent <= run_indent:
                    break
                body_lines.append(curr)
                i += 1
            run_script = textwrap.dedent("\n".join(body_lines))
            continue

        i += 1

    return env_vars, run_script


def _configured_profiles() -> list[str]:
    profiles: list[str] = []
    for raw in PROFILES_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            profiles.append(line.split()[0])
    return profiles


class TestWorkflowProfileValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-profile-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.sudo_log = self.tmp / "sudo.log"
        sudo_mock = self.mock_bin / "sudo"
        sudo_mock.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{self.sudo_log}"\n',
            encoding="utf-8",
        )
        sudo_mock.chmod(0o755)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_workflow_step(
        self,
        workflow_file: str,
        step_name: str,
        profile_input: str,
        *,
        sudo_preserve_env: str = "SIGNING_KEY,S3_SECRET_ACCESS_KEY",
    ) -> subprocess.CompletedProcess[str]:
        text = (WORKFLOWS_DIR / workflow_file).read_text(encoding="utf-8")
        env_vars, run_script = _extract_step_env_and_run(text, step_name)

        proc_env = os.environ.copy()
        proc_env["PATH"] = f"{self.mock_bin}:{proc_env.get('PATH', '')}"
        proc_env["SUDO_PRESERVE_ENV"] = sudo_preserve_env
        proc_env["SIGNING_KEY"] = "fake-signing-key\r"
        proc_env["S3_SECRET_ACCESS_KEY"] = "fake-s3-secret\r"

        for k, v in env_vars.items():
            proc_env[k] = re.sub(
                r"\$\{\{\s*inputs\.profile\s*\}\}",
                lambda _m: profile_input,
                v,
            )
        rendered_script = re.sub(
            r"\$\{\{\s*inputs\.profile\s*\}\}",
            lambda _m: profile_input,
            run_script,
        )

        return subprocess.run(
            ["bash", "-e"],
            input=rendered_script,
            cwd=REPO_ROOT,
            env=proc_env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_no_inputs_expression_inside_any_workflow_run_block(self) -> None:
        workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertGreater(len(workflow_files), 0)
        for wf in workflow_files:
            text = wf.read_text(encoding="utf-8")
            for block in _extract_run_blocks(text):
                with self.subTest(workflow=wf.name):
                    self.assertNotRegex(
                        block,
                        r"\$\{\{\s*inputs\.",
                        msg=f"Direct inputs interpolation found in run: of {wf.name}",
                    )

    def test_target_workflows_structure_and_guardrails(self) -> None:
        for wf_name, step_name, _script_path in TARGET_WORKFLOWS:
            with self.subTest(workflow=wf_name):
                text = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
                # Preserve workflow_dispatch input name `profile`.
                self.assertRegex(
                    text,
                    r"workflow_dispatch:\s*\n\s+inputs:\s*\n\s+profile:",
                )
                # Do not add TARGET_PROFILE to SUDO_PRESERVE_ENV.
                preserve_match = re.search(
                    r'SUDO_PRESERVE_ENV:\s*"([^"]*)"', text, flags=re.DOTALL
                )
                self.assertIsNotNone(preserve_match)
                self.assertNotIn("TARGET_PROFILE", preserve_match.group(1))

                # Keep runs-on expressions intact.
                if wf_name == "build-ps4.yml":
                    self.assertIn("runs-on: ubuntu-26.04", text)
                else:
                    self.assertIn("contains(inputs.profile, 'arm64')", text)

                # Step passes inputs.profile via TARGET_PROFILE env and quotes it.
                env_vars, run_script = _extract_step_env_and_run(
                    text, step_name
                )
                self.assertEqual(
                    env_vars.get("TARGET_PROFILE"), "${{ inputs.profile }}"
                )
                self.assertIn('"${TARGET_PROFILE}"', run_script)
                self.assertIn("list_profiles", run_script)

    def test_command_injection_canary_never_executes_and_blocks_sudo(
        self,
    ) -> None:
        for wf_name, step_name, _script_path in TARGET_WORKFLOWS:
            canary = self.tmp / f"canary-{wf_name}"
            payload = (
                f"automatic-journey:amd64/x86-64-v3/gnome$(touch {canary})"
            )
            with self.subTest(workflow=wf_name):
                if self.sudo_log.exists():
                    self.sudo_log.unlink()
                res = self._run_workflow_step(wf_name, step_name, payload)
                self.assertFalse(
                    canary.exists(),
                    msg=f"Command injection executed in {wf_name}",
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertFalse(
                    self.sudo_log.exists(),
                    msg=f"sudo was invoked on invalid profile in {wf_name}",
                )
                self.assertIn("Unknown profile:", res.stderr)

    def test_malformed_profiles_rejected_before_sudo(self) -> None:
        canary = self.tmp / "canary-malformed"
        malformed_inputs = [
            "",
            f"automatic-journey:amd64/x86-64-v3/gnome`touch {canary}`",
            f'automatic-journey:amd64/x86-64-v3/gnome"; touch {canary}; #',
            f"automatic-journey:amd64/x86-64-v3/gnome\n$(touch {canary})",
            "automatic-journey:amd64/x86-64-v3/gnome\nautomatic-journey:amd64/ps4/gnome",
            "--help",
            "-e",
            "*",
            ".*",
            "unknown:amd64/nonexistent/profile",
        ]
        for wf_name, step_name, _script_path in TARGET_WORKFLOWS:
            for bad_profile in malformed_inputs:
                with self.subTest(workflow=wf_name, profile=bad_profile):
                    if self.sudo_log.exists():
                        self.sudo_log.unlink()
                    res = self._run_workflow_step(
                        wf_name, step_name, bad_profile
                    )
                    self.assertFalse(canary.exists())
                    self.assertNotEqual(res.returncode, 0)
                    self.assertFalse(self.sudo_log.exists())

    def test_valid_configured_profiles_pass_and_invoke_sudo_literally(
        self,
    ) -> None:
        profiles = _configured_profiles()
        self.assertGreaterEqual(len(profiles), 4)
        for wf_name, step_name, script_path in TARGET_WORKFLOWS:
            for profile in profiles:
                for suffix in ("", "\r"):
                    with self.subTest(
                        workflow=wf_name,
                        profile=profile,
                        has_cr=bool(suffix),
                    ):
                        if self.sudo_log.exists():
                            self.sudo_log.unlink()
                        res = self._run_workflow_step(
                            wf_name, step_name, profile + suffix
                        )
                        self.assertEqual(
                            res.returncode, 0, msg=res.stderr
                        )
                        sudo_calls = self.sudo_log.read_text(
                            encoding="utf-8"
                        ).splitlines()
                        self.assertEqual(len(sudo_calls), 2)
                        self.assertIn(
                            f"{script_path} --profile={profile}",
                            sudo_calls[1],
                        )
                        self.assertNotIn("\r", sudo_calls[1])


if __name__ == "__main__":
    unittest.main()
