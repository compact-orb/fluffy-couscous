#!/usr/bin/env python3
"""Unit tests for Gentoo package atom validation and safe chroot quoting."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        REPO_ROOT,
        bash_prelude,
        run_bash,
        stub_missing_common_commands,
        write_mock_executable,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
        run_bash,
        stub_missing_common_commands,
        write_mock_executable,
    )

PACKAGES_DIR = REPO_ROOT / "config" / "packages"
ATTEMPT_ACTION_YML = (
    REPO_ROOT / ".github" / "actions" / "run-resumable-attempt" / "action.yml"
)


class TestPackageAtomValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pkg-atom-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock(self, name: str, body: str) -> Path:
        return write_mock_executable(self.mock_bin, name, body)

    def _run_bash(
        self,
        script: str,
        *,
        args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return run_bash(
            script,
            strict=False,
            args=args,
            mock_bin=self.mock_bin,
            tmpdir=self.tmp,
            extra_env=extra_env,
        )

    def _source_common(self) -> str:
        return bash_prelude(strict=True, ifs=True)

    def test_all_config_package_lists_pass_validation(self) -> None:
        pkg_files = sorted(PACKAGES_DIR.iterdir())
        self.assertGreater(len(pkg_files), 0)
        for pkg_file in pkg_files:
            if not pkg_file.is_file():
                continue
            with self.subTest(file=pkg_file.name):
                res = self._run_bash(
                    self._source_common()
                    + 'atoms="$(read_package_list "$1")"\n'
                    + 'validate_package_atoms "${atoms}" "$1"\n',
                    args=[str(pkg_file)],
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_validate_package_atoms_accepts_valid_gentoo_syntax(self) -> None:
        valid_inputs = [
            "",
            "   \t  ",
            "app-misc/hello",
            "app-misc/hello dev-libs/foo",
            ">=app-misc/hello-2.10:0",
            ">=dev-libs/foo-1.2:0/1",
            "<=dev-libs/foo-1.2_p3-r1:2/2.1::gentoo",
            "<sys-apps/bar-3.0",
            ">sys-apps/bar-1.0",
            "=app-misc/hello-2.10-r1",
            "~app-misc/hello-2.10",
            "dev-libs/libsigc++:2/2",
            "app-misc/binwalk:0::automatic-journey",
            "@world",
            "@system",
            "@preserved-rebuild",
            "@world >=app-misc/hello-2.10:0 dev-java/openjdk:21",
        ]
        for valid in valid_inputs:
            with self.subTest(atoms=valid):
                res = self._run_bash(
                    self._source_common()
                    + 'validate_package_atoms "$1" "--packages"\n',
                    args=[valid],
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_validate_package_atoms_rejects_injection_and_malformed(
        self,
    ) -> None:
        invalid_inputs = [
            "app-misc/hello; touch /tmp/canary",
            "app-misc/hello && id",
            "app-misc/hello || id",
            "app-misc/hello | cat /etc/passwd",
            "$(touch /tmp/canary)",
            "`touch /tmp/canary`",
            'app-misc/hello"injected"',
            "app-misc/hello'injected'",
            "app-misc/hello\\ninjected",
            "app-misc/hello(1)",
            "app-misc/hello\napp-misc/world",
            "app-misc/hello\rapp-misc/world",
            "app-misc/hello>/tmp/out",
            ">file",
            ">/tmp/canary",
            "<file",
            "--unmerge",
            "-C",
            "../escape",
            "app-misc/..",
            "app-misc/hello:..",
            "app-misc/hello::..",
            "/hello",
            "app-misc/",
            "@",
            "@world;id",
        ]
        for invalid in invalid_inputs:
            with self.subTest(atoms=invalid):
                res = self._run_bash(
                    self._source_common()
                    + 'validate_package_atoms "$1" "--packages"\n',
                    args=[invalid],
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("ERROR:", res.stderr)

    def test_acceptance_five_injection_cases_rejected_before_chroot(
        self,
    ) -> None:
        canaries = [self.tmp / f"canary_{i}" for i in range(1, 6)]
        normalize = (
            "normalize_atoms() { "
            "sed 's/#.*//; s/\\r//' <<< \"${1}\" | tr '\\n' ' '; "
            "}\n"
        )

        cases = [
            (
                "build_packages",
                f'"{REPO_ROOT}/bin/build.sh" '
                '--profile="gentoo:default/linux/amd64/23.0" '
                '--packages="$(normalize_atoms '
                f'"app-misc/hello; touch {canaries[0]}")" '
                "--skip-binhost-fix",
            ),
            (
                "build_pre_packages",
                f'"{REPO_ROOT}/bin/build.sh" '
                '--profile="gentoo:default/linux/amd64/23.0" '
                '--packages="app-misc/hello" '
                '--pre-packages="$(normalize_atoms '
                f'"app-misc/hello; touch {canaries[1]}")" '
                "--skip-binhost-fix",
            ),
            (
                "build_usepkg_exclude",
                f'"{REPO_ROOT}/bin/build.sh" '
                '--profile="gentoo:default/linux/amd64/23.0" '
                '--packages="app-misc/hello" '
                '--usepkg-exclude="$(normalize_atoms '
                f'"\\$(touch {canaries[2]})")" '
                "--skip-binhost-fix",
            ),
            (
                "update_packages",
                f'"{REPO_ROOT}/bin/update.sh" '
                '--profile="gentoo:default/linux/amd64/23.0" '
                '--packages="$(normalize_atoms '
                f'"app-misc/hello; touch {canaries[3]}")" '
                "--skip-system --skip-binhost-fix",
            ),
            (
                "update_usepkg_exclude",
                f'"{REPO_ROOT}/bin/update.sh" '
                '--profile="gentoo:default/linux/amd64/23.0" '
                '--usepkg-exclude="$(normalize_atoms '
                f'"\\$(touch {canaries[4]})")" '
                "--skip-binhost-fix",
            ),
        ]

        for name, cmd in cases:
            with self.subTest(case=name):
                res = self._run_bash(normalize + cmd + "\n")
                self.assertNotEqual(res.returncode, 0, msg=f"{name} succeeded")
                self.assertIn("ERROR:", res.stderr)

        for canary in canaries:
            self.assertFalse(
                canary.exists(), msg=f"Canary file was created: {canary}"
            )

    def test_valid_atoms_with_angle_brackets_reach_emerge_literally(
        self,
    ) -> None:
        emerge_log = self.tmp / "emerge.log"
        work_cwd = self.tmp / "cwd"
        work_cwd.mkdir()

        self._write_mock(
            "emerge",
            f'printf "EMERGE:" >> "{emerge_log}"\n'
            f'for a in "$@"; do printf " [%s]" "$a" >> "{emerge_log}"; done\n'
            f'printf "\\n" >> "{emerge_log}"\n',
        )
        self._write_mock("emaint", ":")
        self._write_mock("revdep-rebuild.sh", ":")
        self._write_mock("eclean-pkg", ":")

        # Harness that sources bin/build.sh and bin/update.sh logic with
        # init_stage_build/finish_stage_build/chroot_run stubbed so the
        # assembled chroot_run command string actually executes in bash -e -c.
        for script_name, extra_args in (
            (
                "build.sh",
                [
                    '--profile=gentoo:default/linux/amd64/23.0',
                    '--packages=>=app-misc/hello-2.10:0 <dev-libs/foo-1.2:0/1',
                    '--pre-packages=<=llvm-runtimes/clang-runtime-21:21',
                    '--usepkg-exclude=>=app-misc/hello-2.10:0 dev-libs/foo',
                    '--skip-binhost-fix',
                ],
            ),
            (
                "update.sh",
                [
                    '--profile=gentoo:default/linux/amd64/23.0',
                    '--packages=>=app-misc/hello-2.10:0 <dev-libs/foo-1.2:0/1',
                    '--usepkg-exclude=>=app-misc/hello-2.10:0',
                    '--skip-system',
                    '--skip-binhost-fix',
                ],
            ),
        ):
            with self.subTest(script=script_name):
                emerge_log.unlink(missing_ok=True)
                script_src = (REPO_ROOT / "bin" / script_name).read_text(
                    encoding="utf-8"
                )
                # Replace init_stage_build, finish_stage_build, and chroot_run
                # right before init_stage_build is called.
                stub = (
                    'STAGE_DIR="' + str(self.tmp / "stage") + '"\n'
                    "make_jobs=1\nemerge_jobs=1\ncpus=1\n"
                    "init_stage_build() { :; }\n"
                    "finish_stage_build() { :; }\n"
                    "handle_build_failure() { exit \"${4}\"; }\n"
                    'chroot_run() { shift; /bin/bash -e -c "${*}"; }\n'
                )
                patched = script_src.replace(
                    "init_stage_build ",
                    stub + "init_stage_build ",
                    1,
                )
                patched_path = self.tmp / f"patched_{script_name}"
                patched_path.write_text(patched, encoding="utf-8")
                patched_path.chmod(0o755)

                # Fix relative source paths so patched script sources repo libs.
                patched_path.write_text(
                    patched.replace(
                        '"$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/',
                        f'"{REPO_ROOT}/lib/',
                    ),
                    encoding="utf-8",
                )

                env = os.environ.copy()
                env["TMPDIR"] = str(self.tmp)
                env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
                res = subprocess.run(
                    ["bash", str(patched_path), *extra_args],
                    cwd=work_cwd,
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                log_text = emerge_log.read_text(encoding="utf-8")
                self.assertIn("[>=app-misc/hello-2.10:0]", log_text)
                self.assertIn("[<dev-libs/foo-1.2:0/1]", log_text)
                if script_name == "build.sh":
                    self.assertIn(
                        "[<=llvm-runtimes/clang-runtime-21:21]", log_text
                    )
                    self.assertIn(
                        "[--usepkg-exclude=>=app-misc/hello-2.10:0 "
                        "dev-libs/foo]",
                        log_text,
                    )
                else:
                    self.assertIn(
                        "[--usepkg-exclude=>=app-misc/hello-2.10:0]", log_text
                    )
                # Ensure no files were created by accidental shell redirection.
                self.assertEqual(list(work_cwd.iterdir()), [])

    def test_chroot_run_criu_passes_positional_args_not_interpolated(
        self,
    ) -> None:
        # Directory containing a single quote and command substitution syntax
        # that would break out of single quotes if interpolated into -c.
        canary = self.tmp / "criu_canary"
        tricky_root = self.tmp / f"stage'$(touch {canary})'dir"
        (tricky_root / "var" / "tmp").mkdir(parents=True)
        args_log = self.tmp / "unshare_args.log"

        exit_file = tricky_root / "var" / "tmp" / ".fluffy-chroot.exit"
        self._write_mock(
            "unshare",
            f"""
for arg in "$@"; do
    printf '%s\\n---ARG---\\n' "${{arg}}" >> {shlex.quote(str(args_log))}
done
printf '0\\n' > {shlex.quote(str(exit_file))}
""",
        )

        script = (
            self._source_common()
            + f'source "{REPO_ROOT}/lib/build.sh"\n'
            + "prepare_criu_chroot_filesystem() { :; }\n"
            + "collect_criu_ext_mount_maps() { :; }\n"
            + "kill_chroot_processes() { :; }\n"
            + "is_chroot_process() { return 1; }\n"
            + 'CRIU_CPU_CLAMP="auto" chroot_run_criu "$1" "echo ok"\n'
        )
        res = self._run_bash(script, args=[str(tricky_root)])
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(
            canary.exists(), msg="Injection executed via target_root"
        )

        raw_args = [
            a
            for a in args_log.read_text(encoding="utf-8").split("\n---ARG---\n")
            if a != ""
        ]
        # Verify /bin/bash -c <script> _ <real_target_root> <criu_tunables>
        c_idx = raw_args.index("-c")
        script_body = raw_args[c_idx + 1]
        self.assertNotIn(str(tricky_root), script_body)
        self.assertEqual(raw_args[c_idx + 2], "_")
        self.assertEqual(raw_args[c_idx + 3], str(tricky_root.resolve()))

    def test_composite_action_validates_atoms_before_sudo(self) -> None:
        run_attempt_sh = ATTEMPT_ACTION_YML.parent / "run-attempt.sh"
        action_text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        script_text = run_attempt_sh.read_text(encoding="utf-8")

        self.assertIn(
            '"${{ github.action_path }}/run-attempt.sh"', action_text
        )
        self.assertNotIn("validate_package_atoms()", action_text)
        self.assertNotIn("validate_package_atoms()", script_text)
        self.assertIn("source lib/core.sh", script_text)
        self.assertIn("check_required_commands", script_text)
        self.assertIn(
            'validate_package_atoms "${pkgs}" "packages"', script_text
        )
        self.assertIn(
            'validate_package_atoms "${pre_pkgs}" "pre_packages"', script_text
        )
        self.assertIn(
            'validate_package_atoms "${exclude_pkgs}" "usepkg_exclude"',
            script_text,
        )

        # Execute run-attempt.sh directly with a shimmed sudo to verify
        # malicious package atoms fail before sudo bin/build.sh runs.
        bin_dir = self.tmp / "atom-bin"
        bin_dir.mkdir()
        sudo_log = self.tmp / "sudo-calls.log"
        sudo_shim = bin_dir / "sudo"
        sudo_shim.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == "mkdir" ]]; then exit 0; fi\n'
            'if [[ "${1:-}" == --preserve-env=* ]]; then shift; fi\n'
            f'printf "%s\\n" "$*" >> "{sudo_log}"\n',
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)
        stub_missing_common_commands(bin_dir)

        gh_out = self.tmp / "gh-output"
        gh_out.write_text("", encoding="utf-8")
        resume_file = self.tmp / "resume-stage"
        base_env = os.environ.copy()
        base_env.update(
            {
                "ALLOW_RESUME_SAVE": "true",
                "ATTEMPT_NUM": "1",
                "BINPKGS_HOST_DIR": "",
                "BUILD_TIMEOUT": "330m",
                "BUILD_USEPKG_EXCLUDE": "",
                "CLEAN_BINPKGS": "false",
                "CRIU_CPU_CLAMP": "auto",
                "FIX_BINHOST": "true",
                "GITHUB_HOSTED": "false",
                "GITHUB_OUTPUT": str(gh_out),
                "GITHUB_RUN_ID": "12345",
                "INPUT_PRE_PACKAGES": "",
                "JOB_START_TIME": "1700000000",
                "MODE": "build",
                "NO_JOBS": "false",
                "PATH": f"{bin_dir}:{base_env.get('PATH', '')}",
                "RESUME_ENCRYPTION_KEY": "k",
                "RESUME_STAGE_FILE": str(resume_file),
                "S3_SECRET_ACCESS_KEY": "k",
                "SECUREBOOT_KEY": "k",
                "SEED_ARCH": "",
                "SEED_NAME": "",
                "SEED_STAGE": "",
                "SIGNING_KEY": "k",
                "SKIP_SYSTEM": "false",
                "SUDO_PRESERVE_ENV": "SIGNING_KEY,S3_SECRET_ACCESS_KEY",
                "TARGET_PROFILE": "automatic-journey:amd64/x86-64-v3/gnome",
                "WORKAROUND": "false",
            }
        )

        bad_env = dict(base_env)
        bad_env["INPUT_PACKAGES"] = f"app-misc/hello; touch {self.tmp}/x"
        bad = subprocess.run(
            [str(run_attempt_sh)],
            cwd=str(REPO_ROOT),
            env=bad_env,
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("ERROR:", bad.stderr)
        self.assertFalse(sudo_log.exists())

        good_env = dict(base_env)
        good_env["INPUT_PACKAGES"] = ">=app-misc/hello-2.10:0 # comment\n@world"
        good = subprocess.run(
            [str(run_attempt_sh)],
            cwd=str(REPO_ROOT),
            env=good_env,
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(good.returncode, 0, msg=good.stderr)
        sudo_out = sudo_log.read_text(encoding="utf-8")
        self.assertIn("--packages=>=app-misc/hello-2.10:0  @world", sudo_out)


if __name__ == "__main__":
    unittest.main()
