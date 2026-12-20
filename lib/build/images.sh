# === Target Image Builder Helpers ===

_active_cloud_image_mounts=()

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

_cloud_image_prepare_disk() {
    local target_arch="${1}"
    local raw_image="${2}"
    local target_root="${3}"
    local swap_size_gib="${4}"
    local -n _out_loop_dev="${5}"
    local -n _out_boot_uuid="${6}"
    local -n _out_root_uuid="${7}"

    local disk_size_gib=10
    local raw_dir
    raw_dir="$(dirname "${raw_image}")"

    log_info \
        "Creating ${disk_size_gib}GiB sparse raw disk image at ${raw_image}"
    create_directory "${raw_dir}"
    truncate --size "${disk_size_gib}G" "${raw_image}"

    local loop_dev=""
    managed_losetup attach "${raw_image}" loop_dev
    _out_loop_dev="${loop_dev}"

    local root_part_type
    root_part_type="$(get_root_partition_type "${target_arch}")"
    # Partition disk with GPT: 1GiB ESP (type=U) and Discoverable Partitions
    # Specification (DPS) root.
    sfdisk "${loop_dev}" <<EOF
label: gpt
size=1GiB, type=U
size=+, type="${root_part_type}"
EOF

    local boot_partition="${loop_dev}p1"
    local root_partition="${loop_dev}p2"

    wait_for_partition_devices "${loop_dev}" \
        "${boot_partition}" "${root_partition}"

    mkfs.fat -F 32 "${boot_partition}"
    mkfs.btrfs --force "${root_partition}"

    udevadm settle

    local boot_uuid root_uuid
    boot_uuid="$(blkid --match-tag "UUID" --output "value" \
        "${boot_partition}")"
    if [[ -z "${boot_uuid}" ]]; then
        log_error "Failed to determine boot UUID for ${boot_partition}"
        return 1
    fi
    root_uuid="$(blkid --match-tag "UUID" --output "value" \
        "${root_partition}")"
    if [[ -z "${root_uuid}" ]]; then
        log_error "Failed to determine root UUID for ${root_partition}"
        return 1
    fi

    prepare_target_subvolumes "${root_partition}"

    _active_cloud_image_mounts=()
    mount_target_subvolumes "_active_cloud_image_mounts" "${root_partition}" \
        "${boot_partition}" "${target_root}" "${swap_size_gib}"

    _out_boot_uuid="${boot_uuid}"
    _out_root_uuid="${root_uuid}"
}

_cloud_image_configure_user() {
    local target_root="${1}"

    chroot_run \
        --env "IMAGE_SSH_PUBLIC_KEY=${IMAGE_SSH_PUBLIC_KEY}" \
        --env "IMAGE_USER=${IMAGE_USER}" \
        "${target_root}" '
        passwd --lock "root"
        useradd --create-home --groups wheel --shell /bin/bash \
            --user-group "${IMAGE_USER}"
        IFS=: read -r _ _ _ _ _ home_dir _ \
            <<< "$(getent passwd "${IMAGE_USER}")"
        mkdir --parents "${home_dir}/.ssh"
        chmod 0700 "${home_dir}/.ssh"
        printf "%s\n" "${IMAGE_SSH_PUBLIC_KEY}" \
            > "${home_dir}/.ssh/authorized_keys"
        chmod 0600 "${home_dir}/.ssh/authorized_keys"
        chown --recursive "${IMAGE_USER}:${IMAGE_USER}" "${home_dir}/.ssh"
        '
}

build_cloud_disk_image() {
    local install_sb_cert=0
    while (( $# > 0 )); do
        case "${1}" in
            --secureboot-cert)
                install_sb_cert=1
                shift
                ;;
            --)
                shift
                break
                ;;
            --*)
                log_error "build_cloud_disk_image: unknown option: ${1}"
                return 1
                ;;
            *)
                break
                ;;
        esac
    done

    if (( $# != 5 )); then
        log_error \
            "build_cloud_disk_image requires <profile> <arch> <raw_image>" \
            "<target_root> <serial_console>"
        return 1
    fi

    local profile="${1}"
    local target_arch="${2}"
    local raw_image="${3}"
    local target_root="${4}"
    local serial_console="${5}"

    local swap_size_gib=1
    local loop_dev=""
    local boot_uuid=""
    local root_uuid=""
    _cloud_image_prepare_disk "${target_arch}" "${raw_image}" \
        "${target_root}" "${swap_size_gib}" loop_dev boot_uuid root_uuid \
        || return 1

    local repo_staging_dir="${target_root}/var/db/.repos-tmp"
    mount_target_repo_staging "${repo_staging_dir}"

    prepare_chroot_environment \
        --portage-conf "install" \
        "${target_root}" "${profile}"

    local kernel_cmdline="rw console=tty0 console=${serial_console}"
    kernel_cmdline+=" lsm=lockdown,landlock,yama,apparmor,bpf"
    kernel_cmdline+=" lockdown=confidentiality"
    chroot_create_directory "${target_root}" "${target_root}/etc/kernel"
    chroot_create_file "${target_root}" "${target_root}/etc/kernel/cmdline" \
        "${kernel_cmdline}"

    local -a install_packages=(
        "${IMAGE_BASE_PACKAGES[@]}"
        "app-crypt/tpm2-tools"
        "sys-kernel/gentoo-kernel"
        "sys-kernel/installkernel"
        "sys-kernel/linux-firmware"
    )
    if [[ "${target_arch}" == "amd64" || "${target_arch}" == "x86_64" ]]; then
        install_packages+=("sys-firmware/intel-microcode")
    fi

    local pkg_list
    pkg_list="$(IFS=" "; printf '%s' "${install_packages[*]}")"
    chroot_run "${target_root}" '
        emerge --deep --jobs="$(nproc)" --newuse --update @world \
            '"${pkg_list}"'
        emerge --depclean
        '

    generate_target_fstab "${target_root}" "${root_uuid}" "${boot_uuid}" \
        "${swap_size_gib}"

    if (( install_sb_cert == 1 )); then
        install_secureboot_cert "${target_root}"
    fi

    finalize_target_portage "${target_root}" "${profile}" "move" \
        "${repo_staging_dir}"
    unmount_target_repo_staging "${repo_staging_dir}"

    unmount_binary_packages

    chroot_run "${target_root}" '
        systemctl preset-all
        bootctl --no-variables install
        '

    run_verified_ansible "${target_root}"

    _cloud_image_configure_user "${target_root}"
    unset IMAGE_SSH_PUBLIC_KEY

    scrub_target_machine_id "${target_root}"

    finalize_target_image "${target_root}" "_active_cloud_image_mounts" \
        "${loop_dev}"
}
