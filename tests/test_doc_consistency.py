"""Offline structural consistency tests between codebase and blueprints."""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_MAX_LINES = 160
WORKFLOW_REGISTRIES = (
    "TARGET_WORKFLOWS",
    "EXPECTED_WORKFLOWS",
    "IMAGE_WORKFLOWS",
)
VERIFICATION_COMMANDS = (
    "./lint.sh",
    "tests/run_tests.py",
)


def _read_doc(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


class TestDocConsistency(unittest.TestCase):
    def test_agents_md_stays_within_line_limit(self) -> None:
        lines = _read_doc("AGENTS.md").splitlines()
        self.assertLessEqual(
            len(lines),
            AGENTS_MAX_LINES,
            msg=(
                f"AGENTS.md has {len(lines)} lines "
                f"(expected <= {AGENTS_MAX_LINES})"
            ),
        )

    def test_lib_facades_appear_in_top_level_docs(self) -> None:
        facades = sorted(
            path.name
            for path in (REPO_ROOT / "lib").glob("*.sh")
            if path.name != "workaround.sh"
        )
        self.assertTrue(facades, "Expected top-level lib/*.sh facades")
        for doc_path in ("EGM.md", "AGENTS.md"):
            content = _read_doc(doc_path)
            for facade in facades:
                with self.subTest(doc=doc_path, facade=facade):
                    self.assertIn(
                        facade,
                        content,
                        msg=f"{doc_path} omits lib/{facade}",
                    )

    def test_composite_actions_appear_in_blueprints(self) -> None:
        actions = sorted(
            path.parent.name
            for path in (REPO_ROOT / ".github" / "actions").glob(
                "*/action.yml"
            )
        )
        self.assertTrue(actions, "Expected composite actions in .github/")
        for doc_path in ("EGM.md", "AGENTS.md", ".github/EGM.md"):
            content = _read_doc(doc_path)
            for action in actions:
                with self.subTest(doc=doc_path, action=action):
                    self.assertIn(
                        action,
                        content,
                        msg=f"{doc_path} omits composite action {action}",
                    )

    def test_workflow_registries_appear_in_checklists(self) -> None:
        for doc_path in ("AGENTS.md", ".github/EGM.md"):
            content = _read_doc(doc_path)
            for registry in WORKFLOW_REGISTRIES:
                with self.subTest(doc=doc_path, registry=registry):
                    self.assertIn(
                        registry,
                        content,
                        msg=f"{doc_path} omits workflow registry {registry}",
                    )

    def test_verification_commands_appear_in_subsystem_blueprints(self) -> None:
        for doc_path in ("bin/EGM.md", "lib/EGM.md"):
            content = _read_doc(doc_path)
            for command in VERIFICATION_COMMANDS:
                with self.subTest(doc=doc_path, command=command):
                    self.assertIn(
                        command,
                        content,
                        msg=(
                            f"{doc_path} omits verification command "
                            f"{command}"
                        ),
                    )


if __name__ == "__main__":
    unittest.main()
