#!/usr/bin/env bash
# Run offline lint, style, YAML, and test checks for fluffy-couscous.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

find_yaml_python() {
    local candidate
    for candidate in python3 /usr/bin/python3; do
        if command -v "${candidate}" >/dev/null 2>&1 &&
            "${candidate}" -c 'import yaml' 2>/dev/null; then
            printf '%s\n' "${candidate}"
            return 0
        fi
    done
    echo "ERROR: python3 with PyYAML (python3-yaml) is required" >&2
    return 1
}

collect_shell_scripts() {
    find . -name '*.sh' -not -path './.git/*' -print0 | sort --zero-terminated
}

check_shell_syntax_and_lint() {
    local -a scripts=()
    local script
    while IFS= read -r -d '' script; do
        scripts+=("${script}")
    done < <(collect_shell_scripts)

    if (( ${#scripts[@]} == 0 )); then
        echo "ERROR: No .sh files found" >&2
        exit 1
    fi

    for script in "${scripts[@]}"; do
        bash -n "${script}"
    done

    shellcheck \
        --exclude=SC1090,SC2034,SC2154 \
        --severity=warning \
        --shell=bash \
        "${scripts[@]}"
    echo "Checked ${#scripts[@]} shell scripts with bash -n and shellcheck."
}

check_style_rules() {
    PYTHONDONTWRITEBYTECODE=1 python3 - <<'EOF'
import pathlib
import re
import sys

root = pathlib.Path(".")
code_files = sorted(
    p for p in root.rglob("*")
    if ".git" not in p.parts
    and p.is_file()
    and p.suffix in {".sh", ".py"}
)
if not code_files:
    sys.exit("ERROR: No .sh or .py files found")

errors = []
heredoc_re = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")

for path in code_files:
    lines = path.read_text(encoding="utf-8").splitlines()
    heredoc_end = None
    prev_continues = False
    in_single_quote = False

    for lineno, line in enumerate(lines, start=1):
        if "\t" in line:
            errors.append(f"{path}:{lineno}: tab character not allowed")
        if len(line) > 80:
            errors.append(
                f"{path}:{lineno}: exceeds 80 columns ({len(line)})"
            )

        if path.suffix != ".sh":
            continue

        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                heredoc_end = None
            prev_continues = False
            continue

        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            prev_continues = False
            continue

        if not in_single_quote and not prev_continues:
            lead = len(line) - len(line.lstrip(" "))
            if lead % 4 != 0:
                errors.append(
                    f"{path}:{lineno}: indentation {lead} is not a "
                    "multiple of 4 spaces"
                )

        if line.count("'") % 2 == 1:
            in_single_quote = not in_single_quote

        if not in_single_quote:
            match = heredoc_re.search(line)
            if match:
                heredoc_end = match.group(1)

        prev_continues = (
            stripped.endswith("\\")
            or stripped.endswith("&&")
            or stripped.endswith("||")
            or stripped.endswith("|")
        )

if errors:
    for err in errors[:50]:
        print(f"ERROR: {err}", file=sys.stderr)
    if len(errors) > 50:
        print(
            f"ERROR: ... and {len(errors) - 50} more style violations",
            file=sys.stderr,
        )
    sys.exit(1)

print(f"Style checks passed for {len(code_files)} files.")
EOF
}

check_workflow_yaml() {
    local py_bin
    py_bin="$(find_yaml_python)"
    "${py_bin}" - <<'EOF'
import glob
import re
import subprocess
import sys
import yaml

paths = sorted(
    glob.glob(".github/workflows/*.yml")
    + glob.glob(".github/actions/*/action.yml")
)
if not paths:
    sys.exit("ERROR: No workflow or action YAML files found")

expr_re = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
errors = []
run_count = 0

def iter_run_blocks(data):
    runs = data.get("runs")
    if isinstance(runs, dict):
        for step in runs.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                yield step.get("name", "<unnamed>"), step["run"]
    jobs = data.get("jobs")
    if isinstance(jobs, dict):
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                if isinstance(step, dict) and isinstance(step.get("run"), str):
                    label = f"{job_name}/{step.get('name', '<unnamed>')}"
                    yield label, step["run"]

for path in paths:
    with open(path, encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        sys.exit(f"ERROR: {path} did not parse to a YAML mapping")
    for label, run_body in iter_run_blocks(data):
        run_count += 1
        for lineno, line in enumerate(run_body.splitlines(), start=1):
            if "\t" in line:
                errors.append(
                    f"{path} [{label}]:L{lineno}: tab character not allowed"
                )
            if len(line) > 80:
                errors.append(
                    f"{path} [{label}]:L{lineno}: exceeds 80 columns "
                    f"({len(line)})"
                )
        sanitized = expr_re.sub("EXPR_PLACEHOLDER", run_body)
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
                f"{path} [{label}]: bash -n failed: {'; '.join(err_msg)}"
            )

if errors:
    for err in errors[:50]:
        print(f"ERROR: {err}", file=sys.stderr)
    sys.exit(1)

print(
    f"Validated {len(paths)} YAML files and {run_count} inline run blocks."
)
EOF
}

run_offline_tests() {
    PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py
    ./tests/test_binpkg_upload.sh
    ./tests/test_sparse_packaging.sh
}

main() {
    cd "${REPO_ROOT}"

    local lint_only=0
    while (( ${#} > 0 )); do
        case "${1}" in
            --lint-only)
                lint_only=1
                shift
                ;;
            --help)
                echo "Usage: ./lint.sh [--lint-only]"
                exit 0
                ;;
            *)
                echo "ERROR: Unknown option: ${1}" >&2
                exit 1
                ;;
        esac
    done

    check_shell_syntax_and_lint
    check_style_rules
    check_workflow_yaml

    if (( lint_only == 0 )); then
        run_offline_tests
    fi

    echo "All checks passed."
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
