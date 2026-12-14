#!/usr/bin/env python3
"""Tests for private key isolation on tmpfs and ephemeral GNUPGHOME."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _generate_test_gpg_key(work_dir: Path) -> tuple[str, str]:
    """Generate an ephemeral RSA test key and return (armored_priv, fpr)."""
    gnupg_dir = work_dir / "gen-gnupg"
    gnupg_dir.mkdir(mode=0o700)
    env = os.environ.copy()
    env["GNUPGHOME"] = str(gnupg_dir)
    batch = (
        "%no-protection\n"
        "Key-Type: RSA\n"
        "Key-Length: 2048\n"
        "Name-Real: Fluffy Test Key\n"
        "Name-Email: test@example.invalid\n"
        "Expire-Date: 0\n"
        "%commit\n"
    )
    subprocess.run(
        ["gpg", "--batch", "--gen-key"],
        check=True,
        env=env,
        input=batch,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    colons = subprocess.run(
        ["gpg", "--list-secret-keys", "--with-colons"],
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
        raise AssertionError("Failed to extract generated test GPG fingerprint")
    armored = subprocess.run(
        ["gpg", "--armor", "--batch", "--export-secret-keys", fpr],
        check=True,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout
    subprocess.run(
        ["gpgconf", "--homedir", str(gnupg_dir), "--kill", "all"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return armored, fpr


class TestKeyIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmp = Path(tempfile.mkdtemp(prefix="key-iso-cls-"))
        cls.signing_key, cls.signing_fpr = _generate_test_gpg_key(
            cls._class_tmp
        )

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls._class_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="key-iso-test-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.fake_target = self.tmp / "target"
        (self.fake_target / "etc" / "portage").mkdir(parents=True)
        (self.fake_target / "etc" / "portage" / "make.conf").write_text(
            "# test make.conf\n", encoding="utf-8"
        )
        self.event_log = self.tmp / "events.log"
        self.gnupg_path_file = self.tmp / "gnupghome.txt"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["TMPDIR"] = str(self.tmp)
        env["SIGNING_KEY"] = self.signing_key
        env["SECUREBOOT_KEY"] = "INERT-TEST-SECUREBOOT-MARKER"
        env["RESUME_ENCRYPTION_KEY"] = "INERT-TEST-RESUME-KEY-MARKER"
        env.pop("GNUPGHOME", None)
        return env

    def test_ephemeral_gnupghome_tmpfs_mounts_and_sync_order(self) -> None:
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

EVENT_LOG="{self.event_log}"
GNUPG_PATH_FILE="{self.gnupg_path_file}"

mount() {{
    local IFS=' '
    printf 'MOUNT: %s\\n' "$*" >> "${{EVENT_LOG}}"
}}
managed_unmount_all() {{
    declare -n _arr="$1"
    printf 'UNMOUNT_ALL: %s (%s)\\n' "$1" "${{#_arr[@]}}" >> "${{EVENT_LOG}}"
    _arr=()
}}
btrfs() {{
    local IFS=' '
    printf 'BTRFS: %s\\n' "$*" >> "${{EVENT_LOG}}"
}}
fstrim() {{
    local IFS=' '
    printf 'FSTRIM: %s\\n' "$*" >> "${{EVENT_LOG}}"
}}
sync() {{
    printf 'SYNC\\n' >> "${{EVENT_LOG}}"
}}
tar() {{
    local out="" arg
    for arg in "$@"; do
        case "${{arg}}" in
            --file=*) out="${{arg#--file=}}" ;;
        esac
    done
    printf 'fake-btrfs-img' > "${{out}}"
}}
s3_rclone() {{ :; }}

install_portage_gpg_key "{self.fake_target}"
printf '%s\\n' "${{GNUPGHOME}}" > "${{GNUPG_PATH_FILE}}"
stat --format='%a' "${{GNUPGHOME}}" >> "${{GNUPG_PATH_FILE}}"
install_secureboot_keys "{self.fake_target}"
publish_resume_stage "{self.fake_target}" \
    "automatic-journey:default/linux/amd64/23.0/systemd" "verify123" "stage3"
"""
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        # Ambient $HOME/.gnupg must have no secret key (and not be created).
        self.assertFalse((self.fake_home / ".gnupg").exists())

        # Ephemeral GNUPGHOME had 0700 mode and was removed on exit.
        gnupg_lines = self.gnupg_path_file.read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(len(gnupg_lines), 2)
        ephemeral_dir = Path(gnupg_lines[0])
        self.assertEqual(gnupg_lines[1], "700")
        self.assertFalse(ephemeral_dir.exists())

        events = self.event_log.read_text(encoding="utf-8").splitlines()
        gpg_dir = f"{self.fake_target}/var/lib/portage/gnupg-sign"
        sb_dir = f"{self.fake_target}/var/lib/portage/secureboot"
        self.assertIn(
            f"MOUNT: --options mode=0700,size=16m --types tmpfs tmpfs "
            f"{gpg_dir}",
            events,
        )
        self.assertIn(
            f"MOUNT: --options mode=0700,size=16m --types tmpfs tmpfs {sb_dir}",
            events,
        )

        # unmount_signing_keys runs before btrfs sync, which precedes fstrim.
        unmount_idx = events.index(
            "UNMOUNT_ALL: _active_signing_key_mounts (2)"
        )
        btrfs_idx = events.index("BTRFS: filesystem sync /mnt/btrfs")
        fstrim_idx = events.index("FSTRIM: /mnt/btrfs")
        self.assertLess(unmount_idx, btrfs_idx)
        self.assertLess(btrfs_idx, fstrim_idx)

        # Key directories were stripped before snapshotting.
        self.assertFalse(Path(gpg_dir).exists())
        self.assertFalse(Path(sb_dir).exists())

    def test_signing_and_verify_use_isolated_ephemeral_gnupghomes(self) -> None:
        sample_file = self.tmp / "payload.bin"
        sample_file.write_text("payload-content\n", encoding="utf-8")
        sig_file = self.tmp / "payload.bin.sig"
        pub_key_file = self.tmp / "signing-pub.asc"

        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

import_signing_key
signing_home="${{GNUPGHOME}}"
printf '%s\\n' "${{signing_home}}" > "{self.gnupg_path_file}"

gpg --armor --batch --export --output "{pub_key_file}"
sign_file "{sample_file}" "{sig_file}"

# verify_file uses its own isolated keyring and succeeds with matching pubkey.
verify_file "{sig_file}" "{sample_file}" "{pub_key_file}"

# verify_file rejects the signature when verified against a different key file.
if verify_file "{sig_file}" "{sample_file}" "{REPO_ROOT}/keys/signing.asc"; then
    exit 1
fi

# Signing GNUPGHOME was not overwritten by verify_file.
[[ "${{GNUPGHOME}}" == "${{signing_home}}" ]]
"""
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertFalse((self.fake_home / ".gnupg").exists())
        ephemeral_dir = Path(
            self.gnupg_path_file.read_text(encoding="utf-8").strip()
        )
        self.assertFalse(ephemeral_dir.exists())

    def test_bootstrap_and_lifecycle_unmount_signing_keys(self) -> None:
        bootstrap = (REPO_ROOT / "bin" / "bootstrap.sh").read_text(
            encoding="utf-8"
        )
        # Every force_remove "${SEED_DIR}" must be preceded by
        # unmount_signing_keys in its block.
        seed_blocks = re.findall(
            r"unmount_repos\n(.*?)force_remove \"\$\{SEED_DIR\}\"",
            bootstrap,
            flags=re.DOTALL,
        )
        self.assertEqual(len(seed_blocks), 3)
        for block in seed_blocks:
            self.assertIn("unmount_signing_keys", block)

        build_sh = (REPO_ROOT / "lib" / "build.sh").read_text(encoding="utf-8")
        for fn_name in ("handle_build_failure", "finish_stage_build"):
            match = re.search(
                rf"^{fn_name}\(\) \{{.*?^\}}",
                build_sh,
                flags=re.MULTILINE | re.DOTALL,
            )
            self.assertIsNotNone(match)
            body = match.group(0)
            self.assertIn("unmount_signing_keys", body)
            self.assertLess(
                body.index("unmount_signing_keys"),
                body.index('force_remove "${stage_dir}"'),
            )

    def test_chroot_run_isolates_host_run_from_ephemeral_gnupghome(
        self,
    ) -> None:
        mock_bin = self.tmp / "bin"
        mock_bin.mkdir()
        mount_log = self.tmp / "mount.log"
        unshare_args = self.tmp / "unshare.args"

        for name, body in (
            ("mount", f'printf "%s\\n" "$*" >> "{mount_log}"'),
            ("mknod", ":"),
            ("unshare", f'printf "%s\\n" "$@" > "{unshare_args}"'),
        ):
            stub = mock_bin / name
            stub.write_text(
                f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

        env = self._base_env()
        env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"

        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
kill_chroot_processes() {{ :; }}
unset CHROOT_TIMEOUT
ensure_ephemeral_gnupghome
printf '%s\\n' "${{GNUPGHOME}}" > "{self.gnupg_path_file}"
chroot_run "{self.fake_target}" "true"
"""
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        ephemeral_dir = Path(
            self.gnupg_path_file.read_text(encoding="utf-8").strip()
        )
        self.assertFalse(ephemeral_dir.exists())
        self.assertFalse(ephemeral_dir.is_relative_to(self.fake_target))

        mounts = (
            mount_log.read_text(encoding="utf-8")
            if mount_log.exists()
            else ""
        )
        self.assertNotIn("--bind /run", mounts)
        self.assertIn(
            "--types tmpfs tmpfs /run",
            unshare_args.read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
