#!/usr/bin/env python3
"""Stdlib-only parallel runner for offline Python unittest modules."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)


@dataclass(frozen=True)
class ModuleResult:
    """Captured execution outcome for a single unittest module."""

    module: str
    returncode: int
    duration: float
    test_count: int
    stdout: str
    stderr: str


def discover_modules(tests_dir: Path = TESTS_DIR) -> list[str]:
    """Return discovered tests.test_* module names ordered largest first."""
    paths = sorted(
        tests_dir.glob("test_*.py"),
        key=lambda p: (-p.stat().st_size, p.name),
    )
    return [f"tests.{path.stem}" for path in paths]


def run_module(module: str) -> ModuleResult:
    """Execute one unittest module in an isolated temp and GPG environment."""
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="fc-") as tmp_dir:
        os.chmod(tmp_dir, 0o755)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = tmp_dir
        env.pop("GNUPGHOME", None)
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", module],
            capture_output=True,
            check=False,
            cwd=REPO_ROOT,
            env=env,
            text=True,
        )
    elapsed = time.monotonic() - start
    match = RAN_RE.search(proc.stderr)
    count = int(match.group(1)) if match else 0
    return ModuleResult(
        module=module,
        returncode=proc.returncode,
        duration=elapsed,
        test_count=count,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the parallel test runner."""
    parser = argparse.ArgumentParser(
        description="Run tests/test_*.py modules in parallel using stdlib."
    )
    parser.add_argument(
        "-j",
        "--jobs",
        default=0,
        help="Worker process count (default: CPU count).",
        type=int,
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print per-module completion timings.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Discover and execute all offline Python unittest modules in parallel."""
    args = parse_args(argv)
    modules = discover_modules()
    if not modules:
        print("ERROR: No test_*.py modules found under tests/", file=sys.stderr)
        return 1

    workers = args.jobs if args.jobs > 0 else (os.cpu_count() or 1)
    workers = max(1, min(workers, len(modules)))

    start = time.monotonic()
    results: list[ModuleResult] = []
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=workers
    ) as executor:
        futures = {
            executor.submit(run_module, mod): mod for mod in modules
        }
        for future in concurrent.futures.as_completed(futures):
            res = future.result()
            results.append(res)
            if args.verbose:
                status = "OK" if res.returncode == 0 else "FAIL"
                print(
                    f"[{status}] {res.module} "
                    f"({res.test_count} tests, {res.duration:.2f}s)"
                )

    elapsed = time.monotonic() - start
    total_tests = sum(r.test_count for r in results)
    failures = sorted(
        (r for r in results if r.returncode != 0),
        key=lambda r: r.module,
    )

    if failures:
        for res in failures:
            print(
                f"\n--- FAILED: {res.module} (exit {res.returncode}, "
                f"{res.duration:.2f}s) ---",
                file=sys.stderr,
            )
            if res.stdout:
                print(res.stdout, end="", file=sys.stderr)
            if res.stderr:
                print(res.stderr, end="", file=sys.stderr)
        failed_names = ", ".join(r.module for r in failures)
        print(
            f"\nFAILED: {len(failures)}/{len(results)} modules failed "
            f"({total_tests} tests in {elapsed:.2f}s, {workers} workers): "
            f"{failed_names}",
            file=sys.stderr,
        )
        return 1

    print(
        f"Ran {total_tests} tests across {len(results)} modules "
        f"in {elapsed:.2f}s ({workers} workers) - OK"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
