# === Root & Mount Management ===

check_root() {
    if (( EUID != 0 )); then
        log_error "You must be root to run this script."
        exit 1
    fi
    if [[ "$(</proc/mounts)" == *" ${WORK_DIR} "* ]]; then
        mount --make-rprivate "${WORK_DIR}" 2> /dev/null || true
    fi
}

reexec_private_mount_namespace() {
    local guard_var="${1:-}"
    local script_path="${2:-}"
    if [[ -z "${guard_var}" || -z "${script_path}" ]]; then
        log_error \
            "reexec_private_mount_namespace requires <guard_var> <script>"
        return 1
    fi
    if [[ ! "${guard_var}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
        log_error "Invalid namespace guard variable: ${guard_var}"
        return 1
    fi
    shift 2

    # Re-execute in a private mount namespace so mounts (binds, chroot
    # filesystems, tmpfs) remain isolated from the host.
    if [[ "${!guard_var:-0}" != "1" ]]; then
        exec unshare --mount --propagation private \
            env "${guard_var}=1" "${script_path}" "${@}"
    fi
}

_registered_mount_arrays=()
declare -A _registered_mount_arrays_seen=()

register_mount_array() {
    local array_name="${1}"
    if [[ ! -v _registered_mount_arrays_seen["${array_name}"] ]]; then
        _registered_mount_arrays_seen["${array_name}"]=1
        _registered_mount_arrays+=("${array_name}")
    fi
}

managed_mount() {
    local array_name="${1}"
    declare -n mounts_array_name="${array_name}"
    shift

    # The mount target is always the last argument in standard mount syntax
    local target="${*: -1}"

    log_debug "Mounting ${target}"
    mount "${@}"

    mounts_array_name+=("${target}")
    register_mount_array "${array_name}"
}

managed_unmount_all() {
    # shellcheck disable=SC2178
    declare -n mounts_array_name="${1}"

    local proc_mounts="${_PROC_MOUNTS_FILE:-/proc/mounts}"
    local exit_code="0"
    local remaining_mounts=()
    local i
    # Unmount in reverse order so nested child mounts detach before parents.
    for (( i=${#mounts_array_name[@]}-1; i>=0; i-- )); do
        local m="${mounts_array_name[$i]}"
        # Check space-delimited target in /proc/mounts directly to avoid
        # requiring util-linux mountpoint(1).
        if [[ "$(<"${proc_mounts}")" == *" ${m} "* ]]; then
            log_debug "Unmounting ${m}"
            local umount_rc=0
            umount --recursive "${m}" || umount_rc="${?}"
            if (( umount_rc != 0 )); then
                exit_code="${umount_rc}"
                remaining_mounts+=("${m}")
            fi
        fi
    done

    mounts_array_name=("${remaining_mounts[@]}")
    if (( exit_code != 0 )); then
        local remaining_str
        remaining_str="$(printf " %s" "${remaining_mounts[@]}")"
        log_error "Failed to unmount one or more filesystems:${remaining_str}"
        return "${exit_code}"
    fi
}

# === Cryptsetup Management ===

_active_crypt_devices=()

managed_cryptsetup() {
    local action="${1}"
    shift

    case "${action}" in
        open)
            local mapper_name="${*: -1}"
            log_debug "Opening encrypted device ${mapper_name}"
            cryptsetup open "${@}"
            _active_crypt_devices+=("${mapper_name}")
            ;;
        close)
            local mapper_name="${1}"
            local mapper_dir="${_CRYPTSETUP_MAPPER_DIR:-/dev/mapper}"
            local tracked=0
            local remaining_devices=()
            local dev
            for dev in "${_active_crypt_devices[@]}"; do
                if [[ "${dev}" == "${mapper_name}" ]]; then
                    tracked=1
                else
                    remaining_devices+=("${dev}")
                fi
            done
            if (( ! tracked )); then
                return 0
            fi
            if [[ -b "${mapper_dir}/${mapper_name}" ]]; then
                log_debug "Closing encrypted device ${mapper_name}"
                udevadm settle || return "${?}"
                cryptsetup close "${mapper_name}" || return "${?}"
            fi
            _active_crypt_devices=("${remaining_devices[@]}")
            ;;
        *)
            cryptsetup "${action}" "${@}"
            ;;
    esac
}

managed_cryptsetup_close_all() {
    local mapper_dir="${_CRYPTSETUP_MAPPER_DIR:-/dev/mapper}"
    local rc=0
    local i
    for (( i=${#_active_crypt_devices[@]}-1; i>=0; i-- )); do
        local dev="${_active_crypt_devices[$i]}"
        if [[ -b "${mapper_dir}/${dev}" ]]; then
            log_debug "Closing encrypted device ${dev}"
            udevadm settle || log_warn \
                "udevadm settle failed before closing ${dev}"
            if ! cryptsetup close "${dev}"; then
                log_warn "Failed to close encrypted device ${dev}"
                rc=1
            fi
        fi
    done
    _active_crypt_devices=()
    return "${rc}"
}

# === Loop Device Management ===

_active_loop_devices=()

managed_losetup() {
    local action="${1}"
    case "${action}" in
        attach)
            local file="${2}"
            local -n out_loop_dev="${3}"
            out_loop_dev="$(losetup --find --partscan --show "${file}")"
            _active_loop_devices+=("${out_loop_dev}")
            ;;
        detach)
            local loop_dev="${2}"
            local max_attempts="${_LOSETUP_DETACH_RETRIES:-5}"
            local retry_delay="${_LOSETUP_DETACH_RETRY_DELAY:-0.5}"
            validate_non_negative_integer "${max_attempts}" \
                "losetup detach retries" || return 1
            if (( max_attempts < 1 )); then
                max_attempts=1
            fi
            if [[ -b "${loop_dev}" ]]; then
                log_debug "Detaching loop device ${loop_dev}"
                local attempt=1
                local detached=0
                while (( attempt <= max_attempts )); do
                    udevadm settle || log_warn \
                        "udevadm settle failed before detaching ${loop_dev}"
                    if losetup --detach "${loop_dev}"; then
                        detached=1
                        break
                    fi
                    if (( attempt < max_attempts )); then
                        log_warn "Retrying losetup --detach ${loop_dev}" \
                            "(attempt ${attempt}/${max_attempts})"
                        sleep "${retry_delay}"
                    fi
                    ((attempt++))
                done
                if (( detached == 0 )); then
                    log_error "Failed to detach loop device ${loop_dev}"
                    return 1
                fi
            fi
            local -a remaining_devices=()
            local dev
            for dev in "${_active_loop_devices[@]}"; do
                if [[ "${dev}" != "${loop_dev}" ]]; then
                    remaining_devices+=("${dev}")
                fi
            done
            _active_loop_devices=("${remaining_devices[@]}")
            ;;
        *)
            losetup "${action}" "${@:2}"
            ;;
    esac
}

managed_losetup_detach_all() {
    local rc=0
    local i
    for (( i=${#_active_loop_devices[@]}-1; i>=0; i-- )); do
        local dev="${_active_loop_devices[$i]}"
        if [[ -b "${dev}" ]]; then
            log_debug "Detaching loop device ${dev}"
            udevadm settle || log_warn \
                "udevadm settle failed before detaching ${dev}"
            if ! losetup --detach "${dev}"; then
                log_warn "Failed to detach loop device ${dev}"
                rc=1
            fi
        fi
    done
    _active_loop_devices=()
    return "${rc}"
}


_failure_hooks=()
register_failure_hook() {
    _failure_hooks+=("${1}")
}

_exit_hooks=()
register_exit_hook() {
    local hook="${1:-}"
    if [[ -n "${hook}" ]]; then
        _exit_hooks+=("${hook}")
    fi
}

_active_temp_paths=()

register_temp_path() {
    local path="${1:-}"
    if [[ -n "${path}" ]]; then
        _active_temp_paths+=("${path}")
    fi
}

unregister_temp_path() {
    local target="${1:-}"
    if [[ -z "${target}" ]]; then
        return 0
    fi
    local -a remaining=()
    local path
    for path in "${_active_temp_paths[@]}"; do
        if [[ "${path}" != "${target}" ]]; then
            remaining+=("${path}")
        fi
    done
    _active_temp_paths=("${remaining[@]}")
}

cleanup_temp_paths() {
    local i path
    for (( i=${#_active_temp_paths[@]}-1; i>=0; i-- )); do
        path="${_active_temp_paths[$i]}"
        if [[ -n "${path}" && ( -e "${path}" || -L "${path}" ) ]]; then
            force_remove "${path}" 2> /dev/null || true
        fi
    done
    _active_temp_paths=()
}

_active_secret_temp_files=()
_active_secret_temp_dirs=()

register_secret_temp_file() {
    local path="${1:-}"
    if [[ -n "${path}" ]]; then
        _active_secret_temp_files+=("${path}")
    fi
}

register_secret_temp_dir() {
    local path="${1:-}"
    if [[ -n "${path}" ]]; then
        _active_secret_temp_dirs+=("${path}")
    fi
}

cleanup_secret_temp_paths() {
    local i path
    for (( i=${#_active_secret_temp_files[@]}-1; i>=0; i-- )); do
        path="${_active_secret_temp_files[$i]}"
        if [[ -n "${path}" && -f "${path}" ]]; then
            shred --remove "${path}" 2> /dev/null || \
                rm --force "${path}" 2> /dev/null || true
        fi
    done
    _active_secret_temp_files=()

    for (( i=${#_active_secret_temp_dirs[@]}-1; i>=0; i-- )); do
        path="${_active_secret_temp_dirs[$i]}"
        if [[ -n "${path}" && -d "${path}" ]]; then
            find "${path}" -type f -exec shred --remove {} + \
                2> /dev/null || true
            force_remove "${path}" 2> /dev/null || true
        fi
    done
    _active_secret_temp_dirs=()
}

managed_cleanup_all() {
    local exit_code="${?}"
    set +e
    # Run failure hooks before unmounting so chroot build logs are still
    # accessible on disk when a build fails.
    if (( exit_code != 0 )); then
        local hook
        for hook in "${_failure_hooks[@]}"; do
            if ! "${hook}" "${exit_code}"; then
                log_warn "Cleanup failure hook ${hook} failed"
            fi
        done
    fi
    local i
    for (( i=${#_exit_hooks[@]}-1; i>=0; i-- )); do
        if ! "${_exit_hooks[$i]}" "${exit_code}"; then
            log_warn "Cleanup exit hook ${_exit_hooks[$i]} failed"
        fi
    done
    if ! cancel_ebuild_repositories_download; then
        log_warn "Failed to cancel ebuild repositories download"
    fi
    if declare -F cancel_binary_packages_mount > /dev/null 2>&1; then
        if ! cancel_binary_packages_mount; then
            log_warn "Failed to cancel binary packages mount"
        fi
    fi
    if declare -F cancel_binary_packages_upload > /dev/null 2>&1; then
        if ! cancel_binary_packages_upload; then
            log_warn "Failed to cancel binary packages upload"
        fi
    fi
    for (( i=${#_registered_mount_arrays[@]}-1; i>=0; i-- )); do
        if ! managed_unmount_all "${_registered_mount_arrays[$i]}"; then
            log_warn "Failed to unmount ${_registered_mount_arrays[$i]}"
        fi
    done
    if ! managed_cryptsetup_close_all; then
        log_warn "Failed to close encrypted devices"
    fi
    if ! managed_losetup_detach_all; then
        log_warn "Failed to detach loop devices"
    fi
    if ! cleanup_ephemeral_gnupghome; then
        log_warn "Failed to clean up ephemeral GnuPG directories"
    fi
    if ! cleanup_ansible_temp_dirs; then
        log_warn "Failed to clean up Ansible temp directories"
    fi
    if declare -F cleanup_binary_packages_dir > /dev/null 2>&1; then
        if ! cleanup_binary_packages_dir; then
            log_warn "Failed to clean up binary packages directory"
        fi
    fi
    if ! cleanup_temp_paths; then
        log_warn "Failed to clean up temp paths"
    fi
    if ! cleanup_secret_temp_paths; then
        log_warn "Failed to clean up secret temp paths"
    fi
    exit "${exit_code}"
}
