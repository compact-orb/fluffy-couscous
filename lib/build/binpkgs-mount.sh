# === Binary Package Caching Mount ===

_active_binpkg_mounts=()
_active_binpkg_chroot_mounts=()
_binpkg_mount_profile=""
_binpkg_mount_pid=""
_binpkg_refresh_pid=""
_binpkg_refresh_job_id=""
_host_binpkgs_dir=""

get_host_binpkgs_dir() {
    if [[ -n "${_host_binpkgs_dir}" ]]; then
        printf "%s\n" "${_host_binpkgs_dir}"
    elif [[ -n "${BINPKGS_HOST_DIR:-}" ]]; then
        printf "%s\n" "${BINPKGS_HOST_DIR%/}"
    fi
}

_validate_binpkg_mount_pid() {
    local raw_pid="${1}"
    validate_non_negative_integer "${raw_pid}" "rclone mount PID" || return 1
    if (( 10#${raw_pid} <= 0 )); then
        log_error "Invalid rclone mount PID: ${raw_pid}"
        return 1
    fi
    printf '%s\n' "$(( 10#${raw_pid} ))"
}

_terminate_binpkg_mount_process() {
    local mount_pid="${_binpkg_mount_pid}"
    _binpkg_mount_pid=""
    if [[ -z "${mount_pid}" ]]; then
        return 0
    fi
    if ! kill -0 "${mount_pid}" 2> /dev/null; then
        wait "${mount_pid}" 2> /dev/null || true
        return 0
    fi
    local -a target_pids=("${mount_pid}")
    _collect_process_children "${mount_pid}" target_pids || true
    log_warn "Terminating wedged rclone mount process (PID ${mount_pid})"
    _signal_pids TERM "${target_pids[@]}" || true
    if ! _wait_for_pids_exit 20 0.1 "${target_pids[@]}"; then
        _signal_pids KILL "${target_pids[@]}" || true
    fi
    wait "${mount_pid}" 2> /dev/null || true
}

cleanup_binary_packages_dir() {
    local rc=0
    if (( ${#_active_binpkg_mounts[@]} > 0 )) \
        && [[ -n "${_binpkg_mount_pid}" ]]; then
        _terminate_binpkg_mount_process || true
        managed_unmount_all "_active_binpkg_mounts" || true
    fi
    if (( ${#_active_binpkg_mounts[@]} == 0 )) \
        && (( ${#_active_binpkg_chroot_mounts[@]} == 0 )); then
        _binpkg_mount_profile=""
        _binpkg_mount_pid=""
        if [[ -n "${_host_binpkgs_dir}" ]]; then
            if ! force_remove "${_host_binpkgs_dir}"; then
                log_warn "Failed to remove binary packages directory" \
                    "${_host_binpkgs_dir}"
                rc=1
            fi
            _host_binpkgs_dir=""
        fi
    fi
    return "${rc}"
}

_adopt_prewarmed_binpkg_mount() {
    local profile="${1}" lowerdir="${2}" job_id_file="${3}" pid_file="${4:-}"

    log_info "Adopting pre-warmed binary packages mount at ${lowerdir}"
    local already_tracked=0 existing_mount
    for existing_mount in "${_active_binpkg_mounts[@]}"; do
        if [[ "${existing_mount}" == "${lowerdir}" ]]; then
            already_tracked=1
            break
        fi
    done
    if (( already_tracked == 0 )); then
        _active_binpkg_mounts+=("${lowerdir}")
        register_mount_array "_active_binpkg_mounts"
    fi
    _binpkg_mount_profile="${profile}"
    _binpkg_mount_pid=""
    _binpkg_refresh_pid=""
    _binpkg_refresh_job_id=""
    if [[ -n "${pid_file}" && -s "${pid_file}" ]]; then
        local raw_pid parsed_pid
        raw_pid="$(tr --delete '[:space:]' < "${pid_file}")" || return 1
        force_remove "${pid_file}" || return 1
        parsed_pid="$(_validate_binpkg_mount_pid "${raw_pid}")" || return 1
        _binpkg_mount_pid="${parsed_pid}"
    fi
    if [[ -s "${job_id_file}" ]]; then
        local job_id
        job_id="$(tr --delete '[:space:]' < "${job_id_file}")" || return 1
        force_remove "${job_id_file}" || return 1
        validate_non_negative_integer "${job_id}" \
            "rclone rc job ID" || return 1
        _binpkg_refresh_job_id="${job_id}"
    fi
}

_binpkg_rclone_mount() {
    local repo_profile="${1}" rc_sock="${2}" lowerdir="${3}"
    shift 3
    local -a mount_args=(
        --attr-timeout "24h" --buffer-size "64M"
        --dir-cache-time "24h" --poll-interval "0"
        --rc --rc-addr "unix://${rc_sock}" --rc-no-auth --read-only
        --vfs-cache-max-age "24h" --vfs-cache-mode "full"
        --vfs-read-ahead "128M"
    )
    s3_rclone mount "${mount_args[@]}" "${@}" \
        ":s3:${S3_BUCKET_NAME}/binpkgs/${repo_profile}" "${lowerdir}"
}

_binpkg_start_vfs_refresh() {
    local rc_sock="${1}" async_mode="${2:-0}"
    if (( async_mode == 1 )); then
        sudo rclone rc --unix-socket "${rc_sock}" \
            "vfs/refresh" "recursive=true" "_async=true"
    else
        rclone rc --no-output --unix-socket "${rc_sock}" \
            "vfs/refresh" "recursive=true"
    fi
}

# Pre-warms a root-owned daemon rclone mount and async vfs/refresh under a
# caller-created host directory so resume restoration overlaps with S3 listing.
prewarm_binary_packages_mount() {
    local repo_profile="${1}" binpkgs_dir="${2}"
    local lowerdir="${binpkgs_dir}/lower" rc_sock="${binpkgs_dir}/rc.sock"
    local mount_log="${binpkgs_dir}/rclone-mount.log"
    local pid_file="${binpkgs_dir}/rclone-mount.pid"
    local job_file="${binpkgs_dir}/vfs-refresh.jobid"
    sudo mkdir --parents "${lowerdir}"

    log_info "Pre-warming binary packages mount at ${lowerdir}"
    if ! sudo --preserve-env=S3_SECRET_ACCESS_KEY \
        bash -euo pipefail -c '
            source "${1}/lib/common.sh"
            source "${1}/lib/build/binpkgs-mount.sh"
            _binpkg_rclone_mount "${2}" "${3}" "${5}" \
                --daemon --daemon-timeout "30s" --log-file "${4}" \
                --rc-job-expire-duration "1h"
        ' _ "${WORK_DIR}" "${repo_profile}" "${rc_sock}" "${mount_log}" \
        "${lowerdir}"; then
        if sudo test -s "${mount_log}"; then
            log_warn "rclone mount output:"
            sudo tail --lines=50 "${mount_log}" >&2 || true
        fi
        return 1
    fi

    local json_val raw_pid mount_pid refresh_job_id
    json_val="$(sudo rclone rc --unix-socket "${rc_sock}" "core/pid")"
    raw_pid="$(python3 -c \
        'import json, sys; print(json.load(sys.stdin)["pid"])' \
        <<< "${json_val}")"
    mount_pid="$(_validate_binpkg_mount_pid "${raw_pid}")" || return 1
    printf '%s\n' "${mount_pid}" | sudo tee "${pid_file}" > /dev/null

    json_val="$(_binpkg_start_vfs_refresh "${rc_sock}" 1)"
    refresh_job_id="$(python3 -c \
        'import json, sys; print(json.load(sys.stdin)["jobid"])' \
        <<< "${json_val}")"
    validate_non_negative_integer "${refresh_job_id}" \
        "rclone rc job ID" || return 1
    printf '%s\n' "${refresh_job_id}" | sudo tee "${job_file}" > /dev/null
}

_ensure_host_binpkgs_dir() {
    if [[ -n "${_host_binpkgs_dir}" ]]; then
        create_directory "${_host_binpkgs_dir}" || return 1
        return 0
    fi
    if [[ -n "${BINPKGS_HOST_DIR:-}" ]]; then
        local custom_base="${BINPKGS_HOST_DIR%/}"
        if [[ -z "${custom_base}" || "${custom_base}" != /* ]]; then
            log_error "Invalid BINPKGS_HOST_DIR: ${BINPKGS_HOST_DIR}"
            return 1
        fi
        _host_binpkgs_dir="${custom_base}"
        create_directory "${_host_binpkgs_dir}" || return 1
    else
        # lint: allow-untracked-mktemp (cleanup_binary_packages_dir)
        _host_binpkgs_dir="$(mktemp --directory \
            --tmpdir="/tmp" "fluffy-binpkgs.XXXXXX")" || return 1
    fi
}

_wait_for_binpkg_fuse_mount() {
    local lowerdir="${1}" mount_pid="${2}" mount_log="${3}" proc_mounts="${4}"
    local timeout="${_BINPKG_MOUNT_TIMEOUT_TICKS:-300}"
    local mount_exited=0
    while [[ "$(<"${proc_mounts}")" != *" ${lowerdir} "* ]]; do
        if ! kill -0 "${mount_pid}" 2> /dev/null; then
            mount_exited=1
            break
        fi
        (( timeout > 0 )) || break
        sleep 0.1
        ((timeout--))
    done
    if [[ "$(<"${proc_mounts}")" == *" ${lowerdir} "* ]]; then
        return 0
    fi
    local mount_rc=0
    if (( mount_exited == 1 )); then
        wait "${mount_pid}" || mount_rc="${?}"
    else
        kill "${mount_pid}" 2> /dev/null || true
        wait "${mount_pid}" 2> /dev/null || true
    fi
    if [[ -s "${mount_log}" ]]; then
        log_warn "rclone mount output:"
        tail --lines=50 "${mount_log}" >&2 || true
    fi
    if (( mount_exited == 1 )); then
        log_error "rclone mount exited prematurely (exit code ${mount_rc})"
    else
        log_error "Timed out waiting for rclone mount"
    fi
    return 1
}

# Mounts the remote S3 binary package directory read-only via rclone and starts
# an asynchronous vfs/refresh warmup so metadata pre-loading overlaps with
# stage extraction and ebuild repository cloning.
start_binary_packages_mount() {
    local profile="${1}"
    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1

    if (( ${#_active_binpkg_mounts[@]} > 0 )) \
        && [[ -n "${_binpkg_mount_profile}" ]]; then
        if [[ "${_binpkg_mount_profile}" == "${profile}" ]]; then
            log_debug "Binary packages mount already active for ${profile}"
            return 0
        fi
        log_error "Binary packages mount is already active for" \
            "${_binpkg_mount_profile}; cannot mount ${profile}"
        return 1
    fi

    _ensure_host_binpkgs_dir || return 1
    local b="${_host_binpkgs_dir}"
    local lowerdir="${b}/lower" rc_sock="${b}/rc.sock"
    local mount_log="${b}/rclone-mount.log" pid_file="${b}/rclone-mount.pid"
    local job_id_file="${b}/vfs-refresh.jobid"
    local proc_mounts="${_PROC_MOUNTS_FILE:-/proc/mounts}"
    create_directory "${lowerdir}" || return 1
    create_nocow_directory "${b}/upper" || return 1
    create_nocow_directory "${b}/work" || return 1
    create_directory "${b}/merged" || return 1

    if [[ "$(<"${proc_mounts}")" == *" ${lowerdir} "* ]]; then
        _adopt_prewarmed_binpkg_mount \
            "${profile}" "${lowerdir}" "${job_id_file}" "${pid_file}" \
            || return "${?}"
        return 0
    fi

    force_remove "${rc_sock}" || return 1
    force_remove "${mount_log}" || return 1
    force_remove "${pid_file}" || return 1
    log_info "Mounting ${lowerdir}"
    _binpkg_rclone_mount "${repo_profile}" "${rc_sock}" "${lowerdir}" \
        > "${mount_log}" 2>&1 &
    local mount_pid="${!}"
    _wait_for_binpkg_fuse_mount \
        "${lowerdir}" "${mount_pid}" "${mount_log}" "${proc_mounts}" || return 1

    _active_binpkg_mounts+=("${lowerdir}")
    register_mount_array "_active_binpkg_mounts"
    _binpkg_mount_profile="${profile}"
    _binpkg_mount_pid="${mount_pid}"

    log_info "Pre-loading metadata for ${lowerdir}"
    _binpkg_start_vfs_refresh "${rc_sock}" 0 &
    _binpkg_refresh_pid="${!}"
}

_wait_for_binpkg_refresh_job() {
    local rc_sock="${1}" job_id="${2}"
    local poll_interval="${_BINPKG_REFRESH_POLL_INTERVAL:-0.2}"
    local timeout_seconds="${BINPKG_REFRESH_TIMEOUT_SECONDS:-300}"
    validate_non_negative_integer "${timeout_seconds}" \
        "binary packages refresh timeout" || return 1
    local deadline=$(( SECONDS + timeout_seconds ))

    log_info "Waiting for pre-warmed binary packages refresh job ${job_id}"
    local status_json="" status_state=""
    local parse_py='import json, sys; d = json.load(sys.stdin); '
    parse_py+='e = d.get("error", ""); print("running" if not d.get("finished")'
    parse_py+=' else ("ok" if d.get("success") else f"error:{e}"))'
    while true; do
        if ! status_json="$(rclone rc --unix-socket "${rc_sock}" \
            "job/status" "jobid=${job_id}")"; then
            log_error "Failed to query binary packages refresh job ${job_id}"
            return 1
        fi
        status_state="$(python3 -c "${parse_py}" <<< "${status_json}")" || {
            log_error "Invalid JSON from rclone job/status for job ${job_id}"
            return 1
        }
        case "${status_state}" in
            ok) return 0 ;;
            running)
                if (( SECONDS >= deadline )); then
                    log_error "Timed out waiting for binary packages refresh" \
                        "job ${job_id} after ${timeout_seconds}s"
                    rclone rc --no-output --unix-socket "${rc_sock}" \
                        "job/stop" "jobid=${job_id}" > /dev/null 2>&1 || true
                    return 1
                fi
                sleep "${poll_interval}"
                ;;
            error:*)
                log_error \
                    "Binary packages refresh failed: ${status_state#error:}"
                return 1
                ;;
        esac
    done
}

_wait_for_binpkg_refresh_pid() {
    local refresh_pid="${1}"
    local poll_interval="${_BINPKG_REFRESH_POLL_INTERVAL:-0.2}"
    local timeout_seconds="${BINPKG_REFRESH_TIMEOUT_SECONDS:-300}"
    validate_non_negative_integer "${timeout_seconds}" \
        "binary packages refresh timeout" || return 1
    local deadline=$(( SECONDS + timeout_seconds ))
    while _is_process_alive "${refresh_pid}"; do
        if (( SECONDS >= deadline )); then
            log_error "Timed out waiting for binary packages refresh" \
                "(PID ${refresh_pid}) after ${timeout_seconds}s"
            _terminate_background_worker "${refresh_pid}" || true
            return 1
        fi
        sleep "${poll_interval}"
    done
    if ! wait "${refresh_pid}"; then
        log_error "Failed to pre-load metadata for binary packages"
        return 1
    fi
}

finish_binary_packages_mount() {
    local target_root="${1}"
    local binpkgs_dir="${target_root}/var/cache/binpkgs"

    if [[ -n "${_binpkg_refresh_pid}" ]]; then
        local refresh_pid="${_binpkg_refresh_pid}"
        _binpkg_refresh_pid=""
        _wait_for_binpkg_refresh_pid "${refresh_pid}" || return 1
    fi

    local host_binpkgs_base
    host_binpkgs_base="$(get_host_binpkgs_dir)" || return 1
    if [[ -n "${_binpkg_refresh_job_id}" ]]; then
        local job_id="${_binpkg_refresh_job_id}"
        _binpkg_refresh_job_id=""
        if [[ -z "${host_binpkgs_base}" ]]; then
            log_error "Host binary package directory is not initialized"
            return 1
        fi
        _wait_for_binpkg_refresh_job \
            "${host_binpkgs_base}/rc.sock" "${job_id}" || return 1
    fi

    log_info "Mounting binary packages for ${target_root}"
    chroot_create_directory "${target_root}" "${binpkgs_dir}" || return 1
    if [[ -z "${host_binpkgs_base}" ]]; then
        log_error "Host binary package directory is not initialized"
        return 1
    fi

    local b="${host_binpkgs_base}"
    local mergeddir="${b}/merged"
    create_directory "${mergeddir}" || return 1
    managed_mount "_active_binpkg_mounts" --options \
        "lowerdir=${b}/lower,upperdir=${b}/upper,workdir=${b}/work" \
        --types "overlay" "overlay" "${mergeddir}" || return 1
    chroot_managed_mount "${target_root}" "_active_binpkg_chroot_mounts" \
        --bind "${mergeddir}" "${binpkgs_dir}"
}

cancel_binary_packages_mount() {
    if [[ -n "${_binpkg_refresh_pid}" ]]; then
        local refresh_pid="${_binpkg_refresh_pid}"
        _binpkg_refresh_pid=""
        _terminate_background_worker "${refresh_pid}" || true
    fi
    if [[ -n "${_binpkg_refresh_job_id}" ]]; then
        local job_id="${_binpkg_refresh_job_id}"
        _binpkg_refresh_job_id=""
        local host_binpkgs_base
        host_binpkgs_base="$(get_host_binpkgs_dir)" || host_binpkgs_base=""
        if [[ -n "${host_binpkgs_base}" \
            && -S "${host_binpkgs_base}/rc.sock" ]]; then
            rclone rc --no-output \
                --unix-socket "${host_binpkgs_base}/rc.sock" \
                "job/stop" "jobid=${job_id}" > /dev/null 2>&1 || true
        fi
    fi
}

unmount_binary_packages_chroot() {
    log_info "Unmounting chroot binary packages bind mount"
    managed_unmount_all "_active_binpkg_chroot_mounts"
}

unmount_binary_packages() {
    cancel_binary_packages_mount || true
    if declare -F cancel_binary_packages_upload > /dev/null; then
        cancel_binary_packages_upload || true
    fi
    log_info "Unmounting binary packages"
    local chroot_rc=0 mounts_rc=0
    managed_unmount_all "_active_binpkg_chroot_mounts" || chroot_rc="${?}"
    managed_unmount_all "_active_binpkg_mounts" || mounts_rc="${?}"
    if (( ${#_active_binpkg_mounts[@]} == 0 )); then
        _binpkg_mount_profile=""
        _binpkg_mount_pid=""
    elif [[ -n "${_binpkg_mount_pid}" ]]; then
        _terminate_binpkg_mount_process || true
        mounts_rc=0
        if managed_unmount_all "_active_binpkg_mounts"; then
            _binpkg_mount_profile=""
        else
            mounts_rc="${?}"
        fi
    fi
    local rc="${mounts_rc}"
    if (( chroot_rc != 0 )); then
        rc="${chroot_rc}"
    fi
    cleanup_binary_packages_dir || rc="${?}"
    return "${rc}"
}
