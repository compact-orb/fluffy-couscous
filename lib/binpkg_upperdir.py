#!/usr/bin/env python3
"""Inspect an OverlayFS binary-package upperdir for S3 sync planning."""

from __future__ import annotations

import argparse
import os
import stat
from typing import Optional, Sequence

OPAQUE_ATTRS = ("trusted.overlay.opaque", "user.overlay.opaque")


class _FallbackSync(Exception):
    """Raised when inspection must fall back to a full merged sync."""


def is_opaque(path: str) -> bool:
    """Return True if path carries an OverlayFS opaque directory xattr."""
    for attr in OPAQUE_ATTRS:
        try:
            if os.getxattr(path, attr, follow_symlinks=False) == b"y":
                return True
        except OSError:
            pass
    return False


def is_whiteout(st: os.stat_result) -> bool:
    """Return True if stat result represents an OverlayFS (0, 0) whiteout."""
    return (
        stat.S_ISCHR(st.st_mode)
        and os.major(st.st_rdev) == 0
        and os.minor(st.st_rdev) == 0
    )


def is_unsafe_path(relpath: str) -> bool:
    """Return True if relpath contains CR or LF characters."""
    return "\n" in relpath or "\r" in relpath


def _raise_oserror(err: OSError) -> None:
    raise err


def _write_path_list(path: str, entries: list[str]) -> None:
    if not path:
        return
    with open(path, "w", encoding="utf-8") as fh:
        for entry in sorted(set(entries)):
            fh.write(f"{entry}\n")


class UpperdirInspector:
    """Walk an OverlayFS upperdir and classify S3 upload/delete operations."""

    def __init__(self, upperdir: str, lowerdir: str = "") -> None:
        self.upperdir = os.path.normpath(upperdir)
        self.lowerdir = os.path.normpath(lowerdir) if lowerdir else ""
        self.has_lowerdir = bool(self.lowerdir) and os.path.isdir(
            self.lowerdir
        )
        self.has_packages = False
        self.has_whiteouts = False
        self.upload_paths: list[str] = []
        self.delete_paths: list[str] = []
        self.opaque_dirs: set[str] = set()
        self.opaque_lower_paths: list[str] = []

    def _collect_lower_tree(
        self, lower_entry: str, out_paths: list[str]
    ) -> None:
        try:
            for ldirpath, ldirnames, lfilenames in os.walk(
                lower_entry, followlinks=False, onerror=_raise_oserror
            ):
                self._collect_lower_symlinks(ldirpath, ldirnames, out_paths)
                self._collect_lower_files(ldirpath, lfilenames, out_paths)
        except OSError as exc:
            raise _FallbackSync from exc

    def _collect_lower_symlinks(
        self, ldirpath: str, ldirnames: list[str], out_paths: list[str]
    ) -> None:
        for lname in ldirnames:
            lentry = os.path.join(ldirpath, lname)
            try:
                lst = os.lstat(lentry)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(lst.st_mode):
                lrel = os.path.relpath(lentry, self.lowerdir)
                if is_unsafe_path(lrel):
                    raise _FallbackSync
                out_paths.append(lrel)

    def _collect_lower_files(
        self, ldirpath: str, lfilenames: list[str], out_paths: list[str]
    ) -> None:
        for lname in lfilenames:
            lentry = os.path.join(ldirpath, lname)
            lrel = os.path.relpath(lentry, self.lowerdir)
            if is_unsafe_path(lrel):
                raise _FallbackSync
            out_paths.append(lrel)

    def _has_opaque_ancestor(self, dirpath: str) -> bool:
        if dirpath == self.upperdir:
            return False
        parent = os.path.dirname(dirpath)
        while True:
            if parent in self.opaque_dirs:
                return True
            if parent == self.upperdir:
                return False
            parent = os.path.dirname(parent)

    def _record_opaque_dir(self, dirpath: str) -> None:
        if not self.has_lowerdir:
            raise _FallbackSync
        if self._has_opaque_ancestor(dirpath):
            return
        self.opaque_dirs.add(dirpath)
        if dirpath == self.upperdir:
            self._collect_lower_tree(self.lowerdir, self.opaque_lower_paths)
            return
        relpath = os.path.relpath(dirpath, self.upperdir)
        if is_unsafe_path(relpath):
            raise _FallbackSync
        lower_entry = os.path.join(self.lowerdir, relpath)
        try:
            lower_st = os.lstat(lower_entry)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise _FallbackSync from exc
        if stat.S_ISDIR(lower_st.st_mode):
            self._collect_lower_tree(lower_entry, self.opaque_lower_paths)
        else:
            self.opaque_lower_paths.append(relpath)

    def _record_whiteout(self, relpath: str) -> None:
        self.has_whiteouts = True
        if self.has_lowerdir:
            lower_entry = os.path.join(self.lowerdir, relpath)
            try:
                lower_st = os.lstat(lower_entry)
            except FileNotFoundError:
                self.delete_paths.append(relpath)
                return
            except OSError as exc:
                raise _FallbackSync from exc
            if stat.S_ISDIR(lower_st.st_mode):
                self._collect_lower_tree(lower_entry, self.delete_paths)
                return
        self.delete_paths.append(relpath)

    def _scan_dirnames(self, dirpath: str, dirnames: list[str]) -> None:
        kept_dirnames: list[str] = []
        for name in dirnames:
            entry = os.path.join(dirpath, name)
            try:
                st = os.lstat(entry)
            except FileNotFoundError:
                continue
            relpath = os.path.relpath(entry, self.upperdir)
            if is_unsafe_path(relpath):
                raise _FallbackSync
            if is_whiteout(st):
                self._record_whiteout(relpath)
                continue
            if stat.S_ISLNK(st.st_mode):
                if dirpath == self.upperdir and name == "Packages":
                    self.has_packages = True
                else:
                    self.upload_paths.append(relpath)
            kept_dirnames.append(name)
        dirnames[:] = kept_dirnames

    def _scan_filenames(self, dirpath: str, filenames: list[str]) -> None:
        for name in filenames:
            entry = os.path.join(dirpath, name)
            try:
                st = os.lstat(entry)
            except FileNotFoundError:
                continue
            relpath = os.path.relpath(entry, self.upperdir)
            if is_unsafe_path(relpath):
                raise _FallbackSync
            if is_whiteout(st):
                self._record_whiteout(relpath)
            elif dirpath == self.upperdir and name == "Packages":
                self.has_packages = True
            else:
                self.upload_paths.append(relpath)

    def _finalize_opaque_deletions(self) -> None:
        if not self.opaque_lower_paths:
            return
        surviving_paths = set(self.upload_paths)
        if self.has_packages:
            surviving_paths.add("Packages")
        for path in self.opaque_lower_paths:
            if path not in surviving_paths:
                self.delete_paths.append(path)

    def _classify_mode(self) -> str:
        if self.delete_paths or self.has_whiteouts:
            return "delta_delete"
        if self.upload_paths and self.has_packages:
            return "copy_both"
        if self.upload_paths:
            return "copy_files_only"
        if self.has_packages:
            return "copy_packages_only"
        return "empty"

    def inspect(
        self, upload_list_path: str = "", delete_list_path: str = ""
    ) -> str:
        """Inspect upperdir and return the S3 sync mode."""
        if not os.path.isdir(self.upperdir):
            return "empty"
        try:
            for dirpath, dirnames, filenames in os.walk(
                self.upperdir, followlinks=False
            ):
                if is_opaque(dirpath):
                    self._record_opaque_dir(dirpath)
                self._scan_dirnames(dirpath, dirnames)
                self._scan_filenames(dirpath, filenames)
        except _FallbackSync:
            return "sync"

        self._finalize_opaque_deletions()
        _write_path_list(upload_list_path, self.upload_paths)
        _write_path_list(delete_list_path, self.delete_paths)
        return self._classify_mode()


def inspect_upperdir(
    upperdir: str,
    lowerdir: str = "",
    upload_list_path: str = "",
    delete_list_path: str = "",
) -> str:
    """Inspect upperdir against optional lowerdir and write path lists."""
    return UpperdirInspector(upperdir, lowerdir).inspect(
        upload_list_path, delete_list_path
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Inspect an OverlayFS binary-package upperdir and print the S3 "
            "sync mode (empty, copy_packages_only, copy_files_only, "
            "copy_both, delta_delete, or sync)."
        )
    )
    parser.add_argument(
        "upperdir",
        help="OverlayFS upperdir path to inspect.",
    )
    parser.add_argument(
        "lowerdir",
        nargs="?",
        default="",
        help=(
            "Optional OverlayFS lowerdir path used to diff whiteouts and "
            "opaque directories."
        ),
    )
    parser.add_argument(
        "upload_list",
        nargs="?",
        default="",
        help="Optional output file path for sorted files to upload.",
    )
    parser.add_argument(
        "delete_list",
        nargs="?",
        default="",
        help="Optional output file path for sorted paths to delete.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    mode = inspect_upperdir(
        args.upperdir,
        args.lowerdir,
        args.upload_list,
        args.delete_list,
    )
    print(mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
