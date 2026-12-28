# === Configuration Parsing ===

# Validates a single path segment (repository name, resume ID, architecture,
# seed name). Rejects empty values, "." or "..", and any character outside
# ASCII [A-Za-z0-9._-].
validate_path_segment() {
    local value="${1-}"
    local label="${2:-path segment}"
    local LC_ALL=C

    if [[ -z "${value}" || "${value}" == "." || "${value}" == ".." ]]; then
        log_error "Invalid ${label}: ${value}"
        return 1
    fi

    if [[ ! "${value}" =~ ^[A-Za-z0-9._-]+$ ]]; then
        log_error "Invalid ${label}: ${value}"
        return 1
    fi
}

# Validates a non-negative base-10 integer (e.g. swap size in GiB).
validate_non_negative_integer() {
    local value="${1-}"
    local label="${2:-integer}"
    local LC_ALL=C

    if [[ ! "${value}" =~ ^[0-9]+$ ]]; then
        log_error "Invalid ${label}: ${value}"
        return 1
    fi
}

# Validates a Linux standard username (POSIX lowercase, not root).
validate_username() {
    local username="${1-}"
    local LC_ALL=C

    if [[ ! "${username}" =~ ^[a-z_][a-z0-9_-]*$ ]] || \
        [[ "${username}" == "root" ]]; then
        return 1
    fi
}

# Validates a multi-segment relative path (such as a Portage profile path).
# Rejects empty values, leading/trailing slashes, empty segments ("//"),
# "." or ".." segments, and any character outside ASCII [A-Za-z0-9._/-].
validate_relative_path() {
    local value="${1-}"
    local label="${2:-relative path}"
    local LC_ALL=C

    if [[ -z "${value}" || "${value}" == /* || "${value}" == */ \
        || "${value}" == *//* ]]; then
        log_error "Invalid ${label}: ${value}"
        return 1
    fi

    if [[ ! "${value}" =~ ^[A-Za-z0-9._/-]+$ ]]; then
        log_error "Invalid ${label}: ${value}"
        return 1
    fi

    local -a segments=()
    IFS="/" read -r -a segments <<< "${value}"
    local segment
    for segment in "${segments[@]}"; do
        if [[ -z "${segment}" || "${segment}" == "." \
            || "${segment}" == ".." ]]; then
            log_error "Invalid ${label}: ${value}"
            return 1
        fi
    done
}

# Validates whitespace-separated Gentoo package atoms or sets (such as
# app-misc/hello, >=dev-libs/foo-1.2:0/1, cat/pkg::repo, or @world).
# Allows empty/whitespace-only inputs; rejects newlines, shell metacharacters,
# option flags, and malformed tokens.
validate_package_atoms() {
    local value="${1-}"
    local label="${2:-package atoms}"
    local LC_ALL=C

    if [[ "${value}" == *$'\n'* || "${value}" == *$'\r'* ]]; then
        log_error "Invalid ${label}: newlines are not permitted"
        return 1
    fi

    local -a tokens=()
    IFS=$' \t' read -r -a tokens <<< "${value}"
    if (( ${#tokens[@]} == 0 )); then
        return 0
    fi

    local set_re='^@[A-Za-z0-9][A-Za-z0-9._+-]*$'
    local atom_name='[A-Za-z0-9_][A-Za-z0-9+_.-]*'
    local atom_slot="(:${atom_name}(/${atom_name})?)?"
    local atom_repo='(::[A-Za-z0-9_][A-Za-z0-9_-]*)?'
    local atom_re="^(<=|>=|<|>|=|~)?${atom_name}/${atom_name}"
    atom_re+="${atom_slot}${atom_repo}$"
    local token
    for token in "${tokens[@]}"; do
        if [[ ! "${token}" =~ ${set_re} && ! "${token}" =~ ${atom_re} ]]; then
            log_error "Invalid ${label} token: ${token}"
            return 1
        fi
    done
}

# Splits "repo:profile/path" into "repo profile/path", defaulting to "gentoo"
# when no repository prefix is specified.
parse_profile() {
    local target_profile="${1-}"
    local repo repo_profile
    if [[ "${target_profile}" == *:* ]]; then
        repo="${target_profile%%:*}"
        repo_profile="${target_profile#*:}"
    else
        repo="gentoo"
        repo_profile="${target_profile}"
    fi

    validate_path_segment "${repo}" "repository name" || return 1
    validate_relative_path "${repo_profile}" "profile path" || return 1

    printf "%s %s\n" "${repo}" "${repo_profile}"
}

# Parses "repo:profile/path" into caller-provided repository and profile
# variables with consistent path validation.
parse_profile_vars() {
    local target_profile="${1-}"
    local -n out_repo="${2}"
    local -n out_repo_profile="${3}"

    local parsed_profile parsed_repo parsed_repo_profile
    parsed_profile="$(parse_profile "${target_profile}")" || return 1
    IFS=" " read -r parsed_repo parsed_repo_profile <<< "${parsed_profile}"
    validate_path_segment "${parsed_repo}" "repository name" || return 1
    validate_relative_path "${parsed_repo_profile}" "profile path" || return 1

    out_repo="${parsed_repo}"
    out_repo_profile="${parsed_repo_profile}"
}

# Extracts the architecture prefix from a "repo:arch/..." or "arch/..." profile.
get_profile_arch() {
    local profile="${1}"
    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1
    local arch="${repo_profile%%/*}"
    if [[ -z "${arch}" ]]; then
        log_error "Unable to determine architecture from profile: ${profile}"
        return 1
    fi
    printf "%s\n" "${arch}"
}

# Returns the systemd DPS root partition type name for the target architecture.
get_root_partition_type() {
    local arch="${1}"
    case "${arch}" in
        arm64|aarch64)
            printf "%s\n" "Linux root (ARM-64)"
            ;;
        amd64|x86_64)
            printf "%s\n" "Linux root (x86-64)"
            ;;
        *)
            log_error "Unsupported architecture for root" \
                "partition type: ${arch}"
            return 1
            ;;
    esac
}

# Returns the UEFI binary architecture suffix (aa64 or x64).
get_efi_arch() {
    local arch="${1}"
    case "${arch}" in
        arm64|aarch64)
            printf "%s\n" "aa64"
            ;;
        amd64|x86_64)
            printf "%s\n" "x64"
            ;;
        *)
            log_error "Unsupported architecture for EFI: ${arch}"
            return 1
            ;;
    esac
}

# Lists profiles from config/profiles (ignoring # comments and blank lines).
list_profiles() {
    awk '{sub(/\r$/, ""); sub(/#.*/, ""); if (NF) print $1}' \
        "${WORK_DIR}/config/profiles"
}

# Resolves a whitespace-separated list of requested profiles against
# config/profiles (preserving order and deduplicating). When empty or
# whitespace-only (spaces, tabs, CR, LF), prints all profiles from
# config/profiles.
resolve_profiles() {
    local requested="${1-}"
    local LC_ALL=C
    local known_output
    known_output="$(list_profiles)" || return 1

    local -a known_profiles=()
    local known
    while IFS= read -r known; do
        if [[ -n "${known}" ]]; then
            known_profiles+=("${known}")
        fi
    done <<< "${known_output}"

    requested="${requested//$'\r'/ }"
    requested="${requested//$'\n'/ }"
    local -a requested_profiles=()
    IFS=$' \t' read -r -a requested_profiles <<< "${requested}"
    if (( ${#requested_profiles[@]} == 0 )); then
        if (( ${#known_profiles[@]} > 0 )); then
            printf "%s\n" "${known_profiles[@]}"
        fi
        return 0
    fi

    local -a selected_profiles=()
    local req valid dup seen
    for req in "${requested_profiles[@]}"; do
        valid=0
        if (( ${#known_profiles[@]} > 0 )); then
            for known in "${known_profiles[@]}"; do
                if [[ "${req}" == "${known}" ]]; then
                    valid=1
                    break
                fi
            done
        fi
        if (( ! valid )); then
            log_error "Unknown profile: ${req}"
            return 1
        fi
        dup=0
        if (( ${#selected_profiles[@]} > 0 )); then
            for seen in "${selected_profiles[@]}"; do
                if [[ "${req}" == "${seen}" ]]; then
                    dup=1
                    break
                fi
            done
        fi
        if (( ! dup )); then
            selected_profiles+=("${req}")
        fi
    done

    printf "%s\n" "${selected_profiles[@]}"
}

# Reads space-separated package atoms from one or more plain-text list files.
read_package_list() {
    awk '
        {
            sub(/\r$/, "")
            sub(/#.*/, "")
            for (i = 1; i <= NF; i++) {
                atoms[++n] = $i
            }
        }
        END {
            for (i = 1; i <= n; i++) {
                printf "%s%s", (i > 1 ? " " : ""), atoms[i]
            }
            if (n > 0) {
                printf "\n"
            }
        }
    ' "${@}"
}

resolve_profile_packages() {
    local target_profile="${1}"
    local line
    line="$(awk -v p="${target_profile}" \
        '{sub(/\r$/, ""); sub(/#.*/, ""); if (NF && $1 == p) {print; exit}}' \
        "${WORK_DIR}/config/profiles")" || return 1
    if [[ -z "${line}" ]]; then
        log_error "Profile '${target_profile}' not found in config/profiles"
        return 1
    fi

    local -a fields=()
    IFS=$' \t' read -ra fields <<< "${line}"
    if (( ${#fields[@]} < 2 )); then
        log_error "No package sets configured for profile '${target_profile}'"
        return 1
    fi

    local -a files=()
    local group
    for group in "${fields[@]:1}"; do
        files+=("${WORK_DIR}/config/packages/${group}")
    done

    local packages
    packages="$(read_package_list "${files[@]}")" || return 1
    if [[ -z "${packages}" ]]; then
        log_error "No packages resolved for profile '${target_profile}'"
        return 1
    fi
    printf "%s\n" "${packages}"
}

resolve_pre_packages() {
    read_package_list "${WORK_DIR}/config/packages/pre"
}

# Normalizes "/" or empty root to "" so path concatenations like
# "${target_root}/etc/portage" do not produce leading "//".
normalize_target_root() {
    local raw_root="${1:-/}"
    local -n out_root="${2}"
    local -n out_display="${3}"

    if [[ "${raw_root}" == "/" || -z "${raw_root}" ]]; then
        out_root=""
        out_display="host system (/)"
    else
        out_root="${raw_root%/}"
        # shellcheck disable=SC2034
        out_display="${out_root}"
    fi
}

# Strips carriage return characters from comma-separated environment variables.
strip_env_carriage_returns() {
    local _cr_list="${1-}"
    local -a _cr_vars=()
    local _cr_var
    IFS="," read -r -a _cr_vars <<< "${_cr_list}"
    for _cr_var in "${_cr_vars[@]}"; do
        _cr_var="${_cr_var//[[:space:]]/}"
        if [[ -z "${_cr_var}" ]]; then
            continue
        fi
        if [[ -v "${_cr_var}" ]]; then
            # shellcheck disable=SC2178 # Nameref updates env var by name.
            local -n _cr_ref="${_cr_var}"
            _cr_ref="${_cr_ref//$'\r'/}"
            unset -n _cr_ref
        fi
    done
}
