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
SETUP_TOOLS_DIR = REPO_ROOT / ".github" / "actions" / "setup-tools"
SETUP_TOOLS_YML = SETUP_TOOLS_DIR / "action.yml"
DIGESTS_SH = SETUP_TOOLS_DIR / "digests.sh"
RESOLVE_DIGESTS_SH = SETUP_TOOLS_DIR / "resolve-digests.sh"
INSTALL_TOOLS_SH = SETUP_TOOLS_DIR / "install-tools.sh"
RESUMABLE_ATTEMPT_YML = (
    REPO_ROOT / ".github" / "actions" / "run-resumable-attempt" / "action.yml"
)

_BASH_BUILTINS = frozenset(
    {
        ":", ".", "[", "[[", "]]", "!", "alias", "bg", "bind", "break",
        "builtin", "caller", "case", "cd", "command", "compgen", "complete",
        "compopt", "continue", "coproc", "declare", "dirs", "disown", "echo",
        "enable", "eval", "exec", "exit", "export", "false", "fc", "fg",
        "getopts", "hash", "help", "history", "jobs", "kill", "let", "local",
        "logout", "mapfile", "popd", "printf", "pushd", "pwd", "read",
        "readarray", "readonly", "return", "set", "shift", "shopt", "source",
        "suspend", "test", "time", "times", "trap", "true", "type", "typeset",
        "ulimit", "umask", "unalias", "unset", "wait", "if", "then", "else",
        "elif", "fi", "for", "while", "until", "do", "done", "in", "esac",
        "select", "function", "{", "}", "((", "))",
    }
)
_FLOW_KEYWORDS = frozenset(
    {
        "then", "do", "else", "elif", "fi", "done", "esac",
        "if", "while", "until", "!",
    }
)
_CMD_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_FUNC_DEF_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*\{", re.M)
_HEREDOC_RE = re.compile(
    r"(?<!<)<<(?!<)-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?"
)
_CASE_LABEL_RE = re.compile(r'^(\s*)([A-Za-z0-9_.*?"\'|/:-]+)\)(.*)$')
_TAR_COMPRESS_RE = re.compile(
    r'^--use-compress-program="?([a-z][a-z0-9_.-]*)'
)
_FACADE_MODULES: dict[str, tuple[str, ...]] = {
    "lib/core.sh": (
        "common/logging.sh",
        "common/cli.sh",
        "common/validate.sh",
        "common/retry.sh",
    ),
    "lib/common.sh": (
        "common/fs.sh",
        "common/archive.sh",
        "common/resources.sh",
        "common/repos.sh",
        "common/gpg.sh",
        "common/s3.sh",
        "common/portage.sh",
        "common/chroot.sh",
        "common/ansible.sh",
        "common/target.sh",
    ),
    "lib/build.sh": (
        "build/logs.sh",
        "build/keys.sh",
        "build/stages.sh",
        "build/binpkgs-mount.sh",
        "build/binpkgs-upload.sh",
        "build/criu-timeout.sh",
        "build/criu.sh",
        "build/lifecycle.sh",
    ),
    "lib/storageto.sh": ("build/storageto.sh",),
    "lib/image.sh": ("build/image.sh",),
    "lib/cloud-image.sh": ("build/cloud-image.sh",),
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _collect_shell_func_names() -> set[str]:
    names: set[str] = set()
    paths = [
        *(REPO_ROOT / "lib").rglob("*.sh"),
        *(REPO_ROOT / "bin").glob("*.sh"),
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for match in _FUNC_DEF_RE.finditer(text):
            names.add(match.group(1))
    return names


def _strip_case_line(
    line: str, stripped: str, case_depth: int
) -> tuple[str, int]:
    if re.match(r"^case\b", stripped):
        return line, case_depth + 1
    if re.match(r"^esac\b", stripped):
        return line, max(0, case_depth - 1)
    if case_depth > 0:
        cm = _CASE_LABEL_RE.match(line)
        if cm and "(" not in cm.group(2):
            return cm.group(1) + cm.group(3), case_depth
    return line, case_depth


def _strip_heredocs_and_cases(src: str) -> str:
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
        hmatch = _HEREDOC_RE.search(line)
        if hmatch:
            heredoc_end = hmatch.group(1)
            out.append(line[: hmatch.start()])
            continue
        cleaned_line, case_depth = _strip_case_line(line, stripped, case_depth)
        out.append(cleaned_line)
    return "\n".join(out)


class _ShellTokenizer:
    def __init__(self, src: str) -> None:
        self.cleaned = re.sub(r"\\\n", " ", _strip_heredocs_and_cases(src))
        self.n = len(self.cleaned)
        self.i = 0
        self.cmds: list[list[str]] = []
        self.cur: list[str] = []

    def tokenize(self) -> list[list[str]]:
        while self.i < self.n:
            ch = self.cleaned[self.i]
            if ch in " \t":
                self.i += 1
            elif ch == "#":
                self._skip_comment()
            elif ch in "\n;|&{}()":
                self._consume_delimiter()
            elif self.cleaned[self.i : self.i + 2] == "[[":
                self._consume_double_bracket()
            elif ch in "<>":
                self._consume_redirection()
            else:
                self._handle_word(self._read_word())
        self._flush()
        return self.cmds

    def _flush(self) -> None:
        if self.cur:
            self.cmds.append(self.cur)
            self.cur = []

    def _skip_comment(self) -> None:
        while self.i < self.n and self.cleaned[self.i] != "\n":
            self.i += 1

    def _consume_delimiter(self) -> None:
        pair = self.cleaned[self.i : self.i + 2]
        if pair == "((":
            self._consume_arithmetic()
            return
        if pair == "&>":
            self.i += 2
            return
        self._flush()
        self.i += 2 if pair in ("||", "&&") else 1

    def _consume_arithmetic(self) -> None:
        self._flush()
        end = self.cleaned.find("))", self.i + 2)
        if end == -1:
            self.i = self.n
            return
        for match in re.finditer(r"\$\(", self.cleaned[self.i + 2 : end]):
            self._scan_balanced_parens(
                self.i + 2 + match.start() + 1, parse_inner=True
            )
        self.i = end + 2

    def _consume_double_bracket(self) -> None:
        self._flush()
        j = self.i + 2
        while j < self.n - 1:
            if self.cleaned[j] == "\\" and j + 1 < self.n:
                j += 2
            elif self.cleaned[j : j + 2] == "$(":
                j = self._scan_balanced_parens(j + 1, parse_inner=True)
            elif self.cleaned[j : j + 2] == "]]":
                j += 2
                break
            else:
                j += 1
        self.i = j

    def _consume_redirection(self) -> None:
        if self.i + 1 < self.n and self.cleaned[self.i + 1] == "(":
            self.i = self._scan_balanced_parens(self.i + 1, parse_inner=True)
            return
        while self.i < self.n and self.cleaned[self.i] in "<>&0123456789-":
            self.i += 1
        while self.i < self.n and self.cleaned[self.i] in " \t":
            self.i += 1
        if (
            self.i + 1 < self.n
            and self.cleaned[self.i] in "<>"
            and self.cleaned[self.i + 1] == "("
        ):
            self.i = self._scan_balanced_parens(self.i + 1, parse_inner=True)
            return
        self._skip_redir_word()

    def _skip_redir_word(self) -> None:
        while self.i < self.n and self.cleaned[self.i] not in " \t\n;|&()":
            ch = self.cleaned[self.i]
            if ch == "'":
                end = self.cleaned.find("'", self.i + 1)
                self.i = self.n if end == -1 else end + 1
            elif ch == '"':
                self._read_double_quoted()
            else:
                self.i += 1

    def _read_double_quoted(self) -> str:
        self.i += 1
        dq: list[str] = []
        while self.i < self.n and self.cleaned[self.i] != '"':
            if self.cleaned[self.i] == "\\" and self.i + 1 < self.n:
                dq.append(self.cleaned[self.i + 1])
                self.i += 2
            elif self.cleaned[self.i : self.i + 2] == "$(":
                self._consume_dollar_subst()
            else:
                dq.append(self.cleaned[self.i])
                self.i += 1
        self.i += 1
        return '"' + "".join(dq) + '"'

    def _consume_dollar_subst(self) -> None:
        if self.cleaned[self.i : self.i + 3] == "$((":
            end = self.cleaned.find("))", self.i + 3)
            self.i = self.n if end == -1 else end + 2
        else:
            self.i = self._scan_balanced_parens(self.i + 1, parse_inner=True)

    def _step_paren_in_dq(self, j: int) -> tuple[int, bool]:
        ch = self.cleaned[j]
        if ch == "\\" and j + 1 < self.n:
            return j + 2, True
        if ch == '"':
            return j + 1, False
        if self.cleaned[j : j + 2] == "$(":
            if self.cleaned[j : j + 3] == "$((":
                return j + 3, True
            return self._scan_balanced_parens(j + 1, parse_inner=True), True
        return j + 1, True

    def _step_paren_unquoted(
        self, j: int, depth: int, parse_inner: bool
    ) -> tuple[int, bool, bool, int]:
        ch = self.cleaned[j]
        if ch == "\\" and j + 1 < self.n:
            return j + 2, False, False, depth
        if ch == "'":
            return j + 1, True, False, depth
        if ch == '"':
            return j + 1, False, True, depth
        if not parse_inner and self.cleaned[j : j + 2] == "$(":
            if self.cleaned[j : j + 3] == "$((":
                return j + 3, False, False, depth
            next_j = self._scan_balanced_parens(j + 1, parse_inner=True)
            return next_j, False, False, depth
        if ch == "(":
            return j + 1, False, False, depth + 1
        if ch == ")":
            return j + 1, False, False, depth - 1
        return j + 1, False, False, depth

    def _scan_balanced_parens(self, pos: int, parse_inner: bool) -> int:
        depth, start, j = 1, pos + 1, pos + 1
        in_sq = in_dq = False
        while j < self.n and depth > 0:
            if in_sq:
                in_sq = self.cleaned[j] != "'"
                j += 1
            elif in_dq:
                j, in_dq = self._step_paren_in_dq(j)
            else:
                j, in_sq, in_dq, depth = self._step_paren_unquoted(
                    j, depth, parse_inner
                )
        if parse_inner:
            inner = self.cleaned[start : j - 1]
            self.cmds.extend(_ShellTokenizer(inner).tokenize())
        return j

    def _read_word(self) -> str:
        parts: list[str] = []
        while self.i < self.n and self.cleaned[self.i] not in " \t\n;|&()<>":
            ch = self.cleaned[self.i]
            if ch == "\\" and self.i + 1 < self.n:
                parts.append(self.cleaned[self.i + 1])
                self.i += 2
            elif ch == "'":
                end = self.cleaned.find("'", self.i + 1)
                if end == -1:
                    self.i = self.n
                    break
                parts.append(self.cleaned[self.i : end + 1])
                self.i = end + 1
            elif ch == '"':
                parts.append(self._read_double_quoted())
            elif self.cleaned[self.i : self.i + 2] == "$(":
                self._consume_dollar_subst()
                parts.append("$()")
            else:
                parts.append(ch)
                self.i += 1
        return "".join(parts)

    def _handle_word(self, word: str) -> None:
        if (
            self.i < self.n
            and self.cleaned[self.i] == "("
            and (word.endswith("=") or word.endswith("+="))
        ):
            arr_start = self.i + 1
            self.i = self._scan_balanced_parens(self.i, parse_inner=False)
            if self.cleaned[arr_start : self.i - 1].strip().startswith("env "):
                self.cmds.append(["env"])
            return
        if self.cleaned[self.i : self.i + 2] == "()":
            self._flush()
            self.i += 2
            return
        if word in _FLOW_KEYWORDS:
            self._flush()
            return
        if word:
            self.cur.append(word)


def _maybe_add_cmd(found: set[str], token: str, ignored: set[str]) -> None:
    if _CMD_RE.match(token) and token not in ignored:
        found.add(token)


def _skip_unshare_flags(tokens: list[str], idx: int) -> int:
    while idx < len(tokens):
        tok = tokens[idx].strip('"')
        if tok == "--propagation":
            idx += 2
        elif tok.startswith("-"):
            idx += 1
        else:
            break
    return idx


def _skip_env_flags(tokens: list[str], idx: int) -> int:
    while idx < len(tokens):
        tok = tokens[idx].strip('"')
        if tok == "${unshare_bin}":
            break
        if tok.startswith("-") or "=" in tok or tok.startswith("${"):
            idx += 1
        else:
            break
    return idx


def _extract_find_exec_cmds(
    tokens: list[str], idx: int, found: set[str], ignored: set[str]
) -> None:
    found.add("find")
    for pos in range(idx + 1, len(tokens) - 1):
        if tokens[pos] == "-exec":
            _maybe_add_cmd(found, tokens[pos + 1].strip('"'), ignored)


def _extract_tar_compress_cmds(
    tokens: list[str], idx: int, found: set[str]
) -> None:
    found.add("tar")
    for tok in tokens[idx + 1 :]:
        match = _TAR_COMPRESS_RE.match(tok)
        if match:
            found.add(match.group(1))


def _extract_pipeline_producer(
    tokens: list[str], idx: int, tok: str, found: set[str], ignored: set[str]
) -> None:
    if tok == "write_and_sign_stream":
        if idx + 3 < len(tokens):
            _maybe_add_cmd(found, tokens[idx + 3].strip('"'), ignored)
        return
    if "--" not in tokens[idx + 1 :]:
        return
    last_dd = len(tokens) - 1 - tokens[::-1].index("--")
    if last_dd + 1 < len(tokens):
        _maybe_add_cmd(found, tokens[last_dd + 1].strip('"'), ignored)


def _advance_wrapper_cmd(
    tokens: list[str], idx: int, tok: str, found: set[str]
) -> int | None:
    if tok == "exec":
        return idx + 1
    if tok == "setsid":
        found.add("setsid")
        return idx + 1
    if tok in {"unshare", "${unshare_bin}"}:
        found.add("unshare")
        return _skip_unshare_flags(tokens, idx + 1)
    if tok == "env":
        found.add("env")
        return _skip_env_flags(tokens, idx + 1)
    if tok == "${env_cmd[@]}" and idx + 1 < len(tokens):
        return idx + 1
    return None


def _extract_cmds_from_tokens(
    tokens: list[str], found: set[str], ignored: set[str]
) -> None:
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    while idx < len(tokens):
        tok = tokens[idx].strip('"')
        next_idx = _advance_wrapper_cmd(tokens, idx, tok, found)
        if next_idx is not None:
            idx = next_idx
            continue
        if tok == "command":
            return
        if tok in {"write_and_sign_stream", "run_fifo_signing_pipeline"}:
            _extract_pipeline_producer(tokens, idx, tok, found, ignored)
            return
        if tok == "find":
            _extract_find_exec_cmds(tokens, idx, found, ignored)
            return
        if tok == "tar":
            _extract_tar_compress_cmds(tokens, idx, found)
            return
        _maybe_add_cmd(found, tok, ignored)
        return


def _invoked_host_cmds(src: str, ignored: set[str]) -> set[str]:
    found: set[str] = set()
    for tokens in _ShellTokenizer(src).tokenize():
        _extract_cmds_from_tokens(tokens, found, ignored)
    for match in re.finditer(
        r"unshare\b[^\n]*?/bin/bash -c '([^']*)'", src, re.S
    ):
        found.update(_invoked_host_cmds(match.group(1), ignored))
    return found


def _parse_declared_blocks(src: str) -> tuple[list[list[str]], set[str]]:
    blocks: list[list[str]] = []
    annotated: set[str] = set()
    for match in re.finditer(
        r"^[ \t]*required_commands\+?=\((.*?)\)", src, re.M | re.S
    ):
        block: list[str] = []
        for line in match.group(1).splitlines():
            cm = re.search(r'"([^"]+)"', line)
            if cm:
                cmd = cm.group(1)
                block.append(cmd)
                if "# Required by" in line:
                    annotated.add(cmd)
        blocks.append(block)
    return blocks, annotated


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

        self.install_script = INSTALL_TOOLS_SH
        self.resolve_script = RESOLVE_DIGESTS_SH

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
            [str(self.install_script)],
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
        self.assertIn("ERROR: Unsupported runner arch: MIPS", bad_arch.stderr)

    def test_unset_runner_arch_reports_uname_machine_on_error(self) -> None:
        empty_home = self.tmp / "unset-arch-home"
        empty_home.mkdir()
        uname_dir = self.tmp / "uname-shim"
        uname_dir.mkdir()
        self._write_executable(
            uname_dir / "uname",
            "#!/usr/bin/env bash\nprintf 'riscv64\\n'\n",
        )
        base_env = os.environ.copy()
        base_env.pop("RUNNER_ARCH", None)
        base_env["PATH"] = (
            f"{uname_dir}:{self.shim_bin}:{base_env.get('PATH', '')}"
        )
        base_env["HOME"] = str(empty_home)
        base_env["TOOL_RCLONE_VERSION"] = "v1.75.2"
        base_env["TOOL_STORAGETO_VERSION"] = "v0.5.0"
        base_env["INSTALL_STORAGETO"] = "true"

        install_res = subprocess.run(
            [str(self.install_script)],
            capture_output=True,
            check=False,
            env=base_env,
            text=True,
        )
        self.assertNotEqual(install_res.returncode, 0)
        self.assertIn(
            "ERROR: Unsupported runner arch: riscv64", install_res.stderr
        )

        resolve_env = base_env.copy()
        resolve_env["GITHUB_OUTPUT"] = str(self.tmp / "gh-output-riscv64")
        resolve_res = subprocess.run(
            [str(self.resolve_script)],
            capture_output=True,
            check=False,
            env=resolve_env,
            text=True,
        )
        self.assertNotEqual(resolve_res.returncode, 0)
        self.assertIn(
            "ERROR: Unsupported runner arch: riscv64", resolve_res.stderr
        )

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
                [str(self.resolve_script)],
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
            [str(self.resolve_script)],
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
        self.assertIn(
            '"${{ github.action_path }}/resolve-digests.sh"', setup_text
        )
        self.assertIn(
            '"${{ github.action_path }}/install-tools.sh"', setup_text
        )
        for env_key in (
            "TOOL_RCLONE_VERSION",
            "TOOL_RCLONE_ARCHIVE_SHA256",
            "TOOL_RCLONE_SHA256",
            "TOOL_STORAGETO_VERSION",
            "TOOL_STORAGETO_ARCHIVE_SHA256",
            "TOOL_STORAGETO_SHA256",
            "INSTALL_STORAGETO",
            "RUNNER_ARCH",
        ):
            self.assertIn(f"{env_key}:", setup_text)

        install_text = INSTALL_TOOLS_SH.read_text(encoding="utf-8")
        resolve_text = RESOLVE_DIGESTS_SH.read_text(encoding="utf-8")
        digests_text = DIGESTS_SH.read_text(encoding="utf-8")
        self.assertIn("sha256sum --check", install_text)
        self.assertIn("resolve_tool_digests", resolve_text)
        self.assertIn("resolve_tool_digests", install_text)
        self.assertIn("rclone:v1.75.2:amd64)", digests_text)
        self.assertNotIn("ed7ab1f17876", setup_text)
        self.assertNotIn("ed7ab1f17876", resolve_text)
        self.assertNotIn("ed7ab1f17876", install_text)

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

    def _assert_command_ownership(
        self,
        label: str,
        declared: set[str],
        invoked: set[str],
        annotated: set[str],
    ) -> None:
        stale = sorted(declared - invoked - annotated)
        missing = sorted(invoked - declared)
        self.assertEqual(stale, [], msg=f"{label} stale commands: {stale}")
        self.assertEqual(
            missing, [], msg=f"{label} missing commands: {missing}"
        )

    def _check_bin_command_ownership(self, ignored: set[str]) -> None:
        for script in sorted((REPO_ROOT / "bin").glob("*.sh")):
            with self.subTest(script=script.name):
                src = script.read_text(encoding="utf-8")
                blocks, annotated = _parse_declared_blocks(src)
                self.assertTrue(
                    blocks, f"{script.name} missing required_commands"
                )
                declared: set[str] = set()
                for block in blocks:
                    self.assertEqual(
                        block, sorted(set(block)), msg=script.name
                    )
                    declared.update(block)
                self._assert_command_ownership(
                    script.name,
                    declared,
                    _invoked_host_cmds(src, ignored),
                    annotated,
                )

    def _check_facade_command_ownership(self, ignored: set[str]) -> None:
        for rel, modules in _FACADE_MODULES.items():
            with self.subTest(facade=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                blocks, annotated = _parse_declared_blocks(src)
                self.assertLessEqual(len(blocks), 1, msg=rel)
                declared: set[str] = set()
                if blocks:
                    self.assertEqual(
                        blocks[0], sorted(set(blocks[0])), msg=rel
                    )
                    declared = set(blocks[0])
                invoked = _invoked_host_cmds(src, ignored)
                for mod in modules:
                    mod_src = (REPO_ROOT / "lib" / mod).read_text(
                        encoding="utf-8"
                    )
                    invoked |= _invoked_host_cmds(mod_src, ignored)
                if rel == "lib/core.sh":
                    for forbidden in (
                        "btrfs",
                        "cryptsetup",
                        "losetup",
                        "mount",
                        "rclone",
                        "unshare",
                    ):
                        self.assertNotIn(forbidden, declared, msg=rel)
                if rel == "lib/common.sh":
                    self.assertNotIn("getuto", declared)
                    self.assertNotIn("setpriv", declared)
                    invoked.discard("getuto")
                    invoked.discard("setpriv")
                if rel == "lib/build.sh":
                    self.assertNotIn("criu", declared)
                    self.assertNotIn("storageto", declared)
                    invoked.discard("criu")
                self._assert_command_ownership(
                    rel, declared, invoked, annotated
                )

    def _check_criu_and_minimal_runners(self) -> None:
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

    def test_command_ownership_across_bin_and_lib_facades(self) -> None:
        ignored = set(_BASH_BUILTINS) | _collect_shell_func_names()
        self._check_bin_command_ownership(ignored)
        self._check_facade_command_ownership(ignored)
        self._check_criu_and_minimal_runners()


if __name__ == "__main__":
    unittest.main()
