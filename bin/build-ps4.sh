#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "dirname"
    "realpath"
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

IFS=" "
chroot_run "${STAGE_DIR}" '
    emerge --deep --jobs="$(nproc)" --newuse --update @world \
        '"${install_packages[*]}"'
    emerge --depclean
    systemctl preset-all
    ansible-pull --url="'"${ANSIBLE_PULL_URL}"'"
    passwd --delete "root"
    '
IFS=$'\n\t'

configure_portage_profile "${STAGE_DIR}" "${PROFILE}"
unmount_repos
persist_ebuild_repositories "${STAGE_DIR}"
create_empty_file "${STAGE_DIR}/etc/portage/make.conf"

# === Chroot Cleanup ===

unmount_binary_packages

force_remove "${STAGE_DIR}/etc/resolv.conf"
create_symbolic_link "/run/systemd/resolve/stub-resolv.conf" \
    "${STAGE_DIR}/etc/resolv.conf"

# Remove machine-specific files so the image can be reused.
log_info "Removing machine-specific identifiers from image"
create_empty_file "${STAGE_DIR}/etc/machine-id"
force_remove "${STAGE_DIR}/var/lib/dbus/machine-id"
force_remove "${STAGE_DIR}/etc/hostname"
force_remove "${STAGE_DIR}/root/.ansible"
for path in "${STAGE_DIR}"/etc/ssh/ssh_host_*; do
    if [[ -e "${path}" || -L "${path}" ]]; then
        force_remove "${path}"
    fi
done

# === Archive ===

log_info "Creating rootfs archive"
export TAR_COMPRESS_PROGRAM='xz --threads=0'
tar_create "${OUTPUT_FILE}" "${STAGE_DIR}" \
    --exclude=".${PORTAGE_GPG_DIR}" \
    --exclude=".${PORTAGE_SECUREBOOT_DIR}" \
    --exclude="./.criu" \
    --exclude="./.oldroot" \
    --exclude="./boot/*" \
    --exclude="./etc/kernel" \
    --exclude="./etc/machine-id" \
    --exclude="./etc/resolv.conf" \
    --exclude="./root/*" \
    --exclude="./tmp/*" \
    --exclude="./var/cache/*" \
    --exclude="./var/lib/systemd/catalog/database" \
    --exclude="./var/log/*" \
    --exclude="./var/tmp/*" \
    "."

# === Upload ===

sign_file "${OUTPUT_FILE}" "${OUTPUT_SIG_FILE}"

upload_to_storageto "${OUTPUT_FILE}"
upload_to_storageto "${OUTPUT_SIG_FILE}"

force_remove "${OUTPUT_FILE}"
force_remove "${OUTPUT_SIG_FILE}"
force_remove "${STAGE_DIR}"

log_info "PS4 image build finished."
