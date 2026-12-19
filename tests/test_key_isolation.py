#!/usr/bin/env python3
"""Tests for private key isolation on tmpfs and ephemeral GNUPGHOME."""

from __future__ import annotations

import os
import re
import shutil
import stat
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
    if [[ "${{out}}" == "-" ]]; then
        printf 'fake-btrfs-img'
    else
        printf 'fake-btrfs-img' > "${{out}}"
    fi
}}
s3_rclone() {{
    if [[ "${{1:-}}" == "rcat" ]]; then
        cat > /dev/null
    fi
}}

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

# sign_file also supports stdin via '-' and produces a verifiable signature.
stdin_sig="{self.tmp}/payload.stdin.sig"
sign_file - "${{stdin_sig}}" < "{sample_file}"
verify_file "${{stdin_sig}}" "{sample_file}" "{pub_key_file}"

# sign_file fails closed when '-' is passed without an explicit sig_file.
if sign_file - < "{sample_file}"; then
    exit 1
fi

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

    def test_streaming_publish_resume_stage_verifies_and_decrypts(
        self,
    ) -> None:
        capture_dir = self.tmp / "captured"
        capture_dir.mkdir()
        pub_key_file = self.tmp / "signing-pub.asc"
        enc_name = (
            "stage3-default-linux-amd64-23.0-systemd-resume-stream1"
            ".img.tar.zst.gpg"
        )
        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

btrfs() {{ :; }}
fstrim() {{ :; }}
sync() {{ :; }}
mount() {{ :; }}
unmount_signing_keys() {{ :; }}
chroot_remove() {{ :; }}
tar() {{
    printf 'streamed-btrfs-payload'
}}
s3_rclone() {{
    if [[ -n "$(find "${{TMPDIR}}" \\( -name '*.img.tar.zst' \\
        -o -name '*.img.tar.zst.gpg' \\))" ]]; then
        printf 'archive materialized on disk\\n' >&2
        return 1
    fi
    if [[ "${{1:-}}" == "rcat" ]]; then
        local obj_name="${{2##*/}}"
        cat > "{capture_dir}/${{obj_name}}"
    fi
}}
s3_rclone_copy_files() {{
    local src_dir="${{1}}"
    shift 2
    local f
    for f in "${{@}}"; do
        cp "${{src_dir}}/${{f}}" "{capture_dir}/${{f}}"
    done
}}

import_signing_key
gpg --armor --batch --export --output "{pub_key_file}"
publish_resume_stage "{self.fake_target}" \\
    "automatic-journey:default/linux/amd64/23.0/systemd" "stream1" "stage3"

verify_file "{capture_dir}/{enc_name}.sig" \\
    "{capture_dir}/{enc_name}" "{pub_key_file}"
decrypted="$(decrypt_resume_file "{capture_dir}/{enc_name}")"
[[ "${{decrypted}}" == "streamed-btrfs-payload" ]]
"""
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue((capture_dir / enc_name).is_file())
        self.assertTrue((capture_dir / f"{enc_name}.sig").is_file())
        self.assertEqual(list(self.tmp.rglob("*.img.tar.zst")), [])

    def test_write_and_sign_stream_produces_verifiable_archive_and_sig(
        self,
    ) -> None:
        work_tmp = self.tmp / "stream-tmp"
        work_tmp.mkdir()
        src_dir = self.tmp / "src"
        src_dir.mkdir()
        (src_dir / "disk.raw").write_bytes(b"gce-raw-image-payload\n" * 1024)
        out_file = self.tmp / "gce-test.tar.gz"
        sig_file = self.tmp / "gce-test.tar.gz.sig"
        pub_key_file = self.tmp / "signing-pub.asc"
        verify_home = self.tmp / "verify-gnupg"
        verify_home.mkdir(mode=0o700)

        script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

import_signing_key
gpg --armor --batch --export --output "{pub_key_file}"

TMPDIR="{work_tmp}" write_and_sign_stream "{out_file}" "{sig_file}" \\
    tar --create --directory="{src_dir}" --file=- \\
    --format=oldgnu --gzip --sparse "disk.raw"

verify_file "{sig_file}" "{out_file}" "{pub_key_file}"

GNUPGHOME="{verify_home}" gpg --batch --import "{pub_key_file}"
GNUPGHOME="{verify_home}" gpg --batch --verify "{sig_file}" "{out_file}"
"""
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue(out_file.is_file())
        self.assertTrue(sig_file.is_file())
        self.assertEqual(list(work_tmp.iterdir()), [])

    def test_write_and_sign_stream_fails_closed_and_cleans_partials(
        self,
    ) -> None:
        work_tmp = self.tmp / "fail-tmp"
        work_tmp.mkdir()
        out_file = self.tmp / "partial.tar.gz"
        sig_file = self.tmp / "partial.tar.gz.sig"

        cases = [
            ("producer", "", "bash -c 'printf partial; exit 7'"),
            ("tee", "tee() { return 1; }", "printf 'payload'"),
            ("sign_file", "sign_file() { return 1; }", "printf 'payload'"),
            (
                "import_key",
                "import_signing_key() { return 1; }",
                "printf 'payload'",
            ),
        ]
        for name, extra_stub, producer_cmd in cases:
            with self.subTest(case=name):
                out_file.unlink(missing_ok=True)
                sig_file.unlink(missing_ok=True)
                script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

import_signing_key() {{ :; }}
sign_file() {{ cat > /dev/null; printf 'sig' > "$2"; }}
{extra_stub}

if TMPDIR="{work_tmp}" write_and_sign_stream "{out_file}" "{sig_file}" \\
    {producer_cmd}; then
    exit 0
fi
exit 42
"""
                result = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    check=False,
                    env=self._base_env(),
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 42, msg=result.stderr)
                self.assertFalse(out_file.exists())
                self.assertFalse(sig_file.exists())
                self.assertEqual(list(work_tmp.iterdir()), [])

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

        lifecycle_sh = (REPO_ROOT / "lib" / "build" / "lifecycle.sh").read_text(
            encoding="utf-8"
        )
        for fn_name in ("handle_build_failure", "finish_stage_build"):
            match = re.search(
                rf"^{fn_name}\(\) \{{.*?^\}}",
                lifecycle_sh,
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
            ("chown", ":"),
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

    def test_stage_make_conf_enables_userpriv_and_keeps_criu_flags(
        self,
    ) -> None:
        criu_disabled = {
            "-cgroup",
            "-ipc-sandbox",
            "-mount-sandbox",
            "-network-sandbox",
            "-pid-sandbox",
            "-sandbox",
            "-usersandbox",
        }
        for stage in ("stage1", "stage3"):
            conf = REPO_ROOT / "portage" / stage / "make.conf"
            with self.subTest(stage=stage):
                text = conf.read_text(encoding="utf-8")
                match = re.search(
                    r'^FEATURES="([^"]*)"$', text, flags=re.MULTILINE
                )
                self.assertIsNotNone(match)
                assert match is not None
                flags = match.group(1).split()
                self.assertEqual(flags, sorted(flags))
                for forbidden in ("-userpriv", "-userfetch", "-usersync"):
                    self.assertNotIn(forbidden, flags)
                for required in criu_disabled:
                    self.assertIn(required, flags)

    def test_configured_stages_isolate_keys_under_userpriv(self) -> None:
        for stage in ("stage1", "stage3"):
            with self.subTest(stage=stage):
                stage_dir = self.tmp / f"verify-{stage}"
                stage_dir.mkdir()
                chown_log = self.tmp / f"chown-{stage}.log"
                script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

chown() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chown_log}"; }}
configure_ebuild_repositories() {{ :; }}
chroot_run() {{ :; }}
mount() {{ :; }}

configure_portage "{stage_dir}" \\
    "automatic-journey:default/linux/amd64/23.0/systemd" "{stage}"
install_portage_gpg_key "{stage_dir}"
install_secureboot_keys "{stage_dir}"
"""
                result = subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True,
                    check=False,
                    env=self._base_env(),
                    text=True,
                )
                self.assertEqual(result.returncode, 0, msg=result.stderr)

                make_conf = (
                    stage_dir / "etc" / "portage" / "make.conf"
                ).read_text(encoding="utf-8")
                match = re.search(
                    r'^FEATURES="([^"]*)"$', make_conf, flags=re.MULTILINE
                )
                self.assertIsNotNone(match)
                assert match is not None
                flags = match.group(1).split()
                for forbidden in ("-userpriv", "-userfetch", "-usersync"):
                    self.assertNotIn(forbidden, flags)

                distfiles = stage_dir / "var" / "cache" / "distfiles"
                portage_tmp = stage_dir / "var" / "tmp" / "portage"
                gnupg_dir = stage_dir / "etc" / "portage" / "gnupg"
                self.assertEqual(stat.S_IMODE(distfiles.stat().st_mode), 0o775)
                self.assertEqual(
                    stat.S_IMODE(portage_tmp.stat().st_mode), 0o775
                )
                self.assertEqual(stat.S_IMODE(gnupg_dir.stat().st_mode), 0o755)
                self.assertEqual(
                    stat.S_IMODE((gnupg_dir / "pubring.kbx").stat().st_mode),
                    0o644,
                )
                self.assertEqual(
                    stat.S_IMODE((gnupg_dir / "trustdb.gpg").stat().st_mode),
                    0o644,
                )
                self.assertEqual(
                    chown_log.read_text(encoding="utf-8").splitlines(),
                    [f"250:250 {distfiles}", f"250:250 {portage_tmp}"],
                )

                sign_dir = stage_dir / "var" / "lib" / "portage" / "gnupg-sign"
                sb_dir = stage_dir / "var" / "lib" / "portage" / "secureboot"
                self.assertEqual(stat.S_IMODE(sign_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(sb_dir.stat().st_mode), 0o700)
                self.assertEqual(
                    stat.S_IMODE((sb_dir / "db.key").stat().st_mode), 0o600
                )

    def test_mount_target_subvolumes_sets_portage_tmp_ownership(self) -> None:
        target = self.tmp / "install-target"
        target.mkdir()
        chown_log = self.tmp / "subvol-chown.log"
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

chown() {{ printf '%s %s\\n' "${{1}}" "${{2}}" >> "{chown_log}"; }}
managed_mount() {{ :; }}

mount_target_subvolumes "_mounts" "/dev/null" "" "{target}" "0"
"""
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            check=False,
            env=self._base_env(),
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        portage_tmp = target / "var" / "tmp" / "portage"
        self.assertEqual(stat.S_IMODE(portage_tmp.stat().st_mode), 0o775)
        self.assertEqual(
            chown_log.read_text(encoding="utf-8").splitlines(),
            [f"250:250 {portage_tmp}"],
        )


if __name__ == "__main__":
    unittest.main()
