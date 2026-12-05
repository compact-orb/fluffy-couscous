#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "blkid"
    "btrfs"
    "dirname"
    "env"
    "fstrim"
    "mkfs.btrfs"
    "realpath"
    "tar"
    "truncate"
    "udevadm"
    "unshare"
    "zstd"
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

readonly DISK_SIZE_GIB=10
readonly PS4_DIR="${BUILD_DIR}/ps4"
readonly RAW_DIR="${PS4_DIR}/raw"
readonly RAW_IMAGE="${RAW_DIR}/linux.img"
readonly TARGET_ROOT="${BUILD_DIR}/target"
readonly OUTPUT_FILE="${PS4_DIR}/linux.img.tar.zst"
readonly OUTPUT_SIG_FILE="${OUTPUT_FILE}.sig"

mount_ps4_subvolumes() {
    local array_name="${1}"
    local root_target_dev="${2}"
    local target_root="${3}"
    log_info "Mounting PS4 target subvolumes to ${target_root}"

    create_directory "${target_root}"
    managed_mount "${array_name}" \
        --options "${ROOT_MOUNT_OPTIONS},subvol=@" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}"

    create_directory "${target_root}/home"
    managed_mount "${array_name}" \
        --options "${HOME_MOUNT_OPTIONS},subvol=@home" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/home"

    create_directory "${target_root}/var/log"
    managed_mount "${array_name}" \
        --options "${VAR_LOG_MOUNT_OPTIONS},subvol=@var_log" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/log"

    create_directory "${target_root}/var/tmp"
    managed_mount "${array_name}" \
        --options "${VAR_TMP_MOUNT_OPTIONS},subvol=@var_tmp" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/tmp"
    chmod 1777 "${target_root}/var/tmp"

    create_directory "${target_root}/var/tmp/portage"
    managed_mount "${array_name}" \
        --options "${PORTAGE_TMP_MOUNT_OPTIONS},subvol=@var_tmp_portage" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/tmp/portage"
    chmod 0775 "${target_root}/var/tmp/portage"

    create_directory "${target_root}/var/cache/binpkgs"
    managed_mount "${array_name}" \
        --options \
        "${VAR_CACHE_BINPKGS_MOUNT_OPTIONS},subvol=@var_cache_binpkgs" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/cache/binpkgs"
    chmod 0755 "${target_root}/var/cache/binpkgs"

    create_directory "${target_root}/var/cache/binhost"
    managed_mount "${array_name}" \
        --options \
        "${VAR_CACHE_BINHOST_MOUNT_OPTIONS},subvol=@var_cache_binhost" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/cache/binhost"
    chmod 0755 "${target_root}/var/cache/binhost"
}

generate_ps4_fstab() {
    local target_root="${1}"
    local root_uuid="${2}"
    log_info "Generating fstab for ${target_root}"

    local fstab_file="${target_root}/etc/fstab"
    local portage_opts="${PORTAGE_TMP_MOUNT_OPTIONS},subvol=@var_tmp_portage"
    local binpkg_opts=\
"${VAR_CACHE_BINPKGS_MOUNT_OPTIONS},subvol=@var_cache_binpkgs"
    local binhost_opts=\
"${VAR_CACHE_BINHOST_MOUNT_OPTIONS},subvol=@var_cache_binhost"

    create_file "${fstab_file}" \
"UUID=${root_uuid} / btrfs ${ROOT_MOUNT_OPTIONS},subvol=@ 0 0
UUID=${root_uuid} /home btrfs ${HOME_MOUNT_OPTIONS},subvol=@home 0 0
UUID=${root_uuid} /var/log btrfs ${VAR_LOG_MOUNT_OPTIONS},subvol=@var_log 0 0
UUID=${root_uuid} /var/tmp btrfs ${VAR_TMP_MOUNT_OPTIONS},subvol=@var_tmp 0 0
UUID=${root_uuid} /var/tmp/portage btrfs ${portage_opts} 0 0
UUID=${root_uuid} /var/cache/binpkgs btrfs ${binpkg_opts} 0 0
UUID=${root_uuid} /var/cache/binhost btrfs ${binhost_opts} 0 0
tmpfs /tmp tmpfs defaults,noatime,nodev,nosuid,noexec,mode=1777 0 0
tmpfs /dev/shm tmpfs defaults,noatime,nodev,nosuid,noexec 0 0"
}

# === Create Raw Btrfs Disk Image ===

create_directory "${RAW_DIR}"
truncate --size "${DISK_SIZE_GIB}G" "${RAW_IMAGE}"

managed_losetup attach "${RAW_IMAGE}" loop_dev
udevadm settle

# Format directly without a partition table because thebe-initramfs mounts
# /ps4hdd/app/linux.img directly with `mount -o loop`.
mkfs.btrfs --force --label="PS4LINUX" "${loop_dev}"

readonly ROOT_UUID="$(blkid --match-tag=UUID --output=value "${loop_dev}")"

prepare_target_subvolumes "${loop_dev}"
_active_ps4_mounts=()
mount_ps4_subvolumes "_active_ps4_mounts" "${loop_dev}" "${TARGET_ROOT}"

# === Environment Preparation ===

fetch_project_stage "${TARGET_ROOT}" "${PROFILE}" "stage3"

configure_portage "${TARGET_ROOT}" "${PROFILE}" "install"

mount_repos "${TARGET_ROOT}"

mount_binary_packages "${TARGET_ROOT}" "${PROFILE}"

# === Build Rootfs ===

install_packages=(
    "app-admin/ansible"
    "app-admin/sudo"
    "app-editors/nano"
    "dev-vcs/git"
    "net-misc/networkmanager"
    "sec-policy/apparmor-d"
    "sys-apps/zram-generator"
    "sys-boot/plymouth"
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
    ansible-pull --url="'"${ANSIBLE_PULL_URL}"'"
    passwd --delete "root"
    '
IFS=$'\n\t'

generate_ps4_fstab "${TARGET_ROOT}" "${ROOT_UUID}"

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
create_directory "${TARGET_ROOT}/etc/xdg"
create_file "${TARGET_ROOT}/etc/xdg/monitors.xml" "${monitors_xml}"
create_directory "${TARGET_ROOT}/etc/skel/.config"
create_file "${TARGET_ROOT}/etc/skel/.config/monitors.xml" "${monitors_xml}"

configure_portage_profile "${TARGET_ROOT}" "${PROFILE}"
unmount_repos
persist_ebuild_repositories "${TARGET_ROOT}"
create_empty_file "${TARGET_ROOT}/etc/portage/make.conf"

# === Chroot Cleanup ===

unmount_binary_packages

force_remove "${TARGET_ROOT}/etc/resolv.conf"
create_symbolic_link "/run/systemd/resolve/stub-resolv.conf" \
    "${TARGET_ROOT}/etc/resolv.conf"

# Remove machine-specific files so the image can be reused.
log_info "Removing machine-specific identifiers from image"
create_empty_file "${TARGET_ROOT}/etc/machine-id"
force_remove "${TARGET_ROOT}/var/lib/dbus/machine-id"
force_remove "${TARGET_ROOT}/etc/hostname"
force_remove "${TARGET_ROOT}/root/.ansible"
for path in "${TARGET_ROOT}"/etc/ssh/ssh_host_*; do
    if [[ -e "${path}" || -L "${path}" ]]; then
        force_remove "${path}"
    fi
done

fstrim "${TARGET_ROOT}" || true

# === Unmount and Package Image Archive ===

managed_unmount_all "_active_ps4_mounts"
managed_losetup detach "${loop_dev}"

log_info "Compressing raw disk image into ${OUTPUT_FILE}"
tar \
    --create \
    --directory="${RAW_DIR}" \
    --file="${OUTPUT_FILE}" \
    --sparse \
    --use-compress-program="zstd --long --threads=0 -9" \
    "linux.img"

# === Upload ===

sign_file "${OUTPUT_FILE}" "${OUTPUT_SIG_FILE}"

upload_to_storageto "${OUTPUT_FILE}"
upload_to_storageto "${OUTPUT_SIG_FILE}"

force_remove "${OUTPUT_FILE}"
force_remove "${OUTPUT_SIG_FILE}"
force_remove "${RAW_IMAGE}"
force_remove "${TARGET_ROOT}"
force_remove "${PS4_DIR}"

log_info "PS4 image build finished."
