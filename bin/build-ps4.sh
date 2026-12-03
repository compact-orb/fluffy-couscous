#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "awk"
    "chmod"
    "date"
    "dirname"
    "realpath"
    "sed"
    "tar"
    "xz"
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
readonly STAGE_DIR="${BUILD_DIR}/stage"
readonly OUTPUT_FILE="${BUILD_DIR}/distro.tar.xz"
readonly OUTPUT_SIG_FILE="${OUTPUT_FILE}.sig"

# === Environment Preparation ===

fetch_project_stage "${STAGE_DIR}" "${PROFILE}" "stage3"

configure_portage "${STAGE_DIR}" "${PROFILE}" "install"

mount_repos "${STAGE_DIR}"

mount_binary_packages "${STAGE_DIR}" "${PROFILE}"

create_empty_file "${STAGE_DIR}/etc/machine-id"

# === Build Rootfs ===

install_packages=(
    "app-admin/ansible"
    "app-admin/sudo"
    "app-editors/nano"
    "dev-vcs/git"
    "net-misc/networkmanager"
    "sec-policy/apparmor-d"
    "sys-apps/zram-generator"
    "sys-fs/btrfs-progs"
    "sys-fs/dosfstools"
    "sys-process/audit"
)

chroot_run "${STAGE_DIR}" '
    emerge --jobs="$(nproc)" --buildpkg=n --usepkgonly \
        '"${install_packages[*]}"'
    emerge --depclean
    systemctl preset-all
    ansible-pull --url="'"${ANSIBLE_PULL_URL}"'"
    passwd --delete "root"
    systemctl disable systemd-networkd.service \
        systemd-networkd-wait-online.service
    systemctl enable NetworkManager.service \
        NetworkManager-wait-online.service systemd-resolved.service
    /usr/lib/systemd/systemd-update-done
    '

finalize_target_portage "${STAGE_DIR}" "${PROFILE}"

# === Chroot Cleanup ===

unmount_binary_packages

force_remove "${STAGE_DIR}/etc/resolv.conf"
create_symbolic_link "/run/systemd/resolve/stub-resolv.conf" \
    "${STAGE_DIR}/etc/resolv.conf"

# Remove machine-specific identifiers so the tarball is reusable.
force_remove "${STAGE_DIR}/var/lib/dbus/machine-id"
force_remove "${STAGE_DIR}/etc/hostname"
force_remove "${STAGE_DIR}/root/.ansible"
for path in "${STAGE_DIR}"/etc/ssh/ssh_host_*; do
    if [[ -e "${path}" || -L "${path}" ]]; then
        force_remove "${path}"
    fi
done

# === Archive ===

export TAR_COMPRESS_PROGRAM='xz --threads=0 -9'
tar_create "${OUTPUT_FILE}" "${STAGE_DIR}" \
    --exclude="./boot/*" \
    --exclude="./etc/dracut.conf.d" \
    --exclude="./etc/kernel" \
    --exclude="./etc/portage" \
    --exclude="./etc/machine-id" \
    --exclude="./etc/resolv.conf" \
    --exclude="./lib/firmware/*" \
    --exclude="./root/*" \
    --exclude="./tmp/*" \
    --exclude="./usr/lib/firmware/*" \
    --exclude="./var/cache/*" \
    --exclude="./var/db/repos" \
    --exclude="./var/lib/systemd/catalog/database" \
    --exclude="./var/log/*" \
    --exclude="./var/tmp/*" \
    --exclude=".${PORTAGE_GPG_DIR}" \
    --exclude=".${PORTAGE_SECUREBOOT_DIR}" \
    "."

# === Upload ===

sign_file "${OUTPUT_FILE}" "${OUTPUT_SIG_FILE}"

upload_to_storageto "${OUTPUT_FILE}"
upload_to_storageto "${OUTPUT_SIG_FILE}"

force_remove "${OUTPUT_FILE}"
force_remove "${OUTPUT_SIG_FILE}"
force_remove "${STAGE_DIR}"
