#!/usr/bin/env python3
"""Regression tests enforcing HTTPS for Gentoo seed mirror downloads."""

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
        run_bash,
        write_mock_executable,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
        run_bash,
        write_mock_executable,
    )


class TestSeedMirrorHttps(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="seed-https-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()
        self.curl_log = self.tmp / "curl.log"
        self.gpg_log = self.tmp / "gpg.log"
        self.aria2c_log = self.tmp / "aria2c.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock_executable(self, name: str, body: str) -> Path:
        return write_mock_executable(self.mock_bin, name, body)

    def _run_bash(self, script: str) -> subprocess.CompletedProcess[str]:
        return run_bash(
            script,
            strict=False,
            mock_bin=self.mock_bin,
            tmpdir=self.tmp,
        )

    def test_default_gentoo_mirror_url_is_https_and_readonly(self) -> None:
        script = f"""
{bash_prelude(strict=True)}
printf '%s\\n' "${{GENTOO_MIRROR_URL}}"
declare -p GENTOO_MIRROR_URL
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        lines = res.stdout.splitlines()
        self.assertTrue(
            lines[0].startswith("https://"),
            msg=f"Expected https:// mirror URL, got: {lines[0]}",
        )
        self.assertIn("declare -r GENTOO_MIRROR_URL=", lines[1])

    def test_fetch_seed_stage_uses_https_only_for_curl_and_aria2c(self) -> None:
        self._write_mock_executable(
            "curl",
            f"""
printf '%s\\n' "$*" >> "{self.curl_log}"
printf '20260101T164830Z/stage3-amd64-systemd-20260101T164830Z.tar.xz 12345\\n'
""",
        )
        self._write_mock_executable(
            "aria2c",
            f"""
printf '%s\\n' "$*" >> "{self.aria2c_log}"
""",
        )
        out_dir = self.tmp / "seed"
        script = f"""
{bash_prelude(strict=True, ifs=True, include_build=True)}
verify_clearsigned_text() {{
    printf '%s\\n' "$1" >> "{self.gpg_log}"
    cat
}}
verify_file() {{ :; }}
tar_extract() {{ :; }}
remove_file() {{ :; }}

fetch_seed_stage "{out_dir}" "amd64" "stage3-amd64-systemd"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        curl_call = self.curl_log.read_text(encoding="utf-8").strip()
        self.assertIn("--connect-timeout 15", curl_call)
        self.assertIn("--fail", curl_call)
        self.assertIn("--max-time 60", curl_call)
        self.assertIn("--proto =https", curl_call)
        self.assertIn("--proto-redir =https", curl_call)
        self.assertIn("--retry 4", curl_call)
        self.assertIn("--retry-all-errors", curl_call)
        self.assertIn("--retry-delay 2", curl_call)
        self.assertIn("--tlsv1.2", curl_call)
        self.assertIn("https://", curl_call)
        self.assertNotIn("http://", curl_call)

        aria2c_call = self.aria2c_log.read_text(encoding="utf-8").strip()
        self.assertIn("--check-certificate=true", aria2c_call)
        self.assertIn("--connect-timeout=15", aria2c_call)
        self.assertIn("--max-tries=5", aria2c_call)
        self.assertIn("--retry-wait=5", aria2c_call)
        self.assertIn("--timeout=60", aria2c_call)
        self.assertIn("https://", aria2c_call)
        self.assertNotIn("http://", aria2c_call)
        self.assertIn(
            "/releases/amd64/autobuilds/20260101T164830Z/"
            "stage3-amd64-systemd-20260101T164830Z.tar.xz",
            aria2c_call,
        )

    def test_fetch_seed_stage_rejects_non_https_mirror_urls(self) -> None:
        self._write_mock_executable(
            "curl", f'printf "called\\n" >> "{self.curl_log}"'
        )
        self._write_mock_executable(
            "aria2c", f'printf "called\\n" >> "{self.aria2c_log}"'
        )
        invalid_urls = [
            "http://gentoo.mirrors.ovh.net/gentoo-distfiles",
            "ftp://distfiles.gentoo.org",
            "https://",
            "",
            "https://distfiles.gentoo.org/with space",
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                out_dir = self.tmp / "seed-invalid"
                prelude = bash_prelude(
                    strict=True,
                    common_sh=None,
                    include_build=True,
                    pre_source=(
                        "_COMMON_SH_INCLUDED=1\n"
                        "log_info() { :; }\n"
                        "log_error() { printf 'ERROR: %s\\n' \"$*\" >&2; }\n"
                        "register_failure_hook() { :; }\n"
                        "register_cleanup_hook() { :; }\n"
                        f"GENTOO_MIRROR_URL={url!r}"
                    ),
                )
                script = f"""
{prelude}
fetch_seed_stage "{out_dir}" "amd64" "stage3-amd64-systemd"
"""
                res = self._run_bash(script)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("GENTOO_MIRROR_URL must use https://", res.stderr)
                self.assertFalse(self.curl_log.exists())
                self.assertFalse(self.aria2c_log.exists())

    def test_fetch_seed_stage_fails_closed_when_curl_fails(self) -> None:
        self._write_mock_executable(
            "curl",
            f"""
printf '%s\\n' "$*" >> "{self.curl_log}"
exit 22
""",
        )
        self._write_mock_executable(
            "gpg", f'printf "called\\n" >> "{self.gpg_log}"'
        )
        self._write_mock_executable(
            "aria2c", f'printf "called\\n" >> "{self.aria2c_log}"'
        )
        out_dir = self.tmp / "seed-curl-fail"
        script = f"""
{bash_prelude(strict=True, include_build=True)}
fetch_seed_stage "{out_dir}" "amd64" "stage3-amd64-systemd"
"""
        res = self._run_bash(script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Failed to fetch seed manifest", res.stderr)
        self.assertTrue(self.curl_log.exists())
        self.assertFalse(self.gpg_log.exists())
        self.assertFalse(self.aria2c_log.exists())

    def test_fetch_seed_stage_rejects_unsafe_seed_paths(self) -> None:
        unsafe_paths = [
            "",
            "/etc/passwd",
            "../evil.tar.xz",
            "20260101/../../evil.tar.xz",
            "20260101/..",
            "./stage3.tar.xz",
            "20260101//stage3.tar.xz",
            "20260101/",
            "http://evil.example/stage3.tar.xz",
            "20260101/stage3.tar.xz?foo=bar",
            "20260101/stage3.tar.xz#frag",
        ]
        self._write_mock_executable(
            "aria2c", f'printf "called\\n" >> "{self.aria2c_log}"'
        )
        for bad_path in unsafe_paths:
            with self.subTest(bad_path=bad_path):
                self._write_mock_executable(
                    "curl",
                    f"printf '%s 12345\\n' {bad_path!r}"
                    if bad_path
                    else "printf '# only comment\\n'",
                )
                out_dir = self.tmp / "seed-bad-path"
                script = f"""
{bash_prelude(strict=True, include_build=True)}
verify_clearsigned_text() {{ cat; }}
fetch_seed_stage "{out_dir}" "amd64" "stage3-amd64-systemd"
"""
                res = self._run_bash(script)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Invalid seed path in manifest", res.stderr)
                self.assertFalse(self.aria2c_log.exists())


if __name__ == "__main__":
    unittest.main()
