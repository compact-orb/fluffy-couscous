#!/usr/bin/env python3
"""Tests for relocated binpkg overlay and concurrent timeout handoff."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        assert_pid_exited,
        base_s3_prelude,
        prepare_isolated_workdir,
        run_bash,
    )
except ModuleNotFoundError:
    from helpers import (
        assert_pid_exited,
        base_s3_prelude,
        prepare_isolated_workdir,
        run_bash,
    )


class TestParallelTimeoutHandoff(unittest.TestCase):
    def test_timeout_overlaps_binpkg_upload_with_publish_resume_stage(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            markers_dir = root / "markers"
            markers_dir.mkdir()
            pids_log = root / "pids.log"

            script = base_s3_prelude(common_sh, build_sh) + f"""
rendezvous_wait() {{
    local phase="${{1}}"
    shift
    local deadline=$(( SECONDS + 5 ))
    local peer
    printf "start %s\\n" "${{phase}}" >> "{events_log}"
    : > "{markers_dir}/${{phase}}.ready"
    for peer in "$@"; do
        while [[ ! -f "{markers_dir}/${{peer}}.ready" ]]; do
            if (( SECONDS >= deadline )); then
                printf "Barrier timeout in %s waiting for %s\\n" \\
                    "${{phase}}" "${{peer}}" >&2
                return 1
            fi
            sleep 0.01
        done
    done
}}
printf "parent=%s\\n" "${{BASHPID}}" > "{pids_log}"

unmount_binary_packages_chroot() {{
    printf "unmount_binary_packages_chroot\\n" >> "{events_log}"
}}
unmount_repos() {{
    printf "unmount_repos\\n" >> "{events_log}"
}}
upload_mounted_binary_packages() {{
    printf "upload_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    rendezvous_wait "upload" "publish" || return 1
    printf "end upload\\n" >> "{events_log}"
}}
publish_resume_stage() {{
    printf "publish_pid=%s\\n" "${{BASHPID}}" >> "{pids_log}"
    rendezvous_wait "publish" "upload" || return 1
    printf "end publish\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "99999"
"""
            res = run_bash(script)

            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("Build timed out (330m budget)", res.stderr)

            events = events_log.read_text(encoding="utf-8").splitlines()
            starts = [
                events.index("start upload"),
                events.index("start publish"),
            ]
            ends = [events.index("end upload"), events.index("end publish")]
            self.assertLess(
                max(starts),
                min(ends),
                msg=f"Expected upload/publish overlap: {events}",
            )
            first_work = min(starts)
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
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"

            script = base_s3_prelude(common_sh, build_sh) + f"""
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
            res = run_bash(script)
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
            assert_pid_exited(self, int(pids["worker"]))
            assert_pid_exited(self, int(pids["child"]))

    def test_upload_failure_during_timeout_unmounts_and_exits_nonzero(
        self,
    ) -> None:
        for resume_id, expected_rc in (("12345", 17), ("", 19)):
            with self.subTest(resume_id=resume_id):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    events_log = root / "events.log"

                    script = base_s3_prelude(common_sh, build_sh) + f"""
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
                    res = run_bash(script)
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
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"
            pids_log = root / "pids.log"

            script = base_s3_prelude(common_sh, build_sh) + f"""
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
            res = run_bash(script)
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

    def test_timeout_clears_prior_stages_only_after_publish_succeeds(
        self,
    ) -> None:
        for clear_rc in (0, 1):
            with self.subTest(clear_rc=clear_rc):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    events_log = root / "events.log"

                    script = base_s3_prelude(common_sh, build_sh) + f"""
unmount_binary_packages_chroot() {{ :; }}
unmount_repos() {{ :; }}
upload_mounted_binary_packages() {{
    printf "upload\\n" >> "{events_log}"
}}
publish_resume_stage() {{
    printf "publish %s\\n" "$4" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    local IFS=' '
    shift 2
    printf "clear %s\\n" "$*" >> "{events_log}"
    return {clear_rc}
}}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "12345" "0" "stage3-init" "stage1" "seed-ready" "seed-update"
"""
                    res = run_bash(script)
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    events = events_log.read_text(encoding="utf-8").splitlines()
                    clear_ev = "clear stage3-init stage1 seed-ready seed-update"
                    self.assertIn(clear_ev, events)
                    self.assertLess(
                        events.index("publish stage3"), events.index(clear_ev)
                    )
                    self.assertLess(
                        events.index("unmount_binary_packages"),
                        events.index(clear_ev),
                    )
                    if clear_rc != 0:
                        self.assertIn(
                            "Failed to clear prior stage3 resume",
                            res.stderr,
                        )

    def test_timeout_skips_clearing_prior_stages_on_handoff_failure(
        self,
    ) -> None:
        for publish_rc, upload_rc, expected_rc in ((42, 0, 42), (0, 17, 17)):
            with self.subTest(publish_rc=publish_rc, upload_rc=upload_rc):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    build_dir, common_sh, build_sh = prepare_isolated_workdir(
                        root
                    )
                    stage_dir = build_dir / "stage"
                    events_log = root / "events.log"

                    script = base_s3_prelude(common_sh, build_sh) + f"""
unmount_binary_packages_chroot() {{ :; }}
unmount_repos() {{ :; }}
upload_mounted_binary_packages() {{
    printf "upload\\n" >> "{events_log}"
    return {upload_rc}
}}
publish_resume_stage() {{
    printf "publish\\n" >> "{events_log}"
    return {publish_rc}
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    printf "clear_called\\n" >> "{events_log}"
}}
upload_portage_failure_logs() {{ :; }}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "12345" "0" "stage3-init" "stage1" "seed-ready" "seed-update"
"""
                    res = run_bash(script)
                    self.assertEqual(
                        res.returncode, expected_rc, msg=res.stderr
                    )
                    events = events_log.read_text(encoding="utf-8").splitlines()
                    self.assertNotIn("clear_called", events)

    def test_final_timeout_batches_stage3_and_prior_stages_clear(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"

            script = base_s3_prelude(common_sh, build_sh) + f"""
unmount_binary_packages_chroot() {{ :; }}
unmount_repos() {{ :; }}
upload_mounted_binary_packages() {{
    printf "upload\\n" >> "{events_log}"
}}
unmount_binary_packages() {{
    printf "unmount_binary_packages\\n" >> "{events_log}"
}}
clear_resume_stage() {{
    local IFS=' '
    shift 2
    printf "clear %s\\n" "$*" >> "{events_log}"
}}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "12345" "1" "stage3-init" "stage1" "seed-ready" "seed-update"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 124, msg=res.stderr)
            events = events_log.read_text(encoding="utf-8").splitlines()
            clear_events = [e for e in events if e.startswith("clear ")]
            self.assertEqual(
                clear_events,
                ["clear stage3 stage3-init stage1 seed-ready seed-update"],
            )

    def test_build_failure_batches_stage3_and_prior_stages_clear(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"

            script = base_s3_prelude(common_sh, build_sh) + f"""
clear_resume_stage() {{
    local IFS=' '
    shift 2
    printf "clear %s\\n" "$*" >> "{events_log}"
}}
upload_mounted_binary_packages() {{ :; }}
unmount_binary_packages() {{ :; }}
unmount_repos() {{ :; }}
unmount_signing_keys() {{ :; }}
remove_portage_configuration() {{ :; }}
upload_portage_failure_logs() {{ :; }}
force_remove() {{ :; }}
_failure_hooks=()

handle_build_failure "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "12345" "2" "stage3-init" "stage1" "seed-ready" "seed-update"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 2, msg=res.stderr)
            events = events_log.read_text(encoding="utf-8").splitlines()
            clear_events = [e for e in events if e.startswith("clear ")]
            self.assertEqual(
                clear_events,
                ["clear stage3 stage3-init stage1 seed-ready seed-update"],
            )

    def test_timeout_four_args_skips_clear_resume_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            events_log = root / "events.log"

            script = base_s3_prelude(common_sh, build_sh) + f"""
unmount_binary_packages_chroot() {{ :; }}
unmount_repos() {{ :; }}
upload_mounted_binary_packages() {{ :; }}
publish_resume_stage() {{
    printf "publish %s\\n" "$4" >> "{events_log}"
}}
unmount_binary_packages() {{ :; }}
clear_resume_stage() {{
    printf "clear_called\\n" >> "{events_log}"
}}

handle_build_timeout "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" \\
    "330m" "12345"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(events, ["publish stage3"])


class TestRelocatedBinpkgOverlayLayout(unittest.TestCase):
    def test_default_host_dir_lives_outside_build_dir_and_cleans_up(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            state_log = root / "state.log"
            mount_log = root / "mount.log"

            script = base_s3_prelude(common_sh, build_sh) + f"""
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
            res = run_bash(script)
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
