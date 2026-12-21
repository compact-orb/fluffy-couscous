"""Shared stdlib-only test harness helpers for offline Python unit tests."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import unittest
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_SH = REPO_ROOT / "lib" / "common.sh"
BUILD_SH = REPO_ROOT / "lib" / "build.sh"


class GpgKeypair(NamedTuple):
    """Generated ephemeral GPG key metadata and exported material."""

    fpr: str
    pub_file: Path
    secret_key: str | None = None


def run_bash(
    script: str,
    *,
    strict: bool = True,
    args: list[str] | None = None,
    mock_bin: Path | None = None,
    fake_home: Path | None = None,
    tmpdir: Path | None = None,
    strip_gnupghome: bool = False,
    extra_env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a Bash script with optional strict mode and env overrides."""
    env = os.environ.copy()
    if fake_home is not None:
        env["HOME"] = str(fake_home)
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
    if mock_bin is not None:
        env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
    if strip_gnupghome:
        env.pop("GNUPGHOME", None)
    if extra_env:
        env.update(extra_env)

    cmd = ["bash"]
    if strict:
        cmd.extend(["-euo", "pipefail"])
    cmd.extend(["-c", script])
    if args:
        cmd.extend(["test-runner", *args])

    return subprocess.run(
        cmd,
        capture_output=True,
        check=False,
        env=env,
        text=True,
        timeout=timeout,
    )


def write_mock_executable(
    mock_bin: Path,
    name: str,
    body: str,
    *,
    strict: bool = True,
) -> Path:
    """Write an executable Bash stub (0o755) into mock_bin."""
    path = mock_bin / name
    header = "#!/usr/bin/env bash\n"
    if strict:
        header += "set -euo pipefail\n"
    path.write_text(f"{header}{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def stub_missing_common_commands(
    mock_bin: Path,
    *,
    extra: tuple[str, ...] = (),
) -> None:
    """Create no-op stubs in mock_bin for missing lib/common.sh commands."""
    src = COMMON_SH.read_text(encoding="utf-8")
    match = re.search(r"required_commands\+=\((.*?)\)", src, flags=re.DOTALL)
    cmds = set(re.findall(r'"([^"]+)"', match.group(1))) if match else set()
    cmds.update(extra)
    for cmd in sorted(cmds):
        if (mock_bin / cmd).exists() or shutil.which(cmd) is not None:
            continue
        write_mock_executable(mock_bin, cmd, "exit 0", strict=False)


def prepare_isolated_workdir(root: Path) -> tuple[Path, Path, Path]:
    """Create an isolated WORK_DIR so BUILD_DIR stays inside root."""
    work_dir = root / "work"
    lib_dir = work_dir / "lib"
    shutil.copytree(REPO_ROOT / "lib", lib_dir)
    common_copy = lib_dir / "common.sh"
    build_copy = lib_dir / "build.sh"
    for subdir in ("config", "keys", "portage"):
        os.symlink(REPO_ROOT / subdir, work_dir / subdir)
    return work_dir / "build", common_copy, build_copy


def bash_prelude(
    *,
    common_sh: Path | None = COMMON_SH,
    build_sh: Path | None = None,
    include_build: bool = False,
    strict: bool = False,
    ifs: bool = False,
    pre_source: str = "",
) -> str:
    """Return a Bash prelude with required_commands=() and library sources."""
    lines: list[str] = []
    if strict:
        lines.append("set -euo pipefail")
    if ifs:
        lines.append("IFS=$'\\n\\t'")
    lines.append("required_commands=()")
    if pre_source:
        lines.append(pre_source.strip("\n"))
    if common_sh is not None:
        lines.append(f'source "{common_sh}"')
    resolved_build = build_sh if build_sh is not None else (
        BUILD_SH if include_build else None
    )
    if resolved_build is not None:
        lines.append(f'source "{resolved_build}"')
    return "\n".join(lines) + "\n"


def base_s3_prelude(
    common_sh: Path, build_sh: Path, *, extra_pre_source: str = ""
) -> str:
    """Return common strict-mode bash prelude sourcing isolated libraries."""
    pre = (
        'S3_ACCESS_KEY_ID="test-key"\n'
        'S3_BUCKET_NAME="test-bucket"\n'
        'S3_ENDPOINT="https://s3.example.invalid"\n'
        'S3_REGION="us-east-1"\n'
        'S3_RO_SECRET_ACCESS_KEY="test-secret"'
    )
    if extra_pre_source:
        pre = f"{pre}\n{extra_pre_source.strip(chr(10))}"
    return bash_prelude(
        common_sh=common_sh,
        build_sh=build_sh,
        pre_source=pre,
    )


def assert_pid_exited(test_case: unittest.TestCase, pid: int) -> None:
    """Verify a process has terminated within a short grace period."""
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    test_case.fail(f"Process {pid} remained alive after cancellation")


def kill_gpg(gnupg_dir: Path) -> None:
    """Shut down GnuPG background daemons for gnupg_dir."""
    subprocess.run(
        ["gpgconf", "--homedir", str(gnupg_dir), "--kill", "all"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def generate_gpg_keypair(
    gnupg_dir: Path,
    uid: str,
    *,
    with_signing_subkey: bool = False,
    export_secret: bool = False,
    pub_path: Path | None = None,
    kill_agent: bool = False,
) -> GpgKeypair:
    """Generate a test GPG keypair in gnupg_dir and export its public key."""
    gnupg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = os.environ.copy()
    env["GNUPGHOME"] = str(gnupg_dir)
    base_cmd = ["gpg", "--batch", "--no-options"]
    try:
        algo = "ed25519" if with_signing_subkey else "default"
        usage = "cert" if with_signing_subkey else "default"
        subprocess.run(
            [
                *base_cmd,
                "--passphrase",
                "",
                "--quick-generate-key",
                uid,
                algo,
                usage,
                "never",
            ],
            check=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        colons = subprocess.run(
            [*base_cmd, "--list-keys", "--with-colons"],
            check=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout
        fpr = ""
        for line in colons.splitlines():
            if line.startswith("fpr:"):
                fpr = line.split(":")[9]
                break
        if not fpr:
            raise AssertionError("Failed to extract primary fingerprint")

        if with_signing_subkey:
            subprocess.run(
                [
                    *base_cmd,
                    "--passphrase",
                    "",
                    "--quick-add-key",
                    fpr,
                    "ed25519",
                    "sign",
                    "never",
                ],
                check=True,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        secret_key: str | None = None
        if export_secret:
            secret_key = subprocess.run(
                [*base_cmd, "--armor", "--export-secret-keys", fpr],
                check=True,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ).stdout

        pub_file = (
            pub_path
            if pub_path is not None
            else gnupg_dir.parent / f"{gnupg_dir.name}.asc"
        )
        pub_armored = subprocess.run(
            [*base_cmd, "--armor", "--export", fpr],
            check=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout
        pub_file.write_text(pub_armored, encoding="utf-8")
        return GpgKeypair(fpr=fpr, pub_file=pub_file, secret_key=secret_key)
    finally:
        if kill_agent:
            kill_gpg(gnupg_dir)
