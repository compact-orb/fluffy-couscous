#!/usr/bin/env bash
set -euo pipefail

# PR-gated upstream sync for community Gentoo overlays.
#
# Compares upstream/<branch> against <fork>/<branch>. If the diff touches any
# allowlisted package path for <overlay> (from package.unmask/overlays),
# eclass/, metadata/, or profiles/, pushes a sync branch and opens or updates
# a Pull Request on <fork> instead of updating <branch> directly.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

OVERLAY=""
FORK_REPO=""
UPSTREAM_REPO=""
BRANCH="master"
UNMASK_FILE="${REPO_ROOT}/portage/stage3/package.unmask/overlays"
FORK_URL=""
UPSTREAM_URL=""
SIGN_COMMITS=0
SIGN_GNUPGHOME=""
SIGNING_FPR=""
SIGNING_NAME="compact-orb"
SIGNING_EMAIL="compact-orb@compact-orb.ovh"

usage() {
    cat << 'EOF'
Usage: sync-overlay.sh --fork <owner/repo> --overlay <name> \
    --upstream <owner/repo> [options]

Options:
  --branch <branch>          Branch name to sync (default: master)
  --fork <owner/repo>        Target fork repository on GitHub
  --fork-url <url>           Optional Git URL override for fork
  -h, --help                 Show this help message
  --overlay <name>           Portage overlay name (e.g. guru)
  --sign                     Sign sync merge commits using SIGNING_KEY
  --unmask-file <path>       Path to package.unmask allowlist file
  --upstream <owner/repo>    Upstream repository on GitHub
  --upstream-url <url>       Optional Git URL override for upstream
EOF
}

missing_option_value() {
    printf 'Error: option %s requires a value.\n' "${1}" >&2
    usage >&2
    exit 1
}

while (( ${#} > 0 )); do
    case "${1}" in
        --branch)
            (( ${#} >= 2 )) && [[ -n "${2}" ]] || missing_option_value "${1}"
            BRANCH="${2}"
            shift 2
            ;;
        --fork)
            (( ${#} >= 2 )) && [[ -n "${2}" ]] || missing_option_value "${1}"
            FORK_REPO="${2}"
            shift 2
            ;;
        --fork-url)
            (( ${#} >= 2 )) && [[ -n "${2}" ]] || missing_option_value "${1}"
            FORK_URL="${2}"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --overlay)
            (( ${#} >= 2 )) && [[ -n "${2}" ]] || missing_option_value "${1}"
            OVERLAY="${2}"
            shift 2
            ;;
        --sign)
            SIGN_COMMITS=1
            shift
            ;;
        --unmask-file)
            (( ${#} >= 2 )) && [[ -n "${2}" ]] || missing_option_value "${1}"
            UNMASK_FILE="${2}"
            shift 2
            ;;
        --upstream)
            (( ${#} >= 2 )) && [[ -n "${2}" ]] || missing_option_value "${1}"
            UPSTREAM_REPO="${2}"
            shift 2
            ;;
        --upstream-url)
            (( ${#} >= 2 )) && [[ -n "${2}" ]] || missing_option_value "${1}"
            UPSTREAM_URL="${2}"
            shift 2
            ;;
        *)
            printf 'Unknown option: %s\n' "${1}" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ -z "${OVERLAY}" || -z "${FORK_REPO}" || -z "${UPSTREAM_REPO}" ]]; then
    printf 'Error: --fork, --overlay, and --upstream are required.\n' >&2
    usage >&2
    exit 1
fi

if [[ ! -f "${UNMASK_FILE}" ]]; then
    printf 'Error: unmask file not found: %s\n' "${UNMASK_FILE}" >&2
    exit 1
fi

if (( SIGN_COMMITS == 1 )) && [[ -z "${SIGNING_KEY:-}" ]]; then
    printf 'Error: --sign requires a non-empty SIGNING_KEY env var.\n' >&2
    exit 1
fi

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

retry_git() {
    local attempt=1
    local max_attempts="${SYNC_GIT_MAX_ATTEMPTS:-3}"
    local delay="${SYNC_RETRY_DELAY:-2}"
    local low_speed_limit="${GIT_HTTP_LOW_SPEED_LIMIT:-1000}"
    local low_speed_time="${GIT_HTTP_LOW_SPEED_TIME:-60}"
    local rc=0

    if [[ ! "${low_speed_limit}" =~ ^[0-9]+$ || \
          ! "${low_speed_time}" =~ ^[0-9]+$ ]]; then
        printf 'Error: invalid Git low-speed timeout setting.\n' >&2
        return 1
    fi

    while (( attempt <= max_attempts )); do
        rc=0
        git \
            -c "http.lowSpeedLimit=${low_speed_limit}" \
            -c "http.lowSpeedTime=${low_speed_time}" \
            "${@}" && return 0 || rc="${?}"
        if (( attempt < max_attempts )); then
            printf 'Warning: git %s failed (attempt %d/%d, exit %d); ' \
                "${1}" "${attempt}" "${max_attempts}" "${rc}" >&2
            printf 'retrying in %ds...\n' "${delay}" >&2
            if (( delay > 0 )); then
                sleep "${delay}"
            fi
            delay=$(( delay * 2 ))
        fi
        attempt=$(( attempt + 1 ))
    done

    return "${rc}"
}

resolve_remote_sha() {
    local remote_url="${1}"
    local line
    line="$(retry_git ls-remote --heads "${remote_url}" \
        "refs/heads/${BRANCH}")"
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
    if [[ -n "${SIGN_GNUPGHOME}" && -d "${SIGN_GNUPGHOME}" ]]; then
        gpgconf --homedir "${SIGN_GNUPGHOME}" --kill all 2> /dev/null || true
    fi
    rm --force --recursive "${TMP_DIR}"
}
trap cleanup EXIT

setup_signing_keyring() {
    SIGN_GNUPGHOME="${TMP_DIR}/gnupg"
    mkdir --mode=0700 "${SIGN_GNUPGHOME}"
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
        printf 'Error: failed to extract signing key fingerprint.\n' >&2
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
    awk -v expected="${SIGNING_FPR}" '
        $1 == "[GNUPG:]" && $2 == "VALIDSIG" && $12 == expected {
            found = 1
        }
        END { exit(found ? 0 : 1) }
    ' <<< "${raw_out}"
}

commit_tree_sha() {
    local raw_commit
    raw_commit="$(git cat-file -p "${1}")"
    awk '
        /^$/ { exit }
        $1 == "tree" { print $2; exit }
    ' <<< "${raw_commit}"
}

commit_has_parent() {
    local commit_sha="${1}"
    local expected_parent="${2}"
    local raw_commit
    raw_commit="$(git cat-file -p "${commit_sha}")"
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
    retry_git fetch "${fetch_args[@]}" "${remote}" "${BRANCH}"
}

cd "${TMP_DIR}"
git init --quiet
git config core.quotePath false
git remote add upstream "${UPSTREAM_URL}"
git remote add fork "${FORK_URL}"

printf 'Fetching %s (%s) and %s (%s)...\n' \
    "${FORK_REPO}" "${BRANCH}" "${UPSTREAM_REPO}" "${BRANCH}"

if (( SIGN_COMMITS == 1 )); then
    retry_git fetch --depth=1 --filter=tree:0 --no-tags --quiet \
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
            retry_git fetch --depth=1 --filter=tree:0 --no-tags --quiet \
                upstream "${BRANCH}"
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

CHANGED_PATHS_RAW="$(
    git diff --name-only --no-renames "${FORK_SHA}" "${UPSTREAM_SHA}"
)"
MATCHED_PATHS=()
while IFS= read -r changed_path; do
    if [[ -n "${changed_path}" ]] && is_sensitive_path "${changed_path}"; then
        MATCHED_PATHS+=("${changed_path}")
    fi
done <<< "${CHANGED_PATHS_RAW}"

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
    retry_git push \
        --force-with-lease="refs/heads/${BRANCH}:${FORK_SHA}" \
        fork "${TARGET_SHA}:refs/heads/${BRANCH}"
    exit 0
fi

SYNC_BRANCH="sync/upstream-${BRANCH}"
printf 'Sensitive changes detected in %s (%d file(s)); pushing %s.\n' \
    "${OVERLAY}" "${#MATCHED_PATHS[@]}" "${SYNC_BRANCH}"

retry_git push --force fork "${UPSTREAM_SHA}:refs/heads/${SYNC_BRANCH}"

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
    for (( idx = 0; idx < shown; idx++ )); do
        printf -- '- `%s`\n' "${MATCHED_PATHS[idx]}"
    done

    if (( total > MAX_LISTED )); then
        printf -- '- ... and %d more\n' "$(( total - MAX_LISTED ))"
    fi

    printf '\nReview the diff carefully before merging into `%s`.\n' \
        "${BRANCH}"
}

PR_BODY="$(build_pr_body)"

EXISTING_PR="$(gh pr list \
    --base "${BRANCH}" \
    --head "${SYNC_BRANCH}" \
    --jq '.[0].number // empty' \
    --json number \
    --repo "${FORK_REPO}" \
    --state open)"

if [[ -n "${EXISTING_PR}" ]]; then
    printf 'Updating existing PR #%s on %s.\n' "${EXISTING_PR}" "${FORK_REPO}"
    gh pr edit "${EXISTING_PR}" \
        --body "${PR_BODY}" \
        --repo "${FORK_REPO}" \
        --title "${PR_TITLE}"
else
    printf 'Opening new PR on %s (%s -> %s).\n' \
        "${FORK_REPO}" "${SYNC_BRANCH}" "${BRANCH}"
    gh pr create \
        --base "${BRANCH}" \
        --body "${PR_BODY}" \
        --head "${SYNC_BRANCH}" \
        --repo "${FORK_REPO}" \
        --title "${PR_TITLE}"
fi
