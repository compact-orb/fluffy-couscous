# Caller scripts declare a required_commands=() array first,
# and then source this file. This += appends these base requirements to the
# caller's array. The caller can then add its own specifics.
required_commands+=(
    "awk"
    "basename"
    "btrfs"
    "chattr"
    "chmod"
    "chown"
    "cp"
    "cryptsetup"
    "df"
    "dirname"
    "env"
    "find"
    "git"
    "gpg"
    "gpgconf"
    "ln"
    "losetup"
    "mkdir"
    "mknod"
    "mktemp"
    "mount"
    "mv"
    "openssl"
    "pivot_root"
    "python3"
    "rclone"
    "readlink"
    "realpath"
    "rm"
    "rmdir"
    "sleep"
    "stat"
    "tar"
    "udevadm"
    "umount"
    "unshare"
    "zstd"
)

readonly _COMMON_SH_INCLUDED=1
WORK_DIR="$(realpath "$(dirname "${BASH_SOURCE[0]}")/..")"
readonly WORK_DIR
env_file="${WORK_DIR}/.env"
if [[ -f "${env_file}" ]]; then
    # Preserve environment variables already set before sourcing .env so
    # caller/CI secrets take precedence over values in the .env file.
    declare -A _preserved_env=()
    while IFS= read -r _var_name; do
        if [[ -n "${_var_name}" && -n "${!_var_name}" ]]; then
            _preserved_env["${_var_name}"]="${!_var_name}"
        fi
    done < <(compgen -e)

    source "${env_file}"

    for _var_name in "${!_preserved_env[@]}"; do
        printf -v "${_var_name}" '%s' "${_preserved_env[${_var_name}]}"
        export "${_var_name?}"
    done
    unset _preserved_env _var_name
fi
unset env_file
source "${WORK_DIR}/config/env"
readonly GENTOO_MIRROR_URL REPOS BINPKG_REPOS ANSIBLE_PULL_URL \
    S3_ACCESS_KEY_ID S3_REGION S3_ENDPOINT S3_BUCKET_NAME IMAGE_USER
readonly BUILD_DIR="${WORK_DIR}/build"
readonly LOCAL_REPOS_DIR="${BUILD_DIR}/repos"
readonly PORTAGE_GPG_DIR="/var/lib/portage/gnupg-sign"
readonly PORTAGE_SECUREBOOT_DIR="/var/lib/portage/secureboot"
readonly GENTOO_RELEASE_KEY_FILE="${WORK_DIR}/keys/gentoo-release.asc"
readonly GITHUB_PUBLIC_KEY_FILE="${WORK_DIR}/keys/github.asc"
readonly REPO_PUBLIC_KEY_FILE="${WORK_DIR}/keys/repo.asc"
readonly SIGNING_PUBLIC_KEY_FILE="${WORK_DIR}/keys/signing.asc"
readonly SECUREBOOT_CERT_FILE="${WORK_DIR}/keys/secureboot.pem"

# === Logging Helpers ===

if [[ -t 1 ]]; then
    _C_RESET='\033[0m'
    _C_GREEN='\033[1;32m'
    _C_YELLOW='\033[1;33m'
    _C_RED='\033[1;31m'
    _C_GRAY='\033[1;30m'
else
    _C_RESET='' _C_GREEN='' _C_YELLOW='' _C_RED='' _C_GRAY=''
fi

log_info() {
    printf "${_C_GREEN}[%s]${_C_RESET} %s\n" "${0##*/}" "${*}"
}
log_warn() {
    printf "${_C_YELLOW}[%s] WARNING:${_C_RESET} %s\n" "${0##*/}" "${*}" >&2
}
log_error() {
    printf "${_C_RED}[%s] ERROR:${_C_RESET} %s\n" "${0##*/}" "${*}" >&2
}
log_debug() {
    if (( ${DEBUG:-${FLUFFY_DEBUG:-0}} )); then
        printf "${_C_GRAY}[%s] DEBUG:${_C_RESET} %s\n" "${0##*/}" "${*}"
    fi
}

# === Command Requirements ===

check_root() {
    if (( EUID != 0 )); then
        log_error "You must be root to run this script."
        exit 1
    fi
    if [[ "$(</proc/mounts)" == *" ${WORK_DIR} "* ]]; then
        mount --make-rprivate "${WORK_DIR}" 2> /dev/null || true
    fi
}

check_required_commands() {
    local missing_commands=()
    local -A seen=()
    for command in "${required_commands[@]}"; do
        if [[ -v seen["${command}"] ]]; then
            continue
        fi
        seen["${command}"]=1

        if ! command -v "${command}" > /dev/null 2>&1; then
            missing_commands+=("${command}")
        fi
    done

    if (( ${#missing_commands[@]} > 0 )); then
        local missing_str
        missing_str="$(printf " %s" "${missing_commands[@]}")"
        log_error "Missing required commands:${missing_str}"
        exit 1
    fi
}

# === CLI Argument Parsing ===

declare -a _cli_keys=()
declare -A _cli_opt_map=()
declare -A _cli_short_map=()
declare -A _cli_long_map=()
declare -A _cli_desc_map=()
declare -A _cli_req_map=()
declare -A _cli_def_map=()
declare -A _cli_flag_map=()

cli_define_option() {
    local var_name="${1}"
    local switches="${2}"
    local desc="${3}"
    local required="${4:-0}"
    local default="${5:-}"

    _cli_keys+=("${var_name}")
    _cli_desc_map["${var_name}"]="${desc}"
    _cli_req_map["${var_name}"]="${required}"
    _cli_def_map["${var_name}"]="${default}"
    _cli_flag_map["${var_name}"]=0

    local switch
    local -a parts=()
    IFS="|" read -ra parts <<< "${switches}"
    for switch in "${parts[@]}"; do
        _cli_opt_map["${switch}"]="${var_name}"
        if [[ "${switch}" =~ ^-- ]]; then
            _cli_long_map["${var_name}"]="${switch}"
        elif [[ "${switch}" =~ ^-[a-zA-Z0-9]$ ]]; then
            _cli_short_map["${var_name}"]="${switch}"
        fi
    done
}

cli_define_flag() {
    local var_name="${1}"
    local switches="${2}"
    local desc="${3}"
    local default="${4:-0}"

    cli_define_option "${var_name}" "${switches}" "${desc}" 0 "${default}"
    _cli_flag_map["${var_name}"]=1
}

cli_show_help() {
    local script_name
    script_name="$(basename "${0}")"
    printf "Usage: %s [options]\n\nOptions:\n" "${script_name}"
    local key
    for key in "${_cli_keys[@]}"; do
        local sw_short="${_cli_short_map[${key}]:-}"
        local sw_long="${_cli_long_map[${key}]:-}"
        local sw_comb="${sw_long:-${sw_short}}"
        if [[ -n "${sw_short}" && -n "${sw_long}" ]]; then
            sw_comb="${sw_short}, ${sw_long}"
        fi
        if (( _cli_flag_map[${key}] == 0 )); then
            sw_comb="${sw_comb} <val>"
        fi

        local suffix=""
        if (( _cli_flag_map[${key}] == 1 )); then
            if [[ -n "${_cli_def_map[${key}]}" && \
                  "${_cli_def_map[${key}]}" != "0" ]]; then
                suffix=" (default: ${_cli_def_map[${key}]})"
            fi
        elif (( _cli_req_map[${key}] == 1 )); then
            suffix=" (required)"
        elif [[ -n "${_cli_def_map[${key}]}" ]]; then
            suffix=" (default: ${_cli_def_map[${key}]})"
        fi

        printf "  %-24s %s%s\n" "${sw_comb}" \
            "${_cli_desc_map[${key}]}" "${suffix}"
    done
    printf "  %-24s %s\n" "-h, --help" "Show this help message and exit"
}

cli_parse() {
    local key
    for key in "${_cli_keys[@]}"; do
        printf -v "${key}" "%s" "${_cli_def_map[${key}]}"
    done

    local -A _cli_seen=()

    while (( $# > 0 )); do
        local opt="${1}"
        case "${opt}" in
            -h|--help)
                cli_show_help
                exit 0
                ;;
            --)
                shift
                break
                ;;
            --*=* | -[a-zA-Z0-9]=*)
                local opt_name="${opt%%=*}"
                local var_name="${_cli_opt_map[${opt_name}]:-}"
                if [[ -z "${var_name}" ]]; then
                    printf "Error: Unknown option '%s'\n" "${opt_name}" >&2
                    cli_show_help >&2
                    exit 1
                fi
                if (( _cli_flag_map[${var_name}] == 1 )); then
                    printf "Error: Option '%s' is a flag and takes no value\n" \
                        "${opt_name}" >&2
                    cli_show_help >&2
                    exit 1
                fi
                printf -v "${var_name}" "%s" "${opt#*=}"
                _cli_seen["${var_name}"]=1
                shift
                ;;
            --* | -[a-zA-Z0-9])
                local var_name="${_cli_opt_map[${opt}]:-}"
                if [[ -z "${var_name}" ]]; then
                    printf "Error: Unknown option '%s'\n" "${opt}" >&2
                    cli_show_help >&2
                    exit 1
                fi
                if (( _cli_flag_map[${var_name}] == 1 )); then
                    printf -v "${var_name}" "%s" 1
                    _cli_seen["${var_name}"]=1
                    shift
                else
                    if (( $# < 2 )); then
                        printf "Error: Option '%s' requires an argument\n" \
                            "${opt}" >&2
                        cli_show_help >&2
                        exit 1
                    fi
                    printf -v "${var_name}" "%s" "${2}"
                    _cli_seen["${var_name}"]=1
                    shift 2
                fi
                ;;
            *)
                printf "Error: Unexpected argument '%s'\n" "${opt}" >&2
                cli_show_help >&2
                exit 1
                ;;
        esac
    done

    for key in "${_cli_keys[@]}"; do
        if (( _cli_req_map[${key}] == 1 )) && \
           [[ -z "${_cli_seen[${key}]:-}" ]]; then
            local sw_display="${_cli_long_map[${key}]:-}"
            sw_display="${sw_display:-${_cli_short_map[${key}]:-${key}}}"
            printf "Error: Missing required option '%s'\n" \
                "${sw_display}" >&2
            cli_show_help >&2
            exit 1
        fi
    done
}

# === File and Directory Helpers ===

create_directory() {
    if [[ -d "${1}" ]]; then
        return
    fi
    log_debug "Creating ${1}"
    mkdir --parents "${1}"
}

create_nocow_directory() {
    create_directory "${1}"
    if [[ -z "$(find "${1}" -mindepth 1 -maxdepth 1 -print -quit \
        2> /dev/null)" ]]; then
        chattr +C "${1}" 2> /dev/null || true
    fi
}

remove_file() {
    log_debug "Removing ${1}"
    rm "${1}"
}

remove_directory() {
    log_debug "Removing directory ${1}"
    rmdir "${1}"
}

force_remove() {
    log_debug "Force removing ${1}"
    rm --force --recursive "${1}"
}

copy_file() {
    log_debug "Copying ${1} to ${2}"
    cp --dereference "${1}" "${2}"
}

recursive_copy() {
    log_debug "Recursively copying ${1} to ${2}"
    cp --no-dereference --recursive --remove-destination "${1}" "${2}"
}

create_empty_file() {
    log_debug "Creating empty file ${1}"
    : > "${1}"
}

create_file() {
    log_debug "Creating file ${1}"
    printf "%s\n" "${2}" > "${1}"
}

create_symbolic_link() {
    log_debug "Creating symbolic link from ${1} to ${2}"
    ln --force --no-dereference --symbolic "${1}" "${2}"
}

validate_chroot_path() {
    local target_root="${1:-}"
    local target_path="${2:-}"

    if [[ "${target_root}" == *[$'\n\r']* || \
        "${target_path}" == *[$'\n\r']* ]]; then
        log_error "Refusing chroot path with newline or carriage return"
        return 1
    fi

    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error "Invalid chroot target root: ${target_root:-<empty>}"
        return 1
    fi

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}" \
        2> /dev/null)" || {
        log_error "Failed to resolve chroot target root: ${target_root}"
        return 1
    }
    real_root="${real_root%/}"
    if [[ -z "${real_root}" ]]; then
        log_error "Refusing filesystem root '/' as chroot target root"
        return 1
    fi

    local root_clean="${target_root%/}"
    local path_clean="${target_path%/}"
    local rel_path=""
    if [[ "${path_clean}" == "${root_clean}/"* ]]; then
        rel_path="${path_clean#"${root_clean}/"}"
    elif [[ "${path_clean}" == "${real_root}/"* ]]; then
        rel_path="${path_clean#"${real_root}/"}"
    else
        log_error "Path '${target_path}' is outside '${target_root}'"
        return 1
    fi

    local -a parts=()
    IFS='/' read -r -d '' -a parts < <(printf '%s\0' "${rel_path}")
    local cur="${real_root}"
    local has_part=0
    local part
    for part in "${parts[@]}"; do
        if [[ -z "${part}" ]]; then
            continue
        fi
        if [[ "${part}" == "." || "${part}" == ".." ]]; then
            log_error "Unsafe path component '${part}' in '${target_path}'"
            return 1
        fi
        has_part=1
        cur="${cur}/${part}"
        if [[ -L "${cur}" ]]; then
            log_error "Refusing to follow symlink inside chroot: ${cur}"
            return 1
        fi
    done

    if (( has_part == 0 )); then
        log_error "Empty relative chroot path: ${target_path}"
        return 1
    fi

    local resolved resolved_target
    resolved="$(realpath --canonicalize-missing -- "${cur}" 2> /dev/null)" || {
        log_error "Failed to canonicalize chroot path: ${target_path}"
        return 1
    }
    if [[ "${resolved}" != "${real_root}/"* ]]; then
        log_error "Path '${target_path}' resolves outside '${real_root}'"
        return 1
    fi

    resolved_target="$(realpath --canonicalize-missing -- "${target_path}" \
        2> /dev/null)" || {
        log_error "Failed to canonicalize chroot path: ${target_path}"
        return 1
    }
    if [[ "${resolved_target}" != "${real_root}/"* ]]; then
        log_error "Path '${target_path}' resolves outside '${real_root}'"
        return 1
    fi
}

validate_chroot_read_path() {
    local target_root="${1:-}"
    local target_path="${2:-}"

    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error "Invalid chroot target root: ${target_root:-<empty>}"
        return 1
    fi

    local real_root real_path
    real_root="$(realpath --canonicalize-existing -- "${target_root}" \
        2> /dev/null)" || return 1
    real_root="${real_root%/}"
    if [[ -z "${real_root}" ]]; then
        log_error "Refusing filesystem root '/' as chroot target root"
        return 1
    fi

    real_path="$(realpath --canonicalize-existing -- "${target_path}" \
        2> /dev/null)" || {
        log_error "Chroot read path not found: ${target_path}"
        return 1
    }
    if [[ "${real_path}" != "${real_root}/"* ]]; then
        log_error "Chroot read path '${target_path}' escapes '${real_root}'"
        return 1
    fi
}

chroot_validate_tree() {
    local target_root="${1}"
    local tree_path="${2}"

    validate_chroot_path "${target_root}" "${tree_path}" || return 1
    if [[ ! -d "${tree_path}" ]]; then
        log_error "Chroot tree path is not a directory: ${tree_path}"
        return 1
    fi

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}")"
    real_root="${real_root%/}"

    local link resolved
    while IFS= read -r -d '' link; do
        resolved="$(realpath --canonicalize-missing -- "${link}" \
            2> /dev/null)" || {
            log_error "Failed to resolve symlink inside chroot: ${link}"
            return 1
        }
        if [[ "${resolved}" != "${real_root}" && \
            "${resolved}" != "${real_root}/"* ]]; then
            log_error "Refusing symlink escaping chroot: ${link}"
            return 1
        fi
    done < <(find "${tree_path}" -type l -print0)
}

chroot_create_directory() {
    local target_root="${1:-}"
    local dir_path="${2:-}"

    if [[ "${target_root}" == *[$'\n\r']* || \
        "${dir_path}" == *[$'\n\r']* ]]; then
        log_error "Refusing chroot path with newline or carriage return"
        return 1
    fi

    validate_chroot_path "${target_root}" "${dir_path}" || return 1

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}")"
    real_root="${real_root%/}"
    local root_clean="${target_root%/}"
    local path_clean="${dir_path%/}"
    local rel_path=""
    if [[ "${path_clean}" == "${root_clean}/"* ]]; then
        rel_path="${path_clean#"${root_clean}/"}"
    else
        rel_path="${path_clean#"${real_root}/"}"
    fi

    local -a parts=()
    IFS='/' read -r -d '' -a parts < <(printf '%s\0' "${rel_path}")
    local cur="${real_root}"
    local part
    for part in "${parts[@]}"; do
        if [[ -z "${part}" ]]; then
            continue
        fi
        cur="${cur}/${part}"
        if [[ -L "${cur}" ]]; then
            log_error "Refusing to follow symlink inside chroot: ${cur}"
            return 1
        fi
        if [[ -d "${cur}" ]]; then
            continue
        fi
        if [[ -e "${cur}" ]]; then
            log_error "Chroot path exists and is not a directory: ${cur}"
            return 1
        fi
        log_debug "Creating ${cur}"
        mkdir "${cur}"
    done
}

chroot_create_nocow_directory() {
    local target_root="${1}"
    local dir_path="${2}"

    chroot_create_directory "${target_root}" "${dir_path}" || return 1
    if [[ -z "$(find "${dir_path}" -mindepth 1 -maxdepth 1 -print -quit \
        2> /dev/null)" ]]; then
        chattr +C "${dir_path}" 2> /dev/null || true
    fi
}

chroot_chmod() {
    local target_root="${1}"
    local mode="${2}"
    local target_path="${3}"

    validate_chroot_path "${target_root}" "${target_path}" || return 1
    if [[ ! -e "${target_path}" || -L "${target_path}" ]]; then
        log_error "Refusing to chmod missing or symlink path: ${target_path}"
        return 1
    fi
    chmod "${mode}" "${target_path}"
}

chroot_create_empty_file() {
    local target_root="${1}"
    local file_path="${2}"
    local mode="${3:-0644}"

    validate_chroot_path "${target_root}" "${file_path}" || return 1
    local parent_dir
    parent_dir="$(dirname "${file_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -d "${file_path}" ]]; then
        log_error "Refusing to overwrite directory with file: ${file_path}"
        return 1
    fi

    log_debug "Creating empty file ${file_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${file_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

chroot_create_file() {
    local target_root="${1}"
    local file_path="${2}"
    local content="${3}"
    local mode="${4:-0644}"

    validate_chroot_path "${target_root}" "${file_path}" || return 1
    local parent_dir
    parent_dir="$(dirname "${file_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -d "${file_path}" ]]; then
        log_error "Refusing to overwrite directory with file: ${file_path}"
        return 1
    fi

    log_debug "Creating file ${file_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! printf "%s\n" "${content}" > "${tmp_file}" || \
        ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${file_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

chroot_install_file() {
    local target_root="${1}"
    local src_file="${2}"
    local dst_path="${3}"
    local mode="${4:-0644}"

    validate_chroot_path "${target_root}" "${dst_path}" || return 1
    local parent_dir
    parent_dir="$(dirname "${dst_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -d "${dst_path}" ]]; then
        log_error "Refusing to overwrite directory with file: ${dst_path}"
        return 1
    fi

    log_debug "Installing ${src_file} to ${dst_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! cp --dereference "${src_file}" "${tmp_file}" || \
        ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${dst_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

chroot_append_file() {
    local target_root="${1}"
    local file_path="${2}"
    local content="${3}"
    local mode="${4:-}"

    validate_chroot_path "${target_root}" "${file_path}" || return 1
    if [[ ! -f "${file_path}" || -L "${file_path}" ]]; then
        log_error "Refusing to append to non-regular chroot file: ${file_path}"
        return 1
    fi
    local parent_dir
    parent_dir="$(dirname "${file_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -z "${mode}" ]]; then
        mode="$(stat --format="%a" "${file_path}")" || return 1
    fi

    log_debug "Appending to file ${file_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! cat -- "${file_path}" > "${tmp_file}" || \
        ! printf "%s\n" "${content}" >> "${tmp_file}" || \
        ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${file_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

_resolve_chroot_parent_and_leaf() {
    local target_root="${1:-}"
    local target_path="${2:-}"
    local -n out_parent="${3}"
    local -n out_target="${4}"

    if [[ "${target_root}" == *[$'\n\r']* || \
        "${target_path}" == *[$'\n\r']* ]]; then
        log_error "Refusing chroot path with newline or carriage return"
        return 1
    fi

    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error "Invalid chroot target root: ${target_root:-<empty>}"
        return 1
    fi

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}" \
        2> /dev/null)" || {
        log_error "Failed to resolve chroot target root: ${target_root}"
        return 1
    }
    real_root="${real_root%/}"
    if [[ -z "${real_root}" ]]; then
        log_error "Refusing filesystem root '/' as chroot target root"
        return 1
    fi

    local root_clean="${target_root%/}"
    local path_clean="${target_path%/}"
    local rel_path=""
    if [[ "${path_clean}" == "${root_clean}/"* ]]; then
        rel_path="${path_clean#"${root_clean}/"}"
    elif [[ "${path_clean}" == "${real_root}/"* ]]; then
        rel_path="${path_clean#"${real_root}/"}"
    else
        log_error "Path '${target_path}' is outside '${target_root}'"
        return 1
    fi

    local -a raw_parts=()
    local -a parts=()
    IFS='/' read -r -d '' -a raw_parts < <(printf '%s\0' "${rel_path}")
    local part
    for part in "${raw_parts[@]}"; do
        if [[ -z "${part}" ]]; then
            continue
        fi
        if [[ "${part}" == "." || "${part}" == ".." ]]; then
            log_error "Unsafe path component '${part}' in '${target_path}'"
            return 1
        fi
        parts+=("${part}")
    done

    local count="${#parts[@]}"
    if (( count == 0 )); then
        log_error "Empty relative chroot path: ${target_path}"
        return 1
    fi

    local _resolved_parent="${real_root}"
    local idx
    for (( idx = 0; idx < count - 1; idx++ )); do
        _resolved_parent="${_resolved_parent}/${parts[idx]}"
    done

    if (( count > 1 )); then
        validate_chroot_path "${target_root}" "${_resolved_parent}" || return 1
    fi

    out_parent="${_resolved_parent}"
    out_target="${_resolved_parent}/${parts[count - 1]}"
}

chroot_remove() {
    local target_root="${1}"
    local target_path="${2}"

    local parent_path="" target_clean=""
    _resolve_chroot_parent_and_leaf "${target_root}" "${target_path}" \
        parent_path target_clean || return 1

    if [[ ! -e "${target_clean}" && ! -L "${target_clean}" ]]; then
        return 0
    fi

    log_debug "Removing chroot path ${target_clean}"
    if [[ -L "${target_clean}" ]]; then
        rm --force -- "${target_clean}"
        return "${?}"
    fi

    validate_chroot_path "${target_root}" "${target_clean}" || return 1
    rm --force --recursive -- "${target_clean}"
}

chroot_managed_mount() {
    local target_root="${1}"
    local array_name="${2}"
    shift 2

    if (( $# < 2 )); then
        log_error "chroot_managed_mount requires mount arguments"
        return 1
    fi

    local mount_target="${*: -1}"
    validate_chroot_path "${target_root}" "${mount_target}" || return 1
    if [[ ! -d "${mount_target}" || -L "${mount_target}" ]]; then
        log_error "Chroot mountpoint is not a directory: ${mount_target}"
        return 1
    fi

    managed_mount "${array_name}" "${@}"
}

chroot_create_symlink() {
    local target_root="${1}"
    local link_target="${2}"
    local link_path="${3}"

    local parent_path="" target_clean=""
    _resolve_chroot_parent_and_leaf "${target_root}" "${link_path}" \
        parent_path target_clean || return 1

    if [[ ! -d "${parent_path}" || -L "${parent_path}" ]]; then
        log_error "Invalid parent directory for chroot symlink: ${parent_path}"
        return 1
    fi
    if [[ -d "${target_clean}" && ! -L "${target_clean}" ]]; then
        log_error \
            "Refusing to overwrite directory with symlink: ${target_clean}"
        return 1
    fi

    create_symbolic_link "${link_target}" "${target_clean}"
}

verify_file() {
    local sig_file="${1:-}"
    local file="${2:-}"
    local key_file="${3:-}"

    if [[ -z "${sig_file}" || -z "${file}" || -z "${key_file}" ]]; then
        log_error "verify_file requires <sig_file> <file> <key_file>"
        return 1
    fi

    if [[ ! -f "${key_file}" ]]; then
        log_error "Verification key file not found: ${key_file}"
        return 1
    fi

    local target_label="${file}"
    if [[ "${file}" == "-" ]]; then
        target_label="stdin"
    fi
    local key_name
    key_name="$(basename "${key_file}")"
    log_info "Verifying signature for ${target_label} using ${key_name}"

    local tmp_gnupg=""
    create_isolated_gnupghome "${key_file}" tmp_gnupg || return 1

    local expected_fprs=""
    expected_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
        "${key_file}")" || true
    if [[ -z "${expected_fprs}" ]]; then
        cleanup_isolated_gnupghome "${tmp_gnupg}"
        log_error "No primary PGP fingerprints found in ${key_file}"
        return 1
    fi

    local status_output=""
    local gpg_rc=0
    status_output="$(gpg --batch --homedir "${tmp_gnupg}" --status-fd 1 \
        --verify -- "${sig_file}" "${file}")" || gpg_rc="${?}"

    cleanup_isolated_gnupghome "${tmp_gnupg}"

    if (( gpg_rc != 0 )); then
        log_error "GPG signature verification failed for ${target_label}"
        return 1
    fi

    if ! _check_validsig_fingerprint "${status_output}" "${expected_fprs}"; then
        log_error \
            "Signature for ${target_label} did not match any key in ${key_file}"
        return 1
    fi
}

verify_clearsigned_text() {
    local key_file="${1:-}"

    if [[ -z "${key_file}" || ! -f "${key_file}" ]]; then
        log_error "Verification key file not found: ${key_file:-<empty>}"
        return 1
    fi

    local tmp_gnupg=""
    create_isolated_gnupghome "${key_file}" tmp_gnupg || return 1

    local expected_fprs=""
    expected_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
        "${key_file}")" || true
    if [[ -z "${expected_fprs}" ]]; then
        cleanup_isolated_gnupghome "${tmp_gnupg}"
        log_error "No primary PGP fingerprints found in ${key_file}"
        return 1
    fi

    local status_file=""
    status_file="$(mktemp --tmpdir "fluffy-gpg-status.XXXXXX")"
    chmod 0600 "${status_file}"

    local decrypted=""
    local gpg_rc=0
    decrypted="$(gpg --batch --decrypt --homedir "${tmp_gnupg}" --quiet \
        --status-fd 3 3>"${status_file}")" || gpg_rc="${?}"

    local status_output=""
    if [[ -f "${status_file}" ]]; then
        status_output="$(<"${status_file}")"
    fi
    force_remove "${status_file}"
    cleanup_isolated_gnupghome "${tmp_gnupg}"

    if (( gpg_rc != 0 )); then
        log_error "GPG clearsigned verification failed using ${key_file}"
        return 1
    fi

    if ! _check_validsig_fingerprint "${status_output}" "${expected_fprs}"; then
        log_error \
            "Clearsigned payload did not match any key in ${key_file}"
        return 1
    fi

    printf '%s\n' "${decrypted}"
}

_is_github_https_url() {
    local url="${1:-}"
    local LC_ALL=C
    local re='^https://github\.com/[^[:space:]/?#@]+/[^[:space:]/?#@]+/?$'

    [[ "${url}" =~ ${re} ]]
}

_log_git_verify_failure_details() {
    local raw_status="${1:-}"

    if [[ -z "${raw_status}" ]]; then
        log_error "No GPG signature status output (commit may be unsigned)"
        return 0
    fi

    local line
    while IFS= read -r line; do
        if [[ -n "${line}" ]]; then
            log_error "GPG status: ${line}"
        fi
    done <<< "${raw_status}"
}

verify_git_commit() {
    local repo_dir="${1:-}"
    local commit="${2:-HEAD}"
    local key_file="${3:-}"
    local repo_url="${4:-}"

    if [[ -z "${repo_dir}" || -z "${key_file}" || ! -f "${key_file}" ]]; then
        log_error \
            "verify_git_commit requires <repo_dir> <commit> <existing_key_file>"
        return 1
    fi

    if [[ -z "${repo_url}" ]]; then
        repo_url="$(git -C "${repo_dir}" -c safe.directory="${repo_dir}" \
            remote get-url origin 2> /dev/null)" || true
    fi

    local tmp_gnupg=""
    create_isolated_gnupghome "${key_file}" tmp_gnupg || return 1

    local expected_fprs=""
    expected_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
        "${key_file}")" || true
    if [[ -z "${expected_fprs}" ]]; then
        cleanup_isolated_gnupghome "${tmp_gnupg}"
        log_error "No primary PGP fingerprints found in ${key_file}"
        return 1
    fi

    if _is_github_https_url "${repo_url}"; then
        if [[ ! -f "${GITHUB_PUBLIC_KEY_FILE}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            log_error \
                "GitHub key file not found: ${GITHUB_PUBLIC_KEY_FILE}"
            return 1
        fi
        if ! gpg --batch --homedir "${tmp_gnupg}" --import --quiet \
            -- "${GITHUB_PUBLIC_KEY_FILE}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            log_error \
                "Failed to import PGP key file ${GITHUB_PUBLIC_KEY_FILE}"
            return 1
        fi
        local github_fprs=""
        github_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
            "${GITHUB_PUBLIC_KEY_FILE}")" || true
        if [[ -z "${github_fprs}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            log_error \
                "No primary PGP fingerprints in ${GITHUB_PUBLIC_KEY_FILE}"
            return 1
        fi
        expected_fprs="${expected_fprs}"$'\n'"${github_fprs}"
    fi

    local raw_status=""
    local git_rc=0
    raw_status="$(GNUPGHOME="${tmp_gnupg}" git -C "${repo_dir}" \
        -c safe.directory="${repo_dir}" \
        verify-commit --raw "${commit}" 2>&1)" || git_rc="${?}"

    cleanup_isolated_gnupghome "${tmp_gnupg}"

    if (( git_rc != 0 )); then
        log_error "Git commit verification failed for ${repo_dir} (${commit})"
        _log_git_verify_failure_details "${raw_status}"
        return 1
    fi

    if ! _check_validsig_fingerprint "${raw_status}" "${expected_fprs}"; then
        log_error \
            "Git commit ${commit} in ${repo_dir} did not match ${key_file}"
        _log_git_verify_failure_details "${raw_status}"
        return 1
    fi
}

_create_resume_gnupghome() {
    local -n _res_out_var="${1}"
    local _res_dir=""
    if [[ -d "/run" && -w "/run" ]]; then
        _res_dir="$(mktemp --directory --tmpdir="/run" \
            "fluffy-gpg-resume.XXXXXX")"
    else
        _res_dir="$(mktemp --directory --tmpdir \
            "fluffy-gpg-resume.XXXXXX")"
    fi
    chmod 0700 "${_res_dir}"
    _active_isolated_gnupghomes+=("${_res_dir}")
    _res_out_var="${_res_dir}"
}

encrypt_resume_file() {
    local input_file="${1:-}"
    local output_file="${2:-}"

    if [[ -z "${input_file}" || -z "${output_file}" ]]; then
        log_error "encrypt_resume_file requires <input_file> <output_file>"
        return 1
    fi
    if [[ -z "${RESUME_ENCRYPTION_KEY:-}" ]]; then
        log_error "RESUME_ENCRYPTION_KEY is not set or empty"
        return 1
    fi

    local tmp_gnupg=""
    _create_resume_gnupghome tmp_gnupg || return 1

    local -a out_args=()
    if [[ "${output_file}" != "-" ]]; then
        out_args=(--output "${output_file}")
    fi
    local -a in_args=()
    if [[ "${input_file}" != "-" ]]; then
        in_args=(-- "${input_file}")
    fi

    local gpg_rc=0
    gpg --batch --cipher-algo AES256 --compress-algo none --force-ocb \
        --homedir "${tmp_gnupg}" --no-symkey-cache "${out_args[@]}" \
        --passphrase-fd 3 --pinentry-mode loopback --symmetric --yes \
        "${in_args[@]}" 3<<< "${RESUME_ENCRYPTION_KEY}" || gpg_rc="${?}"

    cleanup_isolated_gnupghome "${tmp_gnupg}"

    if (( gpg_rc != 0 )); then
        if [[ "${output_file}" != "-" ]]; then
            force_remove "${output_file}"
        fi
        log_error "Failed to encrypt resume archive ${input_file}"
        return 1
    fi
}

decrypt_resume_file() {
    local input_file="${1:-}"
    local output_file="${2:-}"

    if [[ -z "${input_file}" ]]; then
        log_error "decrypt_resume_file requires <input_file> [output_file]"
        return 1
    fi
    if [[ -z "${RESUME_ENCRYPTION_KEY:-}" ]]; then
        log_error "RESUME_ENCRYPTION_KEY is not set or empty"
        return 1
    fi

    local tmp_gnupg=""
    _create_resume_gnupghome tmp_gnupg || return 1

    local -a out_args=()
    if [[ -n "${output_file}" && "${output_file}" != "-" ]]; then
        out_args=(--output "${output_file}" --yes)
    fi
    local -a in_args=()
    if [[ "${input_file}" != "-" ]]; then
        in_args=(-- "${input_file}")
    fi

    local gpg_rc=0
    gpg --batch --decrypt --homedir "${tmp_gnupg}" --no-symkey-cache \
        "${out_args[@]}" --passphrase-fd 3 --pinentry-mode loopback \
        --quiet "${in_args[@]}" 3<<< "${RESUME_ENCRYPTION_KEY}" \
        || gpg_rc="${?}"

    cleanup_isolated_gnupghome "${tmp_gnupg}"

    if (( gpg_rc != 0 )); then
        if [[ -n "${output_file}" && "${output_file}" != "-" ]]; then
            force_remove "${output_file}"
        fi
        log_error "Failed to decrypt resume archive ${input_file}"
        return 1
    fi
}

# === Archive Helpers ===

tar_extract() {
    local archive="${1}"
    local target_dir="${2}"
    shift 2

    local -a compress_opts=()
    if [[ "${archive}" == *.tar.zst || "${archive}" == *.zst ]]; then
        compress_opts=(--use-compress-program="zstd --long=31")
    fi

    tar --directory="${target_dir}" \
        --extract \
        --file="${archive}" \
        --no-overwrite-dir \
        --numeric-owner \
        --preserve-permissions \
        "${compress_opts[@]}" \
        --xattrs-include="*.*" \
        "${@}"
}

tar_create() {
    local archive="${1}"
    local source_dir="${2}"
    shift 2

    local compress_program
    compress_program="${TAR_COMPRESS_PROGRAM:-zstd --threads=0 -3}"

    tar --create \
        --directory="${source_dir}" \
        --file="${archive}" \
        --numeric-owner \
        --preserve-permissions \
        --use-compress-program="${compress_program}" \
        --xattrs-include="*.*" \
        "${@}"
}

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

# Extracts the architecture prefix from a "repo:arch/..." or "arch/..." profile.
get_profile_arch() {
    local profile="${1}"
    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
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
        "${WORK_DIR}/config/profiles")"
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
    packages="$(read_package_list "${files[@]}")"
    if [[ -z "${packages}" ]]; then
        log_error "No packages resolved for profile '${target_profile}'"
        return 1
    fi
    printf "%s\n" "${packages}"
}

resolve_pre_packages() {
    read_package_list "${WORK_DIR}/config/packages/pre"
}

# === Mount Management ===

_registered_mount_arrays=()
declare -A _registered_mount_arrays_seen=()

register_mount_array() {
    local array_name="${1}"
    if [[ ! -v _registered_mount_arrays_seen["${array_name}"] ]]; then
        _registered_mount_arrays_seen["${array_name}"]=1
        _registered_mount_arrays+=("${array_name}")
    fi
}

managed_mount() {
    local array_name="${1}"
    declare -n mounts_array_name="${array_name}"
    shift

    # The mount target is always the last argument in standard mount syntax
    local target="${*: -1}"

    log_debug "Mounting ${target}"
    mount "${@}"

    mounts_array_name+=("${target}")
    register_mount_array "${array_name}"
}

managed_unmount_all() {
    # shellcheck disable=SC2178
    declare -n mounts_array_name="${1}"

    local proc_mounts="${_PROC_MOUNTS_FILE:-/proc/mounts}"
    local exit_code="0"
    local remaining_mounts=()
    local i
    # Unmount in reverse order so nested child mounts detach before parents.
    for (( i=${#mounts_array_name[@]}-1; i>=0; i-- )); do
        local m="${mounts_array_name[$i]}"
        # Check space-delimited target in /proc/mounts directly to avoid
        # requiring util-linux mountpoint(1).
        if [[ "$(<"${proc_mounts}")" == *" ${m} "* ]]; then
            log_debug "Unmounting ${m}"
            local umount_rc=0
            umount --recursive "${m}" || umount_rc="${?}"
            if (( umount_rc != 0 )); then
                exit_code="${umount_rc}"
                remaining_mounts+=("${m}")
            fi
        fi
    done

    mounts_array_name=("${remaining_mounts[@]}")
    if (( exit_code != 0 )); then
        log_error "Failed to unmount one or more filesystems"
        return "${exit_code}"
    fi
}

# === Cryptsetup Management ===

_active_crypt_devices=()

managed_cryptsetup() {
    local action="${1}"
    shift

    case "${action}" in
        open)
            local mapper_name="${*: -1}"
            log_debug "Opening encrypted device ${mapper_name}"
            cryptsetup open "${@}"
            _active_crypt_devices+=("${mapper_name}")
            ;;
        close)
            local mapper_name="${1}"
            if [[ -b "/dev/mapper/${mapper_name}" ]]; then
                log_debug "Closing encrypted device ${mapper_name}"
                udevadm settle
                cryptsetup close "${mapper_name}"
            fi
            local remaining_devices=()
            local dev
            for dev in "${_active_crypt_devices[@]}"; do
                if [[ "${dev}" != "${mapper_name}" ]]; then
                    remaining_devices+=("${dev}")
                fi
            done
            _active_crypt_devices=("${remaining_devices[@]}")
            ;;
        *)
            cryptsetup "${action}" "${@}"
            ;;
    esac
}

managed_cryptsetup_close_all() {
    local rc=0
    local i
    for (( i=${#_active_crypt_devices[@]}-1; i>=0; i-- )); do
        local dev="${_active_crypt_devices[$i]}"
        if [[ -b "/dev/mapper/${dev}" ]]; then
            log_debug "Closing encrypted device ${dev}"
            udevadm settle || log_warn \
                "udevadm settle failed before closing ${dev}"
            if ! cryptsetup close "${dev}"; then
                log_warn "Failed to close encrypted device ${dev}"
                rc=1
            fi
        fi
    done
    _active_crypt_devices=()
    return "${rc}"
}

# === Loop Device Management ===

_active_loop_devices=()

managed_losetup() {
    local action="${1}"
    case "${action}" in
        attach)
            local file="${2}"
            local -n out_loop_dev="${3}"
            out_loop_dev="$(losetup --find --partscan --show "${file}")"
            _active_loop_devices+=("${out_loop_dev}")
            ;;
        detach)
            local loop_dev="${2}"
            local max_attempts="${_LOSETUP_DETACH_RETRIES:-5}"
            local retry_delay="${_LOSETUP_DETACH_RETRY_DELAY:-0.5}"
            validate_non_negative_integer "${max_attempts}" \
                "losetup detach retries" || return 1
            if (( max_attempts < 1 )); then
                max_attempts=1
            fi
            if [[ -b "${loop_dev}" ]]; then
                log_debug "Detaching loop device ${loop_dev}"
                local attempt=1
                local detached=0
                while (( attempt <= max_attempts )); do
                    udevadm settle || log_warn \
                        "udevadm settle failed before detaching ${loop_dev}"
                    if losetup --detach "${loop_dev}"; then
                        detached=1
                        break
                    fi
                    if (( attempt < max_attempts )); then
                        log_warn "Retrying losetup --detach ${loop_dev}" \
                            "(attempt ${attempt}/${max_attempts})"
                        sleep "${retry_delay}"
                    fi
                    ((attempt++))
                done
                if (( detached == 0 )); then
                    log_error "Failed to detach loop device ${loop_dev}"
                    return 1
                fi
            fi
            local -a remaining_devices=()
            local dev
            for dev in "${_active_loop_devices[@]}"; do
                if [[ "${dev}" != "${loop_dev}" ]]; then
                    remaining_devices+=("${dev}")
                fi
            done
            _active_loop_devices=("${remaining_devices[@]}")
            ;;
        *)
            losetup "${action}" "${@:2}"
            ;;
    esac
}

managed_losetup_detach_all() {
    local rc=0
    local i
    for (( i=${#_active_loop_devices[@]}-1; i>=0; i-- )); do
        local dev="${_active_loop_devices[$i]}"
        if [[ -b "${dev}" ]]; then
            log_debug "Detaching loop device ${dev}"
            udevadm settle || log_warn \
                "udevadm settle failed before detaching ${dev}"
            if ! losetup --detach "${dev}"; then
                log_warn "Failed to detach loop device ${dev}"
                rc=1
            fi
        fi
    done
    _active_loop_devices=()
    return "${rc}"
}


_failure_hooks=()
register_failure_hook() {
    _failure_hooks+=("${1}")
}

_active_secret_temp_files=()
_active_secret_temp_dirs=()

register_secret_temp_file() {
    local path="${1:-}"
    if [[ -n "${path}" ]]; then
        _active_secret_temp_files+=("${path}")
    fi
}

register_secret_temp_dir() {
    local path="${1:-}"
    if [[ -n "${path}" ]]; then
        _active_secret_temp_dirs+=("${path}")
    fi
}

cleanup_secret_temp_paths() {
    local i path
    for (( i=${#_active_secret_temp_files[@]}-1; i>=0; i-- )); do
        path="${_active_secret_temp_files[$i]}"
        if [[ -n "${path}" && -f "${path}" ]]; then
            shred --remove "${path}" 2> /dev/null || \
                rm --force "${path}" 2> /dev/null || true
        fi
    done
    _active_secret_temp_files=()

    for (( i=${#_active_secret_temp_dirs[@]}-1; i>=0; i-- )); do
        path="${_active_secret_temp_dirs[$i]}"
        if [[ -n "${path}" && -d "${path}" ]]; then
            find "${path}" -type f -exec shred --remove {} + \
                2> /dev/null || true
            force_remove "${path}" 2> /dev/null || true
        fi
    done
    _active_secret_temp_dirs=()
}

managed_cleanup_all() {
    local exit_code="${?}"
    set +e
    # Run failure hooks before unmounting so chroot build logs are still
    # accessible on disk when a build fails.
    if (( exit_code != 0 )); then
        local hook
        for hook in "${_failure_hooks[@]}"; do
            if ! "${hook}" "${exit_code}"; then
                log_warn "Cleanup failure hook ${hook} failed"
            fi
        done
    fi
    if ! cancel_ebuild_repositories_download; then
        log_warn "Failed to cancel ebuild repositories download"
    fi
    if declare -F cancel_binary_packages_mount > /dev/null 2>&1; then
        if ! cancel_binary_packages_mount; then
            log_warn "Failed to cancel binary packages mount"
        fi
    fi
    if declare -F cancel_binary_packages_upload > /dev/null 2>&1; then
        if ! cancel_binary_packages_upload; then
            log_warn "Failed to cancel binary packages upload"
        fi
    fi
    local i
    for (( i=${#_registered_mount_arrays[@]}-1; i>=0; i-- )); do
        if ! managed_unmount_all "${_registered_mount_arrays[$i]}"; then
            log_warn "Failed to unmount ${_registered_mount_arrays[$i]}"
        fi
    done
    if ! managed_cryptsetup_close_all; then
        log_warn "Failed to close encrypted devices"
    fi
    if ! managed_losetup_detach_all; then
        log_warn "Failed to detach loop devices"
    fi
    if ! cleanup_ephemeral_gnupghome; then
        log_warn "Failed to clean up ephemeral GnuPG directories"
    fi
    if ! cleanup_ansible_temp_dirs; then
        log_warn "Failed to clean up Ansible temp directories"
    fi
    if declare -F cleanup_binary_packages_dir > /dev/null 2>&1; then
        if ! cleanup_binary_packages_dir; then
            log_warn "Failed to clean up binary packages directory"
        fi
    fi
    if ! cleanup_secret_temp_paths; then
        log_warn "Failed to clean up secret temp paths"
    fi
    exit "${exit_code}"
}
trap managed_cleanup_all "EXIT"

# === Ebuild Repositories ===

_repo_entries=()
load_ebuild_repositories() {
    if [[ -v _ebuild_repositories_loaded ]]; then
        return
    fi

    local repo_entry
    while IFS= read -r repo_entry; do
        if [[ -z "${repo_entry}" ]]; then continue; fi

        _repo_entries+=("${repo_entry}")
    done <<< "${REPOS}"

    readonly _ebuild_repositories_loaded=1
}

_is_portage_owned_repo() {
    local repo_dir="${1}"
    local head_file="${repo_dir}/.git/HEAD"
    if [[ ! -d "${repo_dir}" || ! -f "${head_file}" ]]; then
        return 1
    fi

    local dir_owner head_owner
    dir_owner="$(stat --format="%u:%g" "${repo_dir}" 2> /dev/null)" \
        || return 1
    head_owner="$(stat --format="%u:%g" "${head_file}" 2> /dev/null)" \
        || return 1
    [[ "${dir_owner}" == "250:250" && "${head_owner}" == "250:250" ]]
}

_can_sync_repo_as_portage() {
    local parent_dir="${1}"
    if (( EUID != 0 )); then
        return 1
    fi
    if ! command -v setpriv > /dev/null 2>&1; then
        return 1
    fi
    setpriv --clear-groups --regid=250 --reuid=250 \
        test -w "${parent_dir}" 2> /dev/null \
        && setpriv --clear-groups --regid=250 --reuid=250 \
            test -x "${parent_dir}" 2> /dev/null
}

_sync_ebuild_repository() {
    local repo_name="${1}"
    local repo_url="${2}"
    local repo_dir="${3}"
    local parent_dir
    parent_dir="$(dirname "${repo_dir}")"

    if [[ -d "${repo_dir}" ]]; then
        log_info "Updating ${repo_name} in ${repo_dir}"
        if _can_sync_repo_as_portage "${parent_dir}" \
            && _is_portage_owned_repo "${repo_dir}"; then
            (
                cd "${parent_dir}" \
                    && GIT_CONFIG_GLOBAL=/dev/null \
                        HOME=/nonexistent \
                        XDG_CONFIG_HOME=/nonexistent \
                        setpriv --clear-groups --regid=250 --reuid=250 \
                        git -C "${repo_dir}" fetch --depth 1 --no-tags origin \
                    && GIT_CONFIG_GLOBAL=/dev/null \
                        HOME=/nonexistent \
                        XDG_CONFIG_HOME=/nonexistent \
                        setpriv --clear-groups --regid=250 --reuid=250 \
                        git -C "${repo_dir}" -c checkout.workers=0 \
                            reset --hard FETCH_HEAD
            )
        else
            git -C "${repo_dir}" -c safe.directory="${repo_dir}" \
                fetch --depth 1 --no-tags origin \
                && git -C "${repo_dir}" -c safe.directory="${repo_dir}" \
                    -c checkout.workers=0 reset --hard FETCH_HEAD || return 1
            if (( EUID == 0 )); then
                chown --recursive 250:250 "${repo_dir}"
            fi
        fi
    else
        log_info "Cloning ${repo_url} into ${repo_dir}"
        if _can_sync_repo_as_portage "${parent_dir}"; then
            (
                cd "${parent_dir}" \
                    && GIT_CONFIG_GLOBAL=/dev/null \
                        HOME=/nonexistent \
                        XDG_CONFIG_HOME=/nonexistent \
                        setpriv --clear-groups --regid=250 --reuid=250 \
                        git -c checkout.workers=0 clone \
                            --depth 1 --no-tags --quiet \
                            "${repo_url}" "${repo_dir}"
            )
        else
            git -c checkout.workers=0 clone --depth 1 --no-tags --quiet \
                "${repo_url}" "${repo_dir}" || return 1
            if (( EUID == 0 )); then
                chown --recursive 250:250 "${repo_dir}"
            fi
        fi
    fi
}

download_ebuild_repositories() {
    if [[ -v _ebuild_repositories_downloaded ]]; then
        return
    fi

    local max_jobs="${REPO_SYNC_JOBS:-5}"
    if ! [[ "${max_jobs}" =~ ^[1-9][0-9]*$ ]]; then
        log_error "Invalid REPO_SYNC_JOBS value '${max_jobs}';" \
            "must be a positive integer"
        return 1
    fi

    log_info "Downloading ebuild repositories"

    load_ebuild_repositories

    create_directory "${LOCAL_REPOS_DIR}"
    if (( EUID == 0 )); then
        chown 250:250 "${LOCAL_REPOS_DIR}"
    fi

    local -a worker_pids=()
    local -a worker_repos=()
    local next_wait_idx=0
    local sync_failed=0

    local repo_entry
    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name repo_url verify_mode
        IFS=" " read -r repo_name repo_url verify_mode _ <<< "${repo_entry}"

        local repo_dir="${LOCAL_REPOS_DIR}/${repo_name}"

        while (( ${#worker_pids[@]} - next_wait_idx >= max_jobs )); do
            if ! wait "${worker_pids[next_wait_idx]}"; then
                log_error "Failed to sync repository" \
                    "${worker_repos[next_wait_idx]}"
                sync_failed=1
            fi
            (( ++next_wait_idx ))
        done

        (
            _sync_ebuild_repository "${repo_name}" "${repo_url}" "${repo_dir}"
        ) &
        worker_pids+=("${!}")
        worker_repos+=("${repo_name}")
    done

    while (( next_wait_idx < ${#worker_pids[@]} )); do
        if ! wait "${worker_pids[next_wait_idx]}"; then
            log_error "Failed to sync repository" \
                "${worker_repos[next_wait_idx]}"
            sync_failed=1
        fi
        (( ++next_wait_idx ))
    done

    if (( sync_failed != 0 )); then
        return 1
    fi

    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name repo_url verify_spec
        IFS=" " read -r repo_name repo_url verify_spec _ <<< "${repo_entry}"

        local repo_dir="${LOCAL_REPOS_DIR}/${repo_name}"

        # Enforce GPG commit signature verification on ebuild repositories
        # using a per-repository isolated keyring unless explicitly exempted
        # (e.g. for contributor overlays like guru).
        if [[ "${verify_spec:-}" == "no-verify" ]]; then
            log_warn "Commit signature verification skipped for ${repo_name}"
        elif [[ -z "${verify_spec:-}" ]]; then
            log_error \
                "Repository ${repo_name} must specify a key file or 'no-verify'"
            return 1
        else
            validate_path_segment "${verify_spec}" \
                "repository key file" || return 1
            local repo_key_file="${WORK_DIR}/keys/${verify_spec}"
            log_info \
                "Verifying commit signature for ${repo_name} (${verify_spec})"
            verify_git_commit "${repo_dir}" "HEAD" "${repo_key_file}" \
                "${repo_url}" || return 1
        fi
    done

    readonly _ebuild_repositories_downloaded=1
}

_terminate_background_worker() {
    local pid="${1:-}"
    if [[ -z "${pid}" ]]; then
        return 0
    fi
    if kill -0 "${pid}" 2> /dev/null; then
        local -a child_pids=()
        if [[ -r "/proc/${pid}/task/${pid}/children" ]]; then
            local children=""
            children="$(<"/proc/${pid}/task/${pid}/children")" || true
            if [[ -n "${children}" ]]; then
                IFS=" " read -r -a child_pids <<< "${children}"
            fi
        fi
        kill "${pid}" 2> /dev/null || true
        local child_pid
        for child_pid in "${child_pids[@]}"; do
            if [[ -n "${child_pid}" ]]; then
                kill "${child_pid}" 2> /dev/null || true
            fi
        done
    fi
    wait "${pid}" 2> /dev/null || true
}

_cleanup_background_worker() {
    local child_pid
    while IFS= read -r child_pid; do
        if [[ -n "${child_pid}" ]]; then
            kill "${child_pid}" 2> /dev/null || true
        fi
    done < <(jobs -p 2> /dev/null || true)
}

_cleanup_repo_worker() {
    _cleanup_background_worker
    cleanup_ephemeral_gnupghome
}

_ebuild_repositories_download_pid=""

start_ebuild_repositories_download() {
    load_ebuild_repositories
    _ebuild_repositories_download_pid=""
    if [[ -v _ebuild_repositories_downloaded ]]; then
        return 0
    fi

    (
        _ephemeral_gnupghome=""
        _active_isolated_gnupghomes=()
        trap '_cleanup_repo_worker' EXIT
        trap 'exit 143' INT TERM
        download_ebuild_repositories
    ) &
    _ebuild_repositories_download_pid="${!}"
}

finish_ebuild_repositories_download() {
    if [[ -z "${_ebuild_repositories_download_pid}" ]]; then
        return 0
    fi

    local pid="${_ebuild_repositories_download_pid}"
    _ebuild_repositories_download_pid=""

    if ! wait "${pid}"; then
        log_error "Background ebuild repository download failed"
        return 1
    fi

    if [[ ! -v _ebuild_repositories_downloaded ]]; then
        readonly _ebuild_repositories_downloaded=1
    fi
}

cancel_ebuild_repositories_download() {
    if [[ -z "${_ebuild_repositories_download_pid}" ]]; then
        return 0
    fi

    local pid="${_ebuild_repositories_download_pid}"
    _ebuild_repositories_download_pid=""
    _terminate_background_worker "${pid}"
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
        out_display="${out_root}"
    fi
}

configure_ebuild_repositories() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Configuring ebuild repositories for ${target_display}"

    download_ebuild_repositories

    local repos_conf_dir="${target_root}/etc/portage/repos.conf"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${repos_conf_dir}" || return 1
    else
        create_directory "${repos_conf_dir}"
    fi

    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name repo_url
        IFS=" " read -r repo_name repo_url _ <<< "${repo_entry}"

        # Omit clone-depth and sync-depth: Portage's git sync module
        # (portage(5) / portage.sync.modules.git.GitSync) defaults both to 1
        # for non-volatile /var/db/repos/* repos owned by root or portage.
        local repo_conf="[${repo_name}]
location = /var/db/repos/${repo_name}
sync-type = git
sync-uri = ${repo_url}"
        if [[ -n "${target_root}" ]]; then
            chroot_create_file "${target_root}" \
                "${repos_conf_dir}/${repo_name}.conf" "${repo_conf}" \
                || return 1
        else
            create_file "${repos_conf_dir}/${repo_name}.conf" "${repo_conf}"
        fi
    done
}

_active_repo_mounts=()
mount_repos() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Mounting ebuild repositories for ${target_display}"

    load_ebuild_repositories

    local repos_dir="${target_root}/var/db/repos"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${repos_dir}" || return 1
    else
        create_directory "${repos_dir}"
    fi

    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name
        IFS=" " read -r repo_name _ <<< "${repo_entry}"

        local source_repo_dir="${LOCAL_REPOS_DIR}/${repo_name}"
        local target_repo_dir="${repos_dir}/${repo_name}"

        if [[ -n "${target_root}" ]]; then
            chroot_create_directory "${target_root}" "${target_repo_dir}" \
                || return 1
            log_debug "Mounting ${source_repo_dir} to ${target_repo_dir}"
            chroot_managed_mount "${target_root}" "_active_repo_mounts" \
                --bind --options "ro" \
                "${source_repo_dir}" "${target_repo_dir}" || return 1
        else
            create_directory "${target_repo_dir}"
            log_debug "Mounting ${source_repo_dir} to ${target_repo_dir}"
            managed_mount "_active_repo_mounts" --bind --options "ro" \
                "${source_repo_dir}" "${target_repo_dir}"
        fi
    done
}

unmount_repos() {
    log_info "Unmounting ebuild repositories"
    managed_unmount_all "_active_repo_mounts"
}

_active_repo_cache_mounts=()
mount_target_repo_staging() {
    local staging_dir="${1}"

    create_directory "${staging_dir}"
    create_directory "${LOCAL_REPOS_DIR}"
    managed_mount "_active_repo_cache_mounts" --bind \
        "${staging_dir}" "${LOCAL_REPOS_DIR}"
}

unmount_target_repo_staging() {
    local staging_dir="${1}"

    managed_unmount_all "_active_repo_cache_mounts" || return "${?}"
    remove_directory "${staging_dir}"
}

# === GPG and Security ===

_ephemeral_gnupghome=""
_active_isolated_gnupghomes=()

ensure_ephemeral_gnupghome() {
    if [[ -n "${_ephemeral_gnupghome}" && -d "${_ephemeral_gnupghome}" ]]; then
        export GNUPGHOME="${_ephemeral_gnupghome}"
        return 0
    fi

    # Prefer RAM-backed /run when writable; chroot_run mounts a private tmpfs
    # on /run inside its mount namespace, so host /run is never shared.
    if [[ -d "/run" && -w "/run" ]]; then
        _ephemeral_gnupghome="$(mktemp --directory --tmpdir="/run" \
            "fluffy-gnupg.XXXXXX")"
    else
        _ephemeral_gnupghome="$(mktemp --directory --tmpdir \
            "fluffy-gnupg.XXXXXX")"
    fi
    chmod 0700 "${_ephemeral_gnupghome}"
    export GNUPGHOME="${_ephemeral_gnupghome}"
}

_create_empty_isolated_gnupghome() {
    local _empty_iso_prefix="${1:-fluffy-gpg-verify}"
    local -n _empty_iso_out="${2}"

    local _empty_iso_dir=""
    if [[ -d "/run" && -w "/run" ]]; then
        _empty_iso_dir="$(mktemp --directory --tmpdir="/run" \
            "${_empty_iso_prefix}.XXXXXX")"
    else
        _empty_iso_dir="$(mktemp --directory --tmpdir \
            "${_empty_iso_prefix}.XXXXXX")"
    fi
    chmod 0700 "${_empty_iso_dir}"
    _active_isolated_gnupghomes+=("${_empty_iso_dir}")
    _empty_iso_out="${_empty_iso_dir}"
}

create_isolated_gnupghome() {
    local _iso_key_file="${1:-}"
    local -n _iso_out_var="${2}"

    if [[ -z "${_iso_key_file}" || ! -f "${_iso_key_file}" ]]; then
        log_error "Key file not found: ${_iso_key_file:-<empty>}"
        return 1
    fi

    local _iso_dir=""
    _create_empty_isolated_gnupghome "fluffy-gpg-verify" _iso_dir

    if ! gpg --batch --homedir "${_iso_dir}" --import --quiet \
        -- "${_iso_key_file}"; then
        cleanup_isolated_gnupghome "${_iso_dir}"
        log_error "Failed to import PGP key file ${_iso_key_file}"
        return 1
    fi

    _iso_out_var="${_iso_dir}"
}

cleanup_isolated_gnupghome() {
    local target_dir="${1:-}"
    if [[ -z "${target_dir}" ]]; then
        return 0
    fi

    gpgconf --homedir "${target_dir}" --kill all 2> /dev/null || true
    force_remove "${target_dir}"

    local -a remaining=()
    local d
    for d in "${_active_isolated_gnupghomes[@]}"; do
        if [[ "${d}" != "${target_dir}" ]]; then
            remaining+=("${d}")
        fi
    done
    _active_isolated_gnupghomes=("${remaining[@]}")
}

_extract_primary_fingerprints() {
    local gnupg_dir="${1}"
    local key_file="${2}"

    gpg --batch --homedir "${gnupg_dir}" --show-keys --with-colons \
        -- "${key_file}" | \
        awk -F: '
            $1 == "pub" { want_fpr = 1; next }
            $1 == "sub" { want_fpr = 0; next }
            want_fpr && $1 == "fpr" { print $10; want_fpr = 0 }
        '
}

_check_validsig_fingerprint() {
    local status_output="${1}"
    local expected_fprs="${2}"

    if [[ -z "${expected_fprs}" ]]; then
        return 1
    fi

    awk -v expected="${expected_fprs}" '
        BEGIN {
            n = split(expected, arr, "\n")
            for (i = 1; i <= n; i++) {
                if (arr[i] != "") {
                    allowed[arr[i]] = 1
                }
            }
            matched = 0
        }
        $1 == "[GNUPG:]" && $2 == "VALIDSIG" {
            fpr = ($12 != "" ? $12 : $3)
            if (fpr in allowed) {
                matched = 1
                exit 0
            }
        }
        END {
            exit (matched ? 0 : 1)
        }
    ' <<< "${status_output}"
}

cleanup_ephemeral_gnupghome() {
    local rc=0
    if [[ -n "${_ephemeral_gnupghome:-}" ]]; then
        gpgconf --homedir "${_ephemeral_gnupghome}" --kill all \
            2> /dev/null || true
        if ! force_remove "${_ephemeral_gnupghome}"; then
            log_warn "Failed to remove ephemeral GnuPG directory" \
                "${_ephemeral_gnupghome}"
            rc=1
        fi
        _ephemeral_gnupghome=""
    fi

    local d
    for d in "${_active_isolated_gnupghomes[@]}"; do
        if [[ -n "${d}" ]]; then
            gpgconf --homedir "${d}" --kill all 2> /dev/null || true
            if ! force_remove "${d}"; then
                log_warn "Failed to remove isolated GnuPG directory ${d}"
                rc=1
            fi
        fi
    done
    _active_isolated_gnupghomes=()
    return "${rc}"
}

# === Retry & S3 Stage Archives ===

retry_command() {
    if (( $# < 3 )); then
        log_error "retry_command requires: <max_attempts> <base_delay> <cmd...>"
        return 1
    fi

    local max_attempts="${1}"
    local delay="${2}"
    shift 2

    validate_non_negative_integer "${max_attempts}" "max_attempts" || return 1
    validate_non_negative_integer "${delay}" "base_delay" || return 1
    if (( max_attempts < 1 )); then
        log_error "retry_command max_attempts must be >= 1"
        return 1
    fi

    local attempt=1
    local rc=0
    while (( attempt <= max_attempts )); do
        rc=0
        "${@}" && return 0 || rc="${?}"
        if (( attempt < max_attempts )); then
            log_warn "Command failed (attempt ${attempt}/${max_attempts}," \
                "exit ${rc}); retrying in ${delay}s: ${1}"
            if (( delay > 0 )); then
                sleep "${delay}"
            fi
            delay=$(( delay * 2 ))
        fi
        attempt=$(( attempt + 1 ))
    done

    return "${rc}"
}

s3_rclone() {
    local secret_key="${S3_SECRET_ACCESS_KEY:-${S3_RO_SECRET_ACCESS_KEY}}"

    RCLONE_S3_ACCESS_KEY_ID="${S3_ACCESS_KEY_ID}" \
        RCLONE_S3_ENDPOINT="${S3_ENDPOINT}" \
        RCLONE_S3_NO_CHECK_BUCKET="true" \
        RCLONE_S3_PROVIDER="Other" \
        RCLONE_S3_REGION="${S3_REGION}" \
        RCLONE_S3_SECRET_ACCESS_KEY="${secret_key}" \
        rclone \
        --checkers "16" \
        --contimeout "30s" \
        --low-level-retries "10" \
        --multi-thread-streams "16" \
        --retries "5" \
        --retries-sleep "5s" \
        --s3-chunk-size "32M" \
        --s3-upload-concurrency "8" \
        --timeout "5m" \
        --transfers "16" \
        --verbose \
        "${@}"
}

s3_rclone_copy_files() {
    local src="${1}"
    local dst="${2}"
    shift 2

    if (( $# == 0 )); then
        return 0
    fi

    local files_list
    files_list="$(mktemp)"
    printf '%s\n' "${@}" > "${files_list}"

    local exit_code=0
    s3_rclone copy --files-from-raw "${files_list}" --no-traverse \
        "${src}" "${dst}" || exit_code="${?}"
    force_remove "${files_list}"
    return "${exit_code}"
}

s3_rclone_delete_files() {
    local remote_dir="${1}"
    shift

    if (( $# == 0 )); then
        return 0
    fi

    local files_list
    files_list="$(mktemp)"
    printf '%s\n' "${@}" > "${files_list}"

    local exit_code=0
    s3_rclone delete --files-from-raw "${files_list}" --no-traverse \
        "${remote_dir}" || exit_code="${?}"
    force_remove "${files_list}"
    return "${exit_code}"
}

_s3_rclone_is_not_found() {
    local rc="${1:-0}"
    (( rc == 3 || rc == 4 ))
}

fetch_project_stage() {
    local target_root="${1}"
    local profile="${2}"
    local stage_type="${3}"

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    log_info "Downloading and extracting Gentoo ${stage_type} to ${target_root}"

    create_directory "${target_root}"

    local profile_slug="${repo_profile//\//-}"
    local stage_filename="${stage_type}-${profile_slug}.tar.zst"
    local sig_filename="${stage_filename}.sig"
    local pointer_filename="${stage_type}-${profile_slug}.latest.asc"
    local host_tmp_dir="${TMPDIR:-/tmp}"
    local min_host_tmp_bytes=$((4 * 1024 * 1024 * 1024))
    local host_tmp_avail=""
    if [[ -d "${host_tmp_dir}" && -w "${host_tmp_dir}" ]]; then
        host_tmp_avail="$(df --block-size=1 --output=avail -- \
            "${host_tmp_dir}" 2> /dev/null | \
            awk 'NR == 2 {print $1}')" || host_tmp_avail=""
    fi

    local download_dir
    if [[ "${host_tmp_avail}" =~ ^[0-9]+$ ]] && \
        (( 10#${host_tmp_avail} >= min_host_tmp_bytes )); then
        download_dir="$(mktemp --directory --tmpdir="${host_tmp_dir}")"
    else
        local tmp_dir="${target_root}/var/tmp"
        create_directory "${tmp_dir}"
        download_dir="$(mktemp --directory --tmpdir="${tmp_dir}")"
    fi
    chattr +C "${download_dir}" 2> /dev/null || true

    local pointer_file="${download_dir}/${pointer_filename}"
    local pointer_stderr="${download_dir}/pointer.stderr"
    local archive_key=""
    local sig_key=""
    local exit_code=0
    local pointer_rc=0

    log_info "Fetching clearsigned stage pointer ${pointer_filename}"
    s3_rclone cat ":s3:${S3_BUCKET_NAME}/${pointer_filename}" \
        > "${pointer_file}" 2> "${pointer_stderr}" || pointer_rc="${?}"

    if (( pointer_rc == 0 )); then
        local verified_key=""
        verified_key="$(verify_clearsigned_text "${SIGNING_PUBLIC_KEY_FILE}" \
            < "${pointer_file}")" || exit_code="${?}"
        if (( exit_code == 0 )); then
            verified_key="${verified_key//$'\r'/}"
            local version_part=""
            if [[ -z "${verified_key}" || "${verified_key}" == *$'\n'* ]]; then
                log_error "Invalid clearsigned stage pointer payload in" \
                    "${pointer_filename}"
                exit_code=1
            elif ! validate_relative_path "${verified_key}" \
                "stage archive key"; then
                exit_code=1
            else
                version_part="${verified_key#stages/${profile_slug}/}"
                version_part="${version_part%/${stage_filename}}"
                if [[ "${verified_key}" != \
                    "stages/${profile_slug}/"*"/${stage_filename}" ]] \
                    || ! validate_path_segment "${version_part}" \
                    "stage version"; then
                    log_error "Unexpected stage archive key in" \
                        "${pointer_filename}: ${verified_key}"
                    exit_code=1
                else
                    archive_key="${verified_key}"
                    sig_key="${archive_key}.sig"
                fi
            fi
        fi
    elif _s3_rclone_is_not_found "${pointer_rc}"; then
        log_warn "Stage pointer ${pointer_filename} not found;" \
            "falling back to legacy root archive ${stage_filename}"
        archive_key="${stage_filename}"
        sig_key="${sig_filename}"
    else
        if [[ -s "${pointer_stderr}" ]]; then
            cat "${pointer_stderr}" >&2
        fi
        log_error "Failed to fetch stage pointer ${pointer_filename}" \
            "from S3 (exit code ${pointer_rc})"
        exit_code="${pointer_rc}"
    fi

    local stage_file=""
    local sig_file=""
    if (( exit_code == 0 )); then
        stage_file="${download_dir}/${archive_key}"
        sig_file="${download_dir}/${sig_key}"
        log_info \
            "Downloading stage archive ${archive_key} and signature ${sig_key}"
        s3_rclone_copy_files ":s3:${S3_BUCKET_NAME}" "${download_dir}" \
            "${archive_key}" "${sig_key}" || exit_code="${?}"
    fi

    if (( exit_code == 0 )); then
        verify_file "${sig_file}" "${stage_file}" \
            "${SIGNING_PUBLIC_KEY_FILE}" || exit_code="${?}"
    fi

    if (( exit_code == 0 )); then
        log_info "Extracting stage archive ${stage_file} to ${target_root}"
        tar_extract "${stage_file}" "${target_root}" || exit_code="${?}"
    fi

    force_remove "${download_dir}"
    return "${exit_code}"
}

# === Portage Configuration ===

remove_portage_configuration() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Removing Portage configuration for ${target_display}"

    local portage_conf_dir="${target_root}/etc/portage"
    if [[ -n "${target_root}" ]]; then
        validate_chroot_path "${target_root}" "${portage_conf_dir}" || return 1
    fi

    find "${portage_conf_dir}" -mindepth 1 -maxdepth 1 -exec rm --force \
        --recursive {} +
}

configure_portage_profile() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    local profile="${2}"

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_path_segment "${repo}" "repository name" || return 1
    validate_relative_path "${repo_profile}" "profile path" || return 1

    log_info "Configuring Portage profile for ${target_display}"

    local portage_conf_dir="${target_root}/etc/portage"
    local portage_conf_profile_dir="${portage_conf_dir}/make.profile"
    local relative_repo_profile_dir=\
"../../var/db/repos/${repo}/profiles/${repo_profile}"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${portage_conf_dir}" \
            || return 1
        chroot_create_symlink "${target_root}" "${relative_repo_profile_dir}" \
            "${portage_conf_profile_dir}" || return 1
    else
        create_directory "${portage_conf_dir}"
        create_symbolic_link "${relative_repo_profile_dir}" \
            "${portage_conf_profile_dir}"
    fi
}

configure_portage_overlay_masks() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Configuring Portage overlay masks for ${target_display}"

    local portage_conf_dir="${target_root}/etc/portage"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" \
            "${portage_conf_dir}/package.mask" || return 1
        chroot_create_directory "${target_root}" \
            "${portage_conf_dir}/package.unmask" || return 1
        chroot_install_file "${target_root}" \
            "${WORK_DIR}/portage/stage3/package.mask/overlays" \
            "${portage_conf_dir}/package.mask/overlays" || return 1
        chroot_install_file "${target_root}" \
            "${WORK_DIR}/portage/stage3/package.unmask/overlays" \
            "${portage_conf_dir}/package.unmask/overlays" || return 1
    else
        create_directory "${portage_conf_dir}/package.mask"
        create_directory "${portage_conf_dir}/package.unmask"
        cp --dereference --force \
            "${WORK_DIR}/portage/stage3/package.mask/overlays" \
            "${portage_conf_dir}/package.mask/overlays"
        cp --dereference --force \
            "${WORK_DIR}/portage/stage3/package.unmask/overlays" \
            "${portage_conf_dir}/package.unmask/overlays"
    fi
}

configure_portage() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    local profile="${2}"
    local portage_conf_name="${3}"
    log_info "Applying Portage configuration for ${target_display}"

    configure_portage_profile "${target_root}" "${profile}" || return 1

    local portage_conf_dir="${target_root}/etc/portage"
    local src_conf_dir="${WORK_DIR}/portage/${portage_conf_name}"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${portage_conf_dir}" \
            || return 1
        local rel_path
        while IFS= read -r -d '' rel_path; do
            rel_path="${rel_path#./}"
            chroot_create_directory "${target_root}" \
                "${portage_conf_dir}/${rel_path}" || return 1
        done < <(cd "${src_conf_dir}" && \
            find -L . -mindepth 1 -type d -print0)
        while IFS= read -r -d '' rel_path; do
            rel_path="${rel_path#./}"
            chroot_install_file "${target_root}" \
                "${src_conf_dir}/${rel_path}" \
                "${portage_conf_dir}/${rel_path}" || return 1
        done < <(cd "${src_conf_dir}" && \
            find -L . -mindepth 1 -type f -print0)
    else
        cp --dereference --recursive --remove-destination \
            "${src_conf_dir}/." "${portage_conf_dir}"
    fi

    configure_ebuild_repositories "${target_root}" || return 1

    if [[ -n "${target_root}" ]]; then
        chroot_create_nocow_directory "${target_root}" \
            "${target_root}/var/cache/distfiles" || return 1
        chown 250:250 "${target_root}/var/cache/distfiles"
        chroot_chmod "${target_root}" 0775 \
            "${target_root}/var/cache/distfiles" || return 1
        chroot_create_directory "${target_root}" \
            "${target_root}/var/tmp/portage" || return 1
        chown 250:250 "${target_root}/var/tmp/portage"
        chroot_chmod "${target_root}" 0775 \
            "${target_root}/var/tmp/portage" || return 1
    else
        create_nocow_directory "${target_root}/var/cache/distfiles"
        chown 250:250 "${target_root}/var/cache/distfiles"
        chmod 0775 "${target_root}/var/cache/distfiles"
        create_directory "${target_root}/var/tmp/portage"
        chown 250:250 "${target_root}/var/tmp/portage"
        chmod 0775 "${target_root}/var/tmp/portage"
    fi

    if [[ -z "${target_root}" ]]; then
        if command -v getuto > /dev/null 2>&1; then
            getuto
        else
            log_warn "getuto command not found on host, skipping..."
        fi
    else
        chroot_run "${target_root}" 'getuto'
    fi

    local portage_gnupg_dir="${target_root}/etc/portage/gnupg"
    if [[ -L "${portage_gnupg_dir}" ]]; then
        log_error \
            "Refusing symlink for Portage GnuPG dir: ${portage_gnupg_dir}"
        return 1
    fi
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${portage_gnupg_dir}" \
            || return 1
        chroot_chmod "${target_root}" 0755 "${portage_gnupg_dir}" || return 1
    else
        create_directory "${portage_gnupg_dir}"
        chmod 0755 -- "${portage_gnupg_dir}"
    fi

    local tmp_gnupg=""
    _create_empty_isolated_gnupghome "fluffy-portage-gnupg" tmp_gnupg

    local keyring_file src_file dst_file
    for keyring_file in pubring.kbx pubring.gpg trustdb.gpg; do
        src_file="${portage_gnupg_dir}/${keyring_file}"
        if [[ -L "${src_file}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            log_error "Refusing symlink in Portage GnuPG dir: ${src_file}"
            return 1
        fi
        if [[ -n "${target_root}" ]] && \
            ! validate_chroot_path "${target_root}" "${src_file}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            return 1
        fi
        if [[ -f "${src_file}" ]]; then
            cp --no-dereference -- "${src_file}" \
                "${tmp_gnupg}/${keyring_file}"
            chmod 0600 -- "${tmp_gnupg}/${keyring_file}"
        fi
    done

    if ! gpg --batch --homedir "${tmp_gnupg}" --no-options \
        --import --quiet -- "${SIGNING_PUBLIC_KEY_FILE}"; then
        cleanup_isolated_gnupghome "${tmp_gnupg}"
        return 1
    fi
    if ! gpg --batch --homedir "${tmp_gnupg}" --no-options \
        --show-keys --with-colons -- "${SIGNING_PUBLIC_KEY_FILE}" | \
        awk -F: '/^fpr/ {print $10 ":6:"}' | \
        gpg --batch --homedir "${tmp_gnupg}" --no-options \
            --import-ownertrust --quiet; then
        cleanup_isolated_gnupghome "${tmp_gnupg}"
        return 1
    fi

    gpg --batch --check-trustdb --homedir "${tmp_gnupg}" --no-options \
        2> /dev/null || true
    gpgconf --homedir "${tmp_gnupg}" --kill all 2> /dev/null || true

    # Portage drops root privileges to the portage user during signature
    # verification, so pubring.kbx and trustdb.gpg must be world-readable.
    for keyring_file in pubring.kbx pubring.gpg trustdb.gpg; do
        if [[ ! -f "${tmp_gnupg}/${keyring_file}" ]]; then
            continue
        fi
        dst_file="${portage_gnupg_dir}/${keyring_file}"
        if [[ -L "${dst_file}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            log_error "Refusing symlink in Portage GnuPG dir: ${dst_file}"
            return 1
        fi
        if [[ -n "${target_root}" ]]; then
            if ! chroot_install_file "${target_root}" \
                "${tmp_gnupg}/${keyring_file}" "${dst_file}" "0644"; then
                cleanup_isolated_gnupghome "${tmp_gnupg}"
                return 1
            fi
        else
            rm --force -- "${dst_file}"
            cp -- "${tmp_gnupg}/${keyring_file}" "${dst_file}"
            chmod 0644 -- "${dst_file}"
        fi
    done

    cleanup_isolated_gnupghome "${tmp_gnupg}"

    # Mask check-chroot plugin to allow kernel-install in chroot
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" \
            "${target_root}/etc/kernel/install.d" || return 1
        chroot_create_symlink "${target_root}" "/dev/null" \
            "${target_root}/etc/kernel/install.d/05-check-chroot.install" \
            || return 1
    else
        create_directory "${target_root}/etc/kernel/install.d"
        create_symbolic_link "/dev/null" \
            "${target_root}/etc/kernel/install.d/05-check-chroot.install"
    fi
}

_binpkg_repo_entries=()
load_binpkg_repositories() {
    if [[ -v _binpkg_repositories_loaded ]]; then
        return
    fi

    local repo_entry
    while IFS= read -r repo_entry; do
        if [[ -z "${repo_entry}" ]]; then continue; fi

        _binpkg_repo_entries+=("${repo_entry}")
    done <<< "${BINPKG_REPOS}"

    readonly _binpkg_repositories_loaded=1
}

configure_portage_binary_packages() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    local profile="${2}"

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_path_segment "${repo}" "repository name" || return 1
    validate_relative_path "${repo_profile}" "profile path" || return 1

    log_info "Configuring Portage binary packages for ${target_display}"

    load_binpkg_repositories

    local repo_dir="${target_root}/etc/portage/binrepos.conf"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${repo_dir}" || return 1
    else
        create_directory "${repo_dir}"
    fi

    local repo_entry
    for repo_entry in "${_binpkg_repo_entries[@]}"; do
        local repo_name repo_url
        IFS=" " read -r repo_name repo_url <<< "${repo_entry}"

        local binpkg_repo_conf_file="${repo_dir}/${repo_name}.conf"
        local binpkg_repo_conf="[${repo_name}]
sync-uri = ${repo_url}/${repo_profile}"
        if [[ -n "${target_root}" ]]; then
            chroot_create_file "${target_root}" "${binpkg_repo_conf_file}" \
                "${binpkg_repo_conf}" || return 1
        else
            create_file "${binpkg_repo_conf_file}" "${binpkg_repo_conf}"
        fi
    done
}

# === Chroot Environment ===

prepare_chroot_filesystem() {
    local target_root="${1}"

    chroot_create_directory "${target_root}" "${target_root}/etc" || return 1
    # Keep /etc/resolv.conf if it is already a symlink (for example, to
    # systemd-resolved's stub-resolv.conf).
    if [[ ! -L "${target_root}/etc/resolv.conf" ]]; then
        chroot_install_file "${target_root}" "/etc/resolv.conf" \
            "${target_root}/etc/resolv.conf" || return 1
    fi

    chroot_create_directory "${target_root}" "${target_root}/proc" || return 1
    chroot_create_directory "${target_root}" "${target_root}/sys" || return 1
    chroot_create_directory "${target_root}" "${target_root}/run" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/run/lock" || return 1
    chroot_chmod "${target_root}" 1777 "${target_root}/run/lock" || return 1
    chroot_create_directory "${target_root}" "${target_root}/dev" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/dev/pts" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/dev/shm" || return 1
    chroot_chmod "${target_root}" 1777 "${target_root}/dev/shm" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/var/cache/binpkgs" || return 1
    chroot_create_nocow_directory "${target_root}" \
        "${target_root}/var/cache/distfiles" || return 1
    chown 250:250 "${target_root}/var/cache/distfiles" || return 1
    chroot_chmod "${target_root}" 0775 \
        "${target_root}/var/cache/distfiles" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/var/tmp" || return 1
    chroot_chmod "${target_root}" 1777 "${target_root}/var/tmp" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/var/tmp/portage" || return 1
    chown 250:250 "${target_root}/var/tmp/portage" || return 1
    chroot_chmod "${target_root}" 0775 \
        "${target_root}/var/tmp/portage" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/.oldroot" || return 1

    local dev_spec dev_name dev_mode dev_major dev_minor dev_node
    for dev_spec in \
        "null 0666 1 3" \
        "zero 0666 1 5" \
        "full 0666 1 7" \
        "random 0666 1 8" \
        "urandom 0666 1 9" \
        "tty 0666 5 0" \
        "console 0600 5 1"; do
        IFS=" " read -r dev_name dev_mode dev_major dev_minor <<< "${dev_spec}"
        dev_node="${target_root}/dev/${dev_name}"
        validate_chroot_path "${target_root}" "${dev_node}" || return 1
        [[ -c "${dev_node}" ]] || \
            mknod --mode="${dev_mode}" "${dev_node}" c \
                "${dev_major}" "${dev_minor}" || return 1
    done

    create_symbolic_link "pts/ptmx" "${target_root}/dev/ptmx"
    create_symbolic_link "/proc/self/fd" "${target_root}/dev/fd"
    create_symbolic_link "/proc/self/fd/0" "${target_root}/dev/stdin"
    create_symbolic_link "/proc/self/fd/1" "${target_root}/dev/stdout"
    create_symbolic_link "/proc/self/fd/2" "${target_root}/dev/stderr"
}

# Kills lingering background processes that would otherwise keep chroot
# mounts busy during unmount.
is_chroot_process() {
    local proc_dir="${1}"
    local target_root="${2}"

    if [[ ! -d "${proc_dir}" ]]; then
        return 1
    fi
    if [[ "${proc_dir}/root" -ef "${target_root}" ]]; then
        return 0
    fi
    local root_link
    if root_link="$(readlink "${proc_dir}/root" 2> /dev/null)"; then
        if [[ "${root_link}" == "${target_root}" || \
            "${root_link}" == "${target_root}/"* ]]; then
            return 0
        fi
    fi
    return 1
}

kill_chroot_processes() {
    local target_root
    target_root="$(realpath "${1}")"
    if [[ -z "${target_root}" || "${target_root}" == "/" ]]; then
        return
    fi

    local proc_fd proc_pid exit_code=0 level message
    exec {proc_fd}< <(
        python3 "${WORK_DIR}/lib/chroot_proc.py" kill \
            --target-root "${target_root}"
    )
    proc_pid="${!}"
    while IFS=$'\t' read -r level message <&"${proc_fd}"; do
        case "${level}" in
            WARN)
                log_warn "${message}"
                ;;
            ERROR)
                log_error "${message}"
                ;;
            *)
                if [[ -n "${level}" ]]; then
                    local tab=$'\t'
                    log_warn "${level}${message:+${tab}${message}}"
                fi
                ;;
        esac
    done
    exec {proc_fd}<&-
    wait "${proc_pid}" || exit_code="${?}"
    return "${exit_code}"
}

readonly _CHROOT_DEFAULT_PATH=\
"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_validate_chroot_env_entry() {
    local entry="${1}"
    if [[ ! "${entry}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; then
        log_error "Invalid chroot --env argument: ${entry}"
        return 1
    fi
}

chroot_run() {
    local -a extra_env=()
    while (( $# > 0 )); do
        case "${1}" in
            --env)
                if (( $# < 2 )); then
                    log_error "chroot_run: --env requires a KEY=VALUE argument"
                    return 1
                fi
                _validate_chroot_env_entry "${2}" || return 1
                extra_env+=("${2}")
                shift 2
                ;;
            --)
                shift
                break
                ;;
            --*)
                log_error "chroot_run: unknown option: ${1}"
                return 1
                ;;
            *)
                break
                ;;
        esac
    done

    if (( $# < 2 )); then
        log_error "chroot_run: requires target_root and command arguments"
        return 1
    fi

    local target_root="${1}"
    log_info "Running command in chroot for ${target_root}"

    shift

    if [[ ( -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ) || \
        ( -v CHROOT_CRIU_RESUME && "${CHROOT_CRIU_RESUME}" == "1" ) || \
        ( -v CRIU_DIR && -n "${CRIU_DIR}" ) ]]; then
        if declare -F chroot_run_criu > /dev/null; then
            local -a criu_cmd=(chroot_run_criu)
            local entry
            for entry in "${extra_env[@]}"; do
                criu_cmd+=(--env "${entry}")
            done
            criu_cmd+=("${target_root}" "${*}")
            local exit_code="0"
            "${criu_cmd[@]}" || exit_code="${?}"
            return "${exit_code}"
        else
            log_error "CRIU checkpoint/timeout requires lib/build.sh" \
                "to be loaded."
            return 1
        fi
    fi

    local real_target_root
    real_target_root="$(realpath "${target_root}")"

    prepare_chroot_filesystem "${real_target_root}" || return 1

    local -a chroot_env=(
        "HOME=/root"
        "PATH=${_CHROOT_DEFAULT_PATH}"
        "TERM=${TERM:-dumb}"
    )
    if (( ${#extra_env[@]} > 0 )); then
        chroot_env+=("${extra_env[@]}")
    fi

    local unshare_bin
    unshare_bin="$(type -P unshare)" || unshare_bin="unshare"

    local exit_code="0"
    env --ignore-environment "${chroot_env[@]}" \
        "${unshare_bin}" --fork --ipc --mount --pid --uts /bin/bash -c '
        set -e
        target_root="${1}"
        cmd="${2}"
        mount --make-rprivate /
        mount --rbind "${target_root}" "${target_root}"
        cd "${target_root}"
        pivot_root . .oldroot
        mount --types proc proc /proc
        mount --options newinstance,ptmxmode=0666,mode=0620 \
            --types devpts devpts /dev/pts
        mount --options mode=0755,nodev,nosuid \
            --types tmpfs tmpfs /run
        mkdir --mode=1777 --parents /run/lock
        mount --options mode=1777,nodev,nosuid \
            --types tmpfs tmpfs /dev/shm
        umount --lazy /.oldroot
        exec /bin/bash --login -e -c "${cmd}"
    ' _ "${real_target_root}" "${*}" || exit_code="${?}"

    rmdir "${real_target_root}/.oldroot" 2> /dev/null || true
    kill_chroot_processes "${real_target_root}" || true

    return "${exit_code}"
}

# === Verified Ansible Provisioning ===

_active_ansible_mounts=()
_active_ansible_tmp_dirs=()

cleanup_ansible_temp_dirs() {
    local rc=0
    local d
    for d in "${_active_ansible_tmp_dirs[@]}"; do
        if [[ -n "${d}" ]]; then
            if ! force_remove "${d}"; then
                log_warn "Failed to remove Ansible temp directory ${d}"
                rc=1
            fi
        fi
    done
    _active_ansible_tmp_dirs=()
    return "${rc}"
}

run_verified_ansible() {
    local target_root="${1:-}"
    local repo_url="${2:-${ANSIBLE_PULL_URL:-}}"
    local key_file="${3:-${REPO_PUBLIC_KEY_FILE}}"

    target_root="${target_root%/}"
    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error \
            "run_verified_ansible requires an existing target_root directory"
        return 1
    fi

    if [[ -z "${repo_url}" ]]; then
        log_error "run_verified_ansible requires an Ansible repository URL"
        return 1
    fi

    if [[ -z "${key_file}" || ! -f "${key_file}" ]]; then
        log_error "Verification key file not found: ${key_file:-<empty>}"
        return 1
    fi

    local host_repo_dir
    host_repo_dir="$(mktemp --directory --tmpdir "fluffy-ansible-repo.XXXXXX")"
    _active_ansible_tmp_dirs+=("${host_repo_dir}")

    log_info "Cloning Ansible repository ${repo_url} for verification"
    if ! git clone --depth 1 --quiet "${repo_url}" "${host_repo_dir}"; then
        log_error "Failed to clone Ansible repository: ${repo_url}"
        cleanup_ansible_temp_dirs
        return 1
    fi

    local key_name
    key_name="$(basename "${key_file}")"
    log_info "Verifying Ansible repository commit signature (${key_name})"
    if ! verify_git_commit "${host_repo_dir}" "HEAD" "${key_file}" \
        "${repo_url}"; then
        log_error "Refusing to execute unverified Ansible repository"
        cleanup_ansible_temp_dirs
        return 1
    fi

    local target_var_tmp="${target_root}/var/tmp"
    if ! chroot_create_directory "${target_root}" "${target_var_tmp}"; then
        cleanup_ansible_temp_dirs
        return 1
    fi

    local chroot_mount_dir chroot_pull_dir
    chroot_mount_dir="$(mktemp --directory --tmpdir="${target_var_tmp}" \
        "fluffy-ansible-src.XXXXXX")"
    chroot_pull_dir="$(mktemp --directory --tmpdir="${target_var_tmp}" \
        "fluffy-ansible-pull.XXXXXX")"
    _active_ansible_tmp_dirs+=("${chroot_mount_dir}" "${chroot_pull_dir}")

    local chroot_mount_rel chroot_pull_rel
    chroot_mount_rel="/var/tmp/$(basename "${chroot_mount_dir}")"
    chroot_pull_rel="/var/tmp/$(basename "${chroot_pull_dir}")"

    local exit_code=0
    local unmount_rc=0
    if chroot_managed_mount "${target_root}" "_active_ansible_mounts" \
        --bind --options "ro" "${host_repo_dir}" "${chroot_mount_dir}"; then
        local pull_cmd="ansible-pull --directory='${chroot_pull_rel}'"
        pull_cmd+=" --purge --url='file://${chroot_mount_rel}'"
        chroot_run "${target_root}" "${pull_cmd}" || exit_code="${?}"
        managed_unmount_all "_active_ansible_mounts" || unmount_rc="${?}"
        if (( unmount_rc != 0 && exit_code == 0 )); then
            exit_code="${unmount_rc}"
        fi
    else
        exit_code="${?}"
    fi

    if (( exit_code == 0 )); then
        local seed_parent="${target_root}/var/lib/ansible"
        local seed_dir="${seed_parent}/potential-memory"
        if ! chroot_create_directory "${target_root}" "${seed_parent}" || \
            ! chroot_remove "${target_root}" "${seed_dir}" || \
            ! recursive_copy "${host_repo_dir}" "${seed_dir}" || \
            ! chroot_chmod "${target_root}" 0755 "${seed_dir}"; then
            log_error "Failed to seed Ansible checkout at ${seed_dir}"
            exit_code=1
        fi
    fi

    if (( unmount_rc == 0 )); then
        chroot_remove "${target_root}" "${chroot_mount_dir}"
    fi
    chroot_remove "${target_root}" "${chroot_pull_dir}"
    chroot_remove "${target_root}" "${target_root}/root/.ansible"
    force_remove "${host_repo_dir}"
    _active_ansible_tmp_dirs=()

    return "${exit_code}"
}

# === Target System Setup ===

readonly BOOT_MOUNT_OPTIONS="defaults,noatime,nodev,nosuid,umask=0077"
readonly BTRFS_BASE_OPTS=\
"defaults,noatime,compress=zstd:3,discard=async"
readonly ROOT_MOUNT_OPTIONS="${BTRFS_BASE_OPTS}"
readonly HOME_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid"
readonly VAR_LOG_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
readonly VAR_TMP_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
readonly PORTAGE_TMP_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid"
readonly VAR_CACHE_BINPKGS_MOUNT_OPTIONS=\
"${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
readonly VAR_CACHE_BINHOST_MOUNT_OPTIONS=\
"${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
readonly SWAP_MOUNT_OPTIONS="defaults,noatime,nodev,nosuid,noexec"

wait_for_partition_devices() {
    if (( $# < 2 )); then
        log_error \
            "wait_for_partition_devices requires disk and partition paths"
        return 1
    fi
    local disk_dev="${1}"
    shift
    local -a partitions=("${@}")
    local timeout_seconds="${PARTITION_READY_TIMEOUT_SECONDS:-30}"
    local poll_interval="${_PARTITION_READY_POLL_INTERVAL:-0.2}"
    validate_non_negative_integer "${timeout_seconds}" \
        "partition readiness timeout" || return 1

    if ! partx --update "${disk_dev}"; then
        log_warn "partx --update failed for ${disk_dev}"
    fi
    udevadm settle || log_warn "udevadm settle failed for ${disk_dev}"

    local deadline=$(( SECONDS + timeout_seconds ))
    local -a missing=()
    local part
    while true; do
        missing=()
        for part in "${partitions[@]}"; do
            if [[ ! -b "${part}" ]]; then
                missing+=("${part}")
            fi
        done
        if (( ${#missing[@]} == 0 )); then
            return 0
        fi
        if (( SECONDS >= deadline )); then
            local IFS=" "
            log_error "Timed out waiting for partition block devices on" \
                "${disk_dev} after ${timeout_seconds}s: ${missing[*]}"
            return 1
        fi
        sleep "${poll_interval}"
        udevadm settle || true
    done
}

_active_btrfs_setup_mounts=()

prepare_target_subvolumes() {
    local root_target_dev="${1}"
    log_info "Creating Btrfs subvolumes on ${root_target_dev}"

    local btrfs_tmp_dir
    btrfs_tmp_dir="$(mktemp --directory)"
    managed_mount "_active_btrfs_setup_mounts" \
        --types "btrfs" "${root_target_dev}" "${btrfs_tmp_dir}"
    # Create subvolumes for system isolation. Mark binpkgs and binhost with +C
    # (nodatacow) to avoid compression overhead on pre-compressed packages and
    # isolate high-churn package caches from root snapshots.
    btrfs subvolume create "${btrfs_tmp_dir}/@"
    btrfs subvolume create "${btrfs_tmp_dir}/@home"
    btrfs subvolume create "${btrfs_tmp_dir}/@var_log"
    btrfs subvolume create "${btrfs_tmp_dir}/@var_tmp"
    btrfs subvolume create "${btrfs_tmp_dir}/@var_tmp_portage"
    btrfs subvolume create "${btrfs_tmp_dir}/@var_cache_binpkgs"
    chattr +C "${btrfs_tmp_dir}/@var_cache_binpkgs"
    btrfs subvolume create "${btrfs_tmp_dir}/@var_cache_binhost"
    chattr +C "${btrfs_tmp_dir}/@var_cache_binhost"
    btrfs subvolume create "${btrfs_tmp_dir}/@swap"

    local root_subvol_id
    root_subvol_id="$(btrfs subvolume list "${btrfs_tmp_dir}" | awk \
        '$NF == "@" {print $2}')"
    btrfs subvolume set-default "${root_subvol_id}" "${btrfs_tmp_dir}"

    managed_unmount_all "_active_btrfs_setup_mounts"
    remove_directory "${btrfs_tmp_dir}"
}

mount_target_subvolumes() {
    local array_name="${1}"
    local root_target_dev="${2}"
    local boot_partition="${3}"
    local target_root="${4}"
    local swap_size_gib="${5:-0}"
    validate_non_negative_integer "${swap_size_gib}" "swap size" || return 1
    log_info "Mounting target subvolumes to ${target_root}"

    create_directory "${target_root}"
    managed_mount "${array_name}" \
        --options "${ROOT_MOUNT_OPTIONS},subvol=@" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}"

    if [[ -n "${boot_partition}" ]]; then
        create_directory "${target_root}/boot"
        managed_mount "${array_name}" \
            --options "${BOOT_MOUNT_OPTIONS}" \
            --types "vfat" \
            "${boot_partition}" \
            "${target_root}/boot"
    fi

    create_directory "${target_root}/home"
    managed_mount "${array_name}" \
        --options "${HOME_MOUNT_OPTIONS},subvol=@home" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/home"

    create_directory "${target_root}/var/log"
    managed_mount "${array_name}" \
        --options "${VAR_LOG_MOUNT_OPTIONS},subvol=@var_log" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/log"

    create_directory "${target_root}/var/tmp"
    managed_mount "${array_name}" \
        --options "${VAR_TMP_MOUNT_OPTIONS},subvol=@var_tmp" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/tmp"
    chmod 1777 "${target_root}/var/tmp"

    create_directory "${target_root}/var/tmp/portage"
    managed_mount "${array_name}" \
        --options "${PORTAGE_TMP_MOUNT_OPTIONS},subvol=@var_tmp_portage" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/tmp/portage"
    chown 250:250 "${target_root}/var/tmp/portage"
    chmod 0775 "${target_root}/var/tmp/portage"

    create_directory "${target_root}/var/cache/binpkgs"
    managed_mount "${array_name}" \
        --options \
        "${VAR_CACHE_BINPKGS_MOUNT_OPTIONS},subvol=@var_cache_binpkgs" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/cache/binpkgs"
    chmod 0755 "${target_root}/var/cache/binpkgs"

    create_directory "${target_root}/var/cache/binhost"
    managed_mount "${array_name}" \
        --options \
        "${VAR_CACHE_BINHOST_MOUNT_OPTIONS},subvol=@var_cache_binhost" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/cache/binhost"
    chmod 0755 "${target_root}/var/cache/binhost"

    if (( 10#${swap_size_gib} > 0 )); then
        create_directory "${target_root}/swap"
        managed_mount "${array_name}" \
            --options "${SWAP_MOUNT_OPTIONS},subvol=@swap" \
            --types "btrfs" \
            "${root_target_dev}" \
            "${target_root}/swap"

        btrfs filesystem mkswapfile --size "${swap_size_gib}g" \
            "${target_root}/swap/swapfile"
    fi
}

generate_target_fstab() {
    local target_root="${1}"
    local root_uuid="${2}"
    local boot_uuid="${3}"
    local swap_size_gib="${4:-0}"
    if [[ -z "${root_uuid}" ]]; then
        log_error "Root filesystem UUID must not be empty"
        return 1
    fi
    validate_non_negative_integer "${swap_size_gib}" "swap size" || return 1
    log_info "Generating fstab for ${target_root}"

    local fstab_file="${target_root}/etc/fstab"
    local portage_opts="${PORTAGE_TMP_MOUNT_OPTIONS},subvol=@var_tmp_portage"
    local binpkg_opts=\
"${VAR_CACHE_BINPKGS_MOUNT_OPTIONS},subvol=@var_cache_binpkgs"
    local binhost_opts=\
"${VAR_CACHE_BINHOST_MOUNT_OPTIONS},subvol=@var_cache_binhost"

    local -a entries=(
        "UUID=${root_uuid} / btrfs ${ROOT_MOUNT_OPTIONS},subvol=@ 0 0"
    )
    if [[ -n "${boot_uuid}" ]]; then
        entries+=(
            "UUID=${boot_uuid} /boot vfat ${BOOT_MOUNT_OPTIONS} 0 2"
        )
    fi
    entries+=(
        "UUID=${root_uuid} /home btrfs ${HOME_MOUNT_OPTIONS},subvol=@home 0 0"
        "UUID=${root_uuid} /var/log btrfs \
${VAR_LOG_MOUNT_OPTIONS},subvol=@var_log 0 0"
        "UUID=${root_uuid} /var/tmp btrfs \
${VAR_TMP_MOUNT_OPTIONS},subvol=@var_tmp 0 0"
        "UUID=${root_uuid} /var/tmp/portage btrfs ${portage_opts} 0 0"
        "UUID=${root_uuid} /var/cache/binpkgs btrfs ${binpkg_opts} 0 0"
        "UUID=${root_uuid} /var/cache/binhost btrfs ${binhost_opts} 0 0"
    )
    if (( 10#${swap_size_gib} > 0 )); then
        entries+=(
            "UUID=${root_uuid} /swap btrfs \
${SWAP_MOUNT_OPTIONS},subvol=@swap 0 0"
            "/swap/swapfile none swap defaults 0 0"
        )
    fi
    entries+=(
        "tmpfs /tmp tmpfs defaults,noatime,nodev,nosuid,noexec,mode=1777 0 0"
        "tmpfs /dev/shm tmpfs defaults,noatime,nodev,nosuid,noexec 0 0"
    )

    local fstab_content
    fstab_content="$(printf '%s\n' "${entries[@]}")"
    chroot_create_directory "${target_root}" "${target_root}/etc" || return 1
    chroot_create_file "${target_root}" "${fstab_file}" "${fstab_content}" \
        || return 1
}

install_secureboot_cert() {
    local target_root="${1}"
    local dest_cert="${target_root}/boot/Secure Boot Certificate.der"

    chroot_create_directory "${target_root}" "${target_root}/boot" || return 1
    validate_chroot_path "${target_root}" "${dest_cert}" || return 1

    log_info "Exporting Secure Boot certificate to ESP"
    local tmp_cert
    tmp_cert="$(mktemp)" || return 1
    if ! openssl x509 -inform "PEM" -outform "DER" \
        -in "${SECUREBOOT_CERT_FILE}" \
        -out "${tmp_cert}" || \
        ! chroot_install_file "${target_root}" "${tmp_cert}" \
            "${dest_cert}" "0644"; then
        rm --force "${tmp_cert}"
        return 1
    fi
    rm --force "${tmp_cert}"
}

_persist_ebuild_repository() {
    local repo_name="${1}"
    local source_repos_dir="${2}"
    local target_repos_dir="${3}"
    local transfer_mode="${4}"
    local target_root="${5:-}"
    local source_repo_dir="${source_repos_dir}/${repo_name}"
    local target_repo_dir="${target_repos_dir}/${repo_name}"

    validate_chroot_path "${target_root}" "${target_repo_dir}" || return 1

    case "${transfer_mode}" in
        move)
            log_info "Moving ${repo_name} repository to target"
            mv --no-target-directory "${source_repo_dir}" "${target_repo_dir}"
            if ! _is_portage_owned_repo "${target_repo_dir}"; then
                chown --recursive 250:250 "${target_repo_dir}"
            fi
            ;;
        copy-reflink)
            log_info "Copying ${repo_name} repository to target"
            chroot_create_directory "${target_root}" "${target_repo_dir}" \
                || return 1
            cp --archive --reflink=auto "${source_repo_dir}/." \
                "${target_repo_dir}"
            if ! _is_portage_owned_repo "${target_repo_dir}"; then
                chown --recursive 250:250 "${target_repo_dir}"
            fi
            ;;
        copy-tar)
            log_info "Streaming ${repo_name} repository to target"
            chroot_create_directory "${target_root}" "${target_repo_dir}" \
                || return 1
            tar --create \
                --directory="${source_repo_dir}" \
                --file=- \
                --group=250 \
                --numeric-owner \
                --owner=250 \
                . | \
            tar --directory="${target_repo_dir}" \
                --extract \
                --file=- \
                --numeric-owner \
                --preserve-permissions
            ;;
        *)
            log_error "Unknown repository transfer mode '${transfer_mode}'"
            return 1
            ;;
    esac
}

persist_ebuild_repositories() {
    local target_root="${1}"
    local mode="${2:-copy}"
    local source_repos_dir="${3:-${LOCAL_REPOS_DIR}}"

    local max_jobs="${REPO_PERSIST_JOBS:-5}"
    if ! [[ "${max_jobs}" =~ ^[1-9][0-9]*$ ]]; then
        log_error "Invalid REPO_PERSIST_JOBS '${max_jobs}' (must be >= 1)"
        return 1
    fi

    if [[ "${mode}" != "copy" && "${mode}" != "move" ]]; then
        log_error "Invalid persist mode '${mode}' (must be 'copy' or 'move')"
        return 1
    fi

    if (( ${#_repo_entries[@]} == 0 )); then
        load_ebuild_repositories
    fi

    create_directory "${target_root}"
    local target_repos_dir="${target_root}/var/db/repos"
    chroot_create_directory "${target_root}" "${target_repos_dir}" || return 1
    chown 250:250 "${target_repos_dir}"

    local transfer_mode
    if [[ "${mode}" == "move" ]]; then
        transfer_mode="move"
    else
        local source_dev target_dev
        source_dev="$(stat --dereference --format="%d" "${source_repos_dir}")"
        target_dev="$(stat --dereference --format="%d" "${target_repos_dir}")"
        if [[ "${source_dev}" == "${target_dev}" ]]; then
            transfer_mode="copy-reflink"
        else
            transfer_mode="copy-tar"
        fi
    fi

    local -a worker_pids=()
    local -a worker_repos=()
    local next_wait_idx=0
    local persist_failed=0

    local repo_entry repo_name failed_repo
    for repo_entry in "${_repo_entries[@]}"; do
        repo_name="${repo_entry%% *}"

        while (( ${#worker_pids[@]} - next_wait_idx >= max_jobs )); do
            if ! wait "${worker_pids[next_wait_idx]}"; then
                failed_repo="${worker_repos[next_wait_idx]}"
                log_error "Failed to persist repository ${failed_repo}"
                persist_failed=1
            fi
            (( ++next_wait_idx ))
        done

        (
            _persist_ebuild_repository "${repo_name}" "${source_repos_dir}" \
                "${target_repos_dir}" "${transfer_mode}" "${target_root}"
        ) &
        worker_pids+=("${!}")
        worker_repos+=("${repo_name}")
    done

    while (( next_wait_idx < ${#worker_pids[@]} )); do
        if ! wait "${worker_pids[next_wait_idx]}"; then
            failed_repo="${worker_repos[next_wait_idx]}"
            log_error "Failed to persist repository ${failed_repo}"
            persist_failed=1
        fi
        (( ++next_wait_idx ))
    done

    if (( persist_failed != 0 )); then
        return 1
    fi
}

finalize_target_portage() {
    local target_root="${1}"
    local profile="${2}"
    local persist_mode="${3:-copy}"
    local source_repos_dir="${4:-${LOCAL_REPOS_DIR}}"

    remove_portage_configuration "${target_root}"
    configure_portage_profile "${target_root}" "${profile}"
    configure_portage_overlay_masks "${target_root}"
    unmount_repos
    persist_ebuild_repositories "${target_root}" "${persist_mode}" \
        "${source_repos_dir}" || return 1
    chroot_create_directory "${target_root}" "${target_root}/etc/portage" \
        || return 1
    chroot_create_empty_file "${target_root}" \
        "${target_root}/etc/portage/make.conf" || return 1
}
