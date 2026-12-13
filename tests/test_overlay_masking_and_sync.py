#!/usr/bin/env python3
"""Tests for default-deny overlay masking and PR-gated overlay sync."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGE1_MASK = REPO_ROOT / "portage" / "stage1" / "package.mask" / "overlays"
STAGE3_MASK = REPO_ROOT / "portage" / "stage3" / "package.mask" / "overlays"
STAGE3_UNMASK = (
    REPO_ROOT / "portage" / "stage3" / "package.unmask" / "overlays"
)
SYNC_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "sync.yml"
SYNC_SCRIPT = REPO_ROOT / "bin" / "sync-overlay.sh"

COMMUNITY_OVERLAYS = ("guru", "steam-overlay", "gentoo-zh")
EXPECTED_UNMASKED = {
    "dev-python/icoextract::guru",
    "dev-vcs/fvs2::guru",
    "games-util/bottles::guru",
    "games-util/umu-launcher::guru",
    "media-gfx/vkbasalt-cli::guru",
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
        expected = {f"*/*::{overlay}" for overlay in COMMUNITY_OVERLAYS}
        self.assertEqual(set(_non_comment_lines(STAGE3_MASK)), expected)
        self.assertEqual(set(_non_comment_lines(STAGE1_MASK)), expected)

    def test_stage3_unmask_contains_exact_allowlist(self) -> None:
        atoms = _non_comment_lines(STAGE3_UNMASK)
        self.assertEqual(set(atoms), EXPECTED_UNMASKED)
        atom_re = re.compile(
            r"^[a-z0-9]+-[a-z0-9]+/[A-Za-z0-9_+.-]+::"
            r"(guru|steam-overlay|gentoo-zh)$"
        )
        for atom in atoms:
            self.assertRegex(atom, atom_re)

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

    def test_script_syntax_and_line_lengths(self) -> None:
        subprocess.run(
            ["bash", "-n", str(SYNC_SCRIPT)],
            check=True,
            capture_output=True,
            text=True,
        )
        checked_files = (
            STAGE1_MASK,
            STAGE3_MASK,
            STAGE3_UNMASK,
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

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.upstream_bare = self.root / "upstream.git"
        self.fork_bare = self.root / "fork.git"
        self.work = self.root / "work"
        self.bin_dir = self.root / "bin"
        self.gh_log = self.root / "gh_calls.jsonl"
        self.gh_state = self.root / "gh_state.json"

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

    def _run_sync(self, overlay: str = "guru") -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env['PATH']}"
        env["MOCK_GH_LOG"] = str(self.gh_log)
        env["MOCK_GH_STATE"] = str(self.gh_state)
        return subprocess.run(
            [
                str(SYNC_SCRIPT),
                "--branch",
                "master",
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
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )

    def _gh_calls(self) -> list[list[str]]:
        if not self.gh_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.gh_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_up_to_date_is_noop(self) -> None:
        res = self._run_sync("guru")
        self.assertIn("already up to date", res.stdout)
        self.assertEqual(self._gh_calls(), [])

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


if __name__ == "__main__":
    unittest.main()
