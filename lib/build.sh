# Sourced by build/CI scripts
# (bootstrap.sh, build.sh, build-install.sh, update.sh).
# Requires lib/common.sh to be loaded.

_build_lib_dir="${BASH_SOURCE[0]%/*}"
if [[ "${_build_lib_dir}" == "${BASH_SOURCE[0]}" ]]; then
    _build_lib_dir="."
fi

if [[ ! -v _COMMON_SH_INCLUDED ]]; then
    # shellcheck source=common.sh
    source "${_build_lib_dir}/common.sh"
fi

required_commands+=(
    "aria2c"
    "awk"
    "basename"
    "btrfs"
    "cat"
    "chmod"
    "curl"
    "date"
    "dirname"
    "dmesg"
    "env"
    "find"
    "fstrim"
    "fusermount3" # Required by rclone mount
    "gpg"
    "gpgconf"
    "grep"
    "mkdir"
    "mkfifo"
    "mktemp"
    "mount"
    "nproc"
    "pivot_root"
    "python3"
    "rclone"
    "realpath"
    "rm"
    "rmdir"
    "sed"
    "setsid"
    "sleep"
    "sort"
    "sync"
    "tail"
    "tar"
    "tee"
    "tr"
    "umount"
    "uname"
    "unshare"
    "xz" # Required by tar for .tar.xz archives
    "zstd"
)

if [[ ! -v IMAGE_BASE_PACKAGES ]]; then
    # shellcheck disable=SC2034
    readonly -a IMAGE_BASE_PACKAGES=(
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
fi

for _build_module in \
    "logs.sh" \
    "keys.sh" \
    "stages.sh" \
    "images.sh" \
    "binpkgs.sh" \
    "criu.sh" \
    "lifecycle.sh"; do
    # shellcheck disable=SC1090
    source "${_build_lib_dir}/build/${_build_module}"
done
unset _build_lib_dir _build_module

register_failure_hook upload_portage_failure_logs
