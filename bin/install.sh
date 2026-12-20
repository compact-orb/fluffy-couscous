#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "blkid"
    "btrfs"
    "dirname"
    "env"
    "mkfs.btrfs"
    "mkfs.fat"
    "realpath"
    "sfdisk"
    "sync"
    "udevadm"
    "unshare"
    "wipefs"
)

# Inner realpath resolves the symlink (/usr/local/bin/install.sh ->
# /opt/fluffy-couscous/bin/install.sh) before dirname, so ../lib/ resolves
# relative to the real script location.
source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/common.sh")"

trap 'exit 130' INT
trap 'exit 143' TERM

cli_define_option "PROFILE" "-p|--profile" \
    "Profile in repository:profile format" 1
cli_define_option "INSTALL_DRIVE" "-d|--drive" "Target disk device" 1
cli_define_option "SWAP_SIZE_GIB" "-s|--swap" "Swap size in GiB" 1
cli_define_flag "ENCRYPT" "-e|--encrypt" "Enable LUKS encryption"
cli_define_option "USERNAME" "-u|--user" "Standard user username" 0
cli_define_option "PASSWORD" "--password" \
    "Standard user password (deprecated; exposes secret in argv)" 0
cli_define_option "PASSWORD_FILE" "--password-file" \
    "File containing standard user password" 0
cli_define_option "TPM2_PIN" "--pin" \
    "TPM2 LUKS PIN (deprecated; exposes secret in argv)" 0
cli_define_option "TPM2_PIN_FILE" "--pin-file" \
    "File containing TPM2 LUKS PIN" 0

cli_parse "${@}"
validate_non_negative_integer "${SWAP_SIZE_GIB}" "swap size" || exit 1
if [[ -n "${USERNAME:-}" ]] && ! validate_username "${USERNAME}"; then
    log_error \
        "Invalid username '${USERNAME}': use [a-z_][a-z0-9_-]*, not root."
    exit 1
fi
if [[ -n "${PASSWORD:-}" && -n "${PASSWORD_FILE:-}" ]]; then
    log_error "Cannot specify both --password and --password-file."
    exit 1
fi
if [[ -n "${TPM2_PIN:-}" && -n "${TPM2_PIN_FILE:-}" ]]; then
    log_error "Cannot specify both --pin and --pin-file."
    exit 1
fi
if [[ -n "${PASSWORD_FILE:-}" && ! -r "${PASSWORD_FILE}" ]]; then
    log_error "Password file not readable: ${PASSWORD_FILE}"
    exit 1
fi
if [[ -n "${TPM2_PIN_FILE:-}" && ! -r "${TPM2_PIN_FILE}" ]]; then
    log_error "TPM2 PIN file not readable: ${TPM2_PIN_FILE}"
    exit 1
fi
readonly PROFILE INSTALL_DRIVE SWAP_SIZE_GIB ENCRYPT \
    PASSWORD_FILE TPM2_PIN_FILE
TARGET_ARCH="$(get_profile_arch "${PROFILE}")"
readonly TARGET_ARCH

check_root

if (( ENCRYPT )); then
    required_commands+=(
        "base32"
        "chmod"
        "cryptsetup"
        "fold"
        "head"
        "mktemp"
        "paste"
        "shred"
        "systemd-cryptenroll"
    )
fi

check_required_commands

# Re-execute in a private mount namespace so installation mounts (binds,
# chroot filesystems, tmpfs) remain isolated from the live host.
if [[ "${_INSTALL_UNSHARED:-0}" != "1" ]]; then
    exec unshare --mount --propagation private \
        env _INSTALL_UNSHARED=1 "$0" "${@}"
fi

if [[ -n "${PASSWORD_FILE}" ]]; then
    IFS= read -r PASSWORD < "${PASSWORD_FILE}" || true
    if [[ -z "${PASSWORD}" ]]; then
        log_error "Password file is empty: ${PASSWORD_FILE}"
        exit 1
    fi
elif [[ -n "${PASSWORD:-}" ]]; then
    log_warn \
        "--password exposes secret in argv; use --password-file or prompt."
fi

if [[ -n "${TPM2_PIN_FILE}" ]]; then
    IFS= read -r TPM2_PIN < "${TPM2_PIN_FILE}" || true
    if [[ -z "${TPM2_PIN}" ]]; then
        log_error "TPM2 PIN file is empty: ${TPM2_PIN_FILE}"
        exit 1
    fi
elif [[ -n "${TPM2_PIN:-}" ]]; then
    log_warn "--pin exposes secret in argv; use --pin-file or prompt."
fi

if [[ -z "${USERNAME:-}" ]]; then
    while true; do
        read -r -p "Enter username for standard user: " USERNAME
        if validate_username "${USERNAME}"; then
            break
        fi
        log_error \
            "Invalid username. Use [a-z_][a-z0-9_-]*, and not root."
    done
fi

if [[ -z "${PASSWORD:-}" ]]; then
    while true; do
        read -r -s -p "Enter password for ${USERNAME}: " PASSWORD
        echo
        read -r -s -p "Confirm password: " password_confirm
        echo
        if [[ -n "${PASSWORD}" ]] && \
            [[ "${PASSWORD}" == "${password_confirm}" ]]; then
            unset password_confirm
            break
        fi
        log_error "Passwords do not match or are empty. Try again."
    done
fi

if (( ENCRYPT )) && [[ -z "${TPM2_PIN:-}" ]]; then
    while true; do
        read -r -s -p "Enter TPM2 PIN for LUKS: " TPM2_PIN
        echo
        read -r -s -p "Confirm TPM2 PIN: " tpm2_pin_confirm
        echo
        if [[ -n "${TPM2_PIN}" ]] && \
            [[ "${TPM2_PIN}" == "${tpm2_pin_confirm}" ]]; then
            unset tpm2_pin_confirm
            break
        fi
        log_error "TPM2 PINs do not match or are empty. Try again."
    done
fi

readonly INSTALL_MOUNT_DIR="${BUILD_DIR}/install"

# === Prepare Drive ===

wipefs --all --force "${INSTALL_DRIVE}"

# Partition disk with GPT: 1GiB ESP (type=U) and Discoverable Partitions
# Specification (DPS) root so systemd auto-discovers / and /boot without
# root= or rd.luks.uuid= in kernel cmdline.
sfdisk "${INSTALL_DRIVE}" <<EOF
label: gpt
size=1GiB, type=U
size=+, type="$(get_root_partition_type "${TARGET_ARCH}")"
EOF

udevadm settle

if [[ "${INSTALL_DRIVE}" =~ [0-9]$ ]]; then
    part_prefix="${INSTALL_DRIVE}p"
else
    part_prefix="${INSTALL_DRIVE}"
fi

readonly BOOT_PARTITION="${part_prefix}1"
readonly ROOT_PARTITION="${part_prefix}2"
unset part_prefix

if (( ENCRYPT )); then
    # Format root with LUKS2 using a 20-byte random base32 emergency key.
    # Pause execution so user has time to record the recovery key.
    RECOVERY_KEY="$(head --bytes=20 /dev/urandom | base32 | \
        fold --width=5 | paste --delimiters='-' --serial -)"
    if [[ -z "${RECOVERY_KEY}" ]]; then
        log_error "Failed to generate LUKS2 recovery key"
        exit 1
    fi
    readonly RECOVERY_KEY
    luks_key_file=""
    if [[ -d "/run" && -w "/run" ]]; then
        luks_key_file="$(mktemp --tmpdir="/run" \
            "fluffy-luks-key.XXXXXX" 2> /dev/null)" || luks_key_file=""
    fi
    if [[ -z "${luks_key_file}" ]]; then
        luks_key_file="$(mktemp --tmpdir "fluffy-luks-key.XXXXXX")"
    fi
    register_secret_temp_file "${luks_key_file}"
    chmod 0600 "${luks_key_file}"
    printf "%s" "${RECOVERY_KEY}" > "${luks_key_file}"

    log_info "Formatting ${ROOT_PARTITION} with LUKS2"
    cryptsetup luksFormat \
        --batch-mode \
        --key-file "${luks_key_file}" \
        --type luks2 \
        "${ROOT_PARTITION}"

    log_info "================================================================"
    log_info "EMERGENCY RECOVERY KEY: ${RECOVERY_KEY}"
    log_info "Please write this down and store it in a secure location!"
    log_info "================================================================"
    echo
    read -r -p \
        "Press [Enter] after you have saved this key..."
    echo

    # Enroll TPM2 PCR 7 (Secure Boot state) with a PIN so the disk
    # unlocks at boot only when the boot state matches.
    log_info "Enrolling TPM2 device with PIN (PCR 7)..."
    tpm2_creds_dir=""
    if [[ -d "/run" && -w "/run" ]]; then
        tpm2_creds_dir="$(mktemp --directory --tmpdir="/run" \
            "fluffy-tpm2-creds.XXXXXX" 2> /dev/null)" || tpm2_creds_dir=""
    fi
    if [[ -z "${tpm2_creds_dir}" ]]; then
        tpm2_creds_dir="$(mktemp --directory --tmpdir \
            "fluffy-tpm2-creds.XXXXXX")"
    fi
    register_secret_temp_dir "${tpm2_creds_dir}"
    chmod 0700 "${tpm2_creds_dir}"
    tpm2_pin_file="${tpm2_creds_dir}/cryptenroll.new-tpm2-pin"
    register_secret_temp_file "${tpm2_pin_file}"
    (
        umask 0077
        printf "%s" "${TPM2_PIN}" > "${tpm2_pin_file}"
    )

    CREDENTIALS_DIRECTORY="${tpm2_creds_dir}" systemd-cryptenroll \
        --tpm2-device="auto" \
        --tpm2-pcrs="7" \
        --tpm2-with-pin="yes" \
        --unlock-key-file="${luks_key_file}" \
        "${ROOT_PARTITION}"

    shred --remove "${tpm2_pin_file}"
    remove_directory "${tpm2_creds_dir}"
    unset tpm2_pin_file tpm2_creds_dir TPM2_PIN

    managed_cryptsetup open \
        --key-file "${luks_key_file}" \
        "${ROOT_PARTITION}" \
        "root"

    shred --remove "${luks_key_file}"
    unset luks_key_file

    readonly ROOT_TARGET_DEV="/dev/mapper/root"
else
    readonly ROOT_TARGET_DEV="${ROOT_PARTITION}"
fi

mkfs.fat -F 32 "${BOOT_PARTITION}"
mkfs.btrfs --force "${ROOT_TARGET_DEV}"

udevadm settle

BOOT_UUID="$(blkid --match-tag "UUID" --output "value" "${BOOT_PARTITION}")"
if [[ -z "${BOOT_UUID}" ]]; then
    log_error "Failed to determine boot UUID for ${BOOT_PARTITION}"
    exit 1
fi
ROOT_UUID="$(blkid --match-tag "UUID" --output "value" "${ROOT_TARGET_DEV}")"
if [[ -z "${ROOT_UUID}" ]]; then
    log_error "Failed to determine root UUID for ${ROOT_TARGET_DEV}"
    exit 1
fi
readonly BOOT_UUID ROOT_UUID

prepare_target_subvolumes "${ROOT_TARGET_DEV}"

_active_install_mounts=()
mount_target_subvolumes "_active_install_mounts" "${ROOT_TARGET_DEV}" \
    "${BOOT_PARTITION}" "${INSTALL_MOUNT_DIR}" "${SWAP_SIZE_GIB}"

# Bind-mount a staging directory on the target @ subvolume to the local repo
# cache so downloads use target disk space and can be moved atomically into
# /var/db/repos without copying file data.
readonly REPO_STAGING_DIR="${INSTALL_MOUNT_DIR}/var/db/.repos-tmp"
mount_target_repo_staging "${REPO_STAGING_DIR}"

# === Install and Configure Gentoo ===

start_ebuild_repositories_download

if ! fetch_project_stage "${INSTALL_MOUNT_DIR}" "${PROFILE}" "stage3"; then
    cancel_ebuild_repositories_download
    exit 1
fi

finish_ebuild_repositories_download

configure_portage "${INSTALL_MOUNT_DIR}" "${PROFILE}" "install"

mount_repos "${INSTALL_MOUNT_DIR}"

configure_portage_binary_packages "${INSTALL_MOUNT_DIR}" "${PROFILE}"

chroot_create_directory "${INSTALL_MOUNT_DIR}" \
    "${INSTALL_MOUNT_DIR}/etc/kernel"
cmdline="rw lsm=lockdown,landlock,yama,apparmor,bpf lockdown=confidentiality"
cmdline+=" quiet splash rd.systemd.show_status=false vt.global_cursor_default=0"
chroot_create_file "${INSTALL_MOUNT_DIR}" \
    "${INSTALL_MOUNT_DIR}/etc/kernel/cmdline" \
    "${cmdline}"

install_packages=(
    "app-admin/ansible"
    "app-admin/sudo"
    "app-crypt/tpm2-tools"
    "app-editors/nano"
    "dev-vcs/git"
    "net-misc/networkmanager"
    "sec-policy/apparmor-d"
    "sys-apps/fwupd"
    "sys-apps/zram-generator"
    "sys-auth/pam_ssh_agent_auth"
    "sys-boot/mokutil"
    "sys-boot/plymouth"
    "sys-boot/shim"
    "sys-firmware/sof-firmware"
    "sys-fs/btrfs-progs"
    "sys-fs/dosfstools"
    "sys-kernel/installkernel"
    "sys-kernel/linux-firmware"
    "sys-process/audit"
)

if [[ "${TARGET_ARCH}" == "amd64" || "${TARGET_ARCH}" == "x86_64" ]]; then
    install_packages+=("sys-firmware/intel-microcode")
fi

IFS=" "
chroot_run "${INSTALL_MOUNT_DIR}" '
    emerge --deep --jobs="$(nproc)" --newuse --update @world \
        '"${install_packages[*]}"'
    plymouth-set-default-theme bgrt
    emerge --jobs="$(nproc)" sys-kernel/gentoo-kernel
    emerge --depclean
    '
IFS=$'\n\t'

generate_target_fstab "${INSTALL_MOUNT_DIR}" "${ROOT_UUID}" "${BOOT_UUID}" \
    "${SWAP_SIZE_GIB}"

install_secureboot_cert "${INSTALL_MOUNT_DIR}"

finalize_target_portage "${INSTALL_MOUNT_DIR}" "${PROFILE}" "move" \
    "${REPO_STAGING_DIR}"

unmount_target_repo_staging "${REPO_STAGING_DIR}"

# Initialize machine-id, install systemd-boot to ESP (without writing NVRAM
# variables from inside chroot), run Ansible pull for post-install setup,
# lock root account, and create unprivileged admin user in wheel group.

chroot_run "${INSTALL_MOUNT_DIR}" '
    systemd-machine-id-setup
    systemctl preset-all
    bootctl --no-variables install
    '

run_verified_ansible "${INSTALL_MOUNT_DIR}"

chroot_run \
    --env "USERNAME=${USERNAME}" \
    "${INSTALL_MOUNT_DIR}" '
    passwd --lock "root" < /dev/null
    useradd --create-home --groups wheel --shell /bin/bash \
        --user-group -- "${USERNAME}" < /dev/null
    passwd --stdin -- "${USERNAME}"
    ' < <(printf '%s\n' "${PASSWORD}")
unset USERNAME PASSWORD

# === Clean Up ===

btrfs filesystem sync "${INSTALL_MOUNT_DIR}" 2> /dev/null || true
sync

managed_unmount_all "_active_install_mounts"

if (( ENCRYPT )); then
    managed_cryptsetup close "root"
fi

log_info "Installation finished."
