#!/usr/bin/env python3
"""Unit tests for bootstrap handoff, seed ordering, and sparse packaging."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

try:
    from tests.helpers import REPO_ROOT
except ModuleNotFoundError:
    from helpers import REPO_ROOT


class TestSparseImagePackaging(unittest.TestCase):
    def test_publish_resume_stage_uses_sparse_tar_not_raw_zstd(self) -> None:
        text = (REPO_ROOT / "lib" / "build" / "stages.sh").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"^publish_resume_stage\(\) \{.*?^\}",
            text,
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match)
        body = match.group(0)
        self.assertIn("package_sparse_image /btrfs.img -", body)
        self.assertIn("s3_rclone rcat", body)
        self.assertNotIn("${image_file}", body)
        self.assertNotIn("${encrypted_file}", body)
        self.assertNotRegex(body, r"\bzstd\b")
        self.assertNotIn(".img.zst", text)

    def test_build_ps4_uses_sparse_tar_not_raw_zstd(self) -> None:
        text = (REPO_ROOT / "bin" / "build-ps4.sh").read_text(encoding="utf-8")
        self.assertIn('OUTPUT_FILE="${PS4_DIR}/linux.img.tar.zst"', text)
        self.assertIn(
            'write_and_sign_stream "${OUTPUT_FILE}" "${OUTPUT_SIG_FILE}" \\\n'
            '    package_sparse_image "${RAW_IMAGE}" -',
            text,
        )
        self.assertNotIn('sign_file "${OUTPUT_FILE}"', text)
        self.assertNotRegex(text, re.compile(r"^\s*zstd\b", re.MULTILINE))
        self.assertNotIn("${RAW_IMAGE}.zst", text)

    def test_build_gce_uses_single_pass_write_and_sign_stream(self) -> None:
        text = (REPO_ROOT / "bin" / "build-gce.sh").read_text(encoding="utf-8")
        self.assertIn(
            'write_and_sign_stream "${image_file}" "${image_sig_file}" \\\n'
            '    tar --create --directory="${RAW_DIR}" --file=- \\\n'
            '    --format=oldgnu "${tar_compress_args[@]}" "disk.raw"',
            text,
        )
        self.assertNotIn('sign_file "${image_file}"', text)

    def test_readme_matches_ps4_artifact_and_sparse_tar_extraction(
        self,
    ) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("linux.img.tar.zst", readme)
        self.assertNotIn("linux.img.zst", readme)
        self.assertIn(
            'tar --extract --file="linux.img.tar.zst" --sparse', readme
        )
        self.assertIn('--use-compress-program="zstd"', readme)


class TestBootstrapStage3InitHandoff(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bootstrap-handoff-test-"))
        self.repo_dir = self.tmp / "repo"
        (self.repo_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", self.repo_dir / "lib")
        (self.repo_dir / "config").mkdir(parents=True)
        (self.repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.repo_dir / "bin" / "bootstrap.sh",
        )
        shutil.copy2(
            REPO_ROOT / "config" / "env",
            self.repo_dir / "config" / "env",
        )
        self.events_log = self.tmp / "events.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bootstrap(
        self,
        *,
        timeout: str,
        start_time: int,
        stage3_exit: int = 0,
        resume_id: str = "12345",
    ) -> subprocess.CompletedProcess[str]:
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = f"""
EVENTS_LOG="{self.events_log}"
STAGE3_EXIT="{stage3_exit}"

_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}

check_root() {{ :; }}
check_required_commands() {{ :; }}
chroot_install_file() {{ :; }}
prepare_chroot_environment() {{
    local target_dir="${{!#}}"
    mkdir --parents "${{BUILD_DIR}}/seed/tmp/stage/var/cache/edb"
    _record "prepare_chroot_environment"
}}
remove_portage_configuration() {{ :; }}
configure_portage() {{
    _record "configure_portage" "$3"
}}
install_secureboot_keys() {{ :; }}
install_portage_gpg_key() {{ :; }}
mount_repos() {{ :; }}
unmount_repos() {{ _record "unmount_repos"; }}
unmount_signing_keys() {{ _record "unmount_signing_keys"; }}
start_binary_packages_mount() {{ _record "start_binary_packages_mount"; }}
finish_binary_packages_mount() {{ _record "finish_binary_packages_mount"; }}
chroot_run() {{
    local target_dir="$1"
    if [[ "${{target_dir}}" == "${{STAGE_DIR}}" ]]; then
        _record "chroot_run" "stage3" "${{CHROOT_TIMEOUT:-}}"
        return "${{STAGE3_EXIT}}"
    fi
    mkdir --parents "${{SEED_STAGE_BIND_DIR}}/var/cache/edb"
    _record "chroot_run" "stage1"
    return 0
}}
publish_resume_stage() {{
    _record "publish_resume_stage" "$4"
}}
clear_resume_stage() {{
    shift 2
    _record "clear_resume_stage" "$@"
}}
handle_build_timeout() {{
    local resume_id="$4"
    shift 5
    _record "handle_build_timeout" "${{resume_id}}" "$@"
    exit 0
}}
handle_build_failure() {{
    local exit_code="$4"
    shift 4
    _record "handle_build_failure" "${{exit_code}}" "$@"
    exit "${{exit_code}}"
}}
finish_stage_build() {{
    shift 3
    _record "finish_stage_build" "$@"
}}
"""
        (self.repo_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )

        cmd = [
            "bash",
            str(self.repo_dir / "bin" / "bootstrap.sh"),
            "--profile",
            "gentoo:default/linux/amd64/23.0",
            "--seed-stage",
            "gentoo:default/linux/amd64/23.0",
            "--timeout",
            timeout,
            "--start-time",
            str(start_time),
        ]
        if resume_id:
            cmd.extend(["--resume-id", resume_id])

        return subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            text=True,
        )

    def test_continues_directly_into_stage3_when_over_600s_remain(
        self,
    ) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="330m",
            start_time=now - 60,
            stage3_exit=0,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertNotIn("publish_resume_stage stage3-init", events)
        self.assertIn("configure_portage stage3", events)
        self.assertTrue(
            any(e.startswith("chroot_run stage3 ") for e in events),
            msg=events,
        )
        self.assertIn(
            "finish_stage_build stage3 stage3-init stage1 seed-ready"
            " seed-update",
            events,
        )
        self.assertNotIn(
            "clear_resume_stage stage3-init stage1 seed-ready seed-update",
            events,
        )
        build_dir = self.repo_dir / "build"
        self.assertFalse((build_dir / "seed").exists())
        self.assertTrue((build_dir / "stage").is_dir())
        self.assertFalse(
            (build_dir / "stage" / "var" / "cache" / "edb").exists()
        )

    def test_uploads_stage3_init_and_exits_when_600s_or_less_remain(
        self,
    ) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="10m",
            start_time=now - 1,
            stage3_exit=0,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        combined = result.stdout + result.stderr
        self.assertIn("Stage 1 finished with <= 10m remaining;", combined)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("publish_resume_stage stage3-init", events)
        self.assertIn(
            "clear_resume_stage stage1 seed-ready seed-update", events
        )
        self.assertNotIn("configure_portage stage3", events)
        self.assertFalse(
            any(e.startswith("chroot_run stage3 ") for e in events),
            msg=events,
        )
        build_dir = self.repo_dir / "build"
        self.assertFalse((build_dir / "seed").exists())
        self.assertTrue((build_dir / "stage").is_dir())
        self.assertFalse(
            (build_dir / "stage" / "var" / "cache" / "edb").exists()
        )

    def test_stage3_timeout_clears_all_prior_snapshots(self) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="330m",
            start_time=now - 60,
            stage3_exit=124,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertFalse(
            any(e.startswith("clear_resume_stage") for e in events),
            msg=events,
        )
        self.assertIn(
            "handle_build_timeout 12345 stage3-init stage1 seed-ready"
            " seed-update",
            events,
        )

    def test_stage3_failure_clears_all_prior_snapshots(self) -> None:
        now = int(time.time())
        result = self._run_bootstrap(
            timeout="330m",
            start_time=now - 60,
            stage3_exit=2,
        )
        self.assertEqual(result.returncode, 2, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertFalse(
            any(e.startswith("clear_resume_stage") for e in events),
            msg=events,
        )
        self.assertIn(
            "handle_build_failure 2 stage3-init stage1 seed-ready"
            " seed-update",
            events,
        )


class TestBootstrapSeedPortageOrdering(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bootstrap-seed-order-"))
        self.repo_dir = self.tmp / "repo"
        (self.repo_dir / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "lib", self.repo_dir / "lib")
        (self.repo_dir / "config").mkdir(parents=True)
        (self.repo_dir / "keys").mkdir(parents=True)

        shutil.copy2(
            REPO_ROOT / "bin" / "bootstrap.sh",
            self.repo_dir / "bin" / "bootstrap.sh",
        )
        shutil.copy2(
            REPO_ROOT / "config" / "env",
            self.repo_dir / "config" / "env",
        )
        self.events_log = self.tmp / "events.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bootstrap(
        self,
        *,
        extra_args: list[str] | None = None,
        seed_update_exit: int = 0,
        resume_stage: str = "",
        timeout: str = "330m",
        start_time: int | None = None,
        resume_id: str = "12345",
    ) -> subprocess.CompletedProcess[str]:
        self.events_log.unlink(missing_ok=True)
        if start_time is None:
            start_time = int(time.time()) - 60

        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        stubs = f"""
EVENTS_LOG="{self.events_log}"
SEED_UPDATE_EXIT="{seed_update_exit}"
MOCK_RESUME_STAGE="{resume_stage}"

_record() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "${{EVENTS_LOG}}"
}}

check_root() {{ :; }}
check_required_commands() {{ :; }}
chroot_create_file() {{ :; }}
chroot_install_file() {{ :; }}
chroot_create_directory() {{
    mkdir --parents "$2"
}}
resolve_resume_stage() {{
    if [[ -n "${{MOCK_RESUME_STAGE}}" ]]; then
        if [[ "${{MOCK_RESUME_STAGE}}" != "seed-ready" ]]; then
            mkdir --parents "${{SEED_CRIU_DIR}}"
        fi
        printf '%s\\n' "${{MOCK_RESUME_STAGE}}"
        return 0
    fi
    return 1
}}
prepare_chroot_environment() {{
    mkdir --parents "${{BUILD_DIR}}/seed/tmp/stage/var/cache/edb"
    _record "prepare_chroot_environment"
}}
remove_portage_configuration() {{
    _record "remove_portage_configuration"
}}
configure_portage() {{
    _record "configure_portage" "$3"
}}
install_secureboot_keys() {{
    _record "install_secureboot_keys"
}}
install_portage_gpg_key() {{ :; }}
mount_repos() {{ :; }}
unmount_repos() {{ _record "unmount_repos"; }}
unmount_signing_keys() {{ _record "unmount_signing_keys"; }}
start_binary_packages_mount() {{ :; }}
finish_binary_packages_mount() {{ :; }}
chroot_run() {{
    local target_dir="$1"
    local cmd="${{2:-}}"
    if [[ "${{target_dir}}" == "${{STAGE_DIR}}" ]]; then
        _record "chroot_run" "stage3"
        return 0
    fi
    if [[ "${{cmd}}" == *"/tmp/build.py"* ]]; then
        mkdir --parents "${{SEED_STAGE_BIND_DIR}}/var/cache/edb"
        _record "chroot_run" "stage1"
        return 0
    fi
    if [[ "${{cmd}}" == *"sys-apps/baselayout"* ]]; then
        _record "chroot_run" "stage1-baselayout"
        return 0
    fi
    if [[ "${{cmd}}" == *"dev-lang/perl"* ]]; then
        _record "chroot_run" "workaround-seed-update" \
            "${{CHROOT_CRIU_RESUME:-0}}"
        return "${{SEED_UPDATE_EXIT}}"
    fi
    if [[ "${{cmd}}" == *"--getbinpkg"* && "${{cmd}}" == *"@world"* ]]; then
        if (( WORKAROUND == 1 )); then
            _record "chroot_run" "workaround-world"
            return 0
        fi
        _record "chroot_run" "seed-update" "${{CHROOT_CRIU_RESUME:-0}}"
        return "${{SEED_UPDATE_EXIT}}"
    fi
    if [[ -z "${{cmd}}" && "${{CHROOT_CRIU_RESUME:-0}}" == "1" ]]; then
        _record "chroot_run" "seed-update" "${{CHROOT_CRIU_RESUME:-0}}"
        return "${{SEED_UPDATE_EXIT}}"
    fi
    _record "chroot_run" "workaround-prep"
    return 0
}}
publish_resume_stage() {{
    _record "publish_resume_stage" "$4"
}}
clear_resume_stage() {{
    shift 2
    _record "clear_resume_stage" "$@"
}}
finish_stage_build() {{
    _record "finish_stage_build" "$4"
}}
"""
        (self.repo_dir / "lib" / "build.sh").write_text(
            build_sh + "\n" + stubs, encoding="utf-8"
        )

        cmd = [
            "bash",
            str(self.repo_dir / "bin" / "bootstrap.sh"),
            "--profile",
            "automatic-journey:amd64/x86-64-v3/gnome",
            "--timeout",
            timeout,
            "--start-time",
            str(start_time),
        ]
        if resume_id:
            cmd.extend(["--resume-id", resume_id])
        if extra_args:
            cmd.extend(extra_args)

        return subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            text=True,
        )

    def test_default_seed_runs_binpkg_update_before_stage1_portage(
        self,
    ) -> None:
        result = self._run_bootstrap()
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        seed_idx = events.index("chroot_run seed-update 0")
        rm_idx = events.index("remove_portage_configuration")
        cfg_idx = events.index("configure_portage stage1")
        sb_idx = events.index("install_secureboot_keys")
        baselayout_idx = events.index("chroot_run stage1-baselayout")
        stage1_idx = events.index("chroot_run stage1")

        self.assertLess(seed_idx, rm_idx, msg=events)
        self.assertLess(rm_idx, cfg_idx, msg=events)
        self.assertLess(cfg_idx, sb_idx, msg=events)
        self.assertLess(sb_idx, baselayout_idx, msg=events)
        self.assertLess(baselayout_idx, stage1_idx, msg=events)
        self.assertEqual(events.count("configure_portage stage1"), 1)

    def test_seed_update_timeout_and_resume_preserves_portage_order(
        self,
    ) -> None:
        first = self._run_bootstrap(seed_update_exit=124)
        self.assertEqual(first.returncode, 0, msg=first.stderr)

        first_events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("chroot_run seed-update 0", first_events)
        self.assertIn("publish_resume_stage seed-update", first_events)
        self.assertNotIn("remove_portage_configuration", first_events)
        self.assertNotIn("configure_portage stage1", first_events)
        self.assertNotIn("install_secureboot_keys", first_events)

        resumed = self._run_bootstrap(
            extra_args=["--resume"],
            resume_stage="seed-update",
            seed_update_exit=0,
        )
        self.assertEqual(resumed.returncode, 0, msg=resumed.stderr)

        resumed_events = self.events_log.read_text(
            encoding="utf-8"
        ).splitlines()
        seed_idx = resumed_events.index("chroot_run seed-update 1")
        rm_idx = resumed_events.index("remove_portage_configuration")
        cfg_idx = resumed_events.index("configure_portage stage1")
        sb_idx = resumed_events.index("install_secureboot_keys")
        baselayout_idx = resumed_events.index("chroot_run stage1-baselayout")
        stage1_idx = resumed_events.index("chroot_run stage1")

        self.assertLess(seed_idx, rm_idx, msg=resumed_events)
        self.assertLess(rm_idx, cfg_idx, msg=resumed_events)
        self.assertLess(cfg_idx, sb_idx, msg=resumed_events)
        self.assertLess(sb_idx, baselayout_idx, msg=resumed_events)
        self.assertLess(baselayout_idx, stage1_idx, msg=resumed_events)
        self.assertEqual(resumed_events.count("configure_portage stage1"), 1)

    def test_seed_stage_applies_stage1_portage_immediately(self) -> None:
        result = self._run_bootstrap(
            extra_args=[
                "--seed-stage",
                "gentoo:default/linux/amd64/23.0",
            ],
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        self.assertFalse(
            any(e.startswith("chroot_run seed-update") for e in events),
            msg=events,
        )
        prep_idx = events.index("prepare_chroot_environment")
        rm_idx = events.index("remove_portage_configuration")
        cfg_idx = events.index("configure_portage stage1")
        sb_idx = events.index("install_secureboot_keys")
        baselayout_idx = events.index("chroot_run stage1-baselayout")

        self.assertLess(prep_idx, rm_idx, msg=events)
        self.assertLess(rm_idx, cfg_idx, msg=events)
        self.assertLess(cfg_idx, sb_idx, msg=events)
        self.assertLess(sb_idx, baselayout_idx, msg=events)
        self.assertEqual(events.count("configure_portage stage1"), 1)

    def test_workaround_applies_stage1_portage_before_workaround_update(
        self,
    ) -> None:
        result = self._run_bootstrap(extra_args=["--workaround"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        events = self.events_log.read_text(encoding="utf-8").splitlines()
        world_idx = events.index("chroot_run workaround-world")
        rm_idx = events.index("remove_portage_configuration")
        cfg_idx = events.index("configure_portage stage1")
        sb_idx = events.index("install_secureboot_keys")
        seed_idx = events.index("chroot_run workaround-seed-update 0")

        self.assertLess(world_idx, rm_idx, msg=events)
        self.assertLess(rm_idx, cfg_idx, msg=events)
        self.assertLess(cfg_idx, sb_idx, msg=events)
        self.assertLess(sb_idx, seed_idx, msg=events)
        self.assertEqual(events.count("configure_portage stage1"), 1)

    def test_resume_distinguishes_s3_error_from_missing_snapshot(
        self,
    ) -> None:
        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        cases = (
            (
                "missing_snapshot",
                4,
                1,
                "No resume snapshot found",
            ),
            (
                "s3_outage",
                7,
                2,
                "Failed to query S3 for resume snapshots",
            ),
        )
        for label, rclone_rc, expected_rc, expected_msg in cases:
            with self.subTest(case=label):
                stubs = f"""
check_root() {{ :; }}
check_required_commands() {{ :; }}
s3_rclone() {{
    printf 'simulated rclone rc %d\\n' "{rclone_rc}" >&2
    return {rclone_rc}
}}
"""
                (self.repo_dir / "lib" / "build.sh").write_text(
                    build_sh + "\n" + stubs, encoding="utf-8"
                )
                env = os.environ.copy()
                env["TMPDIR"] = str(self.tmp)
                res = subprocess.run(
                    [
                        "bash",
                        str(self.repo_dir / "bin" / "bootstrap.sh"),
                        "--profile=automatic-journey:amd64/x86-64-v3/gnome",
                        "--resume",
                        "--resume-id=12345",
                    ],
                    capture_output=True,
                    check=False,
                    env=env,
                    text=True,
                )
                self.assertEqual(res.returncode, expected_rc, msg=res.stderr)
                self.assertIn(expected_msg, res.stderr)


if __name__ == "__main__":
    unittest.main()
