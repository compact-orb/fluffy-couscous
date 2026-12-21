#!/usr/bin/env python3
"""Unit tests for scoped CRIU requirements and workaround hardening."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        REPO_ROOT,
        bash_prelude,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
    )


class TestScopedCriuRequirement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="scoped-criu-req-"))
        self.work_dir = self.tmp / "work"
        (self.work_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", self.work_dir / "lib")
        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.work_dir / "bin" / "bootstrap.sh",
        )
        for name in ("config", "keys", "portage"):
            os.symlink(REPO_ROOT / name, self.work_dir / name)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_init_stage_build_cmds(
        self,
        *,
        timeout: str = "",
        resume: str = "0",
        env_extra: dict[str, str] | None = None,
    ) -> list[str]:
        script = (
            bash_prelude(strict=True, include_build=True)
            + f"""
check_root() {{ :; }}
init_timeout_deadline() {{ :; }}
init_build_parallelism() {{ :; }}
prepare_stage_environment() {{ :; }}
check_required_commands() {{
    printf '%s\\n' "${{required_commands[@]}}"
}}
init_stage_build 0 "{timeout}" "" "gentoo:default/linux/amd64/23.0" \\
    "{resume}" ""
"""
        )
        env = os.environ.copy()
        env.pop("CHROOT_TIMEOUT", None)
        env.pop("CRIU_DIR", None)
        if env_extra:
            env.update(env_extra)
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        return [line for line in res.stdout.splitlines() if line]

    def _run_bootstrap_cmds(
        self,
        extra_args: list[str] | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> list[str]:
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = """
check_root() { :; }
check_required_commands() {
    printf '%s\\n' "${required_commands[@]}"
    exit 0
}
"""
        (self.work_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )
        cmd = [
            "bash",
            str(self.work_dir / "bin" / "bootstrap.sh"),
            "--profile",
            "automatic-journey:amd64/server",
        ]
        if extra_args:
            cmd.extend(extra_args)
        env = os.environ.copy()
        env.pop("CHROOT_TIMEOUT", None)
        env.pop("CRIU_DIR", None)
        if env_extra:
            env.update(env_extra)
        res = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        return [line for line in res.stdout.splitlines() if line]

    def test_init_stage_build_requires_criu_only_when_enabled(self) -> None:
        base_cmds = self._run_init_stage_build_cmds()
        self.assertNotIn("criu", base_cmds)
        self.assertNotIn("storageto", base_cmds)

        self.assertIn(
            "criu", self._run_init_stage_build_cmds(timeout="30m")
        )
        self.assertIn(
            "criu", self._run_init_stage_build_cmds(resume="1")
        )
        self.assertIn(
            "criu",
            self._run_init_stage_build_cmds(
                env_extra={"CHROOT_TIMEOUT": "10m"}
            ),
        )
        self.assertIn(
            "criu",
            self._run_init_stage_build_cmds(
                env_extra={"CRIU_DIR": str(self.tmp / "criu")}
            ),
        )

    def test_bootstrap_requires_criu_only_when_enabled(self) -> None:
        base_cmds = self._run_bootstrap_cmds()
        self.assertNotIn("criu", base_cmds)
        self.assertNotIn("storageto", base_cmds)

        self.assertIn(
            "criu", self._run_bootstrap_cmds(extra_args=["--timeout", "30m"])
        )
        self.assertIn(
            "criu", self._run_bootstrap_cmds(extra_args=["--resume"])
        )
        self.assertIn(
            "criu",
            self._run_bootstrap_cmds(env_extra={"CHROOT_TIMEOUT": "10m"}),
        )
        self.assertIn(
            "criu",
            self._run_bootstrap_cmds(
                env_extra={"CRIU_DIR": str(self.tmp / "criu")}
            ),
        )


class TestWorkaroundHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fluffy-workaround-test-"))
        self.seed_dir = self.tmp / "seed"
        self.seed_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_direct_execution_fails_without_log_error(self) -> None:
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "lib" / "workaround.sh")],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("ERROR:", res.stderr)
        self.assertIn("must be sourced", res.stderr)
        self.assertNotIn("command not found", res.stderr)

    def test_missing_required_globals_fail_with_and_without_log_error(
        self,
    ) -> None:
        base_vars = {
            "SEED_DIR": str(self.seed_dir),
            "PROFILE": "automatic-journey:amd64/x86-64-v3/gnome",
            "make_jobs": "4",
            "emerge_jobs": "4",
            "cpus": "4",
        }
        for missing in base_vars:
            for source_common in (False, True):
                with self.subTest(missing=missing, common=source_common):
                    assignments = "\n".join(
                        f'{k}="{v}"'
                        for k, v in base_vars.items()
                        if k != missing
                    )
                    header = (
                        f'source "{REPO_ROOT}/lib/common.sh"\n'
                        if source_common
                        else ""
                    )
                    script = (
                        "set -euo pipefail\n"
                        f"{header}"
                        f"{assignments}\n"
                        f'source "{REPO_ROOT}/lib/workaround.sh"\n'
                    )
                    res = subprocess.run(
                        ["bash", "-c", script],
                        capture_output=True,
                        check=False,
                        text=True,
                    )
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("ERROR:", res.stderr)
                    self.assertNotIn("command not found", res.stderr)

    def test_uses_chroot_create_file_and_handles_extra_packages(self) -> None:
        cases = [
            ("default_aria2", None, "net-misc/aria2", True),
            ("empty_skips_extra", "", "net-misc/aria2", False),
            (
                "custom_override",
                "app-misc/foo net-misc/bar",
                "app-misc/foo net-misc/bar",
                True,
            ),
        ]
        for label, extra_val, needle, expect_present in cases:
            with self.subTest(case=label):
                seed = self.tmp / f"seed-{label}"
                seed.mkdir()
                cmds_log = self.tmp / f"cmds-{label}.log"
                extra_line = (
                    f'WORKAROUND_EXTRA_PACKAGES="{extra_val}"\n'
                    if extra_val is not None
                    else "unset WORKAROUND_EXTRA_PACKAGES\n"
                )
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
SEED_DIR="{seed}"
PROFILE="automatic-journey:arm64/armv8.2-a/gnome"
make_jobs=4
emerge_jobs=4
cpus=4
{extra_line}
chroot_run() {{
    printf '%s\\n' "$2" >> "{cmds_log}"
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{ :; }}
install_secureboot_keys() {{ :; }}
source "{REPO_ROOT}/lib/workaround.sh"
"""
                res = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                pkg_use = seed / "etc" / "portage" / "package.use"
                self.assertEqual(
                    (pkg_use / "clang-common").read_text(encoding="utf-8"),
                    "llvm-core/clang-common default-lld\n",
                )
                self.assertEqual(
                    (pkg_use / "clang-runtime").read_text(encoding="utf-8"),
                    "llvm-runtimes/clang-runtime default-lld polly\n",
                )
                logged = cmds_log.read_text(encoding="utf-8")
                if expect_present:
                    self.assertIn(needle, logged)
                else:
                    self.assertNotIn(needle, logged)

    def test_rejects_invalid_workaround_extra_packages(self) -> None:
        cmds_log = self.tmp / "invalid-extra-cmds.log"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
SEED_DIR="{self.seed_dir}"
PROFILE="automatic-journey:arm64/armv8.2-a/gnome"
make_jobs=4
emerge_jobs=4
cpus=4
WORKAROUND_EXTRA_PACKAGES="net-misc/aria2; echo pwned"
chroot_run() {{
    printf '%s\\n' "$2" >> "{cmds_log}"
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{ :; }}
install_secureboot_keys() {{ :; }}
source "{REPO_ROOT}/lib/workaround.sh"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Invalid WORKAROUND_EXTRA_PACKAGES", res.stderr)
        self.assertFalse(cmds_log.exists())

    def test_llvm_major_and_bin_dir_validation(self) -> None:
        # Extract the amd64/x86 symlink chroot script from workaround.sh via
        # a stubbed chroot_run and execute it with mocked clang output.
        cases = [
            ("non_numeric_version", "bad.version", False, 1, "Invalid LLVM"),
            ("empty_version", "", False, 1, "Invalid LLVM"),
            ("missing_bin_dir", "19.1.7", False, 1, "LLVM bin directory"),
            ("valid_version_and_dir", "19.1.7", True, 0, ""),
        ]
        for label, dump_ver, create_dir, expected_rc, err_msg in cases:
            with self.subTest(case=label):
                fake_root = self.tmp / f"llvm-{label}"
                fake_bin = fake_root / "bin"
                fake_bin.mkdir(parents=True)
                clang_mock = fake_bin / "clang"
                clang_mock.write_text(
                    f"#!/usr/bin/env bash\nprintf '%s\\n' '{dump_ver}'\n",
                    encoding="utf-8",
                )
                clang_mock.chmod(0o755)
                llvm_dir = fake_root / "usr" / "lib" / "llvm" / "19" / "bin"
                if create_dir:
                    llvm_dir.mkdir(parents=True)
                captured = self.tmp / f"captured-{label}.sh"
                seed = self.tmp / f"seed-llvm-{label}"
                seed.mkdir()
                capture_script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
SEED_DIR="{seed}"
PROFILE="automatic-journey:amd64/x86-64-v3/gnome"
make_jobs=4
emerge_jobs=4
cpus=4
WORKAROUND_EXTRA_PACKAGES=""
chroot_run() {{
    if [[ "$2" == *"clang -dumpversion"* ]]; then
        printf '%s\\n' "$2" > "{captured}"
    fi
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{ :; }}
install_secureboot_keys() {{ :; }}
source "{REPO_ROOT}/lib/workaround.sh"
"""
                cap_res = subprocess.run(
                    ["bash", "-c", capture_script],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(cap_res.returncode, 0, msg=cap_res.stderr)
                inner_cmd = captured.read_text(encoding="utf-8").replace(
                    "/usr/lib/llvm/", f"{fake_root}/usr/lib/llvm/"
                )
                env = os.environ.copy()
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                run_res = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", inner_cmd],
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(
                    run_res.returncode, expected_rc, msg=run_res.stderr
                )
                if err_msg:
                    self.assertIn(err_msg, run_res.stderr)
                else:
                    self.assertEqual(
                        os.readlink(
                            llvm_dir / "i686-pc-linux-gnu-clang-19"
                        ),
                        "clang-19",
                    )
                    self.assertEqual(
                        os.readlink(
                            llvm_dir / "i686-pc-linux-gnu-clang++-19"
                        ),
                        "clang++-19",
                    )


if __name__ == "__main__":
    unittest.main()
