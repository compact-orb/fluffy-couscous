#!/usr/bin/env python3
"""Compare fluffy-couscous overlay allowlist against potential-memory."""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

CATEGORY_RE = r"[a-z0-9]+(?:-[a-z0-9]+)*"
MASK_RE = re.compile(r"^\*/\*::([A-Za-z0-9_.-]+)$")
UNMASK_RE = re.compile(
    rf"^({CATEGORY_RE}/[A-Za-z0-9_+.-]+)::([A-Za-z0-9_.-]+)$"
)
PKG_RE = re.compile(rf"^{CATEGORY_RE}/[A-Za-z0-9_+.-]+$")
OVERLAY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class AllowlistState:
    """Parsed community overlay set and unmasked package atoms."""

    overlays: frozenset[str]
    atoms: frozenset[str]


@dataclass(frozen=True)
class DriftReport:
    """Differences between fluffy-couscous and potential-memory allowlists."""

    missing_overlays: tuple[str, ...]
    extra_overlays: tuple[str, ...]
    missing_atoms: tuple[str, ...]
    extra_atoms: tuple[str, ...]

    @property
    def has_drift(self) -> bool:
        return bool(
            self.missing_overlays
            or self.extra_overlays
            or self.missing_atoms
            or self.extra_atoms
        )


def parse_mask_file(path: Path) -> frozenset[str]:
    """Parse '*/*::<overlay>' lines from a Portage package.mask file."""
    overlays: set[str] = set()
    for lineno, raw in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = MASK_RE.match(line)
        if not match:
            raise ValueError(
                f"{path}:{lineno}: invalid overlay mask entry {line!r}"
            )
        overlays.add(match.group(1))
    return frozenset(overlays)


def parse_unmask_file(
    unmask_path: Path, mask_path: Path | None = None
) -> AllowlistState:
    """Parse fluffy-couscous package.unmask/overlays (and optional mask)."""
    atoms: set[str] = set()
    unmask_overlays: set[str] = set()
    for lineno, raw in enumerate(
        unmask_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = UNMASK_RE.match(line)
        if not match:
            raise ValueError(
                f"{unmask_path}:{lineno}: invalid overlay atom {line!r}"
            )
        atoms.add(line)
        unmask_overlays.add(match.group(2))

    if mask_path is not None:
        mask_overlays = parse_mask_file(mask_path)
        unmasked_without_mask = sorted(unmask_overlays - mask_overlays)
        if unmasked_without_mask:
            missing_str = ", ".join(unmasked_without_mask)
            raise ValueError(
                f"{unmask_path}: references overlays missing from "
                f"{mask_path}: {missing_str}"
            )
        overlays = mask_overlays
    else:
        overlays = frozenset(unmask_overlays)

    return AllowlistState(overlays=overlays, atoms=frozenset(atoms))


def _parse_unmask_packages(
    raw_pkgs: object, name: str, path: Path
) -> list[str]:
    """Validate and qualify unmask_packages entries for one overlay."""
    if raw_pkgs is None:
        return []
    if not isinstance(raw_pkgs, list):
        raise ValueError(
            f"{path}: repository {name!r} unmask_packages must be a list "
            "or null"
        )
    atoms: list[str] = []
    for pkg in raw_pkgs:
        if not isinstance(pkg, str) or not PKG_RE.match(pkg):
            raise ValueError(
                f"{path}: invalid unmask_packages atom {pkg!r} "
                f"for overlay {name!r}"
            )
        atoms.append(f"{pkg}::{name}")
    return atoms


def _parse_repo_entry(
    entry: object, idx: int, path: Path, seen_names: set[str]
) -> tuple[str, list[str]] | None:
    """Validate one repository entry; return (name, atoms) for overlays."""
    if not isinstance(entry, dict):
        raise ValueError(
            f"{path}: repository entry #{idx} must be a mapping"
        )

    name = entry.get("name")
    if not isinstance(name, str) or not OVERLAY_RE.match(name):
        raise ValueError(
            f"{path}: repository entry #{idx} has invalid or missing "
            f"'name': {name!r}"
        )
    if name in seen_names:
        raise ValueError(f"{path}: duplicate repository name {name!r}")
    seen_names.add(name)

    community_overlay = entry.get("community_overlay", False)
    if not isinstance(community_overlay, bool):
        raise ValueError(
            f"{path}: repository {name!r} has non-boolean "
            f"community_overlay: {community_overlay!r}"
        )
    if not community_overlay:
        return None

    return name, _parse_unmask_packages(
        entry.get("unmask_packages"), name, path
    )


def parse_potential_memory_defaults(path: Path) -> AllowlistState:
    """Parse community overlays and unmasked atoms from defaults/main.yml."""
    try:
        import yaml
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "PyYAML (python3-yaml) is required to parse "
            "potential-memory defaults",
            name=exc.name,
        ) from exc

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected top-level YAML mapping")
    if "portage_ebuild_repositories" not in data:
        raise ValueError(
            f"{path}: missing top-level 'portage_ebuild_repositories' key"
        )

    repos = data["portage_ebuild_repositories"]
    if repos is None:
        repos = []
    if not isinstance(repos, list):
        raise ValueError(
            f"{path}: 'portage_ebuild_repositories' must be a list"
        )

    seen_names: set[str] = set()
    overlays: set[str] = set()
    atoms: set[str] = set()

    for idx, entry in enumerate(repos, start=1):
        parsed = _parse_repo_entry(entry, idx, path, seen_names)
        if parsed is not None:
            name, entry_atoms = parsed
            overlays.add(name)
            atoms.update(entry_atoms)

    return AllowlistState(
        overlays=frozenset(overlays), atoms=frozenset(atoms)
    )


def compare_allowlists(
    expected: AllowlistState, actual: AllowlistState
) -> DriftReport:
    """Compare fluffy-couscous (expected) against potential-memory (actual)."""
    return DriftReport(
        missing_overlays=tuple(sorted(expected.overlays - actual.overlays)),
        extra_overlays=tuple(sorted(actual.overlays - expected.overlays)),
        missing_atoms=tuple(sorted(expected.atoms - actual.atoms)),
        extra_atoms=tuple(sorted(actual.atoms - expected.atoms)),
    )


def format_drift_lines(report: DriftReport) -> list[str]:
    """Format human-readable drift details."""
    lines = [
        "Overlay allowlist drift detected between fluffy-couscous and "
        "potential-memory:"
    ]
    if report.missing_overlays:
        lines.append("  Overlays missing from potential-memory:")
        lines.extend(f"    - {ov}" for ov in report.missing_overlays)
    if report.extra_overlays:
        lines.append("  Extra overlays only in potential-memory:")
        lines.extend(f"    + {ov}" for ov in report.extra_overlays)
    if report.missing_atoms:
        lines.append("  Atoms missing from potential-memory:")
        lines.extend(f"    - {atom}" for atom in report.missing_atoms)
    if report.extra_atoms:
        lines.append("  Extra atoms only in potential-memory:")
        lines.extend(f"    + {atom}" for atom in report.extra_atoms)
    return lines


def format_annotation_summary(report: DriftReport) -> str:
    """Format a concise single-line summary for GitHub Actions annotations."""
    parts: list[str] = []
    if report.missing_overlays:
        parts.append(
            "missing overlays in potential-memory: "
            + ", ".join(report.missing_overlays)
        )
    if report.extra_overlays:
        parts.append(
            "extra overlays in potential-memory: "
            + ", ".join(report.extra_overlays)
        )
    if report.missing_atoms:
        parts.append(
            "missing atoms in potential-memory: "
            + ", ".join(report.missing_atoms)
        )
    if report.extra_atoms:
        parts.append(
            "extra atoms in potential-memory: "
            + ", ".join(report.extra_atoms)
        )
    return "; ".join(parts)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Check that fluffy-couscous overlay allowlists match "
            "potential-memory roles/portage/defaults/main.yml."
        )
    )
    parser.add_argument(
        "--defaults-file",
        help="Path to potential-memory roles/portage/defaults/main.yml.",
        required=True,
        type=Path,
    )
    parser.add_argument(
        "--mask-file",
        default=None,
        help="Optional path to fluffy-couscous package.mask/overlays.",
        type=Path,
    )
    parser.add_argument(
        "--unmask-file",
        help="Path to fluffy-couscous package.unmask/overlays.",
        required=True,
        type=Path,
    )
    parser.add_argument(
        "--warn-only",
        action="store_true",
        help=(
            "Emit a GitHub Actions ::warning:: annotation and exit 0 when "
            "drift is detected (parse and I/O errors still fail)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the overlay allowlist drift check."""
    args = parse_args(argv)
    try:
        expected = parse_unmask_file(args.unmask_file, args.mask_file)
        actual = parse_potential_memory_defaults(args.defaults_file)
    except (ModuleNotFoundError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    report = compare_allowlists(expected, actual)
    if not report.has_drift:
        print(
            f"Overlay allowlist matches potential-memory "
            f"({len(expected.overlays)} overlays, {len(expected.atoms)} atoms)."
        )
        return 0

    for line in format_drift_lines(report):
        print(line, file=sys.stderr)

    summary = format_annotation_summary(report)
    if args.warn_only:
        print(
            f"::warning title=Overlay Allowlist Drift::{summary}. "
            "Sync compact-orb/potential-memory roles/portage/defaults/main.yml "
            "after merging."
        )
        return 0

    print(f"::error title=Overlay Allowlist Drift::{summary}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
