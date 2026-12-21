# === Ebuild Repositories ===

_repo_entries=()
load_ebuild_repositories() {
    if [[ -v _ebuild_repositories_loaded ]]; then
        return
    fi

    local repo_entry
    while IFS= read -r repo_entry; do
        if [[ -z "${repo_entry}" ]]; then continue; fi

        _repo_entries+=("${repo_entry}")
    done <<< "${REPOS}"

    readonly _ebuild_repositories_loaded=1
}

_is_portage_owned_repo() {
    local repo_dir="${1}"
    local head_file="${repo_dir}/.git/HEAD"
    if [[ ! -d "${repo_dir}" || ! -f "${head_file}" ]]; then
        return 1
    fi

    local dir_owner head_owner
    dir_owner="$(stat --format="%u:%g" "${repo_dir}" 2> /dev/null)" \
        || return 1
    head_owner="$(stat --format="%u:%g" "${head_file}" 2> /dev/null)" \
        || return 1
    [[ "${dir_owner}" == "250:250" && "${head_owner}" == "250:250" ]]
}

_can_sync_repo_as_portage() {
    local parent_dir="${1}"
    if (( EUID != 0 )); then
        return 1
    fi
    if ! command -v setpriv > /dev/null 2>&1; then
        return 1
    fi
    setpriv --clear-groups --regid=250 --reuid=250 \
        test -w "${parent_dir}" 2> /dev/null \
        && setpriv --clear-groups --regid=250 --reuid=250 \
            test -x "${parent_dir}" 2> /dev/null
}

_run_portage_git() {
    local parent_dir="${1}"
    shift
    (
        cd "${parent_dir}" \
            && GIT_CONFIG_GLOBAL=/dev/null \
                HOME=/nonexistent \
                XDG_CONFIG_HOME=/nonexistent \
                setpriv --clear-groups --regid=250 --reuid=250 \
                git "${@}"
    )
}

_git_network_attempt() {
    local runner="${1}"
    local parent_dir="${2}"
    local clean_mode="${3}"
    local clean_target="${4}"
    shift 4

    if [[ "${clean_mode}" == "remove" ]]; then
        force_remove "${clean_target}"
    elif [[ "${clean_mode}" == "empty" ]]; then
        find "${clean_target}" -mindepth 1 -maxdepth 1 \
            -exec rm --force --recursive -- {} +
    fi

    if [[ "${runner}" == "portage" ]]; then
        _run_portage_git "${parent_dir}" "${@}"
    else
        git "${@}"
    fi
}

git_network_retry() {
    local runner="direct"
    local parent_dir=""
    local clean_mode=""
    local clean_target=""

    while (( $# > 0 )); do
        case "${1}" in
            --clean-dir)
                (( $# >= 2 )) || return 1
                clean_mode="empty"
                clean_target="${2}"
                shift 2
                ;;
            --portage-dir)
                (( $# >= 2 )) || return 1
                runner="portage"
                parent_dir="${2}"
                shift 2
                ;;
            --remove-dir)
                (( $# >= 2 )) || return 1
                clean_mode="remove"
                clean_target="${2}"
                shift 2
                ;;
            --)
                shift
                break
                ;;
            *)
                break
                ;;
        esac
    done

    local max_attempts="${GIT_RETRY_MAX_ATTEMPTS:-3}"
    local delay="${GIT_RETRY_DELAY:-2}"
    local low_speed_limit="${GIT_HTTP_LOW_SPEED_LIMIT:-1000}"
    local low_speed_time="${GIT_HTTP_LOW_SPEED_TIME:-60}"

    validate_non_negative_integer "${low_speed_limit}" \
        "GIT_HTTP_LOW_SPEED_LIMIT" || return 1
    validate_non_negative_integer "${low_speed_time}" \
        "GIT_HTTP_LOW_SPEED_TIME" || return 1

    retry_command "${max_attempts}" "${delay}" \
        _git_network_attempt "${runner}" "${parent_dir}" \
        "${clean_mode}" "${clean_target}" \
        -c "http.lowSpeedLimit=${low_speed_limit}" \
        -c "http.lowSpeedTime=${low_speed_time}" \
        "${@}"
}

_sync_ebuild_repository() {
    local repo_name="${1}"
    local repo_url="${2}"
    local repo_dir="${3}"
    local parent_dir
    parent_dir="$(dirname "${repo_dir}")"

    if [[ -d "${repo_dir}" ]]; then
        log_info "Updating ${repo_name} in ${repo_dir}"
        if _can_sync_repo_as_portage "${parent_dir}" \
            && _is_portage_owned_repo "${repo_dir}"; then
            git_network_retry --portage-dir "${parent_dir}" -- \
                -C "${repo_dir}" fetch --depth 1 --no-tags origin \
                && _run_portage_git "${parent_dir}" \
                    -C "${repo_dir}" -c checkout.workers=0 \
                    reset --hard FETCH_HEAD
        else
            git_network_retry -- \
                -C "${repo_dir}" -c safe.directory="${repo_dir}" \
                fetch --depth 1 --no-tags origin \
                && git -C "${repo_dir}" -c safe.directory="${repo_dir}" \
                    -c checkout.workers=0 reset --hard FETCH_HEAD || return 1
            if (( EUID == 0 )); then
                chown --recursive 250:250 "${repo_dir}"
            fi
        fi
    else
        log_info "Cloning ${repo_url} into ${repo_dir}"
        if _can_sync_repo_as_portage "${parent_dir}"; then
            git_network_retry --portage-dir "${parent_dir}" \
                --remove-dir "${repo_dir}" -- \
                -c checkout.workers=0 clone \
                --depth 1 --no-tags --quiet \
                "${repo_url}" "${repo_dir}"
        else
            git_network_retry --remove-dir "${repo_dir}" -- \
                -c checkout.workers=0 clone --depth 1 --no-tags --quiet \
                "${repo_url}" "${repo_dir}" || return 1
            if (( EUID == 0 )); then
                chown --recursive 250:250 "${repo_dir}"
            fi
        fi
    fi
}

download_ebuild_repositories() {
    if [[ -v _ebuild_repositories_downloaded ]]; then
        return
    fi

    local max_jobs="${REPO_SYNC_JOBS:-5}"
    if ! [[ "${max_jobs}" =~ ^[1-9][0-9]*$ ]]; then
        log_error "Invalid REPO_SYNC_JOBS value '${max_jobs}';" \
            "must be a positive integer"
        return 1
    fi

    log_info "Downloading ebuild repositories"

    load_ebuild_repositories

    create_directory "${LOCAL_REPOS_DIR}"
    if (( EUID == 0 )); then
        chown 250:250 "${LOCAL_REPOS_DIR}"
    fi

    local -a worker_pids=()
    local -a worker_repos=()
    local next_wait_idx=0
    local sync_failed=0

    local repo_entry
    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name repo_url
        IFS=" " read -r repo_name repo_url _ <<< "${repo_entry}"

        local repo_dir="${LOCAL_REPOS_DIR}/${repo_name}"

        while (( ${#worker_pids[@]} - next_wait_idx >= max_jobs )); do
            if ! wait "${worker_pids[next_wait_idx]}"; then
                log_error "Failed to sync repository" \
                    "${worker_repos[next_wait_idx]}"
                sync_failed=1
            fi
            (( ++next_wait_idx ))
        done

        (
            _sync_ebuild_repository "${repo_name}" "${repo_url}" "${repo_dir}"
        ) &
        worker_pids+=("${!}")
        worker_repos+=("${repo_name}")
    done

    while (( next_wait_idx < ${#worker_pids[@]} )); do
        if ! wait "${worker_pids[next_wait_idx]}"; then
            log_error "Failed to sync repository" \
                "${worker_repos[next_wait_idx]}"
            sync_failed=1
        fi
        (( ++next_wait_idx ))
    done

    if (( sync_failed != 0 )); then
        return 1
    fi

    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name repo_url verify_spec
        IFS=" " read -r repo_name repo_url verify_spec _ <<< "${repo_entry}"

        local repo_dir="${LOCAL_REPOS_DIR}/${repo_name}"

        # Enforce GPG commit signature verification on ebuild repositories
        # using a per-repository isolated keyring (verify_spec) unless an
        # entry explicitly sets 'no-verify'.
        if [[ "${verify_spec:-}" == "no-verify" ]]; then
            log_warn "Commit signature verification skipped for ${repo_name}"
        elif [[ -z "${verify_spec:-}" ]]; then
            log_error \
                "Repository ${repo_name} must specify a key file or 'no-verify'"
            return 1
        else
            validate_path_segment "${verify_spec}" \
                "repository key file" || return 1
            local repo_key_file="${WORK_DIR}/keys/${verify_spec}"
            log_info \
                "Verifying commit signature for ${repo_name} (${verify_spec})"
            verify_git_commit "${repo_dir}" "HEAD" "${repo_key_file}" \
                "${repo_url}" || return 1
        fi
    done

    readonly _ebuild_repositories_downloaded=1
}

_collect_process_children() {
    local _cpc_pid="${1}"
    # shellcheck disable=SC2178 # Nameref targets caller array variable.
    local -n _cpc_out="${2}"
    local _cpc_raw=""
    if { IFS= read -r _cpc_raw \
        < "/proc/${_cpc_pid}/task/${_cpc_pid}/children" \
        || [[ -n "${_cpc_raw}" ]]; } 2> /dev/null \
        && [[ -n "${_cpc_raw}" ]]; then
        local -a _cpc_pids=()
        IFS=" " read -r -a _cpc_pids <<< "${_cpc_raw}"
        _cpc_out+=("${_cpc_pids[@]}")
    fi
}

_is_process_alive() {
    local pid="${1:-}"
    if [[ -z "${pid}" ]] || ! kill -0 "${pid}" 2> /dev/null; then
        return 1
    fi
    local stat_line=""
    if { IFS= read -r stat_line < "/proc/${pid}/stat" \
        || [[ -n "${stat_line}" ]]; } 2> /dev/null; then
        local stat_after="${stat_line##*) }"
        [[ "${stat_after:0:1}" != "Z" ]]
    else
        return 1
    fi
}

_wait_for_pids_exit() {
    local attempts="${1}"
    local delay="${2}"
    shift 2
    local pid alive
    while (( attempts > 0 )); do
        alive=0
        for pid in "${@}"; do
            if _is_process_alive "${pid}"; then
                alive=1
                break
            fi
        done
        if (( alive == 0 )); then
            return 0
        fi
        sleep "${delay}"
        ((attempts--))
    done
    return 1
}

_signal_pids() {
    local sig="${1}"
    shift
    local pid
    for pid in "${@}"; do
        if [[ -n "${pid}" ]]; then
            kill "-${sig}" "${pid}" 2> /dev/null || true
        fi
    done
}

_terminate_background_worker() {
    local pid="${1:-}"
    if [[ -z "${pid}" ]]; then
        return 0
    fi
    if kill -0 "${pid}" 2> /dev/null; then
        local -a child_pids=()
        _collect_process_children "${pid}" child_pids
        _signal_pids TERM "${pid}" "${child_pids[@]}"
    fi
    wait "${pid}" 2> /dev/null || true
}

_cleanup_background_worker() {
    local child_pid
    while IFS= read -r child_pid; do
        if [[ -n "${child_pid}" ]]; then
            kill "${child_pid}" 2> /dev/null || true
        fi
    done < <(jobs -p 2> /dev/null || true)
    if declare -F cleanup_temp_paths > /dev/null 2>&1; then
        cleanup_temp_paths
    fi
}

_cleanup_repo_worker() {
    _cleanup_background_worker
    cleanup_ephemeral_gnupghome
}

_ebuild_repositories_download_pid=""

start_ebuild_repositories_download() {
    load_ebuild_repositories
    _ebuild_repositories_download_pid=""
    if [[ -v _ebuild_repositories_downloaded ]]; then
        return 0
    fi

    (
        _ephemeral_gnupghome=""
        _active_isolated_gnupghomes=()
        _active_temp_paths=()
        trap '_cleanup_repo_worker' EXIT
        trap 'exit 143' INT TERM
        download_ebuild_repositories
    ) &
    _ebuild_repositories_download_pid="${!}"
}

finish_ebuild_repositories_download() {
    if [[ -z "${_ebuild_repositories_download_pid}" ]]; then
        return 0
    fi

    local pid="${_ebuild_repositories_download_pid}"
    _ebuild_repositories_download_pid=""

    if ! wait "${pid}"; then
        log_error "Background ebuild repository download failed"
        return 1
    fi

    if [[ ! -v _ebuild_repositories_downloaded ]]; then
        readonly _ebuild_repositories_downloaded=1
    fi
}

cancel_ebuild_repositories_download() {
    if [[ -z "${_ebuild_repositories_download_pid}" ]]; then
        return 0
    fi

    local pid="${_ebuild_repositories_download_pid}"
    _ebuild_repositories_download_pid=""
    _terminate_background_worker "${pid}"
}

configure_ebuild_repositories() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Configuring ebuild repositories for ${target_display}"

    download_ebuild_repositories

    local repos_conf_dir="${target_root}/etc/portage/repos.conf"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${repos_conf_dir}" || return 1
    else
        create_directory "${repos_conf_dir}"
    fi

    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name repo_url
        IFS=" " read -r repo_name repo_url _ <<< "${repo_entry}"

        # Omit clone-depth and sync-depth: Portage's git sync module
        # (portage(5) / portage.sync.modules.git.GitSync) defaults both to 1
        # for non-volatile /var/db/repos/* repos owned by root or portage.
        local repo_conf="[${repo_name}]
location = /var/db/repos/${repo_name}
sync-type = git
sync-uri = ${repo_url}"
        if [[ -n "${target_root}" ]]; then
            chroot_create_file "${target_root}" \
                "${repos_conf_dir}/${repo_name}.conf" "${repo_conf}" \
                || return 1
        else
            create_file "${repos_conf_dir}/${repo_name}.conf" "${repo_conf}"
        fi
    done
}

_active_repo_mounts=()
mount_repos() {
    local target_root target_display
    normalize_target_root "${1-}" target_root target_display
    log_info "Mounting ebuild repositories for ${target_display}"

    load_ebuild_repositories

    local repos_dir="${target_root}/var/db/repos"
    if [[ -n "${target_root}" ]]; then
        chroot_create_directory "${target_root}" "${repos_dir}" || return 1
    else
        create_directory "${repos_dir}"
    fi

    for repo_entry in "${_repo_entries[@]}"; do
        local repo_name
        IFS=" " read -r repo_name _ <<< "${repo_entry}"

        local source_repo_dir="${LOCAL_REPOS_DIR}/${repo_name}"
        local target_repo_dir="${repos_dir}/${repo_name}"

        if [[ -n "${target_root}" ]]; then
            chroot_create_directory "${target_root}" "${target_repo_dir}" \
                || return 1
            log_debug "Mounting ${source_repo_dir} to ${target_repo_dir}"
            chroot_managed_mount "${target_root}" "_active_repo_mounts" \
                --bind --options "ro" \
                "${source_repo_dir}" "${target_repo_dir}" || return 1
        else
            create_directory "${target_repo_dir}"
            log_debug "Mounting ${source_repo_dir} to ${target_repo_dir}"
            managed_mount "_active_repo_mounts" --bind --options "ro" \
                "${source_repo_dir}" "${target_repo_dir}"
        fi
    done
}

unmount_repos() {
    log_info "Unmounting ebuild repositories"
    managed_unmount_all "_active_repo_mounts"
}

_active_repo_cache_mounts=()
mount_target_repo_staging() {
    local staging_dir="${1}"

    create_directory "${staging_dir}"
    create_directory "${LOCAL_REPOS_DIR}"
    managed_mount "_active_repo_cache_mounts" --bind \
        "${staging_dir}" "${LOCAL_REPOS_DIR}"
}

unmount_target_repo_staging() {
    local staging_dir="${1}"

    managed_unmount_all "_active_repo_cache_mounts" || return "${?}"
    remove_directory "${staging_dir}"
}
