# Caller scripts declare a required_commands=() array first,
# and then source this file. This += appends these base requirements to the
# caller's array. The caller can then add its own specifics.
_common_lib_dir="${BASH_SOURCE[0]%/*}"
if [[ "${_common_lib_dir}" == "${BASH_SOURCE[0]}" ]]; then
    _common_lib_dir="."
fi
if [[ ! -v _CORE_SH_INCLUDED ]]; then
    # shellcheck source=./core.sh
    source "${_common_lib_dir}/core.sh"
fi

required_commands+=(
    "awk"
    "basename"
    "btrfs"
    "cat"
    "chattr"
    "chmod"
    "chown"
    "cp"
    "cryptsetup"
    "df"
    "dirname"
    "env"
    "find"
    "git"
    "gpg"
    "gpgconf"
    "ln"
    "losetup"
    "mkdir"
    "mknod"
    "mktemp"
    "mount"
    "mv"
    "openssl"
    "partx"
    "pivot_root" # Required by lib/common/chroot.sh unshare payload
    "python3"
    "rclone"
    "readlink"
    "realpath"
    "rm"
    "rmdir"
    "shred"
    "sleep"
    "stat"
    "tar"
    "udevadm"
    "umount"
    "unshare"
    "zstd" # Required by lib/common/archive.sh tar compression
)

readonly _COMMON_SH_INCLUDED=1
env_file="${WORK_DIR}/.env"
if [[ -f "${env_file}" ]]; then
    # Preserve environment variables already set before sourcing .env so
    # caller/CI secrets take precedence over values in the .env file.
    declare -A _preserved_env=()
    while IFS= read -r _var_name; do
        if [[ -n "${_var_name}" && -n "${!_var_name}" ]]; then
            _preserved_env["${_var_name}"]="${!_var_name}"
        fi
    # lint: allow-unchecked (trivial builtin compgen -e producer)
    done < <(compgen -e)

    # shellcheck disable=SC1090
    source "${env_file}"

    for _var_name in "${!_preserved_env[@]}"; do
        printf -v "${_var_name}" '%s' "${_preserved_env[${_var_name}]}"
        export "${_var_name?}"
    done
    unset _preserved_env _var_name
fi
unset env_file
# shellcheck source=../config/env
source "${WORK_DIR}/config/env"
# shellcheck disable=SC2034
readonly GENTOO_MIRROR_URL REPOS BINPKG_REPOS ANSIBLE_PULL_URL \
    S3_ACCESS_KEY_ID S3_REGION S3_ENDPOINT S3_BUCKET_NAME IMAGE_USER
readonly BUILD_DIR="${WORK_DIR}/build"
# shellcheck disable=SC2034
readonly LOCAL_REPOS_DIR="${BUILD_DIR}/repos"
# shellcheck disable=SC2034
readonly PORTAGE_GPG_DIR="/var/lib/portage/gnupg-sign"
# shellcheck disable=SC2034
readonly PORTAGE_SECUREBOOT_DIR="/var/lib/portage/secureboot"
# shellcheck disable=SC2034
readonly GENTOO_RELEASE_KEY_FILE="${WORK_DIR}/keys/gentoo-release.asc"
# shellcheck disable=SC2034
readonly GITHUB_PUBLIC_KEY_FILE="${WORK_DIR}/keys/github.asc"
# shellcheck disable=SC2034
readonly REPO_PUBLIC_KEY_FILE="${WORK_DIR}/keys/repo.asc"
# shellcheck disable=SC2034
readonly SIGNING_PUBLIC_KEY_FILE="${WORK_DIR}/keys/signing.asc"
# shellcheck disable=SC2034
readonly SECUREBOOT_CERT_FILE="${WORK_DIR}/keys/secureboot.pem"

for _common_module in \
    "fs.sh" \
    "archive.sh" \
    "resources.sh" \
    "repos.sh" \
    "gpg.sh" \
    "s3.sh" \
    "portage.sh" \
    "chroot.sh" \
    "ansible.sh" \
    "target.sh"; do
    # shellcheck disable=SC1090
    source "${_common_lib_dir}/common/${_common_module}"
done
unset _common_lib_dir _common_module

# shellcheck disable=SC2034
readonly _CHROOT_DEFAULT_PATH \
    BOOT_MOUNT_OPTIONS BTRFS_BASE_OPTS ROOT_MOUNT_OPTIONS HOME_MOUNT_OPTIONS \
    VAR_LOG_MOUNT_OPTIONS VAR_TMP_MOUNT_OPTIONS PORTAGE_TMP_MOUNT_OPTIONS \
    VAR_CACHE_BINPKGS_MOUNT_OPTIONS VAR_CACHE_BINHOST_MOUNT_OPTIONS \
    SWAP_MOUNT_OPTIONS

trap managed_cleanup_all "EXIT"
