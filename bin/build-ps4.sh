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
    "realpath"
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

check_root
check_required_commands

# Re-execute in a private mount namespace so image creation mounts remain
# isolated from the build runner host.
if [[ "${_PS4_UNSHARED:-0}" != "1" ]]; then
    exec unshare --mount --propagation private \
        env _PS4_UNSHARED=1 "$0" "${@}"
fi

start_binary_packages_mount "${PROFILE}"

readonly DISK_SIZE_GIB=10
readonly PS4_DIR="${BUILD_DIR}/ps4"
readonly RAW_DIR="${PS4_DIR}/raw"
readonly RAW_IMAGE="${RAW_DIR}/linux.img"
readonly TARGET_ROOT="${BUILD_DIR}/target"
readonly OUTPUT_FILE="${PS4_DIR}/linux.img.tar.zst"
readonly OUTPUT_SIG_FILE="${OUTPUT_FILE}.sig"

# === Create Raw Btrfs Disk Image ===

create_directory "${RAW_DIR}"
truncate --size "${DISK_SIZE_GIB}G" "${RAW_IMAGE}"

managed_losetup attach "${RAW_IMAGE}" loop_dev
udevadm settle

# Format directly without a partition table because thebe-initramfs mounts
# /ps4hdd/app/linux.img directly with `mount -o loop`.
mkfs.btrfs --force --label="PS4LINUX" "${loop_dev}"

udevadm settle

ROOT_UUID="$(blkid --match-tag=UUID --output=value "${loop_dev}")"
if [[ -z "${ROOT_UUID}" ]]; then
    log_error "Failed to determine root UUID for ${loop_dev}"
    exit 1
fi
readonly ROOT_UUID

prepare_target_subvolumes "${loop_dev}"
_active_ps4_mounts=()
mount_target_subvolumes "_active_ps4_mounts" "${loop_dev}" "" \
    "${TARGET_ROOT}"

readonly REPO_STAGING_DIR="${TARGET_ROOT}/var/db/.repos-tmp"
mount_target_repo_staging "${REPO_STAGING_DIR}"

# === Environment Preparation ===

prepare_chroot_environment \
    --portage-conf "install" \
    "${TARGET_ROOT}" "${PROFILE}"

# === Build Rootfs ===

install_packages=(
    "app-admin/ansible"
    "app-admin/sudo"
    "app-editors/nano"
    "dev-vcs/git"
    "net-misc/networkmanager"
    "sec-policy/apparmor-d"
    "sys-apps/zram-generator"
    "sys-auth/pam_ssh_agent_auth"
    "sys-fs/btrfs-progs"
    "sys-fs/dosfstools"
    "sys-process/audit"
)

IFS=" "
chroot_run "${TARGET_ROOT}" '
    emerge --deep --jobs="$(nproc)" --newuse --update @world \
        '"${install_packages[*]}"'
    emerge --depclean
    systemctl preset-all
    '
IFS=$'\n\t'

run_verified_ansible "${TARGET_ROOT}"

chroot_run "${TARGET_ROOT}" '
    passwd --delete "root"
    '

generate_target_fstab "${TARGET_ROOT}" "${ROOT_UUID}" ""

# Workaround for the author's TV only.
monitors_xml='<monitors version="2">
  <configuration>
    <layoutmode>logical</layoutmode>
    <logicalmonitor>
      <x>0</x>
      <y>0</y>
      <scale>1</scale>
      <primary>yes</primary>
      <monitor>
        <monitorspec>
          <connector>HDMI-1</connector>
          <vendor>GSM</vendor>
          <product>LG TV</product>
          <serial>0x01010101</serial>
        </monitorspec>
        <mode>
          <width>1920</width>
          <height>1080</height>
          <rate>60.000</rate>
        </mode>
      </monitor>
    </logicalmonitor>
  </configuration>
</monitors>'
chroot_create_directory "${TARGET_ROOT}" "${TARGET_ROOT}/etc/xdg"
chroot_create_file "${TARGET_ROOT}" "${TARGET_ROOT}/etc/xdg/monitors.xml" \
    "${monitors_xml}"
chroot_create_directory "${TARGET_ROOT}" "${TARGET_ROOT}/etc/skel/.config"
chroot_create_file "${TARGET_ROOT}" \
    "${TARGET_ROOT}/etc/skel/.config/monitors.xml" "${monitors_xml}"

# PS4 display driver lacks atomic mode-setting and a KMS cursor plane; force
# Mutter to composite the cursor into the primary framebuffer so KMS capture
# tools (e.g. Sunshine) include the pointer.
mutter_cursor_env='# PS4 display driver lacks atomic KMS / cursor plane.
# Composite cursor in software so KMS capture includes the pointer.
MUTTER_DEBUG_DISABLE_HW_CURSORS=1'
chroot_create_directory "${TARGET_ROOT}" "${TARGET_ROOT}/etc/environment.d"
chroot_create_file "${TARGET_ROOT}" \
    "${TARGET_ROOT}/etc/environment.d/99-ps4-mutter-cursor.conf" \
    "${mutter_cursor_env}"

configure_portage_profile "${TARGET_ROOT}" "${PROFILE}"
configure_portage_overlay_masks "${TARGET_ROOT}"
unmount_repos
persist_ebuild_repositories "${TARGET_ROOT}" "move" "${REPO_STAGING_DIR}"
unmount_target_repo_staging "${REPO_STAGING_DIR}"
chroot_create_directory "${TARGET_ROOT}" "${TARGET_ROOT}/etc/portage"
chroot_create_empty_file "${TARGET_ROOT}" \
    "${TARGET_ROOT}/etc/portage/make.conf"

# === Chroot Cleanup ===

unmount_binary_packages

validate_chroot_path "${TARGET_ROOT}" "${TARGET_ROOT}/etc"
force_remove "${TARGET_ROOT}/etc/resolv.conf"
create_symbolic_link "/run/systemd/resolve/stub-resolv.conf" \
    "${TARGET_ROOT}/etc/resolv.conf"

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

# === Unmount and Package Image Archive ===

finalize_target_image "${TARGET_ROOT}" "_active_ps4_mounts" "${loop_dev}"

raw_allocated_size="$(du --human-readable "${RAW_IMAGE}" | awk '{print $1}')"
log_info "Raw disk image allocated size before packaging: ${raw_allocated_size}"

log_info "Compressing raw disk image into ${OUTPUT_FILE}"
package_start="$(date +%s)"
write_and_sign_stream "${OUTPUT_FILE}" "${OUTPUT_SIG_FILE}" \
    package_sparse_image "${RAW_IMAGE}" -
package_elapsed="$(( $(date +%s) - package_start ))"
archive_size="$(du --human-readable "${OUTPUT_FILE}" | awk '{print $1}')"
log_info "Packaged ${OUTPUT_FILE} (${archive_size}) in ${package_elapsed}s"

# === Upload ===

upload_to_storageto "${OUTPUT_FILE}" "${OUTPUT_SIG_FILE}"

force_remove "${OUTPUT_FILE}"
force_remove "${OUTPUT_SIG_FILE}"
force_remove "${RAW_IMAGE}"
force_remove "${TARGET_ROOT}"
force_remove "${PS4_DIR}"

log_info "PS4 image build finished."
