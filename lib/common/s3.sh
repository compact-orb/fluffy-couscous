# === S3 Stage Archives ===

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
    register_temp_path "${files_list}"
    printf '%s\n' "${@}" > "${files_list}"

    local exit_code=0
    s3_rclone copy --files-from-raw "${files_list}" --no-traverse \
        "${src}" "${dst}" || exit_code="${?}"
    force_remove "${files_list}"
    unregister_temp_path "${files_list}"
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
    register_temp_path "${files_list}"
    printf '%s\n' "${@}" > "${files_list}"

    local exit_code=0
    s3_rclone delete --files-from-raw "${files_list}" --no-traverse \
        "${remote_dir}" || exit_code="${?}"
    force_remove "${files_list}"
    unregister_temp_path "${files_list}"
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

    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1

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
    register_temp_path "${download_dir}"
    chattr +C "${download_dir}" 2> /dev/null || true

    local pointer_file="${download_dir}/${pointer_filename}"
    local pointer_stderr="${download_dir}/pointer.stderr"
    local archive_key=""
    local sig_key=""
    local exit_code=0
    local lsf_output=""
    local lsf_rc=0
    local pointer_exists=0

    log_info "Checking for clearsigned stage pointer ${pointer_filename}"
    lsf_output="$(s3_rclone lsf --files-only --max-depth 1 \
        ":s3:${S3_BUCKET_NAME}" 2> "${pointer_stderr}")" || lsf_rc="${?}"

    if (( lsf_rc == 0 )); then
        local entry=""
        while IFS= read -r entry; do
            entry="${entry//$'\r'/}"
            if [[ "${entry}" == "${pointer_filename}" ]]; then
                pointer_exists=1
                break
            fi
        done <<< "${lsf_output}"
    elif ! _s3_rclone_is_not_found "${lsf_rc}"; then
        if [[ -s "${pointer_stderr}" ]]; then
            cat "${pointer_stderr}" >&2
        fi
        log_error "Failed to list stage pointer ${pointer_filename}" \
            "in S3 (exit code ${lsf_rc})"
        exit_code="${lsf_rc}"
    fi

    if (( exit_code == 0 && pointer_exists == 1 )); then
        local pointer_rc=0
        log_info "Fetching clearsigned stage pointer ${pointer_filename}"
        s3_rclone cat ":s3:${S3_BUCKET_NAME}/${pointer_filename}" \
            > "${pointer_file}" 2> "${pointer_stderr}" || pointer_rc="${?}"

        if (( pointer_rc != 0 )); then
            if [[ -s "${pointer_stderr}" ]]; then
                cat "${pointer_stderr}" >&2
            fi
            log_error "Failed to fetch stage pointer ${pointer_filename}" \
                "from S3 (exit code ${pointer_rc})"
            exit_code="${pointer_rc}"
        else
            local verified_key=""
            verified_key="$(verify_clearsigned_text \
                "${SIGNING_PUBLIC_KEY_FILE}" < "${pointer_file}")" \
                || exit_code="${?}"
            if (( exit_code == 0 )); then
                verified_key="${verified_key//$'\r'/}"
                local version_part=""
                if [[ -z "${verified_key}" \
                    || "${verified_key}" == *$'\n'* ]]; then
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
        fi
    elif (( exit_code == 0 )); then
        log_warn "Stage pointer ${pointer_filename} not found;" \
            "falling back to legacy root archive ${stage_filename}"
        archive_key="${stage_filename}"
        sig_key="${sig_filename}"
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
    unregister_temp_path "${download_dir}"
    return "${exit_code}"
}
