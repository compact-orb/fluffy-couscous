#!/usr/bin/env python3
"""Offline unit tests for hardened cleanup handlers and resource helpers."""

import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile
import unittest

try:
    from tests.helpers import (
        REPO_ROOT,
        base_s3_prelude,
        bash_prelude,
        prepare_isolated_workdir,
        run_bash,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        base_s3_prelude,
        bash_prelude,
        prepare_isolated_workdir,
        run_bash,
    )


def _find_block_devices(count: int) -> list[str]:
    devices: list[str] = []
    dev_dir = Path("/dev")
    for candidate in sorted(dev_dir.glob("loop[0-9]*")):
        try:
            if stat.S_ISBLK(candidate.stat().st_mode):
                devices.append(str(candidate))
                if len(devices) == count:
                    return devices
        except OSError:
            continue
    return devices


class CleanupAndResourceHardeningTests(unittest.TestCase):
    def test_managed_cleanup_all_preserves_exit_code_and_cleans_secrets(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            secret_file = root / "secret.key"
            secret_file.write_text("top-secret\n", encoding="utf-8")
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh)}
register_secret_temp_file "{secret_file}"
failing_hook() {{
    printf "hook %s\\n" "$1" >> "{events_log}"
    return 9
}}
register_failure_hook failing_hook

cancel_ebuild_repositories_download() {{
    printf "cancel_repos\\n" >> "{events_log}"
    return 1
}}
managed_cryptsetup_close_all() {{
    printf "crypt_close\\n" >> "{events_log}"
    return 1
}}
managed_losetup_detach_all() {{
    printf "loop_detach\\n" >> "{events_log}"
    return 1
}}
cleanup_ephemeral_gnupghome() {{
    printf "gpg_cleanup\\n" >> "{events_log}"
    return 1
}}
cleanup_temp_paths() {{
    printf "temp_cleanup\\n" >> "{events_log}"
    return 1
}}

exit 42
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 42, msg=res.stderr)
            self.assertFalse(secret_file.exists())
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                events,
                [
                    "hook 42",
                    "cancel_repos",
                    "crypt_close",
                    "loop_detach",
                    "gpg_cleanup",
                    "temp_cleanup",
                ],
            )
            self.assertIn(
                "Cleanup failure hook failing_hook failed", res.stderr
            )
            self.assertIn("Failed to detach loop devices", res.stderr)

    def test_handle_build_failure_guards_steps_and_preserves_exit_code(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            criu_dir = build_dir / ".stage.criu"
            criu_dir.mkdir(mode=0o700)
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
clear_resume_stage() {{
    printf "clear_resume_stage\\n" >> "{events_log}"
    return 1
}}
upload_mounted_binary_packages() {{
    printf "upload_binpkgs\\n" >> "{events_log}"
    return 1
}}
unmount_binary_packages() {{
    printf "unmount_binpkgs\\n" >> "{events_log}"
    return 1
}}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
    return 1
}}
unmount_signing_keys() {{
    printf "unmount_keys\\n" >> "{events_log}"
    return 1
}}
remove_portage_configuration() {{
    printf "remove_portage\\n" >> "{events_log}"
    return 1
}}
upload_portage_failure_logs() {{
    printf "upload_logs %s\\n" "$1" >> "{events_log}"
    return 1
}}

handle_build_failure "{stage_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "resume-1" 37
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 37, msg=res.stderr)
            self.assertFalse(stage_dir.exists())
            self.assertFalse(criu_dir.exists())
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                events[:7],
                [
                    "clear_resume_stage",
                    "upload_binpkgs",
                    "unmount_binpkgs",
                    "unmount_repos",
                    "unmount_keys",
                    "remove_portage",
                    "upload_logs 37",
                ],
            )
            self.assertIn("Failed to upload built binary packages", res.stderr)
            self.assertIn("Failed to unmount binary packages", res.stderr)

    def test_wait_for_binpkg_refresh_job_times_out_and_stops_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            rc_log = root / "rc.log"

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
BINPKG_REFRESH_TIMEOUT_SECONDS=1
_BINPKG_REFRESH_POLL_INTERVAL="0.05"

rclone() {{
    local IFS=" "
    printf "%s\\n" "$*" >> "{rc_log}"
    if [[ "$*" == *"job/status"* ]]; then
        printf '{{"finished": false, "success": false}}\\n'
    fi
    return 0
}}

_wait_for_binpkg_refresh_job "{root}/rc.sock" "77"
"""
            res = run_bash(script, timeout=15.0)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(
                "Timed out waiting for binary packages refresh", res.stderr
            )
            rc_calls = rc_log.read_text(encoding="utf-8")
            self.assertIn("job/stop jobid=77", rc_calls)

    def test_finish_binary_packages_mount_times_out_and_kills_worker(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            pid_file = root / "worker.pid"

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
BINPKG_REFRESH_TIMEOUT_SECONDS=1
_BINPKG_REFRESH_POLL_INTERVAL="0.05"

sleep 30 &
_binpkg_refresh_pid="${{!}}"
printf "%s\\n" "${{_binpkg_refresh_pid}}" > "{pid_file}"

finish_binary_packages_mount "{stage_dir}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(
                "Timed out waiting for binary packages refresh", res.stderr
            )
            worker_pid = int(pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(worker_pid, 0)

    def test_unmount_binary_packages_terminates_wedged_rclone_mount(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            pid_file = root / "mount.pid"
            mock_bin = root / "mock_bin"
            mock_bin.mkdir()
            rclone_mock = mock_bin / "rclone"
            rclone_mock.write_text(
                f"""#!/usr/bin/env bash
if [[ " $* " == *" mount "* ]]; then
    target="${{*: -1}}"
    printf "%s\\n" "$$" > "{pid_file}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    exec sleep 30
fi
exit 0
""",
                encoding="utf-8",
            )
            rclone_mock.chmod(0o755)

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
export PATH="{mock_bin}:${{PATH}}"
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_MOUNT_TIMEOUT_TICKS=50

umount() {{
    return 1
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
rc=0
unmount_binary_packages || rc="${{?}}"
printf "unmount_rc=%s\\n" "${{rc}}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("unmount_rc=1", res.stdout)
            self.assertIn("Terminating wedged rclone mount process", res.stderr)
            mount_pid = int(pid_file.read_text(encoding="utf-8").strip())
            try:
                os.kill(mount_pid, 0)
            except ProcessLookupError:
                pass
            else:
                os.kill(mount_pid, signal.SIGKILL)
                self.fail(f"rclone mount PID {mount_pid} was not terminated")

    def test_unmount_binary_packages_returns_zero_after_wedged_recovery(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            pid_file = root / "mount.pid"
            mock_bin = root / "mock_bin"
            mock_bin.mkdir()
            rclone_mock = mock_bin / "rclone"
            rclone_mock.write_text(
                f"""#!/usr/bin/env bash
if [[ " $* " == *" mount "* ]]; then
    target="${{*: -1}}"
    printf "%s\\n" "$$" > "{pid_file}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    exec sleep 30
fi
exit 0
""",
                encoding="utf-8",
            )
            rclone_mock.chmod(0o755)

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
export PATH="{mock_bin}:${{PATH}}"
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_MOUNT_TIMEOUT_TICKS=50
umount_attempts=0

umount() {{
    local target="${{*: -1}}"
    umount_attempts=$(( umount_attempts + 1 ))
    if (( umount_attempts == 1 )); then
        return 1
    fi
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
    return 0
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
unmount_binary_packages
printf "umount_attempts=%s\\n" "${{umount_attempts}}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("umount_attempts=2", res.stdout)
            self.assertIn("Terminating wedged rclone mount process", res.stderr)
            self.assertFalse(host_binpkgs.exists())
            mount_pid = int(pid_file.read_text(encoding="utf-8").strip())
            try:
                os.kill(mount_pid, 0)
            except ProcessLookupError:
                pass
            else:
                os.kill(mount_pid, signal.SIGKILL)
                self.fail(f"rclone mount PID {mount_pid} was not terminated")

    def test_unmount_binary_packages_preserves_chroot_unmount_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            chroot_binpkgs = root / "stage" / "var" / "cache" / "binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            pid_file = root / "mount.pid"
            mock_bin = root / "mock_bin"
            mock_bin.mkdir()
            rclone_mock = mock_bin / "rclone"
            rclone_mock.write_text(
                f"""#!/usr/bin/env bash
if [[ " $* " == *" mount "* ]]; then
    target="${{*: -1}}"
    printf "%s\\n" "$$" > "{pid_file}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    exec sleep 30
fi
exit 0
""",
                encoding="utf-8",
            )
            rclone_mock.chmod(0o755)

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
export PATH="{mock_bin}:${{PATH}}"
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_MOUNT_TIMEOUT_TICKS=50
lower_attempts=0

umount() {{
    local target="${{*: -1}}"
    if [[ "${{target}}" == "{chroot_binpkgs}" ]]; then
        return 1
    fi
    lower_attempts=$(( lower_attempts + 1 ))
    if (( lower_attempts == 1 )); then
        return 1
    fi
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
    return 0
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
printf "overlay %s overlay rw 0 0\\n" "{chroot_binpkgs}" >> "{proc_mounts}"
_active_binpkg_chroot_mounts+=("{chroot_binpkgs}")
rc=0
unmount_binary_packages || rc="${{?}}"
printf "unmount_rc=%s\\n" "${{rc}}"
printf "lower_attempts=%s\\n" "${{lower_attempts}}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("unmount_rc=1", res.stdout)
            self.assertIn("lower_attempts=2", res.stdout)
            self.assertIn("Terminating wedged rclone mount process", res.stderr)
            mount_pid = int(pid_file.read_text(encoding="utf-8").strip())
            try:
                os.kill(mount_pid, 0)
            except ProcessLookupError:
                pass
            else:
                os.kill(mount_pid, signal.SIGKILL)
                self.fail(f"rclone mount PID {mount_pid} was not terminated")

    def test_adopted_prewarmed_mount_terminates_wedged_daemon_and_recovers(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            lowerdir = host_binpkgs / "lower"
            lowerdir.mkdir(parents=True)
            pid_file = host_binpkgs / "rclone-mount.pid"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text(
                f"rclone {lowerdir} fuse.rclone ro 0 0\n",
                encoding="utf-8",
            )

            daemon = subprocess.Popen(
                ["sleep", "30"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                pid_file.write_text(f"{daemon.pid}\n", encoding="utf-8")
                prelude = bash_prelude(
                    common_sh=common_sh,
                    build_sh=build_sh,
                    pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
                )
                script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
umount_attempts=0

umount() {{
    local target="${{*: -1}}"
    umount_attempts=$(( umount_attempts + 1 ))
    if (( umount_attempts == 1 )); then
        return 1
    fi
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
    return 0
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
printf "adopted_pid=%s\\n" "${{_binpkg_mount_pid}}"
unmount_binary_packages
printf "umount_attempts=%s\\n" "${{umount_attempts}}"
"""
                res = run_bash(script, timeout=15.0)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertIn(f"adopted_pid={daemon.pid}", res.stdout)
                self.assertIn("umount_attempts=2", res.stdout)
                self.assertIn(
                    "Terminating wedged rclone mount process", res.stderr
                )
                self.assertFalse(pid_file.exists())
                self.assertFalse(host_binpkgs.exists())
                daemon.wait(timeout=5.0)
            finally:
                if daemon.poll() is None:
                    daemon.kill()
                    daemon.wait(timeout=5.0)

    def test_adopt_prewarmed_mount_rejects_invalid_pid_file(self) -> None:
        for bad_pid in ("0", "00", "not-a-pid", "-5"):
            with self.subTest(bad_pid=bad_pid):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _, common_sh, build_sh = prepare_isolated_workdir(root)
                    host_binpkgs = root / "host-binpkgs"
                    lowerdir = host_binpkgs / "lower"
                    lowerdir.mkdir(parents=True)
                    pid_file = host_binpkgs / "rclone-mount.pid"
                    pid_file.write_text(f"{bad_pid}\n", encoding="utf-8")
                    proc_mounts = root / "proc_mounts"
                    proc_mounts.write_text(
                        f"rclone {lowerdir} fuse.rclone ro 0 0\n",
                        encoding="utf-8",
                    )

                    prelude = bash_prelude(
                        common_sh=common_sh,
                        build_sh=build_sh,
                        pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
                    )
                    script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
"""
                    res = run_bash(script, timeout=15.0)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("Invalid rclone mount PID", res.stderr)
                    self.assertFalse(pid_file.exists())

    def test_prepare_target_subvolumes_unmounts_on_btrfs_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh)}
_PROC_MOUNTS_FILE="{proc_mounts}"

mount() {{
    local target="${{*: -1}}"
    printf "mount %s\\n" "${{target}}" >> "{events_log}"
    printf "/dev/fake %s btrfs rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}
umount() {{
    local target="${{*: -1}}"
    printf "umount %s\\n" "${{target}}" >> "{events_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}
btrfs() {{
    printf "btrfs %s\\n" "$*" >> "{events_log}"
    return 1
}}

prepare_target_subvolumes "/dev/fake"
"""
            res = run_bash(script, timeout=15.0)
            self.assertNotEqual(res.returncode, 0)
            events = events_log.read_text(encoding="utf-8").splitlines()
            mount_lines = [e for e in events if e.startswith("mount ")]
            umount_lines = [e for e in events if e.startswith("umount ")]
            self.assertEqual(len(mount_lines), 1, msg=events)
            self.assertEqual(len(umount_lines), 1, msg=events)
            mount_target = mount_lines[0].split(" ", 1)[1]
            self.assertEqual(
                mount_target,
                umount_lines[0].split(" ", 1)[1],
            )
            self.assertEqual(proc_mounts.read_text(encoding="utf-8"), "")
            self.assertFalse(Path(mount_target).exists())

    def test_managed_losetup_detach_retries_and_fails_closed(self) -> None:
        devs = _find_block_devices(1)
        if not devs:
            self.skipTest("No block device available in /dev")
        loop_dev = devs[0]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            attempts_file = root / "attempts.log"

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
_LOSETUP_DETACH_RETRIES=3
_LOSETUP_DETACH_RETRY_DELAY="0.02"
_active_loop_devices=("{loop_dev}")
_test_mounts=()

fstrim() {{ return 0; }}
btrfs() {{ return 0; }}
sync() {{ return 0; }}
udevadm() {{ return 0; }}
losetup() {{
    printf "detach %s\\n" "$*" >> "{attempts_file}"
    return 1
}}

rc=0
finalize_target_image "{root}" "_test_mounts" "{loop_dev}" || rc="${{?}}"
printf "finalize_rc=%s\\n" "${{rc}}"
printf "tracked=%s\\n" "${{_active_loop_devices[*]}}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("finalize_rc=1", res.stdout)
            self.assertIn(f"tracked={loop_dev}", res.stdout)
            attempts = attempts_file.read_text(encoding="utf-8").splitlines()
            # 3 retries in finalize_target_image + 1 attempt in EXIT trap
            self.assertGreaterEqual(len(attempts), 3, msg=attempts)
            self.assertIn(
                f"Failed to detach loop device {loop_dev}", res.stderr
            )

    def test_wait_for_partition_devices_and_cloud_builders(self) -> None:
        devs = _find_block_devices(2)
        if len(devs) < 2:
            self.skipTest("Need two block devices in /dev")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            missing_p1 = root / "missing-p1"
            missing_p2 = root / "missing-p2"

            ok_script = f"""
{bash_prelude(common_sh=common_sh)}
PARTITION_READY_TIMEOUT_SECONDS=1
_PARTITION_READY_POLL_INTERVAL="0.05"
partx() {{ return 1; }}
udevadm() {{ return 0; }}

wait_for_partition_devices "{devs[0]}" "{devs[0]}" "{devs[1]}"
"""
            ok_res = run_bash(ok_script, timeout=15.0)
            self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)
            self.assertIn("partx --update failed", ok_res.stderr)

            fail_script = f"""
{bash_prelude(common_sh=common_sh)}
PARTITION_READY_TIMEOUT_SECONDS=1
_PARTITION_READY_POLL_INTERVAL="0.05"
partx() {{ return 0; }}
udevadm() {{ return 0; }}

wait_for_partition_devices "{devs[0]}" "{missing_p1}" "{missing_p2}"
"""
            fail_res = run_bash(fail_script, timeout=15.0)
            self.assertNotEqual(fail_res.returncode, 0)
            self.assertIn(
                "Timed out waiting for partition block devices", fail_res.stderr
            )
            self.assertIn(str(missing_p1), fail_res.stderr)
            self.assertIn(str(missing_p2), fail_res.stderr)

        for script_name in ("build-gce.sh", "build-oci.sh"):
            text = (REPO_ROOT / "bin" / script_name).read_text(encoding="utf-8")
            self.assertIn("build_cloud_disk_image", text)
            self.assertNotIn("partx --update", text)

        images_sh = (
            REPO_ROOT / "lib" / "build" / "cloud-image.sh"
        ).read_text(encoding="utf-8")
        helper_start = images_sh.index("_cloud_image_prepare_disk() {")
        helper_end = images_sh.index("\n}\n", helper_start)
        helper_body = images_sh[helper_start:helper_end]
        self.assertIn("wait_for_partition_devices", helper_body)
        self.assertLess(
            helper_body.index("wait_for_partition_devices"),
            helper_body.index("mkfs.fat -F 32"),
        )
        self.assertNotIn("partx --update", images_sh)

    def test_managed_unmount_all_logs_remaining_mountpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            proc_mounts = root / "proc_mounts"
            mnt_ok = root / "mnt-ok"
            mnt_busy1 = root / "mnt-busy-1"
            mnt_busy2 = root / "mnt-busy-2"
            proc_mounts.write_text(
                f"tmpfs {mnt_ok} tmpfs rw 0 0\n"
                f"tmpfs {mnt_busy1} tmpfs rw 0 0\n"
                f"tmpfs {mnt_busy2} tmpfs rw 0 0\n",
                encoding="utf-8",
            )

            script = f"""
{bash_prelude(common_sh=common_sh)}
_PROC_MOUNTS_FILE="{proc_mounts}"
umount() {{
    local target="${{*: -1}}"
    if [[ "${{target}}" == "{mnt_ok}" ]]; then
        return 0
    fi
    return 32
}}
test_mounts=("{mnt_ok}" "{mnt_busy1}" "{mnt_busy2}")
managed_unmount_all test_mounts
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 32, msg=res.stderr)
            expected_err = (
                "Failed to unmount one or more filesystems: "
                f"{mnt_busy2} {mnt_busy1}"
            )
            self.assertIn(expected_err, res.stderr)
            self.assertNotIn(str(mnt_ok), res.stderr)

    def test_managed_cryptsetup_close_skips_untracked_block_device(
        self,
    ) -> None:
        devs = _find_block_devices(1)
        if not devs:
            self.skipTest("No block device available in /dev")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            mapper_dir = root / "mapper"
            mapper_dir.mkdir()
            (mapper_dir / "root").symlink_to(devs[0])
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh)}
_CRYPTSETUP_MAPPER_DIR="{mapper_dir}"

udevadm() {{
    printf "udevadm %s\\n" "$*" >> "{events_log}"
}}
cryptsetup() {{
    printf "cryptsetup %s\\n" "$*" >> "{events_log}"
}}

managed_cryptsetup close "root"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertFalse(events_log.exists())

    def test_managed_cryptsetup_open_close_untracks_and_is_idempotent(
        self,
    ) -> None:
        devs = _find_block_devices(1)
        if not devs:
            self.skipTest("No block device available in /dev")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            mapper_dir = root / "mapper"
            mapper_dir.mkdir()
            (mapper_dir / "root").symlink_to(devs[0])
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh)}
_CRYPTSETUP_MAPPER_DIR="{mapper_dir}"

udevadm() {{
    printf "udevadm %s\\n" "$*" >> "{events_log}"
}}
cryptsetup() {{
    printf "cryptsetup %s\\n" "$*" >> "{events_log}"
}}

managed_cryptsetup open --key-file "{root}/key" "{devs[0]}" "root"
printf "after_open=%s\\n" "${{_active_crypt_devices[*]}}"
managed_cryptsetup close "root"
printf "after_close=%s\\n" "${{_active_crypt_devices[*]}}"
managed_cryptsetup close "root"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("after_open=root", res.stdout)
            self.assertIn("after_close=\n", res.stdout)
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                events,
                [
                    f"cryptsetup open --key-file {root}/key {devs[0]} root",
                    "udevadm settle",
                    "cryptsetup close root",
                ],
            )

    def test_managed_cryptsetup_close_failure_retains_tracking_for_cleanup(
        self,
    ) -> None:
        devs = _find_block_devices(1)
        if not devs:
            self.skipTest("No block device available in /dev")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            mapper_dir = root / "mapper"
            mapper_dir.mkdir()
            (mapper_dir / "root").symlink_to(devs[0])
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh)}
_CRYPTSETUP_MAPPER_DIR="{mapper_dir}"

udevadm() {{
    printf "udevadm %s\\n" "$*" >> "{events_log}"
}}
cryptsetup() {{
    printf "cryptsetup %s\\n" "$*" >> "{events_log}"
    if [[ "$1" == "close" ]]; then
        return 5
    fi
    return 0
}}

managed_cryptsetup open --key-file "{root}/key" "{devs[0]}" "root"
rc=0
managed_cryptsetup close "root" || rc="${{?}}"
printf "close_rc=%s\\n" "${{rc}}"
printf "tracked=%s\\n" "${{_active_crypt_devices[*]}}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("close_rc=5", res.stdout)
            self.assertIn("tracked=root", res.stdout)
            events = events_log.read_text(encoding="utf-8").splitlines()
            # Explicit close fails once, then EXIT trap retries via close_all.
            self.assertEqual(
                events,
                [
                    f"cryptsetup open --key-file {root}/key {devs[0]} root",
                    "udevadm settle",
                    "cryptsetup close root",
                    "udevadm settle",
                    "cryptsetup close root",
                ],
            )
            self.assertIn("Failed to close encrypted device root", res.stderr)

    def test_register_exit_hook_lifo_preserves_exit_code_and_cleans_temps(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            events_log = root / "events.log"
            secret_file = root / "secret.key"
            secret_file.write_text("secret\n", encoding="utf-8")
            tracked_file = root / "tracked.tmp"
            tracked_file.write_text("temp\n", encoding="utf-8")
            untracked_file = root / "untracked.tmp"
            untracked_file.write_text("keep\n", encoding="utf-8")

            script = f"""
{bash_prelude(common_sh=common_sh)}
register_secret_temp_file "{secret_file}"
register_temp_path "{tracked_file}"
register_temp_path "{untracked_file}"
unregister_temp_path "{untracked_file}"

hook_first() {{
    printf "first %s\\n" "$1" >> "{events_log}"
    return 0
}}
hook_second() {{
    printf "second %s\\n" "$1" >> "{events_log}"
    return 7
}}
register_exit_hook hook_first
register_exit_hook hook_second

exit 42
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 42, msg=res.stderr)
            self.assertFalse(secret_file.exists())
            self.assertFalse(tracked_file.exists())
            self.assertTrue(untracked_file.exists())
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(events, ["second 42", "first 42"])
            self.assertIn("Cleanup exit hook hook_second failed", res.stderr)

    def test_sigterm_upload_binpkgs_with_publish_deletes_mktemp_lists(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            upper_dir = root / "upper"
            upper_dir.mkdir()
            (upper_dir / "pkg.gpkg.tar").write_text("pkg", encoding="utf-8")
            (upper_dir / "Packages").write_text("idx", encoding="utf-8")
            worker_tmp = root / "worker-tmp"
            worker_tmp.mkdir()
            parent_tmp = root / "parent-keep.tmp"
            parent_tmp.write_text("parent", encoding="utf-8")
            ready_file = root / "rclone-started"

            script = f"""
{base_s3_prelude(common_sh, build_sh)}
export TMPDIR="{worker_tmp}"
register_temp_path "{parent_tmp}"

get_host_binpkgs_dir() {{
    printf '%s\\n' "{root}"
}}
_inspect_binpkg_upperdir() {{
    printf 'pkg.gpkg.tar\\n' > "$3"
    printf 'old.gpkg.tar\\n' > "$4"
    printf 'delta_delete\\n'
}}
s3_rclone() {{
    : > "{ready_file}"
    sleep 30
}}
unmount_binary_packages() {{ :; }}
failing_publish() {{
    local i=0
    while [[ ! -f "{ready_file}" && i -lt 100 ]]; do
        sleep 0.05
        i=$(( i + 1 ))
    done
    return 19
}}

rc=0
_upload_binpkgs_with_publish "{stage_dir}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" \\
    "Stage publish" failing_publish || rc="${{?}}"
printf "handoff_rc=%s\\n" "${{rc}}"
if [[ -f "{parent_tmp}" ]]; then
    printf "parent_exists=yes\\n"
fi
unregister_temp_path "{parent_tmp}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("handoff_rc=19", res.stdout)
            self.assertIn("parent_exists=yes", res.stdout)
            self.assertTrue(ready_file.exists())
            self.assertEqual(list(worker_tmp.iterdir()), [])
            self.assertTrue(parent_tmp.exists())

    def test_fetch_seed_stage_cleans_download_dir_on_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_tmp = root / "stage-tmp"
            stage_tmp.mkdir()
            out_dir = root / "seed-out"

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
export TMPDIR="{stage_tmp}"
curl() {{
    printf '20260101T000000Z/stage3-amd64-openrc-20260101T000000Z.tar.xz\\n'
}}
verify_clearsigned_text() {{
    cat
}}
aria2c() {{
    return 22
}}

fetch_seed_stage "{out_dir}" "amd64" "stage3-amd64-openrc"
"""
            res = run_bash(script, timeout=15.0)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(list(stage_tmp.iterdir()), [])

    def test_fetch_project_stage_cleans_download_dir_on_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_tmp = root / "stage-tmp"
            stage_tmp.mkdir()
            target_root = root / "target"

            script = f"""
export PARENT_SHELL_PID="$$"
trap 'exit 143' TERM
{base_s3_prelude(common_sh, build_sh)}
export TMPDIR="{stage_tmp}"
df() {{
    printf 'Avail\\n10737418240\\n'
}}
s3_rclone() {{
    kill -TERM "${{PARENT_SHELL_PID}}"
    sleep 5
}}

fetch_project_stage "{target_root}" \\
    "automatic-journey:amd64/x86-64-v3/gnome" "stage3"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 143, msg=res.stderr)
            self.assertEqual(list(stage_tmp.iterdir()), [])

    def test_chroot_write_atomic_file_unregisters_temp_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            target_root = root / "target"
            (target_root / "etc").mkdir(parents=True)

            script = f"""
{bash_prelude(common_sh=common_sh)}
chroot_create_file "{target_root}" "{target_root}/etc/ok.conf" "hello"
printf "after_ok=%s\\n" "${{#_active_temp_paths[@]}}"

mv() {{
    return 1
}}
rc=0
chroot_create_file "{target_root}" "{target_root}/etc/fail.conf" "bad" \\
    || rc="${{?}}"
printf "fail_rc=%s\\n" "${{rc}}"
printf "after_fail=%s\\n" "${{#_active_temp_paths[@]}}"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("after_ok=0", res.stdout)
            self.assertIn("fail_rc=1", res.stdout)
            self.assertIn("after_fail=0", res.stdout)
            etc_entries = sorted(
                p.name for p in (target_root / "etc").iterdir()
            )
            self.assertEqual(etc_entries, ["ok.conf"])

    def test_run_verified_ansible_guards_chroot_remove_and_cleans_host_repo(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            target_root = root / "target"
            (target_root / "var" / "tmp").mkdir(parents=True)
            host_tmp = root / "host-tmp"
            host_tmp.mkdir()
            key_file = root / "repo.asc"
            key_file.write_text("dummy-key\n", encoding="utf-8")
            events_log = root / "events.log"

            script = f"""
{bash_prelude(common_sh=common_sh)}
export TMPDIR="{host_tmp}"

git_network_retry() {{
    return 0
}}
verify_git_commit() {{
    return 0
}}
chroot_managed_mount() {{
    return 0
}}
chroot_run() {{
    return 0
}}
managed_unmount_all() {{
    return 0
}}
recursive_copy() {{
    mkdir --parents "$2"
}}
chroot_chmod() {{
    return 0
}}
chroot_remove() {{
    printf "chroot_remove %s\\n" "$2" >> "{events_log}"
    if [[ "$2" == *fluffy-ansible-pull.* ]]; then
        return 1
    fi
    rm --force --recursive -- "$2"
}}

run_verified_ansible "{target_root}" "https://example.invalid/repo.git" \\
    "{key_file}"
printf "tracked_count=%s\\n" "${{#_active_temp_paths[@]}}"
printf "tracked=%s\\n" "${{_active_temp_paths[*]}}"
printf "host_tmp_left=%s\\n" "$(ls -A "{host_tmp}" | wc -l)"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("host_tmp_left=0", res.stdout)
            self.assertIn("tracked_count=1", res.stdout)
            self.assertIn("fluffy-ansible-pull.", res.stdout)
            self.assertNotIn("fluffy-ansible-repo.", res.stdout)
            self.assertIn("Failed to remove Ansible pull directory", res.stderr)
            # EXIT trap removes the remaining tracked pull directory.
            self.assertEqual(list((target_root / "var" / "tmp").iterdir()), [])

    def test_run_verified_ansible_retains_mount_dir_on_unmount_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, _ = prepare_isolated_workdir(root)
            target_root = root / "target"
            (target_root / "var" / "tmp").mkdir(parents=True)
            host_tmp = root / "host-tmp"
            host_tmp.mkdir()
            key_file = root / "repo.asc"
            key_file.write_text("dummy-key\n", encoding="utf-8")
            mount_dir_file = root / "mount_dir.txt"

            script = f"""
{bash_prelude(common_sh=common_sh)}
export TMPDIR="{host_tmp}"
unmount_calls=0

git_network_retry() {{
    return 0
}}
verify_git_commit() {{
    return 0
}}
chroot_managed_mount() {{
    local mount_target="${{*: -1}}"
    printf '%s\\n' "${{mount_target}}" > "{mount_dir_file}"
    _active_ansible_mounts+=("${{mount_target}}")
    register_mount_array "_active_ansible_mounts"
    return 0
}}
chroot_run() {{
    return 0
}}
managed_unmount_all() {{
    unmount_calls=$(( unmount_calls + 1 ))
    if (( unmount_calls == 1 )); then
        return 32
    fi
    _active_ansible_mounts=()
    return 0
}}

rc=0
run_verified_ansible "{target_root}" "https://example.invalid/repo.git" \\
    "{key_file}" || rc="${{?}}"
mount_dir="$(<"{mount_dir_file}")"
printf "ansible_rc=%s\\n" "${{rc}}"
printf "tracked_count=%s\\n" "${{#_active_temp_paths[@]}}"
printf "tracked=%s\\n" "${{_active_temp_paths[*]}}"
if [[ -d "${{mount_dir}}" ]]; then
    printf "mount_dir_exists_after_call=yes\\n"
fi
printf "host_tmp_left=%s\\n" "$(ls -A "{host_tmp}" | wc -l)"
"""
            res = run_bash(script, timeout=15.0)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("ansible_rc=32", res.stdout)
            self.assertIn("tracked_count=1", res.stdout)
            self.assertIn("fluffy-ansible-src.", res.stdout)
            self.assertIn("mount_dir_exists_after_call=yes", res.stdout)
            self.assertIn("host_tmp_left=0", res.stdout)
            # EXIT trap retried unmount and cleaned up chroot_mount_dir.
            mount_dir = Path(
                mount_dir_file.read_text(encoding="utf-8").strip()
            )
            self.assertFalse(mount_dir.exists())
            self.assertEqual(list((target_root / "var" / "tmp").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
