# Sourced by build/CI scripts
# (bootstrap.sh, build.sh, build-install.sh, update.sh).
# Requires lib/common.sh to be loaded.

if [[ ! -v _COMMON_SH_INCLUDED ]]; then
    source "$(realpath "$(dirname "${BASH_SOURCE[0]}")/common.sh")"
fi

required_commands+=(
    "aria2c"
    "awk"
    "basename"
    "btrfs"
    "chmod"
    "curl"
    "date"
    "dirname"
    "dmesg"
    "du"
    "env"
    "find"
    "fstrim"
    "fusermount3" # Required by rclone mount
    "gpg"
    "gpgconf"
    "grep"
    "mkfifo"
    "mknod"
    "mktemp"
    "mount"
    "nproc"
    "pivot_root"
    "rclone"
    "readlink"
    "realpath"
    "rm"
    "rmdir"
    "sed"
    "setsid"
    "sleep"
    "sort"
    "sync"
    "tail"
    "tar"
    "tee"
    "tr"
    "umount"
    "unshare"
    "xz" # Required by tar for .tar.xz archives
    "zstd"
)

# === Cloud Storage & Failure Logs ===

upload_to_storageto() {
    log_info "Uploading ${*} to storage.to"

    local token_args=()
    local temp_config_dir=""
    # storageto reads its API token from $XDG_CONFIG_HOME/storageto/token, so
    # write STORAGETO_KEY into a temporary directory when set.
    if [[ -n "${STORAGETO_KEY:-}" ]]; then
        temp_config_dir="$(mktemp --directory)"
        register_secret_temp_dir "${temp_config_dir}"
        create_directory "${temp_config_dir}/storageto"
        printf "%s" "${STORAGETO_KEY}" > "${temp_config_dir}/storageto/token"
        chmod 0600 "${temp_config_dir}/storageto/token"
    else
        log_warn "STORAGETO_KEY is not set. Uploading anonymously."
        token_args+=("--no-token")
    fi

    local -a env_cmd=()
    if [[ -n "${temp_config_dir}" ]]; then
        env_cmd=(env XDG_CONFIG_HOME="${temp_config_dir}")
    fi

    local exit_code=0
    # Filter carriage-return progress output so CI logs only show final URLs.
    "${env_cmd[@]}" storageto upload \
        --expire="7d" "${token_args[@]}" "${@}" 2>&1 | \
        sed --expression='s/.*\r//' --expression='/%/d' \
            --expression='/^[[:space:]]*$/d' || exit_code="${?}"

    if [[ -n "${temp_config_dir}" ]]; then
        find "${temp_config_dir}" -type f -exec shred --remove {} + \
            2> /dev/null || true
        force_remove "${temp_config_dir}" 2> /dev/null || true
    fi
    return "${exit_code}"
}

_is_safe_chroot_file() {
    local root="${1}"
    local path="${2}"

    if [[ ! -f "${path}" || -L "${path}" ]]; then
        return 1
    fi

    local real_root real_path
    real_root="$(realpath --canonicalize-existing -- "${root}" \
        2> /dev/null)" || return 1
    real_path="$(realpath --canonicalize-existing -- "${path}" \
        2> /dev/null)" || return 1

    [[ "${real_path}" == "${real_root%/}/"* ]]
}

_read_chroot_exit_code() {
    local exit_file="${1}"
    local LC_ALL=C

    if [[ ! -f "${exit_file}" || -L "${exit_file}" ]] || \
        [[ ! -r "${exit_file}" ]]; then
        return 1
    fi

    local raw_exit_code=""
    IFS= read -r raw_exit_code < "${exit_file}" || true
    raw_exit_code="${raw_exit_code%"${raw_exit_code##*[![:space:]]}"}"

    if [[ ! "${raw_exit_code}" =~ ^[0-9]+$ ]]; then
        return 1
    fi

    # Strip leading zeros before base-10 range check to avoid octal parsing
    # and 64-bit integer wraparound in Bash arithmetic.
    local parsed="${raw_exit_code#"${raw_exit_code%%[!0]*}"}"
    parsed="${parsed:-0}"
    if (( ${#parsed} > 3 || 10#${parsed} > 255 )); then
        return 1
    fi

    printf '%s\n' "${parsed}"
}

upload_portage_failure_logs() {
    local exit_code="${1}"
    if (( exit_code == 124 )); then
        return 0
    fi
    if [[ -v _portage_failure_logs_uploaded ]]; then
        return 0
    fi
    _portage_failure_logs_uploaded=1

    local -a search_roots=()
    if [[ -v STAGE_DIR && -d "${STAGE_DIR}" ]]; then
        search_roots+=("${STAGE_DIR}")
    fi
    if [[ -v SEED_DIR && -d "${SEED_DIR}" ]]; then
        search_roots+=("${SEED_DIR}")
    fi
    if [[ -v TARGET_ROOT && -d "${TARGET_ROOT}" ]]; then
        search_roots+=("${TARGET_ROOT}")
    fi
    if [[ -v INSTALL_MOUNT_DIR && -d "${INSTALL_MOUNT_DIR}" ]]; then
        search_roots+=("${INSTALL_MOUNT_DIR}")
    fi

    local -a log_files=()
    local root
    for root in "${search_roots[@]}"; do
        local portage_dir="${root}/var/tmp/portage"
        if [[ -d "${portage_dir}" ]]; then
            # Depth 3 matches <category>/<package>-<ver>/temp where Portage
            # stores build.log alongside environment dumps. Only allowlist
            # build.log so environment/environment.bz2 dumps are never archived.
            while IFS= read -r -d '' temp_dir; do
                local build_log="${temp_dir}/build.log"
                if _is_safe_chroot_file "${root}" "${build_log}"; then
                    log_files+=("${build_log}")
                    local rel_pkg="${temp_dir#"${portage_dir}/"}"
                    rel_pkg="${rel_pkg%/temp}"
                    log_warn "=== Failed package build.log (${rel_pkg}) ==="
                    tail --lines=100 "${build_log}" >&2 || true
                elif [[ -e "${build_log}" || -L "${build_log}" ]]; then
                    log_warn "Skipping unsafe chroot file: ${build_log}"
                fi
            done < <(find "${portage_dir}" -mindepth 3 -maxdepth 3 \
                -type d -name "temp" -print0 2>/dev/null)
        fi
        local emerge_log="${root}/var/log/emerge.log"
        if _is_safe_chroot_file "${root}" "${emerge_log}"; then
            log_files+=("${emerge_log}")
            log_warn "=== Last 50 lines of Portage emerge.log ==="
            tail --lines=50 "${emerge_log}" >&2 || true
        elif [[ -e "${emerge_log}" || -L "${emerge_log}" ]]; then
            log_warn "Skipping unsafe chroot file: ${emerge_log}"
        fi
        local emerge_fetch_log="${root}/var/log/emerge-fetch.log"
        if _is_safe_chroot_file "${root}" "${emerge_fetch_log}"; then
            log_files+=("${emerge_fetch_log}")
            log_warn "=== Last 50 lines of Portage emerge-fetch.log ==="
            tail --lines=50 "${emerge_fetch_log}" >&2 || true
        elif [[ -e "${emerge_fetch_log}" || -L "${emerge_fetch_log}" ]]; then
            log_warn "Skipping unsafe chroot file: ${emerge_fetch_log}"
        fi
        local exit_file="${root}/var/tmp/.fluffy-chroot.exit"
        if _is_safe_chroot_file "${root}" "${exit_file}"; then
            local chroot_rc
            if chroot_rc="$(_read_chroot_exit_code "${exit_file}")"; then
                log_warn "=== Chroot exit code file: ${chroot_rc} ==="
            else
                log_warn "=== Chroot exit code file: invalid ==="
            fi
        elif [[ -e "${exit_file}" || -L "${exit_file}" ]]; then
            log_warn "Skipping unsafe chroot file: ${exit_file}"
        fi
        local chroot_log_file="${root}/var/tmp/.fluffy-chroot.log"
        if _is_safe_chroot_file "${root}" "${chroot_log_file}"; then
            log_files+=("${chroot_log_file}")
            log_warn "=== Last 100 lines of chroot log ==="
            tail --lines=100 "${chroot_log_file}" >&2 || true
        elif [[ -e "${chroot_log_file}" || -L "${chroot_log_file}" ]]; then
            log_warn "Skipping unsafe chroot file: ${chroot_log_file}"
        fi
        local criu_dir
        criu_dir="$(get_criu_dir "${root}")" || criu_dir=""
        if [[ -n "${criu_dir}" ]]; then
            local criu_restore_log="${criu_dir}/restore.log"
            if _is_safe_chroot_file "${criu_dir}" "${criu_restore_log}"; then
                log_files+=("${criu_restore_log}")
            elif [[ -e "${criu_restore_log}" || \
                -L "${criu_restore_log}" ]]; then
                log_warn "Skipping unsafe chroot file: ${criu_restore_log}"
            fi
            local criu_dump_log="${criu_dir}/dump.log"
            if _is_safe_chroot_file "${criu_dir}" "${criu_dump_log}"; then
                log_files+=("${criu_dump_log}")
            elif [[ -e "${criu_dump_log}" || -L "${criu_dump_log}" ]]; then
                log_warn "Skipping unsafe chroot file: ${criu_dump_log}"
            fi
        fi
    done

    if (( ${#log_files[@]} == 0 )); then
        return 0
    fi

    log_warn "Build failed; collecting Portage failure logs..."
    local archive_dir archive_name archive
    archive_dir="$(mktemp --directory)"
    archive_name="portage-failure-logs-$(date +%Y%m%d%H%M%S).tar.zst"
    archive="${archive_dir}/${archive_name}"

    tar --create --file="${archive}" \
        --use-compress-program="${TAR_COMPRESS_PROGRAM:-zstd --threads=0 -3}" \
        --directory="/" \
        "${log_files[@]#/}" 2>/dev/null || true

    if [[ -f "${archive}" && -s "${archive}" ]]; then
        if [[ -v S3_BUCKET_NAME && -n "${S3_BUCKET_NAME}" ]] && \
            type -t s3_rclone >/dev/null 2>&1; then
            log_info "Uploading failure logs to S3..."
            s3_rclone copy "${archive}" \
                ":s3:${S3_BUCKET_NAME}/logs" || true
        fi
    fi

    force_remove "${archive_dir}"
}

register_failure_hook upload_portage_failure_logs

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

    ensure_ephemeral_gnupghome

    log_info "Importing PGP signing key"

    _signing_key_fingerprint=$(gpg --show-keys --with-colons \
        <<< "${SIGNING_KEY}" | \
        awk -F: '/^fpr/ {print $10; exit}')

    if [[ -z "${_signing_key_fingerprint}" ]]; then
        log_error "Failed to determine PGP signing key fingerprint"
        return 1
    fi

    gpg --batch --import --quiet <<< "${SIGNING_KEY}"

    printf "%s\n" "${_signing_key_fingerprint}:6:" | \
        gpg --batch --import-ownertrust --quiet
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

    import_signing_key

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
    _create_empty_isolated_gnupghome "fluffy-portage-sign" tmp_gnupg

    if ! gpg --batch --export-secret-keys --no-options \
        "${_signing_key_fingerprint}" | \
        gpg --batch --homedir "${tmp_gnupg}" --import --no-options; then
        cleanup_isolated_gnupghome "${tmp_gnupg}"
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
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            return 1
        fi
    done

    if [[ -d "${tmp_gnupg}/private-keys-v1.d" ]]; then
        local dst_priv_dir="${portage_gnupg_signing_dir}/private-keys-v1.d"
        if ! chroot_remove "${target_root}" "${dst_priv_dir}" || \
            ! chroot_create_directory "${target_root}" "${dst_priv_dir}" || \
            ! chroot_chmod "${target_root}" 0700 "${dst_priv_dir}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}"
            return 1
        fi
        local priv_file
        while IFS= read -r -d '' priv_file; do
            if ! chroot_install_file "${target_root}" "${priv_file}" \
                "${dst_priv_dir}/$(basename "${priv_file}")" "0600"; then
                cleanup_isolated_gnupghome "${tmp_gnupg}"
                return 1
            fi
        done < <(find "${tmp_gnupg}/private-keys-v1.d" -mindepth 1 -maxdepth 1 \
            -type f -print0)
    fi

    cleanup_isolated_gnupghome "${tmp_gnupg}"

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

    import_signing_key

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

    import_signing_key

    gpg --batch --clearsign \
        --local-user "${_signing_key_fingerprint}" \
        --output "${output_file}" --yes
}

run_fifo_signing_pipeline() {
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
        log_error \
            "run_fifo_signing_pipeline requires --output or --sink"
        return 1
    fi
    if (( $# == 0 )); then
        log_error "run_fifo_signing_pipeline requires a producer command"
        return 1
    fi
    local -a producer_cmd=("${@}")

    import_signing_key || return 1

    local fifo_dir
    fifo_dir="$(mktemp --directory)" || return 1
    local sign_fifo="${fifo_dir}/sign.fifo"

    if ! mkfifo --mode=0600 "${sign_fifo}"; then
        force_remove "${fifo_dir}"
        return 1
    fi

    sign_file - "${sig_file}" < "${sign_fifo}" &
    local sign_pid="${!}"

    local -a pipe_status=()
    if [[ -n "${output_file}" ]]; then
        if (( ${#filter_cmd[@]} > 0 )); then
            if "${producer_cmd[@]}" | "${filter_cmd[@]}" \
                | tee "${sign_fifo}" > "${output_file}"; then
                pipe_status=("${PIPESTATUS[@]}")
            else
                pipe_status=("${PIPESTATUS[@]}")
            fi
        else
            if "${producer_cmd[@]}" \
                | tee "${sign_fifo}" > "${output_file}"; then
                pipe_status=("${PIPESTATUS[@]}")
            else
                pipe_status=("${PIPESTATUS[@]}")
            fi
        fi
    elif (( ${#filter_cmd[@]} > 0 )); then
        if "${producer_cmd[@]}" | "${filter_cmd[@]}" \
            | tee "${sign_fifo}" | "${sink_cmd[@]}"; then
            pipe_status=("${PIPESTATUS[@]}")
        else
            pipe_status=("${PIPESTATUS[@]}")
        fi
    else
        if "${producer_cmd[@]}" \
            | tee "${sign_fifo}" | "${sink_cmd[@]}"; then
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

    force_remove "${fifo_dir}"
    if (( pipeline_failed != 0 || sign_rc != 0 )); then
        if [[ -n "${output_file}" ]]; then
            force_remove "${output_file}"
        fi
        force_remove "${sig_file}"
        return 1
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
                "MODULES_SIGN_CERT=\"${PORTAGE_SECUREBOOT_DIR}/db.pem\"")"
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

# === Stage Downloading and Extraction ===

fetch_seed_stage() {
    local output_dir="${1}"
    local architecture="${2}"
    local name="${3}"

    local mirror_url="${GENTOO_MIRROR_URL:-}"
    local https_re='^https://[^[:space:]/]+[^[:space:]]*$'
    if [[ ! "${mirror_url}" =~ ${https_re} ]]; then
        log_error "GENTOO_MIRROR_URL must use https://" \
            "(got: ${mirror_url:-<empty>})"
        return 1
    fi

    validate_path_segment "${architecture}" "seed architecture" || return 1
    validate_path_segment "${name}" "seed name" || return 1

    local mirror_url="${GENTOO_MIRROR_URL%/}"

    log_info "Downloading and extracting latest ${name} to ${output_dir}"

    create_directory "${output_dir}"

    local autobuild_url="${mirror_url}/releases/${architecture}"
    autobuild_url+="/autobuilds/latest-${name}.txt"

    local manifest
    manifest="$(curl --connect-timeout "15" --fail --max-time "60" \
        --proto "=https" --proto-redir "=https" --retry "4" \
        --retry-all-errors --retry-delay "2" --show-error --silent \
        --tlsv1.2 "${autobuild_url}")" || {
        log_error "Failed to fetch seed manifest from ${autobuild_url}"
        return 1
    }

    local decrypted_manifest
    decrypted_manifest="$(printf '%s\n' "${manifest}" |
        verify_clearsigned_text "${GENTOO_RELEASE_KEY_FILE}")" || {
        log_error \
            "Failed to verify seed manifest signature from ${autobuild_url}"
        return 1
    }

    local seed_path
    seed_path="$(printf '%s\n' "${decrypted_manifest}" |
        awk '!/^#/ && NF {print $1; exit}')"

    if [[ -z "${seed_path}" ]] ||
        [[ ! "${seed_path}" =~ ^[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)*$ ]] ||
        [[ "/${seed_path}/" == *"/../"* || "/${seed_path}/" == *"/./"* ]]; then
        log_error "Invalid seed path in manifest: ${seed_path:-<empty>}"
        return 1
    fi

    local latest_autobuild_path="${mirror_url}/releases/${architecture}"
    latest_autobuild_path+="/autobuilds/${seed_path}"

    local download_dir
    download_dir="$(mktemp --directory)"

    local seed_tarball
    seed_tarball="${download_dir}/$(basename -- "${seed_path}")"

    log_info "Downloading to ${seed_tarball} and ${seed_tarball}.asc"
    aria2c --check-certificate=true --connect-timeout="15" \
        --dir="${download_dir}" --file-allocation="none" \
        --max-concurrent-downloads="4" --max-connection-per-server="4" \
        --max-tries="5" --quiet --retry-wait="5" --timeout="60" \
        "${latest_autobuild_path}" "${latest_autobuild_path}.asc"

    verify_file "${seed_tarball}.asc" "${seed_tarball}" \
        "${GENTOO_RELEASE_KEY_FILE}"

    remove_file "${seed_tarball}.asc"

    log_info "Extracting ${seed_tarball} to ${output_dir}"
    tar_extract "${seed_tarball}" "${output_dir}"

    remove_file "${seed_tarball}"
    force_remove "${download_dir}"
}

has_resume_stage() {
    local profile="${1}"
    local resume_id="${2}"
    local stage_type="${3}"

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    local stage_prefix="${stage_type}-${repo_profile//\//-}"
    local image_filename="${stage_prefix}-resume-${resume_id}.img.tar.zst.gpg"

    local stderr_file
    stderr_file="$(mktemp)"
    local output=""
    local lsf_rc=0
    output="$(s3_rclone lsf \
        ":s3:${S3_BUCKET_NAME}/resumes/${image_filename}" \
        2> "${stderr_file}")" || lsf_rc="${?}"
    if (( lsf_rc != 0 )); then
        if _s3_rclone_is_not_found "${lsf_rc}"; then
            force_remove "${stderr_file}"
            return 1
        fi
        if [[ -s "${stderr_file}" ]]; then
            cat "${stderr_file}" >&2
        fi
        force_remove "${stderr_file}"
        log_error "Failed to check resume stage ${image_filename} in S3" \
            "(exit code ${lsf_rc})"
        return 2
    fi
    force_remove "${stderr_file}"
    [[ "${output//$'\r'/}" == "${image_filename}" ]]
}

package_sparse_image() {
    local source_image="${1}"
    local output_archive="${2}"

    local source_dir source_name
    source_dir="$(dirname "${source_image}")"
    source_name="$(basename "${source_image}")"

    tar --create \
        --directory="${source_dir}" \
        --file="${output_archive}" \
        --sparse \
        --use-compress-program="zstd --fast=1 --threads=0" \
        "${source_name}"
}

list_resume_objects() {
    local resume_id="${1}"

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local stderr_file
    stderr_file="$(mktemp)"
    local output=""
    local lsf_rc=0
    output="$(s3_rclone lsf --files-only \
        --include "*-resume-${resume_id}.img.tar.zst.gpg" \
        ":s3:${S3_BUCKET_NAME}/resumes/" 2> "${stderr_file}")" \
        || lsf_rc="${?}"
    if (( lsf_rc != 0 )); then
        if _s3_rclone_is_not_found "${lsf_rc}"; then
            force_remove "${stderr_file}"
            return 0
        fi
        if [[ -s "${stderr_file}" ]]; then
            cat "${stderr_file}" >&2
        fi
        force_remove "${stderr_file}"
        log_error "Failed to list resume objects for ${resume_id} in S3" \
            "(exit code ${lsf_rc})"
        return 2
    fi
    force_remove "${stderr_file}"
    if [[ -n "${output}" ]]; then
        printf '%s\n' "${output//$'\r'/}"
    fi
}

resolve_resume_stage() {
    local profile="${1}"
    local resume_id="${2}"
    shift 2

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1
    local profile_slug="${repo_profile//\//-}"

    local objects=""
    local list_rc=0
    objects="$(list_resume_objects "${resume_id}")" || list_rc="${?}"
    if (( list_rc != 0 )); then
        return "${list_rc}"
    fi

    local -A existing=()
    local filename
    while IFS= read -r filename; do
        if [[ -n "${filename}" ]]; then
            existing["${filename}"]=1
        fi
    done <<< "${objects}"

    local stage_type expected
    for stage_type in "${@}"; do
        expected="${stage_type}-${profile_slug}-resume-${resume_id}"
        expected+=".img.tar.zst.gpg"
        if [[ -v existing["${expected}"] ]]; then
            printf '%s\n' "${stage_type}"
            return 0
        fi
    done

    return 1
}

list_resumable_profiles() {
    local resume_id="${1}"
    local stage_type="${2:-stage3}"
    shift 2 2> /dev/null || shift 1

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local objects=""
    local list_rc=0
    objects="$(list_resume_objects "${resume_id}")" || list_rc="${?}"
    if (( list_rc != 0 )); then
        return "${list_rc}"
    fi

    local -A existing=()
    local filename
    while IFS= read -r filename; do
        if [[ -n "${filename}" ]]; then
            existing["${filename}"]=1
        fi
    done <<< "${objects}"

    local profile parsed_profile repo repo_profile profile_slug expected
    for profile in "${@}"; do
        parsed_profile="$(parse_profile "${profile}")" || return 1
        IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
        profile_slug="${repo_profile//\//-}"
        expected="${stage_type}-${profile_slug}-resume-${resume_id}"
        expected+=".img.tar.zst.gpg"
        if [[ -v existing["${expected}"] ]]; then
            printf '%s\n' "${profile}"
        fi
    done
}

# === Stage Uploading ===

_prune_old_stage_versions() {
    local profile_slug="${1}"
    local stage_filename="${2}"
    local current_version="${3}"
    local keep_count="${STAGE_VERSION_RETENTION:-2}"

    if (( keep_count < 2 )); then
        keep_count=2
    fi

    local remote_profile_dir=":s3:${S3_BUCKET_NAME}/stages/${profile_slug}/"
    local stderr_file
    stderr_file="$(mktemp)"
    local raw_versions=""
    local lsf_rc=0
    raw_versions="$(s3_rclone lsf --dirs-only "${remote_profile_dir}" \
        2> "${stderr_file}")" || lsf_rc="${?}"
    if (( lsf_rc != 0 )); then
        if ! _s3_rclone_is_not_found "${lsf_rc}"; then
            if [[ -s "${stderr_file}" ]]; then
                cat "${stderr_file}" >&2
            fi
            log_warn "Failed to list old stage versions under" \
                "${remote_profile_dir} (exit code ${lsf_rc})"
        fi
        force_remove "${stderr_file}"
        return 0
    fi
    force_remove "${stderr_file}"

    local -a versions=()
    local entry
    while IFS= read -r entry; do
        entry="${entry//$'\r'/}"
        entry="${entry%/}"
        if [[ -z "${entry}" ]]; then
            continue
        fi
        if validate_path_segment "${entry}" "stage version" 2> /dev/null; then
            versions+=("${entry}")
        fi
    done < <(printf '%s\n' "${raw_versions}" | LC_ALL=C sort)

    local total="${#versions[@]}"
    if (( total <= keep_count )); then
        return 0
    fi

    local prune_end=$((total - keep_count))
    local -a prune_files=()
    local idx version_dir
    for (( idx = 0; idx < prune_end; idx++ )); do
        version_dir="${versions[idx]}"
        if [[ "${version_dir}" == "${current_version}" ]]; then
            continue
        fi
        prune_files+=(
            "${version_dir}/${stage_filename}"
            "${version_dir}/${stage_filename}.sig"
        )
    done

    if (( ${#prune_files[@]} == 0 )); then
        return 0
    fi

    if ! s3_rclone_delete_files "${remote_profile_dir}" \
        "${prune_files[@]}"; then
        log_warn "Failed to prune old stage versions under" \
            "${remote_profile_dir}"
    fi
}

publish_stage_archive() {
    local target_root="${1}"
    local profile="${2}"
    local stage_type="${3}"

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    log_info "Uploading Gentoo ${stage_type} from ${target_root}"

    import_signing_key

    local profile_slug="${repo_profile//\//-}"
    local stage_filename="${stage_type}-${profile_slug}.tar.zst"
    local sig_filename="${stage_filename}.sig"
    local pointer_filename="${stage_type}-${profile_slug}.latest.asc"
    local version
    version="$(printf '%s-%05d-%05d' \
        "$(date --utc +%Y%m%dT%H%M%SZ)" "$$" "${RANDOM}")"
    local version_prefix="stages/${profile_slug}/${version}"
    local archive_key="${version_prefix}/${stage_filename}"
    local remote_version_dir=":s3:${S3_BUCKET_NAME}/${version_prefix}"

    local archive_dir
    archive_dir="$(mktemp --directory)"
    local sig_file="${archive_dir}/${sig_filename}"
    local pointer_file="${archive_dir}/${pointer_filename}"

    log_info "Streaming stage archive ${archive_key} to S3"
    # Strip signing keys, Secure Boot keys, kernel/boot artifacts, and runtime
    # caches so the published stage archive is clean and redistributable.
    if ! run_fifo_signing_pipeline "${sig_file}" \
        --sink s3_rclone rcat ":s3:${S3_BUCKET_NAME}/${archive_key}" -- \
        tar_create - "${target_root}" \
            --exclude=".${PORTAGE_GPG_DIR}" \
            --exclude=".${PORTAGE_SECUREBOOT_DIR}" \
            --exclude="./.criu" \
            --exclude="./.oldroot" \
            --exclude="./boot/*" \
            --exclude="./etc/kernel" \
            --exclude="./etc/machine-id" \
            --exclude="./etc/resolv.conf" \
            --exclude="./root/*" \
            --exclude="./tmp/*" \
            --exclude="./var/cache/*" \
            --exclude="./var/db/repos/*" \
            --exclude="./var/lib/systemd/catalog/database" \
            --exclude="./var/log/*" \
            --exclude="./var/tmp/*" \
            "."; then
        if ! s3_rclone_delete_files "${remote_version_dir}/" \
            "${stage_filename}"; then
            log_warn "Failed to remove partial stage archive" \
                "${archive_key} from S3"
        fi
        force_remove "${sig_file}"
        force_remove "${archive_dir}"
        return 1
    fi

    log_info "Uploading stage signature ${version_prefix}/${sig_filename}"
    if ! s3_rclone_copy_files "${archive_dir}" "${remote_version_dir}" \
        "${sig_filename}"; then
        if ! s3_rclone_delete_files "${remote_version_dir}/" \
            "${stage_filename}" "${sig_filename}"; then
            log_warn "Failed to remove partial stage objects under" \
                "${remote_version_dir}"
        fi
        force_remove "${sig_file}"
        force_remove "${archive_dir}"
        return 1
    fi

    log_info "Signing stage pointer ${pointer_filename} -> ${archive_key}"
    if ! printf '%s\n' "${archive_key}" | clearsign_text "${pointer_file}"; then
        if ! s3_rclone_delete_files "${remote_version_dir}/" \
            "${stage_filename}" "${sig_filename}"; then
            log_warn "Failed to remove partial stage objects under" \
                "${remote_version_dir}"
        fi
        force_remove "${sig_file}"
        force_remove "${pointer_file}"
        force_remove "${archive_dir}"
        return 1
    fi

    log_info "Publishing clearsigned stage pointer ${pointer_filename}"
    if ! s3_rclone_copy_files "${archive_dir}" ":s3:${S3_BUCKET_NAME}" \
        "${pointer_filename}"; then
        if ! s3_rclone_delete_files "${remote_version_dir}/" \
            "${stage_filename}" "${sig_filename}"; then
            log_warn "Failed to remove partial stage objects under" \
                "${remote_version_dir}"
        fi
        force_remove "${sig_file}"
        force_remove "${pointer_file}"
        force_remove "${archive_dir}"
        return 1
    fi

    force_remove "${sig_file}"
    force_remove "${pointer_file}"
    force_remove "${archive_dir}"

    _prune_old_stage_versions "${profile_slug}" "${stage_filename}" "${version}"
}

publish_resume_stage() {
    local target_root="${1}"
    local profile="${2}"
    local resume_id="${3}"
    local stage_type="${4}"

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    if [[ -z "${RESUME_ENCRYPTION_KEY:-}" ]]; then
        log_error "RESUME_ENCRYPTION_KEY is not set or empty"
        return 1
    fi

    log_info "Uploading ${stage_type} resume filesystem image for ${profile}"

    import_signing_key

    local stage_prefix="${stage_type}-${repo_profile//\//-}"
    local encrypted_filename="${stage_prefix}-resume-${resume_id}"
    encrypted_filename+=".img.tar.zst.gpg"
    local sig_filename="${encrypted_filename}.sig"
    local remote_resumes=":s3:${S3_BUCKET_NAME}/resumes"
    local remote_object="${remote_resumes}/${encrypted_filename}"

    # Unmount tmpfs key directories and remove mountpoints before
    # snapshotting /btrfs.img.
    unmount_signing_keys
    chroot_remove "${target_root}" "${target_root}${PORTAGE_GPG_DIR}" \
        || return 1
    chroot_remove "${target_root}" "${target_root}${PORTAGE_SECUREBOOT_DIR}" \
        || return 1

    if ! btrfs filesystem sync /mnt/btrfs; then
        log_error "Failed to sync /mnt/btrfs before snapshotting"
        return 1
    fi
    if ! fstrim /mnt/btrfs; then
        log_warn "fstrim /mnt/btrfs failed; continuing with snapshot"
    fi
    sync
    if ! mount --options "remount,ro" /mnt/btrfs; then
        log_error "Failed to remount /mnt/btrfs read-only before snapshotting"
        return 1
    fi

    local archive_dir
    archive_dir="$(mktemp --directory)"
    local sig_file="${archive_dir}/${sig_filename}"

    log_info "Streaming resume filesystem image to ${remote_object}"
    if ! run_fifo_signing_pipeline "${sig_file}" \
        --filter encrypt_resume_file - - -- \
        --sink s3_rclone rcat "${remote_object}" -- \
        package_sparse_image /btrfs.img -; then
        if ! s3_rclone_delete_files "${remote_resumes}/" \
            "${encrypted_filename}"; then
            log_warn "Failed to remove partial resume object" \
                "${encrypted_filename} from ${remote_resumes}"
        fi
        force_remove "${sig_file}"
        force_remove "${archive_dir}"
        return 1
    fi

    log_info "Uploading resume signature ${sig_file}"
    if ! s3_rclone_copy_files "${archive_dir}" \
        "${remote_resumes}" "${sig_filename}"; then
        if ! s3_rclone_delete_files "${remote_resumes}/" \
            "${encrypted_filename}"; then
            log_warn "Failed to remove orphaned resume object" \
                "${encrypted_filename} from ${remote_resumes}"
        fi
        force_remove "${sig_file}"
        force_remove "${archive_dir}"
        return 1
    fi

    if [[ -n "${RESUME_STAGE_FILE:-}" ]]; then
        mkdir --parents "$(dirname "${RESUME_STAGE_FILE}")"
        printf '%s\n' "${stage_type}" > "${RESUME_STAGE_FILE}"
    fi

    force_remove "${sig_file}"
    force_remove "${archive_dir}"
}

# === Target Image Builder Helpers ===

if [[ ! -v IMAGE_BASE_PACKAGES ]]; then
    readonly -a IMAGE_BASE_PACKAGES=(
        "app-admin/ansible"
        "app-admin/sudo"
        "app-editors/nano"
        "dev-vcs/git"
        "net-misc/networkmanager"
        "sec-policy/apparmor-d"
        "sys-apps/zram-generator"
        "sys-auth/pam_ssh_agent_auth"
        "sys-fs/btrfs-progs"
        "sys-fs/dosfstools"
        "sys-process/audit"
    )
fi

_active_cloud_image_mounts=()

reexec_private_mount_namespace() {
    local guard_var="${1:-}"
    local script_path="${2:-}"
    if [[ -z "${guard_var}" || -z "${script_path}" ]]; then
        log_error \
            "reexec_private_mount_namespace requires <guard_var> <script>"
        return 1
    fi
    if [[ ! "${guard_var}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
        log_error "Invalid namespace guard variable: ${guard_var}"
        return 1
    fi
    shift 2

    # Re-execute in a private mount namespace so image creation mounts (binds,
    # chroot filesystems, tmpfs) remain isolated from the build runner host.
    if [[ "${!guard_var:-0}" != "1" ]]; then
        exec unshare --mount --propagation private \
            env "${guard_var}=1" "${script_path}" "${@}"
    fi
}

scrub_target_machine_id() {
    local target_root="${1:-}"
    if [[ -z "${target_root}" ]]; then
        log_error "scrub_target_machine_id requires <target_root>"
        return 1
    fi

    # Remove machine-specific files so the image can be reused.
    log_info "Removing machine-specific identifiers from image"
    chroot_create_empty_file "${target_root}" \
        "${target_root}/etc/machine-id" || return 1
    chroot_remove "${target_root}" \
        "${target_root}/var/lib/dbus/machine-id" || return 1
    chroot_remove "${target_root}" \
        "${target_root}/etc/hostname" || return 1
    chroot_remove "${target_root}" \
        "${target_root}/root/.ansible" || return 1
    validate_chroot_path "${target_root}" \
        "${target_root}/etc/ssh" || return 1
    local path
    for path in "${target_root}"/etc/ssh/ssh_host_*; do
        if [[ -e "${path}" || -L "${path}" ]]; then
            chroot_remove "${target_root}" "${path}" || return 1
        fi
    done
}

build_cloud_disk_image() {
    local install_sb_cert=0
    while (( $# > 0 )); do
        case "${1}" in
            --secureboot-cert)
                install_sb_cert=1
                shift
                ;;
            --)
                shift
                break
                ;;
            --*)
                log_error "build_cloud_disk_image: unknown option: ${1}"
                return 1
                ;;
            *)
                break
                ;;
        esac
    done

    if (( $# != 5 )); then
        log_error \
            "build_cloud_disk_image requires <profile> <arch> <raw_image>" \
            "<target_root> <serial_console>"
        return 1
    fi

    local profile="${1}"
    local target_arch="${2}"
    local raw_image="${3}"
    local target_root="${4}"
    local serial_console="${5}"

    local disk_size_gib=10
    local swap_size_gib=1
    local raw_dir
    raw_dir="$(dirname "${raw_image}")"

    log_info \
        "Creating ${disk_size_gib}GiB sparse raw disk image at ${raw_image}"
    create_directory "${raw_dir}"
    truncate --size "${disk_size_gib}G" "${raw_image}"

    local loop_dev=""
    managed_losetup attach "${raw_image}" loop_dev

    local root_part_type
    root_part_type="$(get_root_partition_type "${target_arch}")"
    # Partition disk with GPT: 1GiB ESP (type=U) and Discoverable Partitions
    # Specification (DPS) root.
    sfdisk "${loop_dev}" <<EOF
label: gpt
size=1GiB, type=U
size=+, type="${root_part_type}"
EOF

    local boot_partition="${loop_dev}p1"
    local root_partition="${loop_dev}p2"

    wait_for_partition_devices "${loop_dev}" \
        "${boot_partition}" "${root_partition}"

    mkfs.fat -F 32 "${boot_partition}"
    mkfs.btrfs --force "${root_partition}"

    udevadm settle

    local boot_uuid root_uuid
    boot_uuid="$(blkid --match-tag "UUID" --output "value" \
        "${boot_partition}")"
    if [[ -z "${boot_uuid}" ]]; then
        log_error "Failed to determine boot UUID for ${boot_partition}"
        return 1
    fi
    root_uuid="$(blkid --match-tag "UUID" --output "value" \
        "${root_partition}")"
    if [[ -z "${root_uuid}" ]]; then
        log_error "Failed to determine root UUID for ${root_partition}"
        return 1
    fi

    prepare_target_subvolumes "${root_partition}"

    _active_cloud_image_mounts=()
    mount_target_subvolumes "_active_cloud_image_mounts" "${root_partition}" \
        "${boot_partition}" "${target_root}" "${swap_size_gib}"

    local repo_staging_dir="${target_root}/var/db/.repos-tmp"
    mount_target_repo_staging "${repo_staging_dir}"

    prepare_chroot_environment \
        --portage-conf "install" \
        "${target_root}" "${profile}"

    local kernel_cmdline="rw console=tty0 console=${serial_console}"
    kernel_cmdline+=" lsm=lockdown,landlock,yama,apparmor,bpf"
    kernel_cmdline+=" lockdown=confidentiality"
    chroot_create_directory "${target_root}" "${target_root}/etc/kernel"
    chroot_create_file "${target_root}" "${target_root}/etc/kernel/cmdline" \
        "${kernel_cmdline}"

    local -a install_packages=(
        "${IMAGE_BASE_PACKAGES[@]}"
        "app-crypt/tpm2-tools"
        "sys-kernel/gentoo-kernel"
        "sys-kernel/installkernel"
        "sys-kernel/linux-firmware"
    )
    if [[ "${target_arch}" == "amd64" || "${target_arch}" == "x86_64" ]]; then
        install_packages+=("sys-firmware/intel-microcode")
    fi

    local pkg_list
    pkg_list="$(IFS=" "; printf '%s' "${install_packages[*]}")"
    chroot_run "${target_root}" '
        emerge --deep --jobs="$(nproc)" --newuse --update @world \
            '"${pkg_list}"'
        emerge --depclean
        '

    generate_target_fstab "${target_root}" "${root_uuid}" "${boot_uuid}" \
        "${swap_size_gib}"

    if (( install_sb_cert == 1 )); then
        install_secureboot_cert "${target_root}"
    fi

    finalize_target_portage "${target_root}" "${profile}" "move" \
        "${repo_staging_dir}"
    unmount_target_repo_staging "${repo_staging_dir}"

    unmount_binary_packages

    chroot_run "${target_root}" '
        systemctl preset-all
        bootctl --no-variables install
        '

    run_verified_ansible "${target_root}"

    chroot_run \
        --env "IMAGE_SSH_PUBLIC_KEY=${IMAGE_SSH_PUBLIC_KEY}" \
        --env "IMAGE_USER=${IMAGE_USER}" \
        "${target_root}" '
        passwd --lock "root"
        useradd --create-home --groups wheel --shell /bin/bash \
            --user-group "${IMAGE_USER}"
        IFS=: read -r _ _ _ _ _ home_dir _ \
            <<< "$(getent passwd "${IMAGE_USER}")"
        mkdir --parents "${home_dir}/.ssh"
        chmod 0700 "${home_dir}/.ssh"
        printf "%s\n" "${IMAGE_SSH_PUBLIC_KEY}" \
            > "${home_dir}/.ssh/authorized_keys"
        chmod 0600 "${home_dir}/.ssh/authorized_keys"
        chown --recursive "${IMAGE_USER}:${IMAGE_USER}" "${home_dir}/.ssh"
        '
    unset IMAGE_SSH_PUBLIC_KEY

    scrub_target_machine_id "${target_root}"

    finalize_target_image "${target_root}" "_active_cloud_image_mounts" \
        "${loop_dev}"
}

finalize_target_image() {
    local target_root="${1}"
    local mounts_array_name="${2}"
    local loop_dev="${3:-}"

    log_info "Finalizing target image at ${target_root}"
    fstrim "${target_root}" 2> /dev/null || true
    btrfs filesystem sync "${target_root}" 2> /dev/null || true
    sync
    managed_unmount_all "${mounts_array_name}" || return "${?}"
    if [[ -n "${loop_dev}" ]]; then
        managed_losetup detach "${loop_dev}" || return "${?}"
    fi
}

clear_resume_stage() {
    local profile="${1}"
    local resume_id="${2}"
    shift 2

    validate_path_segment "${resume_id}" "resume ID" || return 1

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    if (( $# == 0 )); then
        return 0
    fi

    local -a target_files=()
    local stage_type stage_prefix image_filename
    for stage_type in "${@}"; do
        log_info \
            "Removing ${stage_type} snapshot for ${profile} (${resume_id})"
        stage_prefix="${stage_type}-${repo_profile//\//-}"
        image_filename="${stage_prefix}-resume-${resume_id}.img.tar.zst.gpg"
        target_files+=("${image_filename}" "${image_filename}.sig")
    done

    if ! s3_rclone_delete_files ":s3:${S3_BUCKET_NAME}/resumes/" \
        "${target_files[@]}"; then
        log_error "Failed to delete resume snapshot(s) for ${profile}" \
            "(${resume_id})"
        return 1
    fi
}

# === Binary Package Caching Mount ===

_active_binpkg_mounts=()
_active_binpkg_chroot_mounts=()
_binpkg_mount_profile=""
_binpkg_mount_pid=""
_binpkg_refresh_pid=""
_binpkg_refresh_job_id=""
_binpkg_upload_pid=""
_host_binpkgs_dir=""

get_host_binpkgs_dir() {
    if [[ -n "${_host_binpkgs_dir}" ]]; then
        printf "%s\n" "${_host_binpkgs_dir}"
    elif [[ -n "${BINPKGS_HOST_DIR:-}" ]]; then
        printf "%s\n" "${BINPKGS_HOST_DIR%/}"
    fi
}

_terminate_binpkg_mount_process() {
    local mount_pid="${_binpkg_mount_pid}"
    _binpkg_mount_pid=""
    if [[ -z "${mount_pid}" ]]; then
        return 0
    fi
    if ! kill -0 "${mount_pid}" 2> /dev/null; then
        wait "${mount_pid}" 2> /dev/null || true
        return 0
    fi
    local -a target_pids=("${mount_pid}")
    local children=""
    if { IFS= read -r children \
        < "/proc/${mount_pid}/task/${mount_pid}/children" \
        || [[ -n "${children}" ]]; } 2> /dev/null \
        && [[ -n "${children}" ]]; then
        local -a child_pids=()
        IFS=" " read -r -a child_pids <<< "${children}"
        target_pids+=("${child_pids[@]}")
    fi
    log_warn "Terminating wedged rclone mount process (PID ${mount_pid})"
    local pid
    for pid in "${target_pids[@]}"; do
        if [[ -n "${pid}" ]]; then
            kill "${pid}" 2> /dev/null || true
        fi
    done
    local attempts=20
    while (( attempts > 0 )); do
        local alive=0
        for pid in "${target_pids[@]}"; do
            if [[ -n "${pid}" ]] && kill -0 "${pid}" 2> /dev/null; then
                local stat_line=""
                if { IFS= read -r stat_line < "/proc/${pid}/stat" \
                    || [[ -n "${stat_line}" ]]; } 2> /dev/null; then
                    local stat_after="${stat_line##*) }"
                    if [[ "${stat_after:0:1}" == "Z" ]]; then
                        continue
                    fi
                else
                    continue
                fi
                alive=1
                break
            fi
        done
        if (( alive == 0 )); then
            break
        fi
        sleep 0.1
        ((attempts--))
    done
    for pid in "${target_pids[@]}"; do
        if [[ -n "${pid}" ]] && kill -0 "${pid}" 2> /dev/null; then
            kill -9 "${pid}" 2> /dev/null || true
        fi
    done
    wait "${mount_pid}" 2> /dev/null || true
}

cleanup_binary_packages_dir() {
    local rc=0
    if (( ${#_active_binpkg_mounts[@]} > 0 )) \
        && [[ -n "${_binpkg_mount_pid}" ]]; then
        _terminate_binpkg_mount_process
        managed_unmount_all "_active_binpkg_mounts" || true
    fi
    if (( ${#_active_binpkg_mounts[@]} == 0 )) \
        && (( ${#_active_binpkg_chroot_mounts[@]} == 0 )); then
        _binpkg_mount_profile=""
        _binpkg_mount_pid=""
        if [[ -n "${_host_binpkgs_dir}" ]]; then
            if ! force_remove "${_host_binpkgs_dir}"; then
                log_warn "Failed to remove binary packages directory" \
                    "${_host_binpkgs_dir}"
                rc=1
            fi
            _host_binpkgs_dir=""
        fi
    fi
    return "${rc}"
}

# Mounts the remote S3 binary package directory read-only via rclone and starts
# an asynchronous vfs/refresh warmup so metadata pre-loading overlaps with
# stage extraction and ebuild repository cloning.
start_binary_packages_mount() {
    local profile="${1}"

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    if (( ${#_active_binpkg_mounts[@]} > 0 )) \
        && [[ -n "${_binpkg_mount_profile}" ]]; then
        if [[ "${_binpkg_mount_profile}" == "${profile}" ]]; then
            log_debug "Binary packages mount already active for ${profile}"
            return 0
        fi
        log_error "Binary packages mount is already active for" \
            "${_binpkg_mount_profile}; cannot mount ${profile}"
        return 1
    fi

    if [[ -z "${_host_binpkgs_dir}" ]]; then
        if [[ -n "${BINPKGS_HOST_DIR:-}" ]]; then
            local custom_base="${BINPKGS_HOST_DIR%/}"
            if [[ -z "${custom_base}" || "${custom_base}" != /* ]]; then
                log_error "Invalid BINPKGS_HOST_DIR: ${BINPKGS_HOST_DIR}"
                return 1
            fi
            _host_binpkgs_dir="${custom_base}"
            create_directory "${_host_binpkgs_dir}"
        else
            _host_binpkgs_dir="$(mktemp --directory \
                --tmpdir="/tmp" "fluffy-binpkgs.XXXXXX")"
        fi
    else
        create_directory "${_host_binpkgs_dir}"
    fi

    local host_binpkgs_base="${_host_binpkgs_dir}"
    local lowerdir="${host_binpkgs_base}/lower"
    create_directory "${lowerdir}"
    local upperdir="${host_binpkgs_base}/upper"
    create_nocow_directory "${upperdir}"
    local workdir="${host_binpkgs_base}/work"
    create_nocow_directory "${workdir}"
    local mergeddir="${host_binpkgs_base}/merged"
    create_directory "${mergeddir}"

    local rc_sock="${host_binpkgs_base}/rc.sock"
    local mount_log="${host_binpkgs_base}/rclone-mount.log"
    local job_id_file="${host_binpkgs_base}/vfs-refresh.jobid"
    local proc_mounts="${_PROC_MOUNTS_FILE:-/proc/mounts}"

    if [[ "$(<"${proc_mounts}")" == *" ${lowerdir} "* ]]; then
        log_info "Adopting pre-warmed binary packages mount at ${lowerdir}"
        local already_tracked=0 existing_mount
        for existing_mount in "${_active_binpkg_mounts[@]}"; do
            if [[ "${existing_mount}" == "${lowerdir}" ]]; then
                already_tracked=1
                break
            fi
        done
        if (( already_tracked == 0 )); then
            _active_binpkg_mounts+=("${lowerdir}")
            register_mount_array "_active_binpkg_mounts"
        fi
        _binpkg_mount_profile="${profile}"
        _binpkg_mount_pid=""
        _binpkg_refresh_pid=""
        _binpkg_refresh_job_id=""
        if [[ -s "${job_id_file}" ]]; then
            local job_id
            job_id="$(tr --delete '[:space:]' < "${job_id_file}")"
            force_remove "${job_id_file}"
            validate_non_negative_integer "${job_id}" \
                "rclone rc job ID" || return 1
            _binpkg_refresh_job_id="${job_id}"
        fi
        return 0
    fi

    force_remove "${rc_sock}"
    force_remove "${mount_log}"
    log_info "Mounting ${lowerdir}"
    s3_rclone mount --attr-timeout "24h" --buffer-size "64M" \
        --dir-cache-time "24h" --poll-interval "0" --rc \
        --rc-addr "unix://${rc_sock}" --rc-no-auth --read-only \
        --vfs-cache-max-age "24h" \
        --vfs-cache-mode "full" \
        --vfs-read-ahead "128M" \
        ":s3:${S3_BUCKET_NAME}/binpkgs/${repo_profile}" "${lowerdir}" \
        > "${mount_log}" 2>&1 &
    local mount_pid="${!}"

    local timeout="${_BINPKG_MOUNT_TIMEOUT_TICKS:-300}"
    local mount_exited=0
    while [[ "$(<"${proc_mounts}")" != *" ${lowerdir} "* ]]; do
        if ! kill -0 "${mount_pid}" 2> /dev/null; then
            mount_exited=1
            break
        fi
        if (( timeout <= 0 )); then
            break
        fi
        sleep 0.1
        ((timeout--))
    done
    if [[ "$(<"${proc_mounts}")" != *" ${lowerdir} "* ]]; then
        local mount_rc=0
        if (( mount_exited == 1 )); then
            wait "${mount_pid}" || mount_rc="${?}"
        else
            kill "${mount_pid}" 2> /dev/null || true
            wait "${mount_pid}" 2> /dev/null || true
        fi
        if [[ -s "${mount_log}" ]]; then
            log_warn "rclone mount output:"
            tail --lines=50 "${mount_log}" >&2 || true
        fi
        if (( mount_exited == 1 )); then
            log_error \
                "rclone mount exited prematurely (exit code ${mount_rc})"
        else
            log_error "Timed out waiting for rclone mount"
        fi
        return 1
    fi

    # Manually add rclone mount to the list of mounts to be unmounted later
    _active_binpkg_mounts+=("${lowerdir}")
    register_mount_array "_active_binpkg_mounts"
    _binpkg_mount_profile="${profile}"
    _binpkg_mount_pid="${mount_pid}"

    # Pre-load the FUSE directory cache asynchronously so Portage does not
    # stall listing S3 directories one by one.
    log_info "Pre-loading metadata for ${lowerdir}"
    rclone rc --no-output --unix-socket "${rc_sock}" "vfs/refresh" \
        "recursive=true" &
    _binpkg_refresh_pid="${!}"
}

_wait_for_binpkg_refresh_job() {
    local rc_sock="${1}"
    local job_id="${2}"
    local poll_interval="${_BINPKG_REFRESH_POLL_INTERVAL:-0.2}"
    local timeout_seconds="${BINPKG_REFRESH_TIMEOUT_SECONDS:-300}"
    validate_non_negative_integer "${timeout_seconds}" \
        "binary packages refresh timeout" || return 1
    local deadline=$(( SECONDS + timeout_seconds ))

    log_info "Waiting for pre-warmed binary packages refresh job ${job_id}"
    local status_json="" status_state=""
    while true; do
        if ! status_json="$(rclone rc --unix-socket "${rc_sock}" \
            "job/status" "jobid=${job_id}")"; then
            log_error \
                "Failed to query binary packages refresh job ${job_id}"
            return 1
        fi
        status_state="$(python3 -c '
import json, sys
data = json.load(sys.stdin)
if not data.get("finished"):
    print("running")
elif data.get("success"):
    print("ok")
else:
    print("error:" + str(data.get("error", "")))
' <<< "${status_json}")" || {
            log_error \
                "Invalid JSON from rclone job/status for job ${job_id}"
            return 1
        }
        case "${status_state}" in
            ok)
                return 0
                ;;
            running)
                if (( SECONDS >= deadline )); then
                    log_error \
                        "Timed out waiting for binary packages refresh" \
                        "job ${job_id} after ${timeout_seconds}s"
                    rclone rc --no-output --unix-socket "${rc_sock}" \
                        "job/stop" "jobid=${job_id}" > /dev/null 2>&1 || true
                    return 1
                fi
                sleep "${poll_interval}"
                ;;
            error:*)
                log_error \
                    "Binary packages refresh failed: ${status_state#error:}"
                return 1
                ;;
        esac
    done
}

finish_binary_packages_mount() {
    local target_root="${1}"

    local binpkgs_dir="${target_root}/var/cache/binpkgs"

    if [[ -n "${_binpkg_refresh_pid}" ]]; then
        local refresh_pid="${_binpkg_refresh_pid}"
        _binpkg_refresh_pid=""
        local poll_interval="${_BINPKG_REFRESH_POLL_INTERVAL:-0.2}"
        local timeout_seconds="${BINPKG_REFRESH_TIMEOUT_SECONDS:-300}"
        validate_non_negative_integer "${timeout_seconds}" \
            "binary packages refresh timeout" || return 1
        local deadline=$(( SECONDS + timeout_seconds ))
        while kill -0 "${refresh_pid}" 2> /dev/null; do
            local stat_line=""
            if { IFS= read -r stat_line < "/proc/${refresh_pid}/stat" \
                || [[ -n "${stat_line}" ]]; } 2> /dev/null; then
                local stat_after="${stat_line##*) }"
                if [[ "${stat_after:0:1}" == "Z" ]]; then
                    break
                fi
            else
                break
            fi
            if (( SECONDS >= deadline )); then
                log_error \
                    "Timed out waiting for binary packages refresh" \
                    "(PID ${refresh_pid}) after ${timeout_seconds}s"
                _terminate_background_worker "${refresh_pid}"
                return 1
            fi
            sleep "${poll_interval}"
        done
        if ! wait "${refresh_pid}"; then
            log_error "Failed to pre-load metadata for binary packages"
            return 1
        fi
    fi

    if [[ -n "${_binpkg_refresh_job_id}" ]]; then
        local job_id="${_binpkg_refresh_job_id}"
        _binpkg_refresh_job_id=""
        local refresh_host_dir
        refresh_host_dir="$(get_host_binpkgs_dir)"
        if [[ -z "${refresh_host_dir}" ]]; then
            log_error "Host binary package directory is not initialized"
            return 1
        fi
        _wait_for_binpkg_refresh_job \
            "${refresh_host_dir}/rc.sock" "${job_id}" || return 1
    fi

    log_info "Mounting binary packages for ${target_root}"
    chroot_create_directory "${target_root}" "${binpkgs_dir}" || return 1

    local host_binpkgs_base
    host_binpkgs_base="$(get_host_binpkgs_dir)"
    if [[ -z "${host_binpkgs_base}" ]]; then
        log_error "Host binary package directory is not initialized"
        return 1
    fi

    local lowerdir="${host_binpkgs_base}/lower"
    local upperdir="${host_binpkgs_base}/upper"
    local workdir="${host_binpkgs_base}/work"
    local mergeddir="${host_binpkgs_base}/merged"
    create_directory "${mergeddir}"

    managed_mount "_active_binpkg_mounts" --options \
        "lowerdir=${lowerdir},upperdir=${upperdir},workdir=${workdir}" \
        --types "overlay" "overlay" "${mergeddir}" || return 1
    chroot_managed_mount "${target_root}" "_active_binpkg_chroot_mounts" \
        --bind "${mergeddir}" "${binpkgs_dir}"
}

cancel_binary_packages_mount() {
    if [[ -n "${_binpkg_refresh_pid}" ]]; then
        local refresh_pid="${_binpkg_refresh_pid}"
        _binpkg_refresh_pid=""
        _terminate_background_worker "${refresh_pid}"
    fi
    if [[ -n "${_binpkg_refresh_job_id}" ]]; then
        local job_id="${_binpkg_refresh_job_id}"
        _binpkg_refresh_job_id=""
        local host_binpkgs_base
        host_binpkgs_base="$(get_host_binpkgs_dir)"
        if [[ -n "${host_binpkgs_base}" \
            && -S "${host_binpkgs_base}/rc.sock" ]]; then
            rclone rc --no-output \
                --unix-socket "${host_binpkgs_base}/rc.sock" \
                "job/stop" "jobid=${job_id}" > /dev/null 2>&1 || true
        fi
    fi
}

# Mounts the remote S3 binary package directory read-only via rclone and layers
# a writable local OverlayFS on /var/cache/binpkgs so Portage can read existing
# binpkgs on demand and write new/updated packages locally before syncing back.
mount_binary_packages() {
    local target_root="${1}"
    local profile="${2}"

    start_binary_packages_mount "${profile}" || return 1
    finish_binary_packages_mount "${target_root}"
}

cancel_binary_packages_upload() {
    if [[ -n "${_binpkg_upload_pid}" ]]; then
        local upload_pid="${_binpkg_upload_pid}"
        _binpkg_upload_pid=""
        _terminate_background_worker "${upload_pid}"
    fi
}

unmount_binary_packages_chroot() {
    log_info "Unmounting chroot binary packages bind mount"
    managed_unmount_all "_active_binpkg_chroot_mounts"
}

unmount_binary_packages() {
    cancel_binary_packages_mount
    cancel_binary_packages_upload
    log_info "Unmounting binary packages"
    local rc=0
    managed_unmount_all "_active_binpkg_chroot_mounts" || rc="${?}"
    managed_unmount_all "_active_binpkg_mounts" || rc="${?}"
    if (( ${#_active_binpkg_mounts[@]} == 0 )); then
        _binpkg_mount_profile=""
        _binpkg_mount_pid=""
    elif [[ -n "${_binpkg_mount_pid}" ]]; then
        _terminate_binpkg_mount_process
        if managed_unmount_all "_active_binpkg_mounts"; then
            _binpkg_mount_profile=""
        fi
    fi
    cleanup_binary_packages_dir || rc="${?}"
    return "${rc}"
}

# Inspects the OverlayFS upperdir for whiteout character devices (0,0), opaque
# directories (trusted.overlay.opaque / user.overlay.opaque), and regular files
# so upload_mounted_binary_packages can choose between skipping, delta copying,
# targeted delta deletion, or falling back to a full merged sync.
_inspect_binpkg_upperdir() {
    local upperdir="${1}"
    local lowerdir="${2:-}"
    local upload_list="${3:-}"
    local delete_list="${4:-}"
    python3 - "${upperdir}" "${lowerdir}" "${upload_list}" \
        "${delete_list}" <<'EOF'
import os
import stat
import sys

upperdir = os.path.normpath(sys.argv[1])
lowerdir = os.path.normpath(sys.argv[2]) if sys.argv[2] else ""
upload_list_path = sys.argv[3]
delete_list_path = sys.argv[4]

if not os.path.isdir(upperdir):
    print("empty")
    sys.exit(0)

has_packages = False
has_whiteouts = False
upload_paths = []
delete_paths = []
opaque_dirs = set()
opaque_lower_paths = []
opaque_attrs = ("trusted.overlay.opaque", "user.overlay.opaque")
has_lowerdir = bool(lowerdir) and os.path.isdir(lowerdir)


def fallback_sync():
    print("sync")
    sys.exit(0)


def is_opaque(path):
    for attr in opaque_attrs:
        try:
            if os.getxattr(path, attr, follow_symlinks=False) == b"y":
                return True
        except OSError:
            pass
    return False


def is_whiteout(st):
    return (
        stat.S_ISCHR(st.st_mode)
        and os.major(st.st_rdev) == 0
        and os.minor(st.st_rdev) == 0
    )


def is_unsafe_path(relpath):
    return "\n" in relpath or "\r" in relpath


def raise_oserror(err):
    raise err


def collect_lower_tree(lower_entry, out_paths):
    try:
        for ldirpath, ldirnames, lfilenames in os.walk(
            lower_entry, followlinks=False, onerror=raise_oserror
        ):
            for lname in ldirnames:
                lentry = os.path.join(ldirpath, lname)
                try:
                    lst = os.lstat(lentry)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(lst.st_mode):
                    lrel = os.path.relpath(lentry, lowerdir)
                    if is_unsafe_path(lrel):
                        fallback_sync()
                    out_paths.append(lrel)
            for lname in lfilenames:
                lentry = os.path.join(ldirpath, lname)
                lrel = os.path.relpath(lentry, lowerdir)
                if is_unsafe_path(lrel):
                    fallback_sync()
                out_paths.append(lrel)
    except OSError:
        fallback_sync()


def has_opaque_ancestor(dirpath):
    if dirpath == upperdir:
        return False
    parent = os.path.dirname(dirpath)
    while True:
        if parent in opaque_dirs:
            return True
        if parent == upperdir:
            return False
        parent = os.path.dirname(parent)


def record_opaque_dir(dirpath):
    if not has_lowerdir:
        fallback_sync()
    if has_opaque_ancestor(dirpath):
        return
    opaque_dirs.add(dirpath)
    if dirpath == upperdir:
        collect_lower_tree(lowerdir, opaque_lower_paths)
        return
    relpath = os.path.relpath(dirpath, upperdir)
    if is_unsafe_path(relpath):
        fallback_sync()
    lower_entry = os.path.join(lowerdir, relpath)
    try:
        lower_st = os.lstat(lower_entry)
    except FileNotFoundError:
        return
    except OSError:
        fallback_sync()
    if stat.S_ISDIR(lower_st.st_mode):
        collect_lower_tree(lower_entry, opaque_lower_paths)
    else:
        opaque_lower_paths.append(relpath)


def record_whiteout(relpath):
    global has_whiteouts
    has_whiteouts = True
    if has_lowerdir:
        lower_entry = os.path.join(lowerdir, relpath)
        try:
            lower_st = os.lstat(lower_entry)
        except FileNotFoundError:
            delete_paths.append(relpath)
            return
        except OSError:
            fallback_sync()
        if stat.S_ISDIR(lower_st.st_mode):
            collect_lower_tree(lower_entry, delete_paths)
            return
    delete_paths.append(relpath)


for dirpath, dirnames, filenames in os.walk(upperdir, followlinks=False):
    if is_opaque(dirpath):
        record_opaque_dir(dirpath)
    kept_dirnames = []
    for name in dirnames:
        entry = os.path.join(dirpath, name)
        try:
            st = os.lstat(entry)
        except FileNotFoundError:
            continue
        relpath = os.path.relpath(entry, upperdir)
        if is_unsafe_path(relpath):
            fallback_sync()
        if is_whiteout(st):
            record_whiteout(relpath)
            continue
        if stat.S_ISLNK(st.st_mode):
            if dirpath == upperdir and name == "Packages":
                has_packages = True
            else:
                upload_paths.append(relpath)
        kept_dirnames.append(name)
    dirnames[:] = kept_dirnames
    for name in filenames:
        entry = os.path.join(dirpath, name)
        try:
            st = os.lstat(entry)
        except FileNotFoundError:
            continue
        relpath = os.path.relpath(entry, upperdir)
        if is_unsafe_path(relpath):
            fallback_sync()
        if is_whiteout(st):
            record_whiteout(relpath)
        elif dirpath == upperdir and name == "Packages":
            has_packages = True
        else:
            upload_paths.append(relpath)

if opaque_lower_paths:
    surviving_paths = set(upload_paths)
    if has_packages:
        surviving_paths.add("Packages")
    for path in opaque_lower_paths:
        if path not in surviving_paths:
            delete_paths.append(path)

if upload_list_path:
    with open(upload_list_path, "w", encoding="utf-8") as fh:
        for path in sorted(set(upload_paths)):
            fh.write(f"{path}\n")

if delete_list_path:
    with open(delete_list_path, "w", encoding="utf-8") as fh:
        for path in sorted(set(delete_paths)):
            fh.write(f"{path}\n")

if delete_paths or has_whiteouts:
    print("delta_delete")
elif upload_paths and has_packages:
    print("copy_both")
elif upload_paths:
    print("copy_files_only")
elif has_packages:
    print("copy_packages_only")
else:
    print("empty")
EOF
}

upload_mounted_binary_packages() {
    local target_root="${1}"
    local profile="${2}"
    local host_binpkgs_base=""
    host_binpkgs_base="$(get_host_binpkgs_dir)"
    local upperdir="${3:-${host_binpkgs_base:+${host_binpkgs_base}/upper}}"
    local lowerdir="${4:-${host_binpkgs_base:+${host_binpkgs_base}/lower}}"
    local mergeddir="${5:-${host_binpkgs_base:+${host_binpkgs_base}/merged}}"

    local parsed_profile repo repo_profile
    parsed_profile="$(parse_profile "${profile}")" || return 1
    IFS=" " read -r repo repo_profile <<< "${parsed_profile}"
    validate_relative_path "${repo_profile}" "profile path" || return 1

    local remote=":s3:${S3_BUCKET_NAME}/binpkgs/${repo_profile}"

    local upload_list delete_list
    upload_list="$(mktemp)"
    delete_list="$(mktemp)"

    local upload_mode
    if ! upload_mode="$(_inspect_binpkg_upperdir "${upperdir}" "${lowerdir}" \
        "${upload_list}" "${delete_list}")"; then
        force_remove "${upload_list}"
        force_remove "${delete_list}"
        return 1
    fi

    local exit_code=0
    case "${upload_mode}" in
        empty)
            log_info "No binary package changes in ${upperdir};" \
                "skipping upload"
            ;;
        sync)
            if [[ -z "${mergeddir}" || ! -d "${mergeddir}" ]]; then
                log_error \
                    "Host merged binpkg directory missing: ${mergeddir}"
                exit_code=1
            else
                log_info "Opaque directories or unsafe paths detected in" \
                    "${upperdir}; syncing ${mergeddir}"
                # Sync the host merged OverlayFS mount so newly built packages
                # are uploaded and any packages removed or replaced in the
                # upper layer are pruned on S3.
                s3_rclone sync --fast-list "${mergeddir}" "${remote}" \
                    || exit_code="${?}"
            fi
            ;;
        delta_delete)
            log_info "Applying delta binary package changes from ${upperdir}"
            # Upload binary package archives before the Packages index, then
            # delete obsolete objects so clients never read broken entries.
            if [[ -s "${upload_list}" ]]; then
                s3_rclone copy --files-from-raw "${upload_list}" \
                    --no-check-dest --no-traverse "${upperdir}" "${remote}" \
                    || exit_code="${?}"
            fi
            if (( exit_code == 0 )) && [[ -f "${upperdir}/Packages" ]] \
                && ! grep --fixed-strings --line-regexp --quiet \
                "Packages" "${delete_list}"; then
                s3_rclone copy --no-check-dest --no-traverse \
                    "${upperdir}/Packages" "${remote}" || exit_code="${?}"
            fi
            if (( exit_code == 0 )) && [[ -s "${delete_list}" ]]; then
                s3_rclone delete --files-from-raw "${delete_list}" \
                    --no-traverse "${remote}" || exit_code="${?}"
            fi
            ;;
        copy_both)
            log_info "Uploading changed binary packages from ${upperdir}"
            # Upload binary package archives before the Packages index so an
            # interrupted upload does not publish broken index entries.
            s3_rclone copy --exclude "/Packages" --no-check-dest \
                --no-traverse "${upperdir}" "${remote}" || exit_code="${?}"
            if (( exit_code == 0 )); then
                s3_rclone copy --no-check-dest --no-traverse \
                    "${upperdir}/Packages" "${remote}" || exit_code="${?}"
            fi
            ;;
        copy_files_only)
            log_info "Uploading changed binary packages from ${upperdir}"
            s3_rclone copy --no-check-dest --no-traverse \
                "${upperdir}" "${remote}" || exit_code="${?}"
            ;;
        copy_packages_only)
            log_info "Uploading updated Packages index from ${upperdir}"
            s3_rclone copy --no-check-dest --no-traverse \
                "${upperdir}/Packages" "${remote}" || exit_code="${?}"
            ;;
        *)
            log_error "Unexpected binpkg upload mode: ${upload_mode}"
            exit_code=1
            ;;
    esac

    force_remove "${upload_list}"
    force_remove "${delete_list}"
    return "${exit_code}"
}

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
    local m_dev m_point m_rest
    while IFS=" " read -r m_dev m_point m_rest; do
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

chroot_run_criu() {
    local -a extra_env=()
    while (( $# > 0 )); do
        case "${1}" in
            --env)
                if (( $# < 2 )); then
                    log_error \
                        "chroot_run_criu: --env requires a KEY=VALUE argument"
                    return 1
                fi
                _validate_chroot_env_entry "${2}" || return 1
                extra_env+=("${2}")
                shift 2
                ;;
            --)
                shift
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
    local criu_sitecustomize="${criu_py_dir}/sitecustomize.py"

    local criu_tunables
    criu_tunables="$(get_criu_glibc_tunables)"
    local tunables_export=""
    if [[ -n "${criu_tunables}" ]]; then
        local quoted_tunables=""
        printf -v quoted_tunables '%q' "${criu_tunables}"
        tunables_export="export GLIBC_TUNABLES=${quoted_tunables}
export PYTHONPATH=\"${criu_py_rel}\""
    fi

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

    local -a ext_dump_args=()
    local -a ext_restore_args=()
    collect_criu_ext_mount_maps "${real_target_root}" \
        ext_dump_args ext_restore_args

    local timeout_secs=0
    if [[ -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ]]; then
        timeout_secs="$(parse_duration_seconds "${CHROOT_TIMEOUT}")"
    fi

    local ns_init_pid=""
    local unshare_pid=""

    validate_chroot_path "${real_target_root}" \
        "${real_target_root}/var/tmp" || return 1
    validate_chroot_path "${real_target_root}" "${log_file}" || return 1
    validate_chroot_path "${real_target_root}" "${cmd_file}" || return 1
    validate_chroot_path "${real_target_root}" "${criu_py_dir}" || return 1

    if [[ "${CHROOT_CRIU_RESUME:-0}" == "1" ]]; then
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
            "${ext_restore_args[@]}"; then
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
        ns_init_pid="$(<"${pidfile}")"
        log_info "Restored CRIU process tree (PID ${ns_init_pid})"
    else
        force_remove "${criu_dir}"
        rm --force "${exit_file}" "${log_file}"
        chroot_remove "${real_target_root}" "${criu_py_dir}" || return 1
        chroot_create_empty_file "${real_target_root}" "${log_file}" || return 1

        if [[ -n "${criu_tunables}" ]]; then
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

        local -a criu_env=(
            "HOME=/root"
            "PATH=${_CHROOT_DEFAULT_PATH}"
            "TERM=dumb"
        )
        if [[ -n "${criu_tunables}" ]]; then
            criu_env+=("GLIBC_TUNABLES=${criu_tunables}")
        fi
        if (( ${#extra_env[@]} > 0 )); then
            criu_env+=("${extra_env[@]}")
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
        unshare_pid="${!}"

        local attempt
        for (( attempt=0; attempt<100; attempt++ )); do
            ns_init_pid="$(awk '{print $1; exit}' \
                "/proc/${unshare_pid}/task/${unshare_pid}/children" \
                2> /dev/null || true)"
            if [[ -n "${ns_init_pid}" ]] && \
                is_chroot_process "/proc/${ns_init_pid}" \
                    "${real_target_root}"; then
                break
            fi
            if ! kill -0 "${unshare_pid}" 2> /dev/null; then
                break
            fi
            sleep 0.05
        done

        if [[ -z "${ns_init_pid}" ]] && \
            ! _is_safe_chroot_file "${real_target_root}" "${exit_file}"; then
            wait "${unshare_pid}" 2> /dev/null || true
            log_error "Failed to start CRIU namespace for ${real_target_root}"
            return 1
        fi
    fi

    local tail_start_arg="--lines=+1"
    if _is_safe_chroot_file "${criu_dir}" \
        "${criu_dir}/restore.log"; then
        tail_start_arg="--lines=0"
    fi
    local tail_pid=""
    if _is_safe_chroot_file "${real_target_root}" "${log_file}"; then
        tail --follow=descriptor "${tail_start_arg}" "${log_file}" \
            2> /dev/null &
        tail_pid="${!}"
    elif [[ -e "${log_file}" || -L "${log_file}" ]]; then
        log_warn "Skipping unsafe chroot file: ${log_file}"
    fi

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

        if kill -0 "${ns_init_pid}" 2> /dev/null; then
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
                "${ext_dump_args[@]}"; then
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
        fi
        log_info "Chroot process finished while waiting for CRIU safe point"
    fi

    if [[ -n "${unshare_pid}" ]]; then
        wait "${unshare_pid}" 2> /dev/null || true
    fi
    sleep 0.2
    if [[ -n "${tail_pid}" ]]; then
        kill "${tail_pid}" 2> /dev/null || true
        wait "${tail_pid}" 2> /dev/null || true
    fi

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

# === Stage Build Lifecycle ===

init_build_parallelism() {
    local no_jobs="${1:-0}"

    cpus="$(nproc)"
    emerge_jobs="${cpus}"
    if (( no_jobs == 1 )); then
        emerge_jobs=1
    fi
    make_jobs="${cpus}"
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
    if [[ -n "${timeout}" || "${resume}" == "1" || \
        ( -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ) || \
        ( -v CRIU_DIR && -n "${CRIU_DIR}" ) ]]; then
        required_commands+=("criu")
    fi
    check_required_commands

    readonly STAGE_DIR="${BUILD_DIR}/stage"
    prepare_stage_environment "${STAGE_DIR}" "${profile}" \
        "${resume}" "${resume_id}"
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
            --portage-conf)
                if (( $# < 2 )); then
                    log_error \
                        "prepare_chroot_environment: --portage-conf needs arg"
                    return 1
                fi
                portage_conf="${2}"
                shift 2
                ;;
            --secureboot-keys)
                install_secureboot=1
                shift
                ;;
            --seed-arch)
                if (( $# < 2 )); then
                    log_error \
                        "prepare_chroot_environment: --seed-arch needs arg"
                    return 1
                fi
                seed_arch="${2}"
                shift 2
                ;;
            --seed-name)
                if (( $# < 2 )); then
                    log_error \
                        "prepare_chroot_environment: --seed-name needs arg"
                    return 1
                fi
                seed_name="${2}"
                shift 2
                ;;
            --stage-profile)
                if (( $# < 2 )); then
                    log_error \
                        "prepare_chroot_environment: --stage-profile needs arg"
                    return 1
                fi
                stage_profile="${2}"
                shift 2
                ;;
            --stage-type)
                if (( $# < 2 )); then
                    log_error \
                        "prepare_chroot_environment: --stage-type needs arg"
                    return 1
                fi
                stage_type="${2}"
                shift 2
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

    load_ebuild_repositories

    if (( mount_binpkgs == 1 )); then
        start_binary_packages_mount "${profile}" || return 1
    fi

    start_ebuild_repositories_download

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
        cancel_ebuild_repositories_download
        cancel_binary_packages_mount
        return "${stage_rc}"
    fi

    if ! finish_ebuild_repositories_download; then
        cancel_binary_packages_mount
        return 1
    fi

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
            exit 1
        fi
        validate_path_segment "${resume_id}" "resume ID" || return 1
        if [[ ! -d "${criu_dir}" || -L "${criu_dir}" ]]; then
            log_error "CRIU checkpoint not found in ${criu_dir}"
            exit 1
        fi
        log_info "Resuming on mounted filesystem for ${profile}"

        start_binary_packages_mount "${profile}" || return 1

        if ! mount_repos "${stage_dir}"; then
            cancel_binary_packages_mount
            return 1
        fi
        if ! install_portage_gpg_key "${stage_dir}"; then
            cancel_binary_packages_mount
            return 1
        fi
        if ! install_secureboot_keys "${stage_dir}"; then
            cancel_binary_packages_mount
            return 1
        fi
        finish_binary_packages_mount "${stage_dir}"
    else
        force_remove "${criu_dir}"
        prepare_chroot_environment \
            --gpg-key \
            --portage-conf "stage3" \
            --secureboot-keys \
            "${stage_dir}" "${profile}"
    fi
}

handle_build_timeout() {
    local stage_dir="${1}"
    local profile="${2}"
    local timeout="${3}"
    local resume_id="${4}"
    local no_resume_save="${5:-0}"

    log_warn "Build timed out after ${timeout}"
    unmount_binary_packages_chroot
    unmount_repos

    if [[ -n "${resume_id}" ]] && (( no_resume_save == 0 )); then
        local publish_rc=0
        local upload_rc=0
        (
            trap '_cleanup_background_worker' EXIT
            trap 'exit 143' INT TERM
            upload_mounted_binary_packages "${stage_dir}" "${profile}"
        ) &
        _binpkg_upload_pid="${!}"

        publish_resume_stage "${stage_dir}" "${profile}" "${resume_id}" \
            "stage3" || publish_rc="${?}"

        if (( publish_rc != 0 )); then
            log_error \
                "Resume stage publish failed; cancelling binary package upload"
            cancel_binary_packages_upload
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
                exit "${publish_rc}"
            fi
            exit "${upload_rc}"
        fi

        unmount_binary_packages
        exit 0
    fi

    if (( no_resume_save == 1 )); then
        log_error "Final attempt timed out; skipping resume snapshot upload"
        if [[ -n "${resume_id}" ]]; then
            if ! clear_resume_stage "${profile}" "${resume_id}" "stage3"; then
                log_warn "Failed to clear stage3 resume snapshot for" \
                    "${profile} (${resume_id}); continuing timeout cleanup"
            fi
        fi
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
    unmount_binary_packages
    exit 124
}

handle_build_failure() {
    local stage_dir="${1}"
    local profile="${2}"
    local resume_id="${3}"
    local exit_code="${4}"

    log_warn "Build failed with exit code ${exit_code};" \
        "uploading built packages"
    if [[ -n "${resume_id}" ]]; then
        if ! clear_resume_stage "${profile}" "${resume_id}" "stage3"; then
            log_warn "Failed to clear stage3 resume snapshot for" \
                "${profile} (${resume_id}); continuing failure cleanup"
        fi
    fi
    if ! upload_mounted_binary_packages "${stage_dir}" "${profile}"; then
        log_warn "Failed to upload built binary packages after build failure"
    fi
    if ! unmount_binary_packages; then
        log_warn "Failed to unmount binary packages after build failure"
    fi
    if ! unmount_repos; then
        log_warn "Failed to unmount ebuild repositories after build failure"
    fi
    if ! unmount_signing_keys; then
        log_warn "Failed to unmount signing keys after build failure"
    fi
    if ! remove_portage_configuration "${stage_dir}"; then
        log_warn "Failed to remove Portage configuration after build failure"
    fi
    if ! upload_portage_failure_logs "${exit_code}"; then
        log_warn "Failed to upload Portage failure logs"
    fi
    if ! force_remove "${stage_dir}"; then
        log_warn "Failed to remove stage directory ${stage_dir}"
    fi
    local criu_dir=""
    if criu_dir="$(get_criu_dir "${stage_dir}")"; then
        if ! force_remove "${criu_dir}"; then
            log_warn "Failed to remove CRIU directory ${criu_dir}"
        fi
    else
        log_warn "Failed to resolve CRIU directory for ${stage_dir}"
    fi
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

    local publish_rc=0
    local upload_rc=0
    if [[ -n "${publish_stage}" ]]; then
        (
            trap '_cleanup_background_worker' EXIT
            trap 'exit 143' INT TERM
            upload_mounted_binary_packages "${stage_dir}" "${profile}"
        ) &
        _binpkg_upload_pid="${!}"

        publish_stage_archive "${stage_dir}" "${profile}" "${publish_stage}" \
            || publish_rc="${?}"

        if (( publish_rc != 0 )); then
            log_error \
                "Stage archive publish failed; cancelling binary package upload"
            cancel_binary_packages_upload
        else
            local upload_pid="${_binpkg_upload_pid}"
            _binpkg_upload_pid=""
            wait "${upload_pid}" || upload_rc="${?}"
            if (( upload_rc != 0 )); then
                log_error "Background binary package upload failed"
            fi
        fi
    else
        upload_mounted_binary_packages "${stage_dir}" "${profile}" \
            || upload_rc="${?}"
    fi

    if (( publish_rc != 0 || upload_rc != 0 )); then
        unmount_binary_packages || true
        if (( publish_rc != 0 )); then
            return "${publish_rc}"
        fi
        return "${upload_rc}"
    fi

    unmount_binary_packages

    local clear_pid=""
    if [[ -n "${resume_id}" ]]; then
        (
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
        wait "${clear_pid}"
    elif (( remove_rc != 0 )); then
        return "${remove_rc}"
    fi
}
