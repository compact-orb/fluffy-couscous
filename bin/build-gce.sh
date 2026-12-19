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
    "realpath"
    "sfdisk"
    "storageto" # Required by upload_to_storageto
    "tar"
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

reexec_private_mount_namespace "_GCE_UNSHARED" "$0" "${@}"

start_binary_packages_mount "${PROFILE}"

readonly GCE_DIR="${BUILD_DIR}/gce"
readonly RAW_DIR="${GCE_DIR}/raw"
readonly RAW_IMAGE="${RAW_DIR}/disk.raw"
readonly TARGET_ROOT="${BUILD_DIR}/target"

# === Provision Raw Disk Image ===

build_cloud_disk_image --secureboot-cert \
    "${PROFILE}" "${TARGET_ARCH}" "${RAW_IMAGE}" "${TARGET_ROOT}" \
    "ttyS0,38400n8d"

# === Package Image Archive ===

parsed_profile="$(parse_profile "${PROFILE}")"
IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
profile_name="${repo_profile//\//-}"
date_tag="$(date --utc +"%Y%m%d")"
image_filename="gce-${profile_name}-${date_tag}.tar.gz"
archive_dir="${GCE_DIR}/archive"
create_directory "${archive_dir}"
image_file="${archive_dir}/${image_filename}"

raw_allocated_size="$(du --human-readable "${RAW_IMAGE}" | awk '{print $1}')"
log_info "Raw disk image allocated size before packaging: ${raw_allocated_size}"

tar_compress_args=()
if command -v pigz > /dev/null 2>&1; then
    tar_compress_args=(--sparse --use-compress-program="pigz")
else
    log_warn "pigz is not installed; falling back to single-threaded gzip"
    tar_compress_args=(--gzip --sparse)
fi

image_sig_file="${image_file}.sig"

log_info "Compressing raw disk image into ${image_file} (GNU oldgnu format)"
package_start="$(date +%s)"
write_and_sign_stream "${image_file}" "${image_sig_file}" \
    tar --create --directory="${RAW_DIR}" --file=- \
    --format=oldgnu "${tar_compress_args[@]}" "disk.raw"
package_elapsed="$(( $(date +%s) - package_start ))"
archive_size="$(du --human-readable "${image_file}" | awk '{print $1}')"
log_info "Packaged ${image_file} (${archive_size}) in ${package_elapsed}s"

upload_to_storageto "${image_file}" "${image_sig_file}"

force_remove "${image_file}"
force_remove "${image_sig_file}"
force_remove "${RAW_IMAGE}"
force_remove "${TARGET_ROOT}"
force_remove "${GCE_DIR}"

log_info "Google Cloud image build finished."
