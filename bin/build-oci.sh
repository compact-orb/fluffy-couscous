#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "awk"
    "blkid"
    "date"
    "dirname"
    "du"
    "env"
    "mkfs.btrfs"
    "mkfs.fat"
    "qemu-img"
    "realpath"
    "sfdisk"
    "storageto" # Required by upload_to_storageto
    "truncate"
    "udevadm"
    "unshare"
)

source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/common.sh")"
source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/build.sh")"

cli_define_option "PROFILE" "-p|--profile" \
    "Profile in repository:profile format" 1

cli_parse "${@}"
readonly PROFILE
TARGET_ARCH="$(get_profile_arch "${PROFILE}")"
readonly TARGET_ARCH

check_root
check_required_commands

if [[ -z "${IMAGE_USER:-}" || -z "${IMAGE_SSH_PUBLIC_KEY:-}" ]]; then
    log_error "IMAGE_USER and IMAGE_SSH_PUBLIC_KEY must both be set"
    exit 1
fi

# Re-execute in a private mount namespace so image creation mounts (binds,
# chroot filesystems, tmpfs) remain isolated from the build runner host.
if [[ "${_OCI_UNSHARED:-0}" != "1" ]]; then
    exec unshare --mount --propagation private \
        env _OCI_UNSHARED=1 "$0" "${@}"
fi

start_binary_packages_mount "${PROFILE}"

readonly DISK_SIZE_GIB=10
readonly SWAP_SIZE_GIB=1
readonly OCI_DIR="${BUILD_DIR}/oci"
readonly RAW_DIR="${OCI_DIR}/raw"
readonly RAW_IMAGE="${RAW_DIR}/disk.raw"
readonly TARGET_ROOT="${BUILD_DIR}/target"

# === Prepare Raw Disk Image ===

log_info "Creating ${DISK_SIZE_GIB}GiB sparse raw disk image at ${RAW_IMAGE}"
create_directory "${RAW_DIR}"
truncate --size "${DISK_SIZE_GIB}G" "${RAW_IMAGE}"

managed_losetup attach "${RAW_IMAGE}" loop_dev

# Partition disk with GPT: 1GiB ESP (type=U) and Discoverable Partitions
# Specification (DPS) root.
sfdisk "${loop_dev}" <<EOF
label: gpt
size=1GiB, type=U
size=+, type="$(get_root_partition_type "${TARGET_ARCH}")"
EOF

readonly BOOT_PARTITION="${loop_dev}p1"
readonly ROOT_PARTITION="${loop_dev}p2"

wait_for_partition_devices "${loop_dev}" \
    "${BOOT_PARTITION}" "${ROOT_PARTITION}"

mkfs.fat -F 32 "${BOOT_PARTITION}"
mkfs.btrfs --force "${ROOT_PARTITION}"

udevadm settle

BOOT_UUID="$(blkid --match-tag "UUID" --output "value" "${BOOT_PARTITION}")"
if [[ -z "${BOOT_UUID}" ]]; then
    log_error "Failed to determine boot UUID for ${BOOT_PARTITION}"
    exit 1
fi
ROOT_UUID="$(blkid --match-tag "UUID" --output "value" "${ROOT_PARTITION}")"
if [[ -z "${ROOT_UUID}" ]]; then
    log_error "Failed to determine root UUID for ${ROOT_PARTITION}"
    exit 1
fi
readonly BOOT_UUID ROOT_UUID

prepare_target_subvolumes "${ROOT_PARTITION}"

_active_oci_mounts=()
mount_target_subvolumes "_active_oci_mounts" "${ROOT_PARTITION}" \
    "${BOOT_PARTITION}" "${TARGET_ROOT}" "${SWAP_SIZE_GIB}"

readonly REPO_STAGING_DIR="${TARGET_ROOT}/var/db/.repos-tmp"
mount_target_repo_staging "${REPO_STAGING_DIR}"

# === Install and Configure Gentoo ===

prepare_chroot_environment \
    --portage-conf "install" \
    "${TARGET_ROOT}" "${PROFILE}"

case "${TARGET_ARCH}" in
    arm64|aarch64)
        serial_console="ttyAMA0,115200"
        ;;
    amd64|x86_64)
        serial_console="ttyS0,115200"
        ;;
    *)
        log_error "Unsupported architecture for serial console:" \
            "${TARGET_ARCH}"
        exit 1
        ;;
esac

chroot_create_directory "${TARGET_ROOT}" "${TARGET_ROOT}/etc/kernel"
chroot_create_file "${TARGET_ROOT}" "${TARGET_ROOT}/etc/kernel/cmdline" \
    "rw console=tty0 console=${serial_console} lsm=lockdown,landlock,yama,apparmor,bpf lockdown=confidentiality"

install_packages=(
    "app-admin/ansible"
    "app-admin/sudo"
    "app-crypt/tpm2-tools"
    "app-editors/nano"
    "dev-vcs/git"
    "net-misc/networkmanager"
    "sec-policy/apparmor-d"
    "sys-apps/zram-generator"
    "sys-auth/pam_ssh_agent_auth"
    "sys-fs/btrfs-progs"
    "sys-fs/dosfstools"
    "sys-kernel/gentoo-kernel"
    "sys-kernel/installkernel"
    "sys-kernel/linux-firmware"
    "sys-process/audit"
)

if [[ "${TARGET_ARCH}" == "amd64" || "${TARGET_ARCH}" == "x86_64" ]]; then
    install_packages+=("sys-firmware/intel-microcode")
fi

IFS=" "
chroot_run "${TARGET_ROOT}" '
    emerge --deep --jobs="$(nproc)" --newuse --update @world \
        '"${install_packages[*]}"'
    emerge --depclean
    '
IFS=$'\n\t'

generate_target_fstab "${TARGET_ROOT}" "${ROOT_UUID}" "${BOOT_UUID}" \
    "${SWAP_SIZE_GIB}"

finalize_target_portage "${TARGET_ROOT}" "${PROFILE}" "move" \
    "${REPO_STAGING_DIR}"
unmount_target_repo_staging "${REPO_STAGING_DIR}"

unmount_binary_packages

# === Systemd, Bootloader, and Provisioning ===

chroot_run "${TARGET_ROOT}" '
    systemctl preset-all
    bootctl --no-variables install
    '

run_verified_ansible "${TARGET_ROOT}"

chroot_run \
    --env "IMAGE_SSH_PUBLIC_KEY=${IMAGE_SSH_PUBLIC_KEY}" \
    --env "IMAGE_USER=${IMAGE_USER}" \
    "${TARGET_ROOT}" '
    passwd --lock "root"
    useradd --create-home --groups wheel --shell /bin/bash \
        --user-group "${IMAGE_USER}"
    IFS=: read -r _ _ _ _ _ home_dir _ <<< "$(getent passwd "${IMAGE_USER}")"
    mkdir --parents "${home_dir}/.ssh"
    chmod 0700 "${home_dir}/.ssh"
    printf "%s\n" "${IMAGE_SSH_PUBLIC_KEY}" \
        > "${home_dir}/.ssh/authorized_keys"
    chmod 0600 "${home_dir}/.ssh/authorized_keys"
    chown --recursive "${IMAGE_USER}:${IMAGE_USER}" "${home_dir}/.ssh"
    '
unset IMAGE_SSH_PUBLIC_KEY

# Remove machine-specific files so the image can be reused.
log_info "Removing machine-specific identifiers from image"
chroot_create_empty_file "${TARGET_ROOT}" "${TARGET_ROOT}/etc/machine-id"
chroot_remove "${TARGET_ROOT}" "${TARGET_ROOT}/var/lib/dbus/machine-id"
chroot_remove "${TARGET_ROOT}" "${TARGET_ROOT}/etc/hostname"
chroot_remove "${TARGET_ROOT}" "${TARGET_ROOT}/root/.ansible"
validate_chroot_path "${TARGET_ROOT}" "${TARGET_ROOT}/etc/ssh"
for path in "${TARGET_ROOT}"/etc/ssh/ssh_host_*; do
    if [[ -e "${path}" || -L "${path}" ]]; then
        chroot_remove "${TARGET_ROOT}" "${path}"
    fi
done

# === Unmount and Convert Disk Image ===

finalize_target_image "${TARGET_ROOT}" "_active_oci_mounts" "${loop_dev}"

parsed_profile="$(parse_profile "${PROFILE}")"
IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
profile_name="${repo_profile//\//-}"
date_tag="$(date --utc +"%Y%m%d")"
image_filename="oci-${profile_name}-${date_tag}.qcow2"
output_dir="${OCI_DIR}/output"
create_directory "${output_dir}"
image_file="${output_dir}/${image_filename}"

raw_allocated_size="$(du --human-readable "${RAW_IMAGE}" | awk '{print $1}')"
log_info "Raw disk image allocated size before packaging: ${raw_allocated_size}"

log_info "Converting raw disk image to ${image_file}"
package_start="$(date +%s)"
qemu-img convert -c -m 16 -W -f raw -O qcow2 "${RAW_IMAGE}" "${image_file}"
package_elapsed="$(( $(date +%s) - package_start ))"
archive_size="$(du --human-readable "${image_file}" | awk '{print $1}')"
log_info "Packaged ${image_file} (${archive_size}) in ${package_elapsed}s"

image_sig_file="${image_file}.sig"
sign_file "${image_file}" "${image_sig_file}"

upload_to_storageto "${image_file}" "${image_sig_file}"

force_remove "${image_file}"
force_remove "${image_sig_file}"
force_remove "${RAW_IMAGE}"
force_remove "${TARGET_ROOT}"
force_remove "${OCI_DIR}"

log_info "Oracle Cloud image build finished."
