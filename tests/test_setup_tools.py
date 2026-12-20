#!/usr/bin/env python3
"""Unit and offline verification tests for setup-tools SHA-256 checks."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP_TOOLS_YML = (
    REPO_ROOT / ".github" / "actions" / "setup-tools" / "action.yml"
)
RESUMABLE_ATTEMPT_YML = (
    REPO_ROOT / ".github" / "actions" / "run-resumable-attempt" / "action.yml"
)


def extract_step_run_script(action_path: Path, step_name: str) -> str:
    """Extract the `run: |` block for a named step from a composite action."""
    lines = action_path.read_text(encoding="utf-8").splitlines()
    in_step = False
    in_run = False
    run_indent = 0
    script_lines: list[str] = []

    for line in lines:
        if not in_step:
            if re.match(rf"^\s*-\s+name:\s*{re.escape(step_name)}\s*$", line):
                in_step = True
            continue

        if not in_run:
            if re.match(r"^\s*-\s+(?:name|uses|if):", line):
                break
            match = re.match(r"^(\s*)run:\s*\|\s*$", line)
            if match:
                in_run = True
                run_indent = len(match.group(1)) + 2
            continue

        if line.strip() == "":
            script_lines.append("")
            continue

        leading = len(line) - len(line.lstrip(" "))
        if leading < run_indent:
            break
        script_lines.append(line[run_indent:])

    if not script_lines:
        raise AssertionError(
            f"Could not extract run script for step {step_name!r}"
        )
    return "\n".join(script_lines) + "\n"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestSetupToolsVerification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="setup-tools-test-"))
        self.shim_bin = self.tmp / "shim-bin"
        self.shim_bin.mkdir()
        self.install_dir = self.tmp / "usr-local-bin"
        self.install_dir.mkdir()
        self.dl_fixtures = self.tmp / "fixtures"
        self.dl_fixtures.mkdir()
        self.aria2c_log = self.tmp / "aria2c.log"

        self.install_script = self.tmp / "install_dependencies.sh"
        self.install_script.write_text(
            extract_step_run_script(SETUP_TOOLS_YML, "Install Verified Tools"),
            encoding="utf-8",
        )
        self.resolve_script = self.tmp / "resolve_digests.sh"
        self.resolve_script.write_text(
            extract_step_run_script(SETUP_TOOLS_YML, "Resolve Tool Digests"),
            encoding="utf-8",
        )

        self._install_sudo_shim()
        self._install_aria2c_shim()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_executable(self, path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _install_sudo_shim(self) -> None:
        shim = f"""#!/usr/bin/env bash
set -euo pipefail
case "${{1:-}}" in
  mkdir)
    mkdir --parents "{self.install_dir}"
    ;;
  cp)
    shift
    src="${{1}}"
    cp "${{src}}" "{self.install_dir}/"
    ;;
  chown)
    exit 0
    ;;
  *)
    printf "Unexpected sudo command: %s\\n" "$*" >&2
    exit 99
    ;;
esac
"""
        self._write_executable(self.shim_bin / "sudo", shim)

    def _install_aria2c_shim(self) -> None:
        shim = f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "{self.aria2c_log}"
out_dir=""
url=""
for arg in "$@"; do
  case "${{arg}}" in
    --dir=*) out_dir="${{arg#--dir=}}" ;;
    http://*|https://*) url="${{arg}}" ;;
  esac
done
pkg="$(basename "${{url}}")"
fixture="{self.dl_fixtures}/${{pkg}}"
if [[ ! -f "${{fixture}}" ]]; then
  printf "Missing fixture: %s\\n" "${{fixture}}" >&2
  exit 2
fi
cp "${{fixture}}" "${{out_dir}}/${{pkg}}"
"""
        self._write_executable(self.shim_bin / "aria2c", shim)

    def _run_install(
        self,
        *,
        home_dir: Path,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.shim_bin}:{env.get('PATH', '')}"
        env["HOME"] = str(home_dir)
        env["TOOL_RCLONE_VERSION"] = "v1.75.2"
        env["TOOL_STORAGETO_VERSION"] = "v0.5.0"
        env["INSTALL_STORAGETO"] = "true"
        env["RUNNER_ARCH"] = "X64"
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            ["bash", str(self.install_script)],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def _create_rclone_zip(self, pkg_name: str, binary_bytes: bytes) -> str:
        zip_path = self.dl_fixtures / pkg_name
        with zipfile.ZipFile(
            zip_path, "w", compression=zipfile.ZIP_DEFLATED
        ) as zf:
            zf.writestr("rclone-pkg/rclone", binary_bytes)
        return sha256_bytes(zip_path.read_bytes())

    def _create_storageto_tar(self, pkg_name: str, binary_bytes: bytes) -> str:
        tar_path = self.dl_fixtures / pkg_name
        with tarfile.open(tar_path, "w:gz") as tf:
            info = tarfile.TarInfo(name="storageto")
            info.size = len(binary_bytes)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(binary_bytes))
        return sha256_bytes(tar_path.read_bytes())

    def test_case_a_rejects_tampered_cached_rclone_binary(self) -> None:
        cache_home = self.tmp / "cache-home"
        cache_tools = cache_home / ".cache" / "tools"
        cache_tools.mkdir(parents=True)
        cached_rclone = cache_tools / "rclone"
        self._write_executable(
            cached_rclone,
            "#!/usr/bin/env bash\necho INERT_MARKER_RCLONE_CACHE\n",
        )

        result = self._run_install(home_dir=cache_home)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 verification failed", result.stderr)
        self.assertFalse(cached_rclone.exists())
        self.assertFalse((self.install_dir / "rclone").exists())

    def test_case_a_rejects_tampered_cached_storageto_binary(self) -> None:
        cache_home = self.tmp / "cache-home-sg"
        cache_tools = cache_home / ".cache" / "tools"
        cache_tools.mkdir(parents=True)

        valid_rclone = b"#!/usr/bin/env bash\necho valid_rclone\n"
        (cache_tools / "rclone").write_bytes(valid_rclone)
        (cache_tools / "rclone").chmod(0o755)
        tampered_sg = cache_tools / "storageto"
        self._write_executable(
            tampered_sg,
            "#!/usr/bin/env bash\necho INERT_MARKER_STORAGETO_CACHE\n",
        )

        result = self._run_install(
            home_dir=cache_home,
            env_overrides={"TOOL_RCLONE_SHA256": sha256_bytes(valid_rclone)},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 verification failed", result.stderr)
        self.assertFalse(tampered_sg.exists())
        self.assertFalse((self.install_dir / "storageto").exists())

    def test_case_b_rejects_tampered_downloaded_rclone_archive(self) -> None:
        dl_home = self.tmp / "dl-home"
        dl_home.mkdir()
        self._create_rclone_zip(
            "rclone-v1.75.2-linux-amd64.zip",
            b"#!/usr/bin/env bash\necho INERT_MARKER_RCLONE_DL\n",
        )

        result = self._run_install(home_dir=dl_home)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 verification failed", result.stderr)
        self.assertFalse((dl_home / ".cache" / "tools" / "rclone").exists())
        self.assertFalse((self.install_dir / "rclone").exists())

    def test_case_b_rejects_tampered_downloaded_storageto_archive(self) -> None:
        dl_home = self.tmp / "dl-home-sg"
        cache_tools = dl_home / ".cache" / "tools"
        cache_tools.mkdir(parents=True)
        valid_rclone = b"#!/usr/bin/env bash\necho valid_rclone\n"
        (cache_tools / "rclone").write_bytes(valid_rclone)
        (cache_tools / "rclone").chmod(0o755)

        self._create_storageto_tar(
            "storageto-linux-amd64.tar.gz",
            b"#!/usr/bin/env bash\necho INERT_MARKER_STORAGETO_DL\n",
        )

        result = self._run_install(
            home_dir=dl_home,
            env_overrides={"TOOL_RCLONE_SHA256": sha256_bytes(valid_rclone)},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 verification failed", result.stderr)
        self.assertFalse((cache_tools / "storageto").exists())
        self.assertFalse((self.install_dir / "storageto").exists())

    def test_verified_download_and_warm_cache_restore_succeed(self) -> None:
        dl_home = self.tmp / "valid-home"
        dl_home.mkdir()

        rclone_bin = b"#!/usr/bin/env bash\necho verified_rclone\n"
        sg_bin = b"#!/usr/bin/env bash\necho verified_storageto\n"
        rclone_arch_sha = self._create_rclone_zip(
            "rclone-v9.9.9-linux-arm64.zip", rclone_bin
        )
        sg_arch_sha = self._create_storageto_tar(
            "storageto-linux-arm64.tar.gz", sg_bin
        )

        overrides = {
            "RUNNER_ARCH": "ARM64",
            "TOOL_RCLONE_VERSION": "v9.9.9",
            "TOOL_RCLONE_ARCHIVE_SHA256": rclone_arch_sha,
            "TOOL_RCLONE_SHA256": sha256_bytes(rclone_bin),
            "TOOL_STORAGETO_VERSION": "v9.9.9",
            "TOOL_STORAGETO_ARCHIVE_SHA256": sg_arch_sha,
            "TOOL_STORAGETO_SHA256": sha256_bytes(sg_bin),
        }

        # Cold cache: downloads, verifies archives and binaries, installs both.
        cold = self._run_install(home_dir=dl_home, env_overrides=overrides)
        self.assertEqual(cold.returncode, 0, msg=cold.stderr)
        self.assertEqual((self.install_dir / "rclone").read_bytes(), rclone_bin)
        self.assertEqual((self.install_dir / "storageto").read_bytes(), sg_bin)
        aria2c_calls = self.aria2c_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(aria2c_calls), 2)
        for call in aria2c_calls:
            self.assertIn("--connect-timeout=15", call)
            self.assertIn("--max-tries=5", call)
            self.assertIn("--retry-wait=5", call)
            self.assertIn("--timeout=60", call)

        # Warm cache: verifies cached binaries and reinstalls without aria2c.
        (self.install_dir / "rclone").unlink()
        (self.install_dir / "storageto").unlink()
        warm = self._run_install(home_dir=dl_home, env_overrides=overrides)
        self.assertEqual(warm.returncode, 0, msg=warm.stderr)
        self.assertEqual((self.install_dir / "rclone").read_bytes(), rclone_bin)
        self.assertEqual((self.install_dir / "storageto").read_bytes(), sg_bin)
        self.assertEqual(
            len(self.aria2c_log.read_text(encoding="utf-8").splitlines()), 2
        )

    def test_fails_closed_on_unpinned_version_or_bad_arch(self) -> None:
        empty_home = self.tmp / "unpinned-home"
        empty_home.mkdir()

        unpinned_rclone = self._run_install(
            home_dir=empty_home,
            env_overrides={"TOOL_RCLONE_VERSION": "v9.9.9"},
        )
        self.assertNotEqual(unpinned_rclone.returncode, 0)
        self.assertIn(
            "Missing or invalid SHA-256 digest", unpinned_rclone.stderr
        )

        unpinned_sg = self._run_install(
            home_dir=empty_home,
            env_overrides={"TOOL_STORAGETO_VERSION": "v9.9.9"},
        )
        self.assertNotEqual(unpinned_sg.returncode, 0)
        self.assertIn("Missing or invalid SHA-256 digest", unpinned_sg.stderr)

        bad_arch = self._run_install(
            home_dir=empty_home,
            env_overrides={"RUNNER_ARCH": "MIPS"},
        )
        self.assertNotEqual(bad_arch.returncode, 0)
        self.assertIn("Unsupported runner arch", bad_arch.stderr)

    def test_resolve_digests_step_outputs_pinned_prefixes(self) -> None:
        for arch, expected_rclone, expected_sg in [
            ("X64", "ed7ab1f17876", "80690843cfdc"),
            ("ARM64", "5aa85195f836", "7df80bee146c"),
        ]:
            gh_out = self.tmp / f"github-output-{arch}"
            env = os.environ.copy()
            env.update(
                {
                    "GITHUB_OUTPUT": str(gh_out),
                    "TOOL_RCLONE_VERSION": "v1.75.2",
                    "TOOL_STORAGETO_VERSION": "v0.5.0",
                    "INSTALL_STORAGETO": "true",
                    "RUNNER_ARCH": arch,
                }
            )
            res = subprocess.run(
                ["bash", str(self.resolve_script)],
                capture_output=True,
                check=False,
                env=env,
                text=True,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            out_text = gh_out.read_text(encoding="utf-8")
            self.assertIn(f"rclone-prefix={expected_rclone}\n", out_text)
            self.assertIn(f"storageto-prefix={expected_sg}\n", out_text)

        gh_out_no_sg = self.tmp / "github-output-no-sg"
        env = os.environ.copy()
        env.update(
            {
                "GITHUB_OUTPUT": str(gh_out_no_sg),
                "TOOL_RCLONE_VERSION": "v1.75.2",
                "TOOL_STORAGETO_VERSION": "v0.5.0",
                "INSTALL_STORAGETO": "false",
                "RUNNER_ARCH": "X64",
            }
        )
        res = subprocess.run(
            ["bash", str(self.resolve_script)],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn(
            "storageto-prefix=none\n", gh_out_no_sg.read_text(encoding="utf-8")
        )

    def test_action_structure_cache_key_and_resumable_attempt(self) -> None:
        setup_text = SETUP_TOOLS_YML.read_text(encoding="utf-8")
        self.assertIn("steps.digests.outputs.rclone-prefix", setup_text)
        self.assertIn("steps.digests.outputs.storageto-prefix", setup_text)
        self.assertIn("sha256sum --check", setup_text)

        attempt_text = RESUMABLE_ATTEMPT_YML.read_text(encoding="utf-8")
        self.assertNotIn('sudo cp "${HOME}/.cache/tools/', attempt_text)
        self.assertNotIn("/mnt/btrfs/usr/local", attempt_text)
        self.assertNotIn("Reinstall Verified Tools", attempt_text)
        self.assertEqual(
            attempt_text.count("uses: ./.github/actions/setup-tools"), 1
        )
        self.assertRegex(
            attempt_text,
            r"uses:\s*\./\.github/actions/setup-tools\s*\n"
            r"\s*with:\s*\n"
            r'\s*storageto:\s*"false"',
        )

    def test_lib_build_and_image_scripts_scope_criu_and_storageto(
        self,
    ) -> None:
        lib_build_text = (REPO_ROOT / "lib" / "build.sh").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"required_commands\+=\((.*?)\)",
            lib_build_text,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match, "lib/build.sh required_commands not found")
        shared_cmds = re.findall(r'"([^"]+)"', match.group(1))
        self.assertNotIn("criu", shared_cmds)
        self.assertNotIn("storageto", shared_cmds)
        self.assertEqual(shared_cmds, sorted(shared_cmds))

        image_targets = ("gce", "install", "oci", "ps4")
        for target in image_targets:
            script = REPO_ROOT / "bin" / f"build-{target}.sh"
            script_text = script.read_text(encoding="utf-8")
            script_match = re.search(
                r"required_commands=\((.*?)\)",
                script_text,
                flags=re.DOTALL,
            )
            self.assertIsNotNone(
                script_match, f"{script.name} required_commands not found"
            )
            script_cmds = re.findall(r'"([^"]+)"', script_match.group(1))
            self.assertIn("storageto", script_cmds, msg=script.name)
            self.assertEqual(script_cmds, sorted(script_cmds), msg=script.name)

            workflow = (
                REPO_ROOT / ".github" / "workflows" / f"build-{target}.yml"
            )
            wf_text = workflow.read_text(encoding="utf-8")
            self.assertNotRegex(
                wf_text, r"^\s*criu\s*$", msg=f"{workflow.name} installs criu"
            )


if __name__ == "__main__":
    unittest.main()
