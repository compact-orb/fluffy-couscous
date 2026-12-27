#!/usr/bin/env python3
"""Contract tests for image workflow host dependencies and step ordering."""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ATTEMPT_ACTION_YML = (
    REPO_ROOT / ".github" / "actions" / "run-resumable-attempt" / "action.yml"
)

IMAGE_WORKFLOW_EXTRA_PACKAGES: dict[str, tuple[str, ...]] = {
    "build-gce.yml": ("dosfstools", "pigz"),
    "build-install.yml": ("dosfstools", "squashfs-tools", "xorriso"),
    "build-oci.yml": ("dosfstools", "qemu-utils"),
    "build-ps4.yml": (),
}

STEP_MARKERS = (
    (
        "- name: Configure APT Retries",
        "uses: ./.github/actions/configure-apt-retries",
    ),
    (
        "- name: Install Host Dependencies",
        "uses: eclipse-score/apt-install@",
    ),
    (
        "- name: Setup Tools",
        "uses: ./.github/actions/setup-tools",
    ),
)


def _find_indented_block(lines: list[str], header: str) -> list[str]:
    """Return lines indented deeper than the first line matching header."""
    for idx, line in enumerate(lines):
        if line.strip() == header:
            header_indent = len(line) - len(line.lstrip(" "))
            block: list[str] = []
            for entry in lines[idx + 1 :]:
                stripped = entry.strip()
                entry_indent = len(entry) - len(entry.lstrip(" "))
                if stripped and entry_indent <= header_indent:
                    break
                block.append(entry)
            return block
    raise AssertionError(f"YAML block {header!r} not found")


def _extract_install_host_packages(yaml_text: str) -> list[str]:
    """Return packages listed in the Install Host Dependencies step."""
    step_block = _find_indented_block(
        yaml_text.splitlines(), "- name: Install Host Dependencies"
    )
    packages_block = _find_indented_block(step_block, "packages: |")
    return [
        line.strip()
        for line in packages_block
        if line.strip() and not line.strip().startswith("#")
    ]


def _canonical_shared_host_packages() -> list[str]:
    """Parse shared host packages from run-resumable-attempt minus criu."""
    action_text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
    packages = _extract_install_host_packages(action_text)
    if "criu" not in packages:
        raise AssertionError(
            "Expected criu in run-resumable-attempt/action.yml"
        )
    return [pkg for pkg in packages if pkg != "criu"]


class TestImageWorkflowHostDeps(unittest.TestCase):
    def test_step_order_across_image_workflows(self) -> None:
        for workflow_name in IMAGE_WORKFLOW_EXTRA_PACKAGES:
            with self.subTest(workflow=workflow_name):
                text = (WORKFLOWS_DIR / workflow_name).read_text(
                    encoding="utf-8"
                )
                step_positions: list[int] = []
                uses_positions: list[int] = []
                for step_header, uses_marker in STEP_MARKERS:
                    self.assertIn(step_header, text)
                    self.assertIn(uses_marker, text)
                    step_idx = text.index(step_header)
                    uses_idx = text.index(uses_marker)
                    self.assertLess(step_idx, uses_idx)
                    step_positions.append(step_idx)
                    uses_positions.append(uses_idx)

                self.assertEqual(step_positions, sorted(step_positions))
                self.assertEqual(uses_positions, sorted(uses_positions))
                self.assertLess(uses_positions[0], step_positions[1])
                self.assertLess(uses_positions[1], step_positions[2])

    def test_host_packages_match_shared_plus_target_sorted(self) -> None:
        shared_packages = _canonical_shared_host_packages()
        self.assertEqual(shared_packages, sorted(shared_packages))

        for workflow_name, extras in IMAGE_WORKFLOW_EXTRA_PACKAGES.items():
            with self.subTest(workflow=workflow_name):
                text = (WORKFLOWS_DIR / workflow_name).read_text(
                    encoding="utf-8"
                )
                actual = _extract_install_host_packages(text)
                expected = sorted([*shared_packages, *extras])
                self.assertEqual(actual, expected)
                self.assertEqual(actual, sorted(actual))
                self.assertNotIn("criu", actual)
                if workflow_name == "build-ps4.yml":
                    self.assertNotIn("dosfstools", actual)


if __name__ == "__main__":
    unittest.main()
