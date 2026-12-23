# === Cloud Storage Uploads (storage.to) ===

_storageto_upload_attempt() {
    local temp_config_dir="${1}"
    shift

    local -a env_cmd=()
    local -a token_args=()
    if [[ -n "${temp_config_dir}" ]]; then
        env_cmd=(env XDG_CONFIG_HOME="${temp_config_dir}")
    else
        token_args=(--no-token)
    fi

    local -a pipe_rc=()
    # Filter carriage-return progress output so CI logs only show final URLs.
    if "${env_cmd[@]}" storageto upload \
        --expire="7d" "${token_args[@]}" "${@}" 2>&1 | \
        sed --expression='s/.*\r//' --expression='/%/d' \
            --expression='/^[[:space:]]*$/d'; then
        pipe_rc=("${PIPESTATUS[@]}")
    else
        pipe_rc=("${PIPESTATUS[@]}")
    fi

    if (( pipe_rc[0] != 0 )); then
        return "${pipe_rc[0]}"
    fi
    return "${pipe_rc[1]:-0}"
}

upload_to_storageto() {
    local max_attempts="${STORAGETO_RETRY_MAX_ATTEMPTS:-3}"
    local delay="${STORAGETO_RETRY_DELAY:-2}"
    local temp_config_dir=""
    # storageto reads its API token from $XDG_CONFIG_HOME/storageto/token, so
    # write STORAGETO_KEY into a temporary directory when set.
    if [[ -n "${STORAGETO_KEY:-}" ]]; then
        temp_config_dir="$(mktemp --directory)"
        register_secret_temp_dir "${temp_config_dir}"
        create_directory "${temp_config_dir}/storageto"
        printf "%s" "${STORAGETO_KEY}" > "${temp_config_dir}/storageto/token"
        chmod 0600 "${temp_config_dir}/storageto/token"
    else
        log_warn "STORAGETO_KEY is not set. Uploading anonymously."
    fi

    # Upload one file per CLI invocation: storageto v0.5.0 multi-file batches
    # call POST /api/collection/{id}/ready without X-Owner-Token, which fails
    # with Unauthorized.
    local exit_code=0
    local file_path
    for file_path in "${@}"; do
        log_info "Uploading ${file_path} to storage.to"
        retry_command "${max_attempts}" "${delay}" \
            _storageto_upload_attempt "${temp_config_dir}" "${file_path}" \
            || exit_code="${?}"
        if (( exit_code != 0 )); then
            break
        fi
    done

    if [[ -n "${temp_config_dir}" ]]; then
        find "${temp_config_dir}" -type f -exec shred --remove {} + \
            2> /dev/null || true
        force_remove "${temp_config_dir}" 2> /dev/null || true
    fi
    return "${exit_code}"
}
