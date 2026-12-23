# === CRIU Chroot & Resumption Execution ===

_tail_safe_chroot_file() {
    if [[ "${1:-}" == "--follow" ]]; then
        local start_arg="${2}" root="${3}" path="${4}"
        local -n out_pid="${5}"
        out_pid=""
        if _is_safe_chroot_file "${root}" "${path}"; then
            tail --follow=descriptor "${start_arg}" "${path}" \
                2> /dev/null &
            out_pid="${!}"
        elif [[ -e "${path}" || -L "${path}" ]]; then
            log_warn "Skipping unsafe chroot file: ${path}"
        fi
        return 0
    fi

    local root="${1}" path="${2}" lines="${3}"
    local header="${4:-}" label="${5:-chroot file}"
    if _is_safe_chroot_file "${root}" "${path}"; then
        if [[ -n "${header}" ]]; then
            log_warn "${header}"
        fi
        tail --lines="${lines}" "${path}" >&2 || true
    elif [[ -e "${path}" || -L "${path}" ]]; then
        log_warn "Skipping unsafe ${label}: ${path}"
    fi
}

_stop_chroot_log_tail() {
    local pid="${1:-}"
    if [[ -n "${pid}" ]]; then
        kill "${pid}" 2> /dev/null || true
        wait "${pid}" 2> /dev/null || true
    fi
}

_criu_wait_optional_pid() {
    local pid="${1:-}"
    if [[ -n "${pid}" ]]; then
        wait "${pid}" 2> /dev/null || true
    fi
}

_criu_restore_chroot() {
    local real_target_root="${1}" criu_dir="${2}" criu_verbosity="${3}"
    # Bash local -n array nameref false positive in ShellCheck.
    # shellcheck disable=SC2178
    local -n restore_args_ref="${4}"
    local -n out_ns_init_pid="${5}"
    local exit_file="${real_target_root}/var/tmp/.fluffy-chroot.exit"

    if [[ ! -d "${criu_dir}" || -L "${criu_dir}" ]]; then
        log_error "CRIU checkpoint not found in ${criu_dir}"
        return 1
    fi
    log_info "Restoring CRIU checkpoint for ${real_target_root}"
    chroot_remove "${real_target_root}" "${exit_file}" || return 1
    _cleanup_criu_gpg_sockets "${real_target_root}" || return 1

    local pidfile="${criu_dir}/restore.pid"
    validate_chroot_path "${criu_dir}" "${pidfile}" || return 1
    rm --force "${pidfile}" || return 1
    if ! criu restore \
        --cpu-cap="none" --file-locks --images-dir "${criu_dir}" \
        --link-remap --log-file="restore.log" --pidfile "${pidfile}" \
        --restore-detached --root "${real_target_root}" --tcp-close \
        --verbosity="${criu_verbosity}" "${restore_args_ref[@]}"; then
        # lint: allow-unchecked (best-effort diagnostic log tail)
        _tail_safe_chroot_file "${criu_dir}" "${criu_dir}/restore.log" 50 "" \
            "CRIU log file"
        log_error "CRIU restore failed for ${real_target_root}"
        return 1
    fi
    out_ns_init_pid="$(<"${pidfile}")" || return 1
    log_info "Restored CRIU process tree (PID ${out_ns_init_pid})"
    if ! python3 "${WORK_DIR}/lib/chroot_proc.py" resume \
        --target-root "${real_target_root}"; then
        log_error "Failed to resume stopped chroot processes for" \
            "${real_target_root}"
        kill_chroot_processes "${real_target_root}" || true
        return 1
    fi
}

_criu_stage_start_files() {
    local real_target_root="${1}" criu_dir="${2}"
    local criu_tunables="${3}" cmd_str="${4}"
    local log_file="${real_target_root}/var/tmp/.fluffy-chroot.log"
    local exit_file="${real_target_root}/var/tmp/.fluffy-chroot.exit"
    local cmd_file="${real_target_root}/var/tmp/.fluffy-chroot-cmd.sh"
    local criu_py_rel="/var/tmp/.fluffy-criu-py"
    local criu_py_dir="${real_target_root}${criu_py_rel}"

    local tunables_export=""
    if [[ -n "${criu_tunables}" ]]; then
        local quoted_tunables=""
        printf -v quoted_tunables '%q' "${criu_tunables}"
        tunables_export="export GLIBC_TUNABLES=${quoted_tunables}
export PYTHONPATH=\"${criu_py_rel}\""
    fi

    force_remove "${criu_dir}" || return 1
    rm --force "${exit_file}" "${log_file}" || return 1
    chroot_remove "${real_target_root}" "${criu_py_dir}" || return 1
    chroot_create_empty_file "${real_target_root}" "${log_file}" || return 1

    if [[ -n "${criu_tunables}" ]]; then
        chroot_create_directory "${real_target_root}" "${criu_py_dir}" \
            || return 1
        chroot_create_file "${real_target_root}" \
            "${criu_py_dir}/sitecustomize.py" \
            'import os

if os.environ.get("GLIBC_TUNABLES"):
    try:
        from portage.package.ebuild._config import special_env_vars

        special_env_vars.environ_whitelist |= {"GLIBC_TUNABLES"}
        if os.environ.get("PYTHONPATH") == "/var/tmp/.fluffy-criu-py":
            special_env_vars.environ_filter |= {"PYTHONPATH"}
    except Exception:
        pass' "0644" || return 1
    fi

    chroot_create_file "${real_target_root}" "${cmd_file}" "#!/bin/bash
export TERM=\"dumb\"
${tunables_export}
exec < /dev/null >> /var/tmp/.fluffy-chroot.log 2>&1
set +e
(
    source /etc/profile 2> /dev/null || true
    set -e
    ${cmd_str}
)
rc=\$?
printf \"%s\n\" \"\${rc}\" > /var/tmp/.fluffy-chroot.exit
exit \"\${rc}\"" "0755" || return 1
}

_criu_wait_for_ns_init_pid() {
    local real_target_root="${1}" unshare_pid="${2}" exit_file="${3}"
    local -n _cwfn_out_pid="${4}"

    local attempt discovered_pid=""
    for (( attempt=0; attempt<100; attempt++ )); do
        discovered_pid="$(awk '{print $1; exit}' \
            "/proc/${unshare_pid}/task/${unshare_pid}/children" \
            2> /dev/null)" || discovered_pid=""
        if [[ -n "${discovered_pid}" ]] && \
            is_chroot_process "/proc/${discovered_pid}" \
                "${real_target_root}"; then
            break
        fi
        kill -0 "${unshare_pid}" 2> /dev/null || break
        sleep 0.05
    done
    _cwfn_out_pid="${discovered_pid}"

    if [[ -z "${_cwfn_out_pid}" ]] && \
        ! _is_safe_chroot_file "${real_target_root}" "${exit_file}"; then
        wait "${unshare_pid}" 2> /dev/null || true
        log_error "Failed to start CRIU namespace for ${real_target_root}"
        return 1
    fi
}

_criu_launch_chroot() {
    local real_target_root="${1}" criu_dir="${2}" criu_tunables="${3}"
    # Bash local -n array nameref false positive in ShellCheck.
    # shellcheck disable=SC2178
    local -n extra_env_ref="${4}"
    local -n out_unshare_pid="${5}"
    local ns_init_pid_var="${6}"
    local cmd_str="${7}"

    _criu_stage_start_files "${real_target_root}" "${criu_dir}" \
        "${criu_tunables}" "${cmd_str}" || return 1

    local -a criu_env=(
        "HOME=/root" "PATH=${_CHROOT_DEFAULT_PATH}" "TERM=dumb"
    )
    if [[ -n "${criu_tunables}" ]]; then
        criu_env+=("GLIBC_TUNABLES=${criu_tunables}")
    fi
    if (( ${#extra_env_ref[@]} > 0 )); then
        criu_env+=("${extra_env_ref[@]}")
    fi

    local unshare_bin
    unshare_bin="$(type -P unshare)" || unshare_bin="unshare"

    env --ignore-environment "${criu_env[@]}" \
        "${unshare_bin}" --fork --pid setsid \
        unshare --ipc --mount --uts /bin/bash -c '
        set -e
        target_root="${1}"
        criu_tunables="${2}"
        mount --make-rprivate /
        mount --rbind "${target_root}" "${target_root}"
        cd "${target_root}"
        pivot_root . .oldroot
        mount --types proc proc /proc
        mount --options ro --types sysfs sysfs /sys
        mount --options newinstance,ptmxmode=0666,mode=0620 \
            --types devpts devpts /dev/pts
        umount --lazy /.oldroot
        if [[ -n "${criu_tunables}" ]]; then
            export GLIBC_TUNABLES="${criu_tunables}"
        fi
        exec /bin/bash /var/tmp/.fluffy-chroot-cmd.sh
    ' _ "${real_target_root}" "${criu_tunables}" \
        < /dev/null > /dev/null 2>&1 &
    out_unshare_pid="${!}"

    local exit_file="${real_target_root}/var/tmp/.fluffy-chroot.exit"
    _criu_wait_for_ns_init_pid "${real_target_root}" "${out_unshare_pid}" \
        "${exit_file}" "${ns_init_pid_var}"
}

_criu_dump_chroot() {
    local real_target_root="${1}" criu_dir="${2}" ns_init_pid="${3}"
    local unshare_pid="${4}" tail_pid="${5}" criu_verbosity="${6}"
    # Bash local -n array nameref false positive in ShellCheck.
    # shellcheck disable=SC2178
    local -n dump_args_ref="${7}"

    log_warn "Timeout (${CHROOT_TIMEOUT}) reached; checkpointing with CRIU"
    if ! wait_for_criu_safe_point "${real_target_root}"; then
        # lint: allow-unchecked (best-effort log tail teardown)
        _stop_chroot_log_tail "${tail_pid}"
        force_remove "${criu_dir}" || true
        kill_chroot_processes "${real_target_root}" || true
        # lint: allow-unchecked (best-effort worker reap)
        _criu_wait_optional_pid "${unshare_pid}"
        log_error "Aborting CRIU dump for ${real_target_root}:" \
            "safe point not reached"
        return 1
    fi

    if ! kill -0 "${ns_init_pid}" 2> /dev/null; then
        log_info "Chroot process finished while waiting for CRIU safe point"
        return 0
    fi

    # lint: allow-unchecked (best-effort log tail teardown)
    _stop_chroot_log_tail "${tail_pid}"
    force_remove "${criu_dir}" || return 1
    mkdir --parents "$(dirname -- "${criu_dir}")" || return 1
    mkdir --mode=0700 "${criu_dir}" || return 1

    if ! criu dump \
        --file-locks --ghost-limit "1G" --images-dir "${criu_dir}" \
        --link-remap --log-file="dump.log" --network-lock "skip" \
        --tcp-close --tree "${ns_init_pid}" \
        --verbosity="${criu_verbosity}" "${dump_args_ref[@]}"; then
        # lint: allow-unchecked (best-effort diagnostic log tail)
        _tail_safe_chroot_file "${criu_dir}" "${criu_dir}/dump.log" 50 "" \
            "CRIU log file"
        force_remove "${criu_dir}" || true
        kill_chroot_processes "${real_target_root}" || true
        # lint: allow-unchecked (best-effort worker reap)
        _criu_wait_optional_pid "${unshare_pid}"
        log_error "CRIU dump failed for ${real_target_root}"
        return 1
    fi

    local dump_log="${criu_dir}/dump.log"
    validate_chroot_path "${criu_dir}" "${dump_log}" || return 1
    rm --force "${dump_log}" || return 1
    log_info "CRIU checkpoint saved to ${criu_dir}"
    # lint: allow-unchecked (best-effort worker reap)
    _criu_wait_optional_pid "${unshare_pid}"
    kill_chroot_processes "${real_target_root}" || true
    return 124
}

_criu_wait_or_dump() {
    local real_target_root="${1}" criu_dir="${2}" ns_init_pid="${3}"
    local unshare_pid="${4}" tail_pid="${5}" timeout_secs="${6}"
    local criu_verbosity="${7}" dump_args_name="${8}"

    local start_secs="${SECONDS}" timed_out=0
    while [[ -n "${ns_init_pid}" ]] && \
        kill -0 "${ns_init_pid}" 2> /dev/null; do
        if (( timeout_secs > 0 && \
            (SECONDS - start_secs) >= timeout_secs )); then
            timed_out=1
            break
        fi
        sleep 1
    done

    if (( timed_out == 0 )) || [[ -z "${ns_init_pid}" ]] || \
        ! kill -0 "${ns_init_pid}" 2> /dev/null; then
        return 0
    fi

    _criu_dump_chroot "${real_target_root}" "${criu_dir}" "${ns_init_pid}" \
        "${unshare_pid}" "${tail_pid}" "${criu_verbosity}" "${dump_args_name}"
}

_criu_finalize_exit() {
    local real_target_root="${1}" criu_dir="${2}"
    local log_file="${real_target_root}/var/tmp/.fluffy-chroot.log"
    local exit_file="${real_target_root}/var/tmp/.fluffy-chroot.exit"
    local cmd_file="${real_target_root}/var/tmp/.fluffy-chroot-cmd.sh"
    local criu_py_dir="${real_target_root}/var/tmp/.fluffy-criu-py"

    local exit_code=1 exit_file_missing=0
    if _is_safe_chroot_file "${real_target_root}" "${exit_file}"; then
        if ! exit_code="$(_read_chroot_exit_code "${exit_file}")"; then
            exit_code=1
            log_warn \
                "Invalid chroot exit code in ${exit_file}; defaulting to 1"
        fi
    elif [[ -e "${exit_file}" || -L "${exit_file}" ]]; then
        log_warn "Skipping unsafe chroot file: ${exit_file}"
    else
        exit_file_missing=1
    fi

    if [[ "${exit_code}" != "0" ]]; then
        log_warn "Chroot execution failed with exit code ${exit_code}"
        if (( exit_file_missing == 1 )); then
            log_warn "Exit code file (${exit_file}) not found"
        fi
        log_warn "Kernel dmesg (last 30 lines):"
        dmesg --ctime 2> /dev/null | tail --lines=30 >&2 || true
        _tail_safe_chroot_file "${criu_dir}" "${criu_dir}/restore.log" 100 \
            "CRIU restore log output:" "CRIU log file" || true
        _tail_safe_chroot_file "${real_target_root}" "${log_file}" 200 \
            "Chroot command log output:" || true
    else
        rm --force "${cmd_file}" "${exit_file}" "${log_file}" || true
        chroot_remove "${real_target_root}" "${criu_py_dir}" \
            2> /dev/null || true
        force_remove "${criu_dir}" || true
    fi
    rmdir "${real_target_root}/.oldroot" 2> /dev/null || true
    kill_chroot_processes "${real_target_root}" || true
    return "${exit_code}"
}

_criu_resolve_verbosity() {
    local verbosity="${CRIU_VERBOSITY:-2}"
    case "${verbosity}" in
        1|2|3|4) printf '%s\n' "${verbosity}" ;;
        *)
            log_warn "Invalid CRIU_VERBOSITY '${verbosity}'; using 2"
            printf '2\n'
            ;;
    esac
}

_criu_validate_paths() {
    local real_target_root="${1}" criu_dir="${2}"
    local real_criu_dir
    real_criu_dir="$(realpath --canonicalize-missing -- "${criu_dir}")" \
        || return 1
    if [[ "${real_criu_dir}" == "${real_target_root}" || \
        "${real_criu_dir}" == "${real_target_root%/}/"* ]]; then
        log_error "CRIU directory must be outside chroot root: ${criu_dir}"
        return 1
    fi
    local rel
    for rel in \
        "/var/tmp" \
        "/var/tmp/.fluffy-chroot.log" \
        "/var/tmp/.fluffy-chroot-cmd.sh" \
        "/var/tmp/.fluffy-criu-py"; do
        validate_chroot_path "${real_target_root}" \
            "${real_target_root}${rel}" || return 1
    done
}

chroot_run_criu() {
    # shellcheck disable=SC2034
    local -a extra_env=()
    local -a positional_args=()
    _parse_chroot_run_options "chroot_run_criu" extra_env positional_args \
        "${@}" || return 1
    set -- "${positional_args[@]}"

    local real_target_root
    real_target_root="$(realpath "${1}")" || return 1
    shift

    prepare_criu_chroot_filesystem "${real_target_root}" || return 1

    local criu_dir
    criu_dir="$(get_criu_dir "${real_target_root}")" || return 1
    _criu_validate_paths "${real_target_root}" "${criu_dir}" || return 1

    local criu_tunables criu_verbosity
    criu_tunables="$(get_criu_glibc_tunables)" || return 1
    criu_verbosity="$(_criu_resolve_verbosity)" || return 1

    # shellcheck disable=SC2034
    local -a ext_dump_args=()
    # shellcheck disable=SC2034
    local -a ext_restore_args=()
    collect_criu_ext_mount_maps "${real_target_root}" \
        ext_dump_args ext_restore_args || return 1

    local timeout_secs=0
    if [[ -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ]]; then
        timeout_secs="$(parse_duration_seconds "${CHROOT_TIMEOUT}")" \
            || return 1
    fi

    local ns_init_pid="" unshare_pid=""
    if [[ "${CHROOT_CRIU_RESUME:-0}" == "1" ]]; then
        _criu_restore_chroot "${real_target_root}" "${criu_dir}" \
            "${criu_verbosity}" ext_restore_args ns_init_pid || return 1
    else
        _criu_launch_chroot "${real_target_root}" "${criu_dir}" \
            "${criu_tunables}" extra_env unshare_pid ns_init_pid "${*}" \
            || return 1
    fi

    local tail_start_arg="--lines=+1" tail_pid=""
    if _is_safe_chroot_file "${criu_dir}" "${criu_dir}/restore.log"; then
        tail_start_arg="--lines=0"
    fi
    _tail_safe_chroot_file --follow "${tail_start_arg}" "${real_target_root}" \
        "${real_target_root}/var/tmp/.fluffy-chroot.log" tail_pid || true

    local wait_rc=0
    _criu_wait_or_dump "${real_target_root}" "${criu_dir}" \
        "${ns_init_pid}" "${unshare_pid}" "${tail_pid}" "${timeout_secs}" \
        "${criu_verbosity}" ext_dump_args || wait_rc="${?}"
    if (( wait_rc != 0 )); then
        return "${wait_rc}"
    fi

    _criu_wait_optional_pid "${unshare_pid}" || true
    sleep 0.2
    _stop_chroot_log_tail "${tail_pid}" || true
    _criu_finalize_exit "${real_target_root}" "${criu_dir}"
}
