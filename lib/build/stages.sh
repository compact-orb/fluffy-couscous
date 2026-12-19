# === Stage Downloading and Extraction ===

fetch_seed_stage() {
    local output_dir="${1}"
    local architecture="${2}"
    local name="${3}"

    if [[ ! "${GENTOO_MIRROR_URL:-}" =~ ^https://[^[:space:]/]+[^[:space:]]*$ ]]; then
        log_error "GENTOO_MIRROR_URL must use https:// (got: ${GENTOO_MIRROR_URL:-<empty>})"
        return 1
    fi

    validate_path_segment "${architecture}" "seed architecture" || return 1
    validate_path_segment "${name}" "seed name" || return 1

    local mirror_url="${GENTOO_MIRROR_URL%/}"

    log_info "Downloading and extracting latest ${name} to ${output_dir}"

    create_directory "${output_dir}"

    local autobuild_url="${mirror_url}/releases/${architecture}"
    autobuild_url+="/autobuilds/latest-${name}.txt"

    local manifest
    manifest="$(curl --connect-timeout "15" --fail --max-time "60" \
        --proto "=https" --proto-redir "=https" --retry "4" \
        --retry-all-errors --retry-delay "2" --show-error --silent \
        --tlsv1.2 "${autobuild_url}")" || {
        log_error "Failed to fetch seed manifest from ${autobuild_url}"
        return 1
    }

    local decrypted_manifest
    decrypted_manifest="$(printf '%s\n' "${manifest}" |
        verify_clearsigned_text "${GENTOO_RELEASE_KEY_FILE}")" || {
        log_error \
            "Failed to verify seed manifest signature from ${autobuild_url}"
        return 1
    }

    local seed_path
    seed_path="$(printf '%s\n' "${decrypted_manifest}" |
        awk '!/^#/ && NF {print $1; exit}')"

    if [[ -z "${seed_path}" ]] ||
        [[ ! "${seed_path}" =~ ^[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)*$ ]] ||
        [[ "/${seed_path}/" == *"/../"* || "/${seed_path}/" == *"/./"* ]]; then
        log_error "Invalid seed path in manifest: ${seed_path:-<empty>}"
        return 1
    fi

    local latest_autobuild_path="${mirror_url}/releases/${architecture}"
    latest_autobuild_path+="/autobuilds/${seed_path}"

    local download_dir
    download_dir="$(mktemp --directory)"

    local seed_tarball
    seed_tarball="${download_dir}/$(basename -- "${seed_path}")"

    log_info "Downloading to ${seed_tarball} and ${seed_tarball}.asc"
    aria2c --check-certificate=true --connect-timeout="15" \
        --dir="${download_dir}" --file-allocation="none" \
        --max-concurrent-downloads="4" --max-connection-per-server="4" \
        --max-tries="5" --quiet --retry-wait="5" --timeout="60" \
        "${latest_autobuild_path}" "${latest_autobuild_path}.asc"

    verify_file "${seed_tarball}.asc" "${seed_tarball}" \
        "${GENTOO_RELEASE_KEY_FILE}"

    remove_file "${seed_tarball}.asc"

    log_info "Extracting ${seed_tarball} to ${output_dir}"
    tar_extract "${seed_tarball}" "${output_dir}"

    remove_file "${seed_tarball}"
    force_remove "${download_dir}"
}

has_resume_stage() {
    local profile="${1}"
    local resume_id="${2}"
    local stage_type="${3}"

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    local stage_prefix="${stage_type}-${repo_profile//\//-}"
    local image_filename="${stage_prefix}-resume-${resume_id}.img.tar.zst.gpg"

    local stderr_file
    stderr_file="$(mktemp)"
    local output=""
    local lsf_rc=0
    output="$(s3_rclone lsf \
        ":s3:${S3_BUCKET_NAME}/resumes/${image_filename}" \
        2> "${stderr_file}")" || lsf_rc="${?}"
    if (( lsf_rc != 0 )); then
        if _s3_rclone_is_not_found "${lsf_rc}"; then
            force_remove "${stderr_file}"
            return 1
        fi
        if [[ -s "${stderr_file}" ]]; then
            cat "${stderr_file}" >&2
        fi
        force_remove "${stderr_file}"
        log_error "Failed to check resume stage ${image_filename} in S3" \
            "(exit code ${lsf_rc})"
        return 2
    fi
    force_remove "${stderr_file}"
    [[ "${output//$'\r'/}" == "${image_filename}" ]]
}

package_sparse_image() {
    local source_image="${1}"
    local output_archive="${2}"

    local source_dir source_name
    source_dir="$(dirname "${source_image}")"
    source_name="$(basename "${source_image}")"

    tar --create \
        --directory="${source_dir}" \
        --file="${output_archive}" \
        --sparse \
        --use-compress-program="zstd --fast=1 --threads=0" \
        "${source_name}"
}

list_resume_objects() {
    local resume_id="${1}"

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local stderr_file
    stderr_file="$(mktemp)"
    local output=""
    local lsf_rc=0
    output="$(s3_rclone lsf --files-only \
        --include "*-resume-${resume_id}.img.tar.zst.gpg" \
        ":s3:${S3_BUCKET_NAME}/resumes/" 2> "${stderr_file}")" \
        || lsf_rc="${?}"
    if (( lsf_rc != 0 )); then
        if _s3_rclone_is_not_found "${lsf_rc}"; then
            force_remove "${stderr_file}"
            return 0
        fi
        if [[ -s "${stderr_file}" ]]; then
            cat "${stderr_file}" >&2
        fi
        force_remove "${stderr_file}"
        log_error "Failed to list resume objects for ${resume_id} in S3" \
            "(exit code ${lsf_rc})"
        return 2
    fi
    force_remove "${stderr_file}"
    if [[ -n "${output}" ]]; then
        printf '%s\n' "${output//$'\r'/}"
    fi
}

resolve_resume_stage() {
    local profile="${1}"
    local resume_id="${2}"
    shift 2

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1
    local profile_slug="${repo_profile//\//-}"

    local objects=""
    local list_rc=0
    objects="$(list_resume_objects "${resume_id}")" || list_rc="${?}"
    if (( list_rc != 0 )); then
        return "${list_rc}"
    fi

    local -A existing=()
    local filename
    while IFS= read -r filename; do
        if [[ -n "${filename}" ]]; then
            existing["${filename}"]=1
        fi
    done <<< "${objects}"

    local stage_type expected
    for stage_type in "${@}"; do
        expected="${stage_type}-${profile_slug}-resume-${resume_id}"
        expected+=".img.tar.zst.gpg"
        if [[ -v existing["${expected}"] ]]; then
            printf '%s\n' "${stage_type}"
            return 0
        fi
    done

    return 1
}

list_resumable_profiles() {
    local resume_id="${1}"
    local stage_type="${2:-stage3}"
    shift 2 2> /dev/null || shift 1

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local objects=""
    local list_rc=0
    objects="$(list_resume_objects "${resume_id}")" || list_rc="${?}"
    if (( list_rc != 0 )); then
        return "${list_rc}"
    fi

    local -A existing=()
    local filename
    while IFS= read -r filename; do
        if [[ -n "${filename}" ]]; then
            existing["${filename}"]=1
        fi
    done <<< "${objects}"

    local profile parsed_profile repo_profile profile_slug expected
    for profile in "${@}"; do
        parsed_profile="$(parse_profile "${profile}")" || return 1
        IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
        profile_slug="${repo_profile//\//-}"
        expected="${stage_type}-${profile_slug}-resume-${resume_id}"
        expected+=".img.tar.zst.gpg"
        if [[ -v existing["${expected}"] ]]; then
            printf '%s\n' "${profile}"
        fi
    done
}

# === Stage Uploading ===

_prune_old_stage_versions() {
    local profile_slug="${1}"
    local stage_filename="${2}"
    local current_version="${3}"
    local keep_count="${STAGE_VERSION_RETENTION:-2}"

    if (( keep_count < 2 )); then
        keep_count=2
    fi

    local remote_profile_dir=":s3:${S3_BUCKET_NAME}/stages/${profile_slug}/"
    local stderr_file
    stderr_file="$(mktemp)"
    local raw_versions=""
    local lsf_rc=0
    raw_versions="$(s3_rclone lsf --dirs-only "${remote_profile_dir}" \
        2> "${stderr_file}")" || lsf_rc="${?}"
    if (( lsf_rc != 0 )); then
        if ! _s3_rclone_is_not_found "${lsf_rc}"; then
            if [[ -s "${stderr_file}" ]]; then
                cat "${stderr_file}" >&2
            fi
            log_warn "Failed to list old stage versions under" \
                "${remote_profile_dir} (exit code ${lsf_rc})"
        fi
        force_remove "${stderr_file}"
        return 0
    fi
    force_remove "${stderr_file}"

    local -a versions=()
    local entry
    while IFS= read -r entry; do
        entry="${entry//$'\r'/}"
        entry="${entry%/}"
        if [[ -z "${entry}" ]]; then
            continue
        fi
        if validate_path_segment "${entry}" "stage version" 2> /dev/null; then
            versions+=("${entry}")
        fi
    done < <(printf '%s\n' "${raw_versions}" | LC_ALL=C sort)

    local total="${#versions[@]}"
    if (( total <= keep_count )); then
        return 0
    fi

    local prune_end=$((total - keep_count))
    local -a prune_files=()
    local idx version_dir
    for (( idx = 0; idx < prune_end; idx++ )); do
        version_dir="${versions[idx]}"
        if [[ "${version_dir}" == "${current_version}" ]]; then
            continue
        fi
        prune_files+=(
            "${version_dir}/${stage_filename}"
            "${version_dir}/${stage_filename}.sig"
        )
    done

    if (( ${#prune_files[@]} == 0 )); then
        return 0
    fi

    if ! s3_rclone_delete_files "${remote_profile_dir}" \
        "${prune_files[@]}"; then
        log_warn "Failed to prune old stage versions under" \
            "${remote_profile_dir}"
    fi
}

_cleanup_failed_stage_publish() {
    local remote_version_dir="${1}"
    local archive_dir="${2}"
    shift 2

    if ! s3_rclone_delete_files "${remote_version_dir}/" "${@}"; then
        log_warn "Failed to remove partial stage objects under" \
            "${remote_version_dir}"
    fi
    force_remove "${archive_dir}"
}

_publish_stage_pointer() {
    local archive_dir="${1}"
    local remote_version_dir="${2}"
    local stage_filename="${3}"
    local sig_filename="${4}"
    local pointer_filename="${5}"
    local archive_key="${6}"
    local pointer_file="${archive_dir}/${pointer_filename}"

    log_info "Signing stage pointer ${pointer_filename} -> ${archive_key}"
    if ! printf '%s\n' "${archive_key}" | clearsign_text "${pointer_file}"; then
        _cleanup_failed_stage_publish "${remote_version_dir}" \
            "${archive_dir}" "${stage_filename}" "${sig_filename}"
        return 1
    fi

    log_info "Publishing clearsigned stage pointer ${pointer_filename}"
    if ! s3_rclone_copy_files "${archive_dir}" ":s3:${S3_BUCKET_NAME}" \
        "${pointer_filename}"; then
        _cleanup_failed_stage_publish "${remote_version_dir}" \
            "${archive_dir}" "${stage_filename}" "${sig_filename}"
        return 1
    fi
}

publish_stage_archive() {
    local target_root="${1}"
    local profile="${2}"
    local stage_type="${3}"

    local parsed_profile repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    log_info "Uploading Gentoo ${stage_type} from ${target_root}"

    import_signing_key

    local profile_slug="${repo_profile//\//-}"
    local stage_filename="${stage_type}-${profile_slug}.tar.zst"
    local sig_filename="${stage_filename}.sig"
    local pointer_filename="${stage_type}-${profile_slug}.latest.asc"
    local version
    version="$(printf '%s-%05d-%05d' \
        "$(date --utc +%Y%m%dT%H%M%SZ)" "$$" "${RANDOM}")"
    local version_prefix="stages/${profile_slug}/${version}"
    local archive_key="${version_prefix}/${stage_filename}"
    local remote_version_dir=":s3:${S3_BUCKET_NAME}/${version_prefix}"

    local archive_dir
    archive_dir="$(mktemp --directory)"
    local sig_file="${archive_dir}/${sig_filename}"
    local pointer_file="${archive_dir}/${pointer_filename}"
    local sign_fifo="${archive_dir}/sign.fifo"

    log_info "Streaming stage archive ${archive_key} to S3"
    if ! mkfifo --mode=0600 "${sign_fifo}"; then
        force_remove "${archive_dir}"
        return 1
    fi

    sign_file - "${sig_file}" < "${sign_fifo}" &
    local sign_pid="${!}"

    local -a pipe_status=()
    # Strip signing keys, Secure Boot keys, kernel/boot artifacts, and runtime
    # caches so the published stage archive is clean and redistributable.
    if tar_create - "${target_root}" \
        --exclude=".${PORTAGE_GPG_DIR}" \
        --exclude=".${PORTAGE_SECUREBOOT_DIR}" \
        --exclude="./.criu" \
        --exclude="./.oldroot" \
        --exclude="./boot/*" \
        --exclude="./etc/kernel" \
        --exclude="./etc/machine-id" \
        --exclude="./etc/resolv.conf" \
        --exclude="./root/*" \
        --exclude="./tmp/*" \
        --exclude="./var/cache/*" \
        --exclude="./var/db/repos/*" \
        --exclude="./var/lib/systemd/catalog/database" \
        --exclude="./var/log/*" \
        --exclude="./var/tmp/*" \
        "." \
        | tee "${sign_fifo}" \
        | s3_rclone rcat ":s3:${S3_BUCKET_NAME}/${archive_key}"; then
        pipe_status=("${PIPESTATUS[@]}")
    else
        pipe_status=("${PIPESTATUS[@]}")
    fi

    local pipeline_failed=0
    local rc
    for rc in "${pipe_status[@]}"; do
        if (( rc != 0 )); then
            pipeline_failed=1
            break
        fi
    done

    # Unblock background sign_file if tee failed before opening the FIFO.
    if (( pipeline_failed != 0 )); then
        kill "${sign_pid}" 2> /dev/null || true
    fi

    local sign_rc=0
    wait "${sign_pid}" || sign_rc="${?}"

    if (( pipeline_failed != 0 || sign_rc != 0 )); then
        if ! s3_rclone_delete_files "${remote_version_dir}/" \
            "${stage_filename}"; then
            log_warn "Failed to remove partial stage archive" \
                "${archive_key} from S3"
        fi
        force_remove "${sign_fifo}"
        force_remove "${sig_file}"
        force_remove "${archive_dir}"
        return 1
    fi
    force_remove "${sign_fifo}"

    log_info "Uploading stage signature ${version_prefix}/${sig_filename}"
    if ! s3_rclone_copy_files "${archive_dir}" "${remote_version_dir}" \
        "${sig_filename}"; then
        _cleanup_failed_stage_publish "${remote_version_dir}" \
            "${archive_dir}" "${stage_filename}" "${sig_filename}"
        return 1
    fi

    _publish_stage_pointer "${archive_dir}" "${remote_version_dir}" \
        "${stage_filename}" "${sig_filename}" "${pointer_filename}" \
        "${archive_key}" || return 1

    force_remove "${sig_file}"
    force_remove "${pointer_file}"
    force_remove "${archive_dir}"

    _prune_old_stage_versions "${profile_slug}" "${stage_filename}" "${version}"
}

_quiesce_btrfs_for_snapshot() {
    local target_root="${1}"

    # Unmount tmpfs key directories and remove mountpoints before
    # snapshotting /btrfs.img.
    unmount_signing_keys
    chroot_remove "${target_root}" "${target_root}${PORTAGE_GPG_DIR}" \
        || return 1
    chroot_remove "${target_root}" "${target_root}${PORTAGE_SECUREBOOT_DIR}" \
        || return 1

    if ! btrfs filesystem sync /mnt/btrfs; then
        log_error "Failed to sync /mnt/btrfs before snapshotting"
        return 1
    fi
    if ! fstrim /mnt/btrfs; then
        log_warn "fstrim /mnt/btrfs failed; continuing with snapshot"
    fi
    sync
    if ! mount --options "remount,ro" /mnt/btrfs; then
        log_error "Failed to remount /mnt/btrfs read-only before snapshotting"
        return 1
    fi
}

publish_resume_stage() {
    local target_root="${1}"
    local profile="${2}"
    local resume_id="${3}"
    local stage_type="${4}"

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    if [[ -z "${RESUME_ENCRYPTION_KEY:-}" ]]; then
        log_error "RESUME_ENCRYPTION_KEY is not set or empty"
        return 1
    fi

    log_info "Uploading ${stage_type} resume filesystem image for ${profile}"

    import_signing_key

    local stage_prefix="${stage_type}-${repo_profile//\//-}"
    local encrypted_filename="${stage_prefix}-resume-${resume_id}"
    encrypted_filename+=".img.tar.zst.gpg"
    local sig_filename="${encrypted_filename}.sig"
    local remote_resumes=":s3:${S3_BUCKET_NAME}/resumes"
    local remote_object="${remote_resumes}/${encrypted_filename}"

    _quiesce_btrfs_for_snapshot "${target_root}" || return 1

    local archive_dir
    archive_dir="$(mktemp --directory)"
    local sig_file="${archive_dir}/${sig_filename}"
    local sign_fifo="${archive_dir}/sign.fifo"

    log_info "Streaming resume filesystem image to ${remote_object}"
    if ! mkfifo --mode=0600 "${sign_fifo}"; then
        force_remove "${archive_dir}"
        return 1
    fi

    sign_file - "${sig_file}" < "${sign_fifo}" &
    local sign_pid="${!}"

    local -a pipe_status=()
    if package_sparse_image /btrfs.img - \
        | encrypt_resume_file - - \
        | tee "${sign_fifo}" \
        | s3_rclone rcat "${remote_object}"; then
        pipe_status=("${PIPESTATUS[@]}")
    else
        pipe_status=("${PIPESTATUS[@]}")
    fi

    local pipeline_failed=0
    local rc
    for rc in "${pipe_status[@]}"; do
        if (( rc != 0 )); then
            pipeline_failed=1
            break
        fi
    done

    # Unblock background sign_file if tee failed before opening the FIFO.
    if (( pipeline_failed != 0 )); then
        kill "${sign_pid}" 2> /dev/null || true
    fi

    local sign_rc=0
    wait "${sign_pid}" || sign_rc="${?}"

    if (( pipeline_failed != 0 || sign_rc != 0 )); then
        if ! s3_rclone_delete_files "${remote_resumes}/" \
            "${encrypted_filename}"; then
            log_warn "Failed to remove partial resume object" \
                "${encrypted_filename} from ${remote_resumes}"
        fi
        force_remove "${sign_fifo}"
        force_remove "${sig_file}"
        force_remove "${archive_dir}"
        return 1
    fi
    force_remove "${sign_fifo}"

    log_info "Uploading resume signature ${sig_file}"
    if ! s3_rclone_copy_files "${archive_dir}" \
        "${remote_resumes}" "${sig_filename}"; then
        if ! s3_rclone_delete_files "${remote_resumes}/" \
            "${encrypted_filename}"; then
            log_warn "Failed to remove orphaned resume object" \
                "${encrypted_filename} from ${remote_resumes}"
        fi
        force_remove "${sig_file}"
        force_remove "${archive_dir}"
        return 1
    fi

    if [[ -n "${RESUME_STAGE_FILE:-}" ]]; then
        mkdir --parents "$(dirname "${RESUME_STAGE_FILE}")"
        printf '%s\n' "${stage_type}" > "${RESUME_STAGE_FILE}"
    fi

    force_remove "${sig_file}"
    force_remove "${archive_dir}"
}

finalize_target_image() {
    local target_root="${1}"
    local mounts_array_name="${2}"
    local loop_dev="${3:-}"

    log_info "Finalizing target image at ${target_root}"
    fstrim "${target_root}" 2> /dev/null || true
    btrfs filesystem sync "${target_root}" 2> /dev/null || true
    sync
    managed_unmount_all "${mounts_array_name}" || return "${?}"
    if [[ -n "${loop_dev}" ]]; then
        managed_losetup detach "${loop_dev}" || return "${?}"
    fi
}

clear_resume_stage() {
    local profile="${1}"
    local resume_id="${2}"
    shift 2

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    if (( $# == 0 )); then
        return 0
    fi

    local -a target_files=()
    local stage_type stage_prefix image_filename
    for stage_type in "${@}"; do
        log_info \
            "Removing ${stage_type} snapshot for ${profile} (${resume_id})"
        stage_prefix="${stage_type}-${repo_profile//\//-}"
        image_filename="${stage_prefix}-resume-${resume_id}.img.tar.zst.gpg"
        target_files+=("${image_filename}" "${image_filename}.sig")
    done

    if ! s3_rclone_delete_files ":s3:${S3_BUCKET_NAME}/resumes/" \
        "${target_files[@]}"; then
        log_error "Failed to delete resume snapshot(s) for ${profile}" \
            "(${resume_id})"
        return 1
    fi
}
