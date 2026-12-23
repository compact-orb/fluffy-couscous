"""Offline regression tests for build helpers under errexit suppression."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from tests.helpers import (
    REPO_ROOT,
    bash_prelude,
    prepare_isolated_workdir,
    run_bash,
    stub_missing_common_commands,
)

CLOUD_IMAGE_SH = REPO_ROOT / "lib" / "cloud-image.sh"
SYNC_OVERLAY_SH = REPO_ROOT / "bin" / "sync-overlay.sh"


def _extract_shell_func(path: Path, name: str) -> str:
    """Return a top-level shell function definition from path."""
    lines = path.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"{name}() {{")
    body: list[str] = []
    for line in lines[start:]:
        body.append(line)
        if line == "}":
            break
    return "\n".join(body) + "\n"


class TestErrexitSuppressionHelpers(unittest.TestCase):
    """Verify hardened helpers fail fast under both '||' and 'if !'."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="errexit-suppression-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        stub_missing_common_commands(
            self.mock_bin,
            extra=(
                "btrfs",
                "chattr",
                "criu",
                "curl",
                "mkfs.btrfs",
                "mkfs.vfat",
                "rclone",
                "sfdisk",
                "unshare",
            ),
        )
        self.build_dir, self.common_sh, self.build_sh = (
            prepare_isolated_workdir(self.tmp)
        )
        self.cloud_image_sh = (
            self.common_sh.parent / "cloud-image.sh"
        )
        self.target = self.tmp / "target"
        self.target.mkdir()
        self.marker = self.tmp / "downstream-called"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_suppressed_modes(
        self,
        setup_script: str,
        call_expr: str,
        *,
        include_cloud_image: bool = False,
        post_check: str = "",
    ) -> None:
        prelude = bash_prelude(
            common_sh=self.common_sh,
            build_sh=self.build_sh,
            include_build=True,
        )
        extra_src = (
            f'source "{self.cloud_image_sh}"\n'
            if include_cloud_image
            else ""
        )
        for mode, invoke in (
            ("or", f"rc=0\n{call_expr} || rc=$?\n"),
            (
                "if_not",
                f"rc=0\nif ! {call_expr}; then\n    rc=1\nfi\n",
            ),
        ):
            with self.subTest(mode=mode):
                if self.marker.exists():
                    self.marker.unlink()
                script = (
                    f"{prelude}"
                    f"{extra_src}"
                    f'MARKER="{self.marker}"\n'
                    f'TARGET="{self.target}"\n'
                    f"{setup_script}\n"
                    f"{invoke}"
                    'if (( rc == 0 )); then\n'
                    '    echo "EXPECTED_NONZERO" >&2\n'
                    "    exit 99\n"
                    "fi\n"
                    f"{post_check}\n"
                )
                res = run_bash(
                    script,
                    strict=True,
                    mock_bin=self.mock_bin,
                    tmpdir=self.tmp,
                )
                self.assertEqual(
                    res.returncode,
                    0,
                    msg=(
                        f"mode={mode}\nstdout={res.stdout}\n"
                        f"stderr={res.stderr}"
                    ),
                )
                self.assertFalse(
                    self.marker.exists(),
                    msg=f"mode={mode}: downstream command ran after failure",
                )

    def test_fetch_seed_stage_cleans_up_and_skips_extract_on_verify_fail(
        self,
    ) -> None:
        setup = (
            'created_dir_file="${TMPDIR}/seed-dir"\n'
            "mktemp() {\n"
            '    local d="${TMPDIR}/seed-dl-$$"\n'
            '    mkdir -p "${d}"\n'
            '    printf "%s" "${d}" > "${created_dir_file}"\n'
            '    printf "%s\\n" "${d}"\n'
            "}\n"
            "curl() {\n"
            '    local out=""\n'
            '    while (( $# > 0 )); do\n'
            '        if [[ "${1}" == "--output" ]]; then\n'
            '            out="${2}"; shift 2\n'
            "        else\n"
            "            shift\n"
            "        fi\n"
            "    done\n"
            '    if [[ -n "${out}" ]]; then\n'
            '        printf "dummy" > "${out}"\n'
            "    else\n"
            '        printf "20260101/stage3-amd64-llvm-20260101.tar.xz 1\\n"\n'
            "    fi\n"
            "}\n"
            "verify_clearsigned_text() { cat; }\n"
            "verify_file() { return 1; }\n"
            'tar_extract() { touch "${MARKER}"; }\n'
        )
        post = (
            'd="$(cat "${created_dir_file}")"\n'
            'if [[ -e "${d}" ]]; then\n'
            '    echo "TEMP_DIR_LEAKED:${d}" >&2\n'
            "    exit 1\n"
            "fi\n"
        )
        self._run_suppressed_modes(
            setup,
            'fetch_seed_stage "${TARGET}" "amd64" "stage3-amd64-llvm"',
            post_check=post,
        )

    def test_cloud_image_prepare_disk_aborts_on_subvolume_failure(
        self,
    ) -> None:
        setup = (
            'out_loop="" out_boot="" out_root=""\n'
            'mkdir -p "${TMPDIR}/img"\n'
            'truncate() { : > "${3}"; }\n'
            'managed_losetup() { printf "/dev/loop99\\n"; }\n'
            "sfdisk() { return 0; }\n"
            "wait_for_partition_devices() { return 0; }\n"
            "mkfs.vfat() { return 0; }\n"
            "mkfs.btrfs() { return 0; }\n"
            'blkid() { printf "1111-2222\\n"; }\n'
            "prepare_target_subvolumes() { return 1; }\n"
            'mount_target_subvolumes() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup,
            '_cloud_image_prepare_disk "amd64" "${TMPDIR}/img/out.raw" '
            '"${TARGET}" 0 out_loop out_boot out_root',
            include_cloud_image=True,
        )

    def test_prepare_target_subvolumes_aborts_on_btrfs_failure(self) -> None:
        setup = (
            "managed_mount() { return 0; }\n"
            "managed_unmount_all() { return 0; }\n"
            "btrfs() {\n"
            '    if [[ "${3:-}" == *"/home" ]]; then\n'
            "        return 1\n"
            "    fi\n"
            '    if [[ "${3:-}" == *"/var_log" ]]; then\n'
            '        touch "${MARKER}"\n'
            "    fi\n"
            "}\n"
        )
        self._run_suppressed_modes(
            setup,
            'prepare_target_subvolumes "/dev/fake" "${TARGET}"',
        )

    def test_mount_target_subvolumes_aborts_on_mount_failure(self) -> None:
        setup = (
            "_test_mounts=()\n"
            "managed_mount() { return 1; }\n"
            'create_directory() { if [[ "${1}" == *"/boot" ]]; then '
            'touch "${MARKER}"; fi; }\n'
        )
        self._run_suppressed_modes(
            setup,
            'mount_target_subvolumes "_test_mounts" "/dev/fake" '
            '"/dev/fake1" "${TARGET}" 0',
        )

    def test_configure_and_download_ebuild_repositories_abort(self) -> None:
        setup_cfg = (
            "download_ebuild_repositories() { return 1; }\n"
            'chroot_create_directory() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_cfg,
            'configure_ebuild_repositories "${TARGET}"',
        )
        setup_dl = (
            "_repos_downloaded=0\n"
            "load_ebuild_repositories() { _repo_entries=('gentoo|u|k'); }\n"
            "create_directory() { return 1; }\n"
            '_run_repo_worker_pool() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_dl,
            "download_ebuild_repositories",
        )

    def test_persist_ebuild_repositories_and_worker_abort(self) -> None:
        setup_persist = (
            "load_ebuild_repositories() { _repo_entries=('gentoo|u|k'); }\n"
            "chroot_create_directory() { return 1; }\n"
            '_run_repo_worker_pool() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_persist,
            'persist_ebuild_repositories "${TARGET}"',
        )
        setup_worker = (
            'mkdir -p "${LOCAL_REPOS_DIR}/gentoo" "${TARGET}/var/db/repos"\n'
            "mv() { return 1; }\n"
            'chown() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_worker,
            '_persist_ebuild_repository "${TARGET}" "gentoo" "u" "k"',
        )

    def test_quiesce_btrfs_for_snapshot_aborts_on_unmount_failure(
        self,
    ) -> None:
        setup = (
            "unmount_signing_keys() { return 1; }\n"
            'mount() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup,
            '_quiesce_btrfs_for_snapshot "${TARGET}"',
        )

    def test_import_signing_key_and_install_portage_gpg_key_abort(
        self,
    ) -> None:
        setup_import = (
            'export SIGNING_KEY="fake-key"\n'
            "ensure_ephemeral_gnupghome() { return 0; }\n"
            "gpg() {\n"
            '    if [[ "${*}" == *"--import-ownertrust"* ]]; then\n'
            '        touch "${MARKER}"\n'
            "    fi\n"
            '    if [[ "${*}" == *"--import"* ]]; then\n'
            "        return 1\n"
            "    fi\n"
            '    printf "fpr:::::::::ABCDEF1234567890:\\n"\n'
            "}\n"
        )
        self._run_suppressed_modes(
            setup_import,
            "import_signing_key",
            post_check='[[ ! -v _signing_key_fingerprint ]]',
        )
        setup_install = (
            "import_signing_key() { _signing_key_fingerprint='ABC'; }\n"
            "chroot_create_directory() { return 0; }\n"
            "chroot_managed_mount() { return 0; }\n"
            "gpg() { return 1; }\n"
            'chroot_install_file() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_install,
            'install_portage_gpg_key "${TARGET}"',
        )

    def test_publish_stage_and_resume_stage_abort(self) -> None:
        setup_stage = (
            "create_directory() { return 1; }\n"
            's3_rclone() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_stage,
            'publish_stage_archive "${TARGET}" "amd64/llvm" "stage3"',
        )
        setup_resume = (
            'export RESUME_ENCRYPTION_KEY="secret"\n'
            "_quiesce_btrfs_for_snapshot() { return 1; }\n"
            's3_rclone() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_resume,
            'publish_resume_stage "${TARGET}" "run-123" "amd64/llvm" "stage3"',
        )

    def test_fetch_project_stage_and_create_stage_download_dir_abort(
        self,
    ) -> None:
        setup_fetch = (
            "s3_rclone() { return 1; }\n"
            'tar_extract() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_fetch,
            'fetch_project_stage "${TARGET}" "amd64/llvm" "stage3"',
        )
        setup_dir = "mktemp() { return 1; }\n"
        self._run_suppressed_modes(
            setup_dir,
            '_s3_create_stage_download_dir "stage3" "${TARGET}"',
        )

    def test_start_binary_packages_mount_and_ensure_host_dir_abort(
        self,
    ) -> None:
        setup_start = (
            "_ensure_host_binpkgs_dir() { return 1; }\n"
            's3_rclone() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_start,
            'start_binary_packages_mount "amd64/llvm"',
            post_check='[[ -z "${_binpkg_mount_pid}" ]]',
        )
        setup_ensure = (
            '_host_binpkgs_dir=""\n'
            "mktemp() { return 1; }\n"
        )
        self._run_suppressed_modes(
            setup_ensure,
            "_ensure_host_binpkgs_dir",
            post_check='[[ -z "${_host_binpkgs_dir}" ]]',
        )

    def test_portage_cache_dirs_and_gpg_keyring_abort(self) -> None:
        setup_cache = (
            "chroot_create_nocow_directory() { return 1; }\n"
            'chown() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_cache,
            '_prepare_portage_cache_dirs "${TARGET}"',
        )
        setup_gpg = (
            "chroot_create_directory() { return 1; }\n"
            'chroot_install_file() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_gpg,
            '_configure_portage_gpg_keyring "${TARGET}"',
        )

    def test_prepare_chroot_filesystem_aborts_on_mount_failure(self) -> None:
        setup = (
            "chroot_managed_mount() { return 1; }\n"
            'chroot_create_file() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup,
            'prepare_chroot_filesystem "${TARGET}"',
        )

    def test_criu_restore_chroot_and_stage_start_files_abort(self) -> None:
        setup_restore = (
            'mkdir -p "${TMPDIR}/criu"\n'
            "restore_args=()\n"
            'out_pid=""\n'
            "chroot_remove() { return 1; }\n"
            'criu() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup_restore,
            '_criu_restore_chroot "${TARGET}" "${TMPDIR}/criu" 4 '
            "restore_args out_pid",
        )
        setup_stage = (
            "calls=0\n"
            "force_remove() { return 0; }\n"
            "chroot_remove() { return 0; }\n"
            "chroot_create_file() {\n"
            "    calls=$(( calls + 1 ))\n"
            "    if (( calls == 1 )); then\n"
            "        return 1\n"
            "    fi\n"
            '    touch "${MARKER}"\n'
            "}\n"
        )
        self._run_suppressed_modes(
            setup_stage,
            '_criu_stage_start_files "${TARGET}" "${TMPDIR}/criu" "" "true"',
        )

    def test_chroot_run_and_criu_fail_closed_on_invalid_timeout(self) -> None:
        base_setup = (
            "prepare_criu_chroot_filesystem() { return 0; }\n"
            'get_criu_dir() { printf "%s/criu\\n" "${TMPDIR}"; }\n'
            "_criu_validate_paths() { return 0; }\n"
            'get_criu_glibc_tunables() { printf ""; }\n'
            'collect_criu_ext_mount_maps() { return 0; }\n'
            '_criu_launch_chroot() { touch "${MARKER}"; }\n'
            '_criu_wait_or_dump() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            f'CHROOT_TIMEOUT="not-a-duration"\n{base_setup}',
            'chroot_run "${TARGET}" "true"',
        )
        self._run_suppressed_modes(
            f'CHROOT_TIMEOUT="10x"\n{base_setup}',
            'chroot_run_criu "${TARGET}" "true"',
        )

    def test_verify_clearsigned_text_fails_closed_on_mktemp_failure(
        self,
    ) -> None:
        setup = (
            'key_file="${TMPDIR}/release.asc"\n'
            ': > "${key_file}"\n'
            'gnupg_dir="${TMPDIR}/fake-gnupg"\n'
            'mkdir -p "${gnupg_dir}"\n'
            "create_isolated_gnupghome() {\n"
            '    local -n out_ref="${2}"\n'
            '    out_ref="${gnupg_dir}"\n'
            "}\n"
            "_extract_primary_fingerprints() {\n"
            '    printf "ABCDEF1234567890\\n"\n'
            "}\n"
            "mktemp() { return 1; }\n"
            'register_temp_path() { touch "${MARKER}"; }\n'
            'chmod() { touch "${MARKER}"; }\n'
            'gpg() { touch "${MARKER}"; }\n'
        )
        self._run_suppressed_modes(
            setup,
            'verify_clearsigned_text "${key_file}" <<< "signed"',
        )

    def _assert_cmd_subst_fails_closed(
        self,
        script_body: str,
        *,
        forbid_stderr: str = "",
    ) -> None:
        script = (
            "shopt -u inherit_errexit\n"
            f'MARKER="{self.marker}"\n'
            f"{script_body}\n"
        )
        if self.marker.exists():
            self.marker.unlink()
        res = run_bash(
            script,
            strict=True,
            mock_bin=self.mock_bin,
            tmpdir=self.tmp,
        )
        self.assertEqual(
            res.returncode,
            0,
            msg=f"stdout={res.stdout}\nstderr={res.stderr}",
        )
        self.assertFalse(
            self.marker.exists(),
            msg="downstream command ran after failure inside $(...)",
        )
        if forbid_stderr:
            self.assertNotIn(forbid_stderr, res.stderr)

    def test_resolve_remote_sha_fails_closed_in_cmd_subst(self) -> None:
        func_src = _extract_shell_func(SYNC_OVERLAY_SH, "resolve_remote_sha")
        script = (
            'BRANCH="main"\n'
            "git_network_retry() { return 1; }\n"
            f"{func_src}"
            "rc=0\n"
            'out="$(resolve_remote_sha "https://example.invalid/repo.git")" '
            "|| rc=$?\n"
            "if (( rc == 0 )); then\n"
            '    echo "EXPECTED_NONZERO" >&2\n'
            "    exit 99\n"
            "fi\n"
        )
        self._assert_cmd_subst_fails_closed(script)

    def test_commit_tree_sha_fails_closed_in_cmd_subst(self) -> None:
        func_src = _extract_shell_func(SYNC_OVERLAY_SH, "commit_tree_sha")
        script = (
            "git() { return 1; }\n"
            'awk() { touch "${MARKER}"; }\n'
            f"{func_src}"
            "rc=0\n"
            'out="$(commit_tree_sha "deadbeef")" || rc=$?\n'
            "if (( rc == 0 )); then\n"
            '    echo "EXPECTED_NONZERO" >&2\n'
            "    exit 99\n"
            "fi\n"
        )
        self._assert_cmd_subst_fails_closed(script)

    def test_resolve_profile_packages_fails_closed_in_cmd_subst(self) -> None:
        prelude = bash_prelude(common_sh=self.common_sh)
        profiles_file = REPO_ROOT / "config" / "profiles"
        first_profile = next(
            line.split()[0]
            for line in profiles_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        script_awk = (
            f"{prelude}"
            "awk() { return 1; }\n"
            'read_package_list() { touch "${MARKER}"; }\n'
            "rc=0\n"
            f'out="$(resolve_profile_packages "{first_profile}")" || rc=$?\n'
            "if (( rc == 0 )); then\n"
            '    echo "EXPECTED_NONZERO" >&2\n'
            "    exit 99\n"
            "fi\n"
        )
        self._assert_cmd_subst_fails_closed(
            script_awk, forbid_stderr="not found in config/profiles"
        )

        script_read = (
            f"{prelude}"
            "read_package_list() { return 1; }\n"
            "rc=0\n"
            f'out="$(resolve_profile_packages "{first_profile}")" || rc=$?\n'
            "if (( rc == 0 )); then\n"
            '    echo "EXPECTED_NONZERO" >&2\n'
            "    exit 99\n"
            "fi\n"
        )
        self._assert_cmd_subst_fails_closed(
            script_read, forbid_stderr="No packages resolved"
        )


if __name__ == "__main__":
    unittest.main()
