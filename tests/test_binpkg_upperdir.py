"""Unit tests for lib/binpkg_upperdir.py."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))

import binpkg_upperdir  # noqa: E402


class _FakeWhiteoutStat:
    st_mode = stat.S_IFCHR | 0o000
    st_rdev = os.makedev(0, 0)


class TestBinpkgUpperdir(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.upper = self.tmp / "upper"
        self.lower = self.tmp / "lower"
        self.upper.mkdir()
        self.lower.mkdir()
        self.upload_list = self.tmp / "upload.list"
        self.delete_list = self.tmp / "delete.list"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _read_lines(self, path: Path) -> list[str]:
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def test_missing_or_empty_upperdir_returns_empty(self) -> None:
        missing = self.tmp / "does-not-exist"
        self.assertEqual(
            binpkg_upperdir.inspect_upperdir(str(missing)),
            "empty",
        )
        mode = binpkg_upperdir.inspect_upperdir(
            str(self.upper),
            str(self.lower),
            str(self.upload_list),
            str(self.delete_list),
        )
        self.assertEqual(mode, "empty")
        self.assertEqual(self._read_lines(self.upload_list), [])
        self.assertEqual(self._read_lines(self.delete_list), [])

    def test_copy_packages_only(self) -> None:
        (self.upper / "Packages").write_text("PACKAGES\n", encoding="utf-8")
        mode = binpkg_upperdir.inspect_upperdir(
            str(self.upper),
            str(self.lower),
            str(self.upload_list),
            str(self.delete_list),
        )
        self.assertEqual(mode, "copy_packages_only")
        self.assertEqual(self._read_lines(self.upload_list), [])
        self.assertEqual(self._read_lines(self.delete_list), [])

    def test_copy_files_only(self) -> None:
        pkg = self.upper / "app-misc" / "hello" / "hello-1.gpkg.tar"
        pkg.parent.mkdir(parents=True)
        pkg.write_text("archive", encoding="utf-8")
        mode = binpkg_upperdir.inspect_upperdir(
            str(self.upper),
            str(self.lower),
            str(self.upload_list),
            str(self.delete_list),
        )
        self.assertEqual(mode, "copy_files_only")
        self.assertEqual(
            self._read_lines(self.upload_list),
            ["app-misc/hello/hello-1.gpkg.tar"],
        )
        self.assertEqual(self._read_lines(self.delete_list), [])

    def test_copy_both_excludes_packages_from_upload_list(self) -> None:
        (self.upper / "Packages").write_text("PACKAGES\n", encoding="utf-8")
        pkg = self.upper / "sys-apps" / "foo-1.gpkg.tar"
        pkg.parent.mkdir(parents=True)
        pkg.write_text("archive", encoding="utf-8")
        mode = binpkg_upperdir.inspect_upperdir(
            str(self.upper),
            str(self.lower),
            str(self.upload_list),
            str(self.delete_list),
        )
        self.assertEqual(mode, "copy_both")
        self.assertEqual(
            self._read_lines(self.upload_list),
            ["sys-apps/foo-1.gpkg.tar"],
        )
        self.assertEqual(self._read_lines(self.delete_list), [])

    def test_whiteout_file_and_directory_produce_delta_delete(self) -> None:
        # Regular file whiteout + directory whiteout matching lowerdir tree.
        wh_file = self.upper / "cat" / "old.gpkg.tar"
        wh_file.parent.mkdir(parents=True)
        wh_file.write_text("", encoding="utf-8")

        wh_dir = self.upper / "removed-cat"
        wh_dir.mkdir()
        lower_dir = self.lower / "removed-cat"
        lower_dir.mkdir()
        (lower_dir / "a.gpkg.tar").write_text("a", encoding="utf-8")
        (lower_dir / "b.gpkg.tar").write_text("b", encoding="utf-8")

        real_lstat = os.lstat
        wh_targets = {str(wh_file), str(wh_dir)}

        def fake_lstat(path: str, *args: object, **kwargs: object) -> object:
            if str(path) in wh_targets:
                return _FakeWhiteoutStat()
            return real_lstat(path, *args, **kwargs)

        with mock.patch("os.lstat", side_effect=fake_lstat):
            mode = binpkg_upperdir.inspect_upperdir(
                str(self.upper),
                str(self.lower),
                str(self.upload_list),
                str(self.delete_list),
            )

        self.assertEqual(mode, "delta_delete")
        self.assertEqual(
            self._read_lines(self.delete_list),
            [
                "cat/old.gpkg.tar",
                "removed-cat/a.gpkg.tar",
                "removed-cat/b.gpkg.tar",
            ],
        )

    def test_opaque_dir_diffs_against_lowerdir(self) -> None:
        lower_cat = self.lower / "app-misc"
        lower_cat.mkdir()
        (lower_cat / "keep.gpkg.tar").write_text("old", encoding="utf-8")
        (lower_cat / "drop.gpkg.tar").write_text("drop", encoding="utf-8")

        upper_cat = self.upper / "app-misc"
        upper_cat.mkdir()
        (upper_cat / "keep.gpkg.tar").write_text("new", encoding="utf-8")

        def fake_opaque(path: str) -> bool:
            return os.path.normpath(path) == str(upper_cat)

        with mock.patch.object(
            binpkg_upperdir, "is_opaque", side_effect=fake_opaque
        ):
            mode = binpkg_upperdir.inspect_upperdir(
                str(self.upper),
                str(self.lower),
                str(self.upload_list),
                str(self.delete_list),
            )

        self.assertEqual(mode, "delta_delete")
        self.assertEqual(
            self._read_lines(self.upload_list), ["app-misc/keep.gpkg.tar"]
        )
        self.assertEqual(
            self._read_lines(self.delete_list), ["app-misc/drop.gpkg.tar"]
        )

    def test_opaque_dir_without_lowerdir_falls_back_to_sync(self) -> None:
        upper_cat = self.upper / "app-misc"
        upper_cat.mkdir()

        with mock.patch.object(binpkg_upperdir, "is_opaque", return_value=True):
            mode = binpkg_upperdir.inspect_upperdir(str(self.upper), "")

        self.assertEqual(mode, "sync")

    def test_unsafe_newline_path_falls_back_to_sync(self) -> None:
        bad = self.upper / "bad\nname.gpkg.tar"
        bad.write_text("x", encoding="utf-8")
        mode = binpkg_upperdir.inspect_upperdir(
            str(self.upper), str(self.lower)
        )
        self.assertEqual(mode, "sync")

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "lib" / "binpkg_upperdir.py"),
                *args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_invocation_prints_mode_and_writes_lists(self) -> None:
        (self.upper / "Packages").write_text("IDX\n", encoding="utf-8")
        (self.upper / "a.gpkg.tar").write_text("A", encoding="utf-8")
        proc = self._run_cli(
            str(self.upper),
            str(self.lower),
            str(self.upload_list),
            str(self.delete_list),
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.strip(), "copy_both")
        self.assertEqual(self._read_lines(self.upload_list), ["a.gpkg.tar"])
        self.assertEqual(self._read_lines(self.delete_list), [])

    def test_cli_help_flags_exit_zero_and_document_arguments(self) -> None:
        short_proc = self._run_cli("-h")
        long_proc = self._run_cli("--help")
        self.assertEqual(short_proc.returncode, 0, msg=short_proc.stderr)
        self.assertEqual(long_proc.returncode, 0, msg=long_proc.stderr)
        self.assertEqual(short_proc.stderr, "")
        self.assertEqual(long_proc.stderr, "")
        self.assertEqual(short_proc.stdout, long_proc.stdout)
        for token in (
            "usage:",
            "upperdir",
            "lowerdir",
            "upload_list",
            "delete_list",
            "copy_both",
            "delta_delete",
        ):
            self.assertIn(token, short_proc.stdout)

    def test_cli_rejects_missing_unknown_and_extra_arguments(self) -> None:
        cases = (
            (),
            ("--unknown",),
            ("-x",),
            (
                str(self.upper),
                str(self.lower),
                str(self.upload_list),
                str(self.delete_list),
                "extra",
            ),
        )
        for argv in cases:
            with self.subTest(argv=argv):
                proc = self._run_cli(*argv)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")
                self.assertIn("usage:", proc.stderr)

    def test_cli_accepts_empty_optional_arguments(self) -> None:
        (self.upper / "Packages").write_text("IDX\n", encoding="utf-8")
        proc = self._run_cli(str(self.upper), "", "", "")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.strip(), "copy_packages_only")
        self.assertEqual(proc.stderr, "")


if __name__ == "__main__":
    unittest.main()
