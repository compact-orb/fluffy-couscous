#!/usr/bin/env python3
"""Unit tests for build parallelism helper, --no-jobs CLI, nice, and CI."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ATTEMPT_ACTION_YML = (
    REPO_ROOT / ".github" / "actions" / "run-resumable-attempt" / "action.yml"
)
STAGE_MAKE_CONFS = (
    REPO_ROOT / "portage" / "stage1" / "make.conf",
    REPO_ROOT / "portage" / "stage3" / "make.conf",
)


class TestBuildParallelismHelper(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="build-parallelism-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock(self, name: str, body: str) -> None:
        path = self.mock_bin / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def _run_bash(
        self, script: str, *, cpus: int
    ) -> subprocess.CompletedProcess[str]:
        self._write_mock("nproc", f"printf '%s\\n' '{cpus}'")
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def test_init_build_parallelism_values_and_readonly(self) -> None:
        for cpu_count in (1, 2, 4, 8):
            for arg_str, expected_emerge in (
                ("", cpu_count),
                ("0", cpu_count),
                ("1", 1),
            ):
                with self.subTest(cpus=cpu_count, no_jobs=arg_str or "default"):
                    call = (
                        f'init_build_parallelism "{arg_str}"'
                        if arg_str
                        else "init_build_parallelism"
                    )
                    script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
{call}
printf 'cpus=%s emerge_jobs=%s make_jobs=%s\\n' \
    "${{cpus}}" "${{emerge_jobs}}" "${{make_jobs}}"
for var in cpus emerge_jobs make_jobs; do
    if (eval "${{var}}=99" 2>/dev/null); then
        printf 'NOT_READONLY=%s\\n' "${{var}}"
        exit 1
    fi
done
"""
                    res = self._run_bash(script, cpus=cpu_count)
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    self.assertEqual(
                        res.stdout.strip(),
                        f"cpus={cpu_count} emerge_jobs={expected_emerge} "
                        f"make_jobs={cpu_count}",
                    )

    def test_init_stage_build_delegates_to_helper(self) -> None:
        for cpu_count in (1, 2, 4, 8):
            for no_jobs, expected_emerge in ((0, cpu_count), (1, 1)):
                with self.subTest(cpus=cpu_count, no_jobs=no_jobs):
                    script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"
check_root() {{ :; }}
check_required_commands() {{ :; }}
prepare_stage_environment() {{ :; }}
init_stage_build "{no_jobs}" "" "" "gentoo:default/linux/amd64/23.0" 0 ""
printf 'cpus=%s emerge_jobs=%s make_jobs=%s\\n' \
    "${{cpus}}" "${{emerge_jobs}}" "${{make_jobs}}"
for var in cpus emerge_jobs make_jobs; do
    if (eval "${{var}}=99" 2>/dev/null); then
        printf 'NOT_READONLY=%s\\n' "${{var}}"
        exit 1
    fi
done
"""
                    res = self._run_bash(script, cpus=cpu_count)
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    self.assertEqual(
                        res.stdout.strip(),
                        f"cpus={cpu_count} emerge_jobs={expected_emerge} "
                        f"make_jobs={cpu_count}",
                    )


class TestBuildScriptsParallelismCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="build-cli-parallel-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.command_log = self.tmp / "commands.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock(self, name: str, body: str) -> None:
        path = self.mock_bin / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def _run_stage_script(
        self,
        script_name: str,
        extra_args: list[str],
        *,
        cpus: int,
        preserved_registry: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        self.command_log.unlink(missing_ok=True)
        registry_path = self.tmp / "preserved_libs_registry"
        registry_path.unlink(missing_ok=True)
        if preserved_registry is not None:
            registry_path.write_text(preserved_registry, encoding="utf-8")
        self._write_mock("nproc", f"printf '%s\\n' '{cpus}'")
        for cmd in ("emerge", "revdep-rebuild.sh", "eclean-pkg"):
            self._write_mock(
                cmd,
                f'printf "CMD=[{cmd}] MAKEOPTS=[%s] ARGS=[%s]\\n" '
                f'"${{MAKEOPTS:-}}" "$*" >> "{self.command_log}"',
            )
        self._write_mock("emaint", ":")
        self._write_mock("locale-gen", ":")

        script_src = (REPO_ROOT / "bin" / script_name).read_text(
            encoding="utf-8"
        )
        if script_name in ("build.sh", "update.sh"):
            stub = (
                "check_root() { :; }\n"
                "check_required_commands() { :; }\n"
                "prepare_stage_environment() { :; }\n"
                "finish_stage_build() { :; }\n"
                'handle_build_failure() { exit "${4}"; }\n'
                f'PRESERVED_REGISTRY_MOCK="{registry_path}"\n'
                'chroot_run() { shift; '
                'local cmd="${*//\\/var\\/lib\\/portage\\/'
                'preserved_libs_registry/${PRESERVED_REGISTRY_MOCK}}"; '
                '/bin/bash -e -c "${cmd}"; }\n'
            )
            patched = script_src.replace(
                "init_stage_build ",
                stub + "init_stage_build ",
                1,
            )
        else:
            stub = (
                "check_root() { :; }\n"
                "check_required_commands() { :; }\n"
                "prepare_chroot_environment() { :; }\n"
                "remove_portage_configuration() { :; }\n"
                "configure_portage() { :; }\n"
                "install_secureboot_keys() { :; }\n"
                "copy_file() { :; }\n"
                "create_directory() { :; }\n"
                "chroot_install_file() { :; }\n"
                "chroot_create_directory() { :; }\n"
                "unmount_repos() { :; }\n"
                "unmount_signing_keys() { :; }\n"
                "force_remove() { :; }\n"
                "mv() { :; }\n"
                "start_binary_packages_mount() { :; }\n"
                "mount_repos() { :; }\n"
                "install_portage_gpg_key() { :; }\n"
                "finish_binary_packages_mount() { :; }\n"
                "finish_stage_build() { :; }\n"
                'handle_build_failure() { exit "${4}"; }\n'
                'chroot_run() { shift; '
                'local cmd="${*//\\/tmp\\/build.py/'
                'echo sys-apps\\/coreutils}"; '
                '/bin/bash -e -c "${cmd}"; }\n'
            )
            patched = script_src.replace(
                "check_root\n",
                stub + "check_root\n",
                1,
            )

        patched = patched.replace(
            '"$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/',
            f'"{REPO_ROOT}/lib/',
        )
        patched_path = self.tmp / f"patched_{script_name}"
        patched_path.write_text(patched, encoding="utf-8")
        patched_path.chmod(0o755)

        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        res = subprocess.run(
            ["bash", str(patched_path), *extra_args],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        lines = (
            self.command_log.read_text(encoding="utf-8").splitlines()
            if self.command_log.exists()
            else []
        )
        return res, lines

    def test_scripts_default_parallel_and_no_jobs_override(self) -> None:
        cases = (
            (
                "build.sh",
                [
                    "--packages=app-misc/hello",
                    "--profile=gentoo:default/linux/amd64/23.0",
                    "--skip-binhost-fix",
                ],
            ),
            (
                "update.sh",
                [
                    "--packages=app-misc/hello",
                    "--profile=gentoo:default/linux/amd64/23.0",
                    "--skip-binhost-fix",
                    "--skip-system",
                ],
            ),
            (
                "bootstrap.sh",
                [
                    "--profile=gentoo:default/linux/amd64/23.0",
                    "--seed-stage=gentoo:default/linux/amd64/23.0",
                    "--skip-binhost-fix",
                ],
            ),
        )
        for script_name, base_args in cases:
            for extra, expected_emerge in (([], 4), (["--no-jobs"], 1)):
                with self.subTest(script=script_name, extra=extra):
                    res, lines = self._run_stage_script(
                        script_name, base_args + extra, cpus=4
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    makeopts_lines = [
                        line
                        for line in lines
                        if "MAKEOPTS=[--jobs=4 --load-average=4]" in line
                    ]
                    self.assertTrue(
                        makeopts_lines,
                        f"Expected full-CPU MAKEOPTS in {lines}",
                    )
                    self.assertTrue(
                        any(
                            f"--jobs={expected_emerge} --load-average=4"
                            in line
                            for line in makeopts_lines
                        ),
                        f"Expected emerge --jobs={expected_emerge} "
                        f"--load-average=4 in {makeopts_lines}",
                    )

    def test_build_runs_depclean_before_revdep_rebuild(self) -> None:
        cases = (
            (
                [
                    "--packages=app-misc/hello",
                    "--pre-packages=app-misc/pre",
                    "--profile=gentoo:default/linux/amd64/23.0",
                    "--skip-binhost-fix",
                ],
                4,
                False,
            ),
            (
                [
                    "--clean",
                    "--no-jobs",
                    "--profile=automatic-journey:amd64/ps4/gnome",
                    "--skip-binhost-fix",
                ],
                1,
                True,
            ),
        )
        for args, expected_jobs, expect_clean in cases:
            with self.subTest(args=args):
                res, lines = self._run_stage_script("build.sh", args, cpus=4)
                self.assertEqual(res.returncode, 0, msg=res.stderr)

                depclean_line = "CMD=[emerge] MAKEOPTS=[] ARGS=[--depclean]"
                revdep_line = (
                    "CMD=[revdep-rebuild.sh] "
                    "MAKEOPTS=[--jobs=4 --load-average=4] "
                    f"ARGS=[-- --jobs={expected_jobs} "
                    "--load-average=4 --usepkg=n]"
                )
                self.assertIn(depclean_line, lines)
                self.assertIn(revdep_line, lines)

                depclean_idx = lines.index(depclean_line)
                revdep_idx = lines.index(revdep_line)
                pkg_emerge_indices = [
                    idx
                    for idx, line in enumerate(lines)
                    if line.startswith("CMD=[emerge] ")
                    and line != depclean_line
                ]
                self.assertTrue(pkg_emerge_indices, msg=f"No emerges: {lines}")
                self.assertLess(max(pkg_emerge_indices), depclean_idx)
                self.assertLess(depclean_idx, revdep_idx)

                eclean_line = "CMD=[eclean-pkg] MAKEOPTS=[] ARGS=[--deep]"
                if expect_clean:
                    self.assertIn(eclean_line, lines)
                    self.assertLess(revdep_idx, lines.index(eclean_line))
                else:
                    self.assertNotIn(eclean_line, lines)

    def test_build_merges_gentoolkit_into_main_emerge(self) -> None:
        cases = (
            (
                "packages_only",
                [
                    "--packages=app-misc/hello",
                    "--profile=gentoo:default/linux/amd64/23.0",
                    "--skip-binhost-fix",
                    "--usepkg-exclude=app-portage/gentoolkit",
                ],
                4,
                None,
                "app-portage/gentoolkit",
                "app-misc/hello",
            ),
            (
                "packages_with_pre",
                [
                    "--packages=app-misc/hello",
                    "--pre-packages=app-misc/pre",
                    "--profile=gentoo:default/linux/amd64/23.0",
                    "--skip-binhost-fix",
                ],
                4,
                "app-misc/pre",
                "",
                "app-misc/hello",
            ),
            (
                "clean_profile",
                [
                    "--clean",
                    "--no-jobs",
                    "--profile=automatic-journey:amd64/ps4/gnome",
                    "--skip-binhost-fix",
                ],
                1,
                "llvm-runtimes/clang-runtime:21",
                "",
                None,
            ),
        )
        for (
            label,
            args,
            expected_jobs,
            expected_pre,
            expected_exclude,
            expected_pkg,
        ) in cases:
            with self.subTest(case=label):
                res, lines = self._run_stage_script("build.sh", args, cpus=4)
                self.assertEqual(res.returncode, 0, msg=res.stderr)

                depclean_line = "CMD=[emerge] MAKEOPTS=[] ARGS=[--depclean]"
                self.assertIn(depclean_line, lines)
                depclean_idx = lines.index(depclean_line)

                pkg_emerges = [
                    (idx, line)
                    for idx, line in enumerate(lines)
                    if line.startswith("CMD=[emerge] ")
                    and line != depclean_line
                ]
                expected_count = 2 if expected_pre is not None else 1
                self.assertEqual(
                    len(pkg_emerges),
                    expected_count,
                    msg=f"Unexpected emerge invocations: {lines}",
                )

                standalone_gentoolkit = (
                    "CMD=[emerge] MAKEOPTS=[--jobs=4 --load-average=4] "
                    f"ARGS=[--jobs={expected_jobs} --load-average=4 "
                    f"--usepkg-exclude={expected_exclude} "
                    "app-portage/gentoolkit]"
                )
                self.assertNotIn(standalone_gentoolkit, lines)

                expected_prefix = (
                    "CMD=[emerge] MAKEOPTS=[--jobs=4 --load-average=4] "
                    f"ARGS=[--jobs={expected_jobs} --load-average=4 "
                    f"--usepkg-exclude={expected_exclude} "
                )
                if expected_pre is not None:
                    pre_idx, pre_line = pkg_emerges[0]
                    self.assertTrue(pre_line.startswith(expected_prefix))
                    self.assertIn(expected_pre, pre_line)
                    self.assertNotIn("app-portage/gentoolkit", pre_line)
                    main_idx, main_line = pkg_emerges[1]
                    self.assertLess(pre_idx, main_idx)
                else:
                    main_idx, main_line = pkg_emerges[0]

                self.assertLess(main_idx, depclean_idx)
                self.assertTrue(
                    main_line.startswith(
                        f"{expected_prefix}app-portage/gentoolkit "
                    ),
                    msg=f"Unexpected main emerge line: {main_line}",
                )
                if expected_pkg is not None:
                    self.assertEqual(
                        main_line,
                        f"{expected_prefix}app-portage/gentoolkit "
                        f"{expected_pkg}]",
                    )
                else:
                    # Profile packages must follow app-portage/gentoolkit.
                    tail = main_line[
                        len(f"{expected_prefix}app-portage/gentoolkit ") : -1
                    ]
                    self.assertTrue(tail.strip(), msg=main_line)

    def test_update_skips_preserved_rebuild_when_registry_empty(self) -> None:
        base_args = [
            "--profile=gentoo:default/linux/amd64/23.0",
            "--skip-binhost-fix",
        ]
        expected_lines = [
            "CMD=[emerge] MAKEOPTS=[--jobs=4 --load-average=4] "
            "ARGS=[--jobs=4 --load-average=4 --usepkg-exclude= "
            "--deep --newuse --update @system]",
            "CMD=[emerge] MAKEOPTS=[] ARGS=[--depclean]",
        ]
        cases = (
            ("absent", None),
            ("empty", ""),
            ("whitespace", " \n\t "),
            ("empty_json", "{}"),
            ("empty_json_whitespace", " { }\n "),
        )
        for label, content in cases:
            with self.subTest(registry=label):
                res, lines = self._run_stage_script(
                    "update.sh",
                    base_args,
                    cpus=4,
                    preserved_registry=content,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertEqual(lines, expected_lines)

    def test_update_runs_preserved_rebuild_when_registry_populated(
        self,
    ) -> None:
        base_args = [
            "--profile=gentoo:default/linux/amd64/23.0",
            "--skip-binhost-fix",
        ]
        json_entry = '{"sys-libs/zlib:0": [["/usr/lib64/libz.so.1"]]}'
        cases = (
            ("json_default_jobs", json_entry, [], 4),
            ("json_no_jobs", json_entry, ["--no-jobs"], 1),
            ("legacy_non_json", "legacy non-json entry\n", [], 4),
        )
        for label, content, extra, expected_jobs in cases:
            with self.subTest(case=label):
                res, lines = self._run_stage_script(
                    "update.sh",
                    base_args + extra,
                    cpus=4,
                    preserved_registry=content,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                expected_lines = [
                    "CMD=[emerge] MAKEOPTS=[--jobs=4 --load-average=4] "
                    f"ARGS=[--jobs={expected_jobs} --load-average=4 "
                    "--usepkg-exclude= --deep --newuse --update @system]",
                    "CMD=[emerge] MAKEOPTS=[] ARGS=[--depclean]",
                    "CMD=[emerge] MAKEOPTS=[--jobs=4 --load-average=4] "
                    f"ARGS=[--jobs={expected_jobs} --load-average=4 "
                    "@preserved-rebuild]",
                    "CMD=[emerge] MAKEOPTS=[] ARGS=[--depclean]",
                ]
                self.assertEqual(lines, expected_lines)

    def test_scripts_reject_removed_jobs_flags(self) -> None:
        for script_name in ("build.sh", "update.sh", "bootstrap.sh"):
            for removed_flag in ("-j", "--jobs"):
                with self.subTest(script=script_name, flag=removed_flag):
                    res = subprocess.run(
                        [
                            "bash",
                            str(REPO_ROOT / "bin" / script_name),
                            "--profile=gentoo:default/linux/amd64/23.0",
                            removed_flag,
                        ],
                        capture_output=True,
                        check=False,
                        text=True,
                    )
                    self.assertNotEqual(res.returncode, 0)


class TestPortageNiceAndWorkflows(unittest.TestCase):
    def test_stage_make_conf_sets_niceness_and_ionice(self) -> None:
        for config_path in STAGE_MAKE_CONFS:
            with self.subTest(config=config_path.relative_to(REPO_ROOT)):
                content = config_path.read_text(encoding="utf-8")
                self.assertIn('PORTAGE_NICENESS="10"\n', content)
                self.assertIn(
                    'PORTAGE_IONICE_COMMAND='
                    '"ionice --class=3 --ignore --pid=\\${PID}"\n',
                    content,
                )

    def test_workflows_and_action_use_no_jobs_input(self) -> None:
        for wf_name in (
            "build.yml",
            "bootstrap.yml",
            "update.yml",
            "_resumable-pipeline.yml",
        ):
            with self.subTest(workflow=wf_name):
                text = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
                inputs_block = text.split("\njobs:\n", 1)[0]
                self.assertRegex(
                    inputs_block,
                    r"(?m)^      no_jobs:\n"
                    r"        description: .*\n"
                    r"        required: false\n"
                    r"        type: boolean\n"
                    r"        default: false$",
                )
                self.assertNotRegex(inputs_block, r"(?m)^      jobs:\s*$")
                if wf_name != "_resumable-pipeline.yml":
                    self.assertIn("no_jobs: ${{ inputs.no_jobs }}", text)
                    self.assertNotIn("jobs: ${{ inputs.jobs }}", text)

        action_text = ATTEMPT_ACTION_YML.read_text(encoding="utf-8")
        self.assertIn(
            "NO_JOBS: ${{ fromJson(inputs.config).no_jobs }}", action_text
        )
        self.assertNotIn("ENABLE_JOBS", action_text)
        self.assertIn('if [[ "${NO_JOBS}" == "true" ]]; then', action_text)
        self.assertIn("args+=(--no-jobs)", action_text)
        self.assertNotIn("args+=(--jobs)", action_text)


if __name__ == "__main__":
    unittest.main()
