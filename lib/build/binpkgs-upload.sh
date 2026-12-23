# === Binary Package S3 Upload ===

_binpkg_upload_pid=""

cancel_binary_packages_upload() {
    if [[ -n "${_binpkg_upload_pid}" ]]; then
        local upload_pid="${_binpkg_upload_pid}"
        _binpkg_upload_pid=""
        _terminate_background_worker "${upload_pid}"
    fi
}

# Inspects the OverlayFS upperdir for whiteout character devices (0,0), opaque
# directories (trusted.overlay.opaque / user.overlay.opaque), and regular files
# so upload_mounted_binary_packages can choose between skipping, delta copying,
# targeted delta deletion, or falling back to a full merged sync.
_inspect_binpkg_upperdir() {
    local upperdir="${1}"
    local lowerdir="${2:-}"
    local upload_list="${3:-}"
    local delete_list="${4:-}"
    local helper_script=""
    if [[ -n "${WORK_DIR:-}" ]]; then
        helper_script="${WORK_DIR}/lib/binpkg_upperdir.py"
    else
        helper_script="$(dirname "${BASH_SOURCE[0]}")/../binpkg_upperdir.py" \
            || return 1
    fi
    python3 "${helper_script}" "${upperdir}" "${lowerdir}" \
        "${upload_list}" "${delete_list}"
}

_upload_binpkg_sync() {
    local upperdir="${1}"
    local mergeddir="${2}"
    local remote="${3}"
    if [[ -z "${mergeddir}" || ! -d "${mergeddir}" ]]; then
        log_error "Host merged binpkg directory missing: ${mergeddir}"
        return 1
    fi
    log_info "Delta inspection fell back to full sync for" \
        "${upperdir}; syncing ${mergeddir}"
    # Sync the host merged OverlayFS mount so newly built packages are uploaded
    # and any packages removed or replaced in the upper layer are pruned on S3.
    s3_rclone sync --fast-list "${mergeddir}" "${remote}"
}

_upload_binpkg_delta_delete() {
    local upperdir="${1}"
    local remote="${2}"
    local upload_list="${3}"
    local delete_list="${4}"
    local exit_code=0

    log_info "Applying delta binary package changes from ${upperdir}"
    # Upload binary package archives before the Packages index, then delete
    # obsolete objects so clients never read broken entries.
    if [[ -s "${upload_list}" ]]; then
        s3_rclone copy --files-from-raw "${upload_list}" \
            --no-check-dest --no-traverse "${upperdir}" "${remote}" \
            || exit_code="${?}"
    fi
    if (( exit_code == 0 )) && [[ -f "${upperdir}/Packages" ]] \
        && ! grep --fixed-strings --line-regexp --quiet \
        "Packages" "${delete_list}"; then
        s3_rclone copy --no-check-dest --no-traverse \
            "${upperdir}/Packages" "${remote}" || exit_code="${?}"
    fi
    if (( exit_code == 0 )) && [[ -s "${delete_list}" ]]; then
        s3_rclone delete --files-from-raw "${delete_list}" \
            --no-traverse "${remote}" || exit_code="${?}"
    fi
    return "${exit_code}"
}

_upload_binpkg_copy_both() {
    local upperdir="${1}"
    local remote="${2}"
    local exit_code=0

    log_info "Uploading changed binary packages from ${upperdir}"
    # Upload binary package archives before the Packages index so an
    # interrupted upload does not publish broken index entries.
    s3_rclone copy --exclude "/Packages" --no-check-dest \
        --no-traverse "${upperdir}" "${remote}" || exit_code="${?}"
    if (( exit_code == 0 )); then
        s3_rclone copy --no-check-dest --no-traverse \
            "${upperdir}/Packages" "${remote}" || exit_code="${?}"
    fi
    return "${exit_code}"
}

upload_mounted_binary_packages() {
    local target_root="${1}"
    local profile="${2}"
    local host_binpkgs_base=""
    host_binpkgs_base="$(get_host_binpkgs_dir)" || return 1
    local upperdir="${3:-${host_binpkgs_base:+${host_binpkgs_base}/upper}}"
    local lowerdir="${4:-${host_binpkgs_base:+${host_binpkgs_base}/lower}}"
    local mergeddir="${5:-${host_binpkgs_base:+${host_binpkgs_base}/merged}}"

    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1

    local remote=":s3:${S3_BUCKET_NAME}/binpkgs/${repo_profile}"
    local upload_list delete_list
    upload_list="$(mktemp)" || return 1
    register_temp_path "${upload_list}"
    if ! delete_list="$(mktemp)"; then
        force_remove "${upload_list}" || true
        unregister_temp_path "${upload_list}"
        return 1
    fi
    register_temp_path "${delete_list}"

    local upload_mode
    if ! upload_mode="$(_inspect_binpkg_upperdir "${upperdir}" "${lowerdir}" \
        "${upload_list}" "${delete_list}")"; then
        force_remove "${upload_list}" || true
        unregister_temp_path "${upload_list}"
        force_remove "${delete_list}" || true
        unregister_temp_path "${delete_list}"
        return 1
    fi

    local exit_code=0
    case "${upload_mode}" in
        empty)
            log_info "No binary package changes in ${upperdir};" \
                "skipping upload"
            ;;
        sync)
            _upload_binpkg_sync "${upperdir}" "${mergeddir}" "${remote}" \
                || exit_code="${?}"
            ;;
        delta_delete)
            _upload_binpkg_delta_delete "${upperdir}" "${remote}" \
                "${upload_list}" "${delete_list}" || exit_code="${?}"
            ;;
        copy_both)
            _upload_binpkg_copy_both "${upperdir}" "${remote}" \
                || exit_code="${?}"
            ;;
        copy_files_only)
            log_info "Uploading changed binary packages from ${upperdir}"
            s3_rclone copy --no-check-dest --no-traverse \
                "${upperdir}" "${remote}" || exit_code="${?}"
            ;;
        copy_packages_only)
            log_info "Uploading updated Packages index from ${upperdir}"
            s3_rclone copy --no-check-dest --no-traverse \
                "${upperdir}/Packages" "${remote}" || exit_code="${?}"
            ;;
        *)
            log_error "Unexpected binpkg upload mode: ${upload_mode}"
            exit_code=1
            ;;
    esac

    force_remove "${upload_list}" || true
    unregister_temp_path "${upload_list}"
    force_remove "${delete_list}" || true
    unregister_temp_path "${delete_list}"
    return "${exit_code}"
}
