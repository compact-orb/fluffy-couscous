# === CRIU Chroot & Resumption Execution ===

parse_duration_seconds() {
    local duration="${1}"
    if [[ "${duration}" =~ ^([0-9]+)([smhd]?)$ ]]; then
        local val="${BASH_REMATCH[1]}"
        local unit="${BASH_REMATCH[2]}"
        case "${unit}" in
            ""|s) printf "%s\n" "${val}" ;;
            m) printf "%s\n" "$(( val * 60 ))" ;;
            h) printf "%s\n" "$(( val * 3600 ))" ;;
            d) printf "%s\n" "$(( val * 86400 ))" ;;
        esac
    else
        log_error "Invalid timeout duration: ${duration}"
        return 1
    fi
}

TIMEOUT_DEADLINE=0

# Initializes TIMEOUT_DEADLINE when both duration and start epoch are given.
# Without start_epoch (e.g. outside Actions), deadline tracking stays off.
init_timeout_deadline() {
    local duration="${1}"
    local start_epoch="${2:-}"

    if [[ -z "${duration}" || -z "${start_epoch}" ]]; then
        TIMEOUT_DEADLINE=0
        return 0
    fi
    if [[ ! "${start_epoch}" =~ ^[0-9]+$ ]]; then
        log_error "Invalid start timestamp: ${start_epoch}"
        return 1
    fi

    local total_secs
    total_secs="$(parse_duration_seconds "${duration}")"
    TIMEOUT_DEADLINE="$(( start_epoch + total_secs ))"
}

# Prints remaining timeout in seconds, or fallback duration if deadline is off.
get_remaining_timeout() {
    local fallback="${1:-}"
    if (( TIMEOUT_DEADLINE == 0 )); then
        if [[ -n "${fallback}" ]]; then
            printf "%s\n" "${fallback}"
        fi
        return 0
    fi
    local now remaining
    now="$(date +%s)"
    remaining="$(( TIMEOUT_DEADLINE - now ))"
    # Clamp to 1s; 0s disables the timeout check in chroot_run_criu.
    if (( remaining < 1 )); then
        remaining=1
    fi
    printf "%ss\n" "${remaining}"
}

# Returns 0 if no timeout is active or more than min_secs (default 600) remain.
has_enough_timeout() {
    local min_secs="${1:-600}"
    if (( TIMEOUT_DEADLINE == 0 )); then
        return 0
    fi
    local now remaining
    now="$(date +%s)"
    remaining="$(( TIMEOUT_DEADLINE - now ))"
    (( remaining > min_secs ))
}

prepare_criu_chroot_filesystem() {
    prepare_chroot_filesystem "${1}"
}

collect_criu_ext_mount_maps() {
    local real_target_root="${1}"
    local -n dump_args_ref="${2}"
    local -n restore_args_ref="${3}"

    dump_args_ref=()
    restore_args_ref=()

    local -A seen_mounts=()
    local m_point
    while IFS=" " read -r _ m_point _; do
        if [[ "${m_point}" == "${real_target_root}/"* ]]; then
            local rel_mount="${m_point#"${real_target_root}"}"
            case "${rel_mount}" in
                /proc|/proc/*|/dev|/dev/*|/sys|/sys/*|/run|/run/*|/.oldroot*)
                    continue
                    ;;
            esac
            if [[ -v seen_mounts["${rel_mount}"] ]]; then
                continue
            fi
            seen_mounts["${rel_mount}"]=1
            local mount_key="${rel_mount#/}"
            mount_key="${mount_key//\//_}"
            dump_args_ref+=(--ext-mount-map "${rel_mount}:${mount_key}")
            restore_args_ref+=(
                --ext-mount-map "${mount_key}:${real_target_root}${rel_mount}"
            )
        fi
    done < /proc/mounts
}

wait_for_criu_safe_point() {
    local real_target_root="${1}"
    local host_binpkgs_dir=""
    host_binpkgs_dir="$(get_host_binpkgs_dir)"

    # Wait up to 600 seconds if a package is actively writing to
    # /var/cache/binpkgs, fetching distfiles, or invoking gpg/signing keys so
    # no binary package or excluded key file is open during criu dump.
    if ! python3 "${WORK_DIR}/lib/chroot_proc.py" wait-safe-point \
        --binpkgs-dir "${host_binpkgs_dir}" \
        --gpg-dir "${PORTAGE_GPG_DIR:-}" \
        --secureboot-dir "${PORTAGE_SECUREBOOT_DIR:-}" \
        --target-root "${real_target_root}"; then
        log_error \
            "Failed to reach CRIU safe point for ${real_target_root}"
        return 1
    fi

    # Clean up any lingering agent sockets so future invocations after restore
    # never encounter stale sockets.
    local sock_dir sock
    for sock_dir in \
        "${real_target_root}/root/.gnupg" \
        "${real_target_root}${PORTAGE_GPG_DIR}"; do
        validate_chroot_path "${real_target_root}" "${sock_dir}" || return 1
        if [[ -d "${sock_dir}" ]]; then
            for sock in "${sock_dir}/S."*; do
                if [[ -e "${sock}" || -L "${sock}" ]]; then
                    chroot_remove "${real_target_root}" "${sock}" \
                        2> /dev/null || true
                fi
            done
        fi
    done
}

get_criu_glibc_tunables() {
    case "${CRIU_CPU_CLAMP:-none}" in
        none|"")
            return 0
            ;;
        auto)
            local arch
            arch="$(uname --machine)"
            case "${arch}" in
                x86_64)
                    printf "%s" "\
glibc.cpu.hwcaps=-AVX512F,-AVX512CD,-AVX512BW,-AVX512DQ,-AVX512VL,-RTM,-HLE"
                    ;;
                *)
                    # Architecture does not require clamping or unsupported.
                    ;;
            esac
            ;;
        *)
            log_warn \
                "Unknown CRIU_CPU_CLAMP value '${CRIU_CPU_CLAMP}'; ignoring"
            return 0
            ;;
    esac
}

get_criu_dir() {
    local target_root="${1}"

    if [[ -v CRIU_DIR && -n "${CRIU_DIR}" ]]; then
        printf '%s\n' "${CRIU_DIR}"
        return 0
    fi

    local real_target_root
    real_target_root="$(realpath --canonicalize-missing -- "${target_root}")"
    real_target_root="${real_target_root%/}"
    if [[ -z "${real_target_root}" ]]; then
        log_error "Invalid chroot root for CRIU directory: ${target_root}"
        return 1
    fi

    local parent_dir="${real_target_root%/*}"
    local base_name="${real_target_root##*/}"
    printf '%s/.%s.criu\n' "${parent_dir}" "${base_name}"
}

_criu_parse_args() {
    local -n out_extra_env="${1}"
    local -n out_shift="${2}"
    shift 2

    out_shift=0
    while (( $# > 0 )); do
        case "${1}" in
            --env)
                if (( $# < 2 )); then
                    log_error \
                        "chroot_run_criu: --env requires a KEY=VALUE argument"
                    return 1
                fi
                _validate_chroot_env_entry "${2}" || return 1
                out_extra_env+=("${2}")
                shift 2
                out_shift=$(( out_shift + 2 ))
                ;;
            --)
                shift
                out_shift=$(( out_shift + 1 ))
                break
                ;;
            --*)
                log_error "chroot_run_criu: unknown option: ${1}"
                return 1
                ;;
            *)
                break
                ;;
        esac
    done
}

_criu_restore_checkpoint() {
    local real_target_root="${1}"
    local criu_dir="${2}"
    local exit_file="${3}"
    local criu_verbosity="${4}"
    local -n in_ext_restore_args="${5}"
    local -n out_ns_init_pid="${6}"

    if [[ ! -d "${criu_dir}" || -L "${criu_dir}" ]]; then
        log_error "CRIU checkpoint not found in ${criu_dir}"
        return 1
    fi
    log_info "Restoring CRIU checkpoint for ${real_target_root}"
    chroot_remove "${real_target_root}" "${exit_file}" || return 1
    local sock_dir sock
    for sock_dir in \
        "${real_target_root}/root/.gnupg" \
        "${real_target_root}${PORTAGE_GPG_DIR}"; do
        validate_chroot_path "${real_target_root}" "${sock_dir}" || return 1
        if [[ -d "${sock_dir}" ]]; then
            for sock in "${sock_dir}/S."*; do
                if [[ -e "${sock}" || -L "${sock}" ]]; then
                    chroot_remove "${real_target_root}" "${sock}" \
                        2> /dev/null || true
                fi
            done
        fi
    done

    local pidfile="${criu_dir}/restore.pid"
    validate_chroot_path "${criu_dir}" "${pidfile}" || return 1
    rm --force "${pidfile}"
    if ! criu restore \
        --cpu-cap="none" \
        --file-locks \
        --images-dir "${criu_dir}" \
        --link-remap \
        --log-file="restore.log" \
        --pidfile "${pidfile}" \
        --restore-detached \
        --root "${real_target_root}" \
        --tcp-close \
        --verbosity="${criu_verbosity}" \
        "${in_ext_restore_args[@]}"; then
        if _is_safe_chroot_file "${criu_dir}" \
            "${criu_dir}/restore.log"; then
            tail --lines=50 "${criu_dir}/restore.log" >&2 || true
        elif [[ -e "${criu_dir}/restore.log" || \
            -L "${criu_dir}/restore.log" ]]; then
            log_warn "Skipping unsafe chroot file: ${criu_dir}/restore.log"
        fi
        log_error "CRIU restore failed for ${real_target_root}"
        return 1
    fi
    out_ns_init_pid="$(<"${pidfile}")"
    log_info "Restored CRIU process tree (PID ${out_ns_init_pid})"
}

_criu_stage_start_files() {
    local real_target_root="${1}"
    local criu_dir="${2}"
    local log_file="${3}"
    local exit_file="${4}"
    local cmd_file="${5}"
    local criu_py_rel="${6}"
    local criu_py_dir="${7}"
    local criu_tunables="${8}"
    shift 8

    local tunables_export=""
    if [[ -n "${criu_tunables}" ]]; then
        local quoted_tunables=""
        printf -v quoted_tunables '%q' "${criu_tunables}"
        tunables_export="export GLIBC_TUNABLES=${quoted_tunables}
export PYTHONPATH=\"${criu_py_rel}\""
    fi

    force_remove "${criu_dir}"
    rm --force "${exit_file}" "${log_file}"
    chroot_remove "${real_target_root}" "${criu_py_dir}" || return 1
    chroot_create_empty_file "${real_target_root}" "${log_file}" || return 1

    if [[ -n "${criu_tunables}" ]]; then
        local criu_sitecustomize="${criu_py_dir}/sitecustomize.py"
        chroot_create_directory "${real_target_root}" "${criu_py_dir}" \
            || return 1
        chroot_create_file "${real_target_root}" "${criu_sitecustomize}" \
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
    ${*}
)
rc=\$?
printf \"%s\n\" \"\${rc}\" > /var/tmp/.fluffy-chroot.exit
exit \"\${rc}\"" "0755" || return 1
}

_criu_start_namespace() {
    local real_target_root="${1}"
    local exit_file="${2}"
    local criu_tunables="${3}"
    local -n in_extra_env="${4}"
    local -n out_unshare_pid="${5}"
    local -n out_ns_init_pid="${6}"

    local -a criu_env=(
        "HOME=/root"
        "PATH=${_CHROOT_DEFAULT_PATH}"
        "TERM=dumb"
    )
    if [[ -n "${criu_tunables}" ]]; then
        criu_env+=("GLIBC_TUNABLES=${criu_tunables}")
    fi
    if (( ${#in_extra_env[@]} > 0 )); then
        criu_env+=("${in_extra_env[@]}")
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

    local attempt
    for (( attempt=0; attempt<100; attempt++ )); do
        out_ns_init_pid="$(awk '{print $1; exit}' \
            "/proc/${out_unshare_pid}/task/${out_unshare_pid}/children" \
            2> /dev/null || true)"
        if [[ -n "${out_ns_init_pid}" ]] && \
            is_chroot_process "/proc/${out_ns_init_pid}" \
                "${real_target_root}"; then
            break
        fi
        if ! kill -0 "${out_unshare_pid}" 2> /dev/null; then
            break
        fi
        sleep 0.05
    done

    if [[ -z "${out_ns_init_pid}" ]] && \
        ! _is_safe_chroot_file "${real_target_root}" "${exit_file}"; then
        wait "${out_unshare_pid}" 2> /dev/null || true
        log_error "Failed to start CRIU namespace for ${real_target_root}"
        return 1
    fi
}

_criu_dump_checkpoint() {
    local real_target_root="${1}"
    local criu_dir="${2}"
    local ns_init_pid="${3}"
    local unshare_pid="${4}"
    local tail_pid="${5}"
    local criu_verbosity="${6}"
    local -n in_ext_dump_args="${7}"

    log_warn "Timeout (${CHROOT_TIMEOUT}) reached; checkpointing with CRIU"
    if ! wait_for_criu_safe_point "${real_target_root}"; then
        if [[ -n "${tail_pid}" ]]; then
            kill "${tail_pid}" 2> /dev/null || true
            wait "${tail_pid}" 2> /dev/null || true
        fi
        force_remove "${criu_dir}"
        kill_chroot_processes "${real_target_root}" || true
        if [[ -n "${unshare_pid}" ]]; then
            wait "${unshare_pid}" 2> /dev/null || true
        fi
        log_error "Aborting CRIU dump for ${real_target_root}:" \
            "safe point not reached"
        return 1
    fi

    if ! kill -0 "${ns_init_pid}" 2> /dev/null; then
        log_info "Chroot process finished while waiting for CRIU safe point"
        return 0
    fi

    if [[ -n "${tail_pid}" ]]; then
        kill "${tail_pid}" 2> /dev/null || true
        wait "${tail_pid}" 2> /dev/null || true
    fi

    force_remove "${criu_dir}"
    mkdir --parents "$(dirname -- "${criu_dir}")"
    mkdir --mode=0700 "${criu_dir}"

    if ! criu dump \
        --file-locks \
        --ghost-limit "1G" \
        --images-dir "${criu_dir}" \
        --link-remap \
        --log-file="dump.log" \
        --network-lock "skip" \
        --tcp-close \
        --tree "${ns_init_pid}" \
        --verbosity="${criu_verbosity}" \
        "${in_ext_dump_args[@]}"; then
        if _is_safe_chroot_file "${criu_dir}" \
            "${criu_dir}/dump.log"; then
            tail --lines=50 "${criu_dir}/dump.log" >&2 || true
        elif [[ -e "${criu_dir}/dump.log" || \
            -L "${criu_dir}/dump.log" ]]; then
            log_warn \
                "Skipping unsafe chroot file: ${criu_dir}/dump.log"
        fi
        force_remove "${criu_dir}"
        kill_chroot_processes "${real_target_root}" || true
        if [[ -n "${unshare_pid}" ]]; then
            wait "${unshare_pid}" 2> /dev/null || true
        fi
        log_error "CRIU dump failed for ${real_target_root}"
        return 1
    fi

    local dump_log="${criu_dir}/dump.log"
    validate_chroot_path "${criu_dir}" "${dump_log}" || return 1
    rm --force "${dump_log}"
    log_info "CRIU checkpoint saved to ${criu_dir}"
    if [[ -n "${unshare_pid}" ]]; then
        wait "${unshare_pid}" 2> /dev/null || true
    fi
    kill_chroot_processes "${real_target_root}" || true
    return 124
}

_criu_report_failure_and_cleanup() {
    local real_target_root="${1}"
    local criu_dir="${2}"
    local cmd_file="${3}"
    local exit_file="${4}"
    local log_file="${5}"
    local criu_py_dir="${6}"

    local exit_code=1
    local exit_file_missing=0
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
        if _is_safe_chroot_file "${criu_dir}" \
            "${criu_dir}/restore.log"; then
            log_warn "CRIU restore log output:"
            tail --lines=100 "${criu_dir}/restore.log" >&2 || true
        elif [[ -e "${criu_dir}/restore.log" || \
            -L "${criu_dir}/restore.log" ]]; then
            log_warn "Skipping unsafe chroot file: ${criu_dir}/restore.log"
        fi
        if _is_safe_chroot_file "${real_target_root}" "${log_file}"; then
            log_warn "Chroot command log output:"
            tail --lines=200 "${log_file}" >&2 || true
        elif [[ -e "${log_file}" || -L "${log_file}" ]]; then
            log_warn "Skipping unsafe chroot file: ${log_file}"
        fi
    else
        rm --force "${cmd_file}" "${exit_file}" "${log_file}"
        chroot_remove "${real_target_root}" "${criu_py_dir}" \
            2> /dev/null || true
        force_remove "${criu_dir}"
    fi
    rmdir "${real_target_root}/.oldroot" 2> /dev/null || true
    kill_chroot_processes "${real_target_root}" || true

    return "${exit_code}"
}

_criu_start_log_tail() {
    local real_target_root="${1}"
    local criu_dir="${2}"
    local log_file="${3}"
    local -n out_tail_pid="${4}"

    out_tail_pid=""
    local tail_start_arg="--lines=+1"
    if _is_safe_chroot_file "${criu_dir}" "${criu_dir}/restore.log"; then
        tail_start_arg="--lines=0"
    fi
    if _is_safe_chroot_file "${real_target_root}" "${log_file}"; then
        tail --follow=descriptor "${tail_start_arg}" "${log_file}" \
            2> /dev/null &
        # shellcheck disable=SC2034
        out_tail_pid="${!}"
    elif [[ -e "${log_file}" || -L "${log_file}" ]]; then
        log_warn "Skipping unsafe chroot file: ${log_file}"
    fi
}

chroot_run_criu() {
    # shellcheck disable=SC2034
    local -a extra_env=()
    local arg_shift=0
    _criu_parse_args extra_env arg_shift "${@}" || return 1
    shift "${arg_shift}"

    if (( $# < 2 )); then
        log_error "chroot_run_criu: requires target_root and command arguments"
        return 1
    fi

    local real_target_root
    real_target_root="$(realpath "${1}")"
    shift

    prepare_criu_chroot_filesystem "${real_target_root}" || return 1

    local criu_dir
    criu_dir="$(get_criu_dir "${real_target_root}")" || return 1
    local real_criu_dir
    real_criu_dir="$(realpath --canonicalize-missing -- "${criu_dir}")"
    if [[ "${real_criu_dir}" == "${real_target_root}" || \
        "${real_criu_dir}" == "${real_target_root%/}/"* ]]; then
        log_error "CRIU directory must be outside chroot root: ${criu_dir}"
        return 1
    fi
    local log_file="${real_target_root}/var/tmp/.fluffy-chroot.log"
    local exit_file="${real_target_root}/var/tmp/.fluffy-chroot.exit"
    local cmd_file="${real_target_root}/var/tmp/.fluffy-chroot-cmd.sh"
    local criu_py_rel="/var/tmp/.fluffy-criu-py"
    local criu_py_dir="${real_target_root}${criu_py_rel}"

    local criu_tunables
    criu_tunables="$(get_criu_glibc_tunables)"

    local criu_verbosity="${CRIU_VERBOSITY:-2}"
    case "${criu_verbosity}" in
        1|2|3|4)
            ;;
        *)
            log_warn \
                "Invalid CRIU_VERBOSITY '${criu_verbosity}'; using 2"
            criu_verbosity="2"
            ;;
    esac

    # shellcheck disable=SC2034
    local -a ext_dump_args=()
    # shellcheck disable=SC2034
    local -a ext_restore_args=()
    collect_criu_ext_mount_maps "${real_target_root}" \
        ext_dump_args ext_restore_args

    local timeout_secs=0
    if [[ -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ]]; then
        timeout_secs="$(parse_duration_seconds "${CHROOT_TIMEOUT}")"
    fi

    validate_chroot_path "${real_target_root}" \
        "${real_target_root}/var/tmp" || return 1
    validate_chroot_path "${real_target_root}" "${log_file}" || return 1
    validate_chroot_path "${real_target_root}" "${cmd_file}" || return 1
    validate_chroot_path "${real_target_root}" "${criu_py_dir}" || return 1

    local ns_init_pid=""
    local unshare_pid=""
    if [[ "${CHROOT_CRIU_RESUME:-0}" == "1" ]]; then
        _criu_restore_checkpoint "${real_target_root}" "${criu_dir}" \
            "${exit_file}" "${criu_verbosity}" ext_restore_args \
            ns_init_pid || return 1
    else
        _criu_stage_start_files "${real_target_root}" "${criu_dir}" \
            "${log_file}" "${exit_file}" "${cmd_file}" "${criu_py_rel}" \
            "${criu_py_dir}" "${criu_tunables}" "${@}" || return 1
        _criu_start_namespace "${real_target_root}" "${exit_file}" \
            "${criu_tunables}" extra_env unshare_pid ns_init_pid || return 1
    fi

    local tail_pid=""
    _criu_start_log_tail "${real_target_root}" "${criu_dir}" \
        "${log_file}" tail_pid

    local start_secs="${SECONDS}"
    local timed_out=0
    while [[ -n "${ns_init_pid}" ]] && \
        kill -0 "${ns_init_pid}" 2> /dev/null; do
        if (( timeout_secs > 0 && \
            (SECONDS - start_secs) >= timeout_secs )); then
            timed_out=1
            break
        fi
        sleep 1
    done

    if (( timed_out == 1 )) && [[ -n "${ns_init_pid}" ]] && \
        kill -0 "${ns_init_pid}" 2> /dev/null; then
        local dump_rc=0
        _criu_dump_checkpoint "${real_target_root}" "${criu_dir}" \
            "${ns_init_pid}" "${unshare_pid}" "${tail_pid}" \
            "${criu_verbosity}" ext_dump_args || dump_rc="${?}"
        if (( dump_rc != 0 )); then
            return "${dump_rc}"
        fi
    fi

    if [[ -n "${unshare_pid}" ]]; then
        wait "${unshare_pid}" 2> /dev/null || true
    fi
    sleep 0.2
    if [[ -n "${tail_pid}" ]]; then
        kill "${tail_pid}" 2> /dev/null || true
        wait "${tail_pid}" 2> /dev/null || true
    fi

    _criu_report_failure_and_cleanup "${real_target_root}" "${criu_dir}" \
        "${cmd_file}" "${exit_file}" "${log_file}" "${criu_py_dir}"
}
