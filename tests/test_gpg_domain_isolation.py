#!/usr/bin/env python3
"""Tests for per-domain GPG keyring isolation and VALIDSIG pinning."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ACTION_YML = (
    REPO_ROOT / ".github" / "actions" / "run-resumable-attempt" / "action.yml"
)


def _generate_keypair(
    gnupg_dir: Path,
    uid: str,
    with_signing_subkey: bool = False,
) -> tuple[str, Path]:
    """Generate a test GPG keypair in gnupg_dir and export its public key."""
    gnupg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = os.environ.copy()
    env["GNUPGHOME"] = str(gnupg_dir)
    if with_signing_subkey:
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--passphrase",
                "",
                "--quick-generate-key",
                uid,
                "ed25519",
                "cert",
                "never",
            ],
            check=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    else:
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--passphrase",
                "",
                "--quick-generate-key",
                uid,
                "default",
                "default",
                "never",
            ],
            check=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    colons = subprocess.run(
        ["gpg", "--batch", "--list-keys", "--with-colons"],
        check=True,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout
    fpr = ""
    for line in colons.splitlines():
        if line.startswith("fpr:"):
            fpr = line.split(":")[9]
            break
    if not fpr:
        raise AssertionError("Failed to extract primary fingerprint")

    if with_signing_subkey:
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--passphrase",
                "",
                "--quick-add-key",
                fpr,
                "ed25519",
                "sign",
                "never",
            ],
            check=True,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    pub_file = gnupg_dir.parent / f"{gnupg_dir.name}.asc"
    pub_armored = subprocess.run(
        ["gpg", "--armor", "--batch", "--export", fpr],
        check=True,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout
    pub_file.write_text(pub_armored, encoding="utf-8")
    return fpr, pub_file


def _kill_gpg(gnupg_dir: Path) -> None:
    subprocess.run(
        ["gpgconf", "--homedir", str(gnupg_dir), "--kill", "all"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class TestGpgDomainIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._cls_tmp = Path(tempfile.mkdtemp(prefix="gpg-dom-cls-"))
        cls.domain_a_home = cls._cls_tmp / "domain-a"
        cls.domain_b_home = cls._cls_tmp / "domain-b"
        cls.ambient_home = cls._cls_tmp / "ambient"

        cls.fpr_a, cls.pub_a = _generate_keypair(
            cls.domain_a_home,
            "Domain A Signer <a@example.test>",
            with_signing_subkey=True,
        )
        cls.fpr_b, cls.pub_b = _generate_keypair(
            cls.domain_b_home,
            "Domain B Signer <b@example.test>",
            with_signing_subkey=False,
        )
        cls.fpr_ambient, cls.pub_ambient = _generate_keypair(
            cls.ambient_home,
            "Ambient Non-Signing Key <ambient@example.test>",
            with_signing_subkey=False,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        for d in (cls.domain_a_home, cls.domain_b_home, cls.ambient_home):
            _kill_gpg(d)
        shutil.rmtree(cls._cls_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gpg-dom-test-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bash(
        self,
        script: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["TMPDIR"] = str(self.tmp)
        env.pop("GNUPGHOME", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def test_ambient_key_cannot_bypass_verify_file(self) -> None:
        test_file = self.tmp / "stage3.tar.zst"
        test_sig = self.tmp / "stage3.tar.zst.sig"
        test_file.write_text("INERT_STAGE3_CANARY\n", encoding="utf-8")

        env = os.environ.copy()
        env["GNUPGHOME"] = str(self.ambient_home)
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--detach-sign",
                "--local-user",
                self.fpr_ambient,
                "--output",
                str(test_sig),
                "--quiet",
                "--yes",
                str(test_file),
            ],
            check=True,
            env=env,
        )

        # Even with GNUPGHOME pointing at the ambient keyring containing the
        # signer key, verify_file must reject it against keys/signing.asc.
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
verify_file "{test_sig}" "{test_file}" "{REPO_ROOT}/keys/signing.asc"
"""
        res = self._run_bash(
            script, extra_env={"GNUPGHOME": str(self.ambient_home)}
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse((self.fake_home / ".gnupg").exists())

    def test_verify_file_domain_match_and_cross_domain_rejection(self) -> None:
        payload = self.tmp / "artifact.bin"
        payload.write_text("artifact-bytes\n", encoding="utf-8")
        sig_a = self.tmp / "artifact-a.sig"

        env_a = os.environ.copy()
        env_a["GNUPGHOME"] = str(self.domain_a_home)
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--detach-sign",
                "--local-user",
                self.fpr_a,
                "--output",
                str(sig_a),
                "--yes",
                str(payload),
            ],
            check=True,
            env=env_a,
        )

        # Valid domain-matched signature (with signing subkey) succeeds.
        ok_res = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
verify_file "{sig_a}" "{payload}" "{self.pub_a}"
"""
        )
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)

        # Cross-domain key file rejects the valid signature from domain A.
        bad_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
verify_file "{sig_a}" "{payload}" "{self.pub_b}"
"""
        )
        self.assertNotEqual(bad_res.returncode, 0)

        # Missing 3rd argument fails closed.
        missing_arg_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
verify_file "{sig_a}" "{payload}"
"""
        )
        self.assertNotEqual(missing_arg_res.returncode, 0)
        self.assertFalse((self.fake_home / ".gnupg").exists())
        self.assertEqual(list(self.tmp.glob("fluffy-gpg-verify.*")), [])

    def test_verify_clearsigned_text_pins_domain_key(self) -> None:
        plain = self.tmp / "latest.txt"
        plain.write_text(
            "20260101T000000Z/stage3-amd64-systemd-20260101T000000Z.tar.xz 9\n",
            encoding="utf-8",
        )
        signed_a = self.tmp / "latest-a.txt"
        env_a = os.environ.copy()
        env_a["GNUPGHOME"] = str(self.domain_a_home)
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--clearsign",
                "--local-user",
                self.fpr_a,
                "--output",
                str(signed_a),
                "--yes",
                str(plain),
            ],
            check=True,
            env=env_a,
        )

        ok_res = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
verify_clearsigned_text "{self.pub_a}" < "{signed_a}"
"""
        )
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)
        self.assertIn(
            "stage3-amd64-systemd-20260101T000000Z.tar.xz", ok_res.stdout
        )

        bad_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
verify_clearsigned_text "{self.pub_b}" < "{signed_a}"
""",
            extra_env={"GNUPGHOME": str(self.domain_a_home)},
        )
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertFalse((self.fake_home / ".gnupg").exists())

    def test_verify_git_commit_and_download_repos_pin_per_repo_key(
        self,
    ) -> None:
        repo_a = self.tmp / "repo-a"
        repo_a.mkdir()
        git_env = {
            **os.environ,
            "GNUPGHOME": str(self.domain_a_home),
            "GIT_AUTHOR_NAME": "Domain A",
            "GIT_AUTHOR_EMAIL": "a@example.test",
            "GIT_COMMITTER_NAME": "Domain A",
            "GIT_COMMITTER_EMAIL": "a@example.test",
        }
        subprocess.run(
            ["git", "-C", str(repo_a), "init", "--quiet"],
            check=True,
            env=git_env,
        )
        (repo_a / "README").write_text("signed\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(repo_a), "add", "README"],
            check=True,
            env=git_env,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_a),
                "commit",
                "--quiet",
                f"--gpg-sign={self.fpr_a}",
                "--message",
                "signed commit",
            ],
            check=True,
            env=git_env,
        )

        # Matching key succeeds.
        ok_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
verify_git_commit "{repo_a}" "HEAD" "{self.pub_a}"
"""
        )
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)

        # Wrong key fails even if ambient GNUPGHOME has domain A's key.
        bad_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
verify_git_commit "{repo_a}" "HEAD" "{self.pub_b}"
""",
            extra_env={"GNUPGHOME": str(self.domain_a_home)},
        )
        self.assertNotEqual(bad_res.returncode, 0)

        # download_ebuild_repositories fails closed if key file spec is omitted.
        missing_spec_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
_repo_entries=("repo-a file://{repo_a}")
_ebuild_repositories_loaded=1
_sync_ebuild_repository() {{ :; }}
download_ebuild_repositories
"""
        )
        self.assertNotEqual(missing_spec_res.returncode, 0)
        self.assertIn(
            "must specify a key file or 'no-verify'", missing_spec_res.stderr
        )

    def test_verify_git_commit_passes_safe_directory_and_pins_key(
        self,
    ) -> None:
        repo_a = self.tmp / "repo-safe-dir"
        repo_a.mkdir()
        git_env = {
            **os.environ,
            "GNUPGHOME": str(self.domain_a_home),
            "GIT_AUTHOR_NAME": "Domain A",
            "GIT_AUTHOR_EMAIL": "a@example.test",
            "GIT_COMMITTER_NAME": "Domain A",
            "GIT_COMMITTER_EMAIL": "a@example.test",
        }
        subprocess.run(
            ["git", "-C", str(repo_a), "init", "--quiet"],
            check=True,
            env=git_env,
        )
        (repo_a / "README").write_text("signed\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(repo_a), "add", "README"],
            check=True,
            env=git_env,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_a),
                "commit",
                "--quiet",
                f"--gpg-sign={self.fpr_a}",
                "--message",
                "signed commit",
            ],
            check=True,
            env=git_env,
        )

        git_log = self.tmp / "git_args.log"
        ok_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
git() {{
    printf "%s\\n" "$*" >> "{git_log}"
    command git "${{@}}"
}}
verify_git_commit "{repo_a}" "HEAD" "{self.pub_a}"
"""
        )
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)
        logged = git_log.read_text(encoding="utf-8")
        self.assertIn(f"-c safe.directory={repo_a}", logged)
        self.assertIn("verify-commit --raw HEAD", logged)

        # Wrong key must still fail even with safe.directory passed.
        bad_res = self._run_bash(
            f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
verify_git_commit "{repo_a}" "HEAD" "{self.pub_b}"
"""
        )
        self.assertNotEqual(bad_res.returncode, 0)

        # Verify as root against a 250:250-owned repository when sudo works.
        can_root = os.geteuid() == 0 or (
            subprocess.run(
                ["sudo", "-n", "true"],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        if not can_root:
            return

        prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
        subprocess.run(
            [*prefix, "chown", "--recursive", "250:250", str(repo_a)],
            check=True,
        )
        try:
            root_ok = subprocess.run(
                [
                    *prefix,
                    "bash",
                    "-euo",
                    "pipefail",
                    "-c",
                    f'source "{REPO_ROOT}/lib/common.sh"\n'
                    f'verify_git_commit "{repo_a}" "HEAD" "{self.pub_a}"',
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(root_ok.returncode, 0, msg=root_ok.stderr)

            root_bad = subprocess.run(
                [
                    *prefix,
                    "bash",
                    "-euo",
                    "pipefail",
                    "-c",
                    f'source "{REPO_ROOT}/lib/common.sh"\n'
                    f'verify_git_commit "{repo_a}" "HEAD" "{self.pub_b}"',
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(root_bad.returncode, 0)
        finally:
            uid_gid = f"{os.getuid()}:{os.getgid()}"
            subprocess.run(
                [*prefix, "chown", "--recursive", uid_gid, str(repo_a)],
                check=False,
            )

    def test_bundled_keys_pruned_and_config_scoped(self) -> None:
        gnupg_dir = self.tmp / "inspect-gnupg"
        gnupg_dir.mkdir(mode=0o700)
        try:
            gentoo_keys = subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--homedir",
                    str(gnupg_dir),
                    "--show-keys",
                    "--with-colons",
                    str(REPO_ROOT / "keys" / "gentoo-release.asc"),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ).stdout
            self.assertNotIn(
                "D99EAC7379A850BCE47DA5F29E6438C817072058", gentoo_keys
            )

            github_keys = subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--homedir",
                    str(gnupg_dir),
                    "--show-keys",
                    "--with-colons",
                    str(REPO_ROOT / "keys" / "github.asc"),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ).stdout
            self.assertIn(
                "968479A1AFF927E37D1A566BB5690EEEBB952194", github_keys
            )
            self.assertNotIn(
                "5DE3E0509C47EA3CF04A42D34AEE18F83AFDEB23", github_keys
            )
        finally:
            _kill_gpg(gnupg_dir)

        env_text = (REPO_ROOT / "config" / "env").read_text(encoding="utf-8")
        self.assertIn(
            "gentoo https://github.com/compact-orb/gentoo-mirror.git "
            "gentoo-release.asc",
            env_text,
        )
        self.assertIn(
            "automatic-journey "
            "https://github.com/compact-orb/automatic-journey.git repo.asc",
            env_text,
        )
        self.assertNotIn("github.asc", env_text)

        action_text = ACTION_YML.read_text(encoding="utf-8")
        self.assertNotIn("import_bundled_keys", action_text)
        self.assertIn('"${SIGNING_PUBLIC_KEY_FILE}"', action_text)

    def _prepare_mock_github_workdir(self) -> Path:
        """Create an isolated WORK_DIR whose keys/github.asc is self.pub_b."""
        work_dir = self.tmp / "mock-work"
        lib_dir = work_dir / "lib"
        keys_dir = work_dir / "keys"
        lib_dir.mkdir(parents=True)
        keys_dir.mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "lib" / "common.sh", lib_dir / "common.sh")
        os.symlink(REPO_ROOT / "config", work_dir / "config")
        shutil.copy2(self.pub_b, keys_dir / "github.asc")
        return lib_dir / "common.sh"

    def _make_signed_repo(
        self,
        name: str,
        gnupg_home: Path | None,
        fpr: str | None,
    ) -> Path:
        repo = self.tmp / name
        repo.mkdir()
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test Signer",
            "GIT_AUTHOR_EMAIL": "signer@example.test",
            "GIT_COMMITTER_NAME": "Test Signer",
            "GIT_COMMITTER_EMAIL": "signer@example.test",
        }
        if gnupg_home is not None:
            git_env["GNUPGHOME"] = str(gnupg_home)
        subprocess.run(
            ["git", "-C", str(repo), "init", "--quiet"],
            check=True,
            env=git_env,
        )
        (repo / "README").write_text("content\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(repo), "add", "README"],
            check=True,
            env=git_env,
        )
        commit_cmd = [
            "git",
            "-C",
            str(repo),
            "commit",
            "--quiet",
            "--message",
            "test commit",
        ]
        if fpr is not None:
            commit_cmd.append(f"--gpg-sign={fpr}")
        else:
            commit_cmd.append("--no-gpg-sign")
        subprocess.run(commit_cmd, check=True, env=git_env)
        return repo

    def test_verify_git_commit_github_webflow_scoped_to_github_https(
        self,
    ) -> None:
        common_sh = self._prepare_mock_github_workdir()
        repo_gh = self._make_signed_repo(
            "repo-gh", self.domain_b_home, self.fpr_b
        )
        gh_url = "https://github.com/compact-orb/automatic-journey.git"

        # Accepted when explicit repo_url is https://github.com/<owner>/<repo>.
        ok_explicit = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{common_sh}"
verify_git_commit "{repo_gh}" "HEAD" "{self.pub_a}" "{gh_url}"
"""
        )
        self.assertEqual(ok_explicit.returncode, 0, msg=ok_explicit.stderr)

        # Rejected when no origin remote and no repo_url argument are provided.
        no_url = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{common_sh}"
verify_git_commit "{repo_gh}" "HEAD" "{self.pub_a}"
"""
        )
        self.assertNotEqual(no_url.returncode, 0)

        # Accepted when origin remote URL is https://github.com/<owner>/<repo>.
        subprocess.run(
            ["git", "-C", str(repo_gh), "remote", "add", "origin", gh_url],
            check=True,
        )
        ok_origin = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{common_sh}"
verify_git_commit "{repo_gh}" "HEAD" "{self.pub_a}"
"""
        )
        self.assertEqual(ok_origin.returncode, 0, msg=ok_origin.stderr)

        # Rejected for non-GitHub, non-HTTPS, and spoofed URLs (both explicit
        # 4th argument overriding a GitHub origin and via origin remote).
        rejected_urls = [
            "https://gitlab.com/compact-orb/automatic-journey.git",
            "file:///tmp/automatic-journey.git",
            "http://github.com/compact-orb/automatic-journey.git",
            "git@github.com:compact-orb/automatic-journey.git",
            "ssh://git@github.com/compact-orb/automatic-journey.git",
            "https://github.com.evil.example/compact-orb/repo.git",
            "https://github.com@evil.example/compact-orb/repo.git",
            "https://evil.example/https://github.com/compact-orb/repo.git",
            "https://github.com/",
        ]
        for bad_url in rejected_urls:
            with self.subTest(explicit_url=bad_url):
                res = self._run_bash(
                    f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{common_sh}"
verify_git_commit "{repo_gh}" "HEAD" "{self.pub_a}" "{bad_url}"
"""
                )
                self.assertNotEqual(
                    res.returncode,
                    0,
                    msg=f"Expected rejection for explicit URL {bad_url}",
                )

            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_gh),
                    "remote",
                    "set-url",
                    "origin",
                    bad_url,
                ],
                check=True,
            )
            with self.subTest(origin_url=bad_url):
                res = self._run_bash(
                    f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{common_sh}"
verify_git_commit "{repo_gh}" "HEAD" "{self.pub_a}"
"""
                )
                self.assertNotEqual(
                    res.returncode,
                    0,
                    msg=f"Expected rejection for origin URL {bad_url}",
                )

        # Untrusted third-party key is still rejected on https://github.com/.
        repo_untrusted = self._make_signed_repo(
            "repo-untrusted", self.ambient_home, self.fpr_ambient
        )
        untrusted_res = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{common_sh}"
verify_git_commit "{repo_untrusted}" "HEAD" "{self.pub_a}" "{gh_url}"
"""
        )
        self.assertNotEqual(untrusted_res.returncode, 0)

    def test_verify_git_commit_surfaces_failure_diagnostics(self) -> None:
        repo_signed = self._make_signed_repo(
            "repo-diag-signed", self.domain_a_home, self.fpr_a
        )

        # Untrusted key failure surfaces GPG status lines and signing key ID.
        bad_key_res = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
verify_git_commit "{repo_signed}" "HEAD" "{self.pub_b}"
"""
        )
        self.assertNotEqual(bad_key_res.returncode, 0)
        self.assertIn("GPG status: [GNUPG:]", bad_key_res.stderr)
        self.assertIn("NO_PUBKEY", bad_key_res.stderr)
        self.assertIn("ERRSIG", bad_key_res.stderr)

        # VALIDSIG mismatch surfaces VALIDSIG status and primary fingerprint.
        mismatch_res = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
_check_validsig_fingerprint() {{ return 1; }}
verify_git_commit "{repo_signed}" "HEAD" "{self.pub_a}"
"""
        )
        self.assertNotEqual(mismatch_res.returncode, 0)
        self.assertIn("did not match", mismatch_res.stderr)
        self.assertIn("GPG status: [GNUPG:] VALIDSIG", mismatch_res.stderr)
        self.assertIn(self.fpr_a, mismatch_res.stderr)

        # Unsigned commit reports missing GPG signature status.
        repo_unsigned = self._make_signed_repo("repo-diag-unsigned", None, None)
        unsigned_res = self._run_bash(
            f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
verify_git_commit "{repo_unsigned}" "HEAD" "{self.pub_a}"
"""
        )
        self.assertNotEqual(unsigned_res.returncode, 0)
        self.assertIn(
            "No GPG signature status output (commit may be unsigned)",
            unsigned_res.stderr,
        )


if __name__ == "__main__":
    unittest.main()
