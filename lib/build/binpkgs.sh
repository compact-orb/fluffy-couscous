# === Binary Package Caching Mount ===

_active_binpkg_mounts=()
_active_binpkg_chroot_mounts=()
_binpkg_mount_profile=""
_binpkg_mount_pid=""
_binpkg_refresh_pid=""
_binpkg_refresh_job_id=""
_binpkg_upload_pid=""
_host_binpkgs_dir=""

get_host_binpkgs_dir() {
    if [[ -n "${_host_binpkgs_dir}" ]]; then
        printf "%s\n" "${_host_binpkgs_dir}"
    elif [[ -n "${BINPKGS_HOST_DIR:-}" ]]; then
        printf "%s\n" "${BINPKGS_HOST_DIR%/}"
    fi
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
    local children=""
    if { IFS= read -r children \
        < "/proc/${mount_pid}/task/${mount_pid}/children" \
        || [[ -n "${children}" ]]; } 2> /dev/null \
        && [[ -n "${children}" ]]; then
        local -a child_pids=()
        IFS=" " read -r -a child_pids <<< "${children}"
        target_pids+=("${child_pids[@]}")
    fi
    log_warn "Terminating wedged rclone mount process (PID ${mount_pid})"
    local pid
    for pid in "${target_pids[@]}"; do
        if [[ -n "${pid}" ]]; then
            kill "${pid}" 2> /dev/null || true
        fi
    done
    local attempts=20
    while (( attempts > 0 )); do
        local alive=0
        for pid in "${target_pids[@]}"; do
            if [[ -n "${pid}" ]] && kill -0 "${pid}" 2> /dev/null; then
                local stat_line=""
                if { IFS= read -r stat_line < "/proc/${pid}/stat" \
                    || [[ -n "${stat_line}" ]]; } 2> /dev/null; then
                    local stat_after="${stat_line##*) }"
                    if [[ "${stat_after:0:1}" == "Z" ]]; then
                        continue
                    fi
                else
                    continue
                fi
                alive=1
                break
            fi
        done
        if (( alive == 0 )); then
            break
        fi
        sleep 0.1
        ((attempts--))
    done
    for pid in "${target_pids[@]}"; do
        if [[ -n "${pid}" ]] && kill -0 "${pid}" 2> /dev/null; then
            kill -9 "${pid}" 2> /dev/null || true
        fi
    done
    wait "${mount_pid}" 2> /dev/null || true
}

cleanup_binary_packages_dir() {
    local rc=0
    if (( ${#_active_binpkg_mounts[@]} > 0 )) \
        && [[ -n "${_binpkg_mount_pid}" ]]; then
        _terminate_binpkg_mount_process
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
    local profile="${1}"
    local lowerdir="${2}"
    local job_id_file="${3}"
    local pid_file="${4:-}"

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
        local mount_pid
        mount_pid="$(tr --delete '[:space:]' < "${pid_file}")"
        force_remove "${pid_file}"
        validate_non_negative_integer "${mount_pid}" \
            "rclone mount PID" || return 1
        if (( 10#${mount_pid} <= 0 )); then
            log_error "Invalid rclone mount PID: ${mount_pid}"
            return 1
        fi
        _binpkg_mount_pid="$(( 10#${mount_pid} ))"
    fi
    if [[ -s "${job_id_file}" ]]; then
        local job_id
        job_id="$(tr --delete '[:space:]' < "${job_id_file}")"
        force_remove "${job_id_file}"
        validate_non_negative_integer "${job_id}" \
            "rclone rc job ID" || return 1
        _binpkg_refresh_job_id="${job_id}"
    fi
}

# Shared rclone mount flags for read-only S3 binary package mounts.
_binpkg_rclone_mount_args() {
    local rc_sock="${1}"
    # shellcheck disable=SC2178 # Nameref targets caller array variable.
    local -n out_args="${2}"
    out_args=(
        --attr-timeout "24h"
        --buffer-size "64M"
        --dir-cache-time "24h"
        --poll-interval "0"
        --rc
        --rc-addr "unix://${rc_sock}"
        --rc-no-auth
        --read-only
        --vfs-cache-max-age "24h"
        --vfs-cache-mode "full"
        --vfs-read-ahead "128M"
    )
}

_binpkg_rclone_mount() {
    local repo_profile="${1}"
    local rc_sock="${2}"
    local lowerdir="${3}"
    shift 3

    local -a mount_args=()
    _binpkg_rclone_mount_args "${rc_sock}" mount_args
    s3_rclone mount "${mount_args[@]}" "${@}" \
        ":s3:${S3_BUCKET_NAME}/binpkgs/${repo_profile}" "${lowerdir}"
}

_binpkg_start_vfs_refresh() {
    local rc_sock="${1}"
    local async_mode="${2:-0}"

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
    local repo_profile="${1}"
    local binpkgs_dir="${2}"

    local lowerdir="${binpkgs_dir}/lower"
    local rc_sock="${binpkgs_dir}/rc.sock"
    local mount_log="${binpkgs_dir}/rclone-mount.log"
    local pid_file="${binpkgs_dir}/rclone-mount.pid"
    local job_file="${binpkgs_dir}/vfs-refresh.jobid"
    sudo mkdir --parents "${lowerdir}"

    log_info "Pre-warming binary packages mount at ${lowerdir}"
    if ! sudo --preserve-env=S3_SECRET_ACCESS_KEY \
        bash -euo pipefail -c '
            source "${1}/lib/common.sh"
            source "${1}/lib/build/binpkgs.sh"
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

    local mount_pid_json mount_pid
    mount_pid_json="$(sudo rclone rc --unix-socket "${rc_sock}" "core/pid")"
    mount_pid="$(python3 -c \
        'import json, sys; print(json.load(sys.stdin)["pid"])' \
        <<< "${mount_pid_json}")"
    validate_non_negative_integer "${mount_pid}" "rclone mount PID" || return 1
    if (( 10#${mount_pid} <= 0 )); then
        log_error "Invalid rclone mount PID: ${mount_pid}"
        return 1
    fi
    printf '%s\n' "$(( 10#${mount_pid} ))" \
        | sudo tee "${pid_file}" > /dev/null

    local refresh_json refresh_job_id
    refresh_json="$(_binpkg_start_vfs_refresh "${rc_sock}" 1)"
    refresh_job_id="$(python3 -c \
        'import json, sys; print(json.load(sys.stdin)["jobid"])' \
        <<< "${refresh_json}")"
    validate_non_negative_integer "${refresh_job_id}" \
        "rclone rc job ID" || return 1
    printf '%s\n' "${refresh_job_id}" \
        | sudo tee "${job_file}" > /dev/null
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

    if [[ -z "${_host_binpkgs_dir}" ]]; then
        if [[ -n "${BINPKGS_HOST_DIR:-}" ]]; then
            local custom_base="${BINPKGS_HOST_DIR%/}"
            if [[ -z "${custom_base}" || "${custom_base}" != /* ]]; then
                log_error "Invalid BINPKGS_HOST_DIR: ${BINPKGS_HOST_DIR}"
                return 1
            fi
            _host_binpkgs_dir="${custom_base}"
            create_directory "${_host_binpkgs_dir}"
        else
            _host_binpkgs_dir="$(mktemp --directory \
                --tmpdir="/tmp" "fluffy-binpkgs.XXXXXX")"
        fi
    else
        create_directory "${_host_binpkgs_dir}"
    fi

    local host_binpkgs_base="${_host_binpkgs_dir}"
    local lowerdir="${host_binpkgs_base}/lower"
    create_directory "${lowerdir}"
    local upperdir="${host_binpkgs_base}/upper"
    create_nocow_directory "${upperdir}"
    local workdir="${host_binpkgs_base}/work"
    create_nocow_directory "${workdir}"
    local mergeddir="${host_binpkgs_base}/merged"
    create_directory "${mergeddir}"

    local rc_sock="${host_binpkgs_base}/rc.sock"
    local mount_log="${host_binpkgs_base}/rclone-mount.log"
    local pid_file="${host_binpkgs_base}/rclone-mount.pid"
    local job_id_file="${host_binpkgs_base}/vfs-refresh.jobid"
    local proc_mounts="${_PROC_MOUNTS_FILE:-/proc/mounts}"

    if [[ "$(<"${proc_mounts}")" == *" ${lowerdir} "* ]]; then
        _adopt_prewarmed_binpkg_mount \
            "${profile}" "${lowerdir}" "${job_id_file}" "${pid_file}"
        return "${?}"
    fi

    force_remove "${rc_sock}"
    force_remove "${mount_log}"
    force_remove "${pid_file}"
    log_info "Mounting ${lowerdir}"
    _binpkg_rclone_mount "${repo_profile}" "${rc_sock}" "${lowerdir}" \
        > "${mount_log}" 2>&1 &
    local mount_pid="${!}"

    local timeout="${_BINPKG_MOUNT_TIMEOUT_TICKS:-300}"
    local mount_exited=0
    while [[ "$(<"${proc_mounts}")" != *" ${lowerdir} "* ]]; do
        if ! kill -0 "${mount_pid}" 2> /dev/null; then
            mount_exited=1
            break
        fi
        if (( timeout <= 0 )); then
            break
        fi
        sleep 0.1
        ((timeout--))
    done
    if [[ "$(<"${proc_mounts}")" != *" ${lowerdir} "* ]]; then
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
            log_error \
                "rclone mount exited prematurely (exit code ${mount_rc})"
        else
            log_error "Timed out waiting for rclone mount"
        fi
        return 1
    fi

    # Manually add rclone mount to the list of mounts to be unmounted later
    _active_binpkg_mounts+=("${lowerdir}")
    register_mount_array "_active_binpkg_mounts"
    _binpkg_mount_profile="${profile}"
    _binpkg_mount_pid="${mount_pid}"

    # Pre-load the FUSE directory cache asynchronously so Portage does not
    # stall listing S3 directories one by one.
    log_info "Pre-loading metadata for ${lowerdir}"
    _binpkg_start_vfs_refresh "${rc_sock}" 0 &
    _binpkg_refresh_pid="${!}"
}

_wait_for_binpkg_refresh_job() {
    local rc_sock="${1}"
    local job_id="${2}"
    local poll_interval="${_BINPKG_REFRESH_POLL_INTERVAL:-0.2}"
    local timeout_seconds="${BINPKG_REFRESH_TIMEOUT_SECONDS:-300}"
    validate_non_negative_integer "${timeout_seconds}" \
        "binary packages refresh timeout" || return 1
    local deadline=$(( SECONDS + timeout_seconds ))

    log_info "Waiting for pre-warmed binary packages refresh job ${job_id}"
    local status_json="" status_state=""
    while true; do
        if ! status_json="$(rclone rc --unix-socket "${rc_sock}" \
            "job/status" "jobid=${job_id}")"; then
            log_error \
                "Failed to query binary packages refresh job ${job_id}"
            return 1
        fi
        status_state="$(python3 -c '
import json, sys
data = json.load(sys.stdin)
if not data.get("finished"):
    print("running")
elif data.get("success"):
    print("ok")
else:
    print("error:" + str(data.get("error", "")))
' <<< "${status_json}")" || {
            log_error \
                "Invalid JSON from rclone job/status for job ${job_id}"
            return 1
        }
        case "${status_state}" in
            ok)
                return 0
                ;;
            running)
                if (( SECONDS >= deadline )); then
                    log_error \
                        "Timed out waiting for binary packages refresh" \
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

finish_binary_packages_mount() {
    local target_root="${1}"

    local binpkgs_dir="${target_root}/var/cache/binpkgs"

    if [[ -n "${_binpkg_refresh_pid}" ]]; then
        local refresh_pid="${_binpkg_refresh_pid}"
        _binpkg_refresh_pid=""
        local poll_interval="${_BINPKG_REFRESH_POLL_INTERVAL:-0.2}"
        local timeout_seconds="${BINPKG_REFRESH_TIMEOUT_SECONDS:-300}"
        validate_non_negative_integer "${timeout_seconds}" \
            "binary packages refresh timeout" || return 1
        local deadline=$(( SECONDS + timeout_seconds ))
        while kill -0 "${refresh_pid}" 2> /dev/null; do
            local stat_line=""
            if { IFS= read -r stat_line < "/proc/${refresh_pid}/stat" \
                || [[ -n "${stat_line}" ]]; } 2> /dev/null; then
                local stat_after="${stat_line##*) }"
                if [[ "${stat_after:0:1}" == "Z" ]]; then
                    break
                fi
            else
                break
            fi
            if (( SECONDS >= deadline )); then
                log_error \
                    "Timed out waiting for binary packages refresh" \
                    "(PID ${refresh_pid}) after ${timeout_seconds}s"
                _terminate_background_worker "${refresh_pid}"
                return 1
            fi
            sleep "${poll_interval}"
        done
        if ! wait "${refresh_pid}"; then
            log_error "Failed to pre-load metadata for binary packages"
            return 1
        fi
    fi

    if [[ -n "${_binpkg_refresh_job_id}" ]]; then
        local job_id="${_binpkg_refresh_job_id}"
        _binpkg_refresh_job_id=""
        local refresh_host_dir
        refresh_host_dir="$(get_host_binpkgs_dir)"
        if [[ -z "${refresh_host_dir}" ]]; then
            log_error "Host binary package directory is not initialized"
            return 1
        fi
        _wait_for_binpkg_refresh_job \
            "${refresh_host_dir}/rc.sock" "${job_id}" || return 1
    fi

    log_info "Mounting binary packages for ${target_root}"
    chroot_create_directory "${target_root}" "${binpkgs_dir}" || return 1

    local host_binpkgs_base
    host_binpkgs_base="$(get_host_binpkgs_dir)"
    if [[ -z "${host_binpkgs_base}" ]]; then
        log_error "Host binary package directory is not initialized"
        return 1
    fi

    local lowerdir="${host_binpkgs_base}/lower"
    local upperdir="${host_binpkgs_base}/upper"
    local workdir="${host_binpkgs_base}/work"
    local mergeddir="${host_binpkgs_base}/merged"
    create_directory "${mergeddir}"

    managed_mount "_active_binpkg_mounts" --options \
        "lowerdir=${lowerdir},upperdir=${upperdir},workdir=${workdir}" \
        --types "overlay" "overlay" "${mergeddir}" || return 1
    chroot_managed_mount "${target_root}" "_active_binpkg_chroot_mounts" \
        --bind "${mergeddir}" "${binpkgs_dir}"
}

cancel_binary_packages_mount() {
    if [[ -n "${_binpkg_refresh_pid}" ]]; then
        local refresh_pid="${_binpkg_refresh_pid}"
        _binpkg_refresh_pid=""
        _terminate_background_worker "${refresh_pid}"
    fi
    if [[ -n "${_binpkg_refresh_job_id}" ]]; then
        local job_id="${_binpkg_refresh_job_id}"
        _binpkg_refresh_job_id=""
        local host_binpkgs_base
        host_binpkgs_base="$(get_host_binpkgs_dir)"
        if [[ -n "${host_binpkgs_base}" \
            && -S "${host_binpkgs_base}/rc.sock" ]]; then
            rclone rc --no-output \
                --unix-socket "${host_binpkgs_base}/rc.sock" \
                "job/stop" "jobid=${job_id}" > /dev/null 2>&1 || true
        fi
    fi
}

cancel_binary_packages_upload() {
    if [[ -n "${_binpkg_upload_pid}" ]]; then
        local upload_pid="${_binpkg_upload_pid}"
        _binpkg_upload_pid=""
        _terminate_background_worker "${upload_pid}"
    fi
}

unmount_binary_packages_chroot() {
    log_info "Unmounting chroot binary packages bind mount"
    managed_unmount_all "_active_binpkg_chroot_mounts"
}

unmount_binary_packages() {
    cancel_binary_packages_mount
    cancel_binary_packages_upload
    log_info "Unmounting binary packages"
    local chroot_rc=0
    local mounts_rc=0
    managed_unmount_all "_active_binpkg_chroot_mounts" || chroot_rc="${?}"
    managed_unmount_all "_active_binpkg_mounts" || mounts_rc="${?}"
    if (( ${#_active_binpkg_mounts[@]} == 0 )); then
        _binpkg_mount_profile=""
        _binpkg_mount_pid=""
    elif [[ -n "${_binpkg_mount_pid}" ]]; then
        _terminate_binpkg_mount_process
        mounts_rc=0
        if managed_unmount_all "_active_binpkg_mounts"; then
            _binpkg_mount_profile=""
        else
            mounts_rc="${?}"
        fi
    fi
    local rc=0
    if (( chroot_rc != 0 )); then
        rc="${chroot_rc}"
    elif (( mounts_rc != 0 )); then
        rc="${mounts_rc}"
    fi
    cleanup_binary_packages_dir || rc="${?}"
    return "${rc}"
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
        helper_script="$(dirname "${BASH_SOURCE[0]}")/../binpkg_upperdir.py"
    fi
    python3 "${helper_script}" "${upperdir}" "${lowerdir}" \
        "${upload_list}" "${delete_list}"
}

upload_mounted_binary_packages() {
    local target_root="${1}"
    local profile="${2}"
    local host_binpkgs_base=""
    host_binpkgs_base="$(get_host_binpkgs_dir)"
    local upperdir="${3:-${host_binpkgs_base:+${host_binpkgs_base}/upper}}"
    local lowerdir="${4:-${host_binpkgs_base:+${host_binpkgs_base}/lower}}"
    local mergeddir="${5:-${host_binpkgs_base:+${host_binpkgs_base}/merged}}"

    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1

    local remote=":s3:${S3_BUCKET_NAME}/binpkgs/${repo_profile}"

    local upload_list delete_list
    upload_list="$(mktemp)"
    register_temp_path "${upload_list}"
    delete_list="$(mktemp)"
    register_temp_path "${delete_list}"

    local upload_mode
    if ! upload_mode="$(_inspect_binpkg_upperdir "${upperdir}" "${lowerdir}" \
        "${upload_list}" "${delete_list}")"; then
        force_remove "${upload_list}"
        unregister_temp_path "${upload_list}"
        force_remove "${delete_list}"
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
            if [[ -z "${mergeddir}" || ! -d "${mergeddir}" ]]; then
                log_error \
                    "Host merged binpkg directory missing: ${mergeddir}"
                exit_code=1
            else
                log_info "Delta inspection fell back to full sync for" \
                    "${upperdir}; syncing ${mergeddir}"
                # Sync the host merged OverlayFS mount so newly built packages
                # are uploaded and any packages removed or replaced in the
                # upper layer are pruned on S3.
                s3_rclone sync --fast-list "${mergeddir}" "${remote}" \
                    || exit_code="${?}"
            fi
            ;;
        delta_delete)
            log_info "Applying delta binary package changes from ${upperdir}"
            # Upload binary package archives before the Packages index, then
            # delete obsolete objects so clients never read broken entries.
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
            ;;
        copy_both)
            log_info "Uploading changed binary packages from ${upperdir}"
            # Upload binary package archives before the Packages index so an
            # interrupted upload does not publish broken index entries.
            s3_rclone copy --exclude "/Packages" --no-check-dest \
                --no-traverse "${upperdir}" "${remote}" || exit_code="${?}"
            if (( exit_code == 0 )); then
                s3_rclone copy --no-check-dest --no-traverse \
                    "${upperdir}/Packages" "${remote}" || exit_code="${?}"
            fi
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

    force_remove "${upload_list}"
    unregister_temp_path "${upload_list}"
    force_remove "${delete_list}"
    unregister_temp_path "${delete_list}"
    return "${exit_code}"
}
