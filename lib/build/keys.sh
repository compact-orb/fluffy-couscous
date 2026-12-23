# === Signing & Security ===

_active_signing_key_mounts=()

import_signing_key() {
    if [[ -v _signing_key_fingerprint ]]; then
        return
    fi

    if [[ -z "${SIGNING_KEY:-}" ]]; then
        log_error "SIGNING_KEY is not set or empty"
        return 1
    fi

    ensure_ephemeral_gnupghome || return 1

    log_info "Importing PGP signing key"

    local fpr=""
    if ! fpr="$(gpg --show-keys --with-colons <<< "${SIGNING_KEY}" | \
        awk -F: '/^fpr/ {print $10; exit}')" || [[ -z "${fpr}" ]]; then
        log_error "Failed to determine PGP signing key fingerprint"
        return 1
    fi

    gpg --batch --import --quiet <<< "${SIGNING_KEY}" || return 1

    printf "%s\n" "${fpr}:6:" | \
        gpg --batch --import-ownertrust --quiet || return 1
    _signing_key_fingerprint="${fpr}"
}

# Installs the private signing key into an isolated keyring (/var/lib/portage/
# gnupg-sign) used only by root during binpkg creation; stripped before packing.
install_portage_gpg_key() {
    local target_root="${1}"
    log_info "Applying Portage signing key for ${target_root}"

    local portage_gnupg_signing_dir="${target_root}${PORTAGE_GPG_DIR}"
    local make_conf="${target_root}/etc/portage/make.conf"
    validate_chroot_path "${target_root}" "${portage_gnupg_signing_dir}" \
        || return 1
    if [[ -e "${make_conf}" || -L "${make_conf}" ]]; then
        validate_chroot_path "${target_root}" "${make_conf}" || return 1
    fi

    import_signing_key || return 1

    chroot_create_directory "${target_root}" "${portage_gnupg_signing_dir}" \
        || return 1
    chroot_chmod "${target_root}" 0700 "${portage_gnupg_signing_dir}" \
        || return 1
    if [[ "$(</proc/mounts)" != *" ${portage_gnupg_signing_dir} "* ]]; then
        chroot_managed_mount "${target_root}" "_active_signing_key_mounts" \
            --options "mode=0700,size=16m" --types "tmpfs" \
            "tmpfs" "${portage_gnupg_signing_dir}" || return 1
    fi

    local tmp_gnupg=""
    _create_empty_isolated_gnupghome "fluffy-portage-sign" tmp_gnupg \
        || return 1

    if [[ -n "${SIGNING_KEY:-}" ]]; then
        if ! gpg --batch --homedir "${tmp_gnupg}" --import --no-options \
            --quiet <<< "${SIGNING_KEY}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            return 1
        fi
    elif ! gpg --batch --export-secret-keys --no-options \
        "${_signing_key_fingerprint}" | \
        gpg --batch --homedir "${tmp_gnupg}" --import --no-options; then
        cleanup_isolated_gnupghome "${tmp_gnupg}" || true
        return 1
    fi
    gpgconf --homedir "${tmp_gnupg}" --kill all 2> /dev/null || true

    local keyring_file dst_file
    for keyring_file in pubring.kbx pubring.gpg secring.gpg trustdb.gpg; do
        if [[ ! -f "${tmp_gnupg}/${keyring_file}" ]]; then
            continue
        fi
        dst_file="${portage_gnupg_signing_dir}/${keyring_file}"
        if ! chroot_install_file "${target_root}" \
            "${tmp_gnupg}/${keyring_file}" "${dst_file}" "0600"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            return 1
        fi
    done

    if [[ -d "${tmp_gnupg}/private-keys-v1.d" ]]; then
        local dst_priv_dir="${portage_gnupg_signing_dir}/private-keys-v1.d"
        if ! chroot_remove "${target_root}" "${dst_priv_dir}" || \
            ! chroot_create_directory "${target_root}" "${dst_priv_dir}" || \
            ! chroot_chmod "${target_root}" 0700 "${dst_priv_dir}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            return 1
        fi
        local priv_file find_fd find_pid
        exec {find_fd}< <(
            find "${tmp_gnupg}/private-keys-v1.d" -mindepth 1 -maxdepth 1 \
                -type f -print0
        )
        find_pid="${!}"
        while IFS= read -r -d '' priv_file <&"${find_fd}"; do
            if ! chroot_install_file "${target_root}" "${priv_file}" \
                "${dst_priv_dir}/$(basename "${priv_file}")" "0600"; then
                exec {find_fd}<&-
                wait "${find_pid}" || true
                cleanup_isolated_gnupghome "${tmp_gnupg}" || true
                return 1
            fi
        done
        exec {find_fd}<&-
        if ! wait "${find_pid}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            return 1
        fi
    fi

    cleanup_isolated_gnupghome "${tmp_gnupg}" || return 1

    if [[ -e "${make_conf}" || -L "${make_conf}" ]]; then
        validate_chroot_path "${target_root}" "${make_conf}" || return 1
        if [[ -f "${make_conf}" ]] && \
            ! grep --quiet "BINPKG_GPG_SIGNING_KEY" "${make_conf}"; then
            chroot_append_file "${target_root}" "${make_conf}" \
                "BINPKG_GPG_SIGNING_KEY=\"${_signing_key_fingerprint}\"" \
                || return 1
        fi
    fi
}

sign_file() {
    local file="${1}"
    local sig_file="${2:-${file}.sig}"

    if [[ "${file}" == "-" && -z "${2:-}" ]]; then
        log_error "sign_file requires <sig_file> when signing stdin"
        return 1
    fi

    import_signing_key || return 1

    local -a in_args=()
    if [[ "${file}" == "-" ]]; then
        log_info "Signing stdin to ${sig_file}"
    else
        log_info "Signing ${file}"
        in_args=(-- "${file}")
    fi

    gpg --batch --detach-sign \
        --local-user "${_signing_key_fingerprint}" \
        --output "${sig_file}" --yes "${in_args[@]}"
}

clearsign_text() {
    local output_file="${1:-}"

    if [[ -z "${output_file}" ]]; then
        log_error "clearsign_text requires <output_file>"
        return 1
    fi

    import_signing_key || return 1

    gpg --batch --clearsign \
        --local-user "${_signing_key_fingerprint}" \
        --output "${output_file}" --yes
}

_fifo_signing_run_stream() {
    local fifo_dir="${1}"
    local sign_fifo="${2}"
    local sign_pid="${3}"
    local sig_file="${4}"
    local output_file="${5}"
    # Bash local -n array nameref false positive in ShellCheck.
    # shellcheck disable=SC2178
    local -n _fifo_filter="${6}"
    # Bash local -n array nameref false positive in ShellCheck.
    # shellcheck disable=SC2178
    local -n _fifo_sink="${7}"
    shift 7

    local -a pipe_status=()
    if [[ -n "${output_file}" ]]; then
        if (( ${#_fifo_filter[@]} > 0 )); then
            if "${@}" | "${_fifo_filter[@]}" \
                | tee "${sign_fifo}" > "${output_file}"; then
                pipe_status=("${PIPESTATUS[@]}")
            else
                pipe_status=("${PIPESTATUS[@]}")
            fi
        else
            if "${@}" | tee "${sign_fifo}" > "${output_file}"; then
                pipe_status=("${PIPESTATUS[@]}")
            else
                pipe_status=("${PIPESTATUS[@]}")
            fi
        fi
    elif (( ${#_fifo_filter[@]} > 0 )); then
        if "${@}" | "${_fifo_filter[@]}" \
            | tee "${sign_fifo}" | "${_fifo_sink[@]}"; then
            pipe_status=("${PIPESTATUS[@]}")
        else
            pipe_status=("${PIPESTATUS[@]}")
        fi
    else
        if "${@}" | tee "${sign_fifo}" | "${_fifo_sink[@]}"; then
            pipe_status=("${PIPESTATUS[@]}")
        else
            pipe_status=("${PIPESTATUS[@]}")
        fi
    fi

    local pipeline_failed=0
    local rc
    for rc in "${pipe_status[@]}"; do
        if (( rc != 0 )); then
            pipeline_failed=1
            break
        fi
    done
    # Unblock background sign_file if tee failed before opening the FIFO.
    if (( pipeline_failed != 0 )); then
        kill "${sign_pid}" 2> /dev/null || true
    fi

    local sign_rc=0
    wait "${sign_pid}" || sign_rc="${?}"
    force_remove "${fifo_dir}" || true
    unregister_temp_path "${fifo_dir}"
    if (( pipeline_failed != 0 || sign_rc != 0 )); then
        if [[ -n "${output_file}" ]]; then
            force_remove "${output_file}" || true
        fi
        force_remove "${sig_file}" || true
        return 1
    fi
}

run_fifo_signing_pipeline() {
    local skip_import=0
    if [[ "${1:-}" == "--no-import" ]]; then
        skip_import=1
        shift
    fi

    local sig_file="${1:-}"
    if [[ -z "${sig_file}" ]]; then
        log_error "run_fifo_signing_pipeline requires <sig_file>"
        return 1
    fi
    shift

    local output_file=""
    local -a filter_cmd=()
    local -a sink_cmd=()
    while (( $# > 0 )); do
        case "${1}" in
            --output)
                if (( $# < 2 )) || [[ -z "${2}" ]]; then
                    log_error \
                        "run_fifo_signing_pipeline: --output needs a file"
                    return 1
                fi
                output_file="${2}"
                shift 2
                ;;
            --filter)
                shift
                while (( $# > 0 )) && [[ "${1}" != "--" ]]; do
                    filter_cmd+=("${1}")
                    shift
                done
                if (( $# == 0 || ${#filter_cmd[@]} == 0 )); then
                    log_error \
                        "run_fifo_signing_pipeline: --filter needs <cmd...> --"
                    return 1
                fi
                shift
                ;;
            --sink)
                shift
                while (( $# > 0 )) && [[ "${1}" != "--" ]]; do
                    sink_cmd+=("${1}")
                    shift
                done
                if (( $# == 0 || ${#sink_cmd[@]} == 0 )); then
                    log_error \
                        "run_fifo_signing_pipeline: --sink needs <cmd...> --"
                    return 1
                fi
                shift
                ;;
            --)
                shift
                break
                ;;
            --*)
                log_error "run_fifo_signing_pipeline: unknown option: ${1}"
                return 1
                ;;
            *)
                break
                ;;
        esac
    done

    if [[ -n "${output_file}" && ${#sink_cmd[@]} -gt 0 ]]; then
        log_error \
            "run_fifo_signing_pipeline: cannot combine --output and --sink"
        return 1
    fi
    if [[ -z "${output_file}" && ${#sink_cmd[@]} -eq 0 ]]; then
        log_error "run_fifo_signing_pipeline requires --output or --sink"
        return 1
    fi
    if (( $# == 0 )); then
        log_error "run_fifo_signing_pipeline requires a producer command"
        return 1
    fi

    if (( skip_import == 0 )); then
        import_signing_key || return 1
    fi

    local fifo_dir
    fifo_dir="$(mktemp --directory)" || return 1
    register_temp_path "${fifo_dir}"
    local sign_fifo="${fifo_dir}/sign.fifo"
    if ! mkfifo --mode=0600 "${sign_fifo}"; then
        force_remove "${fifo_dir}" || true
        unregister_temp_path "${fifo_dir}"
        return 1
    fi

    sign_file - "${sig_file}" < "${sign_fifo}" &
    local sign_pid="${!}"

    _fifo_signing_run_stream "${fifo_dir}" "${sign_fifo}" "${sign_pid}" \
        "${sig_file}" "${output_file}" filter_cmd sink_cmd "${@}"
}

_stream_and_sign_stdin() {
    local sig_file="${1:-}"
    local output_file="${2:-}"
    if (( $# < 2 )) || [[ -z "${sig_file}" ]]; then
        log_error \
            "_stream_and_sign_stdin requires <sig_file> <output_file> [cmd...]"
        return 1
    fi
    shift 2
    if [[ -z "${output_file}" ]] && (( $# == 0 )); then
        log_error \
            "_stream_and_sign_stdin requires <output_file> or sink command"
        return 1
    fi

    if [[ -n "${output_file}" ]]; then
        run_fifo_signing_pipeline --no-import "${sig_file}" \
            --output "${output_file}" -- cat
    else
        run_fifo_signing_pipeline --no-import "${sig_file}" \
            --sink "${@}" -- cat
    fi
}

write_and_sign_stream() {
    local output_file="${1:-}"
    local sig_file="${2:-}"
    if (( $# < 3 )) || [[ -z "${output_file}" || -z "${sig_file}" ]]; then
        log_error \
            "write_and_sign_stream requires <output_file> <sig_file> <cmd>..."
        return 1
    fi
    shift 2

    run_fifo_signing_pipeline "${sig_file}" \
        --output "${output_file}" -- "${@}"
}

install_secureboot_keys() {
    local target_root="${1}"

    if [[ -z "${SECUREBOOT_KEY:-}" ]]; then
        return
    fi

    log_info "Applying Secure Boot keys for ${target_root}"

    local secureboot_dir="${target_root}${PORTAGE_SECUREBOOT_DIR}"
    local make_conf="${target_root}/etc/portage/make.conf"
    validate_chroot_path "${target_root}" "${secureboot_dir}" || return 1
    if [[ -e "${make_conf}" || -L "${make_conf}" ]]; then
        validate_chroot_path "${target_root}" "${make_conf}" || return 1
    fi

    chroot_create_directory "${target_root}" "${secureboot_dir}" || return 1
    chroot_chmod "${target_root}" 0700 "${secureboot_dir}" || return 1
    if [[ "$(</proc/mounts)" != *" ${secureboot_dir} "* ]]; then
        chroot_managed_mount "${target_root}" "_active_signing_key_mounts" \
            --options "mode=0700,size=16m" --types "tmpfs" \
            "tmpfs" "${secureboot_dir}" || return 1
    fi

    chroot_create_file "${target_root}" "${secureboot_dir}/db.key" \
        "${SECUREBOOT_KEY}" "0600" || return 1

    chroot_install_file "${target_root}" "${SECUREBOOT_CERT_FILE}" \
        "${secureboot_dir}/db.pem" "0644" || return 1

    if [[ -e "${make_conf}" || -L "${make_conf}" ]]; then
        validate_chroot_path "${target_root}" "${make_conf}" || return 1
        if [[ -f "${make_conf}" ]] && \
            ! grep --quiet "SECUREBOOT_SIGN_KEY" "${make_conf}"; then
            local sb_conf
            sb_conf="$(printf "%s\n%s\n%s\n%s" \
                "SECUREBOOT_SIGN_KEY=\"${PORTAGE_SECUREBOOT_DIR}/db.key\"" \
                "SECUREBOOT_SIGN_CERT=\"${PORTAGE_SECUREBOOT_DIR}/db.pem\"" \
                "MODULES_SIGN_KEY=\"${PORTAGE_SECUREBOOT_DIR}/db.key\"" \
                "MODULES_SIGN_CERT=\"${PORTAGE_SECUREBOOT_DIR}/db.pem\"")" \
                || return 1
            chroot_append_file "${target_root}" "${make_conf}" "${sb_conf}" \
                || return 1
        fi
    fi
}

unmount_signing_keys() {
    if (( ${#_active_signing_key_mounts[@]} == 0 )); then
        return 0
    fi

    log_info "Unmounting signing key directories"
    local m target_root
    for m in "${_active_signing_key_mounts[@]}"; do
        if [[ "${m}" == *"${PORTAGE_GPG_DIR}" && -d "${m}" ]]; then
            target_root="${m%"${PORTAGE_GPG_DIR}"}"
            if [[ -n "${target_root}" && -d "${target_root}" ]]; then
                kill_chroot_processes "${target_root}" 2> /dev/null || true
            fi
        fi
    done
    managed_unmount_all "_active_signing_key_mounts"
}
