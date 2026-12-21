#!/usr/bin/env python3
"""Unit tests for host-verified Ansible checkout and sanitized chroot runs."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        REPO_ROOT,
        bash_prelude,
        generate_gpg_keypair,
        kill_gpg,
        run_bash,
        write_mock_executable,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
        generate_gpg_keypair,
        kill_gpg,
        run_bash,
        write_mock_executable,
    )

SENSITIVE_ENV_VARS = {
    "SIGNING_KEY": "CANARY_SIGNING_KEY_001",
    "SECUREBOOT_KEY": "CANARY_SECUREBOOT_KEY_002",
    "S3_SECRET_ACCESS_KEY": "CANARY_S3_SECRET_003",
    "S3_RO_SECRET_ACCESS_KEY": "CANARY_S3_RO_SECRET_004",
    "STORAGETO_KEY": "CANARY_STORAGETO_KEY_005",
    "PASSWORD": "CANARY_USER_PASSWORD_006",
    "IMAGE_SSH_PUBLIC_KEY": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICanary",
}


def _create_git_repo(
    repo_dir: Path,
    sign_key: tuple[str, Path] | None = None,
) -> None:
    """Create a local git repository with either an unsigned or signed HEAD."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "author@example.test",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "author@example.test",
    }
    if sign_key is not None:
        env["GNUPGHOME"] = str(sign_key[1])
    else:
        env.pop("GNUPGHOME", None)

    subprocess.run(
        ["git", "-C", str(repo_dir), "init", "--quiet"],
        check=True,
        env=env,
    )
    (repo_dir / "local.yml").write_text(
        "---\n- hosts: localhost\n  tasks: []\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", "local.yml"],
        check=True,
        env=env,
    )
    commit_cmd = [
        "git",
        "-C",
        str(repo_dir),
        "commit",
        "--quiet",
        "--message",
        "test commit",
    ]
    if sign_key is not None:
        commit_cmd.append(f"--gpg-sign={sign_key[0]}")
    else:
        commit_cmd.append("--no-gpg-sign")
    subprocess.run(commit_cmd, check=True, env=env)


class TestVerifiedAnsibleExecution(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._cls_tmp = Path(tempfile.mkdtemp(prefix="ansible-verify-cls-"))
        cls.trusted_home = cls._cls_tmp / "trusted"
        cls.untrusted_home = cls._cls_tmp / "untrusted"
        cls.trusted_fpr, cls.trusted_pub, _ = generate_gpg_keypair(
            cls.trusted_home, "Trusted Repo Signer <trusted@example.test>"
        )
        cls.untrusted_fpr, cls.untrusted_pub, _ = generate_gpg_keypair(
            cls.untrusted_home, "Untrusted Signer <untrusted@example.test>"
        )

    @classmethod
    def tearDownClass(cls) -> None:
        for d in (cls.trusted_home, cls.untrusted_home):
            kill_gpg(d)
        shutil.rmtree(cls._cls_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ansible-verify-test-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.target_root = self.tmp / "target-rootfs"
        (self.target_root / "var" / "tmp").mkdir(parents=True)
        (self.target_root / "root").mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock(self, name: str, body: str) -> Path:
        return write_mock_executable(self.mock_bin, name, body)

    def _run_bash(
        self,
        script: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(SENSITIVE_ENV_VARS)
        if extra_env:
            env.update(extra_env)
        return run_bash(
            script,
            strict=False,
            mock_bin=self.mock_bin,
            fake_home=self.fake_home,
            tmpdir=self.tmp,
            strip_gnupghome=True,
            extra_env=env,
        )

    def test_rejects_unsigned_commit_before_invoking_ansible(self) -> None:
        repo_dir = self.tmp / "unsigned-repo"
        _create_git_repo(repo_dir, sign_key=None)
        chroot_marker = self.tmp / "chroot-invoked"

        script = f"""
{bash_prelude(strict=True, ifs=True)}
chroot_run() {{ touch "{chroot_marker}"; }}
managed_mount() {{ touch "{chroot_marker}"; }}
run_verified_ansible "{self.target_root}" "file://{repo_dir}" \
    "{self.trusted_pub}"
"""
        res = self._run_bash(script)
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(
            chroot_marker.exists(),
            msg="Ansible or mount must never run for an unsigned commit",
        )
        self.assertEqual(list(self.tmp.glob("fluffy-ansible-repo.*")), [])
        self.assertEqual(list(self.tmp.glob("fluffy-gpg-verify.*")), [])
        self.assertEqual(
            list((self.target_root / "var" / "tmp").glob("fluffy-ansible-*")),
            [],
        )

    def test_rejects_untrusted_key_even_when_in_ambient_gnupghome(
        self,
    ) -> None:
        repo_dir = self.tmp / "untrusted-repo"
        _create_git_repo(
            repo_dir, sign_key=(self.untrusted_fpr, self.untrusted_home)
        )
        chroot_marker = self.tmp / "chroot-invoked"

        # Test against both the test trusted key and the real bundled repo.asc.
        for key_path in (self.trusted_pub, REPO_ROOT / "keys" / "repo.asc"):
            with self.subTest(key_path=key_path):
                script = f"""
{bash_prelude(strict=True, ifs=True)}
chroot_run() {{ touch "{chroot_marker}"; }}
managed_mount() {{ touch "{chroot_marker}"; }}
run_verified_ansible "{self.target_root}" "file://{repo_dir}" "{key_path}"
"""
                res = self._run_bash(
                    script,
                    extra_env={"GNUPGHOME": str(self.untrusted_home)},
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertFalse(chroot_marker.exists())
                self.assertEqual(
                    list(self.tmp.glob("fluffy-ansible-repo.*")), []
                )
                self.assertEqual(
                    list(self.tmp.glob("fluffy-gpg-verify.*")), []
                )

    def test_verified_commit_runs_sanitized_ansible_and_cleans_up(
        self,
    ) -> None:
        repo_dir = self.tmp / "signed-repo"
        _create_git_repo(
            repo_dir, sign_key=(self.trusted_fpr, self.trusted_home)
        )

        mount_log = self.tmp / "mount.log"
        unmount_log = self.tmp / "unmount.log"
        captured_env_file = self.tmp / "ansible.env"
        captured_cmd_file = self.tmp / "ansible.cmd"

        self._write_mock(
            "unshare",
            f"""
cmd="${{@: -1}}"
printf '%s\\n' "${{cmd}}" > "{captured_cmd_file}"
env > "{captured_env_file}"
# Simulate ansible-pull leaving behind /root/.ansible inside target_root
mkdir -p "{self.target_root}/root/.ansible/pull"
touch "{self.target_root}/root/.ansible/pull/canary"
""",
        )

        script = f"""
{bash_prelude(strict=True, ifs=True)}
prepare_chroot_filesystem() {{ :; }}
kill_chroot_processes() {{ :; }}
managed_mount() {{
    printf '%s\\n' "$*" > "{mount_log}"
    local src="${{@: -2:1}}"
    local dst="${{@: -1}}"
    cp -a "${{src}}/." "${{dst}}/"
}}
managed_unmount_all() {{
    printf '%s\\n' "$*" > "{unmount_log}"
}}
unset CHROOT_TIMEOUT
run_verified_ansible "{self.target_root}" "file://{repo_dir}" \
    "{self.trusted_pub}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        # Verify read-only bind mount was requested and unmounted.
        mount_args = mount_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            mount_args[:4],
            ["_active_ansible_mounts", "--bind", "--options", "ro"],
        )
        self.assertIn(
            "_active_ansible_mounts", unmount_log.read_text(encoding="utf-8")
        )

        # Verify ansible-pull points at local verified checkout with --purge.
        ansible_cmd = captured_cmd_file.read_text(encoding="utf-8").strip()
        self.assertIn("ansible-pull", ansible_cmd)
        self.assertIn("--purge", ansible_cmd)
        self.assertIn("--url='file:///var/tmp/fluffy-ansible-src.", ansible_cmd)
        self.assertIn("--directory='/var/tmp/fluffy-ansible-pull.", ansible_cmd)
        self.assertNotIn("https://", ansible_cmd)

        # Verify CI secrets and PASSWORD are stripped from Ansible environment.
        env_text = captured_env_file.read_text(encoding="utf-8")
        env_keys = {
            line.split("=", 1)[0]
            for line in env_text.splitlines()
            if "=" in line
        }
        for key, canary in SENSITIVE_ENV_VARS.items():
            self.assertNotIn(key, env_keys)
            self.assertNotIn(canary, env_text)

        # Verify no temporary checkouts, GPG keyrings, or /root/.ansible remain.
        self.assertEqual(list(self.tmp.glob("fluffy-ansible-repo.*")), [])
        self.assertEqual(list(self.tmp.glob("fluffy-gpg-verify.*")), [])
        self.assertEqual(
            list((self.target_root / "var" / "tmp").glob("fluffy-ansible-*")),
            [],
        )
        self.assertFalse((self.target_root / "root" / ".ansible").exists())

        # Verify /var/lib/ansible/potential-memory is seeded at verified HEAD.
        seeded_dir = (
            self.target_root / "var" / "lib" / "ansible" / "potential-memory"
        )
        self.assertTrue(seeded_dir.is_dir())
        expected_head = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        seeded_head = subprocess.run(
            ["git", "-C", str(seeded_dir), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(seeded_head, expected_head)

    def test_cleans_up_when_ansible_fails(self) -> None:
        repo_dir = self.tmp / "signed-fail-repo"
        _create_git_repo(
            repo_dir, sign_key=(self.trusted_fpr, self.trusted_home)
        )
        unmount_log = self.tmp / "unmount-fail.log"

        self._write_mock(
            "unshare",
            f"""
mkdir -p "{self.target_root}/root/.ansible"
exit 42
""",
        )

        script = f"""
{bash_prelude(strict=True, ifs=True)}
prepare_chroot_filesystem() {{ :; }}
kill_chroot_processes() {{ :; }}
managed_mount() {{ :; }}
managed_unmount_all() {{
    printf '%s\\n' "$*" > "{unmount_log}"
}}
unset CHROOT_TIMEOUT
run_verified_ansible "{self.target_root}" "file://{repo_dir}" \
    "{self.trusted_pub}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 42)
        self.assertIn(
            "_active_ansible_mounts",
            unmount_log.read_text(encoding="utf-8"),
        )
        self.assertEqual(list(self.tmp.glob("fluffy-ansible-repo.*")), [])
        self.assertEqual(
            list((self.target_root / "var" / "tmp").glob("fluffy-ansible-*")),
            [],
        )
        self.assertFalse((self.target_root / "root" / ".ansible").exists())
        seeded_dir = (
            self.target_root / "var" / "lib" / "ansible" / "potential-memory"
        )
        self.assertFalse(seeded_dir.exists())

    def test_all_four_scripts_use_run_verified_ansible(self) -> None:
        direct_scripts = (
            "bin/build-ps4.sh",
            "bin/install.sh",
        )
        for rel_path in direct_scripts:
            with self.subTest(script=rel_path):
                content = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
                self.assertIn("run_verified_ansible", content)
                self.assertNotIn("ansible-pull --url=", content)

        for cloud_script in ("bin/build-gce.sh", "bin/build-oci.sh"):
            with self.subTest(script=cloud_script):
                content = (REPO_ROOT / cloud_script).read_text(
                    encoding="utf-8"
                )
                self.assertIn("build_cloud_disk_image", content)
                self.assertNotIn("ansible-pull --url=", content)

        images_sh = (
            REPO_ROOT / "lib" / "build" / "cloud-image.sh"
        ).read_text(encoding="utf-8")
        helper_start = images_sh.index("build_cloud_disk_image() {")
        helper_end = images_sh.index("\n}\n", helper_start)
        helper_body = images_sh[helper_start:helper_end]
        user_start = images_sh.index("_cloud_image_configure_user() {")
        user_end = images_sh.index("\n}\n", user_start)
        user_body = images_sh[user_start:user_end]
        self.assertNotIn("ansible-pull --url=", images_sh)
        self.assertIn('--env "IMAGE_SSH_PUBLIC_KEY=', user_body)
        self.assertLess(
            helper_body.index("run_verified_ansible"),
            helper_body.index("_cloud_image_configure_user"),
        )

    def test_retries_transient_git_clone_and_cleans_partial_files(
        self,
    ) -> None:
        repo_dir = self.tmp / "signed-repo"
        _create_git_repo(
            repo_dir, sign_key=(self.trusted_fpr, self.trusted_home)
        )
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        git_log = self.tmp / "git.log"
        state_file = self.tmp / "clone_failed"
        self._write_mock(
            "git",
            f"""
printf '%s\\n' "$*" >> "{git_log}"
subcmd=""
args=("$@")
i=0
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
if [[ "${{subcmd}}" == "clone" && ! -f "{state_file}" ]]; then
    : > "{state_file}"
    target="${{args[${{#args[@]}}-1]}}"
    mkdir --parents "${{target}}/.git"
    printf 'partial\\n' > "${{target}}/partial.txt"
    exit 128
fi
exec "{real_git}" "$@"
""",
        )

        script = f"""
{bash_prelude(strict=True, ifs=True)}
export GIT_RETRY_MAX_ATTEMPTS=3
export GIT_RETRY_DELAY=0
export GIT_HTTP_LOW_SPEED_LIMIT=1500
export GIT_HTTP_LOW_SPEED_TIME=30
chroot_managed_mount() {{ :; }}
chroot_run() {{ :; }}
managed_unmount_all() {{ :; }}
run_verified_ansible "{self.target_root}" "file://{repo_dir}" \\
    "{self.trusted_pub}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("attempt 1/3", res.stderr)
        seed_dir = (
            self.target_root / "var" / "lib" / "ansible" / "potential-memory"
        )
        self.assertTrue((seed_dir / "local.yml").is_file())
        self.assertFalse((seed_dir / "partial.txt").exists())

        clone_lines = [
            line
            for line in git_log.read_text(encoding="utf-8").splitlines()
            if " clone " in line
        ]
        self.assertEqual(len(clone_lines), 2, msg=clone_lines)
        for line in clone_lines:
            self.assertIn("-c http.lowSpeedLimit=1500", line)
            self.assertIn("-c http.lowSpeedTime=30", line)

    def test_ansible_validate_inputs_and_seed_checkout_helpers(self) -> None:
        host_repo = self.tmp / "seed-src"
        host_repo.mkdir()
        (host_repo / "local.yml").write_text("---\n", encoding="utf-8")

        script = f"""
{bash_prelude(strict=True, ifs=True)}
! _ansible_validate_inputs "{self.tmp}/missing" "https://example.test/r" \\
    "{self.trusted_pub}"
! _ansible_validate_inputs "{self.target_root}" "" "{self.trusted_pub}"
! _ansible_validate_inputs "{self.target_root}" "https://example.test/r" \\
    "{self.tmp}/missing.asc"
_ansible_validate_inputs "{self.target_root}" "https://example.test/r" \\
    "{self.trusted_pub}"

_ansible_seed_checkout "{self.target_root}" "{host_repo}"
[[ -f "{self.target_root}/var/lib/ansible/potential-memory/local.yml" ]]

chroot_chmod() {{ return 1; }}
! _ansible_seed_checkout "{self.target_root}" "{host_repo}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn(
            "run_verified_ansible requires an existing target_root directory",
            res.stderr,
        )
        self.assertIn(
            "run_verified_ansible requires an Ansible repository URL",
            res.stderr,
        )
        self.assertIn("Verification key file not found:", res.stderr)
        self.assertIn("Failed to seed Ansible checkout at", res.stderr)

    def test_ansible_cleanup_warns_on_early_exit_failure_and_retains_mount(
        self,
    ) -> None:
        mount_dir = self.target_root / "var" / "tmp" / "fluffy-ansible-src.test"
        pull_dir = self.target_root / "var" / "tmp" / "fluffy-ansible-pull.test"
        host_repo = self.tmp / "fluffy-ansible-repo.test"
        mount_dir.mkdir(parents=True)
        pull_dir.mkdir(parents=True)
        host_repo.mkdir()

        script = f"""
{bash_prelude(strict=True, ifs=True)}
# Direct _ansible_cleanup with unmount_rc=32 retains mount_dir tracked.
register_temp_path "{mount_dir}"
register_temp_path "{pull_dir}"
register_temp_path "{host_repo}"
_ansible_cleanup "{self.target_root}" "{host_repo}" "{mount_dir}" \\
    "{pull_dir}" 32
printf 'AFTER_DIRECT_TRACKED=%s\\n' "${{_active_temp_paths[*]}}"
[[ -d "{mount_dir}" ]]
[[ ! -e "{pull_dir}" ]]
[[ ! -e "{host_repo}" ]]
unregister_temp_path "{mount_dir}"

# Early-exit path in run_verified_ansible logs warning if host_repo_dir
# removal fails.
git_network_retry() {{ return 1; }}
force_remove() {{ return 1; }}
rc=0
run_verified_ansible "{self.target_root}" "https://example.test/repo.git" \\
    "{self.trusted_pub}" || rc="${{?}}"
printf 'EARLY_RC=%s\\n' "${{rc}}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn(f"AFTER_DIRECT_TRACKED={mount_dir}", res.stdout)
        self.assertIn("EARLY_RC=1", res.stdout)
        self.assertIn("Failed to remove Ansible repo directory", res.stderr)


if __name__ == "__main__":
    unittest.main()
