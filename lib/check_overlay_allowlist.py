#!/usr/bin/env python3
"""Compare fluffy-couscous overlay allowlist against potential-memory."""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

MASK_RE = re.compile(r"^\*/\*::([A-Za-z0-9_.-]+)$")
UNMASK_RE = re.compile(
    r"^([a-z0-9]+-[a-z0-9]+/[A-Za-z0-9_+.-]+)::([A-Za-z0-9_.-]+)$"
)
PKG_RE = re.compile(r"^[a-z0-9]+-[a-z0-9]+/[A-Za-z0-9_+.-]+$")
OVERLAY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

TRUE_VALUES = frozenset({"true", "yes", "on"})
FALSE_VALUES = frozenset({"false", "no", "off"})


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


def _strip_yaml_comment(line: str) -> str:
    """Strip an unquoted YAML '#' comment from a line."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _unquote_yaml_scalar(value: str) -> str:
    """Strip surrounding matching single or double quotes from a YAML scalar."""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        inner = text[1:-1]
        if text[0] == "'":
            return inner.replace("''", "'")
        return inner
    return text


def _parse_yaml_bool(value: str, context: str) -> bool:
    """Parse a YAML boolean scalar."""
    lower = _unquote_yaml_scalar(value).lower()
    if lower in TRUE_VALUES:
        return True
    if lower in FALSE_VALUES:
        return False
    raise ValueError(f"{context}: invalid boolean value {value!r}")


def _parse_flow_list(raw: str, context: str) -> list[str]:
    """Parse a YAML inline flow list like '[]' or '[a/b, c/d]'."""
    text = raw.strip()
    if not (text.startswith("[") and text.endswith("]")):
        raise ValueError(f"{context}: invalid list value {raw!r}")
    inner = text[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    for part in inner.split(","):
        item = _unquote_yaml_scalar(part)
        if not item:
            raise ValueError(f"{context}: empty entry in list {raw!r}")
        items.append(item)
    return items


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


def _extract_repos_section(path: Path) -> list[tuple[int, int, str]]:
    """Return (lineno, indent, text) lines for portage_ebuild_repositories."""
    found_key = False
    in_repos = False
    section: list[tuple[int, int, str]] = []

    for lineno, raw in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        cleaned = _strip_yaml_comment(raw).rstrip()
        stripped = cleaned.strip()
        if not stripped or stripped in ("---", "..."):
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))

        if indent == 0 and not stripped.startswith("-"):
            if stripped == "portage_ebuild_repositories:":
                found_key = True
                in_repos = True
                continue
            if stripped.startswith("portage_ebuild_repositories:"):
                val = stripped.split(":", 1)[1].strip()
                if val == "[]":
                    return []
                raise ValueError(
                    f"{path}:{lineno}: unsupported "
                    f"portage_ebuild_repositories value {val!r}"
                )
            if in_repos:
                break
            continue

        if in_repos:
            section.append((lineno, indent, stripped))

    if not found_key:
        raise ValueError(
            f"{path}: missing top-level 'portage_ebuild_repositories' key"
        )
    return section


def _consume_unmask_item(
    entry: dict[str, object],
    stripped: str,
    indent: int,
    unmask_key_indent: int,
    path: Path,
    lineno: int,
) -> bool:
    """Consume an unmask_packages block-list line; return False when done."""
    if indent >= unmask_key_indent and stripped.startswith("- "):
        pkg = _unquote_yaml_scalar(stripped[2:])
        if not pkg:
            raise ValueError(
                f"{path}:{lineno}: empty unmask_packages entry"
            )
        cast_list = entry["unmask_packages"]
        assert isinstance(cast_list, list)
        cast_list.append(pkg)
        return True
    if indent > unmask_key_indent and not stripped.startswith("-"):
        raise ValueError(
            f"{path}:{lineno}: unexpected mapping under "
            f"unmask_packages: {stripped!r}"
        )
    return False


def _start_repo_entry(
    stripped: str, path: Path, lineno: int
) -> dict[str, object]:
    """Create a new repository entry dict from a '- ...' list line."""
    entry: dict[str, object] = {
        "name": None,
        "community_overlay": False,
        "unmask_packages": [],
        "line": lineno,
    }
    rest = stripped[2:].strip()
    if rest:
        _apply_repo_field(entry, rest, path, lineno)
    return entry


def _apply_entry_field_line(
    current: dict[str, object] | None,
    item_indent: int | None,
    indent: int,
    stripped: str,
    path: Path,
    lineno: int,
) -> bool:
    """Validate indentation and apply a field line to the current repo."""
    if current is None or item_indent is None:
        raise ValueError(
            f"{path}:{lineno}: unexpected content under "
            f"portage_ebuild_repositories: {stripped!r}"
        )
    if indent <= item_indent:
        raise ValueError(
            f"{path}:{lineno}: unexpected indentation under "
            f"portage_ebuild_repositories: {stripped!r}"
        )
    if ":" in stripped and not stripped.startswith("- "):
        return _apply_repo_field(current, stripped, path, lineno)
    return False


def _collect_repo_entries(path: Path) -> list[dict[str, object]]:
    """Extract portage_ebuild_repositories entries from defaults/main.yml."""
    repos: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    item_indent: int | None = None
    unmask_key_indent: int | None = None

    for lineno, indent, stripped in _extract_repos_section(path):
        if unmask_key_indent is not None and current is not None:
            if _consume_unmask_item(
                current, stripped, indent, unmask_key_indent, path, lineno
            ):
                continue
            unmask_key_indent = None

        if stripped.startswith("- ") and (
            item_indent is None or indent == item_indent
        ):
            item_indent = indent
            current = _start_repo_entry(stripped, path, lineno)
            repos.append(current)
            continue

        if _apply_entry_field_line(
            current, item_indent, indent, stripped, path, lineno
        ):
            unmask_key_indent = indent

    return repos


def _apply_repo_field(
    entry: dict[str, object],
    text: str,
    path: Path,
    lineno: int,
) -> bool:
    """Apply a 'key: value' line to a repo entry; return True if block list."""
    if ":" not in text:
        raise ValueError(
            f"{path}:{lineno}: expected 'key: value', got {text!r}"
        )
    key, raw_val = text.split(":", 1)
    key = key.strip()
    val = raw_val.strip()

    if key == "name":
        name = _unquote_yaml_scalar(val)
        if not name or not OVERLAY_RE.match(name):
            raise ValueError(
                f"{path}:{lineno}: invalid repository name {val!r}"
            )
        entry["name"] = name
    elif key == "community_overlay":
        entry["community_overlay"] = _parse_yaml_bool(
            val, f"{path}:{lineno}"
        )
    elif key == "unmask_packages":
        if val == "":
            return True
        pkgs = _parse_flow_list(val, f"{path}:{lineno}")
        cast_list = entry["unmask_packages"]
        assert isinstance(cast_list, list)
        cast_list.extend(pkgs)
    return False


def parse_potential_memory_defaults(path: Path) -> AllowlistState:
    """Parse community overlays and unmasked atoms from defaults/main.yml."""
    entries = _collect_repo_entries(path)
    seen_names: set[str] = set()
    overlays: set[str] = set()
    atoms: set[str] = set()

    for entry in entries:
        name = entry["name"]
        lineno = entry["line"]
        if not isinstance(name, str) or not name:
            raise ValueError(
                f"{path}:{lineno}: repository entry missing 'name'"
            )
        if name in seen_names:
            raise ValueError(
                f"{path}:{lineno}: duplicate repository name {name!r}"
            )
        seen_names.add(name)

        if not entry["community_overlay"]:
            continue

        overlays.add(name)
        pkgs = entry["unmask_packages"]
        assert isinstance(pkgs, list)
        for pkg in pkgs:
            if not isinstance(pkg, str) or not PKG_RE.match(pkg):
                raise ValueError(
                    f"{path}:{lineno}: invalid unmask_packages atom {pkg!r} "
                    f"for overlay {name!r}"
                )
            atoms.add(f"{pkg}::{name}")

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
    except (OSError, ValueError) as exc:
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
