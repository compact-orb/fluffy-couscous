# === Chroot Environment ===

prepare_chroot_filesystem() {
    local target_root="${1}"

    chroot_create_directory "${target_root}" "${target_root}/etc" || return 1
    # Keep /etc/resolv.conf if it is already a symlink (for example, to
    # systemd-resolved's stub-resolv.conf).
    if [[ ! -L "${target_root}/etc/resolv.conf" ]]; then
        chroot_install_file "${target_root}" "/etc/resolv.conf" \
            "${target_root}/etc/resolv.conf" || return 1
    fi

    chroot_create_directory "${target_root}" "${target_root}/proc" || return 1
    chroot_create_directory "${target_root}" "${target_root}/sys" || return 1
    chroot_create_directory "${target_root}" "${target_root}/run" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/run/lock" || return 1
    chroot_chmod "${target_root}" 1777 "${target_root}/run/lock" || return 1
    chroot_create_directory "${target_root}" "${target_root}/dev" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/dev/pts" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/dev/shm" || return 1
    chroot_chmod "${target_root}" 1777 "${target_root}/dev/shm" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/var/cache/binpkgs" || return 1
    chroot_create_nocow_directory "${target_root}" \
        "${target_root}/var/cache/distfiles" || return 1
    chown 250:250 "${target_root}/var/cache/distfiles" || return 1
    chroot_chmod "${target_root}" 0775 \
        "${target_root}/var/cache/distfiles" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/var/tmp" || return 1
    chroot_chmod "${target_root}" 1777 "${target_root}/var/tmp" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/var/tmp/portage" || return 1
    chown 250:250 "${target_root}/var/tmp/portage" || return 1
    chroot_chmod "${target_root}" 0775 \
        "${target_root}/var/tmp/portage" || return 1
    chroot_create_directory "${target_root}" \
        "${target_root}/.oldroot" || return 1

    local dev_spec dev_name dev_mode dev_major dev_minor dev_node
    for dev_spec in \
        "null 0666 1 3" \
        "zero 0666 1 5" \
        "full 0666 1 7" \
        "random 0666 1 8" \
        "urandom 0666 1 9" \
        "tty 0666 5 0" \
        "console 0600 5 1"; do
        IFS=" " read -r dev_name dev_mode dev_major dev_minor <<< "${dev_spec}"
        dev_node="${target_root}/dev/${dev_name}"
        validate_chroot_path "${target_root}" "${dev_node}" || return 1
        [[ -c "${dev_node}" ]] || \
            mknod --mode="${dev_mode}" "${dev_node}" c \
                "${dev_major}" "${dev_minor}" || return 1
    done

    create_symbolic_link "pts/ptmx" "${target_root}/dev/ptmx" || return 1
    create_symbolic_link "/proc/self/fd" "${target_root}/dev/fd" || return 1
    create_symbolic_link "/proc/self/fd/0" "${target_root}/dev/stdin" \
        || return 1
    create_symbolic_link "/proc/self/fd/1" "${target_root}/dev/stdout" \
        || return 1
    create_symbolic_link "/proc/self/fd/2" "${target_root}/dev/stderr" \
        || return 1
}

# Checks whether a /proc/<pid> directory belongs to a process rooted in
# target_root.
is_chroot_process() {
    local proc_dir="${1}"
    local target_root="${2}"

    if [[ ! -d "${proc_dir}" ]]; then
        return 1
    fi
    if [[ "${proc_dir}/root" -ef "${target_root}" ]]; then
        return 0
    fi
    local root_link
    if root_link="$(readlink "${proc_dir}/root" 2> /dev/null)"; then
        if [[ "${root_link}" == "${target_root}" || \
            "${root_link}" == "${target_root}/"* ]]; then
            return 0
        fi
    fi
    return 1
}

# Kills lingering background processes that would otherwise keep chroot
# mounts busy during unmount.
kill_chroot_processes() {
    local target_root
    target_root="$(realpath "${1}")" || return 1
    if [[ -z "${target_root}" || "${target_root}" == "/" ]]; then
        return
    fi

    local proc_fd proc_pid exit_code=0 level message
    exec {proc_fd}< <(
        python3 "${WORK_DIR}/lib/chroot_proc.py" kill \
            --target-root "${target_root}"
    )
    proc_pid="${!}"
    while IFS=$'\t' read -r level message <&"${proc_fd}"; do
        case "${level}" in
            WARN)
                log_warn "${message}"
                ;;
            ERROR)
                log_error "${message}"
                ;;
            *)
                if [[ -n "${level}" ]]; then
                    local tab=$'\t'
                    log_warn "${level}${message:+${tab}${message}}"
                fi
                ;;
        esac
    done
    exec {proc_fd}<&-
    wait "${proc_pid}" || exit_code="${?}"
    return "${exit_code}"
}

_CHROOT_DEFAULT_PATH=\
"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_validate_chroot_env_entry() {
    local entry="${1}"
    if [[ ! "${entry}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; then
        log_error "Invalid chroot --env argument: ${entry}"
        return 1
    fi
}

_parse_chroot_run_options() {
    local caller_name="${1}"
    local -n out_env="${2}"
    # Bash local -n array nameref false positive in ShellCheck.
    # shellcheck disable=SC2178
    local -n out_args="${3}"
    shift 3

    out_env=()
    while (( $# > 0 )); do
        case "${1}" in
            --env)
                if (( $# < 2 )); then
                    log_error \
                        "${caller_name}: --env requires a KEY=VALUE argument"
                    return 1
                fi
                _validate_chroot_env_entry "${2}" || return 1
                out_env+=("${2}")
                shift 2
                ;;
            --)
                shift
                break
                ;;
            --*)
                log_error "${caller_name}: unknown option: ${1}"
                return 1
                ;;
            *)
                break
                ;;
        esac
    done

    if (( $# < 2 )); then
        log_error \
            "${caller_name}: requires target_root and command arguments"
        return 1
    fi

    out_args=("${@}")
}

chroot_run() {
    local -a extra_env=()
    local -a positional_args=()
    _parse_chroot_run_options "chroot_run" extra_env positional_args "${@}" \
        || return 1
    set -- "${positional_args[@]}"

    local target_root="${1}"
    log_info "Running command in chroot for ${target_root}"

    shift

    if [[ ( -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ) || \
        ( -v CHROOT_CRIU_RESUME && "${CHROOT_CRIU_RESUME}" == "1" ) || \
        ( -v CRIU_DIR && -n "${CRIU_DIR}" ) ]]; then
        if declare -F chroot_run_criu > /dev/null; then
            local -a criu_env_args=()
            local entry
            for entry in "${extra_env[@]}"; do
                criu_env_args+=(--env "${entry}")
            done
            local exit_code="0"
            chroot_run_criu "${criu_env_args[@]}" "${target_root}" "${*}" \
                || exit_code="${?}"
            return "${exit_code}"
        else
            log_error "CRIU checkpoint/timeout requires lib/build.sh" \
                "to be loaded."
            return 1
        fi
    fi

    local real_target_root
    real_target_root="$(realpath "${target_root}")" || return 1

    prepare_chroot_filesystem "${real_target_root}" || return 1

    local -a chroot_env=(
        "HOME=/root"
        "PATH=${_CHROOT_DEFAULT_PATH}"
        "TERM=${TERM:-dumb}"
    )
    if (( ${#extra_env[@]} > 0 )); then
        chroot_env+=("${extra_env[@]}")
    fi

    local unshare_bin
    unshare_bin="$(type -P unshare)" || unshare_bin="unshare"

    local exit_code="0"
    env --ignore-environment "${chroot_env[@]}" \
        "${unshare_bin}" --fork --ipc --mount --pid --uts /bin/bash -c '
        set -e
        target_root="${1}"
        cmd="${2}"
        mount --make-rprivate /
        mount --rbind "${target_root}" "${target_root}"
        cd "${target_root}"
        pivot_root . .oldroot
        mount --types proc proc /proc
        mount --options newinstance,ptmxmode=0666,mode=0620 \
            --types devpts devpts /dev/pts
        mount --options mode=0755,nodev,nosuid \
            --types tmpfs tmpfs /run
        mkdir --mode=1777 --parents /run/lock
        mount --options mode=1777,nodev,nosuid \
            --types tmpfs tmpfs /dev/shm
        umount --lazy /.oldroot
        exec /bin/bash --login -e -c "${cmd}"
    ' _ "${real_target_root}" "${*}" || exit_code="${?}"

    rmdir "${real_target_root}/.oldroot" 2> /dev/null || true
    kill_chroot_processes "${real_target_root}" || true

    return "${exit_code}"
}
