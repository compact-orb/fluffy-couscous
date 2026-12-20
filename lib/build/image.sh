# === Shared Target Image Helpers ===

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

    # Re-execute in a private mount namespace so image creation mounts (binds,
    # chroot filesystems, tmpfs) remain isolated from the build runner host.
    if [[ "${!guard_var:-0}" != "1" ]]; then
        exec unshare --mount --propagation private \
            env "${guard_var}=1" "${script_path}" "${@}"
    fi
}

scrub_target_machine_id() {
    local target_root="${1:-}"
    if [[ -z "${target_root}" ]]; then
        log_error "scrub_target_machine_id requires <target_root>"
        return 1
    fi

    # Remove machine-specific files so the image can be reused.
    log_info "Removing machine-specific identifiers from image"
    chroot_create_empty_file "${target_root}" \
        "${target_root}/etc/machine-id" || return 1
    chroot_remove "${target_root}" \
        "${target_root}/var/lib/dbus/machine-id" || return 1
    chroot_remove "${target_root}" \
        "${target_root}/etc/hostname" || return 1
    chroot_remove "${target_root}" \
        "${target_root}/root/.ansible" || return 1
    validate_chroot_path "${target_root}" \
        "${target_root}/etc/ssh" || return 1
    local path
    for path in "${target_root}"/etc/ssh/ssh_host_*; do
        if [[ -e "${path}" || -L "${path}" ]]; then
            chroot_remove "${target_root}" "${path}" || return 1
        fi
    done
}
