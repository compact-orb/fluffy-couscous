#!/usr/bin/env python3
"""Tests for relocated binpkg overlay and concurrent timeout handoff."""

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


class TestParallelTimeoutHandoff(unittest.TestCase):
    def test_timeout_overlaps_binpkg_upload_with_publish_resume_stage(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"
            phase_sleep = 0.35

            script = _base_s3_prelude(common_sh, build_sh) + f"""
printf "parent=%s\\n" "${{BASHPID}}" > "{pids_log}"

unmount_binary_packages_chroot() {{
    printf "unmount_binary_packages_chroot\\n" >> "{events_log}"
}}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
}}
upload_mounted_binary_packages() {{
    printf "upload_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    printf "start upload\\n" >> "{events_log}"
    sleep {phase_sleep}
    printf "end upload\\n" >> "{events_log}"
}}
publish_resume_stage() {{
    printf "publish_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    printf "start publish\\n" >> "{events_log}"
    sleep {phase_sleep}
    printf "end publish\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "99999"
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
            self.assertLess(
                events.index("unmount_binary_packages_chroot"), first_work
            )
            self.assertLess(events.index("unmount_repos"), first_work)

            unmount_idx = events.index("unmount_binary_packages")
            self.assertLess(events.index("end upload"), unmount_idx)
            self.assertLess(events.index("end publish"), unmount_idx)

            pids = dict(
                line.split("=", 1)
                for line in pids_log.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(pids["publish_pid"], pids["parent"])
            self.assertNotEqual(pids["upload_pid"], pids["parent"])

    def test_publish_resume_failure_cancels_upload_and_unmounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"

            script = _base_s3_prelude(common_sh, build_sh) + f"""
unmount_binary_packages_chroot() {{
    printf "unmount_binary_packages_chroot\\n" >> "{events_log}"
}}
unmount_repos() {{ printf "unmount_repos\\n" >> "{events_log}"; }}
upload_mounted_binary_packages() {{
    printf "worker=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    sleep 30 &
    printf "child=%s\\n" "$!" >> "{pids_log}"
    wait
}}
publish_resume_stage() {{
    sleep 0.15
    return 42
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
upload_portage_failure_logs() {{ :; }}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "12345"
"""
            start = time.monotonic()
            res = _run_bash(script)
            elapsed = time.monotonic() - start

            self.assertEqual(res.returncode, 42, msg=res.stderr)
            self.assertLess(elapsed, 5.0)

            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("unmount_binary_packages_chroot", events)
            self.assertIn("unmount_binary_packages", events)

            pids = dict(
                line.split("=", 1)
                for line in pids_log.read_text(encoding="utf-8").splitlines()
            )
            _assert_pid_exited(self, int(pids["worker"]))
            _assert_pid_exited(self, int(pids["child"]))

    def test_upload_failure_during_timeout_unmounts_and_exits_nonzero(
        self,
    ) -> None:
        for resume_id, expected_rc in (("12345", 17), ("", 19)):
            with self.subTest(resume_id=resume_id):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = _prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    events_log = root / "events.log"

                    script = _base_s3_prelude(common_sh, build_sh) + f"""
unmount_binary_packages_chroot() {{
    printf "unmount_binary_packages_chroot\\n" >> "{events_log}"
}}
unmount_repos() {{ :; }}
upload_mounted_binary_packages() {{
    printf "upload_fail\\n" >> "{events_log}"
    return {expected_rc}
}}
publish_resume_stage() {{
    printf "publish_ok\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
upload_portage_failure_logs() {{ :; }}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "{resume_id}"
"""
                    res = _run_bash(script)
                    self.assertEqual(
                        res.returncode, expected_rc, msg=res.stderr
                    )
                    events = events_log.read_text(encoding="utf-8").splitlines()
                    self.assertIn("upload_fail", events)
                    self.assertIn("unmount_binary_packages", events)

    def test_timeout_without_resume_id_runs_foreground_upload_and_exits_124(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"

            script = _base_s3_prelude(common_sh, build_sh) + f"""
printf "parent=%s\\n" "${{BASHPID}}" > "{pids_log}"

unmount_binary_packages_chroot() {{
    printf "unmount_binary_packages_chroot\\n" >> "{events_log}"
}}
unmount_repos() {{ printf "unmount_repos\\n" >> "{events_log}"; }}
upload_mounted_binary_packages() {{
    printf "upload_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    printf "upload\\n" >> "{events_log}"
}}
publish_resume_stage() {{
    printf "publish_called\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" ""
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 124, msg=res.stderr)

            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertNotIn("publish_called", events)
            self.assertLess(
                events.index("unmount_binary_packages_chroot"),
                events.index("upload"),
            )
            self.assertLess(
                events.index("upload"), events.index("unmount_binary_packages")
            )

            pids = dict(
                line.split("=", 1)
                for line in pids_log.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(pids["upload_pid"], pids["parent"])


class TestRelocatedBinpkgOverlayLayout(unittest.TestCase):
    def test_default_host_dir_lives_outside_build_dir_and_cleans_up(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = _prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            state_log = root / "state.log"
            mount_log = root / "mount.log"

            script = _base_s3_prelude(common_sh, build_sh) + f"""
_PROC_MOUNTS_FILE="{proc_mounts}"
rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        return 0
    fi
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}
mount() {{
    local IFS=" "
    printf "%s\\n" "$*" >> "{mount_log}"
    local target="${{*: -1}}"
    printf "overlay %s overlay rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}
umount() {{
    local target="${{*: -1}}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
finish_binary_packages_mount "{stage_dir}"
host_dir="$(get_host_binpkgs_dir)"
printf "host_dir=%s\\n" "${{host_dir}}" > "{state_log}"
for sub in lower upper work merged; do
    if [[ ! -d "${{host_dir}}/${{sub}}" ]]; then
        exit 91
    fi
done
unmount_binary_packages_chroot
if [[ "$(<"{proc_mounts}")" == *" {stage_dir}/var/cache/binpkgs "* ]]; then
    exit 92
fi
if [[ "$(<"{proc_mounts}")" != *" ${{host_dir}}/merged "* ]]; then
    exit 93
fi
if [[ "$(<"{proc_mounts}")" != *" ${{host_dir}}/lower "* ]]; then
    exit 94
fi
unmount_binary_packages
"""
            res = _run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            state = dict(
                line.split("=", 1)
                for line in state_log.read_text(encoding="utf-8").splitlines()
            )
            host_dir = Path(state["host_dir"])
            self.assertNotIn(str(build_dir), str(host_dir))
            self.assertFalse((build_dir / "binpkgs").exists())
            self.assertFalse(host_dir.exists())
            self.assertEqual(proc_mounts.read_text(encoding="utf-8"), "")

            mount_lines = mount_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(mount_lines), 2, msg=mount_lines)
            self.assertIn("--types overlay overlay", mount_lines[0])
            self.assertTrue(mount_lines[0].endswith(f"{host_dir}/merged"))
            self.assertEqual(
                mount_lines[1],
                f"--bind {host_dir}/merged {stage_dir}/var/cache/binpkgs",
            )


if __name__ == "__main__":
    unittest.main()
