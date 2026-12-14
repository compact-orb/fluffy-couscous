#!/usr/bin/env python3
"""Tests for host-isolated Portage GPG homedir staging and teardown."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _generate_test_key(work_dir: Path, name: str) -> tuple[str, str, Path]:
    """Generate an ephemeral test GPG keypair and return (priv, fpr, pub)."""
    gnupg_dir = work_dir / f"gen-{name}"
    gnupg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = os.environ.copy()
    env["GNUPGHOME"] = str(gnupg_dir)
    subprocess.run(
        [
            "gpg",
            "--batch",
            "--no-options",
            "--passphrase",
            "",
            "--quick-generate-key",
            f"Fluffy {name} <{name}@example.invalid>",
            "default",
            "default",
            "never",
        ],
        check=True,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    colons = subprocess.run(
        ["gpg", "--batch", "--no-options", "--list-keys", "--with-colons"],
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
        raise AssertionError("Failed to extract generated key fingerprint")
    priv = subprocess.run(
        [
            "gpg",
            "--armor",
            "--batch",
            "--no-options",
            "--export-secret-keys",
            fpr,
        ],
        check=True,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout
    pub_path = work_dir / f"{name}.asc"
    pub = subprocess.run(
        ["gpg", "--armor", "--batch", "--no-options", "--export", fpr],
        check=True,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout
    pub_path.write_text(pub, encoding="utf-8")
    subprocess.run(
        ["gpgconf", "--homedir", str(gnupg_dir), "--kill", "all"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return priv, fpr, pub_path


def _extract_primary_fpr(key_file: Path, work_dir: Path) -> str:
    gnupg_dir = work_dir / "inspect-fpr"
    gnupg_dir.mkdir(mode=0o700, exist_ok=True)
    try:
        out = subprocess.run(
            [
                "gpg",
                "--batch",
                "--homedir",
                str(gnupg_dir),
                "--no-options",
                "--show-keys",
                "--with-colons",
                str(key_file),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout
        for line in out.splitlines():
            if line.startswith("fpr:"):
                return line.split(":")[9]
        raise AssertionError(f"No fingerprint found in {key_file}")
    finally:
        subprocess.run(
            ["gpgconf", "--homedir", str(gnupg_dir), "--kill", "all"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        shutil.rmtree(gnupg_dir, ignore_errors=True)


class TestPortageGnupgIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._cls_tmp = Path(tempfile.mkdtemp(prefix="portage-gpg-cls-"))
        cls.signing_key, cls.signing_fpr, cls.signing_pub = _generate_test_key(
            cls._cls_tmp, "signing"
        )
        _, cls.seed_fpr, cls.seed_pub = _generate_test_key(
            cls._cls_tmp, "getuto-seed"
        )
        cls.repo_signing_fpr = _extract_primary_fpr(
            REPO_ROOT / "keys" / "signing.asc", cls._cls_tmp
        )

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls._cls_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="portage-gpg-test-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.chroot_dir = self.tmp / "chroot"
        self.chroot_dir.mkdir()
        self.exec_canary = self.tmp / "exec-canary"
        self.log_canary = self.tmp / "log-canary"
        self.marker_bin = self.tmp / "marker-keyboxd.sh"
        self.marker_bin.write_text(
            f"#!/usr/bin/env bash\ntouch '{self.exec_canary}'\n",
            encoding="utf-8",
        )
        self.marker_bin.chmod(0o755)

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

    def test_configure_portage_ignores_chroot_common_and_gpg_conf(self) -> None:
        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

chown() {{ :; }}
configure_ebuild_repositories() {{ :; }}
chroot_run() {{
    local root="${{1}}"
    mkdir -p "${{root}}/etc/portage/gnupg"
    # Seed an existing pubring.kbx as getuto would, plus untrusted conf files.
    local seed_home
    seed_home="$(mktemp --directory --tmpdir="{self.tmp}" "seed.XXXXXX")"
    chmod 0700 "${{seed_home}}"
    gpg --batch --homedir "${{seed_home}}" --no-options --import --quiet \
        "{self.seed_pub}"
    gpgconf --homedir "${{seed_home}}" --kill all 2> /dev/null || true
    cp "${{seed_home}}/pubring.kbx" "${{root}}/etc/portage/gnupg/pubring.kbx"
    rm -rf "${{seed_home}}"
    printf 'use-keyboxd\\nkeyboxd-program %s\\n' "{self.marker_bin}" \
        > "${{root}}/etc/portage/gnupg/common.conf"
    printf 'log-file %s\\n' "{self.log_canary}" \
        > "${{root}}/etc/portage/gnupg/gpg.conf"
}}

configure_portage "{self.chroot_dir}" \
    "gentoo:default/linux/amd64/23.0" "stage3"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(self.exec_canary.exists())
        self.assertFalse(self.log_canary.exists())
        self.assertFalse((self.fake_home / ".gnupg").exists())

        gnupg_dir = self.chroot_dir / "etc" / "portage" / "gnupg"
        pubring = gnupg_dir / "pubring.kbx"
        trustdb = gnupg_dir / "trustdb.gpg"
        self.assertTrue(pubring.is_file() and not pubring.is_symlink())
        self.assertTrue(trustdb.is_file() and not trustdb.is_symlink())
        self.assertEqual(stat.S_IMODE(gnupg_dir.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(pubring.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(trustdb.stat().st_mode), 0o644)

        # Verify both the pre-existing getuto key and keys/signing.asc exist.
        check_home = self.tmp / "verify-pubring"
        check_home.mkdir(mode=0o700)
        shutil.copy2(pubring, check_home / "pubring.kbx")
        try:
            listed = subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--homedir",
                    str(check_home),
                    "--no-options",
                    "--list-keys",
                    "--with-colons",
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ).stdout
            self.assertIn(self.repo_signing_fpr, listed)
            self.assertIn(self.seed_fpr, listed)
        finally:
            subprocess.run(
                ["gpgconf", "--homedir", str(check_home), "--kill", "all"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        self.assertEqual(list(self.tmp.glob("fluffy-portage-gnupg.*")), [])

    def test_configure_portage_rejects_symlinked_trustdb_and_dir(self) -> None:
        host_secret = self.tmp / "host-secret"
        host_secret.write_text("TOP_SECRET\n", encoding="utf-8")
        host_secret.chmod(0o600)

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

chown() {{ :; }}
configure_ebuild_repositories() {{ :; }}
chroot_run() {{
    local root="${{1}}"
    mkdir -p "${{root}}/etc/portage/gnupg"
    ln -s "{host_secret}" "${{root}}/etc/portage/gnupg/trustdb.gpg"
}}

configure_portage "{self.chroot_dir}" \
    "gentoo:default/linux/amd64/23.0" "stage3"
"""
        res = self._run_bash(script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Refusing symlink", res.stderr)
        self.assertEqual(
            host_secret.read_text(encoding="utf-8"), "TOP_SECRET\n"
        )
        self.assertEqual(stat.S_IMODE(host_secret.stat().st_mode), 0o600)
        self.assertEqual(list(self.tmp.glob("fluffy-portage-gnupg.*")), [])

        # Symlinked gnupg directory itself must also be rejected.
        host_dir = self.tmp / "host-dir"
        host_dir.mkdir(mode=0o700)
        chroot_dir_2 = self.tmp / "chroot2"
        chroot_dir_2.mkdir()
        script_dir_link = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"

chown() {{ :; }}
configure_ebuild_repositories() {{ :; }}
chroot_run() {{
    local root="${{1}}"
    mkdir -p "${{root}}/etc/portage"
    ln -s "{host_dir}" "${{root}}/etc/portage/gnupg"
}}

configure_portage "{chroot_dir_2}" \
    "gentoo:default/linux/amd64/23.0" "stage3"
"""
        res2 = self._run_bash(script_dir_link)
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("Refusing symlink", res2.stderr)
        self.assertEqual(list(host_dir.iterdir()), [])

    def test_install_portage_gpg_key_isolates_homedir_and_signs(self) -> None:
        (self.chroot_dir / "etc" / "portage").mkdir(parents=True)
        (self.chroot_dir / "etc" / "portage" / "make.conf").write_text(
            "# test\n", encoding="utf-8"
        )
        sign_dir = self.chroot_dir / "var" / "lib" / "portage" / "gnupg-sign"
        sign_dir.mkdir(parents=True)
        (sign_dir / "common.conf").write_text(
            f"use-keyboxd\nkeyboxd-program {self.marker_bin}\n",
            encoding="utf-8",
        )
        (sign_dir / "gpg.conf").write_text(
            f"log-file {self.log_canary}\n", encoding="utf-8"
        )
        homedir_log = self.tmp / "homedirs.log"

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

mount() {{ :; }}
gpg() {{
    local prev="" arg
    for arg in "$@"; do
        if [[ "${{prev}}" == "--homedir" ]]; then
            printf 'gpg:%s\\n' "${{arg}}" >> "{homedir_log}"
        fi
        prev="${{arg}}"
    done
    command gpg "$@"
}}
gpgconf() {{
    local prev="" arg
    for arg in "$@"; do
        if [[ "${{prev}}" == "--homedir" ]]; then
            printf 'gpgconf:%s\\n' "${{arg}}" >> "{homedir_log}"
        fi
        prev="${{arg}}"
    done
    command gpgconf "$@"
}}

install_portage_gpg_key "{self.chroot_dir}"
"""
        res = self._run_bash(
            script, extra_env={"SIGNING_KEY": self.signing_key}
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(self.exec_canary.exists())
        self.assertFalse(self.log_canary.exists())
        self.assertFalse((self.fake_home / ".gnupg").exists())
        self.assertEqual(list(self.tmp.glob("fluffy-portage-sign.*")), [])

        recorded = homedir_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(recorded)
        for entry in recorded:
            _, path = entry.split(":", 1)
            self.assertFalse(
                path.startswith(str(self.chroot_dir)),
                msg=f"Host gpg/gpgconf used chroot homedir: {entry}",
            )

        # Verify the staged keyring can actually sign a file cleanly.
        (sign_dir / "common.conf").unlink()
        (sign_dir / "gpg.conf").unlink()
        payload = self.tmp / "binpkg.gpkg.tar"
        payload.write_text("binary-package-data\n", encoding="utf-8")
        sig = self.tmp / "binpkg.gpkg.tar.sig"
        try:
            subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--detach-sign",
                    "--homedir",
                    str(sign_dir),
                    "--local-user",
                    self.signing_fpr,
                    "--no-options",
                    "--output",
                    str(sig),
                    "--yes",
                    str(payload),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        finally:
            subprocess.run(
                ["gpgconf", "--homedir", str(sign_dir), "--kill", "all"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        self.assertTrue(sig.is_file())

    def test_unmount_signing_keys_uses_chroot_kill_not_gpgconf(self) -> None:
        sign_dir = self.chroot_dir / "var" / "lib" / "portage" / "gnupg-sign"
        sign_dir.mkdir(parents=True)
        (sign_dir / "common.conf").write_text(
            f"use-keyboxd\nkeyboxd-program {self.marker_bin}\n",
            encoding="utf-8",
        )
        (sign_dir / "gpg.conf").write_text(
            f"log-file {self.log_canary}\n", encoding="utf-8"
        )
        events_log = self.tmp / "unmount-events.log"

        script = f"""
set -euo pipefail
IFS=$'\\n\\t'
source "{REPO_ROOT}/lib/common.sh"
source "{REPO_ROOT}/lib/build.sh"

gpgconf() {{
    printf 'GPGCONF:%s\\n' "$*" >> "{events_log}"
    return 1
}}
kill_chroot_processes() {{
    printf 'KILL_CHROOT:%s\\n' "$1" >> "{events_log}"
}}
managed_unmount_all() {{
    printf 'UNMOUNT_ALL:%s\\n' "$1" >> "{events_log}"
    declare -n _arr="$1"
    _arr=()
}}

_active_signing_key_mounts=("{sign_dir}")
unmount_signing_keys
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertFalse(self.exec_canary.exists())
        self.assertFalse(self.log_canary.exists())

        events = events_log.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(e.startswith("GPGCONF:") for e in events))
        self.assertEqual(
            events,
            [
                f"KILL_CHROOT:{self.chroot_dir}",
                "UNMOUNT_ALL:_active_signing_key_mounts",
            ],
        )


if __name__ == "__main__":
    unittest.main()
