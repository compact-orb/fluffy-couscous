# === S3 Stage Archives ===

s3_rclone() {
    local secret_key="${S3_SECRET_ACCESS_KEY:-${S3_RO_SECRET_ACCESS_KEY:-}}"
    if [[ -z "${secret_key}" ]]; then
        log_error "S3_SECRET_ACCESS_KEY or S3_RO_SECRET_ACCESS_KEY must be set."
        return 1
    fi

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

_s3_rclone_batch_op() {
    local subcmd="${1}"
    shift

    local -a targets=()
    while (( $# > 0 )); do
        if [[ "${1}" == "--" ]]; then
            shift
            break
        fi
        targets+=("${1}")
        shift
    done

    if (( $# == 0 )); then
        return 0
    fi

    local files_list
    files_list="$(mktemp)" || return 1
    register_temp_path "${files_list}"
    if ! printf '%s\n' "${@}" > "${files_list}"; then
        force_remove "${files_list}" || true
        unregister_temp_path "${files_list}"
        return 1
    fi

    local exit_code=0
    s3_rclone "${subcmd}" --files-from-raw "${files_list}" --no-traverse \
        "${targets[@]}" || exit_code="${?}"
    force_remove "${files_list}" || true
    unregister_temp_path "${files_list}"
    return "${exit_code}"
}

s3_rclone_copy_files() {
    local src="${1}"
    local dst="${2}"
    shift 2
    _s3_rclone_batch_op copy "${src}" "${dst}" -- "${@}"
}

s3_rclone_delete_files() {
    local remote_dir="${1}"
    shift
    _s3_rclone_batch_op delete "${remote_dir}" -- "${@}"
}

_s3_rclone_is_not_found() {
    local rc="${1:-0}"
    (( rc == 3 || rc == 4 ))
}

_s3_rclone_lsf() {
    local -n _s3_lsf_out="${1}"
    shift

    _s3_lsf_out=""
    local _s3_lsf_stderr
    _s3_lsf_stderr="$(mktemp)" || return 1
    register_temp_path "${_s3_lsf_stderr}"

    local _s3_lsf_buf=""
    local _s3_lsf_rc=0
    _s3_lsf_buf="$(s3_rclone lsf "${@}" 2> "${_s3_lsf_stderr}")" \
        || _s3_lsf_rc="${?}"

    if (( _s3_lsf_rc == 0 )); then
        _s3_lsf_out="${_s3_lsf_buf}"
    elif _s3_rclone_is_not_found "${_s3_lsf_rc}"; then
        _s3_lsf_rc=0
    elif [[ -s "${_s3_lsf_stderr}" ]]; then
        cat "${_s3_lsf_stderr}" >&2 || true
    fi

    force_remove "${_s3_lsf_stderr}" || true
    unregister_temp_path "${_s3_lsf_stderr}"
    return "${_s3_lsf_rc}"
}

_s3_create_stage_download_dir() {
    local _target_root="${1}"
    local -n _s3_dl_dir_out="${2}"

    local _host_tmp_dir="${TMPDIR:-/tmp}"
    local _min_host_tmp_bytes=$((4 * 1024 * 1024 * 1024))
    local _host_tmp_avail=""
    if [[ -d "${_host_tmp_dir}" && -w "${_host_tmp_dir}" ]]; then
        _host_tmp_avail="$(df --block-size=1 --output=avail -- \
            "${_host_tmp_dir}" 2> /dev/null | \
            awk 'NR == 2 {print $1}')" || _host_tmp_avail=""
    fi

    local _download_dir
    if [[ "${_host_tmp_avail}" =~ ^[0-9]+$ ]] && \
        (( 10#${_host_tmp_avail} >= _min_host_tmp_bytes )); then
        _download_dir="$(mktemp --directory --tmpdir="${_host_tmp_dir}")" \
            || return 1
    else
        local _tmp_dir="${_target_root}/var/tmp"
        create_directory "${_tmp_dir}" || return 1
        _download_dir="$(mktemp --directory --tmpdir="${_tmp_dir}")" \
            || return 1
    fi
    register_temp_path "${_download_dir}"
    chattr +C "${_download_dir}" 2> /dev/null || true
    _s3_dl_dir_out="${_download_dir}"
}

_s3_fetch_verified_stage_pointer() {
    local _download_dir="${1}"
    local _profile_slug="${2}"
    local _stage_filename="${3}"
    local _pointer_filename="${4}"
    local -n _s3_ptr_key_out="${5}"

    local _pointer_file="${_download_dir}/${_pointer_filename}"
    local _pointer_stderr="${_download_dir}/pointer.stderr"
    local _pointer_rc=0

    log_info "Fetching clearsigned stage pointer ${_pointer_filename}"
    s3_rclone cat ":s3:${S3_BUCKET_NAME}/${_pointer_filename}" \
        > "${_pointer_file}" 2> "${_pointer_stderr}" || _pointer_rc="${?}"
    if (( _pointer_rc != 0 )); then
        if [[ -s "${_pointer_stderr}" ]]; then
            cat "${_pointer_stderr}" >&2 || true
        fi
        log_error "Failed to fetch stage pointer ${_pointer_filename}" \
            "from S3 (exit code ${_pointer_rc})"
        return "${_pointer_rc}"
    fi

    local _verified_key=""
    local _verify_rc=0
    _verified_key="$(verify_clearsigned_text \
        "${SIGNING_PUBLIC_KEY_FILE}" < "${_pointer_file}")" \
        || _verify_rc="${?}"
    if (( _verify_rc != 0 )); then
        return "${_verify_rc}"
    fi

    _verified_key="${_verified_key//$'\r'/}"
    if [[ -z "${_verified_key}" || "${_verified_key}" == *$'\n'* ]]; then
        log_error "Invalid clearsigned stage pointer payload in" \
            "${_pointer_filename}"
        return 1
    fi
    if ! validate_relative_path "${_verified_key}" "stage archive key"; then
        return 1
    fi

    local _version_part="${_verified_key#stages/${_profile_slug}/}"
    _version_part="${_version_part%/${_stage_filename}}"
    if [[ "${_verified_key}" != \
        "stages/${_profile_slug}/"*"/${_stage_filename}" ]] \
        || ! validate_path_segment "${_version_part}" "stage version"; then
        log_error "Unexpected stage archive key in" \
            "${_pointer_filename}: ${_verified_key}"
        return 1
    fi

    _s3_ptr_key_out="${_verified_key}"
}

_s3_resolve_stage_archive_key() {
    local _download_dir="${1}"
    local _profile_slug="${2}"
    local _stage_filename="${3}"
    local _pointer_filename="${4}"
    local -n _s3_archive_key_out="${5}"

    log_info "Checking for clearsigned stage pointer ${_pointer_filename}"
    local _lsf_output=""
    local _lsf_rc=0
    _s3_rclone_lsf _lsf_output --files-only --max-depth 1 \
        ":s3:${S3_BUCKET_NAME}" || _lsf_rc="${?}"
    if (( _lsf_rc != 0 )); then
        log_error "Failed to list stage pointer ${_pointer_filename}" \
            "in S3 (exit code ${_lsf_rc})"
        return "${_lsf_rc}"
    fi

    local _pointer_exists=0
    local _entry=""
    while IFS= read -r _entry; do
        _entry="${_entry//$'\r'/}"
        if [[ "${_entry}" == "${_pointer_filename}" ]]; then
            _pointer_exists=1
            break
        fi
    done <<< "${_lsf_output}"

    if (( _pointer_exists == 1 )); then
        local _resolved_key=""
        _s3_fetch_verified_stage_pointer "${_download_dir}" \
            "${_profile_slug}" "${_stage_filename}" "${_pointer_filename}" \
            _resolved_key || return "${?}"
        _s3_archive_key_out="${_resolved_key}"
        return 0
    fi

    log_warn "Stage pointer ${_pointer_filename} not found;" \
        "falling back to legacy root archive ${_stage_filename}"
    _s3_archive_key_out="${_stage_filename}"
}

fetch_project_stage() {
    local target_root="${1}"
    local profile="${2}"
    local stage_type="${3}"

    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1

    log_info "Downloading and extracting Gentoo ${stage_type} to ${target_root}"

    create_directory "${target_root}" || return 1

    local profile_slug="${repo_profile//\//-}"
    local stage_filename="${stage_type}-${profile_slug}.tar.zst"
    local pointer_filename="${stage_type}-${profile_slug}.latest.asc"

    local download_dir=""
    _s3_create_stage_download_dir "${target_root}" download_dir || return 1

    local archive_key=""
    local exit_code=0
    _s3_resolve_stage_archive_key "${download_dir}" "${profile_slug}" \
        "${stage_filename}" "${pointer_filename}" archive_key \
        || exit_code="${?}"

    local sig_key=""
    local stage_file=""
    local sig_file=""
    if (( exit_code == 0 )); then
        sig_key="${archive_key}.sig"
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

    if force_remove "${download_dir}"; then
        unregister_temp_path "${download_dir}"
    elif (( exit_code == 0 )); then
        exit_code=1
    fi
    return "${exit_code}"
}
