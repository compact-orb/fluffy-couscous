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
    # shellcheck disable=SC2154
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
