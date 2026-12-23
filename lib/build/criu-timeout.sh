# === CRIU Timeout Accounting & Safe-Point Helpers ===

register_criu_required_command() {
    local timeout="${1:-}"
    local resume="${2:-0}"
    if [[ -n "${timeout}" || "${resume}" == "1" || \
        ( -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ) || \
        ( -v CRIU_DIR && -n "${CRIU_DIR}" ) ]]; then
        required_commands+=("criu")
    fi
}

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
    now="$(date +%s)" || return 1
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
    now="$(date +%s)" || return 1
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

_cleanup_criu_gpg_sockets() {
    local real_target_root="${1}"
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

wait_for_criu_safe_point() {
    local real_target_root="${1}"
    local host_binpkgs_dir=""
    host_binpkgs_dir="$(get_host_binpkgs_dir)" || return 1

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
    _cleanup_criu_gpg_sockets "${real_target_root}"
}

get_criu_glibc_tunables() {
    case "${CRIU_CPU_CLAMP:-none}" in
        none|"")
            return 0
            ;;
        auto)
            local arch
            arch="$(uname --machine)" || return 1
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
    real_target_root="$(realpath --canonicalize-missing -- \
        "${target_root}")" || return 1
    real_target_root="${real_target_root%/}"
    if [[ -z "${real_target_root}" ]]; then
        log_error "Invalid chroot root for CRIU directory: ${target_root}"
        return 1
    fi

    local parent_dir="${real_target_root%/*}"
    local base_name="${real_target_root##*/}"
    printf '%s/.%s.criu\n' "${parent_dir}" "${base_name}"
}
