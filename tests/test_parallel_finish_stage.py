#!/usr/bin/env python3
"""Tests for concurrent binpkg upload, stage archiving, and resume cleanup."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_SH = REPO_ROOT / "lib" / "common.sh"
BUILD_SH = REPO_ROOT / "lib" / "build.sh"


def _run_bash(
    script: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Execute a bash snippet with strict mode enabled."""
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        capture_output=True,
        env=run_env,
        text=True,
    )


def _prepare_isolated_workdir(root: Path) -> tuple[Path, Path, Path]:
    """Create an isolated WORK_DIR so BUILD_DIR stays inside root."""
    work_dir = root / "work"
    lib_dir = work_dir / "lib"
    lib_dir.mkdir(parents=True)
    common_copy = lib_dir / "common.sh"
    build_copy = lib_dir / "build.sh"
    shutil.copy2(COMMON_SH, common_copy)
    shutil.copy2(BUILD_SH, build_copy)
    for subdir in ("config", "keys", "portage"):
        os.symlink(REPO_ROOT / subdir, work_dir / subdir)
    return work_dir / "build", common_copy, build_copy


def _base_s3_prelude(common_sh: Path, build_sh: Path) -> str:
    """Return common strict-mode bash prelude sourcing isolated libraries."""
    return f"""
required_commands=()
S3_ACCESS_KEY_ID="test-key"
S3_BUCKET_NAME="test-bucket"
S3_ENDPOINT="https://s3.example.invalid"
S3_REGION="us-east-1"
S3_RO_SECRET_ACCESS_KEY="test-secret"
source "{common_sh}"
source "{build_sh}"
"""


def _assert_pid_exited(test_case: unittest.TestCase, pid: int) -> None:
    """Verify a process has terminated within a short grace period."""
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    test_case.fail(f"Process {pid} remained alive after cancellation")


class TestParallelFinishStageBuild(unittest.TestCase):
    def test_binpkg_upload_overlaps_with_publish_stage_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"
            phase_sleep = 0.35

            script = _base_s3_prelude(common_sh, build_sh) + f"""
printf "parent=%s\\n" "${{BASHPID}}" > "{pids_log}"

unmount_repos() {{ printf "unmount_repos\\n" >> "{events_log}"; }}
remove_portage_configuration() {{
    printf "remove_portage_configuration\\n" >> "{events_log}"
}}
unmount_signing_keys() {{
    printf "unmount_signing_keys\\n" >> "{events_log}"
}}
upload_mounted_binary_packages() {{
    printf "upload_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    printf "start upload\\n" >> "{events_log}"
    sleep {phase_sleep}
    printf "end upload\\n" >> "{events_log}"
}}
publish_stage_archive() {{
    printf "publish_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    printf "start publish\\n" >> "{events_log}"
    sleep {phase_sleep}
    printf "end publish\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    shift 2
    printf "clear_resume_stage %s\\n" "$*" >> "{events_log}"
}}
force_remove() {{
    printf "force_remove %s\\n" "$1" >> "{events_log}"
}}

finish_stage_build "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "99999" "stage3" "stage3-init" "stage1"
"""
            start = time.monotonic()
            res = _run_bash(script)
            elapsed = time.monotonic() - start

            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertLess(
                elapsed,
                phase_sleep * 1.85,
                msg=(
                    f"Expected overlap (< {phase_sleep * 1.85:.2f}s), "
                    f"got {elapsed:.2f}s"
                ),
            )

            events = events_log.read_text(encoding="utf-8").splitlines()
            first_work = min(
                events.index("start upload"), events.index("start publish")
            )
            self.assertLess(events.index("unmount_repos"), first_work)
            self.assertLess(
                events.index("remove_portage_configuration"), first_work
            )
            self.assertLess(events.index("unmount_signing_keys"), first_work)

            unmount_idx = events.index("unmount_binary_packages")
            self.assertLess(events.index("end upload"), unmount_idx)
            self.assertLess(events.index("end publish"), unmount_idx)

            clear_event = "clear_resume_stage stage3 stage3-init stage1"
            self.assertIn(clear_event, events)
            self.assertLess(unmount_idx, events.index(clear_event))

            pids = dict(
                line.split("=", 1)
                for line in pids_log.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(pids["publish_pid"], pids["parent"])
            self.assertNotEqual(pids["upload_pid"], pids["parent"])

    def test_clear_resume_stage_overlaps_with_force_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            phase_sleep = 0.35

            script = _base_s3_prelude(common_sh, build_sh) + f"""
unmount_repos() {{ :; }}
remove_portage_configuration() {{ :; }}
unmount_signing_keys() {{ :; }}
upload_mounted_binary_packages() {{ :; }}
publish_stage_archive() {{ :; }}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    printf "start clear\\n" >> "{events_log}"
    sleep {phase_sleep}
    printf "end clear\\n" >> "{events_log}"
}}
force_remove() {{
    if [[ "$1" == "{stage_dir}" ]]; then
        printf "start remove_stage\\n" >> "{events_log}"
        sleep {phase_sleep}
        printf "end remove_stage\\n" >> "{events_log}"
    else
        printf "remove_criu\\n" >> "{events_log}"
    fi
}}

finish_stage_build "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "99999" "stage3"
printf "after_finish\\n" >> "{events_log}"
"""
            start = time.monotonic()
            res = _run_bash(script)
            elapsed = time.monotonic() - start

            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertLess(
                elapsed,
                phase_sleep * 1.85,
                msg=(
                    f"Expected clear/remove overlap (< {phase_sleep * 1.85:.2f}"
                    f"s), got {elapsed:.2f}s"
                ),
            )

            events = events_log.read_text(encoding="utf-8").splitlines()
            unmount_idx = events.index("unmount_binary_packages")
            self.assertLess(unmount_idx, events.index("start clear"))
            self.assertLess(unmount_idx, events.index("start remove_stage"))
            self.assertLess(
                events.index("end clear"), events.index("after_finish")
            )
            self.assertIn("remove_criu", events)

    def test_package_only_build_runs_foreground_upload_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"

            script = _base_s3_prelude(common_sh, build_sh) + f"""
printf "parent=%s\\n" "${{BASHPID}}" > "{pids_log}"

unmount_repos() {{ printf "unmount_repos\\n" >> "{events_log}"; }}
remove_portage_configuration() {{
    printf "remove_portage_configuration\\n" >> "{events_log}"
}}
unmount_signing_keys() {{
    printf "unmount_signing_keys\\n" >> "{events_log}"
}}
upload_mounted_binary_packages() {{
    printf "upload_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    printf "upload\\n" >> "{events_log}"
}}
publish_stage_archive() {{
    printf "publish_called\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    shift 2
    printf "clear %s\\n" "$*" >> "{events_log}"
}}
force_remove() {{
    printf "remove %s\\n" "$1" >> "{events_log}"
}}

finish_stage_build "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "12345" ""
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertNotIn("publish_called", events)
            self.assertLess(
                events.index("unmount_signing_keys"), events.index("upload")
            )
            self.assertLess(
                events.index("upload"), events.index("unmount_binary_packages")
            )
            self.assertIn("clear stage3", events)
            self.assertIn(f"remove {stage_dir}", events)

            pids = dict(
                line.split("=", 1)
                for line in pids_log.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(pids["upload_pid"], pids["parent"])

    def test_publish_failure_cancels_worker_and_skips_resume_clear(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"

            script = _base_s3_prelude(common_sh, build_sh) + f"""
unmount_repos() {{ :; }}
remove_portage_configuration() {{ :; }}
unmount_signing_keys() {{ :; }}
upload_mounted_binary_packages() {{
    printf "worker=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    sleep 30 &
    printf "child=%s\\n" "$!" >> "{pids_log}"
    wait
}}
publish_stage_archive() {{
    sleep 0.15
    return 42
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    printf "clear_resume_stage\\n" >> "{events_log}"
}}
force_remove() {{
    printf "force_remove\\n" >> "{events_log}"
}}

finish_stage_build "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "12345" "stage3"
"""
            start = time.monotonic()
            res = _run_bash(script)
            elapsed = time.monotonic() - start

            self.assertEqual(res.returncode, 42, msg=res.stderr)
            self.assertLess(elapsed, 5.0)

            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("unmount_binary_packages", events)
            self.assertNotIn("clear_resume_stage", events)
            self.assertNotIn("force_remove", events)

            pids = dict(
                line.split("=", 1)
                for line in pids_log.read_text(encoding="utf-8").splitlines()
            )
            _assert_pid_exited(self, int(pids["worker"]))
            _assert_pid_exited(self, int(pids["child"]))

    def test_upload_failure_unmounts_binpkgs_and_skips_resume_clear(
        self,
    ) -> None:
        for publish_stage, expected_rc in (("stage3", 17), ("", 19)):
            with self.subTest(publish_stage=publish_stage):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = _prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    events_log = root / "events.log"

                    script = _base_s3_prelude(common_sh, build_sh) + f"""
unmount_repos() {{ :; }}
remove_portage_configuration() {{ :; }}
unmount_signing_keys() {{ :; }}
upload_mounted_binary_packages() {{
    printf "upload_fail\\n" >> "{events_log}"
    return {expected_rc}
}}
publish_stage_archive() {{
    printf "publish_ok\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    printf "clear_resume_stage\\n" >> "{events_log}"
}}
force_remove() {{
    printf "force_remove\\n" >> "{events_log}"
}}

finish_stage_build "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "12345" "{publish_stage}"
"""
                    res = _run_bash(script)
                    self.assertEqual(
                        res.returncode, expected_rc, msg=res.stderr
                    )

                    events = events_log.read_text(encoding="utf-8").splitlines()
                    self.assertIn("upload_fail", events)
                    self.assertIn("unmount_binary_packages", events)
                    self.assertNotIn("clear_resume_stage", events)
                    self.assertNotIn("force_remove", events)


class TestBootstrapSingleBatchedResumeDelete(unittest.TestCase):
    def test_bootstrap_clears_all_five_resume_stages_in_one_delete(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            (repo_dir / "bin").mkdir(parents=True)
            (repo_dir / "lib").mkdir()
            (repo_dir / "config").mkdir()

            shutil.copy2(
                REPO_ROOT / "bin" / "bootstrap.sh",
                repo_dir / "bin" / "bootstrap.sh",
            )
            shutil.copy2(COMMON_SH, repo_dir / "lib" / "common.sh")
            shutil.copy2(
                REPO_ROOT / "config" / "env", repo_dir / "config" / "env"
            )
            (repo_dir / "bin" / "build.py").write_text(
                "#!/usr/bin/env python3\n", encoding="utf-8"
            )

            delete_log = root / "delete_calls.log"
            build_sh = BUILD_SH.read_text(encoding="utf-8")
            stubs = f"""
check_root() {{ :; }}
check_required_commands() {{ :; }}
ensure_ephemeral_gnupghome() {{ :; }}
cleanup_ephemeral_gnupghome() {{ :; }}
managed_cleanup_all() {{ exit "${{?}}"; }}
parse_profile() {{ printf "gentoo default/linux/amd64/23.0\\n"; }}
list_resume_objects() {{ :; }}
prepare_chroot_environment() {{
    mkdir --parents "${{SEED_DIR}}/tmp"
}}
configure_portage() {{ :; }}
mount_repos() {{ :; }}
unmount_repos() {{ :; }}
remove_portage_configuration() {{ :; }}
install_portage_gpg_key() {{ :; }}
install_secureboot_keys() {{ :; }}
unmount_signing_keys() {{ :; }}
start_binary_packages_mount() {{ :; }}
finish_binary_packages_mount() {{ :; }}
mount_binary_packages() {{ :; }}
unmount_binary_packages() {{ :; }}
upload_mounted_binary_packages() {{ :; }}
publish_stage_archive() {{ :; }}
chroot_run() {{
    if [[ "$1" != "${{STAGE_DIR}}" ]]; then
        mkdir --parents "${{SEED_STAGE_BIND_DIR}}/var/cache/edb"
    fi
    return 0
}}
s3_rclone_delete_files() {{
    shift
    local IFS=" "
    printf "%s\\n" "$*" >> "{delete_log}"
}}
"""
            (repo_dir / "lib" / "build.sh").write_text(
                build_sh + "\n" + stubs, encoding="utf-8"
            )

            now = int(time.time())
            env = os.environ.copy()
            env.update(
                {
                    "S3_ACCESS_KEY_ID": "test-key",
                    "S3_BUCKET_NAME": "test-bucket",
                    "S3_ENDPOINT": "https://s3.example.invalid",
                    "S3_REGION": "us-east-1",
                    "S3_RO_SECRET_ACCESS_KEY": "test-secret",
                }
            )
            res = subprocess.run(
                [
                    "bash",
                    str(repo_dir / "bin" / "bootstrap.sh"),
                    "--profile",
                    "gentoo:default/linux/amd64/23.0",
                    "--seed-stage",
                    "gentoo:default/linux/amd64/23.0",
                    "--timeout",
                    "330m",
                    "--start-time",
                    str(now - 60),
                    "--resume-id",
                    "77777",
                ],
                capture_output=True,
                check=False,
                env=env,
                text=True,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            delete_calls = delete_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(delete_calls), 1, msg=delete_calls)
            deleted_files = delete_calls[0].split()
            slug = "default-linux-amd64-23.0"
            expected = []
            for stage in (
                "stage3",
                "stage3-init",
                "stage1",
                "seed-ready",
                "seed-update",
            ):
                base = f"{stage}-{slug}-resume-77777.img.tar.zst.gpg"
                expected.extend([base, f"{base}.sig"])
            self.assertEqual(deleted_files, expected)


if __name__ == "__main__":
    unittest.main()
