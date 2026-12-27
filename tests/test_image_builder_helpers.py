#!/usr/bin/env python3
"""Unit tests for shared image builder and FIFO signing helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests.helpers import (
        REPO_ROOT,
        bash_prelude,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        bash_prelude,
    )
BUILD_SH = REPO_ROOT / "lib" / "build.sh"
IMAGE_SH = REPO_ROOT / "lib" / "image.sh"
CLOUD_IMAGE_SH = REPO_ROOT / "lib" / "cloud-image.sh"
BUILD_GCE_SH = REPO_ROOT / "bin" / "build-gce.sh"
BUILD_OCI_SH = REPO_ROOT / "bin" / "build-oci.sh"
BUILD_PS4_SH = REPO_ROOT / "bin" / "build-ps4.sh"

ATOM_RE = re.compile(
    r"^[A-Za-z0-9+_.-]+/[A-Za-z0-9+_.-]+(?::[A-Za-z0-9+_.-]+)?$"
)


def _extract_func(text: str, name: str) -> str:
    match = re.search(
        rf"^{re.escape(name)}\(\) \{{.*?^\}}",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    if match is None:
        raise AssertionError(f"Function {name} not found")
    return match.group(0)


class TestImageBuilderAndFifoHelpers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="image-helpers-test-"))
        self.mock_bin = self.tmp / "bin"
        self.mock_bin.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_mock(self, name: str, body: str) -> Path:
        path = self.mock_bin / name
        path.write_text(
            f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def _run_bash(
        self, script: str, *, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(self.tmp)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
        )

    def _load_image_base_packages(self) -> list[str]:
        script = f"""
{bash_prelude()}source "{IMAGE_SH}"
printf "%s\\n" "${{IMAGE_BASE_PACKAGES[@]}}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        return [line for line in res.stdout.splitlines() if line]

    def test_image_base_packages_invariants(self) -> None:
        packages = self._load_image_base_packages()
        self.assertTrue(packages, "IMAGE_BASE_PACKAGES must not be empty")
        self.assertEqual(
            packages,
            sorted(packages),
            "IMAGE_BASE_PACKAGES must be sorted",
        )
        self.assertEqual(
            len(packages),
            len(set(packages)),
            "IMAGE_BASE_PACKAGES must not contain duplicates",
        )
        for atom in packages:
            self.assertRegex(
                atom,
                ATOM_RE,
                f"Invalid Gentoo package atom in IMAGE_BASE_PACKAGES: {atom!r}",
            )

    def test_single_fifo_signing_helper_and_thin_entrypoints(self) -> None:
        build_files = [
            BUILD_SH,
            *sorted((REPO_ROOT / "lib" / "build").glob("*.sh")),
        ]
        build_text = "\n".join(
            path.read_text(encoding="utf-8") for path in build_files
        )
        self.assertEqual(
            len(re.findall(r"mkfifo --mode=0600", build_text)),
            1,
        )
        fifo_body = _extract_func(build_text, "run_fifo_signing_pipeline")
        self.assertIn("mkfifo --mode=0600", fifo_body)
        self.assertIn("sign_file -", fifo_body)

        for caller in (
            "write_and_sign_stream",
            "publish_stage_archive",
            "publish_resume_stage",
        ):
            with self.subTest(caller=caller):
                body = _extract_func(build_text, caller)
                self.assertIn("run_fifo_signing_pipeline", body)
                self.assertNotIn("mkfifo", body)

        gce_text = BUILD_GCE_SH.read_text(encoding="utf-8")
        oci_text = BUILD_OCI_SH.read_text(encoding="utf-8")
        ps4_text = BUILD_PS4_SH.read_text(encoding="utf-8")
        self.assertIn("build_cloud_disk_image --secureboot-cert", gce_text)
        self.assertIn("build_cloud_disk_image", oci_text)
        self.assertNotIn("--secureboot-cert", oci_text)
        self.assertIn(
            'install_packages=("${IMAGE_BASE_PACKAGES[@]}")', ps4_text
        )
        self.assertIn('scrub_target_machine_id "${TARGET_ROOT}"', ps4_text)

    def test_reexec_private_mount_namespace_behavior(self) -> None:
        log_file = self.tmp / "unshare.log"
        self._write_mock(
            "unshare",
            f'printf "%s\\n" "$*" > "{log_file}"',
        )
        script = f"""
{bash_prelude()}
reexec_private_mount_namespace "_TEST_GUARD" "/opt/script.sh" "--profile" "p"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(
            log_file.read_text(encoding="utf-8").strip(),
            "--mount --propagation private env _TEST_GUARD=1 "
            "/opt/script.sh --profile p",
        )

        log_file.unlink()
        res_guarded = self._run_bash(
            script, extra_env={"_TEST_GUARD": "1"}
        )
        self.assertEqual(res_guarded.returncode, 0, msg=res_guarded.stderr)
        self.assertFalse(log_file.exists())

        bad_script = f"""
{bash_prelude()}
reexec_private_mount_namespace "1BAD;VAR" "/opt/script.sh"
"""
        res_bad = self._run_bash(bad_script)
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("Invalid namespace guard variable", res_bad.stderr)

    def test_scrub_target_machine_id_and_symlink_safety(self) -> None:
        target = self.tmp / "rootfs"
        (target / "etc" / "ssh").mkdir(parents=True)
        (target / "var" / "lib" / "dbus").mkdir(parents=True)
        (target / "root" / ".ansible").mkdir(parents=True)
        (target / "etc" / "machine-id").write_text("abc123\n", encoding="utf-8")
        (target / "var" / "lib" / "dbus" / "machine-id").write_text(
            "abc123\n", encoding="utf-8"
        )
        (target / "etc" / "hostname").write_text("host\n", encoding="utf-8")
        (target / "root" / ".ansible" / "tmp").write_text("x", encoding="utf-8")
        (target / "etc" / "ssh" / "ssh_host_ed25519_key").write_text(
            "secret", encoding="utf-8"
        )
        (target / "etc" / "ssh" / "sshd_config").write_text(
            "Port 22\n", encoding="utf-8"
        )

        script = f"""
{bash_prelude()}source "{IMAGE_SH}"
scrub_target_machine_id "{target}"
"""
        res = self._run_bash(script)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(
            (target / "etc" / "machine-id").read_text(encoding="utf-8"), ""
        )
        self.assertFalse(
            (target / "var" / "lib" / "dbus" / "machine-id").exists()
        )
        self.assertFalse((target / "etc" / "hostname").exists())
        self.assertFalse((target / "root" / ".ansible").exists())
        self.assertFalse(
            (target / "etc" / "ssh" / "ssh_host_ed25519_key").exists()
        )
        self.assertTrue((target / "etc" / "ssh" / "sshd_config").exists())

        escape_root = self.tmp / "escape-root"
        outside = self.tmp / "outside-ssh"
        (escape_root / "etc").mkdir(parents=True)
        outside.mkdir(parents=True)
        (outside / "ssh_host_rsa_key").write_text("keep", encoding="utf-8")
        os.symlink(outside, escape_root / "etc" / "ssh")
        bad_script = f"""
{bash_prelude()}source "{IMAGE_SH}"
scrub_target_machine_id "{escape_root}"
"""
        bad_res = self._run_bash(bad_script)
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertTrue((outside / "ssh_host_rsa_key").exists())

    def test_run_fifo_signing_pipeline_modes_and_fail_closed(self) -> None:
        work_tmp = self.tmp / "fifo-work"
        work_tmp.mkdir()
        out_file = self.tmp / "out.bin"
        sig_file = self.tmp / "out.bin.sig"
        sink_file = self.tmp / "sink.bin"
        base = f"""
{bash_prelude(include_build=True)}
import_signing_key() {{ return 0; }}
sign_file() {{
    local sig="${{2}}"
    cat > "${{sig}}"
}}
"""
        ok_output = (
            base
            + f"""
TMPDIR="{work_tmp}" run_fifo_signing_pipeline "{sig_file}" \\
    --output "{out_file}" -- printf "payload-one"
"""
        )
        res = self._run_bash(ok_output)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8"), "payload-one")
        self.assertEqual(sig_file.read_text(encoding="utf-8"), "payload-one")
        self.assertEqual(list(work_tmp.iterdir()), [])

        ok_filter_sink = (
            base
            + f"""
sink_fn() {{ cat > "{sink_file}"; }}
TMPDIR="{work_tmp}" run_fifo_signing_pipeline "{sig_file}" \\
    --filter tr a-z A-Z -- \\
    --sink sink_fn -- \\
    printf "hello"
"""
        )
        res_fs = self._run_bash(ok_filter_sink)
        self.assertEqual(res_fs.returncode, 0, msg=res_fs.stderr)
        self.assertEqual(sink_file.read_text(encoding="utf-8"), "HELLO")
        self.assertEqual(sig_file.read_text(encoding="utf-8"), "HELLO")
        self.assertEqual(list(work_tmp.iterdir()), [])

        for label, snippet in (
            (
                "producer-fails",
                f"""
fail_prod() {{ printf "partial"; return 7; }}
TMPDIR="{work_tmp}" run_fifo_signing_pipeline "{sig_file}" \\
    --output "{out_file}" -- fail_prod
""",
            ),
            (
                "filter-fails",
                f"""
fail_filt() {{ cat > /dev/null; return 9; }}
sink_fn() {{ cat > "{sink_file}"; }}
TMPDIR="{work_tmp}" run_fifo_signing_pipeline "{sig_file}" \\
    --filter fail_filt -- \\
    --sink sink_fn -- \\
    printf "data"
""",
            ),
            (
                "sink-fails",
                f"""
fail_sink() {{ cat > /dev/null; return 11; }}
TMPDIR="{work_tmp}" run_fifo_signing_pipeline "{sig_file}" \\
    --sink fail_sink -- \\
    printf "data"
""",
            ),
            (
                "sign-fails",
                f"""
sign_file() {{ cat > /dev/null; return 13; }}
TMPDIR="{work_tmp}" run_fifo_signing_pipeline "{sig_file}" \\
    --output "{out_file}" -- printf "data"
""",
            ),
        ):
            with self.subTest(case=label):
                out_file.unlink(missing_ok=True)
                sig_file.unlink(missing_ok=True)
                res_fail = self._run_bash(base + snippet)
                self.assertNotEqual(res_fail.returncode, 0)
                self.assertFalse(out_file.exists())
                self.assertFalse(sig_file.exists())
                self.assertEqual(list(work_tmp.iterdir()), [])

    def test_build_cloud_disk_image_gce_and_oci_variants(self) -> None:
        base_packages = self._load_image_base_packages()
        for variant, extra_flag, arch, console, expect_sb, expect_ucode in (
            ("gce-amd64", "--secureboot-cert", "amd64", "ttyS0,38400n8d",
             True, True),
            ("oci-arm64", "", "arm64", "ttyAMA0,115200", False, False),
        ):
            with self.subTest(variant=variant):
                case_dir = self.tmp / variant
                raw_img = case_dir / "raw" / "disk.raw"
                target_root = case_dir / "target"
                events_log = case_dir / "events.log"
                emerge_log = case_dir / "emerge.log"
                post_key_log = case_dir / "post-key.log"
                case_dir.mkdir(parents=True)
                prelude = bash_prelude(
                    include_build=True,
                    pre_source=(
                        'IMAGE_USER="clouduser"\n'
                        'IMAGE_SSH_PUBLIC_KEY="ssh-ed25519 AAAA test@example"'
                    ),
                )
                script = f"""
{prelude}source "{IMAGE_SH}"
source "{CLOUD_IMAGE_SH}"
truncate() {{ mkdir --parents "$(dirname "$3")"; : > "$3"; }}
managed_losetup() {{
    local -n _ref="$3"
    _ref="/dev/loop99"
}}
sfdisk() {{ cat > /dev/null; }}
wait_for_partition_devices() {{ printf "wait_part\\n" >> "{events_log}"; }}
mkfs.fat() {{ printf "mkfs.fat\\n" >> "{events_log}"; }}
mkfs.btrfs() {{ printf "mkfs.btrfs\\n" >> "{events_log}"; }}
udevadm() {{ :; }}
blkid() {{
    if [[ "${{*}}" == *"p1"* ]]; then
        printf "BOOT-UUID-1\\n"
    else
        printf "ROOT-UUID-2\\n"
    fi
}}
prepare_target_subvolumes() {{ :; }}
mount_target_subvolumes() {{ mkdir --parents "$4/etc/ssh"; }}
mount_target_repo_staging() {{ printf "stage_mount\\n" >> "{events_log}"; }}
prepare_chroot_environment() {{ printf "prep_chroot\\n" >> "{events_log}"; }}
chroot_run() {{
    printf "chroot_run %s\\n" "$*" >> "{events_log}"
    if [[ "$*" == *"emerge --deep"* ]]; then
        printf "%s\\n" "$*" > "{emerge_log}"
    fi
}}
generate_target_fstab() {{ printf "fstab %s\\n" "$*" >> "{events_log}"; }}
install_secureboot_cert() {{ printf "sb_cert\\n" >> "{events_log}"; }}
finalize_target_portage() {{ printf "fin_portage\\n" >> "{events_log}"; }}
unmount_target_repo_staging() {{ printf "stage_umount\\n" >> "{events_log}"; }}
unmount_binary_packages() {{ printf "umount_binpkgs\\n" >> "{events_log}"; }}
run_verified_ansible() {{ printf "ansible\\n" >> "{events_log}"; }}
scrub_target_machine_id() {{ printf "scrub\\n" >> "{events_log}"; }}
finalize_target_image() {{ printf "finalize %s\\n" "$*" >> "{events_log}"; }}

build_cloud_disk_image {extra_flag} \\
    "automatic-journey:{arch}/profile" "{arch}" \\
    "{raw_img}" "{target_root}" "{console}"
printf "%s\\n" "${{IMAGE_SSH_PUBLIC_KEY:-UNSET}}" > "{post_key_log}"
"""
                res = self._run_bash(script)
                self.assertEqual(res.returncode, 0, msg=res.stderr)

                cmdline = (
                    target_root / "etc" / "kernel" / "cmdline"
                ).read_text(encoding="utf-8")
                self.assertIn(f"console={console}", cmdline)

                emerge_text = emerge_log.read_text(encoding="utf-8")
                for pkg in base_packages:
                    self.assertIn(pkg, emerge_text)
                if expect_ucode:
                    self.assertIn("sys-firmware/intel-microcode", emerge_text)
                else:
                    self.assertNotIn(
                        "sys-firmware/intel-microcode", emerge_text
                    )

                events = events_log.read_text(encoding="utf-8")
                if expect_sb:
                    self.assertIn("sb_cert", events)
                else:
                    self.assertNotIn("sb_cert", events)
                self.assertLess(
                    events.index("ansible"),
                    events.index("IMAGE_SSH_PUBLIC_KEY="),
                )
                self.assertIn(
                    f"fstab {target_root} ROOT-UUID-2 BOOT-UUID-1 1",
                    events,
                )
                self.assertIn("scrub", events)
                self.assertIn(
                    f"finalize {target_root} _active_cloud_image_mounts "
                    "/dev/loop99",
                    events,
                )
                self.assertEqual(
                    post_key_log.read_text(encoding="utf-8").strip(), "UNSET"
                )


if __name__ == "__main__":
    unittest.main()
