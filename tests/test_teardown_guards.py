#!/usr/bin/env python3
"""Offline regression tests for best-effort teardown guards and CLI checks."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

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
BOOTSTRAP_SH = REPO_ROOT / "bin" / "bootstrap.sh"
SYNC_OVERLAY_SH = REPO_ROOT / "bin" / "sync-overlay.sh"

SYNC_VALUE_FLAGS = (
    "--branch",
    "--fork",
    "--fork-url",
    "--overlay",
    "--unmask-file",
    "--upstream",
    "--upstream-url",
)


def _prepare_isolated_workdir(root: Path) -> tuple[Path, Path, Path]:
    work = root / "work"
    lib_dir = work / "lib"
    shutil.copytree(REPO_ROOT / "lib", lib_dir)
    for name in ("config", "keys", "portage"):
        (work / name).symlink_to(REPO_ROOT / name)
    return work / "build", lib_dir / "common.sh", lib_dir / "build.sh"


def _run_bash(
    script: str,
    timeout: float = 15.0,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _find_block_device() -> str | None:
    for candidate in sorted(Path("/dev").glob("loop[0-9]*")):
        try:
            if stat.S_ISBLK(candidate.stat().st_mode):
                return str(candidate)
        except OSError:
            continue
    return None


def _extract_bootstrap_phase3_block() -> str:
    """Extract the Phase 3 stage3 setup if/else block from bin/bootstrap.sh."""
    lines = BOOTSTRAP_SH.read_text(encoding="utf-8").splitlines()
    start = None
    end = None
    for idx, line in enumerate(lines):
        if line == 'if [[ "${resume_phase}" == "stage3" ]]; then':
            start = idx
        elif start is not None and line == "fi":
            end = idx
            break
    if start is None or end is None:
        raise AssertionError("Phase 3 stage3 setup block not found")
    return "\n".join(lines[start : end + 1]) + "\n"


class TeardownGuardsTests(unittest.TestCase):
    def test_managed_cleanup_all_reaches_secrets_on_helper_failures(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = _prepare_isolated_workdir(root)
            secret_file = root / "secret.key"
            secret_file.write_text("secret-value\n", encoding="utf-8")
            secret_dir = root / "secret-dir"
            secret_dir.mkdir()
            (secret_dir / "token").write_text("tok\n", encoding="utf-8")
            gpg_dir = root / "gpg-home"
            gpg_dir.mkdir()
            iso_gpg_1 = root / "iso-gpg-1"
            iso_gpg_1.mkdir()
            iso_gpg_2 = root / "iso-gpg-2"
            iso_gpg_2.mkdir()
            temp_1 = root / "temp-1"
            temp_1.mkdir()
            temp_2 = root / "temp-2"
            temp_2.mkdir()
            binpkgs_dir = root / "binpkgs"
            binpkgs_dir.mkdir()
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
register_secret_temp_file "{secret_file}"
register_secret_temp_dir "{secret_dir}"
register_temp_path "{temp_1}"
register_temp_path "{temp_2}"
_ephemeral_gnupghome="{gpg_dir}"
_active_isolated_gnupghomes=("{iso_gpg_1}" "{iso_gpg_2}")
_host_binpkgs_dir="{binpkgs_dir}"
_test_mounts=("{root}/mnt")
register_mount_array "_test_mounts"

managed_unmount_all() {{
    printf "unmount %s\\n" "$1" >> "{events_log}"
    return 1
}}
udevadm() {{
    printf "udevadm %s\\n" "$*" >> "{events_log}"
    return 1
}}
force_remove() {{
    printf "force_remove %s\\n" "$1" >> "{events_log}"
    if [[ "$1" == "{secret_dir}" ]]; then
        rm --force --recursive -- "$1"
        return 0
    fi
    return 1
}}

exit 53
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 53, msg=res.stderr)
            self.assertFalse(secret_file.exists())
            self.assertFalse(secret_dir.exists())
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertIn(f"force_remove {gpg_dir}", events)
            self.assertIn(f"force_remove {iso_gpg_1}", events)
            self.assertIn(f"force_remove {iso_gpg_2}", events)
            self.assertIn(f"force_remove {temp_1}", events)
            self.assertIn(f"force_remove {temp_2}", events)
            self.assertIn(f"force_remove {binpkgs_dir}", events)
            self.assertIn(f"force_remove {secret_dir}", events)
            self.assertIn(
                "Failed to remove ephemeral GnuPG directory", res.stderr
            )
            self.assertIn(
                "Failed to remove binary packages directory", res.stderr
            )

    def test_udevadm_settle_failure_in_losetup_detach_all(self) -> None:
        loop_dev = _find_block_device()
        if not loop_dev:
            self.skipTest("No block device available in /dev")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = _prepare_isolated_workdir(root)
            secret_file = root / "secret.tok"
            secret_file.write_text("top-secret\n", encoding="utf-8")
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh)}
register_secret_temp_file "{secret_file}"
_active_loop_devices=("{loop_dev}")

udevadm() {{
    printf "udevadm %s\\n" "$*" >> "{events_log}"
    return 1
}}
losetup() {{
    printf "losetup %s\\n" "$*" >> "{events_log}"
    return 0
}}

exit 29
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 29, msg=res.stderr)
            self.assertFalse(secret_file.exists())
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("udevadm settle", events)
            self.assertIn(f"losetup --detach {loop_dev}", events)
            self.assertIn("udevadm settle failed before detaching", res.stderr)

    def test_handle_build_failure_on_s3_error_unmounts_and_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            criu_dir = build_dir / ".stage.criu"
            criu_dir.mkdir(mode=0o700)
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
s3_rclone() {{
    printf "s3_rclone %s\\n" "$*" >> "{events_log}"
    return 1
}}
upload_mounted_binary_packages() {{
    printf "upload_binpkgs\\n" >> "{events_log}"
    s3_rclone copy /nonexistent :s3:bucket/binpkgs
}}
unmount_binary_packages() {{
    printf "unmount_binpkgs\\n" >> "{events_log}"
}}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
}}
unmount_signing_keys() {{
    printf "unmount_keys\\n" >> "{events_log}"
}}
remove_portage_configuration() {{
    printf "remove_portage\\n" >> "{events_log}"
}}
upload_portage_failure_logs() {{
    printf "upload_logs %s\\n" "$1" >> "{events_log}"
    s3_rclone copy /nonexistent :s3:bucket/logs
}}

handle_build_failure "{stage_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "resume-42" 41
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 41, msg=res.stderr)
            self.assertFalse(stage_dir.exists())
            self.assertFalse(criu_dir.exists())
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("unmount_binpkgs", events)
            self.assertIn("unmount_repos", events)
            self.assertIn("unmount_keys", events)
            self.assertIn("remove_portage", events)
            self.assertIn("upload_logs 41", events)

    def test_handle_bootstrap_failure_guards_cleanup_and_preserves_exit_code(
        self,
    ) -> None:
        cases = (
            ("seed", 43, ("seed-update",)),
            ("stage1", 57, ("stage1", "seed-ready", "seed-update")),
        )
        for label, exit_code, stages in cases:
            with self.subTest(phase=label, exit_code=exit_code):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = _prepare_isolated_workdir(
                        root
                    )
                    seed_dir = build_dir / "seed"
                    seed_dir.mkdir(parents=True)
                    criu_dir = build_dir / ".seed.criu"
                    criu_dir.mkdir(mode=0o700)
                    events_log = root / "events.log"
                    stages_arg = " ".join(f'"{s}"' for s in stages)

                    script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
clear_resume_stage() {{
    printf "clear_resume_stage %s\\n" "$*" >> "{events_log}"
    return 1
}}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
    return 1
}}
unmount_signing_keys() {{
    printf "unmount_signing_keys\\n" >> "{events_log}"
    return 1
}}
upload_portage_failure_logs() {{
    printf "upload_logs %s\\n" "$1" >> "{events_log}"
    return 1
}}
force_remove() {{
    printf "force_remove %s\\n" "$1" >> "{events_log}"
    return 1
}}

handle_bootstrap_failure "{seed_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" \\
    "resume-42" {exit_code} {stages_arg}
"""
                    res = _run_bash(script)
                    self.assertEqual(res.returncode, exit_code, msg=res.stderr)
                    events = events_log.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    expected_clear = (
                        "clear_resume_stage "
                        "automatic-journey:amd64/x86-64-v3/gnome resume-42 "
                        + " ".join(stages)
                    )
                    self.assertEqual(
                        events[:6],
                        [
                            expected_clear,
                            "unmount_repos",
                            "unmount_signing_keys",
                            f"upload_logs {exit_code}",
                            f"force_remove {seed_dir}",
                            f"force_remove {criu_dir}",
                        ],
                    )
                    self.assertIn(
                        "Failed to unmount ebuild repositories", res.stderr
                    )
                    self.assertIn("Failed to unmount signing keys", res.stderr)
                    self.assertIn(
                        "Failed to upload Portage failure logs", res.stderr
                    )

    def test_handle_bootstrap_timeout_unmount_repos_behavior(self) -> None:
        # Publish path: unmount_repos failure must fail closed before snapshot.
        with self.subTest(mode="publish_fail_closed"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
                seed_dir = build_dir / "seed"
                seed_dir.mkdir(parents=True)
                events_log = root / "events.log"

                script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
    return 1
}}
publish_resume_stage() {{
    printf "publish_resume_stage %s\\n" "$*" >> "{events_log}"
}}
clear_resume_stage() {{
    printf "clear_resume_stage %s\\n" "$*" >> "{events_log}"
}}

handle_bootstrap_timeout "{seed_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "resume-42" 0 "Stage 1 build" "stage1" \\
    "seed-ready" "seed-update"
"""
                res = _run_bash(script)
                self.assertEqual(res.returncode, 1, msg=res.stderr)
                events = events_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(events, ["unmount_repos"])

        # Non-publish timeout paths: unmount_repos failure must not mask 124.
        for label, resume_id, no_resume_save in (
            ("no_resume_save", "resume-42", 1),
            ("no_resume_id", "", 0),
        ):
            with self.subTest(mode=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = _prepare_isolated_workdir(
                        root
                    )
                    seed_dir = build_dir / "seed"
                    seed_dir.mkdir(parents=True)
                    events_log = root / "events.log"

                    script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
    return 1
}}
publish_resume_stage() {{
    printf "publish_resume_stage %s\\n" "$*" >> "{events_log}"
}}
clear_resume_stage() {{
    printf "clear_resume_stage %s\\n" "$*" >> "{events_log}"
    return 1
}}

handle_bootstrap_timeout "{seed_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "{resume_id}" {no_resume_save} "Stage 1 build" "stage1" \\
    "seed-ready" "seed-update"
"""
                    res = _run_bash(script)
                    self.assertEqual(res.returncode, 124, msg=res.stderr)
                    events = events_log.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    expected = ["unmount_repos"]
                    if no_resume_save == 1 and resume_id:
                        expected.append(
                            "clear_resume_stage "
                            "automatic-journey:amd64/x86-64-v3/gnome "
                            "resume-42 stage1 seed-ready seed-update"
                        )
                    self.assertEqual(events, expected)
                    self.assertIn(
                        "Failed to unmount ebuild repositories", res.stderr
                    )

    def test_handle_build_timeout_unmount_behavior(self) -> None:
        # Publish path: pre-snapshot unmount failures must fail closed.
        for mode, chroot_rc, repos_rc, expected_events in (
            (
                "publish_chroot_fail_closed",
                1,
                0,
                ["unmount_binary_packages_chroot"],
            ),
            (
                "publish_repos_fail_closed",
                0,
                1,
                ["unmount_binary_packages_chroot", "unmount_repos"],
            ),
        ):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = _prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    stage_dir.mkdir(parents=True)
                    events_log = root / "events.log"

                    script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
unmount_binary_packages_chroot() {{
    printf "unmount_binary_packages_chroot\\n" >> "{events_log}"
    return {chroot_rc}
}}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
    return {repos_rc}
}}
upload_mounted_binary_packages() {{
    printf "upload_mounted_binary_packages %s\\n" "$*" >> "{events_log}"
}}
publish_resume_stage() {{
    printf "publish_resume_stage %s\\n" "$*" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}

handle_build_timeout "{stage_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "resume-42" 0
"""
                    res = _run_bash(script)
                    self.assertEqual(res.returncode, 1, msg=res.stderr)
                    events = events_log.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    self.assertEqual(events, expected_events)

        # Non-publish timeout paths: unmount failures warn and preserve 124.
        for label, resume_id, no_resume_save in (
            ("no_resume_save", "resume-42", 1),
            ("no_resume_id", "", 0),
        ):
            with self.subTest(mode=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = _prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    stage_dir.mkdir(parents=True)
                    events_log = root / "events.log"

                    script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
unmount_binary_packages_chroot() {{
    printf "unmount_binary_packages_chroot\\n" >> "{events_log}"
    return 1
}}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
    return 1
}}
clear_resume_stage() {{
    printf "clear_resume_stage %s\\n" "$*" >> "{events_log}"
    return 1
}}
upload_mounted_binary_packages() {{
    printf "upload_mounted_binary_packages %s\\n" "$*" >> "{events_log}"
}}
publish_resume_stage() {{
    printf "publish_resume_stage %s\\n" "$*" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
    return 1
}}

handle_build_timeout "{stage_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "{resume_id}" {no_resume_save}
"""
                    res = _run_bash(script)
                    self.assertEqual(res.returncode, 124, msg=res.stderr)
                    events = events_log.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    expected = [
                        "unmount_binary_packages_chroot",
                        "unmount_repos",
                    ]
                    if no_resume_save == 1 and resume_id:
                        expected.append(
                            "clear_resume_stage "
                            "automatic-journey:amd64/x86-64-v3/gnome "
                            "resume-42 stage3"
                        )
                    expected.extend(
                        [
                            f"upload_mounted_binary_packages {stage_dir} "
                            "automatic-journey:amd64/x86-64-v3/gnome",
                            "unmount_binary_packages",
                        ]
                    )
                    self.assertEqual(events, expected)
                    self.assertIn(
                        "Failed to unmount chroot binary packages", res.stderr
                    )
                    self.assertIn(
                        "Failed to unmount ebuild repositories", res.stderr
                    )
                    self.assertIn(
                        "Failed to unmount binary packages", res.stderr
                    )

    def test_upload_to_storageto_interrupt_shreds_secret_dir_on_exit(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = _prepare_isolated_workdir(root)
            token_dir_file = root / "token_dir.txt"
            shred_log = root / "shred.log"
            mock_bin = root / "mock_bin"
            mock_bin.mkdir()

            storageto_mock = mock_bin / "storageto"
            storageto_mock.write_text(
                f"""#!/usr/bin/env bash
printf '%s\\n' "${{XDG_CONFIG_HOME:-}}" > "{token_dir_file}"
kill -TERM "${{PARENT_SHELL_PID}}"
sleep 5
""",
                encoding="utf-8",
            )
            storageto_mock.chmod(0o755)

            shred_mock = mock_bin / "shred"
            shred_mock.write_text(
                f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{shred_log}"
for arg in "$@"; do
    if [[ -f "${{arg}}" ]]; then
        rm --force -- "${{arg}}"
    fi
done
""",
                encoding="utf-8",
            )
            shred_mock.chmod(0o755)

            dummy = root / "artifact.tar.zst"
            dummy.write_text("data", encoding="utf-8")

            script = f"""
export PATH="{mock_bin}:${{PATH}}"
export PARENT_SHELL_PID="$$"
trap 'exit 143' TERM
{bash_prelude(common_sh=common_sh)}source "{build_sh.parent / 'storageto.sh'}"

upload_to_storageto "{dummy}"
"""
            res = _run_bash(
                script, extra_env={"STORAGETO_KEY": "secret-storageto-token"}
            )
            self.assertEqual(res.returncode, 143, msg=res.stderr)
            token_dir = Path(
                token_dir_file.read_text(encoding="utf-8").strip()
            )
            self.assertFalse(token_dir.exists())
            shred_calls = shred_log.read_text(encoding="utf-8")
            self.assertIn(f"{token_dir}/storageto/token", shred_calls)

    def test_upload_to_storageto_normal_return_shreds_without_failing(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = _prepare_isolated_workdir(root)
            token_dir_file = root / "token_dir.txt"
            shred_log = root / "shred.log"
            mock_bin = root / "mock_bin"
            mock_bin.mkdir()

            storageto_mock = mock_bin / "storageto"
            storageto_mock.write_text(
                f"""#!/usr/bin/env bash
printf '%s\\n' "${{XDG_CONFIG_HOME:-}}" > "{token_dir_file}"
printf 'https://storage.to/ok\\n'
""",
                encoding="utf-8",
            )
            storageto_mock.chmod(0o755)

            shred_mock = mock_bin / "shred"
            shred_mock.write_text(
                f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{shred_log}"
for arg in "$@"; do
    if [[ -f "${{arg}}" ]]; then
        rm --force -- "${{arg}}"
    fi
done
""",
                encoding="utf-8",
            )
            shred_mock.chmod(0o755)

            dummy = root / "artifact.tar.zst"
            dummy.write_text("data", encoding="utf-8")

            script = f"""
export PATH="{mock_bin}:${{PATH}}"
{bash_prelude(common_sh=common_sh)}source "{build_sh.parent / 'storageto.sh'}"

force_remove() {{
    return 1
}}

upload_to_storageto "{dummy}"
"""
            res = _run_bash(
                script, extra_env={"STORAGETO_KEY": "secret-storageto-token"}
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            token_dir = Path(
                token_dir_file.read_text(encoding="utf-8").strip()
            )
            shred_calls = shred_log.read_text(encoding="utf-8")
            self.assertIn(f"{token_dir}/storageto/token", shred_calls)
            shutil.rmtree(token_dir, ignore_errors=True)

    def test_chroot_run_preserves_exit_code_when_kill_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, _ = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)

            script = f"""
{bash_prelude(common_sh=common_sh)}
prepare_chroot_filesystem() {{ return 0; }}
env() {{ return 23; }}
kill_chroot_processes() {{ return 1; }}

rc=0
chroot_run "{stage_dir}" "false" || rc="${{?}}"
printf "rc=%s\\n" "${{rc}}"
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("rc=23", res.stdout)

    def test_chroot_run_criu_normal_exit_when_kill_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_var_tmp = stage_dir / "var" / "tmp"
            stage_var_tmp.mkdir(parents=True)
            mock_bin = root / "mock_bin"
            mock_bin.mkdir()

            unshare_mock = mock_bin / "unshare"
            unshare_mock.write_text(
                f"""#!/usr/bin/env bash
printf 'simulated chroot failure\\n' > "{stage_var_tmp}/.fluffy-chroot.log"
printf '19\\n' > "{stage_var_tmp}/.fluffy-chroot.exit"
exit 19
""",
                encoding="utf-8",
            )
            unshare_mock.chmod(0o755)

            script = f"""
export PATH="{mock_bin}:${{PATH}}"
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
prepare_criu_chroot_filesystem() {{ return 0; }}
collect_criu_ext_mount_maps() {{ return 0; }}
dmesg() {{ return 0; }}
kill_chroot_processes() {{ return 1; }}

rc=0
chroot_run_criu "{stage_dir}" "false" || rc="${{?}}"
printf "rc=%s\\n" "${{rc}}"
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("rc=19", res.stdout)
            self.assertIn(
                "Chroot execution failed with exit code 19", res.stderr
            )
            self.assertIn("simulated chroot failure", res.stderr)

    def test_chroot_run_criu_dump_paths_when_kill_fails(self) -> None:
        for dump_succeeds in (True, False):
            with self.subTest(dump_succeeds=dump_succeeds):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = _prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    (stage_dir / "var" / "tmp").mkdir(parents=True)
                    criu_dir = build_dir / ".stage.criu"
                    mock_bin = root / "mock_bin"
                    mock_bin.mkdir()
                    child_pid_file = root / "child.pid"

                    unshare_mock = mock_bin / "unshare"
                    unshare_mock.write_text(
                        f"""#!/usr/bin/env bash
sleep 30 &
child_pid="$!"
printf '%s\\n' "${{child_pid}}" > "{child_pid_file}"
wait "${{child_pid}}" 2>/dev/null || true
""",
                        encoding="utf-8",
                    )
                    unshare_mock.chmod(0o755)

                    criu_body = (
                        f"""#!/usr/bin/env bash
printf 'criu dump log\\n' > "{criu_dir}/dump.log"
if [[ -f "{child_pid_file}" ]]; then
    kill "$(<"{child_pid_file}")" 2>/dev/null || true
fi
exit {"0" if dump_succeeds else "1"}
"""
                    )
                    criu_mock = mock_bin / "criu"
                    criu_mock.write_text(criu_body, encoding="utf-8")
                    criu_mock.chmod(0o755)

                    script = f"""
export PATH="{mock_bin}:${{PATH}}"
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
prepare_criu_chroot_filesystem() {{ return 0; }}
collect_criu_ext_mount_maps() {{ return 0; }}
is_chroot_process() {{ return 0; }}
wait_for_criu_safe_point() {{ return 0; }}
kill_chroot_processes() {{ return 1; }}

rc=0
CHROOT_TIMEOUT="1s" chroot_run_criu "{stage_dir}" "sleep 30" || rc="${{?}}"
printf "rc=%s\\n" "${{rc}}"
"""
                    res = _run_bash(script)
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    if dump_succeeds:
                        self.assertIn("rc=124", res.stdout)
                    else:
                        self.assertIn("rc=1", res.stdout)
                        self.assertIn("CRIU dump failed for", res.stderr)

    def test_bootstrap_fresh_stage3_failure_cancels_binpkg_mount(self) -> None:
        phase3_block = _extract_bootstrap_phase3_block()
        branch_steps = (
            (
                "",
                (
                    "create_directory",
                    "configure_portage",
                    "mount_repos",
                    "install_portage_gpg_key",
                    "install_secureboot_keys",
                ),
            ),
            (
                "stage3-init",
                (
                    "create_directory",
                    "configure_portage",
                    "mount_repos",
                    "install_portage_gpg_key",
                    "install_secureboot_keys",
                ),
            ),
            (
                "stage3",
                (
                    "mount_repos",
                    "install_portage_gpg_key",
                    "install_secureboot_keys",
                ),
            ),
        )
        for resume_phase, setup_steps in branch_steps:
            for failing_step in setup_steps:
                with self.subTest(
                    resume_phase=resume_phase or "fresh",
                    failing_step=failing_step,
                ):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        _, common_sh, build_sh = _prepare_isolated_workdir(root)
                        stage_criu_dir = root / ".stage.criu"
                        if resume_phase == "stage3":
                            stage_criu_dir.mkdir(mode=0o700)
                        events_log = root / "events.log"
                        script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
PROFILE="automatic-journey:amd64/x86-64-v3/gnome"
STAGE_DIR="{root}/stage"
STAGE_CRIU_DIR="{stage_criu_dir}"
resume_phase="{resume_phase}"

log_info() {{ :; }}
log_error() {{ :; }}
force_remove() {{ :; }}
start_binary_packages_mount() {{
    printf "start_mount\\n" >> "{events_log}"
}}
cancel_binary_packages_mount() {{
    printf "cancel_mount\\n" >> "{events_log}"
}}
finish_binary_packages_mount() {{
    printf "finish_mount\\n" >> "{events_log}"
}}
create_directory() {{
    printf "create_directory\\n" >> "{events_log}"
    [[ "{failing_step}" != "create_directory" ]]
}}
configure_portage() {{
    printf "configure_portage\\n" >> "{events_log}"
    [[ "{failing_step}" != "configure_portage" ]]
}}
mount_repos() {{
    printf "mount_repos\\n" >> "{events_log}"
    [[ "{failing_step}" != "mount_repos" ]]
}}
install_portage_gpg_key() {{
    printf "install_portage_gpg_key\\n" >> "{events_log}"
    [[ "{failing_step}" != "install_portage_gpg_key" ]]
}}
install_secureboot_keys() {{
    printf "install_secureboot_keys\\n" >> "{events_log}"
    [[ "{failing_step}" != "install_secureboot_keys" ]]
}}

{phase3_block}
"""
                        res = _run_bash(script)
                        self.assertEqual(res.returncode, 1, msg=res.stderr)
                        events = events_log.read_text(
                            encoding="utf-8"
                        ).splitlines()
                        self.assertIn("start_mount", events)
                        self.assertIn("cancel_mount", events)
                        self.assertNotIn("finish_mount", events)

    def test_sync_overlay_missing_option_value_reports_error(self) -> None:
        for flag in SYNC_VALUE_FLAGS:
            with self.subTest(flag=flag):
                res = subprocess.run(
                    ["bash", str(SYNC_OVERLAY_SH), flag],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                )
                self.assertEqual(res.returncode, 1, msg=res.stderr)
                self.assertIn(flag, res.stderr)
                self.assertIn("Usage:", res.stderr)
                self.assertNotIn("unbound variable", res.stderr)

    def test_clear_resume_stages_warn_guards_empty_and_failures(self) -> None:
        logging_sh = REPO_ROOT / "lib" / "common" / "logging.sh"
        lifecycle_sh = REPO_ROOT / "lib" / "build" / "lifecycle.sh"
        with tempfile.TemporaryDirectory() as tmp:
            events_log = Path(tmp) / "events.log"
            script = f"""
source "{logging_sh}"
source "{lifecycle_sh}"
clear_rc=0
clear_resume_stage() {{
    local IFS=' '
    printf "clear %s\\n" "$*" >> "{events_log}"
    return "${{clear_rc}}"
}}
_clear_resume_stages_warn "prof" "" "should-not-warn-empty-id" "stage1"
_clear_resume_stages_warn "prof" "rid-1" "should-not-warn-empty-stages"
_clear_resume_stages_warn "prof" "rid-1" "should-not-warn-ok" "stage1" "seed"
clear_rc=1
_clear_resume_stages_warn "prof" "rid-2" "warn-on-clear-fail" "stage3"
printf "survived=1\\n"
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("survived=1", res.stdout)
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                events,
                [
                    "clear prof rid-1 stage1 seed",
                    "clear prof rid-2 stage3",
                ],
            )
            self.assertNotIn("should-not-warn", res.stderr)
            self.assertIn("warn-on-clear-fail", res.stderr)

    def test_cleanup_final_attempt_timeout_logs_and_clears(self) -> None:
        logging_sh = REPO_ROOT / "lib" / "common" / "logging.sh"
        lifecycle_sh = REPO_ROOT / "lib" / "build" / "lifecycle.sh"
        cases = (
            ("bootstrap_ok", "rid-1", "Stage 1 build", "stage1", 0),
            ("bootstrap_clear_fail", "rid-1", "Stage 1 build", "stage1", 1),
            ("build_clear_fail", "rid-2", "", "stage3", 1),
            ("empty_resume_id", "", "Seed update", "seed-update", 0),
        )
        for label, resume_id, phase_label, stage, clear_rc in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    events_log = Path(tmp) / "events.log"
                    script = f"""
source "{logging_sh}"
source "{lifecycle_sh}"
clear_resume_stage() {{
    local IFS=' '
    printf "clear %s\\n" "$*" >> "{events_log}"
    return {clear_rc}
}}
_cleanup_final_attempt_timeout "prof" "{resume_id}" "{phase_label}" \\
    "{stage}" "seed-ready"
printf "done=1\\n"
"""
                    res = _run_bash(script)
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    self.assertIn("done=1", res.stdout)
                    if phase_label:
                        self.assertIn(
                            f"Final attempt timed out during {phase_label};",
                            res.stderr,
                        )
                    else:
                        self.assertIn(
                            "Final attempt timed out; skipping resume",
                            res.stderr,
                        )
                    events = (
                        events_log.read_text(encoding="utf-8").splitlines()
                        if events_log.exists()
                        else []
                    )
                    if resume_id:
                        expected_clear = (
                            f"clear prof {resume_id} {stage} seed-ready"
                        )
                        self.assertEqual(events, [expected_clear])
                    else:
                        self.assertEqual(events, [])
                    if resume_id and clear_rc != 0:
                        self.assertIn(
                            f"Failed to clear {stage} resume snapshot for",
                            res.stderr,
                        )

    def test_handoff_resume_stage_and_bootstrap_delegation(self) -> None:
        logging_sh = REPO_ROOT / "lib" / "common" / "logging.sh"
        lifecycle_sh = REPO_ROOT / "lib" / "build" / "lifecycle.sh"
        cases = (
            ("ok_with_prior", 0, 0, ("seed-update",), 0),
            ("clear_fail_nonfatal", 0, 1, ("stage1", "seed-ready"), 0),
            ("ok_no_prior", 0, 0, (), 0),
            ("publish_fail", 1, 0, ("seed-update",), 1),
        )
        for label, pub_rc, clr_rc, priors, expected_rc in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    events_log = Path(tmp) / "events.log"
                    prior_args = " ".join(f'"{p}"' for p in priors)
                    script = f"""
source "{logging_sh}"
source "{lifecycle_sh}"
publish_resume_stage() {{
    local IFS=' '
    printf "publish %s\\n" "$*" >> "{events_log}"
    return {pub_rc}
}}
clear_resume_stage() {{
    local IFS=' '
    printf "clear %s\\n" "$*" >> "{events_log}"
    return {clr_rc}
}}
handoff_resume_stage "/tmp/dir" "prof" "rid-9" "seed-ready" {prior_args}
"""
                    res = _run_bash(script)
                    self.assertEqual(
                        res.returncode, expected_rc, msg=res.stderr
                    )
                    events = events_log.read_text(encoding="utf-8").splitlines()
                    expected = ["publish /tmp/dir prof rid-9 seed-ready"]
                    if pub_rc == 0 and priors:
                        expected.append(
                            "clear prof rid-9 " + " ".join(priors)
                        )
                    self.assertEqual(events, expected)
                    if pub_rc == 0 and clr_rc != 0 and priors:
                        self.assertIn(
                            "continuing seed-ready handoff", res.stderr
                        )

        bootstrap_text = BOOTSTRAP_SH.read_text(encoding="utf-8")
        self.assertNotIn("publish_resume_stage", bootstrap_text)
        self.assertNotIn("clear_resume_stage", bootstrap_text)
        self.assertEqual(bootstrap_text.count("handoff_resume_stage"), 2)

        lifecycle_text = lifecycle_sh.read_text(encoding="utf-8")
        self.assertEqual(lifecycle_text.count("clear_resume_stage "), 2)


if __name__ == "__main__":
    unittest.main()
