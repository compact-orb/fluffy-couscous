#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# PR-gated upstream sync for community Gentoo overlays.
#
# Compares upstream/<branch> against <fork>/<branch>. If the diff touches any
# allowlisted package path for <overlay> (from package.unmask/overlays),
# eclass/, metadata/, or profiles/, pushes a sync branch and opens or updates
# a Pull Request on <fork> instead of updating <branch> directly.

required_commands=(
    "awk"
    "cat"
    "dirname"
    "gh"
    "git"
    "mktemp"
    "realpath"
    "rm"
    "sort"
)

source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/core.sh")"

SIGN_GNUPGHOME=""
SIGNING_FPR=""
SIGNING_NAME="compact-orb"
SIGNING_EMAIL="compact-orb@compact-orb.ovh"
TMP_DIR=""

cli_define_option "BRANCH" "--branch" "Branch name to sync" 0 "master"
cli_define_option "FORK_REPO" "--fork" "Target fork repository on GitHub" 1
cli_define_option "FORK_URL" "--fork-url" \
    "Optional Git URL override for fork" 0 ""
cli_define_option "OVERLAY" "--overlay" \
    "Portage overlay name (e.g. guru)" 1
cli_define_flag "SIGN_COMMITS" "--sign" \
    "Sign sync merge commits using SIGNING_KEY" 0
cli_define_option "UNMASK_FILE" "--unmask-file" \
    "Path to package.unmask allowlist file" 0 \
    "${WORK_DIR}/portage/stage3/package.unmask/overlays"
cli_define_option "UPSTREAM_REPO" "--upstream" \
    "Upstream repository on GitHub" 1
cli_define_option "UPSTREAM_URL" "--upstream-url" \
    "Optional Git URL override for upstream" 0 ""
cli_define_env "SIGNING_KEY" \
    "PGP private key for signing sync merge commits (required with --sign)" 0

cli_parse "${@}"

empty_options=()
if [[ -z "${OVERLAY}" ]]; then
    empty_options+=("--overlay")
fi
if [[ -z "${FORK_REPO}" ]]; then
    empty_options+=("--fork")
fi
if [[ -z "${UPSTREAM_REPO}" ]]; then
    empty_options+=("--upstream")
fi
if [[ -z "${BRANCH}" ]]; then
    empty_options+=("--branch")
fi
if [[ -z "${UNMASK_FILE}" ]]; then
    empty_options+=("--unmask-file")
fi
if (( ${#empty_options[@]} == 1 )); then
    log_error "Option must be non-empty: ${empty_options[0]}"
    exit 1
elif (( ${#empty_options[@]} > 1 )); then
    empty_options_str="${empty_options[0]}"
    for opt in "${empty_options[@]:1}"; do
        empty_options_str+=", ${opt}"
    done
    log_error "Options must be non-empty: ${empty_options_str}"
    exit 1
fi

if [[ ! -f "${UNMASK_FILE}" ]]; then
    log_error "Unmask file not found: ${UNMASK_FILE}"
    exit 1
fi

if (( SIGN_COMMITS == 1 )); then
    if [[ -z "${SIGNING_KEY:-}" ]]; then
        log_error "--sign requires a non-empty SIGNING_KEY env var."
        exit 1
    fi
    # shellcheck source=../lib/common/gpg.sh
    source "${WORK_DIR}/lib/common/gpg.sh"
    required_commands+=(
        "chmod" # Required by lib/common/gpg.sh
        "gpg"
        "gpgconf" # Required by lib/common/gpg.sh
    )
fi

check_required_commands

_sync_max_attempts="${SYNC_GIT_MAX_ATTEMPTS:-3}"
_sync_retry_delay="${SYNC_RETRY_DELAY:-2}"
GIT_RETRY_MAX_ATTEMPTS="${GIT_RETRY_MAX_ATTEMPTS:-${_sync_max_attempts}}"
GIT_RETRY_DELAY="${GIT_RETRY_DELAY:-${_sync_retry_delay}}"
GH_RETRY_MAX_ATTEMPTS="${GH_RETRY_MAX_ATTEMPTS:-${_sync_max_attempts}}"
GH_RETRY_DELAY="${GH_RETRY_DELAY:-${_sync_retry_delay}}"

if [[ -z "${FORK_URL}" ]]; then
    FORK_URL="https://github.com/${FORK_REPO}.git"
fi

if [[ -z "${UPSTREAM_URL}" ]]; then
    UPSTREAM_URL="https://github.com/${UPSTREAM_REPO}.git"
fi

# Extract allowlisted <category>/<package> paths for this overlay.
# Always include eclass, metadata, and profiles as sensitive prefixes.
parse_sensitive_prefixes() {
    local unmask_path="${1}"
    local overlay_name="${2}"

    printf 'eclass\nmetadata\nprofiles\n'
    awk -v overlay="${overlay_name}" '
        {
            sub(/#.*/, "")
            gsub(/^[ \t]+|[ \t]+$/, "")
            if ($0 == "") next
            atom = $1
            suffix = "::" overlay
            if (length(atom) <= length(suffix)) next
            if (substr(atom, length(atom) - length(suffix) + 1) != suffix) {
                next
            }
            atom = substr(atom, 1, length(atom) - length(suffix))
            sub(/^[<>=~!]+/, "", atom)
            sub(/:.*$/, "", atom)
            sub(/\[.*$/, "", atom)
            if (atom ~ /^[A-Za-z0-9_+.-]+\/[A-Za-z0-9_+.-]+$/) {
                print atom
            }
        }
    ' "${unmask_path}" | sort --unique
}

SENSITIVE_PREFIXES_RAW="$(
    parse_sensitive_prefixes "${UNMASK_FILE}" "${OVERLAY}"
)"
mapfile -t SENSITIVE_PREFIXES <<< "${SENSITIVE_PREFIXES_RAW}"

is_sensitive_path() {
    local changed_path="${1}"
    local prefix
    for prefix in "${SENSITIVE_PREFIXES[@]}"; do
        if [[ "${changed_path}" == "${prefix}" || \
              "${changed_path}" == "${prefix}/"* ]]; then
            return 0
        fi
    done
    return 1
}

resolve_remote_sha() {
    local remote_url="${1}"
    local line
    line="$(git_network_retry -- ls-remote --heads "${remote_url}" \
        "refs/heads/${BRANCH}")" || return 1
    printf '%s\n' "${line%%[[:space:]]*}"
}

FORK_SHA="$(resolve_remote_sha "${FORK_URL}")"
UPSTREAM_SHA="$(resolve_remote_sha "${UPSTREAM_URL}")"

if [[ -z "${FORK_SHA}" ]]; then
    printf 'Error: branch %s not found on %s.\n' \
        "${BRANCH}" "${FORK_REPO}" >&2
    exit 1
fi

if [[ -z "${UPSTREAM_SHA}" ]]; then
    printf 'Error: branch %s not found on %s.\n' \
        "${BRANCH}" "${UPSTREAM_REPO}" >&2
    exit 1
fi

if (( SIGN_COMMITS == 0 )) && [[ "${FORK_SHA}" == "${UPSTREAM_SHA}" ]]; then
    printf '%s (%s) is already up to date at %s.\n' \
        "${FORK_REPO}" "${BRANCH}" "${FORK_SHA}"
    exit 0
fi

TMP_DIR="$(mktemp --directory)"
cleanup() {
    if (( SIGN_COMMITS == 1 )); then
        cleanup_ephemeral_gnupghome || true
    fi
    if [[ -n "${TMP_DIR}" ]]; then
        rm --force --recursive "${TMP_DIR}"
    fi
}
trap cleanup EXIT

setup_signing_keyring() {
    _create_empty_isolated_gnupghome "fluffy-gpg-sign" SIGN_GNUPGHOME
    cat > "${SIGN_GNUPGHOME}/gpg.conf" << 'EOF'
batch
no-tty
pinentry-mode loopback
EOF
    cat > "${SIGN_GNUPGHOME}/gpg-agent.conf" << 'EOF'
allow-loopback-pinentry
EOF
    GNUPGHOME="${SIGN_GNUPGHOME}" gpg --batch --import --quiet \
        <<< "${SIGNING_KEY}"

    local colons
    colons="$(GNUPGHOME="${SIGN_GNUPGHOME}" gpg --batch \
        --list-secret-keys --with-colons)"

    SIGNING_FPR="$(awk -F: '
        $1 == "sec" { in_sec = 1; next }
        in_sec && $1 == "fpr" { print $10; exit }
    ' <<< "${colons}")"
    if [[ -z "${SIGNING_FPR}" ]]; then
        log_error "Failed to extract signing key fingerprint."
        exit 1
    fi

    local uid_str
    uid_str="$(awk -F: '$1 == "uid" { print $10; exit }' <<< "${colons}")"
    if [[ "${uid_str}" =~ ^(.+)[[:space:]]\<([^>]+)\>$ ]]; then
        SIGNING_NAME="${BASH_REMATCH[1]}"
        SIGNING_EMAIL="${BASH_REMATCH[2]}"
    fi
}

is_signed_by_key() {
    local commit_ref="${1}"
    local raw_out
    if ! raw_out="$(GNUPGHOME="${SIGN_GNUPGHOME}" \
        git verify-commit --raw "${commit_ref}" 2>&1)"; then
        return 1
    fi
    _check_validsig_fingerprint "${raw_out}" "${SIGNING_FPR}"
}

commit_tree_sha() {
    local raw_commit
    raw_commit="$(git cat-file -p "${1}")" || return 1
    awk '
        /^$/ { exit }
        $1 == "tree" { print $2; exit }
    ' <<< "${raw_commit}"
}

commit_has_parent() {
    local commit_sha="${1}"
    local expected_parent="${2}"
    local raw_commit
    raw_commit="$(git cat-file -p "${commit_sha}")" || return 1
    awk -v parent="${expected_parent}" '
        /^$/ { exit }
        $1 == "parent" && $2 == parent { found = 1; exit }
        END { exit(found ? 0 : 1) }
    ' <<< "${raw_commit}"
}

fetch_full_remote() {
    local filter="${1}"
    local remote="${2}"
    local fetch_args=(
        "--filter=${filter}"
        --no-tags
        --quiet
    )
    if [[ "$(git rev-parse --is-shallow-repository)" == "true" ]]; then
        fetch_args+=(--unshallow)
    fi
    git_network_retry -- fetch "${fetch_args[@]}" "${remote}" "${BRANCH}"
}

cd "${TMP_DIR}"
git init --quiet
git config core.quotePath false
git remote add upstream "${UPSTREAM_URL}"
git remote add fork "${FORK_URL}"

printf 'Fetching %s (%s) and %s (%s)...\n' \
    "${FORK_REPO}" "${BRANCH}" "${UPSTREAM_REPO}" "${BRANCH}"

if (( SIGN_COMMITS == 1 )); then
    git_network_retry -- fetch --depth=1 --filter=tree:0 --no-tags --quiet \
        fork "${BRANCH}"
    FORK_SHA="$(git rev-parse "refs/remotes/fork/${BRANCH}")"
    setup_signing_keyring
    if is_signed_by_key "${FORK_SHA}"; then
        if [[ "${FORK_SHA}" == "${UPSTREAM_SHA}" ]]; then
            printf '%s (%s) is already up to date at %s.\n' \
                "${FORK_REPO}" "${BRANCH}" "${FORK_SHA}"
            exit 0
        elif commit_has_parent "${FORK_SHA}" "${UPSTREAM_SHA}"; then
            PROBED_UPSTREAM_SHA="${UPSTREAM_SHA}"
            git_network_retry -- fetch --depth=1 --filter=tree:0 --no-tags \
                --quiet upstream "${BRANCH}"
            UPSTREAM_SHA="$(git rev-parse "refs/remotes/upstream/${BRANCH}")"
            FORK_TREE="$(commit_tree_sha "${FORK_SHA}")"
            UPSTREAM_TREE="$(commit_tree_sha "${UPSTREAM_SHA}")"
            if [[ "${UPSTREAM_SHA}" == "${PROBED_UPSTREAM_SHA}" && \
                  -n "${FORK_TREE}" && \
                  "${FORK_TREE}" == "${UPSTREAM_TREE}" ]]; then
                printf '%s (%s) is already up to date at %s.\n' \
                    "${FORK_REPO}" "${BRANCH}" "${FORK_SHA}"
                exit 0
            fi
        fi
    fi
fi

fetch_full_remote "tree:0" fork
fetch_full_remote "blob:none" upstream

FORK_SHA="$(git rev-parse "refs/remotes/fork/${BRANCH}")"
UPSTREAM_SHA="$(git rev-parse "refs/remotes/upstream/${BRANCH}")"

if (( SIGN_COMMITS == 1 )); then
    FORK_TREE="$(commit_tree_sha "${FORK_SHA}")"
    UPSTREAM_TREE="$(commit_tree_sha "${UPSTREAM_SHA}")"
    if [[ -n "${FORK_TREE}" && "${FORK_TREE}" == "${UPSTREAM_TREE}" ]] && \
       git merge-base --is-ancestor "${UPSTREAM_SHA}" "${FORK_SHA}" && \
       is_signed_by_key "${FORK_SHA}"; then
        printf '%s (%s) is already up to date at %s.\n' \
            "${FORK_REPO}" "${BRANCH}" "${FORK_SHA}"
        exit 0
    fi
elif [[ "${FORK_SHA}" == "${UPSTREAM_SHA}" ]]; then
    printf '%s (%s) is already up to date at %s.\n' \
        "${FORK_REPO}" "${BRANCH}" "${FORK_SHA}"
    exit 0
fi

MATCHED_PATHS=()
exec {diff_fd}< <(
    git diff --name-only --no-renames -z "${FORK_SHA}" "${UPSTREAM_SHA}"
)
diff_pid="${!}"
while IFS= read -r -d '' changed_path <&"${diff_fd}"; do
    if [[ -n "${changed_path}" ]] && is_sensitive_path "${changed_path}"; then
        MATCHED_PATHS+=("${changed_path}")
    fi
done
exec {diff_fd}<&-
wait "${diff_pid}"

if (( ${#MATCHED_PATHS[@]} == 0 )); then
    printf 'No allowlisted, eclass/, metadata/, or profiles/ changes '
    printf 'in %s; syncing.\n' "${OVERLAY}"
    TARGET_SHA="${UPSTREAM_SHA}"
    if (( SIGN_COMMITS == 1 )); then
        PARENT_ARGS=(-p "${FORK_SHA}")
        if [[ "${FORK_SHA}" != "${UPSTREAM_SHA}" ]] && \
           ! git merge-base --is-ancestor \
               "${UPSTREAM_SHA}" "${FORK_SHA}"; then
            PARENT_ARGS+=(-p "${UPSTREAM_SHA}")
        fi
        COMMIT_MSG="Sync ${UPSTREAM_REPO} (${BRANCH}) to ${UPSTREAM_SHA:0:12}"
        TARGET_SHA="$(
            GNUPGHOME="${SIGN_GNUPGHOME}" \
            GIT_AUTHOR_NAME="${SIGNING_NAME}" \
            GIT_AUTHOR_EMAIL="${SIGNING_EMAIL}" \
            GIT_COMMITTER_NAME="${SIGNING_NAME}" \
            GIT_COMMITTER_EMAIL="${SIGNING_EMAIL}" \
            git commit-tree \
                "${PARENT_ARGS[@]}" \
                -S"${SIGNING_FPR}" \
                -m "${COMMIT_MSG}" \
                "${UPSTREAM_SHA}^{tree}"
        )"
    fi
    git_network_retry -- push \
        --force-with-lease="refs/heads/${BRANCH}:${FORK_SHA}" \
        fork "${TARGET_SHA}:refs/heads/${BRANCH}"
    exit 0
fi

SYNC_BRANCH="sync/upstream-${BRANCH}"
printf 'Sensitive changes detected in %s (%d file(s)); pushing %s.\n' \
    "${OVERLAY}" "${#MATCHED_PATHS[@]}" "${SYNC_BRANCH}"

git_network_retry -- push --force fork \
    "${UPSTREAM_SHA}:refs/heads/${SYNC_BRANCH}"

MAX_LISTED=50
PR_TITLE="Sync ${UPSTREAM_REPO} (${BRANCH}) - review required"

build_pr_body() {
    local total="${#MATCHED_PATHS[@]}"
    local shown="${total}"
    if (( shown > MAX_LISTED )); then
        shown="${MAX_LISTED}"
    fi

    printf 'Upstream `%s` (`%s`) updated `%s..%s` and touched sensitive ' \
        "${UPSTREAM_REPO}" "${BRANCH}" \
        "${FORK_SHA:0:12}" "${UPSTREAM_SHA:0:12}"
    printf 'paths.\n\n'
    printf '### Touched Allowlisted / Eclass / Metadata / '
    printf 'Profile Paths (%d)\n\n' "${total}"

    local idx
    local safe_path
    for (( idx = 0; idx < shown; idx++ )); do
        safe_path="${MATCHED_PATHS[idx]}"
        safe_path="${safe_path//$'\n'/\\n}"
        safe_path="${safe_path//$'\r'/\\r}"
        safe_path="${safe_path//$'\t'/\\t}"
        safe_path="${safe_path//[[:cntrl:]]/?}"
        safe_path="${safe_path//\`/\\x60}"
        printf -- '- `%s`\n' "${safe_path}"
    done

    if (( total > MAX_LISTED )); then
        printf -- '- ... and %d more\n' "$(( total - MAX_LISTED ))"
    fi

    printf '\nReview the diff carefully before merging into `%s`.\n' \
        "${BRANCH}"
}

PR_BODY="$(build_pr_body)"

upsert_sync_pr() {
    local existing_pr
    existing_pr="$(gh pr list \
        --base "${BRANCH}" \
        --head "${SYNC_BRANCH}" \
        --jq '.[0].number // empty' \
        --json number \
        --repo "${FORK_REPO}" \
        --state open)" || return 1

    if [[ -n "${existing_pr}" ]]; then
        printf 'Updating existing PR #%s on %s.\n' \
            "${existing_pr}" "${FORK_REPO}"
        gh pr edit "${existing_pr}" \
            --body "${PR_BODY}" \
            --repo "${FORK_REPO}" \
            --title "${PR_TITLE}"
    else
        printf 'Opening new PR on %s (%s -> %s).\n' \
            "${FORK_REPO}" "${SYNC_BRANCH}" "${BRANCH}" || return 1
        gh pr create \
            --base "${BRANCH}" \
            --body "${PR_BODY}" \
            --head "${SYNC_BRANCH}" \
            --repo "${FORK_REPO}" \
            --title "${PR_TITLE}"
    fi
}

retry_command "${GH_RETRY_MAX_ATTEMPTS}" "${GH_RETRY_DELAY}" upsert_sync_pr
