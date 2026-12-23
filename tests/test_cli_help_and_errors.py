#!/usr/bin/env python3
"""Unit tests for CLI help text, flag parsing, and error messages."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))

import chroot_proc  # noqa: E402


def _extract_option_desc_columns(help_text: str) -> List[int]:
    """Return start column of each description under Options:."""
    in_options = False
    columns: List[int] = []
    for line in help_text.splitlines():
        if line == "Options:":
            in_options = True
            continue
        if in_options:
            if not line.strip():
                break
            match = re.match(
                r"^  (-[A-Za-z0-9](?:, --[a-z0-9-]+)?|--[a-z0-9-]+)"
                r"(?: <val>)?( +)(\S)",
                line,
            )
            if not match:
                raise AssertionError(f"Unparsed option line: {line!r}")
            columns.append(match.start(3))
    return columns


class TestSyncOverlayCli(unittest.TestCase):
    script = REPO_ROOT / "bin" / "sync-overlay.sh"

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.script), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_short_and_long_help_match_and_branch_is_optional(self) -> None:
        short_res = self._run("-h")
        long_res = self._run("--help")
        self.assertEqual(short_res.returncode, 0, short_res.stderr)
        self.assertEqual(long_res.returncode, 0, long_res.stderr)
        self.assertEqual(short_res.stdout, long_res.stdout)

        self.assertIn("Usage: sync-overlay.sh [options]", short_res.stdout)
        self.assertRegex(short_res.stdout, r"--fork <val>.*\(required\)")
        self.assertRegex(short_res.stdout, r"--overlay <val>.*\(required\)")
        self.assertRegex(short_res.stdout, r"--upstream <val>.*\(required\)")
        self.assertIn("-h, --help", short_res.stdout)
        self.assertIn("default: master", short_res.stdout)
        self.assertIn("Environment:", short_res.stdout)
        self.assertIn("SIGNING_KEY", short_res.stdout)
        cols = _extract_option_desc_columns(short_res.stdout)
        self.assertTrue(cols)
        self.assertEqual(len(set(cols)), 1, f"Misaligned columns: {cols}")

    def test_missing_or_empty_option_values_exit_cleanly(self) -> None:
        value_flags = (
            "--branch",
            "--fork",
            "--fork-url",
            "--overlay",
            "--unmask-file",
            "--upstream",
            "--upstream-url",
        )
        for flag in value_flags:
            with self.subTest(argv=(flag,)):
                res = self._run(flag)
                self.assertEqual(res.returncode, 1)
                self.assertIn(
                    f"Error: Option '{flag}' requires an argument", res.stderr
                )
                self.assertNotIn("unbound variable", res.stderr)

            with self.subTest(argv=(flag, "")):
                res = self._run(flag, "")
                self.assertEqual(res.returncode, 1)
                self.assertIn("Error:", res.stderr)
                self.assertNotIn("unbound variable", res.stderr)

    def test_empty_option_values_name_exact_flags(self) -> None:
        base_opts = {
            "--overlay": "guru",
            "--fork": "compact-orb/guru",
            "--upstream": "gentoo-mirror/guru",
        }
        all_checked = (
            "--overlay",
            "--fork",
            "--upstream",
            "--branch",
            "--unmask-file",
        )
        for flag in all_checked:
            with self.subTest(empty_flag=flag):
                opts = dict(base_opts)
                opts[flag] = ""
                argv: List[str] = []
                for key, val in opts.items():
                    argv.extend((key, val))
                res = self._run(*argv)
                self.assertEqual(res.returncode, 1)
                self.assertIn("ERROR:", res.stderr)
                self.assertIn(flag, res.stderr)
                self.assertNotIn("Required options", res.stderr)
                for other in all_checked:
                    if other != flag:
                        self.assertNotIn(other, res.stderr)

        with self.subTest(empty_flags=("--branch", "--unmask-file")):
            res = self._run(
                "--overlay",
                "guru",
                "--fork",
                "compact-orb/guru",
                "--upstream",
                "gentoo-mirror/guru",
                "--branch",
                "",
                "--unmask-file",
                "",
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("ERROR:", res.stderr)
            self.assertIn("--branch", res.stderr)
            self.assertIn("--unmask-file", res.stderr)
            self.assertNotIn("Required options", res.stderr)


class TestHelpTextAndAlignment(unittest.TestCase):
    def _run_help(self, rel_path: str) -> str:
        res = subprocess.run(
            ["bash", str(REPO_ROOT / rel_path), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def test_bootstrap_help_documents_defaults_and_conflicts(self) -> None:
        out = self._run_help("bin/bootstrap.sh")
        self.assertNotIn("Environment:", out)
        self.assertIn("stage3-<arch>-systemd", out)
        self.assertIn("--arch/--name/--workaround", out)
        self.assertIn("clang/lld/aria2", out)
        self.assertIn("conflicts with --seed-stage", out)
        cols = _extract_option_desc_columns(out)
        self.assertTrue(cols)
        self.assertEqual(len(set(cols)), 1, f"Misaligned columns: {cols}")

    def test_build_help_documents_defaults_conflicts_and_aligns(self) -> None:
        out = self._run_help("bin/build.sh")
        self.assertNotIn("Environment:", out)
        self.assertIn("config/packages/pre", out)
        self.assertIn("conflicts with --packages", out)
        self.assertIn("-e, --usepkg-exclude <val>", out)
        cols = _extract_option_desc_columns(out)
        self.assertTrue(cols)
        self.assertEqual(len(set(cols)), 1, f"Misaligned columns: {cols}")
        self.assertGreaterEqual(cols[0], 29)

    def test_update_help_aligns_wide_usepkg_exclude_option(self) -> None:
        out = self._run_help("bin/update.sh")
        self.assertNotIn("Environment:", out)
        cols = _extract_option_desc_columns(out)
        self.assertTrue(cols)
        self.assertEqual(len(set(cols)), 1, f"Misaligned columns: {cols}")

    def test_cloud_builders_help_lists_required_env_vars(self) -> None:
        for script in ("bin/build-gce.sh", "bin/build-oci.sh"):
            with self.subTest(script=script):
                out = self._run_help(script)
                self.assertIn("Environment:", out)
                self.assertRegex(out, r"IMAGE_USER\s+.+\(required\)")
                self.assertRegex(out, r"IMAGE_SSH_PUBLIC_KEY\s+.+\(required\)")

    def test_cli_parse_double_dash_allows_bare_and_rejects_trailing(
        self,
    ) -> None:
        cli_sh = REPO_ROOT / "lib" / "common" / "cli.sh"
        harness = (
            f'set -euo pipefail\nsource "{cli_sh}"\n'
            'cli_define_option "PROFILE" "-p|--profile" "Profile" 1\n'
            'cli_parse "$@"\n'
            'printf "PROFILE=%s\\n" "${PROFILE}"\n'
        )
        ok_res = subprocess.run(
            ["bash", "-c", harness, "test-cli", "--profile", "p1", "--"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)
        self.assertEqual(ok_res.stdout.strip(), "PROFILE=p1")

        cases = (
            (["--profile", "p1", "--", "extra"], "extra"),
            (
                ["--profile", "p1", "--", "--unknown", "extra"],
                "--unknown",
            ),
            (["--profile", "p1", "--", ""], ""),
        )
        for argv, unexpected in cases:
            with self.subTest(argv=argv):
                res = subprocess.run(
                    ["bash", "-c", harness, "test-cli", *argv],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 1)
                self.assertIn(
                    f"Error: Unexpected argument '{unexpected}'",
                    res.stderr,
                )
                self.assertIn("Usage:", res.stderr)


class TestCloudBuilderEnvErrors(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cli-env-test-")
        self.work_dir = Path(self._tmp.name) / "work"
        (self.work_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", self.work_dir / "lib")
        shutil.copytree(REPO_ROOT / "config", self.work_dir / "config")
        shutil.copy2(
            REPO_ROOT / "bin" / "build-gce.sh",
            self.work_dir / "bin" / "build-gce.sh",
        )
        shutil.copy2(
            REPO_ROOT / "bin" / "build-oci.sh",
            self.work_dir / "bin" / "build-oci.sh",
        )
        # Stub root and command checks so env validation can run unprivileged.
        common_sh = self.work_dir / "lib" / "common.sh"
        common_sh.write_text(
            common_sh.read_text(encoding="utf-8")
            + "\ncheck_root() { :; }\ncheck_required_commands() { :; }\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_builder(
        self,
        script_name: str,
        *,
        image_user: Optional[str],
        image_ssh_key: Optional[str],
    ) -> subprocess.CompletedProcess[str]:
        config_env = self.work_dir / "config" / "env"
        lines = [
            line
            for line in config_env.read_text(encoding="utf-8").splitlines()
            if not line.startswith("IMAGE_USER=")
        ]
        user_val = image_user or ""
        lines.append(f'IMAGE_USER="{user_val}"')
        config_env.write_text("\n".join(lines) + "\n", encoding="utf-8")

        env: Dict[str, str] = {"PATH": os.environ.get("PATH", "")}
        if image_ssh_key is not None:
            env["IMAGE_SSH_PUBLIC_KEY"] = image_ssh_key
        return subprocess.run(
            [
                "bash",
                str(self.work_dir / "bin" / script_name),
                "--profile",
                "gentoo:amd64/systemd",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_names_each_missing_env_var_individually_and_together(self) -> None:
        for script_name in ("build-gce.sh", "build-oci.sh"):
            with self.subTest(script=script_name, missing="IMAGE_USER"):
                res = self._run_builder(
                    script_name,
                    image_user="",
                    image_ssh_key="ssh-ed25519 AAAA test@example",
                )
                self.assertEqual(res.returncode, 1)
                self.assertIn("IMAGE_USER", res.stderr)
                self.assertNotIn("IMAGE_SSH_PUBLIC_KEY", res.stderr)

            with self.subTest(
                script=script_name, missing="IMAGE_SSH_PUBLIC_KEY"
            ):
                res = self._run_builder(
                    script_name,
                    image_user="clouduser",
                    image_ssh_key=None,
                )
                self.assertEqual(res.returncode, 1)
                self.assertIn("IMAGE_SSH_PUBLIC_KEY", res.stderr)
                self.assertNotIn("IMAGE_USER", res.stderr)

            with self.subTest(script=script_name, missing="both"):
                res = self._run_builder(
                    script_name,
                    image_user="",
                    image_ssh_key=None,
                )
                self.assertEqual(res.returncode, 1)
                self.assertIn("IMAGE_USER", res.stderr)
                self.assertIn("IMAGE_SSH_PUBLIC_KEY", res.stderr)


class TestGitHubGpgMismatchMessage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gpg-mismatch-test-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_mismatch(self, repo_url: str) -> subprocess.CompletedProcess[str]:
        repo_dir = self.tmp / "repo"
        repo_dir.mkdir(exist_ok=True)
        fake_key = self.tmp / "repo.asc"
        fake_key.write_text("dummy\n", encoding="utf-8")
        fake_gh_key = self.tmp / "github.asc"
        fake_gh_key.write_text("dummy\n", encoding="utf-8")
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common/logging.sh"
source "{REPO_ROOT}/lib/common/fs.sh"
source "{REPO_ROOT}/lib/common/gpg.sh"
GITHUB_PUBLIC_KEY_FILE="{fake_gh_key}"
create_isolated_gnupghome() {{
    local -n _out="${{2}}"
    _out="{self.tmp}/gnupg"
    mkdir -p "${{_out}}"
}}
cleanup_isolated_gnupghome() {{ :; }}
_extract_primary_fingerprints() {{ printf 'FPR123\\n'; }}
gpg() {{ return 0; }}
git() {{ printf '[GNUPG:] VALIDSIG DEADBEEF\\n'; return 0; }}
_check_validsig_fingerprint() {{ return 1; }}
verify_git_commit "{repo_dir}" "HEAD" "{fake_key}" "{repo_url}"
"""
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_github_url_mismatch_reports_both_key_files(self) -> None:
        res = self._run_mismatch("https://github.com/compact-orb/example")
        self.assertEqual(res.returncode, 1)
        self.assertIn("did not match", res.stderr)
        self.assertIn(str(self.tmp / "repo.asc"), res.stderr)
        self.assertIn(str(self.tmp / "github.asc"), res.stderr)

    def test_non_github_url_mismatch_reports_only_key_file(self) -> None:
        res = self._run_mismatch("https://example.org/compact-orb/example")
        self.assertEqual(res.returncode, 1)
        self.assertIn("did not match", res.stderr)
        self.assertIn(str(self.tmp / "repo.asc"), res.stderr)
        self.assertNotIn(str(self.tmp / "github.asc"), res.stderr)


class TestChrootProcHelpAndLineLengths(unittest.TestCase):
    def test_subcommand_flags_have_help_strings(self) -> None:
        parser = chroot_proc._build_parser()
        subparsers_action = next(
            act
            for act in parser._actions
            if isinstance(act, argparse._SubParsersAction)
        )
        expected = {
            "wait-safe-point": 10,
            "kill": 5,
            "resume": 2,
        }
        for cmd, count in expected.items():
            subparser = subparsers_action.choices[cmd]
            flag_actions = [
                act
                for act in subparser._actions
                if act.dest != "help"
            ]
            self.assertEqual(len(flag_actions), count)
            for act in flag_actions:
                with self.subTest(cmd=cmd, flag=act.option_strings):
                    self.assertTrue(act.help and act.help.strip())

            res = subprocess.run(
                [sys.executable, str(REPO_ROOT / "lib/chroot_proc.py"),
                 cmd, "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            for act in flag_actions:
                self.assertIn(act.option_strings[0], res.stdout)

    def test_modified_files_respect_80_char_limit(self) -> None:
        checked = (
            REPO_ROOT / "bin" / "sync-overlay.sh",
            REPO_ROOT / "bin" / "build-gce.sh",
            REPO_ROOT / "bin" / "build-oci.sh",
            REPO_ROOT / "bin" / "bootstrap.sh",
            REPO_ROOT / "bin" / "build.sh",
            REPO_ROOT / "lib" / "common" / "cli.sh",
            REPO_ROOT / "lib" / "common" / "gpg.sh",
            REPO_ROOT / "lib" / "chroot_proc.py",
            Path(__file__).resolve(),
        )
        for path in checked:
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                self.assertLessEqual(
                    len(line),
                    80,
                    f"{path}:{lineno} exceeds 80 chars ({len(line)})",
                )


if __name__ == "__main__":
    unittest.main()
