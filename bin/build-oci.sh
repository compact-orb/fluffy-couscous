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
cli_define_env "IMAGE_USER" "Login username for the image" 1
cli_define_env "IMAGE_SSH_PUBLIC_KEY" \
    "SSH public key installed for IMAGE_USER" 1

cli_parse "${@}"
readonly PROFILE
TARGET_ARCH="$(get_profile_arch "${PROFILE}")"
readonly TARGET_ARCH

check_root
check_required_commands

missing_env_vars=()
if [[ -z "${IMAGE_USER:-}" ]]; then
    missing_env_vars+=("IMAGE_USER")
fi
if [[ -z "${IMAGE_SSH_PUBLIC_KEY:-}" ]]; then
    missing_env_vars+=("IMAGE_SSH_PUBLIC_KEY")
fi
if (( ${#missing_env_vars[@]} == 1 )); then
    log_error "Required environment variable is not set:" \
        "${missing_env_vars[0]}"
    exit 1
elif (( ${#missing_env_vars[@]} > 1 )); then
    log_error "Required environment variables are not set:" \
        "${missing_env_vars[0]} and ${missing_env_vars[1]}"
    exit 1
fi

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

reexec_private_mount_namespace "_OCI_UNSHARED" "$0" "${@}"

start_binary_packages_mount "${PROFILE}"

readonly OCI_DIR="${BUILD_DIR}/oci"
readonly RAW_DIR="${OCI_DIR}/raw"
readonly RAW_IMAGE="${RAW_DIR}/disk.raw"
readonly TARGET_ROOT="${BUILD_DIR}/target"

# === Provision Raw Disk Image ===

build_cloud_disk_image \
    "${PROFILE}" "${TARGET_ARCH}" "${RAW_IMAGE}" "${TARGET_ROOT}" \
    "${serial_console}"

# === Convert Disk Image ===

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
