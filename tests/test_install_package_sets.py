#!/usr/bin/env python3
"""Contract tests for install script packages vs config/profiles."""

from __future__ import annotations

import re
import shlex
import subprocess
import unittest
from pathlib import Path

try:
    from tests.helpers import REPO_ROOT, bash_prelude
except ModuleNotFoundError:
    from helpers import REPO_ROOT, bash_prelude

PROFILES_FILE = REPO_ROOT / "config" / "profiles"
PACKAGES_DIR = REPO_ROOT / "config" / "packages"
BUILD_INSTALL_SCRIPT = REPO_ROOT / "bin" / "build-install.sh"
INSTALL_SCRIPT = REPO_ROOT / "bin" / "install.sh"
IMAGE_SH = REPO_ROOT / "lib" / "image.sh"
CLOUD_IMAGE_LIB = REPO_ROOT / "lib" / "build" / "cloud-image.sh"

AMD64_ONLY_PACKAGES = (
    "sys-boot/mokutil",
    "sys-firmware/intel-microcode",
    "sys-firmware/sof-firmware",
)
ATOM_RE = re.compile(
    r"^[A-Za-z0-9+_.-]+/[A-Za-z0-9+_.-]+(?::[A-Za-z0-9+_.-]+)?$"
)


def _parse_profiles(path: Path = PROFILES_FILE) -> dict[str, list[str]]:
    """Parse config/profiles into {profile: [package_sets...]}."""
    profiles: dict[str, list[str]] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip("\r").split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) < 2:
            raise AssertionError(
                f"Profile entry missing package sets: {raw_line!r}"
            )
        profiles[fields[0]] = fields[1:]
    return profiles


def _profile_arch(profile: str) -> str:
    """Extract architecture prefix from repo:arch/path profile string."""
    repo_profile = profile.split(":", 1)[-1]
    arch = repo_profile.split("/", 1)[0]
    if not arch:
        raise AssertionError(f"Unable to parse arch from profile: {profile!r}")
    return arch


def _load_package_set(name: str) -> set[str]:
    """Read package atoms from config/packages/<name>."""
    pkg_file = PACKAGES_DIR / name
    atoms: set[str] = set()
    for raw_line in pkg_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip("\r").split("#", 1)[0].strip()
        if not line:
            continue
        atoms.update(line.split())
    return atoms


def _profile_packages(package_sets: list[str]) -> set[str]:
    """Return the union of atoms across a profile's package sets."""
    atoms: set[str] = set()
    for group in package_sets:
        atoms.update(_load_package_set(group))
    return atoms


def _extract_install_packages_block(script_path: Path) -> str:
    """Extract install_packages definition and TARGET_ARCH guards."""
    text = script_path.read_text(encoding="utf-8")
    match = re.search(
        r"(install_packages=\(.*?)(?=\nIFS=\" \")",
        text,
        flags=re.DOTALL,
    )
    if match is None:
        raise AssertionError(
            f"install_packages block not found in {script_path.name}"
        )
    return match.group(1)


def _load_image_base_packages() -> list[str]:
    """Load IMAGE_BASE_PACKAGES by sourcing lib/image.sh in bash."""
    harness = (
        f"{bash_prelude(strict=True)}"
        f"source {shlex.quote(str(IMAGE_SH))}\n"
        'printf "%s\\n" "${IMAGE_BASE_PACKAGES[@]}"\n'
    )
    proc = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        check=True,
        text=True,
    )
    return [line for line in proc.stdout.splitlines() if line]


def _eval_install_packages(script_path: Path, target_arch: str) -> list[str]:
    """Evaluate install_packages in bash for a given TARGET_ARCH."""
    block = _extract_install_packages_block(script_path)
    source_image = (
        f"{bash_prelude(strict=True)}"
        f"source {shlex.quote(str(IMAGE_SH))}\n"
        if script_path == INSTALL_SCRIPT
        else "set -euo pipefail\n"
    )
    harness = (
        f"{source_image}"
        f"TARGET_ARCH={shlex.quote(target_arch)}\n"
        f"{block}\n"
        'printf "%s\\n" "${install_packages[@]}"\n'
    )
    proc = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        check=True,
        text=True,
    )
    return [line for line in proc.stdout.splitlines() if line]


def _eval_cloud_image_packages(target_arch: str) -> list[str]:
    """Evaluate install_packages in lib/build/cloud-image.sh for an arch."""
    text = CLOUD_IMAGE_LIB.read_text(encoding="utf-8")
    match = re.search(
        r"(    local -a install_packages=\(.*?)(?=\n    local pkg_list)",
        text,
        flags=re.DOTALL,
    )
    if match is None:
        raise AssertionError(
            "install_packages block not found in lib/build/cloud-image.sh"
        )
    harness = (
        f"{bash_prelude(strict=True)}"
        f"source {shlex.quote(str(IMAGE_SH))}\n"
        "_eval_cloud_pkgs() {\n"
        f"    local target_arch={shlex.quote(target_arch)}\n"
        f"{match.group(1)}\n"
        '    printf "%s\\n" "${install_packages[@]}"\n'
        "}\n"
        "_eval_cloud_pkgs\n"
    )
    proc = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        check=True,
        text=True,
    )
    return [line for line in proc.stdout.splitlines() if line]


def _extract_install_extra_emerge_packages(script_path: Path) -> list[str]:
    """Extract explicit package atoms emerged in install.sh chroot_run."""
    text = script_path.read_text(encoding="utf-8")
    match = re.search(
        r'chroot_run "\$\{INSTALL_MOUNT_DIR\}" \'(.*?)\'\nIFS=',
        text,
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

    atoms: list[str] = []
    for cmd in logical:
        if not cmd.startswith("emerge "):
            continue
        for token in shlex.split(cmd)[1:]:
            if token.startswith("-") or token.startswith("@"):
                continue
            if "${" in token:
                continue
            if ATOM_RE.match(token):
                atoms.append(token)
    return atoms


class TestInstallPackageSets(unittest.TestCase):
    def test_all_profiles_cover_image_base_packages(self) -> None:
        profiles = _parse_profiles()
        self.assertIn("automatic-journey:amd64/ps4/gnome", profiles)
        base_packages = _load_image_base_packages()
        self.assertTrue(base_packages)

        for profile, sets in sorted(profiles.items()):
            available = _profile_packages(sets)
            with self.subTest(profile=profile):
                missing = sorted(set(base_packages) - available)
                self.assertEqual(
                    missing,
                    [],
                    msg=(
                        f"{profile} missing IMAGE_BASE_PACKAGES atoms: "
                        f"{missing}"
                    ),
                )

    def test_uefi_profiles_cover_all_install_script_packages(self) -> None:
        profiles = _parse_profiles()
        uefi_profiles = {
            profile: sets
            for profile, sets in profiles.items()
            if "uefi" in sets
        }
        arches = {_profile_arch(p) for p in uefi_profiles}
        self.assertIn("amd64", arches)
        self.assertIn("arm64", arches)
        self.assertNotIn("automatic-journey:amd64/ps4/gnome", uefi_profiles)

        base_packages = _load_image_base_packages()
        extra_install_pkgs = _extract_install_extra_emerge_packages(
            INSTALL_SCRIPT
        )
        self.assertIn("sys-kernel/gentoo-kernel", extra_install_pkgs)

        for profile, sets in sorted(uefi_profiles.items()):
            arch = _profile_arch(profile)
            available = _profile_packages(sets)

            with self.subTest(profile=profile, script="build-install.sh"):
                requested = _eval_install_packages(BUILD_INSTALL_SCRIPT, arch)
                self.assertTrue(requested)
                self.assertIn("sys-apps/apparmor-utils", requested)
                self.assertIn("sys-auth/polkit", requested)
                self.assertIn("sys-kernel/gentoo-kernel", requested)
                missing = sorted(set(requested) - available)
                self.assertEqual(
                    missing,
                    [],
                    msg=(
                        f"{profile} missing bin/build-install.sh packages: "
                        f"{missing}"
                    ),
                )

            with self.subTest(profile=profile, script="install.sh"):
                requested = (
                    _eval_install_packages(INSTALL_SCRIPT, arch)
                    + extra_install_pkgs
                )
                self.assertTrue(requested)
                self.assertEqual(len(requested), len(set(requested)))
                for atom in base_packages:
                    self.assertIn(atom, requested)
                self.assertIn("sys-kernel/gentoo-kernel", requested)
                missing = sorted(set(requested) - available)
                self.assertEqual(
                    missing,
                    [],
                    msg=(
                        f"{profile} missing bin/install.sh packages: {missing}"
                    ),
                )

            with self.subTest(profile=profile, script="cloud-image.sh"):
                requested = _eval_cloud_image_packages(arch)
                self.assertTrue(requested)
                self.assertEqual(len(requested), len(set(requested)))
                for atom in base_packages:
                    self.assertIn(atom, requested)
                self.assertIn("sys-kernel/gentoo-kernel", requested)
                missing = sorted(set(requested) - available)
                self.assertEqual(
                    missing,
                    [],
                    msg=(
                        f"{profile} missing lib/build/cloud-image.sh "
                        f"packages: {missing}"
                    ),
                )

    def test_amd64_keeps_and_arm64_omits_amd64_only_packages(self) -> None:
        for script in (BUILD_INSTALL_SCRIPT, INSTALL_SCRIPT):
            for arch in ("amd64", "x86_64"):
                with self.subTest(script=script.name, arch=arch):
                    pkgs = _eval_install_packages(script, arch)
                    for atom in AMD64_ONLY_PACKAGES:
                        self.assertIn(atom, pkgs)

            for arch in ("arm64", "aarch64"):
                with self.subTest(script=script.name, arch=arch):
                    pkgs = _eval_install_packages(script, arch)
                    for atom in AMD64_ONLY_PACKAGES:
                        self.assertNotIn(atom, pkgs)


if __name__ == "__main__":
    unittest.main()
