# Sourced by build/CI scripts
# (bootstrap.sh, build.sh, build-gce.sh, build-install.sh, build-oci.sh,
# build-ps4.sh, update.sh).
# Requires lib/common.sh to be loaded.

_build_lib_dir="${BASH_SOURCE[0]%/*}"
if [[ "${_build_lib_dir}" == "${BASH_SOURCE[0]}" ]]; then
    _build_lib_dir="."
fi

if [[ ! -v _COMMON_SH_INCLUDED ]]; then
    # shellcheck source=common.sh
    source "${_build_lib_dir}/common.sh"
fi

if [[ ! -v _BUILD_SH_INCLUDED ]]; then
    readonly _BUILD_SH_INCLUDED=1
fi

required_commands+=(
    "aria2c"
    "awk"
    "basename"
    "btrfs"
    "cat"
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
    "setsid"
    "sleep"
    "sort"
    "sudo"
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

for _build_module in \
    "logs.sh" \
    "keys.sh" \
    "stages.sh" \
    "binpkgs-mount.sh" \
    "binpkgs-upload.sh" \
    "criu-timeout.sh" \
    "criu.sh" \
    "lifecycle.sh"; do
    # shellcheck disable=SC1090
    source "${_build_lib_dir}/build/${_build_module}"
done
unset _build_lib_dir _build_module

register_failure_hook upload_portage_failure_logs
