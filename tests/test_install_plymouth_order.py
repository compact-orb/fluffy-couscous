#!/usr/bin/env python3
"""Unit tests for Plymouth theme and gentoo-kernel order in bin/install.sh."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "bin" / "install.sh"

REQUIRED_FIRST_EMERGE_PACKAGES = (
    "app-crypt/tpm2-tools",
    "sys-boot/plymouth",
    "sys-fs/btrfs-progs",
    "sys-kernel/installkernel",
    "sys-kernel/linux-firmware",
)


def _extract_install_packages(script_text: str) -> list[str]:
    """Return package atoms declared in the install_packages array."""
    match = re.search(
        r"install_packages=\((.*?)\)",
        script_text,
        flags=re.DOTALL,
    )
    if match is None:
        raise AssertionError("install_packages array not found in install.sh")
    return re.findall(r'"([^"]+)"', match.group(1))


def _extract_package_chroot_commands(script_text: str) -> list[str]:
    """Return non-empty commands from the package-install chroot_run block."""
    match = re.search(
        r'chroot_run "\$\{INSTALL_MOUNT_DIR\}" \'(.*?)\'\nIFS=',
        script_text,
        flags=re.DOTALL,
    )
    if match is None:
        raise AssertionError("Package-install chroot_run block not found")

    logical: list[str] = []
    buf = ""
    for raw_line in match.group(1).splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            logical.append((buf + stripped).strip())
            buf = ""
    if buf:
        logical.append(buf.strip())
    return logical


class TestInstallPlymouthOrder(unittest.TestCase):
    def setUp(self) -> None:
        self.script_text = INSTALL_SCRIPT.read_text(encoding="utf-8")

    def test_gentoo_kernel_excluded_from_first_emerge_packages(self) -> None:
        packages = _extract_install_packages(self.script_text)

        self.assertNotIn("sys-kernel/gentoo-kernel", packages)
        for pkg in REQUIRED_FIRST_EMERGE_PACKAGES:
            self.assertIn(pkg, packages)

        self.assertIn(
            'install_packages+=("sys-firmware/intel-microcode")',
            self.script_text,
        )

    def test_gentoo_kernel_emerged_after_plymouth_theme_and_before_depclean(
        self,
    ) -> None:
        commands = _extract_package_chroot_commands(self.script_text)

        world_emerge_idx = next(
            (
                idx
                for idx, cmd in enumerate(commands)
                if cmd.startswith("emerge ")
                and "@world" in cmd
                and '"${install_packages[*]}"' in cmd
            ),
            None,
        )
        plymouth_idx = next(
            (
                idx
                for idx, cmd in enumerate(commands)
                if cmd == "plymouth-set-default-theme bgrt"
            ),
            None,
        )
        kernel_emerge_idx = next(
            (
                idx
                for idx, cmd in enumerate(commands)
                if cmd == 'emerge --jobs="$(nproc)" sys-kernel/gentoo-kernel'
            ),
            None,
        )
        depclean_idx = next(
            (
                idx
                for idx, cmd in enumerate(commands)
                if cmd == "emerge --depclean"
            ),
            None,
        )

        self.assertIsNotNone(world_emerge_idx, "Initial @world emerge missing")
        self.assertIsNotNone(
            plymouth_idx, "plymouth-set-default-theme bgrt missing"
        )
        self.assertIsNotNone(
            kernel_emerge_idx,
            'emerge --jobs="$(nproc)" sys-kernel/gentoo-kernel missing',
        )
        self.assertIsNotNone(depclean_idx, "emerge --depclean missing")

        assert world_emerge_idx is not None
        assert plymouth_idx is not None
        assert kernel_emerge_idx is not None
        assert depclean_idx is not None

        self.assertLess(world_emerge_idx, plymouth_idx)
        self.assertLess(plymouth_idx, kernel_emerge_idx)
        self.assertLess(kernel_emerge_idx, depclean_idx)

    def test_omits_emerge_config_gentoo_kernel(self) -> None:
        self.assertNotIn(
            "emerge --config sys-kernel/gentoo-kernel",
            self.script_text,
        )


if __name__ == "__main__":
    unittest.main()
