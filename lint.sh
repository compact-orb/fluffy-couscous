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
    # lint: allow-unchecked (checked below via empty-array guard)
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
    # lint: allow-unchecked (checked below via empty-array guard)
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
    local py_bin="python3"
    PYTHONDONTWRITEBYTECODE=1 "${py_bin}" \
        "${REPO_ROOT}/lib/lint_checks.py" style
}

check_shell_invariants() {
    local py_bin="python3"
    PYTHONDONTWRITEBYTECODE=1 "${py_bin}" \
        "${REPO_ROOT}/lib/lint_checks.py" invariants
}

check_workflow_yaml() {
    local py_bin
    py_bin="$(find_yaml_python)"
    PYTHONDONTWRITEBYTECODE=1 "${py_bin}" \
        "${REPO_ROOT}/lib/lint_checks.py" workflow-yaml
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
