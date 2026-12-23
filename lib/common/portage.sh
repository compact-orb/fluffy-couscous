# === Portage Configuration ===

remove_portage_configuration() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Removing Portage configuration for ${target_display}"

    local portage_conf_dir="${target_root}/etc/portage"
    if [[ -n "${target_root}" ]]; then
        validate_chroot_path "${target_root}" "${portage_conf_dir}" || return 1
    fi

    find "${portage_conf_dir}" -mindepth 1 -maxdepth 1 -exec rm --force \
        --recursive {} +
}

configure_portage_profile() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    local profile="${2}"

    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1

    log_info "Configuring Portage profile for ${target_display}"

    local portage_conf_dir="${target_root}/etc/portage"
    local portage_conf_profile_dir="${portage_conf_dir}/make.profile"
    local relative_repo_profile_dir=\
"../../var/db/repos/${repo}/profiles/${repo_profile}"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${portage_conf_dir}" \
            || return 1
        chroot_create_symlink "${target_root}" "${relative_repo_profile_dir}" \
            "${portage_conf_profile_dir}" || return 1
    else
        create_directory "${portage_conf_dir}" || return 1
        create_symbolic_link "${relative_repo_profile_dir}" \
            "${portage_conf_profile_dir}" || return 1
    fi
}

configure_portage_overlay_masks() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Configuring Portage overlay masks for ${target_display}"

    local portage_conf_dir="${target_root}/etc/portage"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" \
            "${portage_conf_dir}/package.mask" || return 1
        chroot_create_directory "${target_root}" \
            "${portage_conf_dir}/package.unmask" || return 1
        chroot_install_file "${target_root}" \
            "${WORK_DIR}/portage/stage3/package.mask/overlays" \
            "${portage_conf_dir}/package.mask/overlays" || return 1
        chroot_install_file "${target_root}" \
            "${WORK_DIR}/portage/stage3/package.unmask/overlays" \
            "${portage_conf_dir}/package.unmask/overlays" || return 1
    else
        create_directory "${portage_conf_dir}/package.mask"
        create_directory "${portage_conf_dir}/package.unmask"
        cp --dereference --force \
            "${WORK_DIR}/portage/stage3/package.mask/overlays" \
            "${portage_conf_dir}/package.mask/overlays"
        cp --dereference --force \
            "${WORK_DIR}/portage/stage3/package.unmask/overlays" \
            "${portage_conf_dir}/package.unmask/overlays"
    fi
}

_install_portage_config_tree() {
    local target_root="${1}"
    local src_conf_dir="${2}"
    local portage_conf_dir="${3}"

    if [[ ! -d "${src_conf_dir}" ]]; then
        log_error "Portage configuration directory not found: ${src_conf_dir}"
        return 1
    fi

    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${portage_conf_dir}" \
            || return 1
        local rel_path find_fd find_pid
        exec {find_fd}< <(
            cd "${src_conf_dir}" && find -L . -mindepth 1 -type d -print0
        )
        find_pid="${!}"
        while IFS= read -r -d '' rel_path <&"${find_fd}"; do
            rel_path="${rel_path#./}"
            if ! chroot_create_directory "${target_root}" \
                "${portage_conf_dir}/${rel_path}"; then
                exec {find_fd}<&-
                wait "${find_pid}" || true
                return 1
            fi
        done
        exec {find_fd}<&-
        wait "${find_pid}" || return 1
        exec {find_fd}< <(
            cd "${src_conf_dir}" && \
                find -L . -mindepth 1 \( -type f -o -type l \) -print0
        )
        find_pid="${!}"
        while IFS= read -r -d '' rel_path <&"${find_fd}"; do
            rel_path="${rel_path#./}"
            if [[ -L "${src_conf_dir}/${rel_path}" && \
                ! -e "${src_conf_dir}/${rel_path}" ]]; then
                log_error "Dangling Portage config symlink:" \
                    "${src_conf_dir}/${rel_path}"
                exec {find_fd}<&-
                wait "${find_pid}" || true
                return 1
            fi
            if ! chroot_install_file "${target_root}" \
                "${src_conf_dir}/${rel_path}" \
                "${portage_conf_dir}/${rel_path}"; then
                exec {find_fd}<&-
                wait "${find_pid}" || true
                return 1
            fi
        done
        exec {find_fd}<&-
        wait "${find_pid}" || return 1
    else
        cp --dereference --recursive --remove-destination \
            "${src_conf_dir}/." "${portage_conf_dir}"
    fi
}

_prepare_portage_cache_dirs() {
    local target_root="${1}"

    if [[ -n "${target_root}" ]]; then
        chroot_create_nocow_directory "${target_root}" \
            "${target_root}/var/cache/distfiles" || return 1
        chown 250:250 "${target_root}/var/cache/distfiles" || return 1
        chroot_chmod "${target_root}" 0775 \
            "${target_root}/var/cache/distfiles" || return 1
        chroot_create_directory "${target_root}" \
            "${target_root}/var/tmp/portage" || return 1
        chown 250:250 "${target_root}/var/tmp/portage" || return 1
        chroot_chmod "${target_root}" 0775 \
            "${target_root}/var/tmp/portage" || return 1
        chroot_run "${target_root}" 'getuto' || return 1
    else
        create_nocow_directory "${target_root}/var/cache/distfiles" || return 1
        chown 250:250 "${target_root}/var/cache/distfiles" || return 1
        chmod 0775 "${target_root}/var/cache/distfiles" || return 1
        create_directory "${target_root}/var/tmp/portage" || return 1
        chown 250:250 "${target_root}/var/tmp/portage" || return 1
        chmod 0775 "${target_root}/var/tmp/portage" || return 1
        if command -v getuto > /dev/null 2>&1; then
            getuto || return 1
        else
            log_warn "getuto command not found on host, skipping..."
        fi
    fi
}

_configure_portage_gpg_keyring() {
    local target_root="${1}"
    local portage_gnupg_dir="${target_root}/etc/portage/gnupg"
    if [[ -L "${portage_gnupg_dir}" ]]; then
        log_error \
            "Refusing symlink for Portage GnuPG dir: ${portage_gnupg_dir}"
        return 1
    fi
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${portage_gnupg_dir}" \
            || return 1
        chroot_chmod "${target_root}" 0755 "${portage_gnupg_dir}" || return 1
    else
        create_directory "${portage_gnupg_dir}" || return 1
        chmod 0755 -- "${portage_gnupg_dir}" || return 1
    fi

    local tmp_gnupg=""
    _create_empty_isolated_gnupghome "fluffy-portage-gnupg" tmp_gnupg \
        || return 1

    local keyring_file src_file dst_file
    for keyring_file in pubring.kbx pubring.gpg trustdb.gpg; do
        src_file="${portage_gnupg_dir}/${keyring_file}"
        if [[ -L "${src_file}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            log_error "Refusing symlink in Portage GnuPG dir: ${src_file}"
            return 1
        fi
        if [[ -n "${target_root}" ]] && \
            ! validate_chroot_path "${target_root}" "${src_file}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            return 1
        fi
        if [[ -f "${src_file}" ]]; then
            if ! cp --no-dereference -- "${src_file}" \
                "${tmp_gnupg}/${keyring_file}" || \
                ! chmod 0600 -- "${tmp_gnupg}/${keyring_file}"; then
                cleanup_isolated_gnupghome "${tmp_gnupg}" || true
                return 1
            fi
        fi
    done

    if ! gpg --batch --homedir "${tmp_gnupg}" --no-options \
        --import --quiet -- "${SIGNING_PUBLIC_KEY_FILE}"; then
        cleanup_isolated_gnupghome "${tmp_gnupg}" || true
        return 1
    fi
    if ! gpg --batch --homedir "${tmp_gnupg}" --no-options \
        --show-keys --with-colons -- "${SIGNING_PUBLIC_KEY_FILE}" | \
        awk -F: '/^fpr/ {print $10 ":6:"}' | \
        gpg --batch --homedir "${tmp_gnupg}" --no-options \
            --import-ownertrust --quiet; then
        cleanup_isolated_gnupghome "${tmp_gnupg}" || true
        return 1
    fi

    gpg --batch --check-trustdb --homedir "${tmp_gnupg}" --no-options \
        2> /dev/null || true
    gpgconf --homedir "${tmp_gnupg}" --kill all 2> /dev/null || true

    # Portage drops root privileges to the portage user during signature
    # verification, so pubring.kbx and trustdb.gpg must be world-readable.
    for keyring_file in pubring.kbx pubring.gpg trustdb.gpg; do
        if [[ ! -f "${tmp_gnupg}/${keyring_file}" ]]; then
            continue
        fi
        dst_file="${portage_gnupg_dir}/${keyring_file}"
        if [[ -L "${dst_file}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            log_error "Refusing symlink in Portage GnuPG dir: ${dst_file}"
            return 1
        fi
        if [[ -n "${target_root}" ]]; then
            if ! chroot_install_file "${target_root}" \
                "${tmp_gnupg}/${keyring_file}" "${dst_file}" "0644"; then
                cleanup_isolated_gnupghome "${tmp_gnupg}" || true
                return 1
            fi
        else
            if ! rm --force -- "${dst_file}" || \
                ! cp -- "${tmp_gnupg}/${keyring_file}" "${dst_file}" || \
                ! chmod 0644 -- "${dst_file}"; then
                cleanup_isolated_gnupghome "${tmp_gnupg}" || true
                return 1
            fi
        fi
    done

    cleanup_isolated_gnupghome "${tmp_gnupg}"
}

_mask_chroot_installkernel() {
    local target_root="${1}"

    # Mask check-chroot plugin to allow kernel-install in chroot
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" \
            "${target_root}/etc/kernel/install.d" || return 1
        chroot_create_symlink "${target_root}" "/dev/null" \
            "${target_root}/etc/kernel/install.d/05-check-chroot.install" \
            || return 1
    else
        create_directory "${target_root}/etc/kernel/install.d" || return 1
        create_symbolic_link "/dev/null" \
            "${target_root}/etc/kernel/install.d/05-check-chroot.install" \
            || return 1
    fi
}

configure_portage() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    local profile="${2}"
    local portage_conf_name="${3}"
    log_info "Applying Portage configuration for ${target_display}"

    configure_portage_profile "${target_root}" "${profile}" || return 1

    local portage_conf_dir="${target_root}/etc/portage"
    local src_conf_dir="${WORK_DIR}/portage/${portage_conf_name}"
    _install_portage_config_tree "${target_root}" "${src_conf_dir}" \
        "${portage_conf_dir}" || return 1

    configure_ebuild_repositories "${target_root}" || return 1
    _prepare_portage_cache_dirs "${target_root}" || return 1
    _configure_portage_gpg_keyring "${target_root}" || return 1
    _mask_chroot_installkernel "${target_root}" || return 1
}

_binpkg_repo_entries=()
load_binpkg_repositories() {
    if [[ -v _binpkg_repositories_loaded ]]; then
        return
    fi

    local repo_entry
    while IFS= read -r repo_entry; do
        if [[ -z "${repo_entry}" ]]; then continue; fi

        _binpkg_repo_entries+=("${repo_entry}")
    done <<< "${BINPKG_REPOS}"

    readonly _binpkg_repositories_loaded=1
}

configure_portage_binary_packages() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    local profile="${2}"

    local repo="" repo_profile=""
    parse_profile_vars "${profile}" repo repo_profile || return 1

    log_info "Configuring Portage binary packages for ${target_display}"

    load_binpkg_repositories

    local repo_dir="${target_root}/etc/portage/binrepos.conf"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${repo_dir}" || return 1
    else
        create_directory "${repo_dir}"
    fi

    local repo_entry
    for repo_entry in "${_binpkg_repo_entries[@]}"; do
        local repo_name repo_url
        IFS=" " read -r repo_name repo_url <<< "${repo_entry}"

        local binpkg_repo_conf_file="${repo_dir}/${repo_name}.conf"
        local binpkg_repo_conf="[${repo_name}]
sync-uri = ${repo_url}/${repo_profile}"
        if [[ -n "${target_root}" ]]; then
            chroot_create_file "${target_root}" "${binpkg_repo_conf_file}" \
                "${binpkg_repo_conf}" || return 1
        else
            create_file "${binpkg_repo_conf_file}" "${binpkg_repo_conf}"
        fi
    done
}
