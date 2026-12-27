# Sourced by disk image builders and installer (build-gce.sh, build-oci.sh,
# build-ps4.sh, install.sh).
# Requires lib/common.sh to be loaded.

_image_lib_dir="${BASH_SOURCE[0]%/*}"
if [[ "${_image_lib_dir}" == "${BASH_SOURCE[0]}" ]]; then
    _image_lib_dir="."
fi

if [[ ! -v _COMMON_SH_INCLUDED ]]; then
    # shellcheck source=common.sh
    source "${_image_lib_dir}/common.sh"
fi

if [[ ! -v _IMAGE_SH_INCLUDED ]]; then
    readonly _IMAGE_SH_INCLUDED=1
fi

if [[ ! -v IMAGE_BASE_PACKAGES ]]; then
    # shellcheck disable=SC2034
    readonly -a IMAGE_BASE_PACKAGES=(
        "app-admin/ansible"
        "app-admin/sudo"
        "app-editors/nano"
        "dev-vcs/git"
        "net-misc/networkmanager"
        "sec-policy/apparmor-d"
        "sys-apps/apparmor-utils"
        "sys-apps/zram-generator"
        "sys-auth/pam_ssh_agent_auth"
        "sys-auth/polkit"
        "sys-fs/btrfs-progs"
        "sys-fs/dosfstools"
        "sys-process/audit"
    )
fi

# shellcheck source=build/image.sh
source "${_image_lib_dir}/build/image.sh"
unset _image_lib_dir
