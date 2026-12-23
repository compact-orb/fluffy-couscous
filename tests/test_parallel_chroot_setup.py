#!/usr/bin/env python3
"""Unit and behavioral tests for split-phase host prefetch and chroot setup."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        COMMON_SH,
        REPO_ROOT,
        base_s3_prelude,
        bash_prelude,
        prepare_isolated_workdir,
        run_bash,
    )
except ModuleNotFoundError:
    from helpers import (
        COMMON_SH,
        REPO_ROOT,
        base_s3_prelude,
        bash_prelude,
        prepare_isolated_workdir,
        run_bash,
    )

BIN_BUILD_SH = REPO_ROOT / "bin" / "build.sh"
BIN_UPDATE_SH = REPO_ROOT / "bin" / "update.sh"
BIN_BOOTSTRAP_SH = REPO_ROOT / "bin" / "bootstrap.sh"
BIN_INSTALL_SH = REPO_ROOT / "bin" / "install.sh"
IMAGE_BUILDERS = (
    REPO_ROOT / "bin" / "build-gce.sh",
    REPO_ROOT / "bin" / "build-install.sh",
    REPO_ROOT / "bin" / "build-oci.sh",
    REPO_ROOT / "bin" / "build-ps4.sh",
)


def _rendezvous_helper(events_log: Path, markers_dir: Path) -> str:
    """Return a Bash rendezvous barrier helper with a 5-second timeout."""
    return f"""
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
"""


class TestParallelChrootSetupBehavior(unittest.TestCase):
    def test_concurrent_phases_overlap_and_preserve_parent_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            target_root = build_dir / "stage"
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            events_log = root / "events.log"
            markers_dir = root / "markers"
            markers_dir.mkdir()
            state_log = root / "state.log"

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_REFRESH_POLL_INTERVAL="0.05"
_repo_entries=("gentoo https://example.invalid/gentoo.git no-verify")
readonly _ebuild_repositories_loaded=1
{_rendezvous_helper(events_log, markers_dir)}

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        rendezvous_wait "vfs_refresh" "repo_download" "stage_fetch" || return 1
        printf "end vfs_refresh\\n" >> "{events_log}"
        return 0
    fi
    # s3_rclone mount passes --transfers 16 --verbose mount ... <lowerdir>
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

mount() {{
    local target="${{*: -1}}"
    printf "mount %s\\n" "${{target}}" >> "{events_log}"
    printf "overlay %s overlay rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}

umount() {{
    local target="${{*: -1}}"
    printf "umount %s\\n" "${{target}}" >> "{events_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

download_ebuild_repositories() {{
    if [[ -v _ebuild_repositories_downloaded ]]; then
        printf "repo_download_skipped\\n" >> "{events_log}"
        return 0
    fi
    rendezvous_wait "repo_download" "vfs_refresh" "stage_fetch" || return 1
    printf "end repo_download\\n" >> "{events_log}"
    readonly _ebuild_repositories_downloaded=1
}}

fetch_project_stage() {{
    rendezvous_wait "stage_fetch" "vfs_refresh" "repo_download" || return 1
    create_directory "${{1}}"
    printf "end stage_fetch\\n" >> "{events_log}"
}}

configure_portage() {{
    printf "configure_portage\\n" >> "{events_log}"
    download_ebuild_repositories
}}

mount_repos() {{
    printf "mount_repos\\n" >> "{events_log}"
}}

install_portage_gpg_key() {{
    printf "install_gpg_key\\n" >> "{events_log}"
}}

install_secureboot_keys() {{
    printf "install_secureboot\\n" >> "{events_log}"
}}

prepare_chroot_environment \\
    --gpg-key \\
    --portage-conf "stage3" \\
    --secureboot-keys \\
    "{target_root}" "automatic-journey:amd64/x86-64-v3/gnome"

printf "downloaded=%s\\n" "${{_ebuild_repositories_downloaded:-0}}" \\
    >> "{state_log}"
printf "binpkg_mounts=%s\\n" "${{_active_binpkg_mounts[*]}}" >> "{state_log}"
printf "binpkg_chroot_mounts=%s\\n" "${{_active_binpkg_chroot_mounts[*]}}" \\
    >> "{state_log}"
printf "registered=%s\\n" "${{_registered_mount_arrays[*]}}" >> "{state_log}"
"""
            res = run_bash(script)

            self.assertEqual(res.returncode, 0, msg=res.stderr)

            state = state_log.read_text(encoding="utf-8")
            events = events_log.read_text(encoding="utf-8").splitlines()
            phases = ("vfs_refresh", "repo_download", "stage_fetch")
            starts = [events.index(f"start {p}") for p in phases]
            ends = [events.index(f"end {p}") for p in phases]
            self.assertLess(
                max(starts),
                min(ends),
                msg=f"Expected concurrent phase overlap: {events}",
            )
            # Verify download_ebuild_repositories was not re-run inside
            # configure_portage because parent shell set the guard variable.
            self.assertEqual(events.count("start repo_download"), 1)
            self.assertIn("repo_download_skipped", events)

            # Verify target-side ordering after stage extraction.
            end_stage = events.index("end stage_fetch")
            cfg_idx = events.index("configure_portage")
            repos_idx = events.index("mount_repos")
            gpg_idx = events.index("install_gpg_key")
            sb_idx = events.index("install_secureboot")
            overlay_mount = f"mount {target_root}/var/cache/binpkgs"
            overlay_idx = events.index(overlay_mount)
            self.assertLess(end_stage, cfg_idx)
            self.assertLess(cfg_idx, repos_idx)
            self.assertLess(repos_idx, gpg_idx)
            self.assertLess(gpg_idx, sb_idx)
            self.assertLess(sb_idx, overlay_idx)

            lowerdir = f"{host_binpkgs}/lower"
            mergeddir = f"{host_binpkgs}/merged"
            binpkgs_dir = f"{target_root}/var/cache/binpkgs"
            self.assertIn("downloaded=1", state)
            self.assertIn(lowerdir, state)
            self.assertIn(mergeddir, state)
            self.assertIn(binpkgs_dir, state)
            self.assertIn("_active_binpkg_mounts", state)
            self.assertIn("_active_binpkg_chroot_mounts", state)

            # managed_cleanup_all on EXIT should have unmounted all layers LIFO.
            self.assertIn(f"umount {binpkgs_dir}", events)
            self.assertIn(f"umount {mergeddir}", events)
            self.assertIn(f"umount {lowerdir}", events)
            self.assertLess(
                events.index(f"umount {binpkgs_dir}"),
                events.index(f"umount {mergeddir}"),
            )
            self.assertLess(
                events.index(f"umount {mergeddir}"),
                events.index(f"umount {lowerdir}"),
            )

    def test_stage_failure_cancels_workers_and_unmounts_lowerdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            target_root = build_dir / "stage"
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            pid_log = root / "pids.log"
            unmount_log = root / "unmounts.log"

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_repo_entries=("gentoo https://example.invalid/gentoo.git no-verify")
readonly _ebuild_repositories_loaded=1

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        printf "vfs %s\\n" "${{BASHPID}}" >> "{pid_log}"
        sleep 30
        return 0
    fi
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

umount() {{
    local target="${{*: -1}}"
    printf "%s\\n" "${{target}}" >> "{unmount_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

download_ebuild_repositories() {{
    printf "repo %s\\n" "${{BASHPID}}" >> "{pid_log}"
    sleep 30
}}

fetch_project_stage() {{
    sleep 0.15
    return 1
}}

prepare_chroot_environment \\
    --portage-conf "stage3" \\
    "{target_root}" "automatic-journey:amd64/x86-64-v3/gnome"
"""
            start = time.monotonic()
            res = run_bash(script)
            elapsed = time.monotonic() - start

            self.assertNotEqual(res.returncode, 0)
            # Must fail fast rather than waiting for the 30s background sleeps.
            self.assertLess(elapsed, 5.0, msg=f"Hung for {elapsed:.2f}s")

            # Verify both background workers were spawned and terminated.
            pid_lines = pid_log.read_text(encoding="utf-8").splitlines()
            kinds = {line.split()[0] for line in pid_lines}
            self.assertEqual(kinds, {"vfs", "repo"})
            for line in pid_lines:
                pid = int(line.split()[1])
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

            # Verify lowerdir was unmounted via managed_cleanup_all.
            lowerdir = f"{host_binpkgs}/lower"
            unmounts = unmount_log.read_text(encoding="utf-8").splitlines()
            self.assertIn(lowerdir, unmounts)
            self.assertEqual(proc_mounts.read_text(encoding="utf-8"), "")
            self.assertFalse(host_binpkgs.exists())

    def test_repo_worker_cleans_isolated_gnupghome_without_parent_leak(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent_gpg = root / "parent-gnupg"
            parent_gpg.mkdir()
            worker_gpg_record = root / "worker_gpg.txt"

            script = f"""
{bash_prelude()}
_repo_entries=("gentoo https://example.invalid/gentoo.git no-verify")
readonly _ebuild_repositories_loaded=1
_ephemeral_gnupghome="{parent_gpg}"

download_ebuild_repositories() {{
    local iso_dir
    iso_dir="$(mktemp --directory --tmpdir="{root}" "iso-gpg.XXXXXX")"
    _active_isolated_gnupghomes+=("${{iso_dir}}")
    printf "%s\\n" "${{iso_dir}}" > "{worker_gpg_record}"
    return 1
}}

start_ebuild_repositories_download
rc=0
finish_ebuild_repositories_download || rc="${{?}}"
if (( rc == 0 )); then
    exit 99
fi
if [[ ! -d "{parent_gpg}" ]]; then
    exit 98
fi
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            worker_gpg = Path(
                worker_gpg_record.read_text(encoding="utf-8").strip()
            )
            self.assertFalse(worker_gpg.exists())

    def test_bootstrap_seed_mode_and_binary_packages_mount(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            seed_dir = build_dir / "seed"
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            events_log = root / "events.log"

            script = f"""
{base_s3_prelude(common_sh, build_sh)}
_PROC_MOUNTS_FILE="{proc_mounts}"
_repo_entries=("gentoo https://example.invalid/gentoo.git no-verify")
readonly _ebuild_repositories_loaded=1

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        printf "vfs_refresh\\n" >> "{events_log}"
        return 0
    fi
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

mount() {{
    local target="${{*: -1}}"
    printf "mount %s\\n" "${{target}}" >> "{events_log}"
    printf "overlay %s overlay rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}

umount() {{
    local target="${{*: -1}}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

download_ebuild_repositories() {{
    printf "download_repos\\n" >> "{events_log}"
}}

fetch_seed_stage() {{
    printf "fetch_seed %s %s\\n" "${{2}}" "${{3}}" >> "{events_log}"
    create_directory "${{1}}"
}}

configure_ebuild_repositories() {{
    printf "configure_repos %s\\n" "${{1}}" >> "{events_log}"
}}

mount_repos() {{
    printf "mount_repos %s\\n" "${{1}}" >> "{events_log}"
}}

prepare_chroot_environment \\
    --no-binpkgs \\
    --portage-conf "" \\
    --seed-arch "amd64" \\
    --seed-name "stage3-amd64-systemd" \\
    "{seed_dir}" "automatic-journey:amd64/x86-64-v3/gnome"

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
finish_binary_packages_mount "{stage_dir}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("fetch_seed amd64 stage3-amd64-systemd", events)
            self.assertIn("download_repos", events)
            self.assertIn(f"configure_repos {seed_dir}", events)
            self.assertIn(f"mount_repos {seed_dir}", events)
            self.assertIn("vfs_refresh", events)
            self.assertIn(f"mount {stage_dir}/var/cache/binpkgs", events)

    def test_prepare_stage_env_resume_skips_s3_and_overlaps_binpkg_mount(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            host_binpkgs = root / "host-binpkgs"
            criu_dir = build_dir / ".stage.criu"
            criu_dir.mkdir(mode=0o700)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            events_log = root / "events.log"
            markers_dir = root / "markers"
            markers_dir.mkdir()

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_REFRESH_POLL_INTERVAL="0.05"
{_rendezvous_helper(events_log, markers_dir)}

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        rendezvous_wait "vfs_refresh" "mount_repos" || return 1
        printf "end vfs_refresh\\n" >> "{events_log}"
        return 0
    fi
    local arg
    for arg in "${{@}}"; do
        if [[ "${{arg}}" == "lsf" ]]; then
            printf "unexpected_s3_lsf\\n" >> "{events_log}"
            return 98
        fi
    done
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

mount() {{
    local target="${{*: -1}}"
    printf "mount %s\\n" "${{target}}" >> "{events_log}"
    printf "overlay %s overlay rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}

umount() {{
    local target="${{*: -1}}"
    printf "umount %s\\n" "${{target}}" >> "{events_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

mount_repos() {{
    rendezvous_wait "mount_repos" "vfs_refresh" || return 1
    printf "end mount_repos\\n" >> "{events_log}"
}}

install_portage_gpg_key() {{
    printf "install_gpg_key\\n" >> "{events_log}"
}}

install_secureboot_keys() {{
    printf "install_secureboot\\n" >> "{events_log}"
}}

prepare_stage_environment \\
    "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" 1 "run-123"
"""
            res = run_bash(script)

            self.assertEqual(res.returncode, 0, msg=res.stderr)

            events = events_log.read_text(encoding="utf-8").splitlines()
            starts = [
                events.index("start vfs_refresh"),
                events.index("start mount_repos"),
            ]
            ends = [
                events.index("end vfs_refresh"),
                events.index("end mount_repos"),
            ]
            self.assertLess(
                max(starts),
                min(ends),
                msg=f"Expected overlapped resume setup: {events}",
            )
            self.assertNotIn("unexpected_has_resume_stage", events)
            self.assertNotIn("unexpected_s3_lsf", events)

            repos_idx = events.index("end mount_repos")
            gpg_idx = events.index("install_gpg_key")
            sb_idx = events.index("install_secureboot")
            binpkgs_dir = f"{stage_dir}/var/cache/binpkgs"
            lowerdir = f"{host_binpkgs}/lower"
            mergeddir = f"{host_binpkgs}/merged"
            overlay_idx = events.index(f"mount {binpkgs_dir}")
            self.assertLess(repos_idx, gpg_idx)
            self.assertLess(gpg_idx, sb_idx)
            self.assertLess(sb_idx, overlay_idx)
            self.assertIn(f"mount {mergeddir}", events)
            self.assertLess(events.index(f"mount {mergeddir}"), overlay_idx)
            self.assertIn(f"umount {binpkgs_dir}", events)
            self.assertIn(f"umount {mergeddir}", events)
            self.assertIn(f"umount {lowerdir}", events)

    def test_prepare_stage_env_resume_cancels_refresh_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            criu_dir = build_dir / ".stage.criu"
            criu_dir.mkdir(mode=0o700)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            pid_log = root / "pids.log"
            state_log = root / "state.log"

            script = f"""
{base_s3_prelude(common_sh, build_sh)}
_PROC_MOUNTS_FILE="{proc_mounts}"

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        printf "%s\\n" "${{BASHPID}}" >> "{pid_log}"
        sleep 30
        return 0
    fi
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

umount() {{
    local target="${{*: -1}}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

mount_repos() {{
    sleep 0.15
    return 1
}}

rc=0
prepare_stage_environment \\
    "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" 1 "run-123" \\
    || rc="${{?}}"
printf "rc=%s\\n" "${{rc}}" > "{state_log}"
printf "refresh_pid=%s\\n" "${{_binpkg_refresh_pid}}" >> "{state_log}"
"""
            start = time.monotonic()
            res = run_bash(script)
            elapsed = time.monotonic() - start

            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertLess(elapsed, 5.0, msg=f"Hung for {elapsed:.2f}s")
            state = state_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("rc=1", state)
            self.assertIn("refresh_pid=", state)

            pids = [
                int(line)
                for line in pid_log.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(pids), 1)
            with self.assertRaises(ProcessLookupError):
                os.kill(pids[0], 0)
            self.assertEqual(proc_mounts.read_text(encoding="utf-8"), "")

    def test_prepare_stage_env_resume_rejects_invalid_resume_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            criu_dir = build_dir / ".stage.criu"
            criu_dir.mkdir(mode=0o700)

            script = f"""
{bash_prelude(common_sh=common_sh, build_sh=build_sh)}
start_binary_packages_mount() {{ exit 99; }}
prepare_stage_environment \\
    "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" 1 "../escape"
"""
            res = run_bash(script)
            self.assertNotEqual(res.returncode, 0)
            self.assertNotEqual(res.returncode, 99)

    def test_start_binpkg_mount_reports_early_exit_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"

rclone() {{
    printf "ERROR : mount failed: fusermount3: permission denied\\n" >&2
    return 17
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
"""
            res = run_bash(script)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(
                "rclone mount exited prematurely (exit code 17)", res.stderr
            )
            self.assertIn(
                "mount failed: fusermount3: permission denied", res.stderr
            )
            self.assertNotIn("Timed out waiting for rclone mount", res.stderr)
            self.assertFalse(host_binpkgs.exists())

    def test_start_binpkg_mount_reports_timeout_and_kills_rclone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            pid_file = root / "rclone.pid"

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_MOUNT_TIMEOUT_TICKS=2

rclone() {{
    printf "%s\\n" "${{BASHPID}}" > "{pid_file}"
    printf "INFO : waiting on slow S3 endpoint\\n" >&2
    sleep 30
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
"""
            start = time.monotonic()
            res = run_bash(script)
            elapsed = time.monotonic() - start

            self.assertNotEqual(res.returncode, 0)
            self.assertLess(elapsed, 5.0, msg=f"Hung for {elapsed:.2f}s")
            self.assertIn("Timed out waiting for rclone mount", res.stderr)
            self.assertIn("waiting on slow S3 endpoint", res.stderr)
            self.assertNotIn("exited prematurely", res.stderr)
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            self.assertFalse(host_binpkgs.exists())

    def test_start_binpkg_mount_captures_verbose_output_on_success(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            log_snapshot = root / "mount-log-copy.txt"

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        return 0
    fi
    printf "INFO : verbose mount startup line\\n" >&2
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

umount() {{
    local target="${{*: -1}}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
wait "${{_binpkg_refresh_pid}}"
cp "{host_binpkgs}/rclone-mount.log" "{log_snapshot}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertNotIn("verbose mount startup line", res.stdout)
            self.assertNotIn("verbose mount startup line", res.stderr)
            self.assertIn(
                "verbose mount startup line",
                log_snapshot.read_text(encoding="utf-8"),
            )

    def test_start_binpkg_mount_defaults_to_tmp_for_apparmor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            host_dir_file = root / "host_dir.txt"
            mount_target_file = root / "mount_target.txt"

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'unset BINPKGS_HOST_DIR',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        return 0
    fi
    local target="${{*: -1}}"
    printf "%s\\n" "${{target}}" > "{mount_target_file}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

umount() {{
    local target="${{*: -1}}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
wait "${{_binpkg_refresh_pid}}"
get_host_binpkgs_dir > "{host_dir_file}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            host_dir = Path(host_dir_file.read_text(encoding="utf-8").strip())
            mount_target = Path(
                mount_target_file.read_text(encoding="utf-8").strip()
            )
            self.assertEqual(host_dir.parent, Path("/", "tmp"))
            self.assertTrue(
                host_dir.name.startswith("fluffy-binpkgs."),
                msg=f"Unexpected default host binpkgs dir: {host_dir}",
            )
            self.assertEqual(mount_target, host_dir / "lower")
            self.assertFalse(host_dir.exists())

    def test_adopt_prewarmed_binpkg_mount_polls_job_status_and_cleans_up_lifo(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            host_binpkgs = root / "host-binpkgs"
            lowerdir = host_binpkgs / "lower"
            lowerdir.mkdir(parents=True)
            (host_binpkgs / "vfs-refresh.jobid").write_text(
                "42\n", encoding="utf-8"
            )
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text(
                f"rclone {lowerdir} fuse.rclone ro 0 0\n", encoding="utf-8"
            )
            events_log = root / "events.log"
            poll_count_file = root / "polls.txt"
            poll_count_file.write_text("0\n", encoding="utf-8")

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_REFRESH_POLL_INTERVAL="0.05"

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        printf "rc %s\\n" "$*" >> "{events_log}"
        if [[ "$*" == *"job/status"* && "$*" == *"jobid=42"* ]]; then
            local n
            n="$(<"{poll_count_file}")"
            n=$(( n + 1 ))
            printf "%s\\n" "${{n}}" > "{poll_count_file}"
            if (( n == 1 )); then
                printf '{{"finished": false, "success": false}}\\n'
            else
                printf '{{"finished": true, "success": true}}\\n'
            fi
            return 0
        fi
        printf "unexpected_rc %s\\n" "$*" >> "{events_log}"
        return 99
    fi
    printf "unexpected_mount %s\\n" "$*" >> "{events_log}"
    return 98
}}

mount() {{
    local target="${{*: -1}}"
    printf "mount %s\\n" "${{target}}" >> "{events_log}"
    printf "overlay %s overlay rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}

umount() {{
    local target="${{*: -1}}"
    printf "umount %s\\n" "${{target}}" >> "{events_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
finish_binary_packages_mount "{stage_dir}"
unmount_binary_packages
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            events = events_log.read_text(encoding="utf-8").splitlines()
            self.assertFalse(
                any(e.startswith("unexpected_") for e in events), msg=events
            )
            self.assertEqual(
                int(poll_count_file.read_text(encoding="utf-8").strip()), 2
            )
            mergeddir = f"{host_binpkgs}/merged"
            binpkgs_dir = f"{stage_dir}/var/cache/binpkgs"
            self.assertIn(f"mount {mergeddir}", events)
            self.assertIn(f"mount {binpkgs_dir}", events)
            self.assertLess(
                events.index(f"umount {binpkgs_dir}"),
                events.index(f"umount {mergeddir}"),
            )
            self.assertLess(
                events.index(f"umount {mergeddir}"),
                events.index(f"umount {lowerdir}"),
            )
            self.assertFalse(host_binpkgs.exists())
            self.assertEqual(proc_mounts.read_text(encoding="utf-8"), "")

    def test_adopt_prewarmed_binpkg_mount_fails_on_refresh_job_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            host_binpkgs = root / "host-binpkgs"
            lowerdir = host_binpkgs / "lower"
            lowerdir.mkdir(parents=True)
            (host_binpkgs / "vfs-refresh.jobid").write_text(
                "9\n", encoding="utf-8"
            )
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text(
                f"rclone {lowerdir} fuse.rclone ro 0 0\n", encoding="utf-8"
            )
            unmount_log = root / "unmounts.log"

            prelude = bash_prelude(
                common_sh=common_sh,
                build_sh=build_sh,
                pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_REFRESH_POLL_INTERVAL="0.05"

rclone() {{
    printf '{{"finished": true, "success": false, "error": "s3 timeout"}}\\n'
    return 0
}}

umount() {{
    local target="${{*: -1}}"
    printf "%s\\n" "${{target}}" >> "{unmount_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
finish_binary_packages_mount "{stage_dir}"
"""
            res = run_bash(script)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("s3 timeout", res.stderr)
            self.assertIn(
                str(lowerdir), unmount_log.read_text(encoding="utf-8")
            )
            self.assertFalse(host_binpkgs.exists())

    def test_cancel_binary_packages_mount_stops_adopted_async_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            criu_dir = build_dir / ".stage.criu"
            criu_dir.mkdir(mode=0o700)
            host_binpkgs = root / "host-binpkgs"
            lowerdir = host_binpkgs / "lower"
            lowerdir.mkdir(parents=True)
            (host_binpkgs / "vfs-refresh.jobid").write_text(
                "11\n", encoding="utf-8"
            )
            rc_sock = host_binpkgs / "rc.sock"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text(
                f"rclone {lowerdir} fuse.rclone ro 0 0\n", encoding="utf-8"
            )
            rc_log = root / "rc.log"

            # Create an actual unix socket path so -S "${rc_sock}" is true.
            import socket

            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(rc_sock))
            try:
                prelude = bash_prelude(
                    common_sh=common_sh,
                    build_sh=build_sh,
                    pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
                )
                script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"

rclone() {{
    printf "%s\\n" "$*" >> "{rc_log}"
    return 0
}}

umount() {{
    local target="${{*: -1}}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

mount_repos() {{ return 1; }}

prepare_stage_environment \\
    "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" 1 "run-123"
"""
                res = run_bash(script)
            finally:
                sock.close()

            self.assertNotEqual(res.returncode, 0)
            rc_calls = rc_log.read_text(encoding="utf-8")
            self.assertIn("job/stop", rc_calls)
            self.assertIn("jobid=11", rc_calls)
            self.assertFalse(host_binpkgs.exists())

    def test_prewarmed_resume_overlaps_restore_and_refresh_vs_sequential(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            stage_dir = build_dir / "stage"
            stage_dir.mkdir(parents=True)
            criu_dir = build_dir / ".stage.criu"
            criu_dir.mkdir(mode=0o700)
            host_binpkgs = root / "host-binpkgs"
            lowerdir = host_binpkgs / "lower"
            lowerdir.mkdir(parents=True)
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text(
                f"rclone {lowerdir} fuse.rclone ro 0 0\n", encoding="utf-8"
            )
            done_marker = root / "refresh.done"
            events_log = root / "events.log"
            markers_dir = root / "markers"
            markers_dir.mkdir()
            rc_log = root / "rc.log"

            prelude = bash_prelude(
                common_sh=common_sh,
                build_sh=build_sh,
                pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_REFRESH_POLL_INTERVAL="0.05"
{_rendezvous_helper(events_log, markers_dir)}

# Simulate async vfs/refresh running in background during snapshot restore.
(
    rendezvous_wait "vfs_refresh" "restore"
    : > "{done_marker}"
    printf "end vfs_refresh\\n" >> "{events_log}"
) &
bg_refresh_pid="$!"
printf "15\\n" > "{host_binpkgs}/vfs-refresh.jobid"

# Simulate snapshot restore stream running concurrently with refresh.
rendezvous_wait "restore" "vfs_refresh"
printf "end restore\\n" >> "{events_log}"

rclone() {{
    local IFS=" "
    printf "%s\\n" "$*" >> "{rc_log}"
    if [[ -f "{done_marker}" ]]; then
        printf '{{"finished": true, "success": true}}\\n'
    else
        printf '{{"finished": false, "success": false}}\\n'
    fi
}}

mount() {{
    local target="${{*: -1}}"
    printf "overlay %s overlay rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}

umount() {{
    local target="${{*: -1}}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

mount_repos() {{ :; }}
install_portage_gpg_key() {{ :; }}
install_secureboot_keys() {{ :; }}

prepare_stage_environment \\
    "{stage_dir}" "automatic-journey:amd64/x86-64-v3/gnome" 1 "run-123"
wait "${{bg_refresh_pid}}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            events = events_log.read_text(encoding="utf-8").splitlines()
            starts = [
                events.index("start restore"),
                events.index("start vfs_refresh"),
            ]
            ends = [
                events.index("end restore"),
                events.index("end vfs_refresh"),
            ]
            self.assertLess(
                max(starts),
                min(ends),
                msg=f"Expected overlapped restore+refresh: {events}",
            )

            rc_calls = rc_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(
                any(
                    "job/status" in line and "jobid=15" in line
                    for line in rc_calls
                ),
                msg=f"Expected job/status poll for jobid=15: {rc_calls}",
            )
            self.assertFalse(
                any("vfs/refresh" in line for line in rc_calls),
                msg=f"Unexpected vfs/refresh call: {rc_calls}",
            )
            self.assertFalse(
                any("mount" in line.split() for line in rc_calls),
                msg=f"Unexpected rclone mount call: {rc_calls}",
            )

    def test_start_binpkg_mount_idempotent_mismatch_and_remount(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, common_sh, build_sh = prepare_isolated_workdir(root)
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            events_log = root / "events.log"
            state_log = root / "state.log"

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        printf "vfs_refresh\\n" >> "{events_log}"
        return 0
    fi
    local target="${{*: -1}}"
    printf "rclone_mount %s\\n" "${{target}}" >> "{events_log}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

umount() {{
    local target="${{*: -1}}"
    printf "umount %s\\n" "${{target}}" >> "{events_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
printf "mounts_after_double=%d\\n" "${{#_active_binpkg_mounts[@]}}" \\
    >> "{state_log}"
printf "profile_after_double=%s\\n" "${{_binpkg_mount_profile}}" \\
    >> "{state_log}"

mismatch_rc=0
start_binary_packages_mount "automatic-journey:arm64/armv8.2-a/gnome" \\
    || mismatch_rc="${{?}}"
printf "mismatch_rc=%d\\n" "${{mismatch_rc}}" >> "{state_log}"

unmount_binary_packages
printf "profile_after_unmount=%s\\n" "${{_binpkg_mount_profile}}" \\
    >> "{state_log}"

start_binary_packages_mount "automatic-journey:arm64/armv8.2-a/gnome"
wait "${{_binpkg_refresh_pid}}"
printf "profile_after_remount=%s\\n" "${{_binpkg_mount_profile}}" \\
    >> "{state_log}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            state = state_log.read_text(encoding="utf-8").splitlines()
            events = events_log.read_text(encoding="utf-8").splitlines()
            lowerdir = f"{host_binpkgs}/lower"

            self.assertIn("mounts_after_double=1", state)
            self.assertIn(
                "profile_after_double=automatic-journey:amd64/x86-64-v3/gnome",
                state,
            )
            self.assertIn("mismatch_rc=1", state)
            self.assertIn(
                "already active for automatic-journey:amd64/x86-64-v3/gnome",
                res.stderr,
            )
            self.assertIn(
                "cannot mount automatic-journey:arm64/armv8.2-a/gnome",
                res.stderr,
            )
            self.assertIn("profile_after_unmount=", state)
            self.assertIn(
                "profile_after_remount=automatic-journey:arm64/armv8.2-a/gnome",
                state,
            )
            # First profile mounted once (double-call skipped), second profile
            # mounted once after unmount_binary_packages cleared state.
            self.assertEqual(events.count(f"rclone_mount {lowerdir}"), 2)
            self.assertEqual(events.count("vfs_refresh"), 2)

    def test_early_binpkg_mount_overlaps_disk_setup_and_preserves_lifo(
        self,
    ) -> None:
        def _run_scenario(
            early_start: bool,
        ) -> tuple[list[str], Path, Path]:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
                target_root = build_dir / "target"
                host_binpkgs = root / "host-binpkgs"
                proc_mounts = root / "proc_mounts"
                proc_mounts.write_text("", encoding="utf-8")
                events_log = root / "events.log"
                markers_dir = root / "markers"
                markers_dir.mkdir()
                early_cmd = (
                    'start_binary_packages_mount '
                    '"automatic-journey:amd64/x86-64-v3/gnome"'
                    if early_start
                    else ""
                )
                refresh_wait = (
                    'rendezvous_wait "vfs_refresh" "disk_setup" || return 1'
                    if early_start
                    else f'printf "start vfs_refresh\\n" >> "{events_log}"'
                )
                disk_wait = (
                    'rendezvous_wait "disk_setup" "vfs_refresh"'
                    if early_start
                    else f'printf "start disk_setup\\n" >> "{events_log}"'
                )
                prelude = base_s3_prelude(
                    common_sh,
                    build_sh,
                    extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
                )
                script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"
_BINPKG_REFRESH_POLL_INTERVAL="0.05"
_repo_entries=("gentoo https://example.invalid/gentoo.git no-verify")
readonly _ebuild_repositories_loaded=1
{_rendezvous_helper(events_log, markers_dir)}

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        {refresh_wait}
        printf "end vfs_refresh\\n" >> "{events_log}"
        return 0
    fi
    local target="${{*: -1}}"
    printf "rclone_mount %s\\n" "${{target}}" >> "{events_log}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

mount() {{
    local target="${{*: -1}}"
    printf "mount %s\\n" "${{target}}" >> "{events_log}"
    printf "mock %s mock rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}

umount() {{
    local target="${{*: -1}}"
    printf "umount %s\\n" "${{target}}" >> "{events_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

download_ebuild_repositories() {{
    printf "repo_download\\n" >> "{events_log}"
}}

fetch_project_stage() {{
    create_directory "${{1}}"
    printf "stage_fetch\\n" >> "{events_log}"
}}

configure_portage() {{
    printf "configure_portage\\n" >> "{events_log}"
}}

mount_repos() {{
    printf "mount_repos\\n" >> "{events_log}"
}}

{early_cmd}

{disk_wait}
create_directory "{target_root}"
_active_gce_mounts=()
managed_mount "_active_gce_mounts" "/dev/loop0p2" "{target_root}"
printf "end disk_setup\\n" >> "{events_log}"

prepare_chroot_environment \\
    --portage-conf "install" \\
    "{target_root}" "automatic-journey:amd64/x86-64-v3/gnome"
"""
                res = run_bash(script)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                events = events_log.read_text(encoding="utf-8").splitlines()
                return events, target_root, host_binpkgs

        seq_events, _, _ = _run_scenario(early_start=False)
        events, target_root, host_binpkgs = _run_scenario(early_start=True)

        self.assertLess(
            seq_events.index("end disk_setup"),
            seq_events.index("start vfs_refresh"),
            msg=f"Expected sequential disk_setup before vfs_refresh: "
            f"{seq_events}",
        )
        starts = [
            events.index("start vfs_refresh"),
            events.index("start disk_setup"),
        ]
        ends = [
            events.index("end vfs_refresh"),
            events.index("end disk_setup"),
        ]
        self.assertLess(
            max(starts),
            min(ends),
            msg=f"Expected disk setup and vfs/refresh overlap: {events}",
        )

        lowerdir = f"{host_binpkgs}/lower"
        mergeddir = f"{host_binpkgs}/merged"
        binpkgs_dir = f"{target_root}/var/cache/binpkgs"

        self.assertEqual(events.count(f"rclone_mount {lowerdir}"), 1)
        self.assertEqual(events.count("start vfs_refresh"), 1)
        self.assertLess(
            events.index(f"rclone_mount {lowerdir}"),
            events.index("start disk_setup"),
        )
        # LIFO teardown: chroot binpkg bind -> target subvolume -> host
        # overlay merged -> host rclone lower.
        self.assertLess(
            events.index(f"umount {binpkgs_dir}"),
            events.index(f"umount {target_root}"),
        )
        self.assertLess(
            events.index(f"umount {target_root}"),
            events.index(f"umount {mergeddir}"),
        )
        self.assertLess(
            events.index(f"umount {mergeddir}"),
            events.index(f"umount {lowerdir}"),
        )

    def test_disk_setup_failure_after_early_binpkg_mount_cleans_up(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_dir, common_sh, build_sh = prepare_isolated_workdir(root)
            target_root = build_dir / "target"
            host_binpkgs = root / "host-binpkgs"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            pid_log = root / "pids.log"
            events_log = root / "events.log"

            prelude = base_s3_prelude(
                common_sh,
                build_sh,
                extra_pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
            )
            script = f"""
{prelude}_PROC_MOUNTS_FILE="{proc_mounts}"

rclone() {{
    if [[ "${{1:-}}" == "rc" ]]; then
        printf "%s\\n" "${{BASHPID}}" >> "{pid_log}"
        sleep 30
        return 0
    fi
    local target="${{*: -1}}"
    printf "rclone %s fuse.rclone ro 0 0\\n" "${{target}}" >> "{proc_mounts}"
    return 0
}}

mount() {{
    local target="${{*: -1}}"
    printf "mock %s mock rw 0 0\\n" "${{target}}" >> "{proc_mounts}"
}}

umount() {{
    local target="${{*: -1}}"
    printf "umount %s\\n" "${{target}}" >> "{events_log}"
    grep --fixed-strings --invert-match " ${{target}} " "{proc_mounts}" \\
        > "{proc_mounts}.tmp" || true
    mv "{proc_mounts}.tmp" "{proc_mounts}"
}}

start_binary_packages_mount "automatic-journey:amd64/x86-64-v3/gnome"
sleep 0.1
create_directory "{target_root}"
_active_gce_mounts=()
managed_mount "_active_gce_mounts" "/dev/loop99p2" "{target_root}"

# Simulate failure during disk/subvolume setup (e.g., sfdisk/mkfs.btrfs).
false
"""
            start = time.monotonic()
            res = run_bash(script)
            elapsed = time.monotonic() - start

            self.assertNotEqual(res.returncode, 0)
            self.assertLess(elapsed, 5.0, msg=f"Hung for {elapsed:.2f}s")

            pids = [
                int(line)
                for line in pid_log.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(pids), 1)
            with self.assertRaises(ProcessLookupError):
                os.kill(pids[0], 0)

            events = events_log.read_text(encoding="utf-8").splitlines()
            lowerdir = f"{host_binpkgs}/lower"
            self.assertIn(f"umount {target_root}", events)
            self.assertIn(f"umount {lowerdir}", events)
            self.assertLess(
                events.index(f"umount {target_root}"),
                events.index(f"umount {lowerdir}"),
            )
            self.assertEqual(proc_mounts.read_text(encoding="utf-8"), "")
            self.assertFalse(host_binpkgs.exists())


class TestParallelChrootSetupStatic(unittest.TestCase):
    def test_all_workflows_use_concurrent_prefetch_helpers(self) -> None:
        lifecycle_text = (
            REPO_ROOT / "lib" / "build" / "lifecycle.sh"
        ).read_text(encoding="utf-8")
        binpkgs_text = (
            REPO_ROOT / "lib" / "build" / "binpkgs-mount.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("prepare_chroot_environment \\", lifecycle_text)
        self.assertIn("start_binary_packages_mount()", binpkgs_text)
        self.assertIn("finish_binary_packages_mount()", binpkgs_text)

        # bin/build.sh and bin/update.sh both use init_stage_build ->
        # prepare_stage_environment -> prepare_chroot_environment.
        for script_path in (BIN_BUILD_SH, BIN_UPDATE_SH):
            text = script_path.read_text(encoding="utf-8")
            self.assertIn("init_stage_build", text)

        # Image builders use prepare_chroot_environment directly or via
        # build_cloud_disk_image.
        images_sh_text = (
            REPO_ROOT / "lib" / "build" / "cloud-image.sh"
        ).read_text(encoding="utf-8")
        cloud_start = images_sh_text.index("build_cloud_disk_image() {")
        cloud_end = images_sh_text.index("\n}\n", cloud_start)
        cloud_helper = images_sh_text[cloud_start:cloud_end]
        self.assertIn("prepare_chroot_environment", cloud_helper)
        self.assertNotIn("fetch_project_stage", cloud_helper)

        for script_path in IMAGE_BUILDERS:
            text = script_path.read_text(encoding="utf-8")
            self.assertNotIn("fetch_project_stage", text)
            if script_path.name in ("build-gce.sh", "build-oci.sh"):
                self.assertIn("build_cloud_disk_image", text)
            else:
                self.assertIn("prepare_chroot_environment", text)

        # bin/bootstrap.sh uses prepare_chroot_environment in Phase 1 and
        # prepare_stage3_mounts_and_keys in both Phase 3 branches.
        bootstrap_text = BIN_BOOTSTRAP_SH.read_text(encoding="utf-8")
        self.assertIn("prepare_chroot_environment", bootstrap_text)
        stage3_marker = 'if [[ "${resume_phase}" == "stage3" ]]; then'
        self.assertIn(stage3_marker, bootstrap_text)
        stage3_block = bootstrap_text.split(stage3_marker, 1)[1].split(
            "\nfi\n", 1
        )[0]
        resume_branch, fresh_branch = stage3_block.split("\nelse\n", 1)
        self.assertIn("prepare_stage3_mounts_and_keys", resume_branch)
        self.assertIn("prepare_stage3_mounts_and_keys", fresh_branch)
        self.assertNotIn("mount_binary_packages", bootstrap_text)

        lifecycle_text = (
            REPO_ROOT / "lib" / "build" / "lifecycle.sh"
        ).read_text(encoding="utf-8")
        helper_start = lifecycle_text.index(
            "prepare_stage3_mounts_and_keys() {"
        )
        helper_end = lifecycle_text.index("\n}\n", helper_start)
        stage3_helper = lifecycle_text[helper_start:helper_end]
        self.assertIn("start_binary_packages_mount", stage3_helper)
        self.assertIn("finish_binary_packages_mount", stage3_helper)
        self.assertIn("cancel_binary_packages_mount", stage3_helper)
        self.assertNotIn("mount_binary_packages", stage3_helper)

        # bin/install.sh preserves REPO_STAGING_DIR bind mount before overlap.
        install_text = BIN_INSTALL_SH.read_text(encoding="utf-8")
        self.assertIn("start_ebuild_repositories_download", install_text)
        self.assertIn("finish_ebuild_repositories_download", install_text)
        self.assertIn("cancel_ebuild_repositories_download", install_text)
        self.assertLess(
            install_text.index(
                'mount_target_repo_staging "${REPO_STAGING_DIR}"'
            ),
            install_text.index("start_ebuild_repositories_download"),
        )

    def test_disk_image_builders_start_binpkg_mount_after_unshare(self) -> None:
        resources_sh_text = (
            REPO_ROOT / "lib" / "common" / "resources.sh"
        ).read_text(encoding="utf-8")
        reexec_start = resources_sh_text.index(
            "reexec_private_mount_namespace() {"
        )
        reexec_end = resources_sh_text.index("\n}\n", reexec_start)
        self.assertIn(
            "unshare --mount --propagation private",
            resources_sh_text[reexec_start:reexec_end],
        )

        image_sh_text = (
            REPO_ROOT / "lib" / "build" / "image.sh"
        ).read_text(encoding="utf-8")
        cloud_image_sh_text = (
            REPO_ROOT / "lib" / "build" / "cloud-image.sh"
        ).read_text(encoding="utf-8")
        self.assertNotIn(
            "reexec_private_mount_namespace() {", image_sh_text
        )
        self.assertNotIn(
            "reexec_private_mount_namespace() {", cloud_image_sh_text
        )

        self.assertIn("truncate ", cloud_image_sh_text)
        self.assertIn("managed_losetup ", cloud_image_sh_text)
        self.assertIn("prepare_chroot_environment", cloud_image_sh_text)

        disk_builders = (
            REPO_ROOT / "bin" / "build-gce.sh",
            REPO_ROOT / "bin" / "build-oci.sh",
            REPO_ROOT / "bin" / "build-ps4.sh",
        )
        early_call = 'start_binary_packages_mount "${PROFILE}"'
        for script_path in disk_builders:
            text = script_path.read_text(encoding="utf-8")
            self.assertIn(early_call, text, msg=str(script_path))
            reexec_idx = text.index("reexec_private_mount_namespace ")
            mount_idx = text.index(early_call)
            self.assertLess(reexec_idx, mount_idx, msg=str(script_path))
            if script_path.name in ("build-gce.sh", "build-oci.sh"):
                cloud_idx = text.index("build_cloud_disk_image")
                self.assertLess(mount_idx, cloud_idx, msg=str(script_path))
            else:
                truncate_idx = text.index("truncate ")
                losetup_idx = text.index("managed_losetup ")
                prepare_idx = text.index("prepare_chroot_environment")
                self.assertLess(mount_idx, truncate_idx, msg=str(script_path))
                self.assertLess(mount_idx, losetup_idx, msg=str(script_path))
                self.assertLess(mount_idx, prepare_idx, msg=str(script_path))

        build_install_text = (
            REPO_ROOT / "bin" / "build-install.sh"
        ).read_text(encoding="utf-8")
        self.assertNotIn("start_binary_packages_mount", build_install_text)


if __name__ == "__main__":
    unittest.main()
