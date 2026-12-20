# Sourced by cloud disk image scripts (build-gce.sh, build-oci.sh).
# Requires lib/common.sh, lib/build.sh, and lib/image.sh to be loaded.

_cloud_image_lib_dir="${BASH_SOURCE[0]%/*}"
if [[ "${_cloud_image_lib_dir}" == "${BASH_SOURCE[0]}" ]]; then
    _cloud_image_lib_dir="."
fi

if [[ ! -v _COMMON_SH_INCLUDED ]]; then
    # shellcheck source=common.sh
    source "${_cloud_image_lib_dir}/common.sh"
fi

if [[ ! -v _BUILD_SH_INCLUDED ]]; then
    # shellcheck source=build.sh
    source "${_cloud_image_lib_dir}/build.sh"
fi

if [[ ! -v _IMAGE_SH_INCLUDED ]]; then
    # shellcheck source=image.sh
    source "${_cloud_image_lib_dir}/image.sh"
fi

required_commands+=(
    "blkid"
    "dirname"
    "mkfs.btrfs"
    "mkfs.fat"
    "sfdisk"
    "truncate"
    "udevadm"
)

# shellcheck source=build/cloud-image.sh
source "${_cloud_image_lib_dir}/build/cloud-image.sh"
unset _cloud_image_lib_dir
