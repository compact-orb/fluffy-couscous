#!/usr/bin/env python3
"""Unit tests for streaming resume download and restore."""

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
        generate_gpg_keypair,
        kill_gpg,
        stub_missing_common_commands,
    )
except ModuleNotFoundError:
    from helpers import (
        REPO_ROOT,
        generate_gpg_keypair,
        kill_gpg,
        stub_missing_common_commands,
    )

RESTORE_RESUME_SH = (
    REPO_ROOT / ".github" / "actions" / "run-resumable-attempt"
    / "restore-resume.sh"
)


class TestStreamingResumeRestore(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._gpg_tmp = Path(tempfile.mkdtemp(prefix="stream-restore-gpg-"))
        cls.gnupg = cls._gpg_tmp / "gnupg"
        cls.gnupg.mkdir(mode=0o700)
        cls.other_gnupg = cls._gpg_tmp / "other-gnupg"
        cls.other_gnupg.mkdir(mode=0o700)
        cls.pub_key = cls._gpg_tmp / "signing.asc"
        cls.other_pub_key = cls._gpg_tmp / "other.asc"
        try:
            generate_gpg_keypair(
                cls.gnupg,
                "Test Signer <signer@example.invalid>",
                pub_path=cls.pub_key,
            )
            generate_gpg_keypair(
                cls.other_gnupg,
                "Other Signer <other@example.invalid>",
                pub_path=cls.other_pub_key,
            )
        except Exception:
            kill_gpg(cls.gnupg)
            kill_gpg(cls.other_gnupg)
            shutil.rmtree(cls._gpg_tmp, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        kill_gpg(cls.gnupg)
        kill_gpg(cls.other_gnupg)
        shutil.rmtree(cls._gpg_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="stream-restore-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_signed_encrypted_archive(
        self,
        *,
        out_dir: Path,
        image_filename: str,
        key: str = "test-resume-key",
        payload: bytes = b"btrfs-image-payload-bytes",
        sign_homedir: Path | None = None,
    ) -> tuple[Path, Path]:
        if sign_homedir is None:
            sign_homedir = self.gnupg
        raw_tar = self.tmp / "raw.tar"
        img_src = self.tmp / "btrfs.img"
        img_src.write_bytes(payload)
        subprocess.run(
            [
                "tar",
                "--create",
                "--file",
                str(raw_tar),
                "-C",
                str(self.tmp),
                "btrfs.img",
            ],
            check=True,
            capture_output=True,
        )
        enc_path = out_dir / image_filename
        sig_path = out_dir / f"{image_filename}.sig"
        enc_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
export RESUME_ENCRYPTION_KEY="{key}"
encrypt_resume_file "{raw_tar}" "{enc_path}"
"""
        subprocess.run(
            ["bash", "-c", enc_script],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--homedir",
                str(sign_homedir),
                "--detach-sign",
                "--output",
                str(sig_path),
                "--yes",
                str(enc_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return enc_path, sig_path

    def test_verify_file_and_decrypt_resume_file_stdin_modes(self) -> None:
        payload = self.tmp / "payload.bin"
        payload.write_text(
            "stream-verify-and-decrypt-payload", encoding="utf-8"
        )
        enc_file = self.tmp / "payload.gpg"
        sig_file = self.tmp / "payload.gpg.sig"

        enc_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
export RESUME_ENCRYPTION_KEY="stream-secret"
encrypt_resume_file - - < "{payload}" > "{enc_file}"
"""
        res = subprocess.run(
            ["bash", "-c", enc_script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        subprocess.run(
            [
                "gpg",
                "--batch",
                "--homedir",
                str(self.gnupg),
                "--detach-sign",
                "--output",
                str(sig_file),
                "--yes",
                str(enc_file),
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        # Valid stdin verify and decrypt succeed.
        ok_script = f"""
set -euo pipefail
source "{REPO_ROOT}/lib/common.sh"
export RESUME_ENCRYPTION_KEY="stream-secret"
verify_file "{sig_file}" - "{self.pub_key}" < "{enc_file}"
out="$(decrypt_resume_file - < "{enc_file}")"
[[ "${{out}}" == "stream-verify-and-decrypt-payload" ]]
"""
        ok_res = subprocess.run(
            ["bash", "-c", ok_script],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)

        # Tampered stdin fails verify_file.
        tampered = self.tmp / "tampered.gpg"
        data = bytearray(enc_file.read_bytes())
        data[-1] ^= 0xFF
        tampered.write_bytes(bytes(data))
        bad_verify = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                f'source "{REPO_ROOT}/lib/common.sh"\n'
                f'verify_file "{sig_file}" - "{self.pub_key}" < "{tampered}"',
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(bad_verify.returncode, 0)

        # Wrong public key fails fingerprint pinning in verify_file stdin mode.
        wrong_key = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                f'source "{REPO_ROOT}/lib/common.sh"\n'
                f'verify_file "{sig_file}" - "{self.other_pub_key}"'
                f' < "{enc_file}"',
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(wrong_key.returncode, 0)

        # Wrong passphrase fails decrypt_resume_file stdin mode.
        wrong_pass = subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                f'source "{REPO_ROOT}/lib/common.sh"\n'
                'RESUME_ENCRYPTION_KEY="wrong" decrypt_resume_file -'
                f' < "{enc_file}"',
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertNotEqual(wrong_pass.returncode, 0)
        self.assertIn(
            "Failed to decrypt resume archive -",
            wrong_pass.stderr,
        )

    def _prepare_s3_resume_object(
        self,
        *,
        case_dir: Path,
        s3_dir: Path,
        image_filename: str,
        tamper_stream: bool,
        sign_with_other_key: bool,
        verify_sleep: float,
        literal_packet: bool,
        swap_on_second_cat: bool,
    ) -> None:
        if literal_packet:
            raw_tar = case_dir / "literal.tar"
            img_src = case_dir / "btrfs.img"
            img_src.write_bytes(b"forged-unencrypted-payload")
            subprocess.run(
                [
                    "tar",
                    "--create",
                    "--file",
                    str(raw_tar),
                    "-C",
                    str(case_dir),
                    "btrfs.img",
                ],
                check=True,
                capture_output=True,
            )
            enc_path = s3_dir / image_filename
            subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--homedir",
                    str(self.gnupg),
                    "--output",
                    str(enc_path),
                    "--store",
                    "--yes",
                    "--",
                    str(raw_tar),
                ],
                check=True,
                capture_output=True,
            )
            (s3_dir / f"{image_filename}.sig").write_text(
                "forged-sig", encoding="utf-8"
            )
            return

        if verify_sleep > 0:
            raw_tar = case_dir / "raw.tar"
            img_src = case_dir / "btrfs.img"
            img_src.write_bytes(b"btrfs-image-payload-bytes")
            subprocess.run(
                [
                    "tar",
                    "--create",
                    "--file",
                    str(raw_tar),
                    "-C",
                    str(case_dir),
                    "btrfs.img",
                ],
                check=True,
                capture_output=True,
            )
            shutil.copy2(raw_tar, s3_dir / image_filename)
            (s3_dir / f"{image_filename}.sig").write_text(
                "mock-sig", encoding="utf-8"
            )
            enc_path = s3_dir / image_filename
        else:
            enc_path, _ = self._create_signed_encrypted_archive(
                out_dir=s3_dir,
                image_filename=image_filename,
                sign_homedir=(
                    self.other_gnupg if sign_with_other_key else self.gnupg
                ),
            )
        if tamper_stream:
            buf = bytearray(enc_path.read_bytes())
            buf[0] ^= 0xFF
            enc_path.write_bytes(bytes(buf))
        if swap_on_second_cat:
            self._create_signed_encrypted_archive(
                out_dir=s3_dir,
                image_filename=f"{image_filename}.swap",
                payload=b"swapped-toctou-btrfs-payload",
            )

    def _run_action_download_step(
        self,
        *,
        mode: str = "build",
        resume_stage: str = "stage3",
        profile: str = "automatic-journey:amd64/x86-64-v3/gnome",
        run_id: str = "55555",
        tamper_stream: bool = False,
        sign_with_other_key: bool = False,
        fail_stage: str = "",
        fail_cat_times: int = 0,
        stream_sleep: float = 0.0,
        verify_sleep: float = 0.0,
        literal_packet: bool = False,
        swap_on_second_cat: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Path]]:
        case_dir = Path(tempfile.mkdtemp(dir=self.tmp, prefix="case-"))
        s3_dir = case_dir / "s3"
        s3_dir.mkdir()
        root_dir = case_dir / "root"
        tmp_dir = root_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        resume_dir = tmp_dir / "resume"
        resume_extract_dir = tmp_dir / "resume-extract"
        workspace = case_dir / "workspace"
        workspace.mkdir()
        github_env = case_dir / "github_env"
        github_env.write_text("", encoding="utf-8")
        events_log = case_dir / "events.log"
        resume_dir_listing = case_dir / "resume_listing.log"
        cat_attempts_file = case_dir / "cat_attempts.txt"
        bin_dir = case_dir / "bin"
        bin_dir.mkdir()

        repo_profile = profile.split(":", 1)[1]
        stage_prefix = f"{resume_stage}-{repo_profile.replace('/', '-')}"
        image_filename = f"{stage_prefix}-resume-{run_id}.img.tar.zst.gpg"
        self._prepare_s3_resume_object(
            case_dir=case_dir,
            s3_dir=s3_dir,
            image_filename=image_filename,
            tamper_stream=tamper_stream,
            sign_with_other_key=sign_with_other_key,
            verify_sleep=verify_sleep,
            literal_packet=literal_packet,
            swap_on_second_cat=swap_on_second_cat,
        )

        # Provide a zstd shim that logs invocation and passes through test tar.
        zstd_shim = bin_dir / "zstd"
        zstd_shim.write_text(
            f'#!/usr/bin/env bash\nprintf "zstd_start\\n" >> "{events_log}"\n'
            "cat\n",
            encoding="utf-8",
        )
        zstd_shim.chmod(0o755)

        # Provide a sudo shim that strips sudo flags and executes commands.
        sudo_shim = bin_dir / "sudo"
        sudo_shim.write_text(
            """#!/usr/bin/env bash
while [[ "${1:-}" == -* ]]; do
  shift
done
exec "$@"
""",
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)

        swap_flag = "1" if swap_on_second_cat else "0"
        # Provide an rclone shim for mount --daemon, rc vfs/refresh, copy, cat.
        rclone_shim = bin_dir / "rclone"
        rclone_shim.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
args=("$@")
subcmd=""
for a in "${{args[@]}}"; do
  case "$a" in
    mount|rc|copy|cat) subcmd="$a"; break ;;
  esac
done
case "$subcmd" in
  mount)
    printf 'rclone_mount %s\\n' "$*" >> "{events_log}"
    if [[ "{fail_stage}" == "rclone_mount" ]]; then
      exit 1
    fi
    target="${{args[${{#args[@]}}-1]}}"
    mkdir --parents "${{target}}"
    : > "${{target}}/.mounted"
    exit 0
    ;;
  rc)
    printf 'rclone_rc %s\\n' "$*" >> "{events_log}"
    if [[ "{fail_stage}" == "rclone_rc" ]]; then
      exit 1
    fi
    if [[ " $* " == *" core/pid "* ]]; then
      printf '{{"pid": 4321}}\\n'
    else
      printf '{{"jobid": 7}}\\n'
    fi
    exit 0
    ;;
  copy)
    printf 'rclone_copy %s\\n' "$*" >> "{events_log}"
    files_list=""
    prev=""
    for a in "${{args[@]}}"; do
      if [[ "$prev" == "--files-from-raw" ]]; then
        files_list="$a"
        break
      fi
      prev="$a"
    done
    dst="${{args[${{#args[@]}}-1]}}"
    while IFS= read -r fname; do
      cp "{s3_dir}/${{fname}}" "${{dst}}/${{fname}}"
    done < "${{files_list}}"
    exit 0
    ;;
  cat)
    printf 'rclone_cat_start %s\\n' "$*" >> "{events_log}"
    ls -A "{resume_dir}" >> "{resume_dir_listing}" 2>/dev/null || true
    cat_count=0
    if [[ -f "{cat_attempts_file}" ]]; then
      cat_count="$(cat "{cat_attempts_file}")"
    fi
    cat_count=$(( cat_count + 1 ))
    printf '%d\\n' "${{cat_count}}" > "{cat_attempts_file}"
    if [[ "{fail_stage}" == "s3_rclone_cat" ]] \
      || (( {fail_cat_times} > 0 && cat_count <= {fail_cat_times} )); then
      if [[ -d "{resume_extract_dir}" ]]; then
        : > "{resume_extract_dir}/partial.stale"
      fi
      exit 1
    fi
    if [[ "{stream_sleep}" != "0.0" ]]; then
      sleep {stream_sleep}
    fi
    obj="${{args[${{#args[@]}}-1]##*/}}"
    if [[ "{swap_flag}" == "1" ]] && (( cat_count >= 2 )); then
      cat "{s3_dir}/${{obj}}.swap"
    else
      cat "{s3_dir}/${{obj}}"
    fi
    printf 'rclone_cat_end\\n' >> "{events_log}"
    exit 0
    ;;
esac
exit 1
""",
            encoding="utf-8",
        )
        rclone_shim.chmod(0o755)

        real_tar = shutil.which("tar") or "/usr/bin/tar"
        tar_shim = bin_dir / "tar"
        if fail_stage == "tar":
            tar_shim.write_text(
                f'#!/usr/bin/env bash\nprintf "tar_start\\n" >> "{events_log}"'
                "\nexit 1\n",
                encoding="utf-8",
            )
        else:
            tar_shim.write_text(
                f'#!/usr/bin/env bash\nprintf "tar_start\\n" >> "{events_log}"'
                f'\nexec "{real_tar}" "$@"\n',
                encoding="utf-8",
            )
        tar_shim.chmod(0o755)

        for cmd_name in ("mount", "umount", "chown", "git"):
            shim = bin_dir / cmd_name
            if cmd_name == "mount":
                body = f"""#!/usr/bin/env bash
printf 'mount %s\\n' "$*" >> "{events_log}"
if [[ "{fail_stage}" == "mount" ]]; then
  exit 1
fi
exit 0
"""
            elif cmd_name == "umount":
                body = f"""#!/usr/bin/env bash
printf 'umount %s\\n' "$*" >> "{events_log}"
exit 0
"""
            else:
                body = f"""#!/usr/bin/env bash
printf '{cmd_name} %s\\n' "$*" >> "{events_log}"
exit 0
"""
            shim.write_text(body, encoding="utf-8")
            shim.chmod(0o755)
        stub_missing_common_commands(bin_dir)

        raw_script = RESTORE_RESUME_SH.read_text(encoding="utf-8")
        # Rewrite host paths (/tmp/resume, /tmp/resume-extract, /btrfs.img,
        # /mnt/btrfs, --tmpdir="/tmp") into the isolated case root_dir.
        host_tmp = f"{os.sep}tmp"
        rewritten = (
            raw_script.replace(
                f"{host_tmp}/resume-extract", str(resume_extract_dir)
            )
            .replace(f"{host_tmp}/resume", str(resume_dir))
            .replace("/mnt/btrfs", str(root_dir / "mnt" / "btrfs"))
            .replace(f'--tmpdir="{host_tmp}"', f'--tmpdir="{tmp_dir}"')
            .replace(
                '"${SIGNING_PUBLIC_KEY_FILE}"',
                f'"{self.pub_key}"',
            )
        )
        rewritten = re.sub(
            r"(?<=[\s\"'])/btrfs\.img\b", f"{root_dir}/btrfs.img", rewritten
        )

        extra_overrides = ""
        if verify_sleep > 0:
            extra_overrides += f"""
verify_file() {{
    printf 'verify_start\\n' >> "{events_log}"
    sleep {verify_sleep}
    cat > /dev/null
    printf 'verify_end\\n' >> "{events_log}"
    return 0
}}
decrypt_resume_file() {{
    printf 'decrypt_start\\n' >> "{events_log}"
    cat
}}
"""
        elif fail_stage == "decrypt":
            extra_overrides += (
                f'decrypt_resume_file() {{ printf "decrypt_start\\n"'
                f' >> "{events_log}"; return 1; }}\n'
            )
        else:
            extra_overrides += f"""
eval "_orig_$(declare -f decrypt_resume_file)"
decrypt_resume_file() {{
    printf 'decrypt_start\\n' >> "{events_log}"
    _orig_decrypt_resume_file "$@"
}}
"""
        if fail_stage == "tee":
            extra_overrides += "tee() { return 1; }\n"

        if extra_overrides:
            rewritten = rewritten.replace(
                "source lib/common.sh\n",
                f"source lib/common.sh\n{extra_overrides}\n",
                1,
            )

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["S3_SECRET_ACCESS_KEY"] = "test-s3-secret"
        env["RESUME_ENCRYPTION_KEY"] = "test-resume-key"
        env["MODE"] = mode
        env["TARGET_PROFILE"] = profile
        env["RESUME_STAGE"] = resume_stage
        env["SUDO_PRESERVE_ENV"] = "S3_SECRET_ACCESS_KEY,RESUME_ENCRYPTION_KEY"
        env["GITHUB_WORKSPACE"] = str(workspace)
        env["GITHUB_ENV"] = str(github_env)
        env["GITHUB_RUN_ID"] = run_id
        env["RESUME_RETRY_DELAY"] = "0"

        proc = subprocess.run(
            ["bash", "-e", "-c", rewritten],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            check=False,
            text=True,
        )
        paths = {
            "case_dir": case_dir,
            "root_dir": root_dir,
            "github_env": github_env,
            "events_log": events_log,
            "resume_listing": resume_dir_listing,
        }
        return proc, paths

    def test_streaming_restore_prewarms_fuse_for_binpkg_modes(self) -> None:
        for mode, stage in (
            ("build", "stage3"),
            ("update", "stage3"),
            ("bootstrap", "stage3"),
            ("bootstrap", "stage3-init"),
        ):
            with self.subTest(mode=mode, stage=stage):
                proc, paths = self._run_action_download_step(
                    mode=mode, resume_stage=stage
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                events = paths["events_log"].read_text(encoding="utf-8")
                self.assertIn("rclone_mount ", events)
                self.assertIn("--daemon", events)
                self.assertIn("--rc-job-expire-duration 1h", events)
                self.assertIn("rclone_rc ", events)
                self.assertIn("core/pid", events)
                self.assertIn("vfs/refresh recursive=true _async=true", events)
                self.assertIn("rclone_cat_start ", events)
                # Ensure rclone_mount and vfs/refresh started before streaming.
                self.assertLess(
                    events.index("rclone_mount "),
                    events.index("rclone_cat_start "),
                )
                self.assertLess(
                    events.index("rclone_rc "),
                    events.index("rclone_cat_start "),
                )
                # /tmp/resume must never contain the encrypted archive.
                listing = paths["resume_listing"].read_text(encoding="utf-8")
                self.assertNotRegex(listing, r"\.img\.tar\.zst\.gpg$")
                # btrfs.img moved to root and staging dirs removed.
                self.assertTrue((paths["root_dir"] / "btrfs.img").is_file())
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume").exists()
                )
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume-extract").exists()
                )
                # BINPKGS_HOST_DIR exported to GITHUB_ENV with saved job ID.
                gh_env = paths["github_env"].read_text(encoding="utf-8").strip()
                self.assertTrue(
                    gh_env.startswith("BINPKGS_HOST_DIR="), msg=gh_env
                )
                binpkg_dir = Path(gh_env.split("=", 1)[1])
                self.assertTrue(binpkg_dir.is_dir())
                self.assertEqual(
                    (binpkg_dir / "rclone-mount.pid")
                    .read_text(encoding="utf-8")
                    .strip(),
                    "4321",
                )
                self.assertEqual(
                    (binpkg_dir / "vfs-refresh.jobid")
                    .read_text(encoding="utf-8")
                    .strip(),
                    "7",
                )

    def test_early_bootstrap_phases_skip_fuse_prewarm(self) -> None:
        for stage in ("seed-update", "seed-ready", "stage1"):
            with self.subTest(stage=stage):
                proc, paths = self._run_action_download_step(
                    mode="bootstrap", resume_stage=stage
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                events = paths["events_log"].read_text(encoding="utf-8")
                self.assertNotIn("rclone_mount ", events)
                self.assertNotIn("rclone_rc ", events)
                self.assertIn("rclone_cat_start ", events)
                self.assertTrue((paths["root_dir"] / "btrfs.img").is_file())
                self.assertEqual(
                    paths["github_env"].read_text(encoding="utf-8").strip(), ""
                )

    def test_tampered_or_failed_stream_fails_closed_and_cleans_prewarm(
        self,
    ) -> None:
        cases = (
            ("tampered_archive", {"tamper_stream": True}),
            ("wrong_signing_key", {"sign_with_other_key": True}),
            ("s3_cat_error", {"fail_stage": "s3_rclone_cat"}),
            ("tee_error", {"fail_stage": "tee"}),
            ("decrypt_error", {"fail_stage": "decrypt"}),
            ("tar_error", {"fail_stage": "tar"}),
            ("mount_error", {"fail_stage": "mount"}),
        )
        for label, kwargs in cases:
            with self.subTest(case=label):
                proc, paths = self._run_action_download_step(
                    mode="build", resume_stage="stage3", **kwargs
                )
                self.assertNotEqual(proc.returncode, 0, msg=proc.stdout)
                if label in ("decrypt_error", "tar_error"):
                    self.assertIn(
                        "Resume snapshot decryption or extraction failed",
                        proc.stderr,
                    )
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume").exists()
                )
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume-extract").exists()
                )
                if label != "mount_error":
                    self.assertFalse(
                        (paths["root_dir"] / "btrfs.img").exists()
                    )
                events = paths["events_log"].read_text(encoding="utf-8")
                self.assertIn("umount ", events)
                self.assertEqual(
                    list((paths["root_dir"] / "tmp").glob("fluffy-binpkgs.*")),
                    [],
                )
                self.assertEqual(
                    paths["github_env"].read_text(encoding="utf-8").strip(), ""
                )

    def test_verify_completes_before_decrypt_and_extract(self) -> None:
        phase_sleep = 0.60
        proc, paths = self._run_action_download_step(
            mode="build",
            resume_stage="stage3",
            stream_sleep=phase_sleep,
            verify_sleep=phase_sleep,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        events = paths["events_log"].read_text(encoding="utf-8").splitlines()
        cat_start_indices = [
            idx
            for idx, event in enumerate(events)
            if event.startswith("rclone_cat_start ")
        ]
        self.assertEqual(
            len(cat_start_indices),
            2,
            msg=f"Expected two rclone_cat_start events: {events}",
        )
        self.assertIn("verify_start", events)
        self.assertIn("verify_end", events)
        self.assertIn("decrypt_start", events)
        self.assertIn("tar_start", events)
        verify_end = events.index("verify_end")
        second_cat_start = cat_start_indices[1]
        decrypt_start = events.index("decrypt_start")
        tar_start = events.index("tar_start")
        self.assertLess(
            verify_end,
            second_cat_start,
            msg=f"Pass 2 started before verify_file finished: {events}",
        )
        self.assertLess(
            verify_end,
            decrypt_start,
            msg=(
                f"decrypt_resume_file ran before verify_file finished: {events}"
            ),
        )
        self.assertLess(
            verify_end,
            tar_start,
            msg=f"tar ran before verify_file finished: {events}",
        )

    def test_streaming_restore_retries_transient_s3_cat_and_cleans_extract(
        self,
    ) -> None:
        proc, paths = self._run_action_download_step(
            mode="build",
            resume_stage="stage3",
            fail_cat_times=2,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        events = paths["events_log"].read_text(encoding="utf-8").splitlines()
        cat_starts = [e for e in events if e.startswith("rclone_cat_start ")]
        # 2 failed Pass 1 attempts + 1 successful Pass 1 + 1 Pass 2.
        self.assertEqual(len(cat_starts), 4)
        self.assertTrue((paths["root_dir"] / "btrfs.img").is_file())
        self.assertFalse(
            (paths["root_dir"] / "tmp" / "resume-extract").exists()
        )

    def test_failed_verification_never_invokes_decrypt_zstd_or_tar(
        self,
    ) -> None:
        cases = (
            ("tampered_archive", {"tamper_stream": True}),
            ("wrong_signing_key", {"sign_with_other_key": True}),
            ("forged_literal_packet", {"literal_packet": True}),
        )
        for label, kwargs in cases:
            with self.subTest(case=label):
                proc, paths = self._run_action_download_step(
                    mode="build", resume_stage="stage3", **kwargs
                )
                self.assertNotEqual(proc.returncode, 0, msg=proc.stdout)
                events = (
                    paths["events_log"].read_text(encoding="utf-8").splitlines()
                )
                self.assertNotIn("decrypt_start", events)
                self.assertNotIn("zstd_start", events)
                self.assertNotIn("tar_start", events)
                self.assertFalse((paths["root_dir"] / "btrfs.img").exists())
                self.assertFalse(
                    (paths["root_dir"] / "tmp" / "resume-extract").exists()
                )

    def test_toctou_swap_between_verify_and_extract_fails_closed(self) -> None:
        proc, paths = self._run_action_download_step(
            mode="build",
            resume_stage="stage3",
            swap_on_second_cat=True,
        )
        self.assertNotEqual(proc.returncode, 0, msg=proc.stdout)
        self.assertIn("digest changed after verification", proc.stderr)
        self.assertFalse((paths["root_dir"] / "btrfs.img").exists())
        self.assertFalse(
            (paths["root_dir"] / "tmp" / "resume-extract").exists()
        )
        self.assertEqual(
            list((paths["root_dir"] / "tmp").glob("fluffy-binpkgs.*")),
            [],
        )

    def test_decrypt_resume_file_rejects_unencrypted_literal_packet(
        self,
    ) -> None:
        marker_dir = self.tmp / "literal-src"
        marker_dir.mkdir()
        (marker_dir / "marker.txt").write_text("forged\n", encoding="utf-8")
        raw_tar = self.tmp / "literal.tar"
        subprocess.run(
            [
                "tar",
                "--create",
                "--file",
                str(raw_tar),
                "-C",
                str(marker_dir),
                "marker.txt",
            ],
            check=True,
            capture_output=True,
        )
        for label, extra in (
            ("compressed_store", []),
            ("uncompressed_store", ["--compress-algo", "none"]),
        ):
            with self.subTest(packet=label):
                literal_gpg = self.tmp / f"{label}.gpg"
                subprocess.run(
                    [
                        "gpg",
                        "--batch",
                        *extra,
                        "--homedir",
                        str(self.gnupg),
                        "--output",
                        str(literal_gpg),
                        "--store",
                        "--yes",
                        "--",
                        str(raw_tar),
                    ],
                    check=True,
                    capture_output=True,
                )

                # Stdin mode must fail before plaintext reaches stdout/tar.
                extract_dir = self.tmp / f"extract-{label}"
                extract_dir.mkdir()
                stdin_res = subprocess.run(
                    [
                        "bash",
                        "-c",
                        f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"'
                        '; export RESUME_ENCRYPTION_KEY="wrong-passphrase-test"'
                        f'; decrypt_resume_file - < "{literal_gpg}"'
                        f' | tar --directory="{extract_dir}" --extract'
                        ' --file="-"',
                    ],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertNotEqual(stdin_res.returncode, 0)
                self.assertIn(
                    "is not symmetrically encrypted",
                    stdin_res.stderr,
                )
                self.assertFalse((extract_dir / "marker.txt").exists())

                # File mode to stdout must fail and emit no plaintext.
                file_stdout = subprocess.run(
                    [
                        "bash",
                        "-c",
                        f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"'
                        '; export RESUME_ENCRYPTION_KEY="wrong-passphrase-test"'
                        f'; decrypt_resume_file "{literal_gpg}"',
                    ],
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(file_stdout.returncode, 0)
                self.assertEqual(file_stdout.stdout, b"")

                # File mode to output file must fail and remove output file.
                out_file = self.tmp / f"out-{label}.tar"
                out_file.write_bytes(b"stale-partial-output")
                file_out = subprocess.run(
                    [
                        "bash",
                        "-c",
                        f'set -euo pipefail; source "{REPO_ROOT}/lib/common.sh"'
                        '; export RESUME_ENCRYPTION_KEY="wrong-passphrase-test"'
                        f'; decrypt_resume_file "{literal_gpg}" "{out_file}"',
                    ],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertNotEqual(file_out.returncode, 0)
                self.assertFalse(out_file.exists())


if __name__ == "__main__":
    unittest.main()
