#!/usr/bin/env python3
"""Offline unit tests for lib/check_overlay_allowlist.py and CI drift job."""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))

import check_overlay_allowlist as drift  # noqa: E402

SCRIPT_PATH = REPO_ROOT / "lib" / "check_overlay_allowlist.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
STAGE3_MASK = REPO_ROOT / "portage" / "stage3" / "package.mask" / "overlays"
STAGE3_UNMASK = (
    REPO_ROOT / "portage" / "stage3" / "package.unmask" / "overlays"
)

BASE_MASK = """\
# Default-deny community overlays
*/*::guru
*/*::steam-overlay
*/*::gentoo-zh
"""

BASE_UNMASK = """\
# ::guru
dev-libs/nanopb::guru
dev-python/icoextract::guru
games-util/chiaki-ng::guru

# ::steam-overlay
games-util/steam-launcher::steam-overlay

# ::gentoo-zh
app-editors/antigravity::gentoo-zh
"""

MATCHING_DEFAULTS = """\
---
portage_ebuild_repositories:
  - name: gentoo
    sync_uri: https://github.com/compact-orb/gentoo-mirror.git
  - name: automatic-journey
    sync_uri: https://github.com/compact-orb/automatic-journey.git
  - name: guru
    sync_uri: https://github.com/compact-orb/guru.git
    community_overlay: true
    unmask_packages:
      - dev-libs/nanopb
      - dev-python/icoextract
      - games-util/chiaki-ng
  - name: steam-overlay
    sync_uri: https://github.com/compact-orb/steam-overlay.git
    community_overlay: true
    unmask_packages:
      - games-util/steam-launcher
  - name: gentoo-zh
    sync_uri: https://github.com/compact-orb/gentoo-zh.git
    community_overlay: true
    unmask_packages:
      - app-editors/antigravity
"""


class TestOverlayAllowlistDrift(unittest.TestCase):
    """Offline fixture tests for overlay allowlist comparison."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="allowlist-drift-")
        self.tmp = Path(self._tmpdir.name)
        self.mask_file = self.tmp / "package.mask.overlays"
        self.unmask_file = self.tmp / "package.unmask.overlays"
        self.defaults_file = self.tmp / "defaults.yml"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _write(self, path: Path, content: str) -> Path:
        path.write_text(content, encoding="utf-8")
        return path

    def _run_cli(
        self, *extra_args: str, include_mask: bool = True
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            str(SCRIPT_PATH),
            "--defaults-file",
            str(self.defaults_file),
        ]
        if include_mask:
            cmd.extend(["--mask-file", str(self.mask_file)])
        cmd.extend(["--unmask-file", str(self.unmask_file), *extra_args])
        return subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            text=True,
        )

    def test_matching_allowlists_pass(self) -> None:
        self._write(self.mask_file, BASE_MASK)
        self._write(self.unmask_file, BASE_UNMASK)
        self._write(self.defaults_file, MATCHING_DEFAULTS)

        proc = self._run_cli()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn(
            "matches potential-memory (3 overlays, 5 atoms)", proc.stdout
        )
        self.assertEqual(proc.stderr, "")

    def test_matching_allowlists_without_mask_file(self) -> None:
        self._write(self.unmask_file, BASE_UNMASK)
        self._write(self.defaults_file, MATCHING_DEFAULTS)

        proc = self._run_cli(include_mask=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("3 overlays, 5 atoms", proc.stdout)

    def test_missing_atoms_fail_strict_and_warn_only_exits_zero(self) -> None:
        self._write(self.mask_file, BASE_MASK)
        self._write(self.unmask_file, BASE_UNMASK)
        stale_defaults = MATCHING_DEFAULTS.replace(
            "      - dev-libs/nanopb\n", ""
        ).replace("      - games-util/chiaki-ng\n", "")
        self._write(self.defaults_file, stale_defaults)

        strict = self._run_cli()
        self.assertEqual(strict.returncode, 1)
        self.assertIn("Atoms missing from potential-memory:", strict.stderr)
        self.assertIn("dev-libs/nanopb::guru", strict.stderr)
        self.assertIn("games-util/chiaki-ng::guru", strict.stderr)
        self.assertIn("::error title=Overlay Allowlist Drift::", strict.stderr)

        warn = self._run_cli("--warn-only")
        self.assertEqual(warn.returncode, 0, msg=warn.stderr)
        self.assertIn("::warning title=Overlay Allowlist Drift::", warn.stdout)
        self.assertIn("dev-libs/nanopb::guru", warn.stdout)
        self.assertIn("games-util/chiaki-ng::guru", warn.stdout)

    def test_extra_atoms_in_potential_memory_detected(self) -> None:
        self._write(self.mask_file, BASE_MASK)
        self._write(self.unmask_file, BASE_UNMASK)
        extra_defaults = MATCHING_DEFAULTS.replace(
            "      - games-util/steam-launcher\n",
            "      - games-util/steam-launcher\n      - app-misc/stale-pkg\n",
        )
        self._write(self.defaults_file, extra_defaults)

        strict = self._run_cli()
        self.assertEqual(strict.returncode, 1)
        self.assertIn("Extra atoms only in potential-memory:", strict.stderr)
        self.assertIn("app-misc/stale-pkg::steam-overlay", strict.stderr)

        warn = self._run_cli("--warn-only")
        self.assertEqual(warn.returncode, 0)
        self.assertIn("app-misc/stale-pkg::steam-overlay", warn.stdout)

    def test_missing_and_extra_overlays_detected(self) -> None:
        self._write(
            self.mask_file, BASE_MASK + "*/*::empty-overlay\n"
        )
        self._write(self.unmask_file, BASE_UNMASK)
        extra_overlay_defaults = (
            MATCHING_DEFAULTS
            + "  - name: rogue-overlay\n"
            + "    community_overlay: true\n"
            + "    unmask_packages: []\n"
        )
        self._write(self.defaults_file, extra_overlay_defaults)

        strict = self._run_cli()
        self.assertEqual(strict.returncode, 1)
        self.assertIn("Overlays missing from potential-memory:", strict.stderr)
        self.assertIn("    - empty-overlay", strict.stderr)
        self.assertIn("Extra overlays only in potential-memory:", strict.stderr)
        self.assertIn("    + rogue-overlay", strict.stderr)

    def test_quoted_yaml_comments_and_flow_lists_supported(self) -> None:
        self._write(self.mask_file, "*/*::guru\n*/*::steam-overlay\n")
        self._write(
            self.unmask_file,
            "dev-libs/nanopb::guru # inline comment\n"
            "games-util/steam-launcher::steam-overlay\n",
        )
        quoted_defaults = """\
---
other_top_level:
  - ignored
portage_ebuild_repositories:
  - name: 'guru'  # community overlay
    community_overlay: true  # enabled
    unmask_packages: ['dev-libs/nanopb']
  - name: "steam-overlay"
    community_overlay: yes
    unmask_packages:
      - "games-util/steam-launcher"  # inline comment
  - name: gentoo
    community_overlay: false
    unmask_packages:
      - sys-apps/ignored
trailing_top_level: true
"""
        self._write(self.defaults_file, quoted_defaults)

        proc = self._run_cli()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_parse_and_io_errors_fail_even_with_warn_only(self) -> None:
        self._write(self.mask_file, BASE_MASK)
        self._write(self.unmask_file, "invalid-atom-without-repo\n")
        self._write(self.defaults_file, MATCHING_DEFAULTS)

        bad_atom = self._run_cli("--warn-only")
        self.assertEqual(bad_atom.returncode, 2)
        self.assertIn("invalid overlay atom", bad_atom.stderr)

        self._write(self.unmask_file, BASE_UNMASK)
        self._write(self.defaults_file, "---\nother_key: 1\n")
        bad_yaml = self._run_cli("--warn-only")
        self.assertEqual(bad_yaml.returncode, 2)
        self.assertIn("portage_ebuild_repositories", bad_yaml.stderr)

        self.defaults_file.unlink()
        missing = self._run_cli("--warn-only")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("ERROR:", missing.stderr)

    def test_unmasked_overlay_missing_from_mask_file_rejected(self) -> None:
        self._write(self.mask_file, "*/*::guru\n")
        self._write(
            self.unmask_file,
            "dev-libs/nanopb::guru\ngames-util/steam-launcher::steam-overlay\n",
        )
        with self.assertRaises(ValueError) as ctx:
            drift.parse_unmask_file(self.unmask_file, self.mask_file)
        self.assertIn("steam-overlay", str(ctx.exception))

    def test_unmask_packages_first_key_null_empty_flow_and_bare_dash(
        self,
    ) -> None:
        self._write(
            self.mask_file,
            "*/*::guru\n*/*::steam-overlay\n*/*::empty-null\n"
            "*/*::empty-list\n*/*::empty-omitted\n",
        )
        self._write(
            self.unmask_file,
            "dev-libs/nanopb::guru\n"
            "virtual/ffmpeg::guru\n"
            "games-util/steam-launcher::steam-overlay\n"
            "virtual/vulkan::steam-overlay\n",
        )
        edge_defaults = """\
---
portage_ebuild_repositories:
  - unmask_packages:
      -
        dev-libs/nanopb
      - virtual/ffmpeg
    name: guru
    community_overlay: true
  -
    name: steam-overlay
    community_overlay: true
    unmask_packages: [
      games-util/steam-launcher,
      virtual/vulkan,
    ]
  - name: empty-null
    community_overlay: true
    unmask_packages: null
  - name: empty-list
    community_overlay: true
    unmask_packages: []
  - name: empty-omitted
    community_overlay: true
"""
        self._write(self.defaults_file, edge_defaults)

        proc = self._run_cli()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("5 overlays, 4 atoms", proc.stdout)

    def test_virtual_and_invalid_category_atoms(self) -> None:
        self._write(self.mask_file, "*/*::guru\n")
        self._write(self.unmask_file, "virtual/ffmpeg::guru\n")
        defaults = """\
---
portage_ebuild_repositories:
  - name: guru
    community_overlay: true
    unmask_packages:
      - virtual/ffmpeg
"""
        self._write(self.defaults_file, defaults)
        proc = self._run_cli()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        for bad_atom in ("-bad/pkg", "bad-/pkg", "Virtual/ffmpeg"):
            with self.subTest(bad_atom=bad_atom):
                self._write(self.unmask_file, f"{bad_atom}::guru\n")
                bad = self._run_cli("--warn-only")
                self.assertEqual(bad.returncode, 2)
                self.assertIn("invalid overlay atom", bad.stderr)

    def test_string_booleans_rejected_with_exit_2(self) -> None:
        self._write(self.mask_file, "*/*::guru\n")
        self._write(self.unmask_file, "dev-libs/nanopb::guru\n")
        for raw_bool in ('"true"', '"false"', "'true'", "'false'", "1"):
            with self.subTest(raw_bool=raw_bool):
                defaults = (
                    "---\n"
                    "portage_ebuild_repositories:\n"
                    "  - name: guru\n"
                    f"    community_overlay: {raw_bool}\n"
                    "    unmask_packages:\n"
                    "      - dev-libs/nanopb\n"
                )
                self._write(self.defaults_file, defaults)
                proc = self._run_cli("--warn-only")
                self.assertEqual(proc.returncode, 2)
                self.assertIn("non-boolean community_overlay", proc.stderr)

    def test_duplicate_repo_names_rejected_with_exit_2(self) -> None:
        self._write(self.mask_file, "*/*::guru\n")
        self._write(self.unmask_file, "dev-libs/nanopb::guru\n")
        dup_defaults = """\
---
portage_ebuild_repositories:
  - name: guru
    community_overlay: true
    unmask_packages:
      - dev-libs/nanopb
  - name: guru
    community_overlay: false
"""
        self._write(self.defaults_file, dup_defaults)
        proc = self._run_cli("--warn-only")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("duplicate repository name 'guru'", proc.stderr)

    def test_malformed_yaml_exits_2_even_with_warn_only(self) -> None:
        self._write(self.mask_file, BASE_MASK)
        self._write(self.unmask_file, BASE_UNMASK)
        self._write(
            self.defaults_file,
            "portage_ebuild_repositories: [unclosed\n",
        )
        proc = self._run_cli("--warn-only")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ERROR:", proc.stderr)

    def test_real_stage3_files_parse_cleanly(self) -> None:
        state = drift.parse_unmask_file(STAGE3_UNMASK, STAGE3_MASK)
        self.assertEqual(
            state.overlays, frozenset({"gentoo-zh", "guru", "steam-overlay"})
        )
        self.assertIn("dev-libs/nanopb::guru", state.atoms)
        self.assertIn("games-util/chiaki-ng::guru", state.atoms)

    def test_help_succeeds_without_pyyaml(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import runpy, sys; "
                    "sys.modules['yaml'] = None; "
                    "sys.argv = [sys.argv[1], '--help']; "
                    "runpy.run_path(sys.argv[0], run_name='__main__')"
                ),
                str(SCRIPT_PATH),
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertIn("--defaults-file", proc.stdout)
        self.assertIn("--unmask-file", proc.stdout)

    def test_missing_pyyaml_reports_clear_error(self) -> None:
        self._write(self.mask_file, BASE_MASK)
        self._write(self.unmask_file, BASE_UNMASK)
        self._write(self.defaults_file, MATCHING_DEFAULTS)

        stdout = io.StringIO()
        stderr = io.StringIO()
        argv = [
            "--defaults-file",
            str(self.defaults_file),
            "--mask-file",
            str(self.mask_file),
            "--unmask-file",
            str(self.unmask_file),
            "--warn-only",
        ]
        with (
            mock.patch.dict(sys.modules, {"yaml": None}),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = drift.main(argv)

        self.assertEqual(rc, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("ERROR:", stderr.getvalue())
        self.assertIn("PyYAML (python3-yaml)", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


class TestCiDriftWorkflowWiring(unittest.TestCase):
    """Verify .github/workflows/ci.yml cross-repo drift job wiring."""

    def test_ci_workflow_triggers_and_drift_job(self) -> None:
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("schedule:", text)
        self.assertIn("cron:", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("overlay-allowlist-drift:", text)
        self.assertIn("repository: compact-orb/potential-memory", text)
        self.assertIn("fetch-depth: 1", text)
        self.assertIn("lib/check_overlay_allowlist.py", text)
        self.assertIn("--warn-only", text)
        self.assertIn("EVENT_NAME: ${{ github.event_name }}", text)
        self.assertIn('[[ "${EVENT_NAME}" == "pull_request" ]]', text)

        drift_job = text.split("overlay-allowlist-drift:", 1)[1]
        self.assertIn(
            "uses: ./.github/actions/configure-apt-retries", drift_job
        )
        self.assertIn("python3-yaml", drift_job)
        self.assertIn("DEBIAN_FRONTEND=noninteractive", drift_job)
        self.assertIn(
            "continue-on-error: ${{ github.event_name == 'pull_request' }}",
            drift_job,
        )
        self.assertIn("CHECKOUT_OUTCOME:", drift_job)


if __name__ == "__main__":
    unittest.main()
