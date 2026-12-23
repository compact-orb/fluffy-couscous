# === Target System Setup ===

BOOT_MOUNT_OPTIONS="defaults,noatime,nodev,nosuid,umask=0077"
BTRFS_BASE_OPTS=\
"defaults,noatime,compress=zstd:3,discard=async"
ROOT_MOUNT_OPTIONS="${BTRFS_BASE_OPTS}"
HOME_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid"
VAR_LOG_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
VAR_TMP_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
PORTAGE_TMP_MOUNT_OPTIONS="${BTRFS_BASE_OPTS},nodev,nosuid"
VAR_CACHE_BINPKGS_MOUNT_OPTIONS=\
"${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
VAR_CACHE_BINHOST_MOUNT_OPTIONS=\
"${BTRFS_BASE_OPTS},nodev,nosuid,noexec"
SWAP_MOUNT_OPTIONS="defaults,noatime,nodev,nosuid,noexec"

wait_for_partition_devices() {
    if (( $# < 2 )); then
        log_error \
            "wait_for_partition_devices requires disk and partition paths"
        return 1
    fi
    local disk_dev="${1}"
    shift
    local -a partitions=("${@}")
    local timeout_seconds="${PARTITION_READY_TIMEOUT_SECONDS:-30}"
    local poll_interval="${_PARTITION_READY_POLL_INTERVAL:-0.2}"
    validate_non_negative_integer "${timeout_seconds}" \
        "partition readiness timeout" || return 1

    if ! partx --update "${disk_dev}"; then
        log_warn "partx --update failed for ${disk_dev}"
    fi
    udevadm settle || log_warn "udevadm settle failed for ${disk_dev}"

    local deadline=$(( SECONDS + timeout_seconds ))
    local -a missing=()
    local part
    while true; do
        missing=()
        for part in "${partitions[@]}"; do
            if [[ ! -b "${part}" ]]; then
                missing+=("${part}")
            fi
        done
        if (( ${#missing[@]} == 0 )); then
            return 0
        fi
        if (( SECONDS >= deadline )); then
            local IFS=" "
            log_error "Timed out waiting for partition block devices on" \
                "${disk_dev} after ${timeout_seconds}s: ${missing[*]}"
            return 1
        fi
        sleep "${poll_interval}"
        udevadm settle || true
    done
}

_active_btrfs_setup_mounts=()

prepare_target_subvolumes() {
    local root_target_dev="${1}"
    log_info "Creating Btrfs subvolumes on ${root_target_dev}"

    local btrfs_tmp_dir
    btrfs_tmp_dir="$(mktemp --directory)" || return 1
    register_temp_path "${btrfs_tmp_dir}"
    managed_mount "_active_btrfs_setup_mounts" \
        --types "btrfs" "${root_target_dev}" "${btrfs_tmp_dir}" || return 1
    # Create subvolumes for system isolation. Mark binpkgs and binhost with +C
    # (nodatacow) to avoid compression overhead on pre-compressed packages and
    # isolate high-churn package caches from root snapshots.
    btrfs subvolume create "${btrfs_tmp_dir}/@" || return 1
    btrfs subvolume create "${btrfs_tmp_dir}/@home" || return 1
    btrfs subvolume create "${btrfs_tmp_dir}/@var_log" || return 1
    btrfs subvolume create "${btrfs_tmp_dir}/@var_tmp" || return 1
    btrfs subvolume create "${btrfs_tmp_dir}/@var_tmp_portage" || return 1
    btrfs subvolume create "${btrfs_tmp_dir}/@var_cache_binpkgs" || return 1
    chattr +C "${btrfs_tmp_dir}/@var_cache_binpkgs" || return 1
    btrfs subvolume create "${btrfs_tmp_dir}/@var_cache_binhost" || return 1
    chattr +C "${btrfs_tmp_dir}/@var_cache_binhost" || return 1
    btrfs subvolume create "${btrfs_tmp_dir}/@swap" || return 1

    local root_subvol_id
    root_subvol_id="$(btrfs subvolume list "${btrfs_tmp_dir}" | awk \
        '$NF == "@" {print $2}')" || return 1
    btrfs subvolume set-default "${root_subvol_id}" "${btrfs_tmp_dir}" \
        || return 1

    managed_unmount_all "_active_btrfs_setup_mounts" || return 1
    remove_directory "${btrfs_tmp_dir}" || return 1
    unregister_temp_path "${btrfs_tmp_dir}"
}

mount_target_subvolumes() {
    local array_name="${1}"
    local root_target_dev="${2}"
    local boot_partition="${3}"
    local target_root="${4}"
    local swap_size_gib="${5:-0}"
    validate_non_negative_integer "${swap_size_gib}" "swap size" || return 1
    log_info "Mounting target subvolumes to ${target_root}"

    create_directory "${target_root}" || return 1
    managed_mount "${array_name}" \
        --options "${ROOT_MOUNT_OPTIONS},subvol=@" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}" || return 1

    if [[ -n "${boot_partition}" ]]; then
        create_directory "${target_root}/boot" || return 1
        managed_mount "${array_name}" \
            --options "${BOOT_MOUNT_OPTIONS}" \
            --types "vfat" \
            "${boot_partition}" \
            "${target_root}/boot" || return 1
    fi

    create_directory "${target_root}/home" || return 1
    managed_mount "${array_name}" \
        --options "${HOME_MOUNT_OPTIONS},subvol=@home" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/home" || return 1

    create_directory "${target_root}/var/log" || return 1
    managed_mount "${array_name}" \
        --options "${VAR_LOG_MOUNT_OPTIONS},subvol=@var_log" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/log" || return 1

    create_directory "${target_root}/var/tmp" || return 1
    managed_mount "${array_name}" \
        --options "${VAR_TMP_MOUNT_OPTIONS},subvol=@var_tmp" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/tmp" || return 1
    chmod 1777 "${target_root}/var/tmp" || return 1

    create_directory "${target_root}/var/tmp/portage" || return 1
    managed_mount "${array_name}" \
        --options "${PORTAGE_TMP_MOUNT_OPTIONS},subvol=@var_tmp_portage" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/tmp/portage" || return 1
    chown 250:250 "${target_root}/var/tmp/portage" || return 1
    chmod 0775 "${target_root}/var/tmp/portage" || return 1

    create_directory "${target_root}/var/cache/binpkgs" || return 1
    managed_mount "${array_name}" \
        --options \
        "${VAR_CACHE_BINPKGS_MOUNT_OPTIONS},subvol=@var_cache_binpkgs" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/cache/binpkgs" || return 1
    chmod 0755 "${target_root}/var/cache/binpkgs" || return 1

    create_directory "${target_root}/var/cache/binhost" || return 1
    managed_mount "${array_name}" \
        --options \
        "${VAR_CACHE_BINHOST_MOUNT_OPTIONS},subvol=@var_cache_binhost" \
        --types "btrfs" \
        "${root_target_dev}" \
        "${target_root}/var/cache/binhost" || return 1
    chmod 0755 "${target_root}/var/cache/binhost" || return 1

    if (( 10#${swap_size_gib} > 0 )); then
        create_directory "${target_root}/swap" || return 1
        managed_mount "${array_name}" \
            --options "${SWAP_MOUNT_OPTIONS},subvol=@swap" \
            --types "btrfs" \
            "${root_target_dev}" \
            "${target_root}/swap" || return 1

        btrfs filesystem mkswapfile --size "${swap_size_gib}g" \
            "${target_root}/swap/swapfile" || return 1
    fi
}

generate_target_fstab() {
    local target_root="${1}"
    local root_uuid="${2}"
    local boot_uuid="${3}"
    local swap_size_gib="${4:-0}"
    if [[ -z "${root_uuid}" ]]; then
        log_error "Root filesystem UUID must not be empty"
        return 1
    fi
    validate_non_negative_integer "${swap_size_gib}" "swap size" || return 1
    log_info "Generating fstab for ${target_root}"

    local fstab_file="${target_root}/etc/fstab"
    local portage_opts="${PORTAGE_TMP_MOUNT_OPTIONS},subvol=@var_tmp_portage"
    local binpkg_opts=\
"${VAR_CACHE_BINPKGS_MOUNT_OPTIONS},subvol=@var_cache_binpkgs"
    local binhost_opts=\
"${VAR_CACHE_BINHOST_MOUNT_OPTIONS},subvol=@var_cache_binhost"

    local -a entries=(
        "UUID=${root_uuid} / btrfs ${ROOT_MOUNT_OPTIONS},subvol=@ 0 0"
    )
    if [[ -n "${boot_uuid}" ]]; then
        entries+=(
            "UUID=${boot_uuid} /boot vfat ${BOOT_MOUNT_OPTIONS} 0 2"
        )
    fi
    entries+=(
        "UUID=${root_uuid} /home btrfs ${HOME_MOUNT_OPTIONS},subvol=@home 0 0"
        "UUID=${root_uuid} /var/log btrfs \
${VAR_LOG_MOUNT_OPTIONS},subvol=@var_log 0 0"
        "UUID=${root_uuid} /var/tmp btrfs \
${VAR_TMP_MOUNT_OPTIONS},subvol=@var_tmp 0 0"
        "UUID=${root_uuid} /var/tmp/portage btrfs ${portage_opts} 0 0"
        "UUID=${root_uuid} /var/cache/binpkgs btrfs ${binpkg_opts} 0 0"
        "UUID=${root_uuid} /var/cache/binhost btrfs ${binhost_opts} 0 0"
    )
    if (( 10#${swap_size_gib} > 0 )); then
        entries+=(
            "UUID=${root_uuid} /swap btrfs \
${SWAP_MOUNT_OPTIONS},subvol=@swap 0 0"
            "/swap/swapfile none swap defaults 0 0"
        )
    fi
    entries+=(
        "tmpfs /tmp tmpfs defaults,noatime,nodev,nosuid,noexec,mode=1777 0 0"
        "tmpfs /dev/shm tmpfs defaults,noatime,nodev,nosuid,noexec 0 0"
    )

    local fstab_content
    fstab_content="$(printf '%s\n' "${entries[@]}")"
    chroot_create_directory "${target_root}" "${target_root}/etc" || return 1
    chroot_create_file "${target_root}" "${fstab_file}" "${fstab_content}" \
        || return 1
}

install_secureboot_cert() {
    local target_root="${1}"
    local dest_cert="${target_root}/boot/Secure Boot Certificate.der"

    chroot_create_directory "${target_root}" "${target_root}/boot" || return 1
    validate_chroot_path "${target_root}" "${dest_cert}" || return 1

    log_info "Exporting Secure Boot certificate to ESP"
    local tmp_cert
    tmp_cert="$(mktemp)" || return 1
    register_temp_path "${tmp_cert}"
    if ! openssl x509 -inform "PEM" -outform "DER" \
        -in "${SECUREBOOT_CERT_FILE}" \
        -out "${tmp_cert}" || \
        ! chroot_install_file "${target_root}" "${tmp_cert}" \
            "${dest_cert}" "0644"; then
        rm --force "${tmp_cert}"
        unregister_temp_path "${tmp_cert}"
        return 1
    fi
    rm --force "${tmp_cert}"
    unregister_temp_path "${tmp_cert}"
}

_persist_ebuild_repository() {
    local repo_name="${1}"
    local source_repos_dir="${2}"
    local target_repos_dir="${3}"
    local transfer_mode="${4}"
    local target_root="${5:-}"
    local source_repo_dir="${source_repos_dir}/${repo_name}"
    local target_repo_dir="${target_repos_dir}/${repo_name}"

    validate_chroot_path "${target_root}" "${target_repo_dir}" || return 1

    case "${transfer_mode}" in
        move)
            log_info "Moving ${repo_name} repository to target"
            mv --no-target-directory "${source_repo_dir}" "${target_repo_dir}" \
                || return 1
            if ! _is_portage_owned_repo "${target_repo_dir}"; then
                chown --recursive 250:250 "${target_repo_dir}" || return 1
            fi
            ;;
        copy-reflink)
            log_info "Copying ${repo_name} repository to target"
            chroot_create_directory "${target_root}" "${target_repo_dir}" \
                || return 1
            cp --archive --reflink=auto "${source_repo_dir}/." \
                "${target_repo_dir}" || return 1
            if ! _is_portage_owned_repo "${target_repo_dir}"; then
                chown --recursive 250:250 "${target_repo_dir}" || return 1
            fi
            ;;
        copy-tar)
            log_info "Streaming ${repo_name} repository to target"
            chroot_create_directory "${target_root}" "${target_repo_dir}" \
                || return 1
            tar --create \
                --directory="${source_repo_dir}" \
                --file=- \
                --group=250 \
                --numeric-owner \
                --owner=250 \
                . | \
            tar --directory="${target_repo_dir}" \
                --extract \
                --file=- \
                --numeric-owner \
                --preserve-permissions || return 1
            ;;
        *)
            log_error "Unknown repository transfer mode '${transfer_mode}'"
            return 1
            ;;
    esac
}

_persist_repo_entry_worker() {
    local repo_entry="${1}"
    local repo_name="${repo_entry%% *}"
    _persist_ebuild_repository "${repo_name}" "${_persist_source_dir}" \
        "${_persist_target_dir}" "${_persist_transfer_mode}" \
        "${_persist_target_root}"
}

persist_ebuild_repositories() {
    local target_root="${1}"
    local mode="${2:-copy}"
    local source_repos_dir="${3:-${LOCAL_REPOS_DIR}}"

    local max_jobs="${REPO_PERSIST_JOBS:-5}"
    _validate_positive_job_limit "REPO_PERSIST_JOBS" "${max_jobs}" || return 1

    if [[ "${mode}" != "copy" && "${mode}" != "move" ]]; then
        log_error "Invalid persist mode '${mode}' (must be 'copy' or 'move')"
        return 1
    fi

    # shellcheck disable=SC2154
    if (( ${#_repo_entries[@]} == 0 )); then
        load_ebuild_repositories || return 1
    fi

    create_directory "${target_root}" || return 1
    local target_repos_dir="${target_root}/var/db/repos"
    chroot_create_directory "${target_root}" "${target_repos_dir}" || return 1
    chown 250:250 "${target_repos_dir}" || return 1

    local transfer_mode
    if [[ "${mode}" == "move" ]]; then
        transfer_mode="move"
    else
        local source_dev target_dev
        source_dev="$(stat --dereference --format="%d" \
            "${source_repos_dir}")" || return 1
        target_dev="$(stat --dereference --format="%d" \
            "${target_repos_dir}")" || return 1
        if [[ "${source_dev}" == "${target_dev}" ]]; then
            transfer_mode="copy-reflink"
        else
            transfer_mode="copy-tar"
        fi
    fi

    local _persist_source_dir="${source_repos_dir}"
    local _persist_target_dir="${target_repos_dir}"
    local _persist_transfer_mode="${transfer_mode}"
    local _persist_target_root="${target_root}"
    _run_repo_worker_pool "${max_jobs}" "_persist_repo_entry_worker" \
        "Failed to persist repository" "${_repo_entries[@]}"
}

finalize_target_portage() {
    local target_root="${1}"
    local profile="${2}"
    local persist_mode="${3:-copy}"
    local source_repos_dir="${4:-${LOCAL_REPOS_DIR}}"

    remove_portage_configuration "${target_root}"
    configure_portage_profile "${target_root}" "${profile}"
    configure_portage_overlay_masks "${target_root}"
    unmount_repos
    persist_ebuild_repositories "${target_root}" "${persist_mode}" \
        "${source_repos_dir}" || return 1
    chroot_create_directory "${target_root}" "${target_root}/etc/portage" \
        || return 1
    chroot_create_empty_file "${target_root}" \
        "${target_root}/etc/portage/make.conf" || return 1
}
