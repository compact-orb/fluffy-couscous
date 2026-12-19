#!/usr/bin/env python3
"""Unit tests for profile, resume ID, architecture, and seed name validation."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILES_FILE = REPO_ROOT / "config" / "profiles"


class TestInputValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="input-validation-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.target_root = self.tmp / "target"
        self.target_root.mkdir()
        self.rclone_log = self.tmp / "rclone.log"
        self.tool_log = self.tmp / "tool.log"

        self._write_mock_executable(
            "rclone",
            f'printf "%s\\n" "$*" >> "{self.rclone_log}"',
        )
        for tool in ("curl", "aria2c", "gpg"):
            self._write_mock_executable(
                tool,
                f'printf "%s %s\\n" "{tool}" "$*" >> "{self.tool_log}"',
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock_executable(self, name: str, body: str) -> Path:
        path = self.mock_bin / name
        path.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n")
        path.chmod(0o755)
        return path

    def _run_bash(
        self,
        script: str,
        *,
        args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        env["S3_SECRET_ACCESS_KEY"] = "test-secret"
        if extra_env:
            env.update(extra_env)
        cmd = ["bash", "-c", script, "test-runner"]
        if args:
            cmd.extend(args)
        return subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def _source_libs(self) -> str:
        return (
            "required_commands=()\n"
            f'source "{REPO_ROOT}/lib/common.sh"\n'
            f'source "{REPO_ROOT}/lib/build.sh"\n'
        )

    def test_all_config_profiles_pass_parse_profile(self) -> None:
        profiles: list[str] = []
        for raw_line in PROFILES_FILE.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            profiles.append(line.split()[0])

        self.assertGreaterEqual(len(profiles), 4)
        for profile in profiles:
            expected_repo, expected_path = profile.split(":", 1)
            with self.subTest(profile=profile):
                res = self._run_bash(
                    self._source_libs() + 'parse_profile "$1"\n',
                    args=[profile],
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertEqual(
                    res.stdout.strip(), f"{expected_repo} {expected_path}"
                )

    def test_parse_profile_defaults_to_gentoo_repo(self) -> None:
        res = self._run_bash(
            self._source_libs() + 'parse_profile "$1"\n',
            args=["amd64/x86-64-v3/gnome"],
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), "gentoo amd64/x86-64-v3/gnome")

    def test_parse_profile_rejects_invalid_and_traversal_inputs(self) -> None:
        invalid_profiles = [
            "",
            ":amd64/gnome",
            "automatic-journey:",
            "automatic-journey:../escape",
            "automatic-journey:amd64/../escape",
            "automatic-journey:amd64/./gnome",
            "automatic-journey:.",
            "automatic-journey:..",
            "../repo:amd64/gnome",
            ".:amd64/gnome",
            "..:amd64/gnome",
            "bad/repo:amd64/gnome",
            "automatic-journey:/abs/path",
            "automatic-journey:amd64/gnome/",
            "automatic-journey:amd64//gnome",
            "automatic-journey:amd64/gnome:extra",
            "automatic-journey:amd64/gnome with space",
            "automatic-journey:amd64/gnome\t",
            "automatic-journey:amd64/gnome\r",
            "automatic-journey:amd64/gnome\n../escape",
            "automatic-journey:amd64/gnome\x07",
            "repo name:amd64/gnome",
        ]
        for bad_profile in invalid_profiles:
            with self.subTest(profile=bad_profile):
                res = self._run_bash(
                    self._source_libs() + 'parse_profile "$1"\n',
                    args=[bad_profile],
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, "")
                self.assertIn("ERROR:", res.stderr)

    def test_validate_path_segment_accepts_valid_and_rejects_invalid(
        self,
    ) -> None:
        for valid in (
            "123456",
            "run_42-a.1",
            "amd64",
            "arm64",
            "stage3-amd64-systemd",
            "automatic-journey",
        ):
            with self.subTest(valid=valid):
                res = self._run_bash(
                    self._source_libs()
                    + 'validate_path_segment "$1" "test segment"\n',
                    args=[valid],
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

        for invalid in (
            "",
            ".",
            "..",
            "../escape",
            "/abs",
            "a/b",
            "a b",
            "a\tb",
            "a\nb",
            "a\rb",
            "a\x1fb",
            "foo*",
            "foo;bar",
        ):
            with self.subTest(invalid=invalid):
                res = self._run_bash(
                    self._source_libs()
                    + 'validate_path_segment "$1" "test segment"\n',
                    args=[invalid],
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("ERROR:", res.stderr)

    def test_verification_proof_all_five_sinks_blocked(self) -> None:
        upperdir = self.tmp / "upper"
        upperdir.mkdir()
        (upperdir / "Packages").write_text("dummy\n", encoding="utf-8")

        cases = [
            (
                "parse_profile",
                'parse_profile "automatic-journey:../escape-marker"',
            ),
            (
                "configure_portage_profile",
                f'configure_portage_profile "{self.target_root}" '
                '"automatic-journey:../../../../tmp/escape-marker"',
            ),
            (
                "configure_portage_binary_packages",
                f'configure_portage_binary_packages "{self.target_root}" '
                '"automatic-journey:../escape-marker"',
            ),
            (
                "upload_mounted_binary_packages",
                f'upload_mounted_binary_packages "{self.target_root}" '
                f'"automatic-journey:../escape-marker" "{upperdir}"',
            ),
            (
                "clear_resume_stage",
                'clear_resume_stage '
                '"automatic-journey:amd64/x86-64-v3/gnome" '
                '"/../../escape-marker" "stage3"',
            ),
        ]

        for name, call in cases:
            with self.subTest(call=name):
                res = self._run_bash(self._source_libs() + call + "\n")
                self.assertNotEqual(res.returncode, 0, msg=f"{name} succeeded")
                self.assertIn("ERROR:", res.stderr)

        self.assertFalse(
            (self.target_root / "etc" / "portage" / "make.profile").exists()
        )
        self.assertFalse(
            (self.target_root / "etc" / "portage" / "make.profile").is_symlink()
        )
        self.assertFalse(
            (self.target_root / "etc" / "portage" / "binrepos.conf").exists()
        )
        rclone_calls = (
            self.rclone_log.read_text() if self.rclone_log.exists() else ""
        )
        self.assertFalse(
            self.rclone_log.exists(),
            msg=f"Unexpected rclone calls: {rclone_calls}",
        )

    def test_mount_binary_packages_rejects_traversed_profile(self) -> None:
        res = self._run_bash(
            self._source_libs()
            + f'mount_binary_packages "{self.target_root}" '
            + '"automatic-journey:../escape-marker"\n'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse(self.rclone_log.exists())

    def test_resume_helpers_reject_invalid_resume_id_and_profile(self) -> None:
        prof = "automatic-journey:amd64/x86-64-v3/gnome"
        calls = [
            f'has_resume_stage "{prof}" "../escape" "stage3"',
            'has_resume_stage "automatic-journey:../escape" "12345" "stage3"',
            (
                f'publish_resume_stage "{self.target_root}" '
                f'"{prof}" "/../../escape" "stage3"'
            ),
            (
                f'publish_resume_stage "{self.target_root}" '
                '"automatic-journey:../escape" "12345" "stage3"'
            ),
            'clear_resume_stage "automatic-journey:../escape" "12345" "stage3"',
            f'clear_resume_stage "{prof}" "bad/id" "stage3"',
            f'resolve_resume_stage "{prof}" "../escape" "stage3"',
            'list_resume_objects "../escape"',
            f'list_resumable_profiles "../escape" "stage3" "{prof}"',
        ]
        for call in calls:
            with self.subTest(call=call):
                res = self._run_bash(self._source_libs() + call + "\n")
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("ERROR:", res.stderr)

        self.assertFalse(self.rclone_log.exists())

    def test_fetch_seed_stage_rejects_invalid_arch_and_name(self) -> None:
        out_dir = self.tmp / "seed"
        cases = [
            ("../amd64", "stage3-amd64-systemd"),
            ("amd64/evil", "stage3-amd64-systemd"),
            ("..", "stage3-amd64-systemd"),
            ("amd64", "../../etc/passwd"),
            ("amd64", "stage3/evil"),
            ("amd64", ""),
        ]
        for arch, name in cases:
            with self.subTest(arch=arch, name=name):
                res = self._run_bash(
                    self._source_libs()
                    + 'fetch_seed_stage "$1" "$2" "$3"\n',
                    args=[str(out_dir), arch, name],
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("ERROR:", res.stderr)

        self.assertFalse(out_dir.exists())
        self.assertFalse(self.tool_log.exists())

    def test_valid_portage_sinks_succeed(self) -> None:
        res = self._run_bash(
            self._source_libs()
            + f'configure_portage_profile "{self.target_root}" '
            + '"automatic-journey:arm64/armv8.2-a/gnome"\n'
            + f'configure_portage_binary_packages "{self.target_root}" '
            + '"automatic-journey:arm64/armv8.2-a/gnome"\n'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        make_profile = self.target_root / "etc" / "portage" / "make.profile"
        self.assertTrue(make_profile.is_symlink())
        self.assertEqual(
            os.readlink(make_profile),
            "../../var/db/repos/automatic-journey/profiles/"
            "arm64/armv8.2-a/gnome",
        )

        binrepos_dir = self.target_root / "etc" / "portage" / "binrepos.conf"
        conf_files = list(binrepos_dir.glob("*.conf"))
        self.assertGreater(len(conf_files), 0)
        for conf in conf_files:
            self.assertIn(
                "/arm64/armv8.2-a/gnome", conf.read_text(encoding="utf-8")
            )


if __name__ == "__main__":
    unittest.main()
