# === Stage Build Lifecycle ===

init_build_parallelism() {
    local no_jobs="${1:-0}"

    cpus="$(nproc)"
    emerge_jobs="${cpus}"
    if (( no_jobs == 1 )); then
        emerge_jobs=1
    fi
    make_jobs="${cpus}"
    # shellcheck disable=SC2034
    readonly cpus emerge_jobs make_jobs
}

init_stage_build() {
    local no_jobs="${1}"
    local timeout="${2}"
    local start_time="${3}"
    local profile="${4}"
    local resume="${5}"
    local resume_id="${6}"

    init_timeout_deadline "${timeout}" "${start_time}"
    init_build_parallelism "${no_jobs}"

    check_root
    register_criu_required_command "${timeout}" "${resume}"
    check_required_commands

    readonly STAGE_DIR="${BUILD_DIR}/stage"
    prepare_stage_environment "${STAGE_DIR}" "${profile}" \
        "${resume}" "${resume_id}"
}

_fetch_chroot_stage_with_prefetch() {
    local target_root="${1}"
    local profile="${2}"
    local stage_profile="${3}"
    local stage_type="${4}"
    local seed_arch="${5}"
    local seed_name="${6}"
    local mount_binpkgs="${7}"

    load_ebuild_repositories || return 1

    if (( mount_binpkgs == 1 )); then
        start_binary_packages_mount "${profile}" || return 1
    fi

    start_ebuild_repositories_download || return 1

    local stage_rc=0
    if [[ -n "${seed_arch}" ]]; then
        fetch_seed_stage "${target_root}" "${seed_arch}" "${seed_name}" \
            || stage_rc="${?}"
    else
        fetch_project_stage "${target_root}" "${stage_profile}" \
            "${stage_type}" || stage_rc="${?}"
    fi

    if (( stage_rc != 0 )); then
        log_error "Stage fetch failed; cancelling background prefetch workers"
        cancel_ebuild_repositories_download # lint: allow-unchecked
        cancel_binary_packages_mount # lint: allow-unchecked
        return "${stage_rc}"
    fi

    if ! finish_ebuild_repositories_download; then
        cancel_binary_packages_mount # lint: allow-unchecked
        return 1
    fi
}

_setup_chroot_target_config() {
    local target_root="${1}"
    local profile="${2}"
    local portage_conf="${3}"
    local install_gpg_key="${4}"
    local install_secureboot="${5}"
    local mount_binpkgs="${6}"

    if [[ -n "${portage_conf}" ]]; then
        if ! configure_portage "${target_root}" "${profile}" \
            "${portage_conf}"; then
            cancel_binary_packages_mount
            return 1
        fi
    else
        if ! configure_ebuild_repositories "${target_root}"; then
            cancel_binary_packages_mount
            return 1
        fi
    fi

    if ! mount_repos "${target_root}"; then
        cancel_binary_packages_mount
        return 1
    fi

    if (( install_gpg_key == 1 )); then
        if ! install_portage_gpg_key "${target_root}"; then
            cancel_binary_packages_mount
            return 1
        fi
    fi

    if (( install_secureboot == 1 )); then
        if ! install_secureboot_keys "${target_root}"; then
            cancel_binary_packages_mount
            return 1
        fi
    fi

    if (( mount_binpkgs == 1 )); then
        finish_binary_packages_mount "${target_root}" || return 1
    fi
}

prepare_chroot_environment() {
    local install_gpg_key=0
    local mount_binpkgs=1
    local portage_conf="install"
    local install_secureboot=0
    local seed_arch=""
    local seed_name=""
    local stage_profile=""
    local stage_type="stage3"

    while (( $# > 0 )); do
        case "${1}" in
            --gpg-key)
                install_gpg_key=1
                shift
                ;;
            --no-binpkgs)
                mount_binpkgs=0
                shift
                ;;
            --portage-conf|--seed-arch|--seed-name|--stage-profile|\
            --stage-type)
                if (( $# < 2 )); then
                    log_error "prepare_chroot_environment: ${1} needs arg"
                    return 1
                fi
                case "${1}" in
                    --portage-conf) portage_conf="${2}" ;;
                    --seed-arch) seed_arch="${2}" ;;
                    --seed-name) seed_name="${2}" ;;
                    --stage-profile) stage_profile="${2}" ;;
                    --stage-type) stage_type="${2}" ;;
                esac
                shift 2
                ;;
            --secureboot-keys)
                install_secureboot=1
                shift
                ;;
            --)
                shift
                break
                ;;
            --*)
                log_error "prepare_chroot_environment: unknown option: ${1}"
                return 1
                ;;
            *)
                break
                ;;
        esac
    done

    if (( $# != 2 )); then
        log_error "prepare_chroot_environment requires target_root and profile"
        return 1
    fi

    local target_root="${1}"
    local profile="${2}"
    if [[ -z "${stage_profile}" ]]; then
        stage_profile="${profile}"
    fi

    if [[ -n "${seed_arch}" && -z "${seed_name}" ]] || \
        [[ -z "${seed_arch}" && -n "${seed_name}" ]]; then
        log_error \
            "--seed-arch and --seed-name must be specified together"
        return 1
    fi

    _fetch_chroot_stage_with_prefetch "${target_root}" "${profile}" \
        "${stage_profile}" "${stage_type}" "${seed_arch}" "${seed_name}" \
        "${mount_binpkgs}" || return "${?}"
    _setup_chroot_target_config "${target_root}" "${profile}" \
        "${portage_conf}" "${install_gpg_key}" "${install_secureboot}" \
        "${mount_binpkgs}"
}

prepare_stage3_mounts_and_keys() {
    local stage_dir="${1}"
    local profile="${2}"
    local configure_stage3_portage="${3:-0}"

    start_binary_packages_mount "${profile}" || return 1

    if (( configure_stage3_portage == 1 )); then
        if ! create_directory "${stage_dir}/etc/portage" \
            || ! configure_portage "${stage_dir}" "${profile}" "stage3"; then
            cancel_binary_packages_mount
            return 1
        fi
    fi

    if ! mount_repos "${stage_dir}" \
        || ! install_portage_gpg_key "${stage_dir}" \
        || ! install_secureboot_keys "${stage_dir}"; then
        cancel_binary_packages_mount
        return 1
    fi

    finish_binary_packages_mount "${stage_dir}"
}

prepare_stage_environment() {
    local stage_dir="${1}"
    local profile="${2}"
    local resume="${3}"
    local resume_id="${4}"

    local criu_dir
    criu_dir="$(get_criu_dir "${stage_dir}")"

    if (( resume == 1 )); then
        if [[ -z "${resume_id}" ]]; then
            log_error "Resume requested but no resume ID provided"
            return 1
        fi
        validate_path_segment "${resume_id}" "resume ID" || return 1
        if [[ ! -d "${criu_dir}" || -L "${criu_dir}" ]]; then
            log_error "CRIU checkpoint not found in ${criu_dir}"
            return 1
        fi
        log_info "Resuming on mounted filesystem for ${profile}"

        prepare_stage3_mounts_and_keys "${stage_dir}" "${profile}"
    else
        force_remove "${criu_dir}"
        prepare_chroot_environment \
            --gpg-key \
            --portage-conf "stage3" \
            --secureboot-keys \
            "${stage_dir}" "${profile}"
    fi
}

_upload_binpkgs_with_publish() {
    local stage_dir="${1}"
    local profile="${2}"
    local publish_label="${3}"
    shift 3

    local publish_rc=0
    local upload_rc=0
    (
        _active_temp_paths=()
        trap '_cleanup_background_worker' EXIT
        trap 'exit 143' INT TERM
        upload_mounted_binary_packages "${stage_dir}" "${profile}"
    ) &
    _binpkg_upload_pid="${!}"

    "${@}" || publish_rc="${?}"

    if (( publish_rc != 0 )); then
        log_error \
            "${publish_label} failed; cancelling binary package upload"
        cancel_binary_packages_upload # lint: allow-unchecked
    else
        local upload_pid="${_binpkg_upload_pid}"
        _binpkg_upload_pid=""
        wait "${upload_pid}" || upload_rc="${?}"
        if (( upload_rc != 0 )); then
            log_error "Background binary package upload failed"
        fi
    fi

    if (( publish_rc != 0 || upload_rc != 0 )); then
        unmount_binary_packages || true
        if (( publish_rc != 0 )); then
            return "${publish_rc}"
        fi
        return "${upload_rc}"
    fi

    unmount_binary_packages
}

_clear_resume_stages_warn() {
    local profile="${1}" resume_id="${2}" warn_msg="${3}"
    shift 3
    if [[ -z "${resume_id}" ]] || (( $# == 0 )); then
        return 0
    fi
    clear_resume_stage "${profile}" "${resume_id}" "${@}" \
        || log_warn "${warn_msg}"
}

_cleanup_final_attempt_timeout() {
    local profile="${1}" resume_id="${2}" phase_label="${3}"
    local resume_stage="${4}" err_prefix="Final attempt timed out"
    shift 4
    if [[ -n "${phase_label}" ]]; then
        err_prefix+=" during ${phase_label}"
    fi
    log_error "${err_prefix}; skipping resume snapshot upload"
    local warn_msg="Failed to clear ${resume_stage} resume snapshot for"
    warn_msg+=" ${profile} (${resume_id}); continuing timeout cleanup"
    _clear_resume_stages_warn "${profile}" "${resume_id}" "${warn_msg}" \
        "${resume_stage}" "${@}"
}

handoff_resume_stage() {
    local upload_binpkgs=0
    if [[ "${1:-}" == "--upload-binpkgs" ]]; then
        upload_binpkgs=1
        shift
    fi
    local target_dir="${1}" profile="${2}" resume_id="${3}"
    local resume_stage="${4}" handoff_rc=0
    shift 4
    if (( upload_binpkgs == 1 )); then
        _upload_binpkgs_with_publish "${target_dir}" "${profile}" \
            "Resume stage publish" publish_resume_stage "${target_dir}" \
            "${profile}" "${resume_id}" "${resume_stage}" || handoff_rc="${?}"
    else
        publish_resume_stage "${target_dir}" "${profile}" \
            "${resume_id}" "${resume_stage}" || exit 1
    fi
    if (( handoff_rc == 0 )); then
        local warn_msg="Failed to clear prior ${resume_stage} resume"
        warn_msg+=" snapshots; continuing ${resume_stage} handoff"
        _clear_resume_stages_warn "${profile}" "${resume_id}" \
            "${warn_msg}" "${@}"
    fi
    exit "${handoff_rc}"
}

handle_bootstrap_timeout() {
    local target_dir="${1}" profile="${2}" timeout="${3}" resume_id="${4}"
    local no_resume_save="${5:-0}" phase_label="${6}" resume_stage="${7}"
    shift 7
    local -a prior_stages=("${@}")

    log_warn "${phase_label} timed out (${timeout} budget)"
    if [[ -n "${resume_id}" ]] && (( no_resume_save == 0 )); then
        unmount_repos || exit 1
        handoff_resume_stage "${target_dir}" "${profile}" \
            "${resume_id}" "${resume_stage}" "${prior_stages[@]}"
    fi

    unmount_repos \
        || log_warn "Failed to unmount ebuild repositories after" \
            "${phase_label} timeout"
    if (( no_resume_save == 1 )); then
        _cleanup_final_attempt_timeout "${profile}" "${resume_id}" \
            "${phase_label}" "${resume_stage}" "${prior_stages[@]}"
    fi
    exit 124
}

_remove_failed_build_criu() {
    local target_dir="${1}" criu_dir=""
    if criu_dir="$(get_criu_dir "${target_dir}")"; then
        force_remove "${criu_dir}" \
            || log_warn "Failed to remove CRIU directory ${criu_dir}"
    else
        log_warn "Failed to resolve CRIU directory for ${target_dir}"
    fi
}

handle_bootstrap_failure() {
    local target_dir="${1}" profile="${2}" resume_id="${3}" exit_code="${4}"
    shift 4
    local warn_msg="Failed to clear resume snapshots for"
    warn_msg+=" ${profile} (${resume_id}); continuing failure cleanup"
    _clear_resume_stages_warn "${profile}" "${resume_id}" "${warn_msg}" "${@}"
    unmount_repos \
        || log_warn "Failed to unmount ebuild repositories after" \
            "bootstrap failure"
    unmount_signing_keys \
        || log_warn "Failed to unmount signing keys after bootstrap failure"
    upload_portage_failure_logs "${exit_code}" \
        || log_warn "Failed to upload Portage failure logs"
    force_remove "${target_dir}" \
        || log_warn "Failed to remove bootstrap directory ${target_dir}"
    _remove_failed_build_criu "${target_dir}"
    exit "${exit_code}"
}

handle_build_timeout() {
    local stage_dir="${1}" profile="${2}" timeout="${3}" resume_id="${4}"
    local no_resume_save="${5:-0}"
    shift "$(( $# >= 5 ? 5 : $# ))"
    local -a prior_stages=("${@}")

    log_warn "Build timed out (${timeout} budget)"
    if [[ -n "${resume_id}" ]] && (( no_resume_save == 0 )); then
        unmount_binary_packages_chroot || exit 1
        unmount_repos || exit 1
        handoff_resume_stage --upload-binpkgs "${stage_dir}" "${profile}" \
            "${resume_id}" "stage3" "${prior_stages[@]}"
    fi

    unmount_binary_packages_chroot \
        || log_warn "Failed to unmount chroot binary packages after" \
            "build timeout"
    unmount_repos \
        || log_warn "Failed to unmount ebuild repositories after build timeout"
    if (( no_resume_save == 1 )); then
        _cleanup_final_attempt_timeout "${profile}" "${resume_id}" \
            "" "stage3" "${prior_stages[@]}"
    fi

    local upload_rc=0
    upload_mounted_binary_packages "${stage_dir}" "${profile}" \
        || upload_rc="${?}"
    if (( upload_rc != 0 )); then
        unmount_binary_packages || true
        log_error "Binary package upload failed after timeout"
        if (( upload_rc == 124 )); then
            exit 1
        fi
        exit "${upload_rc}"
    fi
    unmount_binary_packages \
        || log_warn "Failed to unmount binary packages after build timeout"
    exit 124
}

handle_build_failure() {
    local stage_dir="${1}" profile="${2}" resume_id="${3}" exit_code="${4}"
    shift 4
    log_warn "Build failed with exit code ${exit_code};" \
        "uploading built packages"
    local warn_msg="Failed to clear stage3 resume snapshot for"
    warn_msg+=" ${profile} (${resume_id}); continuing failure cleanup"
    _clear_resume_stages_warn "${profile}" "${resume_id}" "${warn_msg}" \
        "stage3" "${@}"
    upload_mounted_binary_packages "${stage_dir}" "${profile}" \
        || log_warn "Failed to upload built binary packages after build failure"
    unmount_binary_packages \
        || log_warn "Failed to unmount binary packages after build failure"
    unmount_repos \
        || log_warn "Failed to unmount ebuild repositories after build failure"
    unmount_signing_keys \
        || log_warn "Failed to unmount signing keys after build failure"
    remove_portage_configuration "${stage_dir}" \
        || log_warn "Failed to remove Portage configuration after build failure"
    upload_portage_failure_logs "${exit_code}" \
        || log_warn "Failed to upload Portage failure logs"
    force_remove "${stage_dir}" \
        || log_warn "Failed to remove stage directory ${stage_dir}"
    _remove_failed_build_criu "${stage_dir}"
    exit "${exit_code}"
}

finish_stage_build() {
    local stage_dir="${1}"
    local profile="${2}"
    local resume_id="${3}"
    local publish_stage="${4}"
    shift 4
    local -a extra_resume_stages=("${@}")

    unmount_repos
    remove_portage_configuration "${stage_dir}"
    unmount_signing_keys

    if [[ -n "${publish_stage}" ]]; then
        _upload_binpkgs_with_publish "${stage_dir}" "${profile}" \
            "Stage archive publish" \
            publish_stage_archive "${stage_dir}" "${profile}" \
            "${publish_stage}" || return "${?}"
    else
        local upload_rc=0
        upload_mounted_binary_packages "${stage_dir}" "${profile}" \
            || upload_rc="${?}"
        if (( upload_rc != 0 )); then
            unmount_binary_packages || true
            return "${upload_rc}"
        fi
        unmount_binary_packages
    fi

    local clear_pid=""
    if [[ -n "${resume_id}" ]]; then
        (
            _active_temp_paths=()
            trap '_cleanup_background_worker' EXIT
            trap 'exit 143' INT TERM
            clear_resume_stage "${profile}" "${resume_id}" \
                "stage3" "${extra_resume_stages[@]}"
        ) &
        clear_pid="${!}"
    fi

    local remove_rc=0
    force_remove "${stage_dir}" || remove_rc="${?}"
    if (( remove_rc == 0 )); then
        force_remove "$(get_criu_dir "${stage_dir}")" || remove_rc="${?}"
    fi

    if [[ -n "${clear_pid}" ]]; then
        if (( remove_rc != 0 )); then
            _terminate_background_worker "${clear_pid}"
            return "${remove_rc}"
        fi
        if ! wait "${clear_pid}"; then
            log_warn "Failed to clear resume snapshots for" \
                "${profile} (${resume_id}); build already published"
        fi
    elif (( remove_rc != 0 )); then
        return "${remove_rc}"
    fi
}
