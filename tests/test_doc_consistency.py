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
        for doc_path in ("EGM.md", "AGENTS.md", "README.md", "lib/EGM.md"):
            content = _read_doc(doc_path)
            for facade in facades:
                with self.subTest(doc=doc_path, facade=facade):
                    self.assertIn(
                        facade,
                        content,
                        msg=f"{doc_path} omits lib/{facade}",
                    )

    def test_lib_python_helpers_appear_in_top_level_docs(self) -> None:
        helpers = sorted(
            path.name for path in (REPO_ROOT / "lib").glob("*.py")
        )
        self.assertTrue(helpers, "Expected top-level lib/*.py helpers")
        for doc_path in ("EGM.md", "AGENTS.md", "README.md", "lib/EGM.md"):
            content = _read_doc(doc_path)
            for helper in helpers:
                with self.subTest(doc=doc_path, helper=helper):
                    self.assertIn(
                        helper,
                        content,
                        msg=f"{doc_path} omits lib/{helper}",
                    )

    def test_lib_submodules_appear_in_lib_blueprint(self) -> None:
        doc_path = "lib/EGM.md"
        content = _read_doc(doc_path)
        for subdir in ("common", "build"):
            modules = sorted(
                f"lib/{subdir}/{path.name}"
                for path in (REPO_ROOT / "lib" / subdir).glob("*.sh")
            )
            self.assertTrue(
                modules, f"Expected shell modules in lib/{subdir}/"
            )
            for module in modules:
                with self.subTest(doc=doc_path, module=module):
                    self.assertIn(
                        module,
                        content,
                        msg=f"{doc_path} omits {module}",
                    )

    def test_bin_entrypoints_appear_in_bin_blueprint(self) -> None:
        doc_path = "bin/EGM.md"
        content = _read_doc(doc_path)
        entrypoints = sorted(
            path.name
            for pattern in ("*.sh", "*.py")
            for path in (REPO_ROOT / "bin").glob(pattern)
        )
        self.assertTrue(entrypoints, "Expected entrypoints in bin/")
        for entrypoint in entrypoints:
            with self.subTest(doc=doc_path, entrypoint=entrypoint):
                self.assertIn(
                    entrypoint,
                    content,
                    msg=f"{doc_path} omits bin/{entrypoint}",
                )

    def test_workflows_appear_in_github_blueprint(self) -> None:
        doc_path = ".github/EGM.md"
        content = _read_doc(doc_path)
        workflows = sorted(
            path.name
            for path in (REPO_ROOT / ".github" / "workflows").glob("*.yml")
        )
        self.assertTrue(
            workflows, "Expected workflows in .github/workflows/"
        )
        for workflow in workflows:
            with self.subTest(doc=doc_path, workflow=workflow):
                self.assertIn(
                    workflow,
                    content,
                    msg=(
                        f"{doc_path} omits .github/workflows/{workflow}"
                    ),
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

    def test_lib_blueprint_documents_lint_mktemp_scope(self) -> None:
        doc_path = "lib/EGM.md"
        normalized = " ".join(_read_doc(doc_path).split())
        for expected in (
            "`lib/common.sh` callers",
            "sudo mktemp",
            "restore-resume.sh",
        ):
            with self.subTest(doc=doc_path, expected=expected):
                self.assertIn(
                    expected,
                    normalized,
                    msg=f"{doc_path} omits lint mktemp detail {expected!r}",
                )

    def test_github_blueprint_documents_lint_scope(self) -> None:
        doc_path = ".github/EGM.md"
        normalized = " ".join(_read_doc(doc_path).split())
        for expected in (
            "requires `shellcheck`",
            "fails closed",
            "`mktemp` / `sudo mktemp` registration",
            "`lib/common.sh` callers",
        ):
            with self.subTest(doc=doc_path, expected=expected):
                self.assertIn(
                    expected,
                    normalized,
                    msg=f"{doc_path} omits ci.yml lint detail {expected!r}",
                )

    def test_blueprints_document_versioned_s3_stages(self) -> None:
        for doc_path in ("EGM.md", "bin/EGM.md"):
            normalized = " ".join(_read_doc(doc_path).split())
            for expected in (
                "stages/<profile_slug>/<version>/",
                "stage3-<profile_slug>.latest.asc",
            ):
                with self.subTest(doc=doc_path, expected=expected):
                    self.assertIn(
                        expected,
                        normalized,
                        msg=f"{doc_path} omits S3 stage detail {expected!r}",
                    )
            for forbidden in (
                "stage3-<profile>.tar.zst",
                "stage3-*.tar.zst",
            ):
                with self.subTest(doc=doc_path, forbidden=forbidden):
                    self.assertNotIn(
                        forbidden,
                        normalized,
                        msg=(
                            f"{doc_path} still references flat S3 stage "
                            f"{forbidden!r}"
                        ),
                    )

    def test_bin_blueprint_documents_cli_define_env(self) -> None:
        doc_path = "bin/EGM.md"
        content = _read_doc(doc_path)
        section = content.split("### Extension Boundaries", 1)[1].split(
            "## Side Effects", 1
        )[0]
        bullets = [
            " ".join(chunk.split())
            for chunk in section.split("\n- **")
            if chunk.strip()
        ]
        cli_bullets = [
            bullet
            for bullet in bullets
            if bullet.startswith(
                (
                    "Adding CLI options",
                    "Extending `sync-overlay.sh`",
                )
            )
        ]
        self.assertEqual(
            len(cli_bullets),
            2,
            msg="Expected two CLI Extension Boundaries bullets in bin/EGM.md",
        )
        expected = "`cli_define_env var_name desc [required=0]`"
        for bullet in cli_bullets:
            with self.subTest(bullet=bullet[:40]):
                self.assertIn(
                    expected,
                    bullet,
                    msg=f"{doc_path} Extension Boundaries omits {expected}",
                )


if __name__ == "__main__":
    unittest.main()
