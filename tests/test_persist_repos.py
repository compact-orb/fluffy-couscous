#!/usr/bin/env python3
"""Unit and behavioral tests for parallel repository persistence."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        COMMON_SH,
        REPO_ROOT,
        bash_prelude,
        run_bash,
    )
except ModuleNotFoundError:
    from helpers import (
        COMMON_SH,
        REPO_ROOT,
        bash_prelude,
        run_bash,
    )
INSTALL_SH = REPO_ROOT / "bin" / "install.sh"
BUILD_GCE_SH = REPO_ROOT / "bin" / "build-gce.sh"
BUILD_OCI_SH = REPO_ROOT / "bin" / "build-oci.sh"
BUILD_PS4_SH = REPO_ROOT / "bin" / "build-ps4.sh"

FIVE_REPOS = [
    "gentoo",
    "automatic-journey",
    "guru",
    "steam-overlay",
    "gentoo-zh",
]


def _create_fixture_repos(base_dir: Path) -> dict[str, int]:
    """Create five fixture ebuild repos and return their directory inodes."""
    inodes: dict[str, int] = {}
    for repo in FIVE_REPOS:
        repo_dir = base_dir / repo
        git_dir = repo_dir / ".git" / "refs" / "heads"
        git_dir.mkdir(parents=True)
        head_file = repo_dir / ".git" / "HEAD"
        head_file.write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git_dir / "main").write_text("0" * 40 + "\n", encoding="utf-8")
        ebuild_dir = repo_dir / "app-misc" / f"pkg-{repo}"
        ebuild_dir.mkdir(parents=True)
        script_file = ebuild_dir / "hook.sh"
        script_file.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        script_file.chmod(0o755)
        os.symlink(".git/HEAD", repo_dir / "head-link")
        inodes[repo] = repo_dir.stat().st_ino
    return inodes


def _traversable_tempdir() -> Path:
    """Return a world-traversable base temp directory for setpriv tests."""
    base = Path(tempfile.gettempdir()).resolve()
    while base != base.parent and not all(
        p.stat().st_mode & 0o001 for p in (base, *base.parents)
    ):
        base = base.parent
    return base


def _can_run_as_root() -> bool:
    """Return True if already root or passwordless sudo is available."""
    if os.geteuid() == 0:
        return True
    res = subprocess.run(
        ["sudo", "-n", "true"],
        capture_output=True,
        check=False,
    )
    return res.returncode == 0


def _run_root_bash(script: str) -> subprocess.CompletedProcess[str]:
    """Execute a strict-mode bash snippet as root."""
    cmd = ["bash", "-euo", "pipefail", "-c", script]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    return subprocess.run(cmd, capture_output=True, text=True)


def _init_local_git_repo(repo_dir: Path) -> None:
    """Create a minimal local git repository for sync tests."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.test",
    }
    subprocess.run(
        ["git", "-C", str(repo_dir), "init", "--quiet"],
        check=True,
        env=git_env,
    )
    (repo_dir / "README").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", "README"],
        check=True,
        env=git_env,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "commit",
            "--message",
            "initial",
            "--quiet",
        ],
        check=True,
        env=git_env,
    )


class TestPersistReposStatic(unittest.TestCase):
    def test_required_commands_include_mv_and_stat_sorted(self) -> None:
        text = COMMON_SH.read_text(encoding="utf-8")
        match = re.search(
            r"required_commands\+=\((.*?)\)", text, flags=re.DOTALL
        )
        self.assertIsNotNone(match)
        assert match is not None
        cmds = re.findall(r'"([^"]+)"', match.group(1))
        self.assertIn("mv", cmds)
        self.assertIn("stat", cmds)
        self.assertEqual(cmds, sorted(cmds))

    def test_install_sh_stages_on_root_subvolume_and_moves(self) -> None:
        text = INSTALL_SH.read_text(encoding="utf-8")
        self.assertIn(
            'readonly REPO_STAGING_DIR='
            '"${INSTALL_MOUNT_DIR}/var/db/.repos-tmp"',
            text,
        )
        self.assertNotIn("var/" + "tmp/repos", text)
        subvol_pos = text.index("mount_target_subvolumes")
        stage_pos = text.index(
            'mount_target_repo_staging "${REPO_STAGING_DIR}"'
        )
        finalize_call = (
            'finalize_target_portage "${INSTALL_MOUNT_DIR}" "${PROFILE}"'
            ' "move" \\\n    "${REPO_STAGING_DIR}"'
        )
        finalize_pos = text.index(finalize_call)
        unmount_pos = text.index(
            'unmount_target_repo_staging "${REPO_STAGING_DIR}"'
        )
        self.assertLess(subvol_pos, stage_pos)
        self.assertLess(stage_pos, finalize_pos)
        self.assertLess(finalize_pos, unmount_pos)

    def test_callers_preserve_call_order(self) -> None:
        target_text = (REPO_ROOT / "lib" / "common" / "target.sh").read_text(
            encoding="utf-8"
        )
        func_match = re.search(
            r"finalize_target_portage\(\) \{(.*?)\n\}",
            target_text,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(func_match)
        assert func_match is not None
        body = func_match.group(1)
        self.assertLess(
            body.index("unmount_repos"),
            body.index("persist_ebuild_repositories"),
        )
        make_conf_call = (
            'chroot_create_empty_file "${target_root}" \\\n'
            '        "${target_root}/etc/portage/make.conf"'
        )
        self.assertLess(
            body.index("persist_ebuild_repositories"),
            body.index(make_conf_call),
        )

        for script_path in (BUILD_GCE_SH, BUILD_OCI_SH):
            with self.subTest(script=script_path.name):
                text = script_path.read_text(encoding="utf-8")
                self.assertIn("build_cloud_disk_image", text)

        images_sh = (
            REPO_ROOT / "lib" / "build" / "cloud-image.sh"
        ).read_text(encoding="utf-8")
        disk_start = images_sh.index("_cloud_image_prepare_disk() {")
        cloud_body = images_sh[disk_start:]
        self.assertIn(
            'local repo_staging_dir="${target_root}/var/db/.repos-tmp"',
            cloud_body,
        )
        subvol_pos = cloud_body.index("mount_target_subvolumes")
        stage_pos = cloud_body.index(
            'mount_target_repo_staging "${repo_staging_dir}"'
        )
        prep_pos = cloud_body.index("prepare_chroot_environment")
        finalize_pos = cloud_body.index(
            'finalize_target_portage "${target_root}" "${profile}"'
            ' "move" \\\n        "${repo_staging_dir}"'
        )
        unmount_pos = cloud_body.index(
            'unmount_target_repo_staging "${repo_staging_dir}"'
        )
        self.assertLess(subvol_pos, stage_pos)
        self.assertLess(stage_pos, prep_pos)
        self.assertLess(prep_pos, finalize_pos)
        self.assertLess(finalize_pos, unmount_pos)

        ps4_text = BUILD_PS4_SH.read_text(encoding="utf-8")
        self.assertIn(
            'readonly REPO_STAGING_DIR="${TARGET_ROOT}/var/db/.repos-tmp"',
            ps4_text,
        )
        ps4_subvol_pos = ps4_text.index("mount_target_subvolumes")
        ps4_stage_pos = ps4_text.index(
            'mount_target_repo_staging "${REPO_STAGING_DIR}"'
        )
        ps4_prep_pos = ps4_text.index("prepare_chroot_environment")
        ps4_unmount_repos_pos = ps4_text.index("unmount_repos")
        ps4_persist_pos = ps4_text.index(
            'persist_ebuild_repositories "${TARGET_ROOT}" "move"'
            ' "${REPO_STAGING_DIR}"'
        )
        ps4_unmount_stage_pos = ps4_text.index(
            'unmount_target_repo_staging "${REPO_STAGING_DIR}"'
        )
        ps4_make_conf_pos = ps4_text.index(
            'chroot_create_empty_file "${TARGET_ROOT}" \\\n'
            '    "${TARGET_ROOT}/etc/portage/make.conf"'
        )
        self.assertLess(ps4_subvol_pos, ps4_stage_pos)
        self.assertLess(ps4_stage_pos, ps4_prep_pos)
        self.assertLess(ps4_prep_pos, ps4_unmount_repos_pos)
        self.assertLess(ps4_unmount_repos_pos, ps4_persist_pos)
        self.assertLess(ps4_persist_pos, ps4_unmount_stage_pos)
        self.assertLess(ps4_unmount_stage_pos, ps4_make_conf_pos)


class TestPersistReposBehavior(unittest.TestCase):
    def test_rejects_invalid_repo_persist_jobs(self) -> None:
        for bad_val in ("0", "-1", "abc", "2.5"):
            with self.subTest(bad_val=bad_val):
                script = f"""
{bash_prelude()}REPO_PERSIST_JOBS="{bad_val}"
persist_ebuild_repositories "/nonexistent"
"""
                res = run_bash(script)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Invalid REPO_PERSIST_JOBS", res.stderr)

    def test_cross_filesystem_copy_uses_single_pass_tar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src-repos"
            target_root = root / "target"
            tar_log = root / "tar.log"
            chown_log = root / "chown.log"
            _create_fixture_repos(src)

            script = f"""
{bash_prelude()}
_repo_entries=(
    "gentoo https://example.invalid/gentoo.git"
    "automatic-journey https://example.invalid/aj.git"
    "guru https://example.invalid/guru.git no-verify"
    "steam-overlay https://example.invalid/steam.git no-verify"
    "gentoo-zh https://example.invalid/zh.git no-verify"
)
stat() {{
    if [[ "${{@: -1}}" == "{src}" ]]; then
        printf "100\\n"
    else
        printf "200\\n"
    fi
}}
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
}}
tar() {{
    printf "%s\\n" "$*" >> "{tar_log}"
    command tar "${{@}}"
}}
persist_ebuild_repositories "{target_root}" "copy" "{src}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            # Verify no recursive chown was called; only parent dir chown.
            chown_lines = chown_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                chown_lines,
                [f"250:250 {target_root}/var/db/repos"],
            )

            # Verify tar flags for both producer and consumer.
            tar_lines = tar_log.read_text(encoding="utf-8").splitlines()
            create_lines = [line for line in tar_lines if "--create" in line]
            extract_lines = [
                line for line in tar_lines if "--extract" in line
            ]
            self.assertEqual(len(create_lines), 5)
            self.assertEqual(len(extract_lines), 5)
            for line in create_lines:
                self.assertRegex(
                    line,
                    r"^--create --directory=.* --file=- --group=250 "
                    r"--numeric-owner --owner=250 \.$",
                )
            for line in extract_lines:
                self.assertRegex(
                    line,
                    r"^--directory=.* --extract --file=- --numeric-owner "
                    r"--preserve-permissions$",
                )

            # Verify all 5 repos, symlinks, .git, and permissions.
            for repo in FIVE_REPOS:
                dst_repo = target_root / "var" / "db" / "repos" / repo
                self.assertTrue((dst_repo / ".git" / "HEAD").is_file())
                self.assertTrue((dst_repo / "head-link").is_symlink())
                self.assertEqual(
                    os.readlink(dst_repo / "head-link"), ".git/HEAD"
                )
                hook = dst_repo / "app-misc" / f"pkg-{repo}" / "hook.sh"
                self.assertEqual(hook.stat().st_mode & 0o777, 0o755)

    def test_same_filesystem_copy_uses_reflink_and_parallel_chown(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src-repos"
            target_root = root / "target"
            cp_log = root / "cp.log"
            chown_log = root / "chown.log"
            _create_fixture_repos(src)

            script = f"""
{bash_prelude()}
_repo_entries=(
    "gentoo https://example.invalid/gentoo.git"
    "automatic-journey https://example.invalid/aj.git"
    "guru https://example.invalid/guru.git no-verify"
    "steam-overlay https://example.invalid/steam.git no-verify"
    "gentoo-zh https://example.invalid/zh.git no-verify"
)
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
}}
cp() {{
    printf "%s\\n" "$*" >> "{cp_log}"
    command cp "${{@}}"
}}
persist_ebuild_repositories "{target_root}" "copy" "{src}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            cp_lines = cp_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(cp_lines), 5)
            for line in cp_lines:
                self.assertTrue(
                    line.startswith("--archive --reflink=auto "), msg=line
                )

            chown_lines = chown_log.read_text(encoding="utf-8").splitlines()
            self.assertIn(f"250:250 {target_root}/var/db/repos", chown_lines)
            for repo in FIVE_REPOS:
                dst_repo = target_root / "var" / "db" / "repos" / repo
                expected = f"--recursive 250:250 {dst_repo}"
                self.assertIn(expected, chown_lines)
                self.assertTrue((dst_repo / ".git" / "HEAD").is_file())
                self.assertEqual(
                    os.readlink(dst_repo / "head-link"), ".git/HEAD"
                )

    def test_move_mode_is_atomic_and_replaces_empty_mountpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_root = root / "target"
            staging_dir = target_root / "var" / "db" / ".repos-tmp"
            chown_log = root / "chown.log"
            inodes = _create_fixture_repos(staging_dir)

            # Simulate empty mountpoint directories left by unmount_repos.
            for repo in FIVE_REPOS:
                (target_root / "var" / "db" / "repos" / repo).mkdir(
                    parents=True
                )

            script = f"""
{bash_prelude()}
_repo_entries=(
    "gentoo https://example.invalid/gentoo.git"
    "automatic-journey https://example.invalid/aj.git"
    "guru https://example.invalid/guru.git no-verify"
    "steam-overlay https://example.invalid/steam.git no-verify"
    "gentoo-zh https://example.invalid/zh.git no-verify"
)
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
}}
persist_ebuild_repositories "{target_root}" "move" "{staging_dir}"
remove_directory "{staging_dir}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertFalse(staging_dir.exists())

            chown_lines = chown_log.read_text(encoding="utf-8").splitlines()
            self.assertIn(f"250:250 {target_root}/var/db/repos", chown_lines)
            for repo in FIVE_REPOS:
                dst_repo = target_root / "var" / "db" / "repos" / repo
                self.assertEqual(dst_repo.stat().st_ino, inodes[repo])
                self.assertTrue((dst_repo / ".git" / "HEAD").is_file())
                self.assertEqual(
                    os.readlink(dst_repo / "head-link"), ".git/HEAD"
                )
                expected = f"--recursive 250:250 {dst_repo}"
                self.assertIn(expected, chown_lines)

    def test_bounded_parallelism_enforces_max_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            target_root = root / "target"
            events_log = root / "events.log"

            script = f"""
{bash_prelude()}
_repo_entries=(
    "r1 u1"
    "r2 u2"
    "r3 u3"
    "r4 u4"
    "r5 u5"
)
chown() {{ :; }}
_persist_ebuild_repository() {{
    local repo_name="${{1}}"
    printf "start %s\\n" "${{repo_name}}" >> "{events_log}"
    sleep 0.15
    printf "end %s\\n" "${{repo_name}}" >> "{events_log}"
}}
REPO_PERSIST_JOBS=2 persist_ebuild_repositories "{target_root}" "copy" "{src}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            active = 0
            peak = 0
            for line in events_log.read_text(encoding="utf-8").splitlines():
                if line.startswith("start "):
                    active += 1
                    peak = max(peak, active)
                elif line.startswith("end "):
                    active -= 1
            self.assertEqual(active, 0)
            self.assertEqual(peak, 2)

    def test_worker_failure_waits_for_all_workers_and_returns_nonzero(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            target_root = root / "target"
            done_log = root / "done.log"

            script = f"""
{bash_prelude()}
_repo_entries=(
    "fast-fail u1"
    "slow-ok u2"
    "third-ok u3"
)
chown() {{ :; }}
_persist_ebuild_repository() {{
    local repo_name="${{1}}"
    if [[ "${{repo_name}}" == "fast-fail" ]]; then
        return 1
    fi
    sleep 0.15
    printf "%s\\n" "${{repo_name}}" >> "{done_log}"
}}
REPO_PERSIST_JOBS=3 persist_ebuild_repositories "{target_root}" "copy" "{src}"
"""
            res = run_bash(script)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Failed to persist repository fast-fail", res.stderr)
            completed = set(done_log.read_text(encoding="utf-8").splitlines())
            self.assertEqual(completed, {"slow-ok", "third-ok"})

    def test_target_repo_staging_mount_and_unmount_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging_dir = root / "target" / "var" / "db" / ".repos-tmp"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            created_log = root / "created.log"
            mount_log = root / "mount.log"
            umount_log = root / "umount.log"
            expected_local_repos = REPO_ROOT / "build" / "repos"

            script = f"""
{bash_prelude()}_PROC_MOUNTS_FILE="{proc_mounts}"
create_directory() {{
    printf "%s\\n" "${{1}}" >> "{created_log}"
    if [[ "${{1}}" != "${{LOCAL_REPOS_DIR}}" ]]; then
        mkdir --parents "${{1}}"
    fi
}}
mount() {{
    printf "%s\\n" "$*" >> "{mount_log}"
    printf "src %s none rw 0 0\\n" "${{@: -1}}" >> "{proc_mounts}"
}}
umount() {{
    printf "%s\\n" "$*" >> "{umount_log}"
}}
mount_target_repo_staging "{staging_dir}"
test -d "{staging_dir}"
unmount_target_repo_staging "{staging_dir}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(
                created_log.read_text(encoding="utf-8").splitlines(),
                [str(staging_dir), str(expected_local_repos)],
            )
            self.assertEqual(
                mount_log.read_text(encoding="utf-8").splitlines(),
                [f"--bind {staging_dir} {expected_local_repos}"],
            )
            self.assertEqual(
                umount_log.read_text(encoding="utf-8").splitlines(),
                [f"--recursive {expected_local_repos}"],
            )
            self.assertFalse(staging_dir.exists())

    def test_unmount_target_repo_staging_fails_when_nonempty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging_dir = root / "target" / "var" / "db" / ".repos-tmp"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")

            script = f"""
{bash_prelude()}_PROC_MOUNTS_FILE="{proc_mounts}"
create_directory() {{
    if [[ "${{1}}" != "${{LOCAL_REPOS_DIR}}" ]]; then
        mkdir --parents "${{1}}"
    fi
}}
mount() {{
    printf "src %s none rw 0 0\\n" "${{@: -1}}" >> "{proc_mounts}"
}}
umount() {{ :; }}
mount_target_repo_staging "{staging_dir}"
printf "leftover\\n" > "{staging_dir}/stray"
unmount_target_repo_staging "{staging_dir}"
"""
            res = run_bash(script)
            self.assertNotEqual(res.returncode, 0)
            self.assertTrue((staging_dir / "stray").is_file())

    def test_staging_mount_unmounts_before_target_subvolumes_on_exit(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_root = root / "target"
            staging_dir = target_root / "var" / "db" / ".repos-tmp"
            proc_mounts = root / "proc_mounts"
            proc_mounts.write_text("", encoding="utf-8")
            umount_log = root / "umount.log"
            expected_local_repos = REPO_ROOT / "build" / "repos"

            script = f"""
{bash_prelude()}_PROC_MOUNTS_FILE="{proc_mounts}"
create_directory() {{
    if [[ "${{1}}" != "${{LOCAL_REPOS_DIR}}" ]]; then
        mkdir --parents "${{1}}"
    fi
}}
mount() {{
    printf "src %s none rw 0 0\\n" "${{@: -1}}" >> "{proc_mounts}"
}}
umount() {{
    printf "%s\\n" "${{@: -1}}" >> "{umount_log}"
}}
_active_target_mounts=()
managed_mount "_active_target_mounts" --types "btrfs" /dev/loop0p2 \\
    "{target_root}"
mount_target_repo_staging "{staging_dir}"
exit 1
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 1)
            self.assertEqual(
                umount_log.read_text(encoding="utf-8").splitlines(),
                [str(expected_local_repos), str(target_root)],
            )

    def test_move_mode_skips_recursive_chown_when_portage_owned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_root = root / "target"
            staging_dir = target_root / "var" / "db" / ".repos-tmp"
            chown_log = root / "chown.log"
            inodes = _create_fixture_repos(staging_dir)

            script = f"""
{bash_prelude()}
_repo_entries=(
    "gentoo https://example.invalid/gentoo.git"
    "automatic-journey https://example.invalid/aj.git"
    "guru https://example.invalid/guru.git no-verify"
    "steam-overlay https://example.invalid/steam.git no-verify"
    "gentoo-zh https://example.invalid/zh.git no-verify"
)
stat() {{
    if [[ "${{1:-}}" == "--format=%u:%g" ]]; then
        printf "250:250\\n"
    else
        command stat "${{@}}"
    fi
}}
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
}}
persist_ebuild_repositories "{target_root}" "move" "{staging_dir}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            chown_lines = chown_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                chown_lines,
                [f"250:250 {target_root}/var/db/repos"],
            )
            for repo in FIVE_REPOS:
                dst_repo = target_root / "var" / "db" / "repos" / repo
                self.assertEqual(dst_repo.stat().st_ino, inodes[repo])
                self.assertTrue((dst_repo / ".git" / "HEAD").is_file())

    def test_move_mode_runs_recursive_chown_when_head_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_root = root / "target"
            staging_dir = target_root / "var" / "db" / ".repos-tmp"
            chown_log = root / "chown.log"
            _create_fixture_repos(staging_dir)

            script = f"""
{bash_prelude()}
_repo_entries=(
    "gentoo https://example.invalid/gentoo.git"
    "automatic-journey https://example.invalid/aj.git"
    "guru https://example.invalid/guru.git no-verify"
    "steam-overlay https://example.invalid/steam.git no-verify"
    "gentoo-zh https://example.invalid/zh.git no-verify"
)
stat() {{
    if [[ "${{1:-}}" == "--format=%u:%g" ]]; then
        if [[ "${{2:-}}" == */.git/HEAD ]]; then
            printf "0:0\\n"
        else
            printf "250:250\\n"
        fi
    else
        command stat "${{@}}"
    fi
}}
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
}}
persist_ebuild_repositories "{target_root}" "move" "{staging_dir}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            chown_lines = chown_log.read_text(encoding="utf-8").splitlines()
            for repo in FIVE_REPOS:
                dst_repo = target_root / "var" / "db" / "repos" / repo
                self.assertIn(f"--recursive 250:250 {dst_repo}", chown_lines)

    def test_copy_reflink_skips_recursive_chown_when_portage_owned(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src-repos"
            target_root = root / "target"
            cp_log = root / "cp.log"
            chown_log = root / "chown.log"
            _create_fixture_repos(src)

            script = f"""
{bash_prelude()}
_repo_entries=(
    "gentoo https://example.invalid/gentoo.git"
    "automatic-journey https://example.invalid/aj.git"
    "guru https://example.invalid/guru.git no-verify"
    "steam-overlay https://example.invalid/steam.git no-verify"
    "gentoo-zh https://example.invalid/zh.git no-verify"
)
stat() {{
    if [[ "${{1:-}}" == "--format=%u:%g" ]]; then
        printf "250:250\\n"
    else
        command stat "${{@}}"
    fi
}}
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
}}
cp() {{
    printf "%s\\n" "$*" >> "{cp_log}"
    command cp "${{@}}"
}}
persist_ebuild_repositories "{target_root}" "copy" "{src}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            cp_lines = cp_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(cp_lines), 5)
            chown_lines = chown_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                chown_lines,
                [f"250:250 {target_root}/var/db/repos"],
            )

    def test_sync_uses_setpriv_as_root_on_traversable_staging_dir(
        self,
    ) -> None:
        if not _can_run_as_root():
            self.skipTest("Requires root or passwordless sudo")

        with tempfile.TemporaryDirectory(dir=_traversable_tempdir()) as tmp:
            root = Path(tmp)
            root.chmod(0o755)
            origin = root / "origin"
            staging = root / "staging"
            staging.mkdir(mode=0o755)
            _init_local_git_repo(origin)
            subprocess.run(["chmod", "--recursive", "a+rX", str(origin)],
                           check=True)

            setpriv_log = root / "setpriv.log"
            chown_log = root / "chown.log"
            dst_repo = staging / "demo"

            script = f"""
{bash_prelude()}chown 250:250 "{staging}"
setpriv() {{
    printf "%s | GIT_CONFIG_GLOBAL=%s\\n" "$*" \\
        "${{GIT_CONFIG_GLOBAL:-}}" >> "{setpriv_log}"
    command setpriv "${{@}}"
}}
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
    command chown "${{@}}"
}}
_sync_ebuild_repository "demo" "file://{origin}" "{dst_repo}"
_sync_ebuild_repository "demo" "file://{origin}" "{dst_repo}"
stat --format="%u:%g" "{dst_repo}"
stat --format="%u:%g" "{dst_repo}/.git/HEAD"
"""
            try:
                res = _run_root_bash(script)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                out_lines = [
                    line for line in res.stdout.splitlines()
                    if line == "250:250"
                ]
                self.assertEqual(len(out_lines), 2, msg=res.stdout)
                self.assertFalse(chown_log.exists())
                setpriv_text = setpriv_log.read_text(encoding="utf-8")
                self.assertIn(
                    "--clear-groups --regid=250 --reuid=250 git "
                    "-c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 "
                    "-c checkout.workers=0 clone --depth 1 --no-tags --quiet",
                    setpriv_text,
                )
                self.assertIn("GIT_CONFIG_GLOBAL=/dev/null", setpriv_text)
                self.assertIn("fetch --depth 1 --no-tags origin", setpriv_text)
                self.assertIn(
                    "-c checkout.workers=0 reset --hard FETCH_HEAD",
                    setpriv_text,
                )
            finally:
                _run_root_bash(f'rm --force --recursive "{staging}"')

    def test_sync_falls_back_to_worker_chown_on_0700_and_root_cache(
        self,
    ) -> None:
        if not _can_run_as_root():
            self.skipTest("Requires root or passwordless sudo")

        with tempfile.TemporaryDirectory(dir=_traversable_tempdir()) as tmp:
            root = Path(tmp)
            root.chmod(0o755)
            origin = root / "origin"
            _init_local_git_repo(origin)
            subprocess.run(["chmod", "--recursive", "a+rX", str(origin)],
                           check=True)

            restricted = root / "restricted"
            restricted.mkdir(mode=0o700)
            restricted_repo = restricted / "demo"

            traversable = root / "traversable"
            traversable.mkdir(mode=0o755)
            root_cache_repo = traversable / "cached"
            chown_log = root / "chown.log"
            git_log = root / "git.log"

            script = f"""
{bash_prelude()}chown 0:0 "{restricted}"
chown 250:250 "{traversable}"
git clone --depth 1 --quiet "file://{origin}" "{root_cache_repo}"
chown --recursive 0:0 "{root_cache_repo}"
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
    command chown "${{@}}"
}}
git() {{
    printf "%s\\n" "$*" >> "{git_log}"
    command git "${{@}}"
}}
_sync_ebuild_repository "demo" "file://{origin}" "{restricted_repo}"
_sync_ebuild_repository "cached" "file://{origin}" "{root_cache_repo}"
stat --format="%u:%g" "{restricted_repo}"
stat --format="%u:%g" "{restricted_repo}/.git/HEAD"
stat --format="%u:%g" "{root_cache_repo}"
stat --format="%u:%g" "{root_cache_repo}/.git/HEAD"
"""
            try:
                res = _run_root_bash(script)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                owners = [
                    line for line in res.stdout.splitlines()
                    if line == "250:250"
                ]
                self.assertEqual(len(owners), 4, msg=res.stdout)
                chown_lines = chown_log.read_text(
                    encoding="utf-8"
                ).splitlines()
                self.assertIn(
                    f"--recursive 250:250 {restricted_repo}", chown_lines
                )
                self.assertIn(
                    f"--recursive 250:250 {root_cache_repo}", chown_lines
                )
                git_text = git_log.read_text(encoding="utf-8")
                self.assertIn(
                    "-c checkout.workers=0 clone --depth 1 --no-tags --quiet",
                    git_text,
                )
                self.assertIn(
                    f"-c safe.directory={root_cache_repo} "
                    "fetch --depth 1 --no-tags origin",
                    git_text,
                )
                self.assertIn(
                    f"-c safe.directory={root_cache_repo} "
                    "-c checkout.workers=0 reset --hard FETCH_HEAD",
                    git_text,
                )
            finally:
                _run_root_bash(
                    f'rm --force --recursive "{restricted}" "{traversable}"'
                )

    def test_download_repos_sets_portage_ownership_on_local_repos_dir(
        self,
    ) -> None:
        if not _can_run_as_root():
            self.skipTest("Requires root or passwordless sudo")

        with tempfile.TemporaryDirectory() as tmp:
            chown_log = Path(tmp) / "chown.log"
            expected_local_repos = REPO_ROOT / "build" / "repos"
            script = f"""
{bash_prelude()}
_repo_entries=("demo https://example.invalid/demo.git no-verify")
_ebuild_repositories_loaded=1
create_directory() {{ :; }}
_sync_ebuild_repository() {{ :; }}
chown() {{
    printf "%s\\n" "$*" >> "{chown_log}"
}}
download_ebuild_repositories
"""
            res = _run_root_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(
                chown_log.read_text(encoding="utf-8").splitlines(),
                [f"250:250 {expected_local_repos}"],
            )

    def test_sync_uses_parallel_checkout_and_skips_tags_on_clone_and_update(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin"
            dst_repo = root / "dst" / "demo"
            dst_repo.parent.mkdir()
            git_log = root / "git.log"

            _init_local_git_repo(origin)
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.test",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.test",
            }
            subprocess.run(
                ["git", "-C", str(origin), "tag", "v1.0"],
                check=True,
                env=git_env,
            )

            sync_script = f"""
{bash_prelude()}git() {{
    printf "%s\\n" "$*" >> "{git_log}"
    command git "${{@}}"
}}
_sync_ebuild_repository "demo" "file://{origin}" "{dst_repo}"
"""
            res = run_bash(sync_script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            clone_tags = subprocess.run(
                ["git", "-C", str(dst_repo), "tag", "--list"],
                capture_output=True,
                check=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(clone_tags, "")
            git_config = (dst_repo / ".git" / "config").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("checkout", git_config)

            (origin / "README").write_text("updated\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(origin), "add", "README"],
                check=True,
                env=git_env,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(origin),
                    "commit",
                    "--message",
                    "second",
                    "--quiet",
                ],
                check=True,
                env=git_env,
            )
            subprocess.run(
                ["git", "-C", str(origin), "tag", "v2.0"],
                check=True,
                env=git_env,
            )

            res = run_bash(sync_script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            update_tags = subprocess.run(
                ["git", "-C", str(dst_repo), "tag", "--list"],
                capture_output=True,
                check=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(update_tags, "")
            self.assertEqual(
                (dst_repo / "README").read_text(encoding="utf-8"),
                "updated\n",
            )

            git_text = git_log.read_text(encoding="utf-8")
            self.assertIn(
                "-c checkout.workers=0 clone --depth 1 --no-tags --quiet",
                git_text,
            )
            self.assertIn("fetch --depth 1 --no-tags origin", git_text)
            self.assertIn(
                "-c checkout.workers=0 reset --hard FETCH_HEAD", git_text
            )

    def test_sync_retries_transient_clone_partial_dir_and_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin"
            dst_repo = root / "dst" / "demo"
            dst_repo.parent.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            git_log = root / "git.log"

            _init_local_git_repo(origin)

            script = f"""
{bash_prelude()}export GIT_RETRY_MAX_ATTEMPTS=3
export GIT_RETRY_DELAY=0
export GIT_HTTP_LOW_SPEED_LIMIT=2048
export GIT_HTTP_LOW_SPEED_TIME=45
git() {{
    printf "%s\\n" "$*" >> "{git_log}"
    local subcmd=""
    local -a args=("${{@}}")
    local i=0
    while (( i < ${{#args[@]}} )); do
        case "${{args[i]}}" in
            -c|-C)
                i=$(( i + 2 ))
                ;;
            *)
                subcmd="${{args[i]}}"
                break
                ;;
        esac
    done
    if [[ "${{subcmd}}" == "clone" && ! -f "{state_dir}/clone_failed" ]]; then
        : > "{state_dir}/clone_failed"
        mkdir --parents "{dst_repo}/.git"
        printf 'partial\\n' > "{dst_repo}/partial.txt"
        return 128
    fi
    if [[ "${{subcmd}}" == "fetch" && ! -f "{state_dir}/fetch_failed" ]]; then
        : > "{state_dir}/fetch_failed"
        return 128
    fi
    command git "${{@}}"
}}
_sync_ebuild_repository "demo" "file://{origin}" "{dst_repo}"
_sync_ebuild_repository "demo" "file://{origin}" "{dst_repo}"
"""
            res = run_bash(script)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertFalse((dst_repo / "partial.txt").exists())
            self.assertTrue((dst_repo / "README").is_file())
            self.assertIn("attempt 1/3", res.stderr)

            git_lines = git_log.read_text(encoding="utf-8").splitlines()
            clone_lines = [line for line in git_lines if " clone " in line]
            fetch_lines = [line for line in git_lines if " fetch " in line]
            self.assertEqual(len(clone_lines), 2, msg=git_lines)
            self.assertEqual(len(fetch_lines), 2, msg=git_lines)
            for line in clone_lines + fetch_lines:
                self.assertIn("-c http.lowSpeedLimit=2048", line)
                self.assertIn("-c http.lowSpeedTime=45", line)


if __name__ == "__main__":
    unittest.main()
