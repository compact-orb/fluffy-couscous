"""GitHub Actions workflow and composite action YAML validation."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Iterator

from .scanner import MAX_REPORTED_ERRORS

_EXPR_RE = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)


def iter_run_blocks(data: dict[object, object]) -> Iterator[tuple[str, str]]:
    """Yield (label, run_body) pairs from workflow jobs or composite actions."""
    runs = data.get("runs")
    if isinstance(runs, dict):
        for step in runs.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                yield str(step.get("name", "<unnamed>")), step["run"]
    jobs = data.get("jobs")
    if isinstance(jobs, dict):
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                if isinstance(step, dict) and isinstance(step.get("run"), str):
                    step_name = step.get("name", "<unnamed>")
                    yield f"{job_name}/{step_name}", step["run"]


def _check_run_block(rel_path: str, label: str, run_body: str) -> list[str]:
    errors: list[str] = []
    for lineno, line in enumerate(run_body.splitlines(), start=1):
        if "\t" in line:
            errors.append(
                f"{rel_path} [{label}]:L{lineno}: tab character not allowed"
            )
        if len(line) > 80:
            errors.append(
                f"{rel_path} [{label}]:L{lineno}: exceeds 80 columns "
                f"({len(line)})"
            )
    sanitized = _EXPR_RE.sub("EXPR_PLACEHOLDER", run_body)
    proc = subprocess.run(
        ["bash", "-n"],
        input=sanitized,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = proc.stderr.strip().splitlines()[:3]
        errors.append(
            f"{rel_path} [{label}]: bash -n failed: {'; '.join(err_msg)}"
        )
    return errors


def check_workflow_yaml(root: Path = Path(".")) -> int:
    """Validate workflow and action YAML files and inline bash run blocks."""
    try:
        import yaml
    except ModuleNotFoundError:
        print(
            "ERROR: PyYAML (python3-yaml) is required for "
            "workflow-yaml checks",
            file=sys.stderr,
        )
        return 1

    paths = sorted(
        list(root.glob(".github/workflows/*.yml"))
        + list(root.glob(".github/actions/*/action.yml")),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    if not paths:
        print("ERROR: No workflow or action YAML files found", file=sys.stderr)
        return 1

    errors: list[str] = []
    run_count = 0

    for path in paths:
        rel_path = path.relative_to(root).as_posix()
        try:
            with path.open(encoding="utf-8") as handle:
                data = yaml.safe_load(handle)
        except yaml.YAMLError as exc:
            print(
                f"ERROR: {rel_path}: failed to parse YAML: {exc}",
                file=sys.stderr,
            )
            return 1
        if not isinstance(data, dict):
            print(
                f"ERROR: {rel_path} did not parse to a YAML mapping",
                file=sys.stderr,
            )
            return 1
        for label, run_body in iter_run_blocks(data):
            run_count += 1
            errors.extend(_check_run_block(rel_path, label, run_body))

    if errors:
        for err in errors[:MAX_REPORTED_ERRORS]:
            print(f"ERROR: {err}", file=sys.stderr)
        if len(errors) > MAX_REPORTED_ERRORS:
            extra = len(errors) - MAX_REPORTED_ERRORS
            print(
                f"ERROR: ... and {extra} more workflow YAML violations",
                file=sys.stderr,
            )
        return 1

    print(
        f"Validated {len(paths)} YAML files and {run_count} inline run blocks."
    )
    return 0
