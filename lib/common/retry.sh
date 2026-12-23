# === Retry Helpers ===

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

_git_network_attempt() {
    local runner="${1}"
    local parent_dir="${2}"
    local clean_mode="${3}"
    local clean_target="${4}"
    shift 4

    if [[ "${clean_mode}" == "remove" ]]; then
        rm --force --recursive -- "${clean_target}" || return 1
    elif [[ "${clean_mode}" == "empty" ]]; then
        find "${clean_target}" -mindepth 1 -maxdepth 1 \
            -exec rm --force --recursive -- {} + || return 1
    fi

    if [[ "${runner}" == "portage" ]]; then
        _run_portage_git "${parent_dir}" "${@}"
    else
        git "${@}"
    fi
}

git_network_retry() {
    local runner="direct"
    local parent_dir=""
    local clean_mode=""
    local clean_target=""

    while (( $# > 0 )); do
        case "${1}" in
            --clean-dir)
                (( $# >= 2 )) || return 1
                clean_mode="empty"
                clean_target="${2}"
                shift 2
                ;;
            --portage-dir)
                (( $# >= 2 )) || return 1
                runner="portage"
                parent_dir="${2}"
                shift 2
                ;;
            --remove-dir)
                (( $# >= 2 )) || return 1
                clean_mode="remove"
                clean_target="${2}"
                shift 2
                ;;
            --)
                shift
                break
                ;;
            *)
                break
                ;;
        esac
    done

    local max_attempts="${GIT_RETRY_MAX_ATTEMPTS:-3}"
    local delay="${GIT_RETRY_DELAY:-2}"
    local low_speed_limit="${GIT_HTTP_LOW_SPEED_LIMIT:-1000}"
    local low_speed_time="${GIT_HTTP_LOW_SPEED_TIME:-60}"

    validate_non_negative_integer "${low_speed_limit}" \
        "GIT_HTTP_LOW_SPEED_LIMIT" || return 1
    validate_non_negative_integer "${low_speed_time}" \
        "GIT_HTTP_LOW_SPEED_TIME" || return 1

    retry_command "${max_attempts}" "${delay}" \
        _git_network_attempt "${runner}" "${parent_dir}" \
        "${clean_mode}" "${clean_target}" \
        -c "http.lowSpeedLimit=${low_speed_limit}" \
        -c "http.lowSpeedTime=${low_speed_time}" \
        "${@}"
}
