"""Tests for modular lib/common/ and lib/build/ facades and purity."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestLibModules(unittest.TestCase):
    def test_facades_stay_thin(self) -> None:
        for rel in (
            "lib/core.sh",
            "lib/common.sh",
            "lib/build.sh",
            "lib/storageto.sh",
            "lib/image.sh",
            "lib/cloud-image.sh",
        ):
            lines = (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()
            self.assertLess(
                len(lines),
                150,
                msg=f"{rel} has {len(lines)} lines (expected < 150)",
            )

    def test_core_facade_has_no_host_side_effects(self) -> None:
        core_sh = REPO_ROOT / "lib" / "core.sh"
        proc = subprocess.run(
            [
                "bash",
                "-c",
                (
                    "set -euo pipefail; "
                    "required_commands=(); "
                    'source "$1"; '
                    '[[ "${_CORE_SH_INCLUDED}" == "1" ]] || exit 21; '
                    '[[ -n "${WORK_DIR}" ]] || exit 22; '
                    '[[ -z "$(trap -p EXIT)" ]] || exit 23; '
                    '[[ ! -v GENTOO_MIRROR_URL ]] || exit 24; '
                    '[[ ! -v BUILD_DIR ]] || exit 25; '
                    'for cmd in "${required_commands[@]}"; do '
                    '    case "${cmd}" in '
                    "        btrfs|cryptsetup|losetup|mount|rclone|unshare) "
                    "            exit 26 ;; "
                    "    esac; "
                    "done"
                ),
                "_",
                str(core_sh),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=(
                f"lib/core.sh failed isolation check "
                f"(rc={proc.returncode}): {proc.stderr}"
            ),
        )

    def test_domain_modules_stay_bounded(self) -> None:
        strict_build_caps = {
            "binpkgs-mount.sh": 450,
            "binpkgs-upload.sh": 450,
            "criu-timeout.sh": 450,
            "criu.sh": 450,
        }
        for directory, default_cap in (("common", 550), ("build", 550)):
            modules = sorted((REPO_ROOT / "lib" / directory).glob("*.sh"))
            self.assertTrue(modules, f"Expected modules under lib/{directory}/")
            for module in modules:
                cap = (
                    strict_build_caps.get(module.name, default_cap)
                    if directory == "build"
                    else default_cap
                )
                lines = module.read_text(encoding="utf-8").splitlines()
                rel = module.relative_to(REPO_ROOT)
                self.assertLess(
                    len(lines),
                    cap,
                    msg=f"{rel} has {len(lines)} lines (expected < {cap})",
                )

    def test_domain_modules_have_no_load_time_traps_or_readonly(self) -> None:
        modules = sorted((REPO_ROOT / "lib" / "common").glob("*.sh")) + sorted(
            (REPO_ROOT / "lib" / "build").glob("*.sh")
        )
        self.assertTrue(modules, "Expected domain modules under lib/")
        for module in modules:
            with self.subTest(module=str(module.relative_to(REPO_ROOT))):
                proc = subprocess.run(
                    [
                        "bash",
                        "-c",
                        (
                            "set -euo pipefail; "
                            "required_commands=(); "
                            'before="$(readonly -p)"; '
                            'source "$1"; '
                            'after="$(readonly -p)"; '
                            '[[ "${before}" == "${after}" ]] || exit 11; '
                            '[[ -z "$(trap -p EXIT)" ]] || exit 12; '
                            "(( ${#required_commands[@]} == 0 )) || exit 13"
                        ),
                        "_",
                        str(module),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=(
                        f"{module.relative_to(REPO_ROOT)} failed purity "
                        f"check (rc={proc.returncode}): {proc.stderr}"
                    ),
                )

    def test_consolidated_helpers_under_standalone_sourcing(self) -> None:
        logging_sh = REPO_ROOT / "lib" / "common" / "logging.sh"
        fs_sh = REPO_ROOT / "lib" / "common" / "fs.sh"
        repos_sh = REPO_ROOT / "lib" / "common" / "repos.sh"
        gpg_sh = REPO_ROOT / "lib" / "common" / "gpg.sh"

        with tempfile.TemporaryDirectory(prefix="fluffy-standalone-") as td:
            tmp = Path(td)
            root = tmp / "root"
            root.mkdir()
            worker_log = tmp / "workers.log"

            # Standalone fs.sh helpers
            fs_script = f"""
set -euo pipefail
source "{logging_sh}"
source "{fs_sh}"
chroot_create_directory "{root}" "{root}/etc/portage"
printf 'ok\\n' > "{root}/etc/portage/ok.conf"
validate_chroot_path "{root}" "{root}/etc/portage/ok.conf"
validate_chroot_read_path "{root}" "{root}/etc/portage/ok.conf"
! validate_chroot_read_path "{root}" "{root}/etc/portage/a"$'\\n'"b"
parent=""
leaf=""
_resolve_chroot_parent_and_leaf "{root}" "{root}/etc/portage/link" parent leaf
[[ "${{parent}}" == "{root.resolve()}/etc/portage" ]]
[[ "${{leaf}}" == "{root.resolve()}/etc/portage/link" ]]
"""
            fs_proc = subprocess.run(
                ["bash", "-c", fs_script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(fs_proc.returncode, 0, msg=fs_proc.stderr)

            # Standalone repos.sh worker pool & job-limit validator
            repos_script = f"""
set -euo pipefail
source "{logging_sh}"
source "{repos_sh}"
_validate_positive_job_limit "TEST_JOBS" "2"
! _validate_positive_job_limit "TEST_JOBS" "0"
worker() {{
    local entry="${{1}}"
    local name="${{entry%% *}}"
    if [[ "${{name}}" == "bad" ]]; then
        return 1
    fi
    printf '%s\\n' "${{name}}" >> "{worker_log}"
}}
_run_repo_worker_pool 2 worker "Failed item" "a u1" "b u2"
! _run_repo_worker_pool 2 worker "Failed item" "c u3" "bad u4"
"""
            repos_proc = subprocess.run(
                ["bash", "-c", repos_script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(repos_proc.returncode, 0, msg=repos_proc.stderr)
            self.assertIn("Failed item bad", repos_proc.stderr)
            self.assertEqual(
                set(worker_log.read_text(encoding="utf-8").splitlines()),
                {"a", "b", "c"},
            )

            # Standalone gpg.sh homedir helpers
            gpg_script = f"""
set -euo pipefail
source "{logging_sh}"
source "{gpg_sh}"
export TMPDIR="{tmp}"
ensure_ephemeral_gnupghome
[[ -d "${{_ephemeral_gnupghome}}" ]]
res_dir=""
_create_resume_gnupghome res_dir
[[ -d "${{res_dir}}" ]]
[[ "$(basename "${{res_dir}}")" == fluffy-gpg-resume.* ]]
[[ "$(stat --format='%a' "${{res_dir}}")" == "700" ]]
cleanup_ephemeral_gnupghome
[[ ! -e "${{res_dir}}" ]]
"""
            gpg_proc = subprocess.run(
                ["bash", "-c", gpg_script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(gpg_proc.returncode, 0, msg=gpg_proc.stderr)

            # Standalone s3.sh helpers
            s3_sh = REPO_ROOT / "lib" / "common" / "s3.sh"
            resources_sh = REPO_ROOT / "lib" / "common" / "resources.sh"
            s3_script = f"""
set -euo pipefail
source "{logging_sh}"
source "{fs_sh}"
source "{resources_sh}"
source "{s3_sh}"
export TMPDIR="{tmp}"
S3_BUCKET_NAME="test-bucket"
s3_rclone() {{
    if [[ "$1" == "lsf" ]]; then
        printf 'entry-a\\n'
        return 0
    fi
    return 0
}}
_s3_rclone_batch_op copy ":s3:b" "/dst" --
lsf_out=""
_s3_rclone_lsf lsf_out --files-only ":s3:test-bucket"
[[ "${{lsf_out}}" == "entry-a" ]]
[[ "${{#_active_temp_paths[@]}}" -eq 0 ]]
"""
            s3_proc = subprocess.run(
                ["bash", "-c", s3_script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(s3_proc.returncode, 0, msg=s3_proc.stderr)

            # Standalone ansible.sh helpers
            ansible_sh = REPO_ROOT / "lib" / "common" / "ansible.sh"
            key_file = tmp / "repo.asc"
            key_file.write_text("dummy\n", encoding="utf-8")
            ansible_repo = tmp / "ansible-repo"
            ansible_repo.mkdir()
            ansible_script = f"""
set -euo pipefail
source "{logging_sh}"
source "{fs_sh}"
source "{resources_sh}"
source "{ansible_sh}"
_ansible_validate_inputs "{root}" "https://example.test/repo.git" "{key_file}"
register_temp_path "{ansible_repo}"
_ansible_cleanup "{root}" "{ansible_repo}" "" "" 0
[[ ! -e "{ansible_repo}" ]]
[[ "${{#_active_temp_paths[@]}}" -eq 0 ]]
"""
            ansible_proc = subprocess.run(
                ["bash", "-c", ansible_script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                ansible_proc.returncode, 0, msg=ansible_proc.stderr
            )


if __name__ == "__main__":
    unittest.main()
