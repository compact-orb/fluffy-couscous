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
    if ! command -v shellcheck >/dev/null 2>&1; then
        echo "ERROR: shellcheck is required" >&2
        return 1
    fi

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

check_python_syntax() {
    local -a py_files=()
    local py_file
    while IFS= read -r -d '' py_file; do
        py_files+=("${py_file}")
    done < <(find . -name '*.py' -not -path './.git/*' -print0 |
        sort --zero-terminated)

    if (( ${#py_files[@]} == 0 )); then
        echo "ERROR: No .py files found" >&2
        return 1
    fi

    local pycache_dir
    pycache_dir="$(mktemp --directory)"
    local rc=0
    PYTHONPYCACHEPREFIX="${pycache_dir}" python3 -m py_compile \
        "${py_files[@]}" || rc=$?
    rm --force --recursive "${pycache_dir}"
    if (( rc != 0 )); then
        return "${rc}"
    fi
    echo "Checked ${#py_files[@]} Python files with py_compile."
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

check_shell_invariants() {
    PYTHONDONTWRITEBYTECODE=1 python3 - <<'EOF'
import pathlib
import re
import sys

root = pathlib.Path(".")
shell_files = sorted(
    p for p in root.rglob("*.sh")
    if ".git" not in p.parts
    and "tests" not in p.parts
    and p.is_file()
)
if not shell_files:
    sys.exit("ERROR: No .sh files found")

errors = []
heredoc_re = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
req_decl_re = re.compile(r"^\s*required_commands=\(")
req_call_re = re.compile(
    r"\b(?:check_required_commands|init_stage_build)\b"
)
source_common_re = re.compile(
    r"(?:^|\s)(?:source|\.)\s+.*lib/common\.sh"
)
top_trap_exit_re = re.compile(
    r"^trap\s+.*(?:^|[\s\"'])EXIT(?:[\s\"']|$)"
)
func_start_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\(\)\s*\{")
mktemp_assign_re = re.compile(
    r"^\s*(?:(?:local|declare|export)\s+)?([A-Za-z_][A-Za-z0-9_]*)="
    r"['\"]?\$\(\s*(?:sudo\s+)?mktemp\b"
)
temp_reg_re = re.compile(
    r"\bregister_(?:temp_path|secret_temp_file|secret_temp_dir)\s+"
    r"[\"']?\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?"
)
exempt_marker = "lint: allow-untracked-mktemp"

for path in shell_files:
    rel_path = path.as_posix().lstrip("./")
    lines = path.read_text(encoding="utf-8").splitlines()
    heredoc_end = None
    in_single_quote = False
    logical_line = ""
    declares_req_line = None
    calls_req_check = False
    sources_common = False
    trap_exit_lines = []
    scope_id = 0
    next_scope_id = 1
    mktemp_assigns = []
    temp_regs = []

    for lineno, line in enumerate(lines, start=1):
        if heredoc_end is not None:
            logical_line = ""
            if line.strip() == heredoc_end:
                heredoc_end = None
            continue

        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            logical_line = ""
            continue

        if not in_single_quote:
            continues = (len(line) - len(line.rstrip("\\"))) % 2 == 1
            logical_line += line[:-1] if continues else line
            if declares_req_line is None and req_decl_re.search(line):
                declares_req_line = lineno
            if req_call_re.search(line):
                calls_req_check = True
            if source_common_re.search(logical_line):
                sources_common = True
            if top_trap_exit_re.search(line):
                trap_exit_lines.append(lineno)
            if func_start_re.match(line):
                scope_id = next_scope_id
                next_scope_id += 1
            elif line.startswith("}"):
                scope_id = 0
            mk_match = mktemp_assign_re.match(line)
            if mk_match:
                prev_line = lines[lineno - 2] if lineno >= 2 else ""
                if (
                    exempt_marker not in line
                    and exempt_marker not in prev_line
                ):
                    mktemp_assigns.append(
                        (scope_id, lineno, mk_match.group(1))
                    )
            for reg_match in temp_reg_re.finditer(line):
                temp_regs.append((scope_id, lineno, reg_match.group(1)))
            if not continues:
                logical_line = ""
        else:
            logical_line = ""

        if line.count("'") % 2 == 1:
            in_single_quote = not in_single_quote
            if in_single_quote:
                logical_line = ""

        if not in_single_quote:
            match = heredoc_re.search(line)
            if match:
                heredoc_end = match.group(1)
                logical_line = ""

    if declares_req_line is not None and not calls_req_check:
        errors.append(
            f"{path}:{declares_req_line}: declares required_commands=("
            " without calling check_required_commands"
        )

    is_common_sh = rel_path == "lib/common.sh"
    if sources_common and not is_common_sh:
        for lineno in trap_exit_lines:
            errors.append(
                f"{path}:{lineno}: top-level EXIT trap overwrites"
                " lib/common.sh; use register_exit_hook"
            )

    if rel_path.startswith("lib/") or sources_common:
        for assign_scope, assign_line, var_name in mktemp_assigns:
            registered = any(
                reg_scope == assign_scope
                and reg_var == var_name
                and reg_line > assign_line
                and (assign_scope != 0 or reg_line <= assign_line + 10)
                for reg_scope, reg_line, reg_var in temp_regs
            )
            if not registered:
                errors.append(
                    f"{path}:{assign_line}: mktemp assignment '{var_name}'"
                    " is not registered; call register_temp_path/"
                    "register_secret_temp_{file,dir} or add "
                    "'# lint: allow-untracked-mktemp'"
                )

if errors:
    for err in errors[:50]:
        print(f"ERROR: {err}", file=sys.stderr)
    sys.exit(1)

print(f"Shell invariant checks passed for {len(shell_files)} files.")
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
    local py_bin
    py_bin="$(find_yaml_python)"
    PYTHONDONTWRITEBYTECODE=1 "${py_bin}" tests/run_tests.py
    ./tests/test_binpkg_upload.sh
    ./tests/test_sparse_packaging.sh
}

usage() {
    cat <<'EOF'
Usage: ./lint.sh [options]

Run offline lint, style, shell invariant, workflow YAML, and test checks for
fluffy-couscous.

Options:
  --help, -h   Show this help message and exit
  --lint-only  Run only static lint, style, invariant, and YAML checks

Exit codes:
  0  All selected checks passed
  1  Check failed, required tool missing, or invalid option
EOF
}

main() {
    cd "${REPO_ROOT}"

    local lint_only=0
    while (( ${#} > 0 )); do
        case "${1}" in
            -h|--help)
                usage
                exit 0
                ;;
            --lint-only)
                lint_only=1
                shift
                ;;
            *)
                echo "ERROR: Unknown option: ${1}" >&2
                usage >&2
                exit 1
                ;;
        esac
    done

    check_shell_syntax_and_lint
    check_python_syntax
    check_style_rules
    check_shell_invariants
    check_workflow_yaml

    if (( lint_only == 0 )); then
        run_offline_tests
    fi

    echo "All checks passed."
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
