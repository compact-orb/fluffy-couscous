# === Verified Ansible Provisioning ===

_active_ansible_mounts=()

_ansible_validate_inputs() {
    local target_root="${1}"
    local repo_url="${2}"
    local key_file="${3}"

    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error \
            "run_verified_ansible requires an existing target_root directory"
        return 1
    fi

    if [[ -z "${repo_url}" ]]; then
        log_error "run_verified_ansible requires an Ansible repository URL"
        return 1
    fi

    if [[ -z "${key_file}" || ! -f "${key_file}" ]]; then
        log_error "Verification key file not found: ${key_file:-<empty>}"
        return 1
    fi
}

_ansible_clone_and_verify_repo() {
    local repo_url="${1}"
    local key_file="${2}"
    local host_repo_dir="${3}"

    log_info "Cloning Ansible repository ${repo_url} for verification"
    if ! git_network_retry --clean-dir "${host_repo_dir}" -- \
        clone --depth 1 --quiet "${repo_url}" "${host_repo_dir}"; then
        log_error "Failed to clone Ansible repository: ${repo_url}"
        return 1
    fi

    local key_name
    key_name="$(basename "${key_file}")" || return 1
    log_info "Verifying Ansible repository commit signature (${key_name})"
    if ! verify_git_commit "${host_repo_dir}" "HEAD" "${key_file}" \
        "${repo_url}"; then
        log_error "Refusing to execute unverified Ansible repository"
        return 1
    fi
}

_ansible_run_in_chroot() {
    local _target_root="${1}"
    local _host_repo_dir="${2}"
    local _chroot_mount_dir="${3}"
    local _chroot_pull_dir="${4}"
    local -n _ansible_unmount_rc_out="${5}"

    local _chroot_mount_rel _chroot_pull_rel
    _chroot_mount_rel="$(basename "${_chroot_mount_dir}")" || return 1
    _chroot_mount_rel="/var/tmp/${_chroot_mount_rel}"
    _chroot_pull_rel="$(basename "${_chroot_pull_dir}")" || return 1
    _chroot_pull_rel="/var/tmp/${_chroot_pull_rel}"

    local _exit_code=0
    _ansible_unmount_rc_out=0
    if chroot_managed_mount "${_target_root}" "_active_ansible_mounts" \
        --bind --options "ro" "${_host_repo_dir}" "${_chroot_mount_dir}"; then
        local _pull_cmd="ansible-pull --directory='${_chroot_pull_rel}'"
        _pull_cmd+=" --purge --url='file://${_chroot_mount_rel}'"
        chroot_run "${_target_root}" "${_pull_cmd}" || _exit_code="${?}"
        managed_unmount_all "_active_ansible_mounts" \
            || _ansible_unmount_rc_out="${?}"
        if (( _ansible_unmount_rc_out != 0 && _exit_code == 0 )); then
            _exit_code="${_ansible_unmount_rc_out}"
        fi
    else
        _exit_code="${?}"
    fi

    return "${_exit_code}"
}

_ansible_seed_checkout() {
    local target_root="${1}"
    local host_repo_dir="${2}"

    local seed_parent="${target_root}/var/lib/ansible"
    local seed_dir="${seed_parent}/potential-memory"
    if ! chroot_create_directory "${target_root}" "${seed_parent}" || \
        ! chroot_remove "${target_root}" "${seed_dir}" || \
        ! recursive_copy "${host_repo_dir}" "${seed_dir}" || \
        ! chroot_chmod "${target_root}" 0755 "${seed_dir}"; then
        log_error "Failed to seed Ansible checkout at ${seed_dir}"
        return 1
    fi
}

_ansible_cleanup() {
    local target_root="${1}"
    local host_repo_dir="${2}"
    local chroot_mount_dir="${3}"
    local chroot_pull_dir="${4}"
    local unmount_rc="${5:-0}"

    if [[ -n "${chroot_mount_dir}" ]] && (( unmount_rc == 0 )); then
        if chroot_remove "${target_root}" "${chroot_mount_dir}"; then
            unregister_temp_path "${chroot_mount_dir}"
        else
            log_warn "Failed to remove Ansible mount directory" \
                "${chroot_mount_dir}"
        fi
    fi

    if [[ -n "${chroot_pull_dir}" ]]; then
        if chroot_remove "${target_root}" "${chroot_pull_dir}"; then
            unregister_temp_path "${chroot_pull_dir}"
        else
            log_warn \
                "Failed to remove Ansible pull directory ${chroot_pull_dir}"
        fi
        if ! chroot_remove "${target_root}" "${target_root}/root/.ansible"; then
            log_warn "Failed to remove ${target_root}/root/.ansible"
        fi
    fi

    if [[ -n "${host_repo_dir}" ]]; then
        if force_remove "${host_repo_dir}"; then
            unregister_temp_path "${host_repo_dir}"
        else
            log_warn \
                "Failed to remove Ansible repo directory ${host_repo_dir}"
        fi
    fi
}

run_verified_ansible() {
    local target_root="${1:-}"
    local repo_url="${2:-${ANSIBLE_PULL_URL:-}}"
    local key_file="${3:-${REPO_PUBLIC_KEY_FILE}}"

    target_root="${target_root%/}"
    _ansible_validate_inputs "${target_root}" "${repo_url}" "${key_file}" \
        || return 1

    local host_repo_dir
    host_repo_dir="$(mktemp --directory --tmpdir "fluffy-ansible-repo.XXXXXX")"
    register_temp_path "${host_repo_dir}"

    local chroot_mount_dir=""
    local chroot_pull_dir=""
    local exit_code=0
    local unmount_rc=0

    if ! _ansible_clone_and_verify_repo "${repo_url}" "${key_file}" \
        "${host_repo_dir}"; then
        exit_code=1
    fi

    local target_var_tmp="${target_root}/var/tmp"
    if (( exit_code == 0 )) && \
        ! chroot_create_directory "${target_root}" "${target_var_tmp}"; then
        exit_code=1
    fi

    if (( exit_code == 0 )); then
        chroot_mount_dir="$(mktemp --directory --tmpdir="${target_var_tmp}" \
            "fluffy-ansible-src.XXXXXX")"
        register_temp_path "${chroot_mount_dir}"
        chroot_pull_dir="$(mktemp --directory --tmpdir="${target_var_tmp}" \
            "fluffy-ansible-pull.XXXXXX")"
        register_temp_path "${chroot_pull_dir}"

        _ansible_run_in_chroot "${target_root}" "${host_repo_dir}" \
            "${chroot_mount_dir}" "${chroot_pull_dir}" unmount_rc \
            || exit_code="${?}"
    fi

    if (( exit_code == 0 )); then
        _ansible_seed_checkout "${target_root}" "${host_repo_dir}" \
            || exit_code="${?}"
    fi

    _ansible_cleanup "${target_root}" "${host_repo_dir}" \
        "${chroot_mount_dir}" "${chroot_pull_dir}" "${unmount_rc}"
    return "${exit_code}"
}
