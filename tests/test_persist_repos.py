#!/usr/bin/env python3
"""Unit and behavioral tests for parallel repository persistence."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_SH = REPO_ROOT / "lib" / "common.sh"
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


def _run_bash(script: str, env: dict[str, str] | None = None) -> (
    subprocess.CompletedProcess[str]
):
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
        self.assertIn(
            'finalize_target_portage "${INSTALL_MOUNT_DIR}" "${PROFILE}"'
            ' "move" \\\n    "${REPO_STAGING_DIR}"',
            text,
        )
        self.assertIn('remove_directory "${REPO_STAGING_DIR}"', text)
        finalize_pos = text.index("finalize_target_portage")
        unmount_pos = text.index(
            'managed_unmount_all "_active_repo_cache_mounts"'
        )
        remove_pos = text.index('remove_directory "${REPO_STAGING_DIR}"')
        self.assertLess(finalize_pos, unmount_pos)
        self.assertLess(unmount_pos, remove_pos)

    def test_callers_preserve_call_order(self) -> None:
        common_text = COMMON_SH.read_text(encoding="utf-8")
        func_match = re.search(
            r"finalize_target_portage\(\) \{(.*?)\n\}",
            common_text,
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
            'create_empty_file "${target_root}/etc/portage/make.conf"'
        )
        self.assertLess(
            body.index("persist_ebuild_repositories"),
            body.index(make_conf_call),
        )

        for script_path in (BUILD_GCE_SH, BUILD_OCI_SH):
            text = script_path.read_text(encoding="utf-8")
            self.assertIn(
                'finalize_target_portage "${TARGET_ROOT}" "${PROFILE}"', text
            )

        ps4_text = BUILD_PS4_SH.read_text(encoding="utf-8")
        self.assertLess(
            ps4_text.index("unmount_repos"),
            ps4_text.index('persist_ebuild_repositories "${TARGET_ROOT}"'),
        )
        self.assertLess(
            ps4_text.index('persist_ebuild_repositories "${TARGET_ROOT}"'),
            ps4_text.index(
                'create_empty_file "${TARGET_ROOT}/etc/portage/make.conf"'
            ),
        )


class TestPersistReposBehavior(unittest.TestCase):
    def test_rejects_invalid_repo_persist_jobs(self) -> None:
        for bad_val in ("0", "-1", "abc", "2.5"):
            with self.subTest(bad_val=bad_val):
                script = f"""
required_commands=()
source "{COMMON_SH}"
REPO_PERSIST_JOBS="{bad_val}"
persist_ebuild_repositories "/nonexistent"
"""
                res = _run_bash(script)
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
required_commands=()
source "{COMMON_SH}"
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
            res = _run_bash(script)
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
required_commands=()
source "{COMMON_SH}"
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
            res = _run_bash(script)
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
required_commands=()
source "{COMMON_SH}"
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
            res = _run_bash(script)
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
required_commands=()
source "{COMMON_SH}"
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
            res = _run_bash(script)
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
required_commands=()
source "{COMMON_SH}"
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
            res = _run_bash(script)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Failed to persist repository fast-fail", res.stderr)
            completed = set(done_log.read_text(encoding="utf-8").splitlines())
            self.assertEqual(completed, {"slow-ok", "third-ok"})


if __name__ == "__main__":
    unittest.main()
