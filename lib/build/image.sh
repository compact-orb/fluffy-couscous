# === Shared Target Image Helpers ===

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
