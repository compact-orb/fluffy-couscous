# === Verified Ansible Provisioning ===

_active_ansible_mounts=()
_active_ansible_tmp_dirs=()

cleanup_ansible_temp_dirs() {
    local rc=0
    local d
    for d in "${_active_ansible_tmp_dirs[@]}"; do
        if [[ -n "${d}" ]]; then
            if ! force_remove "${d}"; then
                log_warn "Failed to remove Ansible temp directory ${d}"
                rc=1
            fi
        fi
    done
    _active_ansible_tmp_dirs=()
    return "${rc}"
}

run_verified_ansible() {
    local target_root="${1:-}"
    local repo_url="${2:-${ANSIBLE_PULL_URL:-}}"
    local key_file="${3:-${REPO_PUBLIC_KEY_FILE}}"

    target_root="${target_root%/}"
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

    local host_repo_dir
    host_repo_dir="$(mktemp --directory --tmpdir "fluffy-ansible-repo.XXXXXX")"
    _active_ansible_tmp_dirs+=("${host_repo_dir}")

    log_info "Cloning Ansible repository ${repo_url} for verification"
    if ! git_network_retry --clean-dir "${host_repo_dir}" -- \
        clone --depth 1 --quiet "${repo_url}" "${host_repo_dir}"; then
        log_error "Failed to clone Ansible repository: ${repo_url}"
        cleanup_ansible_temp_dirs
        return 1
    fi

    local key_name
    key_name="$(basename "${key_file}")"
    log_info "Verifying Ansible repository commit signature (${key_name})"
    if ! verify_git_commit "${host_repo_dir}" "HEAD" "${key_file}" \
        "${repo_url}"; then
        log_error "Refusing to execute unverified Ansible repository"
        cleanup_ansible_temp_dirs
        return 1
    fi

    local target_var_tmp="${target_root}/var/tmp"
    if ! chroot_create_directory "${target_root}" "${target_var_tmp}"; then
        cleanup_ansible_temp_dirs
        return 1
    fi

    local chroot_mount_dir chroot_pull_dir
    chroot_mount_dir="$(mktemp --directory --tmpdir="${target_var_tmp}" \
        "fluffy-ansible-src.XXXXXX")"
    chroot_pull_dir="$(mktemp --directory --tmpdir="${target_var_tmp}" \
        "fluffy-ansible-pull.XXXXXX")"
    _active_ansible_tmp_dirs+=("${chroot_mount_dir}" "${chroot_pull_dir}")

    local chroot_mount_rel chroot_pull_rel
    chroot_mount_rel="/var/tmp/$(basename "${chroot_mount_dir}")"
    chroot_pull_rel="/var/tmp/$(basename "${chroot_pull_dir}")"

    local exit_code=0
    local unmount_rc=0
    if chroot_managed_mount "${target_root}" "_active_ansible_mounts" \
        --bind --options "ro" "${host_repo_dir}" "${chroot_mount_dir}"; then
        local pull_cmd="ansible-pull --directory='${chroot_pull_rel}'"
        pull_cmd+=" --purge --url='file://${chroot_mount_rel}'"
        chroot_run "${target_root}" "${pull_cmd}" || exit_code="${?}"
        managed_unmount_all "_active_ansible_mounts" || unmount_rc="${?}"
        if (( unmount_rc != 0 && exit_code == 0 )); then
            exit_code="${unmount_rc}"
        fi
    else
        exit_code="${?}"
    fi

    if (( exit_code == 0 )); then
        local seed_parent="${target_root}/var/lib/ansible"
        local seed_dir="${seed_parent}/potential-memory"
        if ! chroot_create_directory "${target_root}" "${seed_parent}" || \
            ! chroot_remove "${target_root}" "${seed_dir}" || \
            ! recursive_copy "${host_repo_dir}" "${seed_dir}" || \
            ! chroot_chmod "${target_root}" 0755 "${seed_dir}"; then
            log_error "Failed to seed Ansible checkout at ${seed_dir}"
            exit_code=1
        fi
    fi

    if (( unmount_rc == 0 )); then
        chroot_remove "${target_root}" "${chroot_mount_dir}"
    fi
    chroot_remove "${target_root}" "${chroot_pull_dir}"
    chroot_remove "${target_root}" "${target_root}/root/.ansible"
    force_remove "${host_repo_dir}"
    _active_ansible_tmp_dirs=()

    return "${exit_code}"
}
