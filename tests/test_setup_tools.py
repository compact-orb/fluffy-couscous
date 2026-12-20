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

    def test_command_ownership_across_bin_and_lib_facades(self) -> None:
        bash_builtins = {
            ":", ".", "[", "[[", "]]", "!", "alias", "bg", "bind", "break",
            "builtin", "caller", "case", "cd", "command", "compgen",
            "complete", "compopt", "continue", "coproc", "declare", "dirs",
            "disown", "echo", "enable", "eval", "exec", "exit", "export",
            "false", "fc", "fg", "getopts", "hash", "help", "history", "jobs",
            "kill", "let", "local", "logout", "mapfile", "popd", "printf",
            "pushd", "pwd", "read", "readarray", "readonly", "return", "set",
            "shift", "shopt", "source", "suspend", "test", "time", "times",
            "trap", "true", "type", "typeset", "ulimit", "umask", "unalias",
            "unset", "wait", "if", "then", "else", "elif", "fi", "for",
            "while", "until", "do", "done", "in", "esac", "select",
            "function", "{", "}", "((", "))",
        }
        func_names: set[str] = set()
        for path in [
            *(REPO_ROOT / "lib").rglob("*.sh"),
            *(REPO_ROOT / "bin").glob("*.sh"),
        ]:
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(
                r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*\{", text, re.M
            ):
                func_names.add(match.group(1))

        def strip_heredocs_and_cases(src: str) -> str:
            out: list[str] = []
            heredoc_end: str | None = None
            case_depth = 0
            for line in src.splitlines():
                if heredoc_end is not None:
                    if line.strip() == heredoc_end:
                        heredoc_end = None
                    continue
                stripped = line.lstrip()
                if stripped.startswith("#"):
                    out.append(line)
                    continue
                hmatch = re.search(
                    r"(?<!<)<<(?!<)-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?",
                    line,
                )
                if hmatch:
                    heredoc_end = hmatch.group(1)
                    out.append(line[: hmatch.start()])
                    continue
                if re.match(r"^case\b", stripped):
                    case_depth += 1
                    out.append(line)
                    continue
                if re.match(r"^esac\b", stripped):
                    case_depth = max(0, case_depth - 1)
                    out.append(line)
                    continue
                if case_depth > 0:
                    cm = re.match(
                        r'^(\s*)([A-Za-z0-9_.*?"\'|/:-]+)\)(.*)$', line
                    )
                    if cm and "(" not in cm.group(2):
                        out.append(cm.group(1) + cm.group(3))
                        continue
                out.append(line)
            return "\n".join(out)

        def tokenize_cmds(src: str) -> list[list[str]]:
            cleaned = re.sub(r"\\\n", " ", strip_heredocs_and_cases(src))
            cmds: list[list[str]] = []
            cur: list[str] = []
            i, n = 0, len(cleaned)

            def flush() -> None:
                nonlocal cur
                if cur:
                    cmds.append(cur)
                    cur = []

            def scan_subst(pos: int) -> int:
                depth, start, j = 1, pos + 1, pos + 1
                in_sq = in_dq = False
                while j < n and depth > 0:
                    ch = cleaned[j]
                    if in_sq:
                        if ch == "'":
                            in_sq = False
                    elif in_dq:
                        if ch == "\\" and j + 1 < n:
                            j += 1
                        elif ch == '"':
                            in_dq = False
                        elif ch == "$" and cleaned[j : j + 2] == "$(":
                            if cleaned[j : j + 3] == "$((":
                                j += 2
                            else:
                                j = scan_subst(j + 1)
                                continue
                    else:
                        if ch == "\\" and j + 1 < n:
                            j += 1
                        elif ch == "'":
                            in_sq = True
                        elif ch == '"':
                            in_dq = True
                        elif ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                    j += 1
                cmds.extend(tokenize_cmds(cleaned[start : j - 1]))
                return j

            def skip_parens(pos: int) -> int:
                depth, j = 1, pos + 1
                in_sq = in_dq = False
                while j < n and depth > 0:
                    ch = cleaned[j]
                    if in_sq:
                        if ch == "'":
                            in_sq = False
                    elif in_dq:
                        if ch == "\\" and j + 1 < n:
                            j += 1
                        elif ch == '"':
                            in_dq = False
                        elif ch == "$" and cleaned[j : j + 2] == "$(":
                            if cleaned[j : j + 3] == "$((":
                                j += 2
                            else:
                                j = scan_subst(j + 1)
                                continue
                    else:
                        if ch == "\\" and j + 1 < n:
                            j += 1
                        elif ch == "'":
                            in_sq = True
                        elif ch == '"':
                            in_dq = True
                        elif ch == "$" and cleaned[j : j + 2] == "$(":
                            if cleaned[j : j + 3] == "$((":
                                j += 2
                            else:
                                j = scan_subst(j + 1)
                                continue
                        elif ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                    j += 1
                return j

            while i < n:
                ch = cleaned[i]
                if ch in " \t":
                    i += 1
                    continue
                if ch == "#":
                    while i < n and cleaned[i] != "\n":
                        i += 1
                    continue
                if ch in "\n;|":
                    flush()
                    i += 2 if cleaned[i : i + 2] == "||" else 1
                    continue
                if ch == "&":
                    if cleaned[i : i + 2] == "&&":
                        flush()
                        i += 2
                    elif cleaned[i : i + 2] == "&>":
                        i += 2
                    else:
                        flush()
                        i += 1
                    continue
                if ch in "{}":
                    flush()
                    i += 1
                    continue
                if cleaned[i : i + 2] == "((":
                    flush()
                    end = cleaned.find("))", i + 2)
                    if end == -1:
                        break
                    for m in re.finditer(r"\$\(", cleaned[i + 2 : end]):
                        scan_subst(i + 2 + m.start() + 1)
                    i = end + 2
                    continue
                if cleaned[i : i + 2] == "[[":
                    flush()
                    j = i + 2
                    while j < n - 1:
                        if cleaned[j] == "\\" and j + 1 < n:
                            j += 2
                            continue
                        if cleaned[j : j + 2] == "$(":
                            j = scan_subst(j + 1)
                            continue
                        if cleaned[j : j + 2] == "]]":
                            j += 2
                            break
                        j += 1
                    i = j
                    continue
                if ch in "()":
                    flush()
                    i += 1
                    continue
                if ch in "<>":
                    if i + 1 < n and cleaned[i + 1] == "(":
                        i = scan_subst(i + 1)
                        continue
                    while i < n and cleaned[i] in "<>&0123456789-":
                        i += 1
                    while i < n and cleaned[i] in " \t":
                        i += 1
                    if i + 1 < n and cleaned[i] in "<>" and (
                        cleaned[i + 1] == "("
                    ):
                        i = scan_subst(i + 1)
                        continue
                    while i < n and cleaned[i] not in " \t\n;|&()":
                        if cleaned[i] == "'":
                            end = cleaned.find("'", i + 1)
                            i = n if end == -1 else end + 1
                        elif cleaned[i] == '"':
                            i += 1
                            while i < n and cleaned[i] != '"':
                                if cleaned[i] == "\\" and i + 1 < n:
                                    i += 2
                                elif cleaned[i : i + 2] == "$(":
                                    i = scan_subst(i + 1)
                                else:
                                    i += 1
                            i += 1
                        else:
                            i += 1
                    continue
                parts: list[str] = []
                while i < n and cleaned[i] not in " \t\n;|&()<>":
                    c = cleaned[i]
                    if c == "\\" and i + 1 < n:
                        parts.append(cleaned[i + 1])
                        i += 2
                    elif c == "'":
                        end = cleaned.find("'", i + 1)
                        if end == -1:
                            i = n
                            break
                        parts.append(cleaned[i : end + 1])
                        i = end + 1
                    elif c == '"':
                        i += 1
                        dq: list[str] = []
                        while i < n and cleaned[i] != '"':
                            if cleaned[i] == "\\" and i + 1 < n:
                                dq.append(cleaned[i + 1])
                                i += 2
                            elif cleaned[i : i + 2] == "$(":
                                if cleaned[i : i + 3] == "$((":
                                    i += 2
                                else:
                                    i = scan_subst(i + 1)
                            else:
                                dq.append(cleaned[i])
                                i += 1
                        parts.append('"' + "".join(dq) + '"')
                        i += 1
                    elif cleaned[i : i + 2] == "$(":
                        if cleaned[i : i + 3] == "$((":
                            end = cleaned.find("))", i + 3)
                            i = n if end == -1 else end + 2
                        else:
                            i = scan_subst(i + 1)
                        parts.append("$()")
                    else:
                        parts.append(c)
                        i += 1
                word = "".join(parts)
                if i < n and cleaned[i] == "(" and (
                    word.endswith("=") or word.endswith("+=")
                ):
                    arr_start = i + 1
                    i = skip_parens(i)
                    if cleaned[arr_start : i - 1].strip().startswith("env "):
                        cmds.append(["env"])
                    continue
                if cleaned[i : i + 2] == "()":
                    flush()
                    i += 2
                    continue
                if word in {
                    "then", "do", "else", "elif", "fi", "done", "esac",
                    "if", "while", "until", "!",
                }:
                    flush()
                    continue
                if word:
                    cur.append(word)
            flush()
            return cmds

        def invoked_host_cmds(src: str) -> set[str]:
            found: set[str] = set()
            cmd_re = re.compile(r"^[a-z][a-z0-9_.-]*$")
            for tokens in tokenize_cmds(src):
                idx = 0
                while idx < len(tokens) and re.match(
                    r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]
                ):
                    idx += 1
                while idx < len(tokens):
                    tok = tokens[idx].strip('"')
                    if tok == "exec":
                        idx += 1
                        continue
                    if tok == "setsid":
                        found.add("setsid")
                        idx += 1
                        continue
                    if tok == "command":
                        break
                    if tok in {"unshare", "${unshare_bin}"}:
                        found.add("unshare")
                        idx += 1
                        while idx < len(tokens):
                            t = tokens[idx].strip('"')
                            if t == "--propagation":
                                idx += 2
                            elif t.startswith("-"):
                                idx += 1
                            else:
                                break
                        continue
                    if tok == "env":
                        found.add("env")
                        idx += 1
                        while idx < len(tokens):
                            t = tokens[idx].strip('"')
                            if t == "${unshare_bin}":
                                break
                            if t.startswith("-") or "=" in t or (
                                t.startswith("${")
                            ):
                                idx += 1
                            else:
                                break
                        continue
                    if tok == "write_and_sign_stream":
                        if idx + 3 < len(tokens):
                            prod = tokens[idx + 3].strip('"')
                            if cmd_re.match(prod) and prod not in (
                                bash_builtins | func_names
                            ):
                                found.add(prod)
                        break
                    if tok == "run_fifo_signing_pipeline":
                        if "--" in tokens[idx + 1 :]:
                            last_dd = (
                                len(tokens) - 1 - tokens[::-1].index("--")
                            )
                            if last_dd + 1 < len(tokens):
                                prod = tokens[last_dd + 1].strip('"')
                                if cmd_re.match(prod) and prod not in (
                                    bash_builtins | func_names
                                ):
                                    found.add(prod)
                        break
                    if tok == "find":
                        found.add("find")
                        for j in range(idx + 1, len(tokens) - 1):
                            if tokens[j] == "-exec":
                                ec = tokens[j + 1].strip('"')
                                if cmd_re.match(ec) and ec not in (
                                    bash_builtins | func_names
                                ):
                                    found.add(ec)
                        break
                    if tok == "tar":
                        found.add("tar")
                        for t in tokens[idx + 1 :]:
                            cm = re.match(
                                r"^--use-compress-program="
                                r'"?([a-z][a-z0-9_.-]*)',
                                t,
                            )
                            if cm:
                                found.add(cm.group(1))
                        break
                    if tok == "${env_cmd[@]}" and idx + 1 < len(tokens):
                        idx += 1
                        continue
                    if cmd_re.match(tok) and tok not in (
                        bash_builtins | func_names
                    ):
                        found.add(tok)
                    break
            for m in re.finditer(
                r"unshare\b[^\n]*?/bin/bash -c '([^']*)'", src, re.S
            ):
                found.update(invoked_host_cmds(m.group(1)))
            return found

        def parse_declared_blocks(
            src: str,
        ) -> tuple[list[list[str]], set[str]]:
            blocks: list[list[str]] = []
            annotated: set[str] = set()
            for m in re.finditer(r"required_commands\+?=\((.*?)\)", src, re.S):
                block: list[str] = []
                for line in m.group(1).splitlines():
                    cm = re.search(r'"([^"]+)"', line)
                    if cm:
                        cmd = cm.group(1)
                        block.append(cmd)
                        if "# Required by" in line:
                            annotated.add(cmd)
                blocks.append(block)
            return blocks, annotated

        # 1. Verify all bin/*.sh entrypoints that declare required_commands.
        for script in sorted((REPO_ROOT / "bin").glob("*.sh")):
            if script.name == "sync-overlay.sh":
                continue
            with self.subTest(script=script.name):
                src = script.read_text(encoding="utf-8")
                blocks, annotated = parse_declared_blocks(src)
                self.assertTrue(
                    blocks, f"{script.name} missing required_commands"
                )
                declared: set[str] = set()
                for block in blocks:
                    self.assertEqual(
                        block, sorted(set(block)), msg=script.name
                    )
                    declared.update(block)
                invoked = invoked_host_cmds(src)
                stale = sorted(declared - invoked - annotated)
                missing = sorted(invoked - declared)
                self.assertEqual(
                    stale, [], msg=f"{script.name} stale commands: {stale}"
                )
                self.assertEqual(
                    missing,
                    [],
                    msg=f"{script.name} missing commands: {missing}",
                )

        # 2. Verify all build facades and their loaded domain modules.
        facade_modules = {
            "lib/build.sh": (
                "logs.sh",
                "keys.sh",
                "stages.sh",
                "binpkgs.sh",
                "criu.sh",
                "lifecycle.sh",
            ),
            "lib/storageto.sh": ("storageto.sh",),
            "lib/image.sh": ("image.sh",),
            "lib/cloud-image.sh": ("cloud-image.sh",),
        }
        for rel, modules in facade_modules.items():
            with self.subTest(facade=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                blocks, annotated = parse_declared_blocks(src)
                self.assertEqual(len(blocks), 1, msg=rel)
                self.assertEqual(
                    blocks[0], sorted(set(blocks[0])), msg=rel
                )
                declared = set(blocks[0])
                invoked = invoked_host_cmds(src)
                for mod in modules:
                    mod_src = (REPO_ROOT / "lib" / "build" / mod).read_text(
                        encoding="utf-8"
                    )
                    invoked |= invoked_host_cmds(mod_src)
                if rel == "lib/build.sh":
                    self.assertNotIn("criu", declared)
                    self.assertNotIn("storageto", declared)
                    invoked.discard("criu")
                stale = sorted(declared - invoked - annotated)
                missing = sorted(invoked - declared)
                self.assertEqual(
                    stale, [], msg=f"{rel} stale commands: {stale}"
                )
                self.assertEqual(
                    missing, [], msg=f"{rel} missing commands: {missing}"
                )

        # 3. Verify conditional criu helper consolidation and minimal runners.
        for rel in ("bin/bootstrap.sh", "lib/build/lifecycle.sh"):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("register_criu_required_command", src, msg=rel)
            self.assertNotIn('required_commands+=("criu")', src, msg=rel)

        ps4_src = (REPO_ROOT / "bin" / "build-ps4.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("lib/image.sh", ps4_src)
        self.assertIn("lib/storageto.sh", ps4_src)
        self.assertNotIn("lib/cloud-image.sh", ps4_src)

        for target in ("gce", "install", "oci", "ps4"):
            workflow = (
                REPO_ROOT / ".github" / "workflows" / f"build-{target}.yml"
            )
            wf_text = workflow.read_text(encoding="utf-8")
            self.assertNotRegex(
                wf_text, r"^\s*criu\s*$", msg=f"{workflow.name} installs criu"
            )
        ps4_wf = (
            REPO_ROOT / ".github" / "workflows" / "build-ps4.yml"
        ).read_text(encoding="utf-8")
        self.assertNotRegex(
            ps4_wf,
            r"^\s*dosfstools\s*$",
            msg="build-ps4.yml installs dosfstools",
        )


if __name__ == "__main__":
    unittest.main()
