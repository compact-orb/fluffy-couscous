#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "awk"
    "date"
    "dirname"
    "du"
    "mkfs.fat"
    "mksquashfs"
    "realpath"
    "sed"
    "truncate"
    "xorriso"
)

source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/common.sh")"
source "${WORK_DIR}/lib/build.sh"
source "${WORK_DIR}/lib/storageto.sh"

cli_define_option "PROFILE" "-p|--profile" \
    "Profile in repository:profile format" 1

cli_parse "${@}"
readonly PROFILE
TARGET_ARCH="$(get_profile_arch "${PROFILE}")"
EFI_ARCH="$(get_efi_arch "${TARGET_ARCH}")"
readonly TARGET_ARCH EFI_ARCH

check_root
check_required_commands
reexec_private_mount_namespace "_INSTALL_ISO_UNSHARED" "$0" "${@}"
readonly STAGE_DIR="${BUILD_DIR}/stage"
readonly ESP_MOUNT_DIR="${BUILD_DIR}/esp"
readonly ESP_IMG="${BUILD_DIR}/esp.img"
readonly ISO_DIR="${BUILD_DIR}/iso"
readonly ISO_VOLID="INSTALL"
parsed_profile="$(parse_profile "${PROFILE}")"
IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
date_tag="$(date --utc +%Y%m%d)"
readonly ISO_FILE="${BUILD_DIR}/install-${repo_profile//\//-}-${date_tag}.iso"
readonly ISO_SIG_FILE="${ISO_FILE}.sig"
unset parsed_profile repo_profile date_tag

# === Environment Preparation ===

prepare_chroot_environment \
    --portage-conf "install" \
    "${STAGE_DIR}" "${PROFILE}"

chroot_create_directory "${STAGE_DIR}" "${STAGE_DIR}/boot/loader/entries"
chroot_create_empty_file "${STAGE_DIR}" "${STAGE_DIR}/etc/machine-id"

# Configure dracut for live booting with dmsquash-live module to mount the
# SquashFS root filesystem from CD/USB media.
chroot_create_directory "${STAGE_DIR}" "${STAGE_DIR}/etc/dracut.conf.d"
chroot_create_file "${STAGE_DIR}" \
    "${STAGE_DIR}/etc/dracut.conf.d/install.conf" \
    'hostonly="no"
add_dracutmodules+=" dmsquash-live "'

# Configure live kernel command line: specify CDLABEL to locate live media,
# enable writable overlayfs, and security LSM order.
chroot_create_directory "${STAGE_DIR}" "${STAGE_DIR}/etc/kernel"
cmdline="root=live:CDLABEL=${ISO_VOLID} rd.live.overlay.overlayfs=1"
cmdline+=" lsm=lockdown,landlock,yama,apparmor,bpf lockdown=confidentiality"
chroot_create_file "${STAGE_DIR}" "${STAGE_DIR}/etc/kernel/cmdline" "${cmdline}"

# === Build Install ===

# Install live environment packages. Delete root password to allow
# passwordless console login, enable NetworkManager, and record system state.
install_packages=(
    "app-admin/sudo"
    "app-arch/7zip"
    "app-crypt/tpm2-tools"
    "app-editors/nano"
    "dev-vcs/git"
    "net-misc/networkmanager"
    "net-misc/rclone"
    "sys-apps/apparmor-utils"
    "sys-apps/fwupd"
    "sys-auth/polkit"
    "sys-boot/shim"
    "sys-fs/btrfs-progs"
    "sys-fs/dosfstools"
    "sys-fs/e2fsprogs"
    "sys-fs/xfsprogs"
    "sys-kernel/gentoo-kernel"
    "sys-kernel/installkernel"
    "sys-kernel/linux-firmware"
)

if [[ "${TARGET_ARCH}" == "amd64" || "${TARGET_ARCH}" == "x86_64" ]]; then
    install_packages+=("sys-boot/mokutil")
    install_packages+=("sys-firmware/intel-microcode")
    install_packages+=("sys-firmware/sof-firmware")
fi

IFS=" "
chroot_run "${STAGE_DIR}" '
    emerge --buildpkg=n --jobs="$(nproc)" --usepkgonly \
        '"${install_packages[*]}"'
    emerge --depclean
    passwd --delete "root"
    systemctl disable systemd-networkd.service \
        systemd-networkd-wait-online.service
    systemctl enable NetworkManager.service \
        NetworkManager-wait-online.service systemd-resolved.service
    /usr/lib/systemd/systemd-update-done
    '
IFS=$'\n\t'

# Point resolv.conf to systemd-resolved stub listener for DNS resolution.
validate_chroot_path "${STAGE_DIR}" "${STAGE_DIR}/etc"
force_remove "${STAGE_DIR}/etc/resolv.conf"
create_symbolic_link "/run/systemd/resolve/stub-resolv.conf" \
    "${STAGE_DIR}/etc/resolv.conf"

# === Chroot Cleanup ===

unmount_repos

remove_portage_configuration "${STAGE_DIR}"

unmount_binary_packages

# === EFI Partition Setup ===

log_info "Creating EFI Partition"

# Set up UEFI bootloader directory on ESP. Copy signed systemd-boot to
# grub<arch>.efi because standard Microsoft-signed Shim chainloads it.
esp_boot_dir="${STAGE_DIR}/boot/EFI/BOOT"
shim_dir="${STAGE_DIR}/usr/share/shim"
systemd_boot_efi=\
"${STAGE_DIR}/usr/lib/systemd/boot/efi/systemd-boot${EFI_ARCH}.efi.signed"

chroot_create_directory "${STAGE_DIR}" "${esp_boot_dir}"

validate_chroot_read_path "${STAGE_DIR}" "${shim_dir}/BOOT${EFI_ARCH^^}.EFI"
chroot_install_file "${STAGE_DIR}" "${shim_dir}/BOOT${EFI_ARCH^^}.EFI" \
    "${esp_boot_dir}/BOOT${EFI_ARCH^^}.EFI"
if [[ -f "${shim_dir}/mm${EFI_ARCH}.efi" ]]; then
    validate_chroot_read_path "${STAGE_DIR}" "${shim_dir}/mm${EFI_ARCH}.efi"
    chroot_install_file "${STAGE_DIR}" "${shim_dir}/mm${EFI_ARCH}.efi" \
        "${esp_boot_dir}/mm${EFI_ARCH}.efi"
fi
validate_chroot_read_path "${STAGE_DIR}" "${systemd_boot_efi}"
chroot_install_file "${STAGE_DIR}" "${systemd_boot_efi}" \
    "${esp_boot_dir}/grub${EFI_ARCH}.efi"
unset esp_boot_dir shim_dir systemd_boot_efi

# systemd-boot loader entry paths are relative to the ESP root, not /boot.
validate_chroot_path "${STAGE_DIR}" "${STAGE_DIR}/boot/loader/entries"
for entry_conf in "${STAGE_DIR}"/boot/loader/entries/*.conf; do
    if [[ -e "${entry_conf}" || -L "${entry_conf}" ]]; then
        validate_chroot_path "${STAGE_DIR}" "${entry_conf}"
        if [[ -L "${entry_conf}" ]]; then
            log_error "Refusing symlink loader entry: ${entry_conf}"
            exit 1
        fi
        if [[ ! -f "${entry_conf}" ]]; then
            log_error "Refusing non-regular loader entry: ${entry_conf}"
            exit 1
        fi
        sed --in-place 's| /boot/| /|g' "${entry_conf}"
    fi
done
unset entry_conf

install_secureboot_cert "${STAGE_DIR}"

# Calculate required ESP FAT32 size with 3% headroom, enforcing 35MB minimum.
chroot_validate_tree "${STAGE_DIR}" "${STAGE_DIR}/boot"
esp_size_mb=$(du --summarize --block-size="1M" "${STAGE_DIR}/boot" | \
    awk '{
        size = int($1 * 1.03) + 2
        print (size < 35 ? 35 : size)
    }')
force_remove "${ESP_IMG}"
truncate --size="${esp_size_mb}M" "${ESP_IMG}"
mkfs.fat -F 32 "${ESP_IMG}"

_active_esp_mounts=()
create_directory "${ESP_MOUNT_DIR}"
managed_mount "_active_esp_mounts" "${ESP_IMG}" "${ESP_MOUNT_DIR}"
recursive_copy "${STAGE_DIR}/boot/." "${ESP_MOUNT_DIR}"
managed_unmount_all "_active_esp_mounts"
force_remove "${ESP_MOUNT_DIR}"

# === Bundle Installer into Image ===

log_info "Bundling installer into image"
readonly INSTALLER_TARGET_DIR="${STAGE_DIR}/opt/fluffy-couscous"
chroot_create_directory "${STAGE_DIR}" "${INSTALLER_TARGET_DIR}"
for dir in "bin" "config" "lib" "keys" "portage"; do
    if [[ -d "${WORK_DIR}/${dir}" ]]; then
        chroot_create_directory "${STAGE_DIR}" "${INSTALLER_TARGET_DIR}/${dir}"
        recursive_copy "${WORK_DIR}/${dir}/." "${INSTALLER_TARGET_DIR}/${dir}"
    fi
done

# Create symlink so user can run install.sh directly from PATH
chroot_create_directory "${STAGE_DIR}" "${STAGE_DIR}/usr/local/bin"
create_symbolic_link "/opt/fluffy-couscous/bin/install.sh" \
    "${STAGE_DIR}/usr/local/bin/install.sh"

# Write a stripped .env with only the read-only S3 secret. All non-secret
# settings and public keys/certificates are bundled from config/ and keys/.
chroot_create_file "${STAGE_DIR}" "${INSTALLER_TARGET_DIR}/.env" \
    "S3_RO_SECRET_ACCESS_KEY=\"${S3_RO_SECRET_ACCESS_KEY:-}\"" "0600"

# === Build SquashFS Image ===

# Compress root filesystem into SquashFS image with zstd, excluding /boot
# (placed on the ESP image) and ephemeral files/caches.
log_info "Creating SquashFS image"
create_directory "${ISO_DIR}/LiveOS"
squashfs_img="${ISO_DIR}/LiveOS/squashfs.img"
squashfs_start="$(date +%s)"
mksquashfs "${STAGE_DIR}" "${squashfs_img}" \
    -Xcompression-level "9" -b "1M" -comp "zstd" -noappend \
    -wildcards \
    -e "boot/*" \
    -e "etc/dracut.conf.d" \
    -e "etc/kernel" \
    -e "root/*" \
    -e "tmp/*" \
    -e "var/cache/*" \
    -e "var/lib/systemd/catalog/database" \
    -e "var/log/*" \
    -e "var/tmp/*"
squashfs_elapsed="$(( $(date +%s) - squashfs_start ))"
squashfs_size="$(du --human-readable "${squashfs_img}" | awk '{print $1}')"
log_info \
    "Created ${squashfs_img} (${squashfs_size}) in ${squashfs_elapsed}s"
unset squashfs_img squashfs_start squashfs_elapsed squashfs_size

# === Build ISO Image ===

# Generate hybrid UEFI bootable ISO with xorriso, embedding the ESP image as
# partition 2 (type 0xef) for native UEFI boot from CD/USB.
log_info "Building ISO image"
force_remove "${ISO_FILE}"
xorriso \
    -outdev "${ISO_FILE}" \
    -append_partition "2" "0xef" "${ESP_IMG}" \
    -boot_image "any" "appended_part_as=gpt" \
    -boot_image "any" "efi_path=--interval:appended_partition_2:all::" \
    -boot_image "any" "emul_type=no_emulation" \
    -boot_image "any" "partition_cyl_align=all" \
    -boot_image "any" "partition_offset=16" \
    -compliance "iso_9660_level=3" \
    -map "${ISO_DIR}" "/" \
    -volid "${ISO_VOLID}"

force_remove "${ESP_IMG}"
force_remove "${ISO_DIR}"
force_remove "${STAGE_DIR}"

# === Upload ISO Image and Signature ===

sign_file "${ISO_FILE}" "${ISO_SIG_FILE}"

upload_to_storageto "${ISO_FILE}" "${ISO_SIG_FILE}"

force_remove "${ISO_FILE}"
force_remove "${ISO_SIG_FILE}"
