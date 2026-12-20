# === Cloud Storage & Failure Logs ===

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
    log_info "Uploading ${*} to storage.to"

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

    local exit_code=0
    retry_command "${max_attempts}" "${delay}" \
        _storageto_upload_attempt "${temp_config_dir}" "${@}" \
        || exit_code="${?}"

    if [[ -n "${temp_config_dir}" ]]; then
        find "${temp_config_dir}" -type f -exec shred --remove {} + \
            2> /dev/null || true
        force_remove "${temp_config_dir}" 2> /dev/null || true
    fi
    return "${exit_code}"
}

_is_safe_chroot_file() {
    local root="${1}"
    local path="${2}"

    if [[ ! -f "${path}" || -L "${path}" ]]; then
        return 1
    fi

    local real_root real_path
    real_root="$(realpath --canonicalize-existing -- "${root}" \
        2> /dev/null)" || return 1
    real_path="$(realpath --canonicalize-existing -- "${path}" \
        2> /dev/null)" || return 1

    [[ "${real_path}" == "${real_root%/}/"* ]]
}

_read_chroot_exit_code() {
    local exit_file="${1}"
    local LC_ALL=C

    if [[ ! -f "${exit_file}" || -L "${exit_file}" ]] || \
        [[ ! -r "${exit_file}" ]]; then
        return 1
    fi

    local raw_exit_code=""
    IFS= read -r raw_exit_code < "${exit_file}" || true
    raw_exit_code="${raw_exit_code%"${raw_exit_code##*[![:space:]]}"}"

    if [[ ! "${raw_exit_code}" =~ ^[0-9]+$ ]]; then
        return 1
    fi

    # Strip leading zeros before base-10 range check to avoid octal parsing
    # and 64-bit integer wraparound in Bash arithmetic.
    local parsed="${raw_exit_code#"${raw_exit_code%%[!0]*}"}"
    parsed="${parsed:-0}"
    if (( ${#parsed} > 3 || 10#${parsed} > 255 )); then
        return 1
    fi

    printf '%s\n' "${parsed}"
}

_collect_root_failure_logs() {
    local root="${1}"
    local -n out_log_files="${2}"

    local portage_dir="${root}/var/tmp/portage"
    if [[ -d "${portage_dir}" ]]; then
        # Depth 3 matches <category>/<package>-<ver>/temp where Portage
        # stores build.log alongside environment dumps. Only allowlist
        # build.log so environment/environment.bz2 dumps are never archived.
        local temp_dir
        while IFS= read -r -d '' temp_dir; do
            local build_log="${temp_dir}/build.log"
            if _is_safe_chroot_file "${root}" "${build_log}"; then
                out_log_files+=("${build_log}")
                local rel_pkg="${temp_dir#"${portage_dir}/"}"
                rel_pkg="${rel_pkg%/temp}"
                log_warn "=== Failed package build.log (${rel_pkg}) ==="
                tail --lines=100 "${build_log}" >&2 || true
            elif [[ -e "${build_log}" || -L "${build_log}" ]]; then
                log_warn "Skipping unsafe chroot file: ${build_log}"
            fi
        done < <(find "${portage_dir}" -mindepth 3 -maxdepth 3 \
            -type d -name "temp" -print0 2>/dev/null)
    fi

    local emerge_log="${root}/var/log/emerge.log"
    if _is_safe_chroot_file "${root}" "${emerge_log}"; then
        out_log_files+=("${emerge_log}")
        log_warn "=== Last 50 lines of Portage emerge.log ==="
        tail --lines=50 "${emerge_log}" >&2 || true
    elif [[ -e "${emerge_log}" || -L "${emerge_log}" ]]; then
        log_warn "Skipping unsafe chroot file: ${emerge_log}"
    fi

    local emerge_fetch_log="${root}/var/log/emerge-fetch.log"
    if _is_safe_chroot_file "${root}" "${emerge_fetch_log}"; then
        out_log_files+=("${emerge_fetch_log}")
        log_warn "=== Last 50 lines of Portage emerge-fetch.log ==="
        tail --lines=50 "${emerge_fetch_log}" >&2 || true
    elif [[ -e "${emerge_fetch_log}" || -L "${emerge_fetch_log}" ]]; then
        log_warn "Skipping unsafe chroot file: ${emerge_fetch_log}"
    fi

    local exit_file="${root}/var/tmp/.fluffy-chroot.exit"
    if _is_safe_chroot_file "${root}" "${exit_file}"; then
        local chroot_rc
        if chroot_rc="$(_read_chroot_exit_code "${exit_file}")"; then
            log_warn "=== Chroot exit code file: ${chroot_rc} ==="
        else
            log_warn "=== Chroot exit code file: invalid ==="
        fi
    elif [[ -e "${exit_file}" || -L "${exit_file}" ]]; then
        log_warn "Skipping unsafe chroot file: ${exit_file}"
    fi

    local chroot_log_file="${root}/var/tmp/.fluffy-chroot.log"
    if _is_safe_chroot_file "${root}" "${chroot_log_file}"; then
        out_log_files+=("${chroot_log_file}")
        log_warn "=== Last 100 lines of chroot log ==="
        tail --lines=100 "${chroot_log_file}" >&2 || true
    elif [[ -e "${chroot_log_file}" || -L "${chroot_log_file}" ]]; then
        log_warn "Skipping unsafe chroot file: ${chroot_log_file}"
    fi

    local criu_dir
    criu_dir="$(get_criu_dir "${root}")" || criu_dir=""
    if [[ -n "${criu_dir}" ]]; then
        local criu_restore_log="${criu_dir}/restore.log"
        if _is_safe_chroot_file "${criu_dir}" "${criu_restore_log}"; then
            out_log_files+=("${criu_restore_log}")
        elif [[ -e "${criu_restore_log}" || \
            -L "${criu_restore_log}" ]]; then
            log_warn "Skipping unsafe CRIU log file: ${criu_restore_log}"
        fi
        local criu_dump_log="${criu_dir}/dump.log"
        if _is_safe_chroot_file "${criu_dir}" "${criu_dump_log}"; then
            out_log_files+=("${criu_dump_log}")
        elif [[ -e "${criu_dump_log}" || -L "${criu_dump_log}" ]]; then
            log_warn "Skipping unsafe CRIU log file: ${criu_dump_log}"
        fi
    fi
}

upload_portage_failure_logs() {
    local exit_code="${1}"
    if (( exit_code == 124 )); then
        return 0
    fi
    if [[ -v _portage_failure_logs_uploaded ]]; then
        return 0
    fi
    _portage_failure_logs_uploaded=1

    local -a search_roots=()
    if [[ -v STAGE_DIR && -d "${STAGE_DIR}" ]]; then
        search_roots+=("${STAGE_DIR}")
    fi
    if [[ -v SEED_DIR && -d "${SEED_DIR}" ]]; then
        search_roots+=("${SEED_DIR}")
    fi
    if [[ -v TARGET_ROOT && -d "${TARGET_ROOT}" ]]; then
        search_roots+=("${TARGET_ROOT}")
    fi
    if [[ -v INSTALL_MOUNT_DIR && -d "${INSTALL_MOUNT_DIR}" ]]; then
        search_roots+=("${INSTALL_MOUNT_DIR}")
    fi

    local -a log_files=()
    local root
    for root in "${search_roots[@]}"; do
        _collect_root_failure_logs "${root}" log_files
    done

    if (( ${#log_files[@]} == 0 )); then
        return 0
    fi

    log_warn "Build failed; collecting Portage failure logs..."
    local archive_dir archive_name archive
    archive_dir="$(mktemp --directory)"
    archive_name="portage-failure-logs-$(date +%Y%m%d%H%M%S).tar.zst"
    archive="${archive_dir}/${archive_name}"

    tar --create --file="${archive}" \
        --use-compress-program="${TAR_COMPRESS_PROGRAM:-zstd --threads=0 -3}" \
        --directory="/" \
        "${log_files[@]#/}" 2>/dev/null || true

    if [[ -f "${archive}" && -s "${archive}" ]]; then
        if [[ -v S3_BUCKET_NAME && -n "${S3_BUCKET_NAME}" ]] && \
            type -t s3_rclone >/dev/null 2>&1; then
            log_info "Uploading failure logs to S3..."
            s3_rclone copy "${archive}" \
                ":s3:${S3_BUCKET_NAME}/logs" || true
        fi
    fi

    force_remove "${archive_dir}"
}
