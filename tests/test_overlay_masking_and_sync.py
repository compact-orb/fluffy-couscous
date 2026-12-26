#!/usr/bin/env python3
"""Tests for default-deny overlay masking and PR-gated overlay sync."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        COMMON_SH,
        REPO_ROOT,
        generate_gpg_keypair,
        kill_gpg,
    )
except ModuleNotFoundError:
    from helpers import (
        COMMON_SH,
        REPO_ROOT,
        generate_gpg_keypair,
        kill_gpg,
    )

CONFIG_ENV = REPO_ROOT / "config" / "env"
BUILD_PS4_SH = REPO_ROOT / "bin" / "build-ps4.sh"
STAGE1_MASK = REPO_ROOT / "portage" / "stage1" / "package.mask" / "overlays"
STAGE3_MASK = REPO_ROOT / "portage" / "stage3" / "package.mask" / "overlays"
STAGE3_UNMASK = (
    REPO_ROOT / "portage" / "stage3" / "package.unmask" / "overlays"
)
INSTALL_MASK = REPO_ROOT / "portage" / "install" / "package.mask" / "overlays"
INSTALL_UNMASK = (
    REPO_ROOT / "portage" / "install" / "package.unmask" / "overlays"
)
SYNC_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "sync.yml"
SYNC_SCRIPT = REPO_ROOT / "bin" / "sync-overlay.sh"

COMMUNITY_OVERLAYS = ("guru", "steam-overlay", "gentoo-zh")
EXPECTED_UNMASKED = {
    "dev-python/icoextract::guru",
    "dev-libs/nanopb::guru",
    "dev-vcs/fvs2::guru",
    "games-util/bottles::guru",
    "games-util/chiaki-ng::guru",
    "games-util/umu-launcher::guru",
    "media-gfx/vkbasalt-cli::guru",
    "net-vpn/amneziawg-tools::guru",
    "games-util/steam-launcher::steam-overlay",
    "app-editors/antigravity::gentoo-zh",
    "app-editors/antigravity-ide::gentoo-zh",
    "dev-util/antigravity-cli::gentoo-zh",
}


def _non_comment_lines(path: Path) -> list[str]:
    """Return stripped non-empty, non-comment lines from a Portage file."""
    lines: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            lines.append(line)
    return lines


def _configured_repos() -> list[tuple[str, str]]:
    """Return (repo_name, verify_mode) pairs from REPOS in config/env."""
    text = CONFIG_ENV.read_text(encoding="utf-8")
    match = re.search(r'^REPOS="([^"]*)"', text, flags=re.MULTILINE)
    if match is None:
        raise AssertionError("REPOS definition not found in config/env")
    repos: list[tuple[str, str]] = []
    for raw in match.group(1).splitlines():
        parts = raw.split()
        if len(parts) >= 3:
            repos.append((parts[0], parts[2]))
    return repos


def _git(cwd: Path, *args: str) -> str:
    """Run git in cwd and return stripped stdout."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _extract_sync_run_block() -> str:
    """Extract the run script block from .github/workflows/sync.yml."""
    lines = SYNC_WORKFLOW.read_text(encoding="utf-8").splitlines()
    in_run = False
    block: list[str] = []
    for line in lines:
        if not in_run:
            if line.strip() == "run: |":
                in_run = True
            continue
        if line == "":
            block.append("")
        elif line.startswith("          "):
            block.append(line[10:])
        else:
            break
    return "\n".join(block) + "\n"


def _commit_file(
    work_dir: Path, rel_path: str, content: str, msg: str
) -> str:
    """Write a file in work_dir, commit it, and return the commit SHA."""
    target = work_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(work_dir, "add", rel_path)
    _git(work_dir, "commit", "--message", msg, "--quiet")
    return _git(work_dir, "rev-parse", "HEAD")


class OverlayMaskingConfigTests(unittest.TestCase):
    """Verify Portage default-deny masks and explicit allowlist."""

    def test_stage3_and_stage1_mask_all_community_overlays(self) -> None:
        repos = _configured_repos()
        self.assertFalse(
            any(mode == "no-verify" for _, mode in repos),
            "No repository in config/env may use no-verify",
        )
        overlay_verified = {
            name for name, mode in repos if mode == "overlay.asc"
        }
        self.assertEqual(overlay_verified, set(COMMUNITY_OVERLAYS))
        expected = {f"*/*::{overlay}" for overlay in COMMUNITY_OVERLAYS}
        self.assertEqual(set(_non_comment_lines(STAGE3_MASK)), expected)
        self.assertEqual(set(_non_comment_lines(STAGE1_MASK)), expected)
        self.assertEqual(set(_non_comment_lines(INSTALL_MASK)), expected)
        self.assertTrue(INSTALL_MASK.is_symlink())
        self.assertEqual(INSTALL_MASK.resolve(), STAGE3_MASK.resolve())

    def test_overlay_key_bundle_has_expected_keys_without_github(self) -> None:
        overlay_key = REPO_ROOT / "keys" / "overlay.asc"
        self.assertTrue(overlay_key.is_file())
        with tempfile.TemporaryDirectory() as td:
            gnupg_dir = Path(td) / "gnupg"
            gnupg_dir.mkdir(mode=0o700)
            try:
                out = subprocess.run(
                    [
                        "gpg",
                        "--batch",
                        "--homedir",
                        str(gnupg_dir),
                        "--show-keys",
                        "--with-colons",
                        str(overlay_key),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
            finally:
                subprocess.run(
                    ["gpgconf", "--homedir", str(gnupg_dir), "--kill", "all"],
                    check=False,
                    capture_output=True,
                )
        # Primary key + both signing subkeys (SIGNING_KEY & repo.asc).
        self.assertIn("3AF47EC70CD27137E91501F62C5FE00C0D72D365", out)
        self.assertIn("DBA6B12EF2CE6CA9DBD2F8BE1D2A13B25A671C2C", out)
        self.assertIn("D1B68046F702EBDDFFE2BBE73C6B69B5598441B9", out)
        # Maintainer key.
        self.assertIn("4AE7DCC17F4ABB003EA160098950A0E3CC0E6D61", out)
        # GitHub web-flow key is loaded separately via keys/github.asc.
        self.assertNotIn("968479A1AFF927E37D1A566BB5690EEEBB952194", out)

    def test_stage3_unmask_contains_exact_allowlist(self) -> None:
        atoms = _non_comment_lines(STAGE3_UNMASK)
        self.assertEqual(set(atoms), EXPECTED_UNMASKED)
        self.assertEqual(_non_comment_lines(INSTALL_UNMASK), atoms)
        self.assertTrue(INSTALL_UNMASK.is_symlink())
        self.assertEqual(INSTALL_UNMASK.resolve(), STAGE3_UNMASK.resolve())
        atom_re = re.compile(
            r"^[a-z0-9]+-[a-z0-9]+/[A-Za-z0-9_+.-]+::"
            r"(guru|steam-overlay|gentoo-zh)$"
        )
        for atom in atoms:
            self.assertRegex(atom, atom_re)

    def test_build_ps4_restores_overlay_masks_on_finalize(self) -> None:
        text = BUILD_PS4_SH.read_text(encoding="utf-8")
        profile_pos = text.index(
            'configure_portage_profile "${TARGET_ROOT}" "${PROFILE}"'
        )
        masks_pos = text.index(
            'configure_portage_overlay_masks "${TARGET_ROOT}"'
        )
        persist_pos = text.index(
            'persist_ebuild_repositories "${TARGET_ROOT}" "move"'
            ' "${REPO_STAGING_DIR}"'
        )
        self.assertLess(profile_pos, masks_pos)
        self.assertLess(masks_pos, persist_pos)

    def test_install_configure_and_finalize_preserve_overlay_masks(
        self,
    ) -> None:
        expected_masks = {f"*/*::{overlay}" for overlay in COMMUNITY_OVERLAYS}
        expected_unmasks = _non_comment_lines(STAGE3_UNMASK)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target_root = root / "target"
            mock_repos = root / "repos"
            mock_bin = root / "bin"
            target_root.mkdir()
            mock_bin.mkdir()
            for repo_name, _ in _configured_repos():
                repo_dir = mock_repos / repo_name
                repo_dir.mkdir(parents=True)
                (repo_dir / ".marker").write_text("ok\n", encoding="utf-8")

            chown_mock = mock_bin / "chown"
            chown_mock.write_text("#!/usr/bin/env bash\nexit 0\n", "utf-8")
            chown_mock.chmod(chown_mock.stat().st_mode | stat.S_IXUSR)

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            env["APP_DIR"] = str(REPO_ROOT)
            env["TARGET_ROOT"] = str(target_root)
            env["MOCK_REPOS"] = str(mock_repos)

            script = (
                'set -euo pipefail\n'
                'source "${APP_DIR}/lib/common.sh"\n'
                'download_ebuild_repositories() { load_ebuild_repositories; }\n'
                'chroot_run() { return 0; }\n'
                'unmount_repos() { return 0; }\n'
                'configure_portage "${TARGET_ROOT}" '
                '"automatic-journey:amd64/x86-64-v3/gnome" "install"\n'
                'test ! -L "${TARGET_ROOT}/etc/portage/package.mask/overlays"\n'
                'test ! -L '
                '"${TARGET_ROOT}/etc/portage/package.unmask/overlays"\n'
                'finalize_target_portage "${TARGET_ROOT}" '
                '"automatic-journey:amd64/x86-64-v3/gnome" "copy" '
                '"${MOCK_REPOS}"\n'
            )
            proc = subprocess.run(
                ["bash", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            final_mask = (
                target_root / "etc" / "portage" / "package.mask" / "overlays"
            )
            final_unmask = (
                target_root / "etc" / "portage" / "package.unmask" / "overlays"
            )
            self.assertTrue(
                final_mask.is_file() and not final_mask.is_symlink()
            )
            self.assertTrue(
                final_unmask.is_file() and not final_unmask.is_symlink()
            )
            self.assertEqual(
                set(_non_comment_lines(final_mask)), expected_masks
            )
            self.assertEqual(
                _non_comment_lines(final_unmask), expected_unmasks
            )
            for overlay in COMMUNITY_OVERLAYS:
                self.assertTrue(
                    (target_root / "var" / "db" / "repos" / overlay).is_dir()
                )

    def test_sync_workflow_uses_pr_gated_script_for_overlays(self) -> None:
        text = SYNC_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("uses: actions/checkout@v7", text)
        self.assertIn(
            'gh repo sync "${{ github.repository_owner }}/gentoo-mirror"',
            text,
        )
        for overlay in COMMUNITY_OVERLAYS:
            self.assertIn(f'--overlay "{overlay}"', text)
            self.assertNotIn(
                f'gh repo sync "${{{{ github.repository_owner }}}}/{overlay}"',
                text,
            )

    def test_sync_workflow_signs_overlay_commits_with_step_scoped_key(
        self,
    ) -> None:
        text = SYNC_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("SIGNING_KEY: ${{ secrets.SIGNING_KEY }}", text)
        self.assertIn("timeout-minutes:", text)
        self.assertEqual(text.count("--sign"), len(COMMUNITY_OVERLAYS))

    def test_script_syntax_and_line_lengths(self) -> None:
        for script_path in (SYNC_SCRIPT, COMMON_SH, BUILD_PS4_SH):
            subprocess.run(
                ["bash", "-n", str(script_path)],
                check=True,
                capture_output=True,
                text=True,
            )
        checked_files = (
            STAGE1_MASK,
            STAGE3_MASK,
            STAGE3_UNMASK,
            INSTALL_MASK,
            INSTALL_UNMASK,
            SYNC_WORKFLOW,
            SYNC_SCRIPT,
            Path(__file__).resolve(),
        )
        for path in checked_files:
            for idx, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                self.assertLessEqual(
                    len(line),
                    80,
                    f"{path}:{idx} exceeds 80 characters ({len(line)})",
                )


class SyncOverlayEndToEndTests(unittest.TestCase):
    """End-to-end tests for bin/sync-overlay.sh with local git bare repos."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._gpg_tmp = tempfile.TemporaryDirectory(prefix="sync-overlay-gpg-")
        gpg_root = Path(cls._gpg_tmp.name)
        try:
            cls._signer_a = generate_gpg_keypair(
                gpg_root / "signer-a",
                "Overlay Signer <signer@example.test>",
                with_signing_subkey=True,
                export_secret=True,
                kill_agent=True,
            )
            cls._signer_b = generate_gpg_keypair(
                gpg_root / "signer-b",
                "Signer B <b@example.test>",
                with_signing_subkey=True,
                export_secret=True,
                kill_agent=True,
            )
            cls._other_signer = generate_gpg_keypair(
                gpg_root / "other-signer",
                "Other Signer <other@example.test>",
                with_signing_subkey=False,
                export_secret=True,
                kill_agent=True,
            )
        except Exception:
            cls._gpg_tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls._gpg_tmp.cleanup()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.upstream_bare = self.root / "upstream.git"
        self.fork_bare = self.root / "fork.git"
        self.work = self.root / "work"
        self.bin_dir = self.root / "bin"
        self.gh_log = self.root / "gh_calls.jsonl"
        self.gh_state = self.root / "gh_state.json"
        self.git_log = self.root / "git_calls.jsonl"

        self.bin_dir.mkdir()
        self.work.mkdir()
        _git(self.root, "init", "--bare", "--quiet", str(self.upstream_bare))
        _git(self.root, "init", "--bare", "--quiet", str(self.fork_bare))

        _git(self.work, "init", "--initial-branch=master", "--quiet")
        _git(self.work, "config", "user.email", "test@example.com")
        _git(self.work, "config", "user.name", "Test User")
        _git(self.work, "remote", "add", "upstream", str(self.upstream_bare))
        _git(self.work, "remote", "add", "fork", str(self.fork_bare))

        self.base_sha = _commit_file(
            self.work, "metadata/layout.conf", "masters = gentoo\n", "init"
        )
        _git(self.work, "push", "--quiet", "upstream", "master")
        _git(self.work, "push", "--quiet", "fork", "master")

        self.gh_state.write_text(json.dumps({"open_pr": ""}), encoding="utf-8")
        self._install_mock_gh()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _install_mock_gh(self) -> None:
        gh_path = self.bin_dir / "gh"
        gh_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "log_path = os.environ['MOCK_GH_LOG']\n"
            "state_path = os.environ['MOCK_GH_STATE']\n"
            "args = sys.argv[1:]\n"
            "with open(log_path, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(args) + '\\n')\n"
            "state = json.loads(open(state_path, encoding='utf-8').read())\n"
            "subcmd = ' '.join(args[:2])\n"
            "failures = state.get('failures', {})\n"
            "rem = failures.get(subcmd, 0)\n"
            "if rem > 0:\n"
            "    failures[subcmd] = rem - 1\n"
            "    state['failures'] = failures\n"
            "    if subcmd == 'pr create' and state.get('post_create_fail'):\n"
            "        state['open_pr'] = '42'\n"
            "    with open(state_path, 'w', encoding='utf-8') as f:\n"
            "        f.write(json.dumps(state))\n"
            "    sys.stderr.write(f'gh {subcmd}: transient API error\\n')\n"
            "    sys.exit(1)\n"
            "if args[:2] == ['pr', 'list']:\n"
            "    if state.get('open_pr'):\n"
            "        print(state['open_pr'])\n"
            "elif args[:2] == ['pr', 'create']:\n"
            "    state['open_pr'] = '42'\n"
            "    with open(state_path, 'w', encoding='utf-8') as f:\n"
            "        f.write(json.dumps(state))\n"
            "    print('https://github.com/compact-orb/guru/pull/42')\n"
            "elif args[:2] == ['pr', 'edit']:\n"
            "    print('https://github.com/compact-orb/guru/pull/42')\n",
            encoding="utf-8",
        )
        gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR)

    def _install_git_wrapper(
        self,
        object_counts_path: Path | None = None,
        fail_subcommand: str | None = None,
        fail_exit_code: int = 128,
    ) -> None:
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        git_path = self.bin_dir / "git"
        counts_repr = (
            repr(str(object_counts_path))
            if object_counts_path is not None
            else "None"
        )
        fail_subcmd_repr = repr(fail_subcommand)
        git_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys\n"
            f"real_git = {real_git!r}\n"
            f"counts_path = {counts_repr}\n"
            f"fail_subcmd = {fail_subcmd_repr}\n"
            f"fail_rc = {fail_exit_code!r}\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['MOCK_GIT_LOG'], 'a', encoding='utf-8')"
            " as f:\n"
            "    f.write(json.dumps(args) + '\\n')\n"
            "if fail_subcmd and args and args[0] == fail_subcmd:\n"
            "    sys.stderr.write(f'fatal: simulated {fail_subcmd} error\\n')\n"
            "    sys.exit(fail_rc)\n"
            "rc = subprocess.run([real_git, *args]).returncode\n"
            "if counts_path and args and args[0] in (\n"
            "    'cat-file', 'fetch', 'push', 'rev-parse', 'verify-commit'\n"
            "):\n"
            "    out = subprocess.run(\n"
            "        [real_git, 'cat-file',\n"
            "         '--batch-check=%(objecttype)',\n"
            "         '--batch-all-objects'],\n"
            "        capture_output=True, text=True, check=True,\n"
            "    ).stdout\n"
            "    with open(counts_path, 'w', encoding='utf-8') as f:\n"
            "        f.write(out)\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        git_path.chmod(git_path.stat().st_mode | stat.S_IXUSR)

    def _run_sync(
        self,
        overlay: str = "guru",
        branch: str = "master",
        check: bool = True,
        extra_args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env['PATH']}"
        env["MOCK_GH_LOG"] = str(self.gh_log)
        env["MOCK_GH_STATE"] = str(self.gh_state)
        env["MOCK_GIT_LOG"] = str(self.git_log)
        if extra_env:
            env.update(extra_env)
        cmd = [
            str(SYNC_SCRIPT),
            "--branch",
            branch,
            "--fork",
            f"compact-orb/{overlay}",
            "--fork-url",
            str(self.fork_bare),
            "--overlay",
            overlay,
            "--unmask-file",
            str(STAGE3_UNMASK),
            "--upstream",
            f"upstream/{overlay}",
            "--upstream-url",
            str(self.upstream_bare),
        ]
        if extra_args:
            cmd.extend(extra_args)
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            check=check,
        )

    def _gh_calls(self) -> list[list[str]]:
        if not self.gh_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.gh_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _git_calls(self) -> list[list[str]]:
        if not self.git_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.git_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _git_subcmd_calls(self) -> list[list[str]]:
        prefix = [
            "-c",
            "http.lowSpeedLimit=1000",
            "-c",
            "http.lowSpeedTime=60",
        ]
        return [
            c[len(prefix):] if c[:len(prefix)] == prefix else c
            for c in self._git_calls()
        ]

    def test_up_to_date_is_noop(self) -> None:
        self._install_git_wrapper()
        res = self._run_sync("guru")
        self.assertIn("already up to date", res.stdout)
        self.assertEqual(self._gh_calls(), [])
        calls = self._git_subcmd_calls()
        ls_remote_calls = [c for c in calls if c and c[0] == "ls-remote"]
        fetch_calls = [c for c in calls if c and c[0] == "fetch"]
        init_calls = [c for c in calls if c and c[0] == "init"]
        self.assertEqual(len(ls_remote_calls), 2)
        self.assertTrue(all("--heads" in c for c in ls_remote_calls))
        self.assertEqual(fetch_calls, [])
        self.assertEqual(init_calls, [])

    def test_incremental_sync_uses_treeless_fork_fetch_and_no_renames(
        self,
    ) -> None:
        _git(self.fork_bare, "config", "uploadpack.allowFilter", "true")
        _git(self.upstream_bare, "config", "uploadpack.allowFilter", "true")
        _commit_file(
            self.work,
            "app-misc/history/history-1.0.ebuild",
            "EAPI=8\n" + ("# historical\n" * 64),
            "add historical blob",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")
        _git(self.work, "push", "--quiet", "fork", "master")

        new_sha = _commit_file(
            self.work,
            "app-misc/unrelated/unrelated-2.0.ebuild",
            "EAPI=8\n",
            "add unrelated package",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._install_git_wrapper()
        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertEqual(fork_head, new_sha)

        calls = self._git_subcmd_calls()
        self.assertIn(
            [
                "fetch",
                "--filter=tree:0",
                "--no-tags",
                "--quiet",
                "fork",
                "master",
            ],
            calls,
        )
        self.assertIn(
            [
                "fetch",
                "--filter=blob:none",
                "--no-tags",
                "--quiet",
                "upstream",
                "master",
            ],
            calls,
        )
        self.assertTrue(
            any(c[:3] == ["diff", "--name-only", "--no-renames"] for c in calls)
        )

    def test_treeless_fork_fetch_excludes_historical_trees(self) -> None:
        _git(self.fork_bare, "config", "uploadpack.allowFilter", "true")
        _git(self.upstream_bare, "config", "uploadpack.allowFilter", "true")
        for idx in range(30):
            pkg = f"pkg-{idx % 3}"
            _commit_file(
                self.work,
                f"app-misc/{pkg}/{pkg}-1.{idx}.ebuild",
                f"EAPI=8\n# history {idx}\n",
                f"add {pkg} rev {idx}",
            )
        _git(self.work, "push", "--quiet", "upstream", "master")
        _git(self.work, "push", "--quiet", "fork", "master")

        fork_types = _git(
            self.fork_bare,
            "cat-file",
            "--batch-check=%(objecttype)",
            "--batch-all-objects",
        ).splitlines()
        fork_trees = fork_types.count("tree")

        new_sha = _commit_file(
            self.work,
            "app-misc/delta/delta-1.0.ebuild",
            "EAPI=8\n",
            "add delta package",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        counts_path = self.root / "sync_object_types.txt"
        self._install_git_wrapper(object_counts_path=counts_path)
        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertEqual(fork_head, new_sha)

        calls = self._git_subcmd_calls()
        self.assertTrue(
            any(c[:3] == ["diff", "--name-only", "--no-renames"] for c in calls)
        )
        self.assertTrue(any(c and c[0] == "push" for c in calls))

        sync_types = counts_path.read_text(encoding="utf-8").splitlines()
        sync_trees = sync_types.count("tree")
        self.assertGreater(fork_trees, 60)
        self.assertLess(sync_trees, 20)

    def test_treeless_fork_fetch_handles_diverged_upstream_force_push(
        self,
    ) -> None:
        _git(self.fork_bare, "config", "uploadpack.allowFilter", "true")
        _git(self.upstream_bare, "config", "uploadpack.allowFilter", "true")
        for idx in range(5):
            _commit_file(
                self.work,
                f"app-misc/old-{idx}/old-{idx}-1.0.ebuild",
                f"EAPI=8\n# old {idx}\n",
                f"add old-{idx}",
            )
        _git(self.work, "push", "--quiet", "upstream", "master")
        _git(self.work, "push", "--quiet", "fork", "master")

        # Upstream force-pushes a rewritten non-sensitive branch.
        _git(self.work, "reset", "--hard", self.base_sha)
        rewritten_sha = _commit_file(
            self.work,
            "app-misc/rewritten/rewritten-1.0.ebuild",
            "EAPI=8\n",
            "rewritten upstream history",
        )
        _git(self.work, "push", "--force", "--quiet", "upstream", "master")

        self._install_git_wrapper()
        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertEqual(fork_head, rewritten_sha)
        self.assertEqual(self._gh_calls(), [])

        calls = self._git_subcmd_calls()
        self.assertIn(
            [
                "fetch",
                "--filter=tree:0",
                "--no-tags",
                "--quiet",
                "fork",
                "master",
            ],
            calls,
        )
        self.assertTrue(
            any(c[:3] == ["diff", "--name-only", "--no-renames"] for c in calls)
        )
        self.assertTrue(any(c and c[0] == "push" for c in calls))

        # Upstream force-pushes a diverged branch touching a sensitive path.
        _git(self.work, "reset", "--hard", self.base_sha)
        sensitive_sha = _commit_file(
            self.work,
            "games-util/bottles/bottles-68.0.ebuild",
            "EAPI=8\n",
            "rewritten sensitive history",
        )
        _git(self.work, "push", "--force", "--quiet", "upstream", "master")

        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        sync_head = _git(
            self.fork_bare, "rev-parse", "refs/heads/sync/upstream-master"
        )
        self.assertEqual(fork_head, rewritten_sha)
        self.assertEqual(sync_head, sensitive_sha)
        gh_calls = self._gh_calls()
        self.assertEqual(gh_calls[1][:2], ["pr", "create"])
        self.assertIn(
            "games-util/bottles/bottles-68.0.ebuild",
            " ".join(gh_calls[1]),
        )

    def test_missing_remote_branch_fails_without_fetch(self) -> None:
        self._install_git_wrapper()
        res = self._run_sync("guru", branch="nonexistent", check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not found", res.stderr)
        self.assertEqual(
            [c for c in self._git_calls() if c and c[0] == "fetch"], []
        )

        # Missing only on fork must also fail without fetching.
        self.git_log.unlink()
        _git(
            self.work,
            "push",
            "--quiet",
            "upstream",
            "HEAD:refs/heads/feature",
        )
        res = self._run_sync("guru", branch="feature", check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not found", res.stderr)
        self.assertEqual(
            [c for c in self._git_calls() if c and c[0] == "fetch"], []
        )

    def test_unrelated_package_fast_forwards_fork(self) -> None:
        new_sha = _commit_file(
            self.work,
            "app-misc/unrelated/unrelated-1.0.ebuild",
            "EAPI=8\n",
            "add unrelated package",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertEqual(fork_head, new_sha)
        self.assertEqual(self._gh_calls(), [])

    def test_allowlisted_package_and_eclass_open_then_update_pr(self) -> None:
        sha1 = _commit_file(
            self.work,
            "games-util/bottles/bottles-67.0.ebuild",
            "EAPI=8\n",
            "bump bottles",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        sync_head = _git(
            self.fork_bare, "rev-parse", "refs/heads/sync/upstream-master"
        )
        self.assertEqual(fork_head, self.base_sha)
        self.assertEqual(sync_head, sha1)

        calls = self._gh_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][:2], ["pr", "list"])
        self.assertEqual(calls[1][:2], ["pr", "create"])
        self.assertIn(
            "games-util/bottles/bottles-67.0.ebuild",
            " ".join(calls[1]),
        )

        # Second upstream commit touching eclass/ updates the open PR.
        sha2 = _commit_file(
            self.work,
            "eclass/guru-helper.eclass",
            "# helper\n",
            "update eclass",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        sync_head = _git(
            self.fork_bare, "rev-parse", "refs/heads/sync/upstream-master"
        )
        self.assertEqual(fork_head, self.base_sha)
        self.assertEqual(sync_head, sha2)

        calls = self._gh_calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[2][:2], ["pr", "list"])
        self.assertEqual(calls[3][:3], ["pr", "edit", "42"])
        self.assertIn("eclass/guru-helper.eclass", " ".join(calls[3]))

    def test_profiles_change_opens_pr(self) -> None:
        sha = _commit_file(
            self.work,
            "profiles/package.mask",
            "# mask\n",
            "update profiles",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._run_sync("steam-overlay")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        sync_head = _git(
            self.fork_bare, "rev-parse", "refs/heads/sync/upstream-master"
        )
        self.assertEqual(fork_head, self.base_sha)
        self.assertEqual(sync_head, sha)

        calls = self._gh_calls()
        self.assertEqual(calls[1][:2], ["pr", "create"])
        self.assertIn("profiles/package.mask", " ".join(calls[1]))

    def test_metadata_layout_conf_and_md5_cache_open_then_update_pr(
        self,
    ) -> None:
        sha1 = _commit_file(
            self.work,
            "metadata/layout.conf",
            "masters = gentoo\nthin-manifests = true\n",
            "update layout.conf",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        sync_head = _git(
            self.fork_bare, "rev-parse", "refs/heads/sync/upstream-master"
        )
        self.assertEqual(fork_head, self.base_sha)
        self.assertEqual(sync_head, sha1)

        calls = self._gh_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][:2], ["pr", "list"])
        self.assertEqual(calls[1][:2], ["pr", "create"])
        self.assertIn("metadata/layout.conf", " ".join(calls[1]))

        sha2 = _commit_file(
            self.work,
            "metadata/md5-cache/dev-python/icoextract-0.1.5",
            "DESCRIPTION=test\n",
            "update md5-cache",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        sync_head = _git(
            self.fork_bare, "rev-parse", "refs/heads/sync/upstream-master"
        )
        self.assertEqual(fork_head, self.base_sha)
        self.assertEqual(sync_head, sha2)

        calls = self._gh_calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[2][:2], ["pr", "list"])
        self.assertEqual(calls[3][:3], ["pr", "edit", "42"])
        self.assertIn(
            "metadata/md5-cache/dev-python/icoextract-0.1.5",
            " ".join(calls[3]),
        )

    def _verify_fork_head(self, pub_file: Path) -> subprocess.CompletedProcess:
        script = (
            "set -euo pipefail\n"
            f'source "{REPO_ROOT}/lib/common.sh"\n'
            f'verify_git_commit "{self.fork_bare}" "refs/heads/master"'
            f' "{pub_file}"\n'
        )
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_sign_requires_signing_key_env(self) -> None:
        env = {"SIGNING_KEY": ""}
        res = self._run_sync(
            "guru", check=False, extra_args=["--sign"], extra_env=env
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("SIGNING_KEY", res.stderr)

    def test_signed_sync_creates_verifiable_merge_commits_and_is_idempotent(
        self,
    ) -> None:
        _git(self.fork_bare, "config", "uploadpack.allowFilter", "true")
        _git(self.upstream_bare, "config", "uploadpack.allowFilter", "true")
        sec_a = self._signer_a.secret_key
        assert sec_a is not None
        pub_a = self._signer_a.pub_file
        pub_b = self._other_signer.pub_file

        # Initial migration: fork == upstream (unsigned) must sign HEAD.
        res0 = self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        self.assertEqual(res0.returncode, 0, res0.stderr)
        signed0 = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertNotEqual(signed0, self.base_sha)
        self.assertEqual(self._verify_fork_head(pub_a).returncode, 0)
        self.assertNotEqual(self._verify_fork_head(pub_b).returncode, 0)

        # Re-running with no upstream changes is a no-op.
        res_noop = self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        self.assertIn("already up to date", res_noop.stdout)
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", "refs/heads/master"), signed0
        )

        # Non-sensitive upstream advance creates a signed merge commit.
        up_sha = _commit_file(
            self.work,
            "app-misc/unrelated/unrelated-1.0.ebuild",
            "EAPI=8\n",
            "add unrelated package",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        signed1 = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertNotEqual(signed1, up_sha)
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", f"{signed1}^{{tree}}"),
            _git(self.upstream_bare, "rev-parse", f"{up_sha}^{{tree}}"),
        )
        parents = _git(
            self.fork_bare, "rev-list", "--parents", "-n", "1", signed1
        ).split()[1:]
        self.assertEqual(parents, [signed0, up_sha])
        self.assertEqual(self._verify_fork_head(pub_a).returncode, 0)
        self.assertEqual(self._gh_calls(), [])

        # Diverged upstream force-push still yields a signed merge commit.
        _git(self.work, "reset", "--hard", self.base_sha)
        rewritten_sha = _commit_file(
            self.work,
            "app-misc/rewritten/rewritten-1.0.ebuild",
            "EAPI=8\n",
            "rewritten upstream history",
        )
        _git(self.work, "push", "--force", "--quiet", "upstream", "master")

        self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        signed2 = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", f"{signed2}^{{tree}}"),
            _git(
                self.upstream_bare, "rev-parse", f"{rewritten_sha}^{{tree}}"
            ),
        )
        self.assertEqual(self._verify_fork_head(pub_a).returncode, 0)

        # Sensitive changes still open a PR without mutating fork master.
        sens_sha = _commit_file(
            self.work,
            "games-util/bottles/bottles-99.0.ebuild",
            "EAPI=8\n",
            "bump bottles",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")
        self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", "refs/heads/master"), signed2
        )
        self.assertEqual(
            _git(
                self.fork_bare, "rev-parse", "refs/heads/sync/upstream-master"
            ),
            sens_sha,
        )
        self.assertEqual(self._gh_calls()[1][:2], ["pr", "create"])

    def test_signed_noop_sync_fetches_only_tip_commit_headers(self) -> None:
        _git(self.fork_bare, "config", "uploadpack.allowFilter", "true")
        _git(self.upstream_bare, "config", "uploadpack.allowFilter", "true")
        for idx in range(20):
            pkg = f"pkg-{idx % 4}"
            _commit_file(
                self.work,
                f"app-misc/{pkg}/{pkg}-1.{idx}.ebuild",
                f"EAPI=8\n# history {idx}\n",
                f"add {pkg} rev {idx}",
            )
        _git(self.work, "push", "--quiet", "upstream", "master")
        _git(self.work, "push", "--quiet", "fork", "master")

        sec_a = self._signer_a.secret_key
        assert sec_a is not None
        self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        signed_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")

        counts_path = self.root / "signed_noop_objects.txt"
        self._install_git_wrapper(object_counts_path=counts_path)
        res = self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(
            "compact-orb/guru (master) is already up to date at "
            f"{signed_head}.",
            res.stdout,
        )
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", "refs/heads/master"), signed_head
        )
        self.assertEqual(self._gh_calls(), [])

        calls = self._git_subcmd_calls()
        fetch_calls = [c for c in calls if c and c[0] == "fetch"]
        self.assertEqual(
            fetch_calls,
            [
                [
                    "fetch",
                    "--depth=1",
                    "--filter=tree:0",
                    "--no-tags",
                    "--quiet",
                    "fork",
                    "master",
                ],
                [
                    "fetch",
                    "--depth=1",
                    "--filter=tree:0",
                    "--no-tags",
                    "--quiet",
                    "upstream",
                    "master",
                ],
            ],
        )
        self.assertFalse(
            any(
                c and c[0] == "rev-parse" and any("^{tree}" in a for a in c)
                for c in calls
            )
        )

        obj_types = counts_path.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(obj_types.count("commit"), 2)
        self.assertEqual(obj_types.count("tree"), 0)
        self.assertEqual(obj_types.count("blob"), 0)

    def test_signed_noop_matching_tip_skips_upstream_fetch(self) -> None:
        _git(self.fork_bare, "config", "uploadpack.allowFilter", "true")
        _git(self.upstream_bare, "config", "uploadpack.allowFilter", "true")
        sec_a = self._signer_a.secret_key
        assert sec_a is not None
        self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        signed_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        # Point upstream at the same signed commit so FORK_SHA == UPSTREAM_SHA.
        _git(
            self.fork_bare,
            "push",
            "--quiet",
            str(self.upstream_bare),
            "master",
        )

        counts_path = self.root / "matching_tip_objects.txt"
        self._install_git_wrapper(object_counts_path=counts_path)
        res = self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("already up to date", res.stdout)
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", "refs/heads/master"), signed_head
        )

        fetch_calls = [
            c for c in self._git_subcmd_calls() if c and c[0] == "fetch"
        ]
        self.assertEqual(
            fetch_calls,
            [
                [
                    "fetch",
                    "--depth=1",
                    "--filter=tree:0",
                    "--no-tags",
                    "--quiet",
                    "fork",
                    "master",
                ],
            ],
        )
        obj_types = counts_path.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(obj_types.count("commit"), 1)
        self.assertEqual(obj_types.count("tree"), 0)
        self.assertEqual(obj_types.count("blob"), 0)

    def test_signed_sync_key_rotation_and_multihop_ancestry(self) -> None:
        _git(self.fork_bare, "config", "uploadpack.allowFilter", "true")
        _git(self.upstream_bare, "config", "uploadpack.allowFilter", "true")
        sec_a = self._signer_a.secret_key
        sec_b = self._signer_b.secret_key
        assert sec_a is not None and sec_b is not None
        pub_b = self._signer_b.pub_file

        # Initial signed commit with key A.
        self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_a}
        )
        signed_a = _git(self.fork_bare, "rev-parse", "refs/heads/master")

        # Key rotation to key B must fall through probe and re-sign with key B.
        res_rot = self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_b}
        )
        self.assertEqual(res_rot.returncode, 0, res_rot.stderr)
        signed_b = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertNotEqual(signed_b, signed_a)
        self.assertEqual(self._verify_fork_head(pub_b).returncode, 0)

        # Now upstream is a grandparent (2 hops) of signed_b with matching tree.
        # Shallow probe falls through, unshallows, and exits 0 via merge-base.
        self._install_git_wrapper()
        res_multi = self._run_sync(
            "guru", extra_args=["--sign"], extra_env={"SIGNING_KEY": sec_b}
        )
        self.assertEqual(res_multi.returncode, 0, res_multi.stderr)
        self.assertIn("already up to date", res_multi.stdout)
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", "refs/heads/master"), signed_b
        )
        calls = self._git_calls()
        self.assertFalse(any(c and c[0] == "push" for c in calls))

    def test_git_diff_failure_aborts_without_push_or_pr(self) -> None:
        _commit_file(
            self.work,
            "games-util/bottles/bottles-99.0.ebuild",
            "EAPI=8\n",
            "bump bottles",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._install_git_wrapper(fail_subcommand="diff", fail_exit_code=128)
        res = self._run_sync("guru", check=False)
        self.assertEqual(res.returncode, 128)
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", "refs/heads/master"),
            self.base_sha,
        )
        self.assertEqual(self._gh_calls(), [])
        calls = self._git_calls()
        self.assertTrue(any(c and c[0] == "diff" for c in calls))
        self.assertFalse(any(c and c[0] == "push" for c in calls))

        sec_a = self._signer_a.secret_key
        assert sec_a is not None
        self.git_log.unlink()
        res_signed = self._run_sync(
            "guru",
            check=False,
            extra_args=["--sign"],
            extra_env={"SIGNING_KEY": sec_a},
        )
        self.assertEqual(res_signed.returncode, 128)
        self.assertEqual(
            _git(self.fork_bare, "rev-parse", "refs/heads/master"),
            self.base_sha,
        )
        self.assertEqual(self._gh_calls(), [])
        signed_calls = self._git_calls()
        self.assertTrue(any(c and c[0] == "diff" for c in signed_calls))
        self.assertFalse(
            any(c and c[0] == "commit-tree" for c in signed_calls)
        )
        self.assertFalse(any(c and c[0] == "push" for c in signed_calls))

    def test_prefix_parser_failure_aborts_before_fetch_or_push(self) -> None:
        _commit_file(
            self.work,
            "app-misc/unrelated/unrelated-1.0.ebuild",
            "EAPI=8\n",
            "add unrelated package",
        )
        _git(self.work, "push", "--quiet", "upstream", "master")

        self._install_git_wrapper()
        for tool in ("awk", "sort"):
            with self.subTest(tool=tool):
                mock_tool = self.bin_dir / tool
                mock_tool.write_text(
                    "#!/usr/bin/env bash\n"
                    f"printf 'simulated {tool} failure\\n' >&2\n"
                    "exit 2\n",
                    encoding="utf-8",
                )
                mock_tool.chmod(mock_tool.stat().st_mode | stat.S_IXUSR)
                try:
                    res = self._run_sync("guru", check=False)
                finally:
                    mock_tool.unlink()
                self.assertEqual(res.returncode, 2)
                self.assertEqual(self._git_calls(), [])
                self.assertEqual(self._gh_calls(), [])
                self.assertEqual(
                    _git(self.fork_bare, "rev-parse", "refs/heads/master"),
                    self.base_sha,
                )

    def test_invalid_git_low_speed_settings_fail_before_git(self) -> None:
        self._install_git_wrapper()
        cases = (
            (
                "invalid_limit",
                {"GIT_HTTP_LOW_SPEED_LIMIT": "abc"},
                "GIT_HTTP_LOW_SPEED_LIMIT",
                "abc",
            ),
            (
                "invalid_time",
                {"GIT_HTTP_LOW_SPEED_TIME": "-5"},
                "GIT_HTTP_LOW_SPEED_TIME",
                "-5",
            ),
            (
                "both_invalid_checks_limit_first",
                {
                    "GIT_HTTP_LOW_SPEED_LIMIT": "bad-limit",
                    "GIT_HTTP_LOW_SPEED_TIME": "bad-time",
                },
                "GIT_HTTP_LOW_SPEED_LIMIT",
                "bad-limit",
            ),
        )
        for label, extra_env, expected_var, expected_val in cases:
            with self.subTest(case=label):
                if self.git_log.exists():
                    self.git_log.unlink()
                res = self._run_sync(
                    "guru", check=False, extra_env=extra_env
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(self._git_calls(), [])
                self.assertIn(expected_var, res.stderr)
                self.assertIn(expected_val, res.stderr)

    def test_special_char_sensitive_paths_open_pr_and_sanitize_body(
        self,
    ) -> None:
        cases = (
            (
                "double_quote",
                'profiles/marker"test',
                'profiles/marker"test',
            ),
            (
                "backslash",
                r"eclass/test\file.eclass",
                r"eclass/test\file.eclass",
            ),
            (
                "newline",
                "profiles/line1\n- injected",
                r"profiles/line1\n- injected",
            ),
            (
                "backtick_and_control",
                "profiles/bad`tick\r\t\x07file",
                r"profiles/bad\x60tick\r\t?file",
            ),
        )
        for label, rel_path, expected_display in cases:
            with self.subTest(case=label):
                _git(self.work, "reset", "--hard", "--quiet", self.base_sha)
                _git(self.work, "clean", "-fd", "--quiet")
                sens_sha = _commit_file(
                    self.work, rel_path, "# test\n", f"add {label}"
                )
                _git(
                    self.work,
                    "push",
                    "--force",
                    "--quiet",
                    "upstream",
                    "master",
                )
                if self.gh_log.exists():
                    self.gh_log.unlink()
                self.gh_state.write_text(
                    json.dumps({"open_pr": ""}), encoding="utf-8"
                )

                self._run_sync("guru")

                fork_head = _git(
                    self.fork_bare, "rev-parse", "refs/heads/master"
                )
                sync_head = _git(
                    self.fork_bare,
                    "rev-parse",
                    "refs/heads/sync/upstream-master",
                )
                self.assertEqual(fork_head, self.base_sha)
                self.assertEqual(sync_head, sens_sha)

                gh_calls = self._gh_calls()
                self.assertEqual(len(gh_calls), 2)
                self.assertEqual(gh_calls[1][:2], ["pr", "create"])
                body = gh_calls[1][gh_calls[1].index("--body") + 1]
                self.assertIn(f"- `{expected_display}`\n", body)
                list_lines = [
                    line
                    for line in body.splitlines()
                    if line.startswith("- ")
                ]
                self.assertEqual(len(list_lines), 1)
                self.assertEqual(list_lines[0].count("`"), 2)
                self.assertFalse(
                    any(
                        ord(ch) < 32 or ord(ch) == 127
                        for ch in list_lines[0]
                    )
                )

        # Normal non-sensitive commits still sync directly without a PR.
        _git(self.work, "reset", "--hard", "--quiet", self.base_sha)
        _git(self.work, "clean", "-fd", "--quiet")
        normal_sha = _commit_file(
            self.work,
            "app-misc/normal/normal-1.0.ebuild",
            "EAPI=8\n",
            "add normal package",
        )
        _git(self.work, "push", "--force", "--quiet", "upstream", "master")
        if self.gh_log.exists():
            self.gh_log.unlink()

        self._run_sync("guru")

        fork_head = _git(self.fork_bare, "rev-parse", "refs/heads/master")
        self.assertEqual(fork_head, normal_sha)
        self.assertEqual(self._gh_calls(), [])

    def _push_sensitive_change(self, rel_path: str = "eclass/demo.eclass"):
        sens_sha = _commit_file(
            self.work, rel_path, "# sensitive\n", f"add {rel_path}"
        )
        _git(self.work, "push", "--quiet", "upstream", "master")
        return sens_sha

    def test_gh_pr_list_transient_failure_retries_and_opens_pr(self) -> None:
        self._push_sensitive_change()
        self.gh_state.write_text(
            json.dumps({"open_pr": "", "failures": {"pr list": 1}}),
            encoding="utf-8",
        )
        res = self._run_sync("guru", extra_env={"SYNC_RETRY_DELAY": "0"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("WARNING: Command failed (attempt 1/3", res.stderr)
        calls = [c[:2] for c in self._gh_calls()]
        self.assertEqual(
            calls, [["pr", "list"], ["pr", "list"], ["pr", "create"]]
        )

    def test_gh_pr_edit_transient_failure_retries_and_updates_pr(self) -> None:
        self._push_sensitive_change()
        self.gh_state.write_text(
            json.dumps({"open_pr": "42", "failures": {"pr edit": 1}}),
            encoding="utf-8",
        )
        res = self._run_sync("guru", extra_env={"SYNC_RETRY_DELAY": "0"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("WARNING: Command failed (attempt 1/3", res.stderr)
        calls = [c[:2] for c in self._gh_calls()]
        self.assertEqual(
            calls,
            [["pr", "list"], ["pr", "edit"], ["pr", "list"], ["pr", "edit"]],
        )

    def test_gh_pr_create_transient_failure_retries_and_opens_pr(self) -> None:
        self._push_sensitive_change()
        self.gh_state.write_text(
            json.dumps({"open_pr": "", "failures": {"pr create": 1}}),
            encoding="utf-8",
        )
        res = self._run_sync("guru", extra_env={"SYNC_RETRY_DELAY": "0"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("WARNING: Command failed (attempt 1/3", res.stderr)
        calls = [c[:2] for c in self._gh_calls()]
        self.assertEqual(
            calls,
            [
                ["pr", "list"],
                ["pr", "create"],
                ["pr", "list"],
                ["pr", "create"],
            ],
        )

    def test_gh_pr_create_post_create_timeout_recovers_via_edit(self) -> None:
        self._push_sensitive_change()
        self.gh_state.write_text(
            json.dumps(
                {
                    "open_pr": "",
                    "failures": {"pr create": 1},
                    "post_create_fail": True,
                }
            ),
            encoding="utf-8",
        )
        res = self._run_sync("guru", extra_env={"SYNC_RETRY_DELAY": "0"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("WARNING: Command failed (attempt 1/3", res.stderr)
        calls = [c[:2] for c in self._gh_calls()]
        self.assertEqual(
            calls,
            [["pr", "list"], ["pr", "create"], ["pr", "list"], ["pr", "edit"]],
        )

    def test_gh_pr_upsert_exits_nonzero_after_retry_exhaustion(self) -> None:
        self._push_sensitive_change()
        self.gh_state.write_text(
            json.dumps({"open_pr": "", "failures": {"pr list": 5}}),
            encoding="utf-8",
        )
        res = self._run_sync(
            "guru",
            check=False,
            extra_env={
                "GH_RETRY_MAX_ATTEMPTS": "2",
                "GH_RETRY_DELAY": "0",
            },
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("WARNING: Command failed (attempt 1/2", res.stderr)
        calls = [c[:2] for c in self._gh_calls()]
        self.assertEqual(calls, [["pr", "list"], ["pr", "list"]])


class SyncWorkflowParallelTests(unittest.TestCase):
    """Verify concurrent execution and failure propagation in sync.yml."""

    def _run_workflow(
        self,
        delay: float,
        fail_target: str = "",
        fail_once_target: str = "",
    ) -> tuple[subprocess.CompletedProcess, list[dict[str, object]], float]:
        script = _extract_sync_run_block().replace(
            "${{ github.repository_owner }}", "compact-orb"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            work_dir = root / "work"
            (work_dir / "bin").mkdir(parents=True)
            bin_dir.mkdir()
            event_log = root / "events.jsonl"
            state_dir = root / "state"
            state_dir.mkdir()

            gh_mock = bin_dir / "gh"
            gh_mock.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys, time\n"
                "log = os.environ['EVENT_LOG']\n"
                "args = sys.argv[1:]\n"
                "def emit(ev, target):\n"
                "    with open(log, 'a', encoding='utf-8') as f:\n"
                "        f.write(json.dumps({'event': ev, 'target': target,"
                " 'ts': time.monotonic()}) + '\\n')\n"
                "if args[:2] == ['auth', 'setup-git']:\n"
                "    emit('auth', 'setup-git')\n"
                "elif args[:2] == ['repo', 'sync']:\n"
                "    target = 'gentoo-mirror'\n"
                "    emit('start', target)\n"
                "    print('syncing mirror', flush=True)\n"
                "    time.sleep(float(os.environ['SYNC_DELAY']))\n"
                "    emit('end', target)\n"
                "    if os.environ.get('FAIL_TARGET') == target:\n"
                "        sys.exit(1)\n",
                encoding="utf-8",
            )
            gh_mock.chmod(gh_mock.stat().st_mode | stat.S_IXUSR)

            sync_mock = work_dir / "bin" / "sync-overlay.sh"
            sync_mock.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys, time\n"
                "log = os.environ['EVENT_LOG']\n"
                "args = sys.argv[1:]\n"
                "target = args[args.index('--overlay') + 1]\n"
                "def emit(ev):\n"
                "    with open(log, 'a', encoding='utf-8') as f:\n"
                "        f.write(json.dumps({'event': ev, 'target': target,"
                " 'ts': time.monotonic()}) + '\\n')\n"
                "emit('start')\n"
                "print(f'syncing {target}', flush=True)\n"
                "if os.environ.get('FAIL_ONCE_TARGET') == target:\n"
                "    marker = pathlib.Path(os.environ['STATE_DIR']) / target\n"
                "    if not marker.exists():\n"
                "        marker.write_text('1', encoding='utf-8')\n"
                "        emit('end')\n"
                "        sys.exit(1)\n"
                "if os.environ.get('FAIL_TARGET') == target:\n"
                "    emit('end')\n"
                "    sys.exit(1)\n"
                "time.sleep(float(os.environ['SYNC_DELAY']))\n"
                "emit('end')\n",
                encoding="utf-8",
            )
            sync_mock.chmod(sync_mock.stat().st_mode | stat.S_IXUSR)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env['PATH']}"
            env["EVENT_LOG"] = str(event_log)
            env["STATE_DIR"] = str(state_dir)
            env["SYNC_DELAY"] = str(delay)
            env["SYNC_RETRY_DELAY"] = "0"
            env["FAIL_TARGET"] = fail_target
            env["FAIL_ONCE_TARGET"] = fail_once_target

            start = time.monotonic()
            proc = subprocess.run(
                ["bash", "-e", "-c", script],
                cwd=str(work_dir),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            elapsed = time.monotonic() - start
            events = [
                json.loads(line)
                for line in event_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            return proc, events, elapsed

    def test_sync_workflow_runs_four_repos_concurrently(self) -> None:
        proc, events, _ = self._run_workflow(delay=0.25)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        auth_events = [e for e in events if e["event"] == "auth"]
        self.assertEqual(len(auth_events), 1)
        auth_ts = float(auth_events[0]["ts"])

        expected_targets = {"gentoo-mirror", *COMMUNITY_OVERLAYS}
        starts = {
            str(e["target"]): float(e["ts"])
            for e in events
            if e["event"] == "start"
        }
        ends = {
            str(e["target"]): float(e["ts"])
            for e in events
            if e["event"] == "end"
        }
        self.assertEqual(set(starts), expected_targets)
        self.assertEqual(set(ends), expected_targets)
        self.assertLess(auth_ts, min(starts.values()))
        # All four syncs must overlap in flight.
        self.assertLess(max(starts.values()), min(ends.values()))

    def test_sync_workflow_waits_for_all_and_propagates_failure(self) -> None:
        proc, events, _ = self._run_workflow(delay=0.2, fail_target="guru")
        self.assertNotEqual(proc.returncode, 0)
        ended_targets = {
            str(e["target"]) for e in events if e["event"] == "end"
        }
        self.assertEqual(ended_targets, {"gentoo-mirror", *COMMUNITY_OVERLAYS})

    def test_sync_workflow_retries_and_prefixes_repo_output(self) -> None:
        proc, events, _ = self._run_workflow(
            delay=0.05, fail_once_target="guru"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        guru_starts = [
            e for e in events
            if e["event"] == "start" and e["target"] == "guru"
        ]
        self.assertEqual(len(guru_starts), 2)
        self.assertIn("[gentoo-mirror] syncing mirror", proc.stdout)
        for overlay in COMMUNITY_OVERLAYS:
            self.assertIn(f"[{overlay}] syncing {overlay}", proc.stdout)
        self.assertIn("[guru] Attempt 1/3 failed", proc.stderr)

    def test_sync_overlay_retries_transient_git_ls_remote_and_fetch(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upstream = root / "upstream.git"
            fork = root / "fork.git"
            work = root / "work"
            bin_dir = root / "bin"
            state_dir = root / "state"
            bin_dir.mkdir()
            state_dir.mkdir()

            _git(
                root, "init", "--bare", "--initial-branch=master", str(upstream)
            )
            _git(root, "clone", str(upstream), str(work))
            _git(work, "config", "user.name", "Test")
            _git(work, "config", "user.email", "test@example.com")
            _commit_file(work, "dev-misc/a/a-1.ebuild", "EAPI=8\n", "init")
            _git(work, "push", "origin", "master")
            _git(root, "clone", "--bare", str(upstream), str(fork))
            _commit_file(work, "dev-misc/b/b-1.ebuild", "EAPI=8\n", "update")
            _git(work, "push", "origin", "master")

            real_git = shutil.which("git")
            self.assertIsNotNone(real_git)
            git_log = root / "git.log"
            git_wrap = bin_dir / "git"
            git_wrap.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'printf "%s\\n" "$*" >> "{git_log}"\n'
                'subcmd=""\n'
                'args=("$@")\n'
                "i=0\n"
                'while (( i < ${#args[@]} )); do\n'
                '    case "${args[i]}" in\n'
                "        -c|-C)\n"
                "            i=$(( i + 2 ))\n"
                "            ;;\n"
                "        *)\n"
                '            subcmd="${args[i]}"\n'
                "            break\n"
                "            ;;\n"
                "    esac\n"
                "done\n"
                'if [[ "${subcmd}" == "ls-remote" '
                '|| "${subcmd}" == "fetch" '
                '|| "${subcmd}" == "push" ]]; then\n'
                '    marker="${STATE_DIR}/fail_${subcmd}"\n'
                '    if [[ ! -f "${marker}" ]]; then\n'
                '        : > "${marker}"\n'
                "        exit 128\n"
                "    fi\n"
                "fi\n"
                f'exec "{real_git}" "$@"\n',
                encoding="utf-8",
            )
            git_wrap.chmod(git_wrap.stat().st_mode | stat.S_IXUSR)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env['PATH']}"
            env["STATE_DIR"] = str(state_dir)
            env["SYNC_RETRY_DELAY"] = "0"
            env["GIT_HTTP_LOW_SPEED_LIMIT"] = "2048"
            env["GIT_HTTP_LOW_SPEED_TIME"] = "45"

            proc = subprocess.run(
                [
                    str(SYNC_SCRIPT),
                    "--branch", "master",
                    "--fork", "owner/guru",
                    "--fork-url", str(fork),
                    "--overlay", "guru",
                    "--upstream", "gentoo/guru",
                    "--upstream-url", str(upstream),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WARNING: Command failed (attempt 1/3", proc.stderr)

            git_lines = git_log.read_text(encoding="utf-8").splitlines()
            ls_remote_lines = [
                line for line in git_lines if " ls-remote " in line
            ]
            fetch_lines = [line for line in git_lines if " fetch " in line]
            push_lines = [
                line
                for line in git_lines
                if " push --force-with-lease=" in line
            ]
            self.assertGreaterEqual(len(ls_remote_lines), 3, msg=git_lines)
            self.assertGreaterEqual(len(fetch_lines), 3, msg=git_lines)
            self.assertEqual(len(push_lines), 2, msg=git_lines)
            for line in push_lines:
                self.assertIn("-c http.lowSpeedLimit=2048", line)
                self.assertIn("-c http.lowSpeedTime=45", line)

    def test_sync_overlay_retries_force_push_on_sensitive_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upstream = root / "upstream.git"
            fork = root / "fork.git"
            work = root / "work"
            bin_dir = root / "bin"
            state_dir = root / "state"
            bin_dir.mkdir()
            state_dir.mkdir()

            _git(
                root, "init", "--bare", "--initial-branch=master", str(upstream)
            )
            _git(root, "clone", str(upstream), str(work))
            _git(work, "config", "user.name", "Test")
            _git(work, "config", "user.email", "test@example.com")
            _commit_file(work, "dev-misc/a/a-1.ebuild", "EAPI=8\n", "init")
            _git(work, "push", "origin", "master")
            _git(root, "clone", "--bare", str(upstream), str(fork))
            _commit_file(work, "eclass/demo.eclass", "# demo\n", "sensitive")
            _git(work, "push", "origin", "master")

            real_git = shutil.which("git")
            self.assertIsNotNone(real_git)
            git_log = root / "git.log"
            git_wrap = bin_dir / "git"
            git_wrap.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'printf "%s\\n" "$*" >> "{git_log}"\n'
                'subcmd=""\n'
                'args=("$@")\n'
                "i=0\n"
                'while (( i < ${#args[@]} )); do\n'
                '    case "${args[i]}" in\n'
                "        -c|-C)\n"
                "            i=$(( i + 2 ))\n"
                "            ;;\n"
                "        *)\n"
                '            subcmd="${args[i]}"\n'
                "            break\n"
                "            ;;\n"
                "    esac\n"
                "done\n"
                'if [[ "${subcmd}" == "push" '
                '&& ! -f "${STATE_DIR}/fail_push" ]]; then\n'
                '    : > "${STATE_DIR}/fail_push"\n'
                "    exit 128\n"
                "fi\n"
                f'exec "{real_git}" "$@"\n',
                encoding="utf-8",
            )
            git_wrap.chmod(git_wrap.stat().st_mode | stat.S_IXUSR)

            gh_mock = bin_dir / "gh"
            gh_mock.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "pr" && "${2:-}" == "list" ]]; then\n'
                "    exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            gh_mock.chmod(gh_mock.stat().st_mode | stat.S_IXUSR)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env['PATH']}"
            env["STATE_DIR"] = str(state_dir)
            env["SYNC_RETRY_DELAY"] = "0"

            proc = subprocess.run(
                [
                    str(SYNC_SCRIPT),
                    "--branch", "master",
                    "--fork", "owner/guru",
                    "--fork-url", str(fork),
                    "--overlay", "guru",
                    "--upstream", "gentoo/guru",
                    "--upstream-url", str(upstream),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WARNING: Command failed (attempt 1/3", proc.stderr)

            git_lines = git_log.read_text(encoding="utf-8").splitlines()
            push_lines = [
                line for line in git_lines if " push --force " in line
            ]
            self.assertEqual(len(push_lines), 2, msg=git_lines)
            for line in push_lines:
                self.assertIn("-c http.lowSpeedLimit=1000", line)
                self.assertIn("-c http.lowSpeedTime=60", line)

    def test_sync_overlay_validsig_uses_field3_fallback_when_field12_empty(
        self,
    ) -> None:
        sync_text = SYNC_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("_check_validsig_fingerprint", sync_text)
        self.assertNotIn("$12 == expected", sync_text)

        fpr = "0123456789ABCDEF0123456789ABCDEF01234567"
        status_field3_only = (
            f"[GNUPG:] VALIDSIG {fpr} 2026-01-01 1767225600 0 4 0 1 8 00"
        )
        script = (
            "set -euo pipefail\n"
            f'source "{REPO_ROOT}/lib/core.sh"\n'
            f'source "{REPO_ROOT}/lib/common/gpg.sh"\n'
            f'_check_validsig_fingerprint "{status_field3_only}" "{fpr}"\n'
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_sync_overlay_runs_without_gpg_when_sign_not_set(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upstream = root / "upstream.git"
            fork = root / "fork.git"
            work = root / "work"
            min_bin = root / "min-bin"
            min_bin.mkdir()

            _git(
                root, "init", "--bare", "--initial-branch=master", str(upstream)
            )
            _git(root, "clone", str(upstream), str(work))
            _git(work, "config", "user.name", "Test")
            _git(work, "config", "user.email", "test@example.com")
            _commit_file(work, "dev-misc/a/a-1.ebuild", "EAPI=8\n", "init")
            _git(work, "push", "origin", "master")
            _git(root, "clone", "--bare", str(upstream), str(fork))

            for tool in (
                "awk",
                "basename",
                "bash",
                "cat",
                "dirname",
                "env",
                "find",
                "git",
                "mktemp",
                "realpath",
                "rm",
                "sleep",
                "sort",
            ):
                resolved = shutil.which(tool)
                self.assertIsNotNone(resolved, msg=f"Missing {tool}")
                assert resolved is not None
                (min_bin / tool).symlink_to(resolved)

            gh_stub = min_bin / "gh"
            gh_stub.write_text("#!/usr/bin/env bash\nexit 0\n", "utf-8")
            gh_stub.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = str(min_bin)

            proc = subprocess.run(
                [
                    str(SYNC_SCRIPT),
                    "--branch", "master",
                    "--fork", "owner/guru",
                    "--fork-url", str(fork),
                    "--overlay", "guru",
                    "--upstream", "gentoo/guru",
                    "--upstream-url", str(upstream),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("already up to date", proc.stdout)


class OverlayDownloadVerificationTests(unittest.TestCase):
    """Verify download_ebuild_repositories enforces GPG checks on overlays."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._gpg_tmp = tempfile.TemporaryDirectory(prefix="overlay-dl-gpg-")
        gpg_root = Path(cls._gpg_tmp.name)
        cls._signing_home = gpg_root / "signing"
        cls._github_home = gpg_root / "github"
        cls._untrusted_home = gpg_root / "untrusted"
        try:
            cls._signing_kp = generate_gpg_keypair(
                cls._signing_home,
                "Overlay Sync Signer <sync@example.test>",
                with_signing_subkey=True,
            )
            cls._github_kp = generate_gpg_keypair(
                cls._github_home,
                "GitHub Web-Flow <noreply@github.example>",
                with_signing_subkey=False,
            )
            cls._untrusted_kp = generate_gpg_keypair(
                cls._untrusted_home,
                "Untrusted Signer <untrusted@example.test>",
                with_signing_subkey=False,
            )
        except Exception:
            for d in (cls._signing_home, cls._github_home, cls._untrusted_home):
                kill_gpg(d)
            cls._gpg_tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        for d in (cls._signing_home, cls._github_home, cls._untrusted_home):
            kill_gpg(d)
        cls._gpg_tmp.cleanup()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _prepare_work_copy(
        self,
        name: str,
        overlay_key: Path | None = None,
        github_key: Path | None = None,
    ) -> Path:
        work_copy = self.root / name
        shutil.copytree(REPO_ROOT / "lib", work_copy / "lib")
        os.symlink(REPO_ROOT / "config", work_copy / "config")
        if overlay_key is None and github_key is None:
            os.symlink(REPO_ROOT / "keys", work_copy / "keys")
        else:
            keys_dir = work_copy / "keys"
            keys_dir.mkdir()
            assert overlay_key is not None and github_key is not None
            shutil.copy2(overlay_key, keys_dir / "overlay.asc")
            shutil.copy2(github_key, keys_dir / "github.asc")
        return work_copy

    def _create_bare_overlay(
        self,
        remotes_dir: Path,
        overlay: str,
        gnupg_home: Path | None = None,
        fpr: str | None = None,
    ) -> Path:
        bare = remotes_dir / f"{overlay}.git"
        work = remotes_dir / f"{overlay}-src"
        remotes_dir.mkdir(parents=True, exist_ok=True)
        work.mkdir()
        _git(remotes_dir, "init", "--bare", "--quiet", str(bare))
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Overlay Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.test",
            "GIT_COMMITTER_NAME": "Overlay Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.test",
        }
        if gnupg_home is not None:
            git_env["GNUPGHOME"] = str(gnupg_home)
        subprocess.run(
            ["git", "-C", str(work), "init", "--quiet"],
            check=True,
            env=git_env,
        )
        (work / "metadata").mkdir()
        (work / "metadata" / "layout.conf").write_text(
            "masters = gentoo\n", encoding="utf-8"
        )
        subprocess.run(
            ["git", "-C", str(work), "add", "metadata/layout.conf"],
            check=True,
            env=git_env,
        )
        commit_cmd = [
            "git",
            "-C",
            str(work),
            "commit",
            "--quiet",
            "--message",
            f"init {overlay}",
        ]
        if fpr is not None:
            commit_cmd.append(f"--gpg-sign={fpr}")
        else:
            commit_cmd.append("--no-gpg-sign")
        subprocess.run(commit_cmd, check=True, env=git_env)
        subprocess.run(
            ["git", "-C", str(work), "push", "--quiet", str(bare), "HEAD"],
            check=True,
            env=git_env,
        )
        return bare

    def _download_overlays(
        self,
        work_copy: Path,
        remotes_dir: Path,
        overlays: tuple[str, ...],
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("GNUPGHOME", None)
        env["GIT_CONFIG_COUNT"] = str(len(overlays))
        for idx, overlay in enumerate(overlays):
            bare = remotes_dir / f"{overlay}.git"
            env[f"GIT_CONFIG_KEY_{idx}"] = f"url.file://{bare}.insteadOf"
            env[f"GIT_CONFIG_VALUE_{idx}"] = (
                f"https://github.com/compact-orb/{overlay}.git"
            )
        wanted = "|".join(overlays)
        script = (
            "set -euo pipefail\n"
            "IFS=$'\\n\\t'\n"
            f'source "{work_copy}/lib/common.sh"\n'
            "load_ebuild_repositories\n"
            "filtered=()\n"
            'for entry in "${_repo_entries[@]}"; do\n'
            '    case "${entry%% *}" in\n'
            f'        {wanted}) filtered+=("${{entry}}") ;;\n'
            "    esac\n"
            "done\n"
            '_repo_entries=("${filtered[@]}")\n'
            "download_ebuild_repositories\n"
        )
        return subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_download_rejects_unsigned_community_overlay_heads(self) -> None:
        remotes_dir = self.root / "unsigned-remotes"
        for overlay in COMMUNITY_OVERLAYS:
            self._create_bare_overlay(remotes_dir, overlay)

        for overlay in COMMUNITY_OVERLAYS:
            with self.subTest(overlay=overlay):
                work_copy = self._prepare_work_copy(f"work-unsigned-{overlay}")
                res = self._download_overlays(
                    work_copy, remotes_dir, (overlay,)
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Git commit verification failed", res.stderr)
                self.assertNotIn(
                    "Commit signature verification skipped", res.stderr
                )

    def test_download_accepts_signing_and_github_keys_rejects_untrusted(
        self,
    ) -> None:
        signing_fpr = self._signing_kp.fpr
        signing_home = self._signing_home
        signing_pub = self._signing_kp.pub_file
        github_fpr = self._github_kp.fpr
        github_home = self._github_home
        github_pub = self._github_kp.pub_file
        untrusted_fpr = self._untrusted_kp.fpr
        untrusted_home = self._untrusted_home

        # Signed by SIGNING_KEY-style subkey in keys/overlay.asc -> accepted.
        signing_remotes = self.root / "signing-remotes"
        for overlay in COMMUNITY_OVERLAYS:
            self._create_bare_overlay(
                signing_remotes, overlay, signing_home, signing_fpr
            )
        work_signing = self._prepare_work_copy(
            "work-signing", overlay_key=signing_pub, github_key=github_pub
        )
        res_signing = self._download_overlays(
            work_signing, signing_remotes, COMMUNITY_OVERLAYS
        )
        self.assertEqual(res_signing.returncode, 0, msg=res_signing.stderr)

        # Signed by GitHub web-flow key in keys/github.asc -> accepted.
        github_remotes = self.root / "github-remotes"
        for overlay in COMMUNITY_OVERLAYS:
            self._create_bare_overlay(
                github_remotes, overlay, github_home, github_fpr
            )
        work_github = self._prepare_work_copy(
            "work-github", overlay_key=signing_pub, github_key=github_pub
        )
        res_github = self._download_overlays(
            work_github, github_remotes, COMMUNITY_OVERLAYS
        )
        self.assertEqual(res_github.returncode, 0, msg=res_github.stderr)

        # Signed by untrusted key -> rejected for every community overlay.
        untrusted_remotes = self.root / "untrusted-remotes"
        for overlay in COMMUNITY_OVERLAYS:
            self._create_bare_overlay(
                untrusted_remotes, overlay, untrusted_home, untrusted_fpr
            )
        for overlay in COMMUNITY_OVERLAYS:
            with self.subTest(untrusted_overlay=overlay):
                work_untrusted = self._prepare_work_copy(
                    f"work-untrusted-{overlay}",
                    overlay_key=signing_pub,
                    github_key=github_pub,
                )
                res_untrusted = self._download_overlays(
                    work_untrusted, untrusted_remotes, (overlay,)
                )
                self.assertNotEqual(res_untrusted.returncode, 0)
                self.assertIn(
                    "Git commit verification failed", res_untrusted.stderr
                )


if __name__ == "__main__":
    unittest.main()
