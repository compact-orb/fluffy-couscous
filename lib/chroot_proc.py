#!/usr/bin/env python3
"""Fast /proc scanning helper for chroot safe-point waiting and cleanup."""

from __future__ import annotations

import argparse
import os
import re
import signal
import sys
import time
from typing import Callable, Dict, Iterator, Optional, Sequence, Set, TextIO
from typing import Tuple

GPG_DAEMONS = frozenset({"gpg-agent", "scdaemon", "dirmngr"})
BUILD_DRIVER_BINARIES = frozenset({"ninja", "make", "gmake", "samu"})
_COMPILER_EXE_RE = re.compile(
    r"^(?:[a-z0-9_.-]+-)?(?:clang(?:\+\+)?(?:-[0-9]+)?|"
    r"cc1(?:plus|obj|objplus)?|gcc(?:-[0-9]+)?|g\+\+(?:-[0-9]+)?)$"
)
UNSAFE_BINARIES = frozenset({"gpg", "gpgsm", "wget", "curl", "aria2c"})
SHELL_BINARIES = frozenset({"bash", "sh"})
UNSAFE_EBUILD_PHASES = (
    "fetch",
    "pretend",
    "setup",
    "qmerge",
    "preinst",
    "postinst",
    "prerm",
    "postrm",
)
BASE_UNSAFE_FD_SUBSTRINGS = (
    "/var/cache/binpkgs",
    "/var/cache/distfiles",
    "/build/binpkgs/",
)


def _normalize_target_root(target_root: str) -> str:
    if not target_root:
        return ""
    stripped = target_root.rstrip("/")
    return stripped if stripped else "/"


def _stat_dev_ino(path: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def is_chroot_process(
    proc_dir: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]] = None,
) -> bool:
    """Return True if proc_dir is a process rooted at or under target_root."""
    root_path = os.path.join(proc_dir, "root")
    if target_dev_ino is not None:
        try:
            st = os.stat(root_path)
            if (st.st_dev, st.st_ino) == target_dev_ino:
                return True
        except OSError:
            pass

    try:
        root_link = os.readlink(root_path)
    except OSError:
        return False

    if root_link == target_root:
        return True
    target_prefix = "/" if target_root == "/" else f"{target_root}/"
    return root_link.startswith(target_prefix)


def _read_exe_basename(proc_dir: str) -> str:
    try:
        return os.path.basename(os.readlink(os.path.join(proc_dir, "exe")))
    except OSError:
        return ""


def _read_cmdline(proc_dir: str) -> str:
    try:
        with open(os.path.join(proc_dir, "cmdline"), "rb") as fh:
            raw = fh.read()
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace").replace("\x00", " ")


def _read_proc_status(proc_dir: str) -> Tuple[str, Optional[int]]:
    state = ""
    ppid: Optional[int] = None
    try:
        with open(
            os.path.join(proc_dir, "status"), "r", encoding="utf-8",
            errors="replace",
        ) as fh:
            for line in fh:
                if line.startswith("State:"):
                    parts = line.split(None, 2)
                    if len(parts) >= 2 and parts[1]:
                        state = parts[1][0]
                elif line.startswith("PPid:"):
                    parts = line.split(None, 2)
                    if len(parts) >= 2 and parts[1].isdigit():
                        ppid = int(parts[1])
                if state and ppid is not None:
                    break
    except OSError:
        return "", None
    return state, ppid


def _is_compiler_exe(exe: str) -> bool:
    return bool(exe and _COMPILER_EXE_RE.match(exe))


def _is_active_compiler(exe: str, state: str) -> bool:
    if state in ("Z", "X"):
        return False
    return _is_compiler_exe(exe)


def iter_chroot_processes(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]] = None,
) -> Iterator[Tuple[int, str]]:
    """Yield (pid, proc_dir) for numeric /proc entries inside target_root."""
    try:
        with os.scandir(proc_root) as entries:
            for entry in entries:
                name = entry.name
                if not (name.isascii() and name.isdigit()):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                proc_dir = entry.path
                if is_chroot_process(proc_dir, target_root, target_dev_ino):
                    yield int(name), proc_dir
    except OSError:
        return


def _has_unsafe_fd(proc_dir: str, fd_substrings: Tuple[str, ...]) -> bool:
    fd_dir = os.path.join(proc_dir, "fd")
    try:
        with os.scandir(fd_dir) as entries:
            for entry in entries:
                try:
                    fd_target = os.readlink(entry.path)
                except OSError:
                    continue
                for substr in fd_substrings:
                    if substr in fd_target:
                        return True
    except OSError:
        return False
    return False


def has_unsafe_process(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]],
    fd_substrings: Tuple[str, ...],
) -> bool:
    """Return True if any chroot process is in an unsafe state for CRIU dump."""
    for _, proc_dir in iter_chroot_processes(
        proc_root, target_root, target_dev_ino
    ):
        exe = _read_exe_basename(proc_dir)
        if exe in GPG_DAEMONS:
            continue
        if exe in UNSAFE_BINARIES:
            return True
        if exe in SHELL_BINARIES:
            cmdline = _read_cmdline(proc_dir)
            if "ebuild.sh" in cmdline and any(
                phase in cmdline for phase in UNSAFE_EBUILD_PHASES
            ):
                return True
        if _has_unsafe_fd(proc_dir, fd_substrings):
            return True
    return False


def _build_fd_substrings(
    gpg_dir: str,
    secureboot_dir: str,
    binpkgs_dir: str = "",
) -> Tuple[str, ...]:
    substrings = list(BASE_UNSAFE_FD_SUBSTRINGS)
    if binpkgs_dir:
        substrings.append(binpkgs_dir)
    if gpg_dir:
        substrings.append(gpg_dir)
    if secureboot_dir:
        substrings.append(secureboot_dir)
    return tuple(substrings)


def _gpg_daemon_pids(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]],
) -> list[int]:
    return [
        pid
        for pid, proc_dir in iter_chroot_processes(
            proc_root, target_root, target_dev_ino
        )
        if _read_exe_basename(proc_dir) in GPG_DAEMONS
    ]


def _stop_gpg_daemons(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]],
    *,
    agent_attempts: int,
    agent_kill_attempts: int,
    agent_poll_interval: float,
    kill_fn: Callable[[int, int], None],
    sleep_fn: Callable[[float], None],
) -> int:
    for sig, attempts in (
        (signal.SIGTERM, agent_attempts),
        (signal.SIGKILL, agent_kill_attempts),
    ):
        daemons = _gpg_daemon_pids(proc_root, target_root, target_dev_ino)
        if not daemons:
            return 0
        for pid in daemons:
            try:
                kill_fn(pid, sig)
            except OSError:
                pass
        for _ in range(attempts):
            if not _gpg_daemon_pids(proc_root, target_root, target_dev_ino):
                return 0
            sleep_fn(agent_poll_interval)
    return 1 if _gpg_daemon_pids(proc_root, target_root, target_dev_ino) else 0


def _snapshot_chroot_procs(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]],
) -> Dict[int, Tuple[str, str, Optional[int]]]:
    procs: Dict[int, Tuple[str, str, Optional[int]]] = {}
    for pid, proc_dir in iter_chroot_processes(
        proc_root, target_root, target_dev_ino
    ):
        exe = _read_exe_basename(proc_dir)
        state, ppid = _read_proc_status(proc_dir)
        procs[pid] = (exe, state, ppid)
    return procs


def _find_non_compiler_ancestor(
    pid: int,
    procs: Dict[int, Tuple[str, str, Optional[int]]],
) -> Optional[int]:
    visited: Set[int] = {pid}
    cur = procs[pid][2]
    while cur is not None and cur in procs and cur not in visited:
        visited.add(cur)
        exe, state, parent_pid = procs[cur]
        if state not in ("Z", "X") and not _is_compiler_exe(exe):
            return cur
        cur = parent_pid
    return None


def _resume_pids(
    pids: Set[int],
    kill_fn: Callable[[int, int], None],
) -> None:
    for pid in pids:
        try:
            kill_fn(pid, signal.SIGCONT)
        except OSError:
            pass


def _drain_compilers(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]],
    *,
    drain_attempts: int,
    poll_interval: float,
    kill_fn: Callable[[int, int], None],
    sleep_fn: Callable[[float], None],
) -> Set[int]:
    """SIGSTOP build drivers and wait for active compilers to exit.

    Returns the set of PIDs left stopped for CRIU dump (empty if none were
    stopped or if draining timed out and stopped PIDs were resumed).
    """
    if drain_attempts <= 0:
        return set()

    stopped_pids: Set[int] = set()

    def pause_drivers(
        procs: Dict[int, Tuple[str, str, Optional[int]]],
    ) -> list[int]:
        active_compilers: list[int] = []
        stop_targets: Set[int] = set()
        for pid, (exe, state, _) in procs.items():
            if state in ("Z", "X"):
                continue
            if exe in BUILD_DRIVER_BINARIES:
                stop_targets.add(pid)
            if _is_active_compiler(exe, state):
                active_compilers.append(pid)
                ancestor = _find_non_compiler_ancestor(pid, procs)
                if ancestor is not None:
                    stop_targets.add(ancestor)
        for pid in stop_targets - stopped_pids:
            try:
                kill_fn(pid, signal.SIGSTOP)
                stopped_pids.add(pid)
            except OSError:
                pass
        return active_compilers

    procs = _snapshot_chroot_procs(proc_root, target_root, target_dev_ino)
    active = pause_drivers(procs)
    if not active:
        return stopped_pids

    for _ in range(drain_attempts):
        sleep_fn(poll_interval)
        procs = _snapshot_chroot_procs(proc_root, target_root, target_dev_ino)
        active = pause_drivers(procs)
        if not active:
            return stopped_pids

    # Drain timed out (e.g. pipe-buffer stall or long TU): resume paused
    # drivers so CRIU dump proceeds without leaving deadlocked tasks.
    _resume_pids(stopped_pids, kill_fn)
    return set()


def _wait_until_safe(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]],
    fd_substrings: Tuple[str, ...],
    *,
    remaining_attempts: int,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
) -> Tuple[bool, int]:
    """Poll until no unsafe process is active or remaining_attempts ends."""
    while remaining_attempts > 0:
        if not has_unsafe_process(
            proc_root, target_root, target_dev_ino, fd_substrings
        ):
            return True, remaining_attempts
        sleep_fn(poll_interval)
        remaining_attempts -= 1
    is_safe = not has_unsafe_process(
        proc_root, target_root, target_dev_ino, fd_substrings
    )
    return is_safe, 0


def wait_safe_point(
    target_root: str,
    *,
    binpkgs_dir: str = "",
    gpg_dir: str = "",
    secureboot_dir: str = "",
    proc_root: str = "/proc",
    max_attempts: int = 1200,
    poll_interval: float = 0.5,
    agent_attempts: int = 20,
    agent_kill_attempts: int = 5,
    agent_poll_interval: float = 0.2,
    compiler_drain_attempts: int = 240,
    kill_fn: Callable[[int, int], None] = os.kill,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Wait for a CRIU-safe point, drain compilers, and stop GPG daemons."""
    norm_root = _normalize_target_root(target_root)
    if not norm_root:
        return 0

    target_dev_ino = _stat_dev_ino(norm_root)
    fd_substrings = _build_fd_substrings(
        gpg_dir, secureboot_dir, binpkgs_dir=binpkgs_dir
    )
    remaining_attempts = max(0, max_attempts)
    remaining_drain = max(0, compiler_drain_attempts)

    def drain_sleep(interval: float) -> None:
        nonlocal remaining_drain
        remaining_drain = max(0, remaining_drain - 1)
        sleep_fn(interval)

    while True:
        is_safe, remaining_attempts = _wait_until_safe(
            proc_root,
            norm_root,
            target_dev_ino,
            fd_substrings,
            remaining_attempts=remaining_attempts,
            poll_interval=poll_interval,
            sleep_fn=sleep_fn,
        )
        if not is_safe:
            return 1

        stopped_pids = _drain_compilers(
            proc_root,
            norm_root,
            target_dev_ino,
            drain_attempts=remaining_drain,
            poll_interval=poll_interval,
            kill_fn=kill_fn,
            sleep_fn=drain_sleep,
        )

        if not has_unsafe_process(
            proc_root, norm_root, target_dev_ino, fd_substrings
        ):
            rc = _stop_gpg_daemons(
                proc_root,
                norm_root,
                target_dev_ino,
                agent_attempts=agent_attempts,
                agent_kill_attempts=agent_kill_attempts,
                agent_poll_interval=agent_poll_interval,
                kill_fn=kill_fn,
                sleep_fn=sleep_fn,
            )
            if rc != 0:
                _resume_pids(stopped_pids, kill_fn)
                return rc
            if not has_unsafe_process(
                proc_root, norm_root, target_dev_ino, fd_substrings
            ):
                return 0

        _resume_pids(stopped_pids, kill_fn)
        if remaining_attempts <= 0:
            return 1
        sleep_fn(poll_interval)
        remaining_attempts -= 1


def resume_chroot_processes(
    target_root: str,
    *,
    proc_root: str = "/proc",
    kill_fn: Callable[[int, int], None] = os.kill,
) -> int:
    """Send SIGCONT to stopped processes rooted at or under target_root."""
    norm_root = _normalize_target_root(target_root)
    if not norm_root or norm_root == "/":
        return 0

    target_dev_ino = _stat_dev_ino(norm_root)
    for pid, proc_dir in iter_chroot_processes(
        proc_root, norm_root, target_dev_ino
    ):
        state, _ = _read_proc_status(proc_dir)
        if state in ("T", "t"):
            try:
                kill_fn(pid, signal.SIGCONT)
            except OSError:
                pass
    return 0


def _emit(stream: TextIO, level: str, message: str) -> None:
    stream.write(f"{level}\t{message}\n")
    stream.flush()


def _has_any_chroot_process(
    proc_root: str,
    target_root: str,
    target_dev_ino: Optional[Tuple[int, int]],
) -> bool:
    for _ in iter_chroot_processes(proc_root, target_root, target_dev_ino):
        return True
    return False


def kill_chroot_processes(
    target_root: str,
    *,
    proc_root: str = "/proc",
    term_attempts: int = 30,
    kill_attempts: int = 10,
    poll_interval: float = 0.5,
    kill_fn: Callable[[int, int], None] = os.kill,
    sleep_fn: Callable[[float], None] = time.sleep,
    out: TextIO = sys.stdout,
) -> int:
    """Terminate all processes rooted at or under target_root."""
    norm_root = _normalize_target_root(target_root)
    if not norm_root or norm_root == "/":
        return 0

    target_dev_ino = _stat_dev_ino(norm_root)
    initial = list(
        iter_chroot_processes(proc_root, norm_root, target_dev_ino)
    )
    if not initial:
        return 0

    for pid, proc_dir in initial:
        exe = _read_exe_basename(proc_dir) or "unknown"
        _emit(out, "WARN", f"Sending SIGTERM to chroot process {pid} ({exe})")
        try:
            kill_fn(pid, signal.SIGTERM)
        except OSError:
            pass

    for _ in range(term_attempts):
        sleep_fn(poll_interval)
        if not _has_any_chroot_process(proc_root, norm_root, target_dev_ino):
            return 0

    _emit(out, "WARN", "Chroot processes did not exit; sending SIGKILL")
    for pid, proc_dir in iter_chroot_processes(
        proc_root, norm_root, target_dev_ino
    ):
        exe = _read_exe_basename(proc_dir) or "unknown"
        _emit(out, "WARN", f"Sending SIGKILL to chroot process {pid} ({exe})")
        try:
            kill_fn(pid, signal.SIGKILL)
        except OSError:
            pass

    for _ in range(kill_attempts):
        sleep_fn(poll_interval)
        if not _has_any_chroot_process(proc_root, norm_root, target_dev_ino):
            return 0

    _emit(
        out,
        "ERROR",
        f"Failed to terminate all chroot processes for {norm_root}",
    )
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fast /proc scanning helper for chroot process management."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    wait_parser = subparsers.add_parser(
        "wait-safe-point",
        help="Wait for CRIU-safe point and terminate idle GPG daemons.",
    )
    wait_parser.add_argument(
        "--agent-attempts",
        type=int,
        default=20,
        help="Max polling attempts while terminating GPG daemons.",
    )
    wait_parser.add_argument(
        "--agent-poll-interval",
        type=float,
        default=0.2,
        help="Seconds between GPG daemon termination polls.",
    )
    wait_parser.add_argument(
        "--binpkgs-dir",
        default="",
        help="Host binary package directory treated as unsafe when open.",
    )
    wait_parser.add_argument(
        "--compiler-drain-attempts",
        type=int,
        default=240,
        help="Max polling attempts while draining active compiler processes.",
    )
    wait_parser.add_argument(
        "--gpg-dir",
        default="",
        help="GPG signing directory treated as unsafe when open.",
    )
    wait_parser.add_argument(
        "--max-attempts",
        type=int,
        default=1200,
        help="Max polling attempts while waiting for a safe point.",
    )
    wait_parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        help="Seconds between safe-point /proc scans.",
    )
    wait_parser.add_argument(
        "--proc-root",
        default="/proc",
        help="Path to the procfs mount to scan.",
    )
    wait_parser.add_argument(
        "--secureboot-dir",
        default="",
        help="Secure Boot key directory treated as unsafe when open.",
    )
    wait_parser.add_argument(
        "--target-root",
        required=True,
        help="Chroot root directory to monitor.",
    )

    kill_parser = subparsers.add_parser(
        "kill",
        help="Terminate lingering processes inside target_root.",
    )
    kill_parser.add_argument(
        "--kill-attempts",
        type=int,
        default=10,
        help="Max polling attempts after sending SIGKILL.",
    )
    kill_parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        help="Seconds between /proc scans while waiting for exit.",
    )
    kill_parser.add_argument(
        "--proc-root",
        default="/proc",
        help="Path to the procfs mount to scan.",
    )
    kill_parser.add_argument(
        "--target-root",
        required=True,
        help="Chroot root directory whose processes should be terminated.",
    )
    kill_parser.add_argument(
        "--term-attempts",
        type=int,
        default=30,
        help="Max polling attempts after sending SIGTERM.",
    )

    resume_parser = subparsers.add_parser(
        "resume",
        help="Send SIGCONT to stopped processes inside target_root.",
    )
    resume_parser.add_argument(
        "--proc-root",
        default="/proc",
        help="Path to the procfs mount to scan.",
    )
    resume_parser.add_argument(
        "--target-root",
        required=True,
        help="Chroot root directory whose stopped processes should resume.",
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "wait-safe-point":
        return wait_safe_point(
            args.target_root,
            binpkgs_dir=args.binpkgs_dir,
            gpg_dir=args.gpg_dir,
            secureboot_dir=args.secureboot_dir,
            proc_root=args.proc_root,
            max_attempts=args.max_attempts,
            poll_interval=args.poll_interval,
            agent_attempts=args.agent_attempts,
            agent_poll_interval=args.agent_poll_interval,
            compiler_drain_attempts=args.compiler_drain_attempts,
        )

    if args.command == "kill":
        return kill_chroot_processes(
            args.target_root,
            proc_root=args.proc_root,
            term_attempts=args.term_attempts,
            kill_attempts=args.kill_attempts,
            poll_interval=args.poll_interval,
        )

    if args.command == "resume":
        return resume_chroot_processes(
            args.target_root,
            proc_root=args.proc_root,
        )

    return 2


if __name__ == "__main__":
    sys.exit(main())
