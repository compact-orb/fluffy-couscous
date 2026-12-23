#!/usr/bin/env python3
"""Unit and integration tests for lib/chroot_proc.py."""

from __future__ import annotations

import io
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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
sys.path.insert(0, str(REPO_ROOT / "lib"))

import chroot_proc  # noqa: E402


def make_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    root_target: Optional[str],
    exe_target: Optional[str] = "/usr/bin/sleep",
    cmdline: Optional[bytes] = None,
    fds: Optional[Dict[str, str]] = None,
    status: Optional[str] = None,
) -> Path:
    """Create a simulated /proc/<pid> directory tree."""
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    if root_target is not None:
        os.symlink(root_target, pdir / "root")
    if exe_target is not None:
        os.symlink(exe_target, pdir / "exe")
    if cmdline is not None:
        (pdir / "cmdline").write_bytes(cmdline)
    if status is not None:
        (pdir / "status").write_text(status, encoding="utf-8")
    fd_dir = pdir / "fd"
    fd_dir.mkdir(exist_ok=True)
    if fds:
        for fd_num, target in fds.items():
            os.symlink(target, fd_dir / fd_num)
    return pdir


class TestIsChrootProcess(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="chroot-proc-test-"))
        self.proc_root = self.tmp / "proc"
        self.proc_root.mkdir()
        self.chroot_dir = self.tmp / "chroot"
        self.chroot_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_matches_by_device_and_inode_via_symlink_alias(self) -> None:
        alias = self.tmp / "alias-root"
        os.symlink(self.chroot_dir, alias)
        pdir = make_fake_proc(self.proc_root, 100, root_target=str(alias))
        target_dev_ino = chroot_proc._stat_dev_ino(str(self.chroot_dir))
        self.assertTrue(
            chroot_proc.is_chroot_process(
                str(pdir), str(self.chroot_dir), target_dev_ino
            )
        )

    def test_matches_nested_chroot_by_readlink_prefix(self) -> None:
        nested = str(self.chroot_dir / "var" / "nested")
        pdir = make_fake_proc(self.proc_root, 101, root_target=nested)
        target_dev_ino = chroot_proc._stat_dev_ino(str(self.chroot_dir))
        self.assertTrue(
            chroot_proc.is_chroot_process(
                str(pdir), str(self.chroot_dir), target_dev_ino
            )
        )

    def test_does_not_match_sibling_prefix(self) -> None:
        sibling = self.tmp / "chroot2"
        sibling.mkdir()
        pdir = make_fake_proc(self.proc_root, 102, root_target=str(sibling))
        target_dev_ino = chroot_proc._stat_dev_ino(str(self.chroot_dir))
        self.assertFalse(
            chroot_proc.is_chroot_process(
                str(pdir), str(self.chroot_dir), target_dev_ino
            )
        )

    def test_missing_root_symlink_returns_false(self) -> None:
        pdir = make_fake_proc(self.proc_root, 103, root_target=None)
        target_dev_ino = chroot_proc._stat_dev_ino(str(self.chroot_dir))
        self.assertFalse(
            chroot_proc.is_chroot_process(
                str(pdir), str(self.chroot_dir), target_dev_ino
            )
        )


class TestWaitSafePoint(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="chroot-safe-test-"))
        self.proc_root = self.tmp / "proc"
        self.proc_root.mkdir()
        self.chroot_dir = self.tmp / "chroot"
        self.chroot_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_safe_point_immediate_when_only_safe_processes(self) -> None:
        make_fake_proc(
            self.proc_root,
            200,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ld.lld",
            fds={"0": "/dev/null", "3": "/build/work/foo.o"},
        )
        make_fake_proc(
            self.proc_root,
            201,
            root_target=str(self.chroot_dir),
            exe_target="/bin/bash",
            cmdline=b"/bin/bash\x00/usr/lib/portage/ebuild.sh\x00compile\x00",
            fds={"0": "/dev/null"},
        )
        sleeps: List[float] = []
        kills: List[Tuple[int, int]] = []

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            gpg_dir="",
            secureboot_dir="",
            proc_root=str(self.proc_root),
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(kills, [])

    def test_waits_for_unsafe_binary_and_ebuild_phase_and_fds(self) -> None:
        # Start with an unsafe wget process, remove it on sleep #1,
        # replace with unsafe ebuild.sh qmerge on sleep #1,
        # replace with unsafe binpkg FD on sleep #2,
        # replace with unsafe gpg_dir FD on sleep #3,
        # clear on sleep #4.
        p300 = make_fake_proc(
            self.proc_root,
            300,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/wget",
        )
        sleeps: List[float] = []

        def fake_sleep(interval: float) -> None:
            sleeps.append(interval)
            step = len(sleeps)
            if step == 1:
                shutil.rmtree(p300)
                make_fake_proc(
                    self.proc_root,
                    301,
                    root_target=str(self.chroot_dir),
                    exe_target="/bin/sh",
                    cmdline=b"sh\x00/usr/lib/portage/ebuild.sh\x00qmerge\x00",
                )
            elif step == 2:
                shutil.rmtree(self.proc_root / "301")
                make_fake_proc(
                    self.proc_root,
                    302,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/python3",
                    fds={"4": "/var/cache/binpkgs/app-misc/foo.gpkg.tar"},
                )
            elif step == 3:
                shutil.rmtree(self.proc_root / "302")
                make_fake_proc(
                    self.proc_root,
                    303,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/python3",
                    fds={"5": "/var/lib/portage/gnupg-sign/private.key"},
                )
            elif step == 4:
                shutil.rmtree(self.proc_root / "303")

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            gpg_dir="/var/lib/portage/gnupg-sign",
            secureboot_dir="/var/lib/portage/secureboot",
            proc_root=str(self.proc_root),
            max_attempts=10,
            poll_interval=0.5,
            kill_fn=lambda pid, sig: None,
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [0.5, 0.5, 0.5, 0.5])

    def test_waits_for_relocated_binpkgs_dir_fd(self) -> None:
        host_binpkgs = str(self.tmp / "host-binpkgs")
        p350 = make_fake_proc(
            self.proc_root,
            350,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/python3",
            fds={"4": f"{host_binpkgs}/upper/app-misc/foo.gpkg.tar"},
        )
        sleeps: List[float] = []

        def fake_sleep(interval: float) -> None:
            sleeps.append(interval)
            if p350.exists():
                shutil.rmtree(p350)

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            binpkgs_dir=host_binpkgs,
            proc_root=str(self.proc_root),
            max_attempts=5,
            poll_interval=0.5,
            kill_fn=lambda pid, sig: None,
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [0.5])

    def test_gpg_daemons_ignored_during_wait_then_terminated(self) -> None:
        # gpg-agent holds an FD under PORTAGE_GPG_DIR; it must NOT block
        # the safe-point wait, and must receive SIGTERM afterward.
        p_agent = make_fake_proc(
            self.proc_root,
            400,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg-agent",
            fds={"3": "/var/lib/portage/gnupg-sign/S.gpg-agent"},
        )
        p_sc = make_fake_proc(
            self.proc_root,
            401,
            root_target=str(self.chroot_dir / "nested"),
            exe_target="/usr/libexec/scdaemon",
        )
        kills: List[Tuple[int, int]] = []
        sleeps: List[float] = []

        def fake_kill(pid: int, sig: int) -> None:
            kills.append((pid, sig))
            if pid == 400:
                shutil.rmtree(p_agent)
            elif pid == 401:
                # Simulate scdaemon exiting on the first agent poll sleep.
                pass

        def fake_sleep(interval: float) -> None:
            sleeps.append(interval)
            if p_sc.exists():
                shutil.rmtree(p_sc)

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            gpg_dir="/var/lib/portage/gnupg-sign",
            secureboot_dir="/var/lib/portage/secureboot",
            proc_root=str(self.proc_root),
            kill_fn=fake_kill,
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            sorted(kills),
            [(400, signal.SIGTERM), (401, signal.SIGTERM)],
        )
        # Only one 0.2s agent sleep; zero 0.5s safe-point sleeps.
        self.assertEqual(sleeps, [0.2])

    def test_vanished_pid_during_kill_is_ignored(self) -> None:
        p_agent = make_fake_proc(
            self.proc_root,
            450,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/dirmngr",
        )

        def vanishing_kill(pid: int, sig: int) -> None:
            shutil.rmtree(p_agent)
            raise ProcessLookupError(3, "No such process")

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            kill_fn=vanishing_kill,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(rc, 0)

    def test_waits_for_ebuild_fetch_and_distfiles_fds(self) -> None:
        p460 = make_fake_proc(
            self.proc_root,
            460,
            root_target=str(self.chroot_dir),
            exe_target="/bin/bash",
            cmdline=b"/bin/bash\x00/usr/lib/portage/ebuild.sh\x00fetch\x00",
        )
        sleeps: List[float] = []

        def fake_sleep(interval: float) -> None:
            sleeps.append(interval)
            step = len(sleeps)
            if step == 1:
                shutil.rmtree(p460)
                make_fake_proc(
                    self.proc_root,
                    461,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/python3",
                    fds={"4": "/var/cache/distfiles/foo-1.0.tar.xz"},
                )
            elif step == 2:
                shutil.rmtree(self.proc_root / "461")

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            max_attempts=10,
            poll_interval=0.5,
            kill_fn=lambda pid, sig: None,
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [0.5, 0.5])

    def test_fails_closed_when_unsafe_process_remains_past_max_attempts(
        self,
    ) -> None:
        make_fake_proc(
            self.proc_root,
            470,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg",
            fds={"3": "/var/lib/portage/gnupg-sign/private.key"},
        )
        sleeps: List[float] = []
        kills: List[Tuple[int, int]] = []

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            gpg_dir="/var/lib/portage/gnupg-sign",
            secureboot_dir="/var/lib/portage/secureboot",
            proc_root=str(self.proc_root),
            max_attempts=2,
            poll_interval=0.5,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(sleeps, [0.5, 0.5])
        self.assertEqual(kills, [])

    def test_gpg_daemon_escalates_to_sigkill_and_succeeds(self) -> None:
        p_agent = make_fake_proc(
            self.proc_root,
            480,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg-agent",
        )
        kills: List[Tuple[int, int]] = []
        sleeps: List[float] = []

        def fake_kill(pid: int, sig: int) -> None:
            kills.append((pid, sig))
            if sig == signal.SIGKILL and p_agent.exists():
                shutil.rmtree(p_agent)

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            agent_attempts=2,
            agent_kill_attempts=3,
            agent_poll_interval=0.2,
            kill_fn=fake_kill,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            kills,
            [(480, signal.SIGTERM), (480, signal.SIGKILL)],
        )
        self.assertEqual(sleeps, [0.2, 0.2])

    def test_gpg_daemon_surviving_sigkill_returns_nonzero(self) -> None:
        make_fake_proc(
            self.proc_root,
            490,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg-agent",
        )
        kills: List[Tuple[int, int]] = []
        sleeps: List[float] = []

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            agent_attempts=2,
            agent_kill_attempts=2,
            agent_poll_interval=0.2,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(
            kills,
            [(490, signal.SIGTERM), (490, signal.SIGKILL)],
        )
        self.assertEqual(sleeps, [0.2, 0.2, 0.2, 0.2])


class TestKillChrootProcesses(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="chroot-kill-test-"))
        self.proc_root = self.tmp / "proc"
        self.proc_root.mkdir()
        self.chroot_dir = self.tmp / "chroot"
        self.chroot_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refuses_root_slash(self) -> None:
        make_fake_proc(self.proc_root, 500, root_target="/")
        kills: List[Tuple[int, int]] = []
        out = io.StringIO()
        rc = chroot_proc.kill_chroot_processes(
            "/",
            proc_root=str(self.proc_root),
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
            sleep_fn=lambda _: None,
            out=out,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(kills, [])
        self.assertEqual(out.getvalue(), "")

    def test_sigterm_clean_exit(self) -> None:
        make_fake_proc(
            self.proc_root,
            501,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/python3",
        )
        make_fake_proc(
            self.proc_root,
            502,
            root_target=str(self.chroot_dir / "nested"),
            exe_target=None,
        )
        kills: List[Tuple[int, int]] = []
        out = io.StringIO()

        def fake_kill(pid: int, sig: int) -> None:
            kills.append((pid, sig))
            target = self.proc_root / str(pid)
            if target.exists():
                shutil.rmtree(target)

        rc = chroot_proc.kill_chroot_processes(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            kill_fn=fake_kill,
            sleep_fn=lambda _: None,
            out=out,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            sorted(kills),
            [(501, signal.SIGTERM), (502, signal.SIGTERM)],
        )
        lines = out.getvalue().splitlines()
        self.assertIn(
            "WARN\tSending SIGTERM to chroot process 501 (python3)",
            lines,
        )
        self.assertIn(
            "WARN\tSending SIGTERM to chroot process 502 (unknown)",
            lines,
        )

    def test_sigkill_escalation_succeeds(self) -> None:
        p600 = make_fake_proc(
            self.proc_root,
            600,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/stubborn",
        )
        kills: List[Tuple[int, int]] = []
        sleeps: List[float] = []
        out = io.StringIO()

        def fake_kill(pid: int, sig: int) -> None:
            kills.append((pid, sig))
            if sig == signal.SIGKILL and p600.exists():
                shutil.rmtree(p600)

        rc = chroot_proc.kill_chroot_processes(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            term_attempts=3,
            kill_attempts=2,
            poll_interval=0.5,
            kill_fn=fake_kill,
            sleep_fn=sleeps.append,
            out=out,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            kills,
            [(600, signal.SIGTERM), (600, signal.SIGKILL)],
        )
        self.assertEqual(sleeps, [0.5, 0.5, 0.5, 0.5])
        lines = out.getvalue().splitlines()
        self.assertEqual(
            lines,
            [
                "WARN\tSending SIGTERM to chroot process 600 (stubborn)",
                "WARN\tChroot processes did not exit; sending SIGKILL",
                "WARN\tSending SIGKILL to chroot process 600 (stubborn)",
            ],
        )

    def test_persistent_process_returns_error(self) -> None:
        make_fake_proc(
            self.proc_root,
            700,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/immortal",
        )
        out = io.StringIO()
        rc = chroot_proc.kill_chroot_processes(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            term_attempts=2,
            kill_attempts=2,
            poll_interval=0.5,
            kill_fn=lambda pid, sig: None,
            sleep_fn=lambda _: None,
            out=out,
        )
        self.assertEqual(rc, 1)
        lines = out.getvalue().splitlines()
        self.assertEqual(
            lines[-1],
            "ERROR\tFailed to terminate all chroot processes for "
            f"{self.chroot_dir}",
        )


class TestCLIIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="chroot-cli-test-"))
        self.proc_root = self.tmp / "proc"
        self.proc_root.mkdir()
        self.chroot_dir = self.tmp / "chroot"
        self.chroot_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cli_wait_safe_point_and_kill_empty(self) -> None:
        helper = str(REPO_ROOT / "lib" / "chroot_proc.py")
        res_wait = subprocess.run(
            [
                sys.executable,
                helper,
                "wait-safe-point",
                "--gpg-dir",
                "",
                "--proc-root",
                str(self.proc_root),
                "--secureboot-dir",
                "",
                "--target-root",
                str(self.chroot_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_wait.returncode, 0, res_wait.stderr)

        res_kill = subprocess.run(
            [
                sys.executable,
                helper,
                "kill",
                "--proc-root",
                str(self.proc_root),
                "--target-root",
                str(self.chroot_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_kill.returncode, 0, res_kill.stderr)
        self.assertEqual(res_kill.stdout, "")

    def test_cli_wait_safe_point_fails_closed_for_gpg_and_agent(self) -> None:
        helper = str(REPO_ROOT / "lib" / "chroot_proc.py")
        proc_case1 = self.tmp / "proc-case1"
        proc_case1.mkdir()
        make_fake_proc(
            proc_case1,
            900001,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg",
            fds={"3": "/var/lib/portage/gnupg-sign/private.key"},
        )
        res1 = subprocess.run(
            [
                sys.executable,
                helper,
                "wait-safe-point",
                "--target-root",
                str(self.chroot_dir),
                "--proc-root",
                str(proc_case1),
                "--gpg-dir",
                "/var/lib/portage/gnupg-sign",
                "--secureboot-dir",
                "/var/lib/portage/secureboot",
                "--max-attempts",
                "2",
                "--poll-interval",
                "0",
                "--agent-attempts",
                "2",
                "--agent-poll-interval",
                "0",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res1.returncode, 0)

        proc_case2 = self.tmp / "proc-case2"
        proc_case2.mkdir()
        make_fake_proc(
            proc_case2,
            900002,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg-agent",
        )
        res2 = subprocess.run(
            [
                sys.executable,
                helper,
                "wait-safe-point",
                "--target-root",
                str(self.chroot_dir),
                "--proc-root",
                str(proc_case2),
                "--gpg-dir",
                "/var/lib/portage/gnupg-sign",
                "--secureboot-dir",
                "/var/lib/portage/secureboot",
                "--max-attempts",
                "2",
                "--poll-interval",
                "0",
                "--agent-attempts",
                "2",
                "--agent-poll-interval",
                "0",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res2.returncode, 0)

    def test_bash_kill_chroot_processes_streams_logs_and_exit_code(
        self,
    ) -> None:
        # Verify lib/common.sh's kill_chroot_processes streams WARN and ERROR
        # through log_warn/log_error and preserves non-zero exit codes under
        # set -euo pipefail.
        script = f"""
{bash_prelude(strict=True)}
# Verify python3 was added to required_commands
found_py=0
for cmd in "${{required_commands[@]}}"; do
    if [[ "${{cmd}}" == "python3" ]]; then
        found_py=1
        break
    fi
done
(( found_py == 1 ))

# Override python3 with a stub that emits WARN + ERROR and exits 1
python3() {{
    printf 'WARN\\tSending SIGTERM to chroot process 123 (bash)\\n'
    printf 'ERROR\\tFailed to terminate all chroot processes for /tmp/x\\n'
    return 1
}}

rc=0
kill_chroot_processes "{self.chroot_dir}" || rc="${{?}}"
printf 'RC=%s\\n' "${{rc}}"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("RC=1", res.stdout)
        self.assertIn(
            "WARNING: Sending SIGTERM to chroot process 123 (bash)",
            res.stderr,
        )
        self.assertIn(
            "ERROR: Failed to terminate all chroot processes for /tmp/x",
            res.stderr,
        )

    def test_bash_wait_for_criu_safe_point_invokes_helper_and_cleans_sockets(
        self,
    ) -> None:
        gnupg_dir = self.chroot_dir / "root" / ".gnupg"
        gnupg_dir.mkdir(parents=True)
        stale_sock = gnupg_dir / "S.gpg-agent"
        stale_sock.write_text("", encoding="utf-8")

        portage_gpg_dir = (
            self.chroot_dir / "var" / "lib" / "portage" / "gnupg-sign"
        )
        portage_gpg_dir.mkdir(parents=True)
        stale_portage_sock = portage_gpg_dir / "S.gpg-agent.extra"
        stale_portage_sock.write_text("", encoding="utf-8")

        args_log = self.tmp / "py-args.txt"
        host_binpkgs = self.tmp / "host-binpkgs"
        prelude = bash_prelude(
            strict=True,
            include_build=True,
            pre_source=f'BINPKGS_HOST_DIR="{host_binpkgs}"',
        )
        script = f"""
{prelude}
python3() {{
    printf '%s\\n' "${{@}}" > "{args_log}"
    return 0
}}

wait_for_criu_safe_point "{self.chroot_dir}"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        recorded = args_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            recorded,
            [
                f"{REPO_ROOT}/lib/chroot_proc.py",
                "wait-safe-point",
                "--binpkgs-dir",
                str(host_binpkgs),
                "--gpg-dir",
                "/var/lib/portage/gnupg-sign",
                "--secureboot-dir",
                "/var/lib/portage/secureboot",
                "--target-root",
                str(self.chroot_dir),
            ],
        )
        self.assertFalse(stale_sock.exists())
        self.assertFalse(stale_portage_sock.exists())

    def test_bash_wait_for_criu_safe_point_propagates_failure(self) -> None:
        gnupg_dir = self.chroot_dir / "root" / ".gnupg"
        gnupg_dir.mkdir(parents=True)
        stale_sock = gnupg_dir / "S.gpg-agent"
        stale_sock.write_text("", encoding="utf-8")

        script = f"""
{bash_prelude(strict=True, include_build=True)}
python3() {{
    return 1
}}

rc=0
wait_for_criu_safe_point "{self.chroot_dir}" || rc="${{?}}"
printf 'RC=%s\\n' "${{rc}}"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("RC=1", res.stdout)
        self.assertIn("Failed to reach CRIU safe point", res.stderr)
        self.assertTrue(stale_sock.exists())

    def test_bash_chroot_run_criu_aborts_dump_when_safe_point_fails(
        self,
    ) -> None:
        criu_log = self.tmp / "criu.log"
        kill_log = self.tmp / "kill.log"
        criu_dir = self.chroot_dir.parent / f".{self.chroot_dir.name}.criu"
        criu_dir.mkdir()
        (self.chroot_dir / "var" / "tmp").mkdir(parents=True)
        (self.chroot_dir / "var" / "tmp" / ".fluffy-chroot.log").write_text(
            "", encoding="utf-8"
        )

        script = f"""
{bash_prelude(strict=True, include_build=True)}
prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{
    local -n _d="$2"
    local -n _r="$3"
    _d=()
    _r=()
}}
SLEEP_PID=""
criu() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "{criu_log}"
    if [[ "$1" == "restore" ]]; then
        local pidfile="" prev="" arg
        for arg in "$@"; do
            if [[ "${{prev}}" == "--pidfile" ]]; then
                pidfile="${{arg}}"
            fi
            prev="${{arg}}"
        done
        sleep 30 < /dev/null > /dev/null 2>&1 &
        SLEEP_PID="$!"
        printf '%s\\n' "${{SLEEP_PID}}" > "${{pidfile}}"
        return 0
    fi
    return 0
}}
wait_for_criu_safe_point() {{
    return 1
}}
kill_chroot_processes() {{
    printf '%s\\n' "$1" >> "{kill_log}"
    if [[ -n "${{SLEEP_PID}}" ]]; then
        kill "${{SLEEP_PID}}" 2> /dev/null || true
    fi
    return 0
}}

CHROOT_CRIU_RESUME=1
CHROOT_TIMEOUT="1s"
rc=0
chroot_run_criu "{self.chroot_dir}" "true" || rc="${{?}}"
printf 'RC=%s\\n' "${{rc}}"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("RC=1", res.stdout)
        self.assertIn("Aborting CRIU dump", res.stderr)
        criu_calls = criu_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(c.startswith("restore ") for c in criu_calls))
        self.assertFalse(any(c.startswith("dump ") for c in criu_calls))
        self.assertEqual(
            kill_log.read_text(encoding="utf-8").splitlines(),
            [str(self.chroot_dir.resolve())],
        )
        self.assertFalse(criu_dir.exists())

    def _run_criu_resume_and_dump(
        self,
        *,
        criu_verbosity: Optional[str] = None,
        dump_rc: int = 0,
        dump_log_text: str = "dump log line",
    ) -> Tuple[subprocess.CompletedProcess[str], Path, List[str]]:
        criu_log = self.tmp / "criu-calls.log"
        criu_log.unlink(missing_ok=True)
        criu_dir = self.chroot_dir.parent / f".{self.chroot_dir.name}.criu"
        shutil.rmtree(criu_dir, ignore_errors=True)
        criu_dir.mkdir()
        (self.chroot_dir / "var" / "tmp").mkdir(parents=True, exist_ok=True)
        (self.chroot_dir / "var" / "tmp" / ".fluffy-chroot.log").write_text(
            "", encoding="utf-8"
        )
        env_line = "unset CRIU_VERBOSITY"
        if criu_verbosity is not None:
            env_line = f'CRIU_VERBOSITY="{criu_verbosity}"'

        script = f"""
{bash_prelude(strict=True, include_build=True)}
prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{
    local -n _d="$2"
    local -n _r="$3"
    _d=()
    _r=()
}}
SLEEP_PID=""
criu() {{
    local IFS=' '
    printf '%s\\n' "$*" >> "{criu_log}"
    local pidfile="" images_dir="" prev="" arg
    for arg in "$@"; do
        if [[ "${{prev}}" == "--pidfile" ]]; then
            pidfile="${{arg}}"
        elif [[ "${{prev}}" == "--images-dir" ]]; then
            images_dir="${{arg}}"
        fi
        prev="${{arg}}"
    done
    if [[ "$1" == "restore" ]]; then
        : > "${{images_dir}}/restore.log"
        sleep 30 < /dev/null > /dev/null 2>&1 &
        SLEEP_PID="$!"
        printf '%s\\n' "${{SLEEP_PID}}" > "${{pidfile}}"
        return 0
    fi
    if [[ "$1" == "dump" ]]; then
        printf '%s\\n' "{dump_log_text}" > "${{images_dir}}/dump.log"
        printf 'img\\n' > "${{images_dir}}/core-1.img"
        if [[ "{dump_rc}" == "0" && -n "${{SLEEP_PID}}" ]]; then
            kill "${{SLEEP_PID}}" 2> /dev/null || true
        fi
        return {dump_rc}
    fi
    return 0
}}
wait_for_criu_safe_point() {{ return 0; }}
kill_chroot_processes() {{
    if [[ -n "${{SLEEP_PID}}" ]]; then
        kill "${{SLEEP_PID}}" 2> /dev/null || true
    fi
    return 0
}}

{env_line}
CHROOT_CRIU_RESUME=1
CHROOT_TIMEOUT="1s"
rc=0
chroot_run_criu "{self.chroot_dir}" "true" || rc="${{?}}"
printf 'RC=%s\\n' "${{rc}}"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        calls = (
            criu_log.read_text(encoding="utf-8").splitlines()
            if criu_log.exists()
            else []
        )
        return res, criu_dir, calls

    def test_bash_chroot_run_criu_default_verbosity_and_dump_log_cleanup(
        self,
    ) -> None:
        res, criu_dir, calls = self._run_criu_resume_and_dump()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("RC=124", res.stdout)
        self.assertNotIn("Invalid CRIU_VERBOSITY", res.stderr)
        restore_calls = [c for c in calls if c.startswith("restore ")]
        dump_calls = [c for c in calls if c.startswith("dump ")]
        self.assertEqual(len(restore_calls), 1)
        self.assertEqual(len(dump_calls), 1)
        self.assertIn("--verbosity=2", restore_calls[0])
        self.assertIn("--verbosity=2", dump_calls[0])
        self.assertFalse((criu_dir / "dump.log").exists())
        self.assertTrue((criu_dir / "core-1.img").exists())

    def test_bash_chroot_run_criu_verbosity_override_and_invalid_fallback(
        self,
    ) -> None:
        res_override, _, calls_override = self._run_criu_resume_and_dump(
            criu_verbosity="4"
        )
        self.assertEqual(res_override.returncode, 0, res_override.stderr)
        self.assertIn("RC=124", res_override.stdout)
        self.assertNotIn("Invalid CRIU_VERBOSITY", res_override.stderr)
        for call in calls_override:
            self.assertIn("--verbosity=4", call)

        res_invalid, _, calls_invalid = self._run_criu_resume_and_dump(
            criu_verbosity="9"
        )
        self.assertEqual(res_invalid.returncode, 0, res_invalid.stderr)
        self.assertIn("RC=124", res_invalid.stdout)
        self.assertIn("Invalid CRIU_VERBOSITY '9'; using 2", res_invalid.stderr)
        for call in calls_invalid:
            self.assertIn("--verbosity=2", call)

    def test_bash_chroot_run_criu_failed_dump_tails_dump_log(self) -> None:
        res, criu_dir, _ = self._run_criu_resume_and_dump(
            dump_rc=1,
            dump_log_text="fatal criu dump failure",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("RC=1", res.stdout)
        self.assertIn("fatal criu dump failure", res.stderr)
        self.assertFalse(criu_dir.exists())

    def test_bash_chroot_run_criu_retains_restore_log_on_nonzero_exit(
        self,
    ) -> None:
        criu_dir = self.chroot_dir.parent / f".{self.chroot_dir.name}.criu"
        criu_dir.mkdir()
        var_tmp = self.chroot_dir / "var" / "tmp"
        var_tmp.mkdir(parents=True)
        (var_tmp / ".fluffy-chroot.log").write_text("", encoding="utf-8")
        exit_file = var_tmp / ".fluffy-chroot.exit"
        tail_args_log = self.tmp / "tail-args.log"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        real_tail = shutil.which("tail")
        self.assertIsNotNone(real_tail)
        tail_shim = bin_dir / "tail"
        tail_shim.write_text(
            "#!/bin/bash\n"
            f'printf "%s\\n" "$*" >> "{tail_args_log}"\n'
            f'exec "{real_tail}" "$@"\n',
            encoding="utf-8",
        )
        tail_shim.chmod(0o755)

        prelude = bash_prelude(
            strict=True,
            include_build=True,
            pre_source=f'export PATH="{bin_dir}:${{PATH}}"',
        )
        script = f"""
{prelude}
prepare_criu_chroot_filesystem() {{ :; }}
collect_criu_ext_mount_maps() {{
    local -n _d="$2"
    local -n _r="$3"
    _d=()
    _r=()
}}
criu() {{
    local pidfile="" images_dir="" prev="" arg
    for arg in "$@"; do
        if [[ "${{prev}}" == "--pidfile" ]]; then
            pidfile="${{arg}}"
        elif [[ "${{prev}}" == "--images-dir" ]]; then
            images_dir="${{arg}}"
        fi
        prev="${{arg}}"
    done
    : > "${{images_dir}}/restore.log"
    (
        sleep 0.2
        printf '2\\n' > "{exit_file}"
    ) < /dev/null > /dev/null 2>&1 &
    printf '%s\\n' "$!" > "${{pidfile}}"
    return 0
}}

CHROOT_CRIU_RESUME=1
unset CHROOT_TIMEOUT
rc=0
chroot_run_criu "{self.chroot_dir}" "true" || rc="${{?}}"
printf 'RC=%s\\n' "${{rc}}"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("RC=2", res.stdout)
        self.assertTrue((criu_dir / "restore.log").exists())
        self.assertIn("CRIU restore log output:", res.stderr)
        tail_calls = tail_args_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(
            any("--lines=0" in call for call in tail_calls),
            f"Expected --lines=0 tail call for resumed run, got: {tail_calls}",
        )

    def test_bash_upload_portage_failure_logs_includes_emerge_fetch_log(
        self,
    ) -> None:
        log_dir = self.chroot_dir / "var" / "log"
        log_dir.mkdir(parents=True)
        fetch_log = log_dir / "emerge-fetch.log"
        fetch_lines = [f"fetch line {i}" for i in range(1, 61)]
        fetch_log.write_text("\n".join(fetch_lines) + "\n", encoding="utf-8")

        tar_args_log = self.tmp / "tar-args.txt"
        script = f"""
{bash_prelude(strict=True, include_build=True)}
STAGE_DIR="{self.chroot_dir}"
tar() {{
    printf '%s\\n' "${{@}}" > "{tar_args_log}"
    return 0
}}

upload_portage_failure_logs 1
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(
            "=== Last 50 lines of Portage emerge-fetch.log ===",
            res.stderr,
        )
        self.assertNotIn("fetch line 10\n", res.stderr)
        self.assertIn("fetch line 11\n", res.stderr)
        self.assertIn("fetch line 60\n", res.stderr)
        recorded = tar_args_log.read_text(encoding="utf-8").splitlines()
        expected_rel = str(fetch_log).lstrip("/")
        self.assertIn(expected_rel, recorded)


class TestStageMakeConf(unittest.TestCase):
    def test_stage_make_conf_enables_parallel_fetch(self) -> None:
        stage_configs = (
            REPO_ROOT / "portage" / "stage1" / "make.conf",
            REPO_ROOT / "portage" / "stage3" / "make.conf",
        )
        for config_path in stage_configs:
            content = config_path.read_text(encoding="utf-8")
            match = re.search(
                r'^FEATURES="([^"]*)"$', content, flags=re.MULTILINE
            )
            self.assertIsNotNone(match, f"Missing FEATURES in {config_path}")
            assert match is not None
            flags = match.group(1).split()
            self.assertNotIn(
                "-parallel-fetch",
                flags,
                f"Unexpected -parallel-fetch in {config_path}",
            )
            self.assertEqual(
                flags,
                sorted(flags),
                f"FEATURES not sorted alphabetically in {config_path}",
            )


class TestCompilerDrainAndResume(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="chroot-drain-test-"))
        self.proc_root = self.tmp / "proc"
        self.proc_root.mkdir()
        self.chroot_dir = self.tmp / "chroot"
        self.chroot_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_is_compiler_exe_matches_frontends_only(self) -> None:
        for exe in (
            "clang",
            "clang++",
            "clang-23",
            "clang++-23",
            "x86_64-pc-linux-gnu-clang-23",
            "cc1",
            "cc1plus",
            "gcc",
            "g++-16",
        ):
            self.assertTrue(
                chroot_proc._is_compiler_exe(exe),
                f"Expected compiler match for {exe}",
            )
        for exe in (
            "",
            "ld.lld",
            "llvm-ar",
            "clang-format",
            "clang-tidy",
            "ninja",
            "make",
            "python3",
        ):
            self.assertFalse(
                chroot_proc._is_compiler_exe(exe),
                f"Unexpected compiler match for {exe}",
            )
        self.assertFalse(chroot_proc._is_active_compiler("clang-23", "Z"))
        self.assertFalse(chroot_proc._is_active_compiler("clang-23", "X"))
        self.assertTrue(chroot_proc._is_active_compiler("clang-23", "R"))

    def test_wait_safe_point_pauses_drivers_and_drains_compilers(
        self,
    ) -> None:
        # ninja (100) -> clang++ (200) -> clang-23 (201), plus sh (150) -> cc1
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            200,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang++",
            status="State:\tS (sleeping)\nPPid:\t100\n",
        )
        make_fake_proc(
            self.proc_root,
            201,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang-23",
            status="State:\tR (running)\nPPid:\t200\n",
        )
        make_fake_proc(
            self.proc_root,
            150,
            root_target=str(self.chroot_dir),
            exe_target="/bin/sh",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            250,
            root_target=str(self.chroot_dir),
            exe_target="/usr/libexec/gcc/cc1plus",
            status="State:\tR (running)\nPPid:\t150\n",
        )

        signals: List[Tuple[int, int]] = []
        polls = 0

        def fake_kill(pid: int, sig: int) -> None:
            signals.append((pid, sig))

        def fake_sleep(_: float) -> None:
            nonlocal polls
            polls += 1
            if polls == 1:
                # clang-23 exits, clang++ becomes zombie, cc1plus exits
                shutil.rmtree(self.proc_root / "201")
                (self.proc_root / "200" / "status").write_text(
                    "State:\tZ (zombie)\nPPid:\t100\n", encoding="utf-8"
                )
                shutil.rmtree(self.proc_root / "250")

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            compiler_drain_attempts=5,
            kill_fn=fake_kill,
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(polls, 1)
        # Drivers (ninja=100, sh=150) paused; compilers never stopped
        self.assertIn((100, signal.SIGSTOP), signals)
        self.assertIn((150, signal.SIGSTOP), signals)
        for comp_pid in (200, 201, 250):
            self.assertNotIn((comp_pid, signal.SIGSTOP), signals)
        self.assertNotIn((100, signal.SIGCONT), signals)
        self.assertNotIn((150, signal.SIGCONT), signals)

    def test_wait_safe_point_resumes_drivers_on_drain_timeout(self) -> None:
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            200,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang-23",
            status="State:\tR (running)\nPPid:\t100\n",
        )

        signals: List[Tuple[int, int]] = []
        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            compiler_drain_attempts=2,
            kill_fn=lambda pid, sig: signals.append((pid, sig)),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            signals,
            [(100, signal.SIGSTOP), (100, signal.SIGCONT)],
        )

    def test_resume_chroot_processes_only_signals_stopped_chroot_tasks(
        self,
    ) -> None:
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tT (stopped)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            101,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/sleep",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            102,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang-23",
            status="State:\tZ (zombie)\nPPid:\t100\n",
        )
        make_fake_proc(
            self.proc_root,
            103,
            root_target="/",
            exe_target="/usr/bin/ninja",
            status="State:\tT (stopped)\nPPid:\t1\n",
        )

        signals: List[Tuple[int, int]] = []
        rc = chroot_proc.resume_chroot_processes(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            kill_fn=lambda pid, sig: signals.append((pid, sig)),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(signals, [(100, signal.SIGCONT)])
        self.assertEqual(
            chroot_proc.resume_chroot_processes(
                "/",
                proc_root=str(self.proc_root),
                kill_fn=lambda pid, sig: signals.append((pid, sig)),
            ),
            0,
        )
        self.assertEqual(signals, [(100, signal.SIGCONT)])

    def test_bash_criu_restore_invokes_resume_helper(self) -> None:
        criu_dir = self.tmp / "criu-images"
        criu_dir.mkdir()
        (self.chroot_dir / "var" / "tmp").mkdir(parents=True)
        py_args_log = self.tmp / "py-args.txt"

        script = f"""
{bash_prelude(strict=True, include_build=True)}
criu() {{
    local pidfile="" prev="" arg
    for arg in "$@"; do
        if [[ "${{prev}}" == "--pidfile" ]]; then
            pidfile="${{arg}}"
        fi
        prev="${{arg}}"
    done
    printf '4242\\n' > "${{pidfile}}"
    return 0
}}
python3() {{
    printf '%s\\n' "${{@}}" > "{py_args_log}"
    return 0
}}

declare -a restore_args=()
ns_pid=""
_criu_restore_chroot "{self.chroot_dir}" "{criu_dir}" 2 restore_args ns_pid
printf 'PID=%s\\n' "${{ns_pid}}"
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("PID=4242", res.stdout)
        recorded = py_args_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            recorded,
            [
                f"{REPO_ROOT}/lib/chroot_proc.py",
                "resume",
                "--target-root",
                str(self.chroot_dir),
            ],
        )

    def test_wait_safe_point_rechecks_unsafe_process_after_drain_and_retries(
        self,
    ) -> None:
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            200,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang-23",
            status="State:\tR (running)\nPPid:\t100\n",
        )

        signals: List[Tuple[int, int]] = []
        sleeps = 0

        def fake_sleep(_: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                # Compiler exits during drain while a parallel job runs gpg.
                shutil.rmtree(self.proc_root / "200")
                make_fake_proc(
                    self.proc_root,
                    300,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/gpg",
                    fds={"3": "/var/cache/binpkgs/app/foo.gpkg.tar"},
                )
            elif sleeps == 2:
                # Unsafe process clears on retry.
                shutil.rmtree(self.proc_root / "300")

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            max_attempts=5,
            compiler_drain_attempts=5,
            kill_fn=lambda pid, sig: signals.append((pid, sig)),
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, 2)
        self.assertEqual(
            signals,
            [
                (100, signal.SIGSTOP),
                (100, signal.SIGCONT),
                (100, signal.SIGSTOP),
            ],
        )

    def test_wait_safe_point_fails_closed_when_post_drain_unsafe_persists(
        self,
    ) -> None:
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            200,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang-23",
            status="State:\tR (running)\nPPid:\t100\n",
        )

        signals: List[Tuple[int, int]] = []
        sleeps = 0

        def fake_sleep(_: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                shutil.rmtree(self.proc_root / "200")
                make_fake_proc(
                    self.proc_root,
                    300,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/gpg",
                    fds={"3": "/var/cache/binpkgs/app/foo.gpkg.tar"},
                )

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            max_attempts=2,
            compiler_drain_attempts=5,
            kill_fn=lambda pid, sig: signals.append((pid, sig)),
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 1)
        # 1 drain sleep + 2 safe-point retry sleeps.
        self.assertEqual(sleeps, 3)
        self.assertEqual(
            signals,
            [(100, signal.SIGSTOP), (100, signal.SIGCONT)],
        )

    def test_wait_safe_point_fails_closed_on_unsafe_after_drain_timeout(
        self,
    ) -> None:
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            200,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang-23",
            status="State:\tR (running)\nPPid:\t100\n",
        )

        signals: List[Tuple[int, int]] = []
        sleeps = 0

        def fake_sleep(_: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                make_fake_proc(
                    self.proc_root,
                    300,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/wget",
                )

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            max_attempts=2,
            compiler_drain_attempts=2,
            kill_fn=lambda pid, sig: signals.append((pid, sig)),
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 1)
        # Drain timeout already resumed driver 100; no duplicate SIGCONT.
        self.assertEqual(
            signals,
            [(100, signal.SIGSTOP), (100, signal.SIGCONT)],
        )

    def test_wait_safe_point_rechecks_unsafe_after_stop_gpg_daemons(
        self,
    ) -> None:
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        p_agent = make_fake_proc(
            self.proc_root,
            400,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg-agent",
        )

        signals: List[Tuple[int, int]] = []
        sleeps: List[float] = []

        def fake_kill(pid: int, sig: int) -> None:
            signals.append((pid, sig))
            if pid == 400 and sig == signal.SIGTERM and p_agent.exists():
                # Agent exits, while a parallel job starts curl.
                shutil.rmtree(p_agent)
                make_fake_proc(
                    self.proc_root,
                    500,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/curl",
                )

        def fake_sleep(interval: float) -> None:
            sleeps.append(interval)
            p_curl = self.proc_root / "500"
            if p_curl.exists():
                shutil.rmtree(p_curl)

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            max_attempts=3,
            compiler_drain_attempts=5,
            kill_fn=fake_kill,
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [0.5])
        self.assertEqual(
            signals,
            [
                (100, signal.SIGSTOP),
                (400, signal.SIGTERM),
                (100, signal.SIGCONT),
                (100, signal.SIGSTOP),
            ],
        )

    def test_wait_safe_point_fails_closed_when_post_gpg_unsafe_persists(
        self,
    ) -> None:
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        p_agent = make_fake_proc(
            self.proc_root,
            400,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/gpg-agent",
        )

        signals: List[Tuple[int, int]] = []
        sleeps: List[float] = []

        def fake_kill(pid: int, sig: int) -> None:
            signals.append((pid, sig))
            if pid == 400 and sig == signal.SIGTERM and p_agent.exists():
                shutil.rmtree(p_agent)
                make_fake_proc(
                    self.proc_root,
                    500,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/curl",
                )

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            max_attempts=2,
            compiler_drain_attempts=5,
            kill_fn=fake_kill,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(sleeps, [0.5, 0.5])
        self.assertEqual(
            signals,
            [
                (100, signal.SIGSTOP),
                (400, signal.SIGTERM),
                (100, signal.SIGCONT),
            ],
        )

    def test_wait_safe_point_fails_closed_when_zero_attempts_left_post_drain(
        self,
    ) -> None:
        p_fetch = make_fake_proc(
            self.proc_root,
            150,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/wget",
        )
        make_fake_proc(
            self.proc_root,
            100,
            root_target=str(self.chroot_dir),
            exe_target="/usr/bin/ninja",
            status="State:\tS (sleeping)\nPPid:\t1\n",
        )
        make_fake_proc(
            self.proc_root,
            200,
            root_target=str(self.chroot_dir),
            exe_target="/usr/lib/llvm/23/bin/clang-23",
            status="State:\tR (running)\nPPid:\t100\n",
        )

        signals: List[Tuple[int, int]] = []
        sleeps = 0

        def fake_sleep(_: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                # Pre-drain unsafe clears on the last available attempt.
                shutil.rmtree(p_fetch)
            elif sleeps == 2:
                # During drain, compiler exits and a new unsafe process starts.
                shutil.rmtree(self.proc_root / "200")
                make_fake_proc(
                    self.proc_root,
                    300,
                    root_target=str(self.chroot_dir),
                    exe_target="/usr/bin/gpg",
                )

        rc = chroot_proc.wait_safe_point(
            str(self.chroot_dir),
            proc_root=str(self.proc_root),
            max_attempts=1,
            compiler_drain_attempts=5,
            kill_fn=lambda pid, sig: signals.append((pid, sig)),
            sleep_fn=fake_sleep,
        )
        self.assertEqual(rc, 1)
        # 1 pre-drain sleep + 1 drain sleep; zero extra sleeps after budget=0.
        self.assertEqual(sleeps, 2)
        self.assertEqual(
            signals,
            [(100, signal.SIGSTOP), (100, signal.SIGCONT)],
        )

    def test_bash_criu_restore_fails_closed_when_resume_fails(self) -> None:
        criu_dir = self.tmp / "criu-images"
        criu_dir.mkdir()
        (self.chroot_dir / "var" / "tmp").mkdir(parents=True)
        killed_log = self.tmp / "killed-root.txt"

        script = f"""
{bash_prelude(strict=True, include_build=True)}
criu() {{
    local pidfile="" prev="" arg
    for arg in "$@"; do
        if [[ "${{prev}}" == "--pidfile" ]]; then
            pidfile="${{arg}}"
        fi
        prev="${{arg}}"
    done
    printf '4242\\n' > "${{pidfile}}"
    return 0
}}
python3() {{
    return 1
}}
kill_chroot_processes() {{
    printf '%s\\n' "${{1}}" > "{killed_log}"
    return 0
}}

declare -a restore_args=()
ns_pid=""
_criu_restore_chroot "{self.chroot_dir}" "{criu_dir}" 2 restore_args ns_pid
"""
        res = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn(
            f"ERROR: Failed to resume stopped chroot processes for "
            f"{self.chroot_dir}",
            res.stderr,
        )
        self.assertEqual(
            killed_log.read_text(encoding="utf-8").strip(),
            str(self.chroot_dir),
        )


if __name__ == "__main__":
    unittest.main()
