"""Tests for modular lib/common/ and lib/build/ facades and purity."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestLibModules(unittest.TestCase):
    def test_facades_stay_thin(self) -> None:
        for rel in (
            "lib/common.sh",
            "lib/build.sh",
            "lib/storageto.sh",
            "lib/image.sh",
            "lib/cloud-image.sh",
        ):
            lines = (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()
            self.assertLess(
                len(lines),
                150,
                msg=f"{rel} has {len(lines)} lines (expected < 150)",
            )

    def test_domain_modules_stay_bounded(self) -> None:
        strict_build_caps = {
            "binpkgs-mount.sh": 450,
            "binpkgs-upload.sh": 450,
            "criu-timeout.sh": 450,
            "criu.sh": 450,
        }
        for directory, default_cap in (("common", 550), ("build", 550)):
            modules = sorted((REPO_ROOT / "lib" / directory).glob("*.sh"))
            self.assertTrue(modules, f"Expected modules under lib/{directory}/")
            for module in modules:
                cap = (
                    strict_build_caps.get(module.name, default_cap)
                    if directory == "build"
                    else default_cap
                )
                lines = module.read_text(encoding="utf-8").splitlines()
                rel = module.relative_to(REPO_ROOT)
                self.assertLess(
                    len(lines),
                    cap,
                    msg=f"{rel} has {len(lines)} lines (expected < {cap})",
                )

    def test_domain_modules_have_no_load_time_traps_or_readonly(self) -> None:
        modules = sorted((REPO_ROOT / "lib" / "common").glob("*.sh")) + sorted(
            (REPO_ROOT / "lib" / "build").glob("*.sh")
        )
        self.assertTrue(modules, "Expected domain modules under lib/")
        for module in modules:
            with self.subTest(module=str(module.relative_to(REPO_ROOT))):
                proc = subprocess.run(
                    [
                        "bash",
                        "-c",
                        (
                            "set -euo pipefail; "
                            "required_commands=(); "
                            'before="$(readonly -p)"; '
                            'source "$1"; '
                            'after="$(readonly -p)"; '
                            '[[ "${before}" == "${after}" ]] || exit 11; '
                            '[[ -z "$(trap -p EXIT)" ]] || exit 12; '
                            "(( ${#required_commands[@]} == 0 )) || exit 13"
                        ),
                        "_",
                        str(module),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=(
                        f"{module.relative_to(REPO_ROOT)} failed purity "
                        f"check (rc={proc.returncode}): {proc.stderr}"
                    ),
                )


if __name__ == "__main__":
    unittest.main()
