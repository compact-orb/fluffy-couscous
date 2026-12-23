# === File and Directory Helpers ===

create_directory() {
    if [[ -d "${1}" ]]; then
        return
    fi
    log_debug "Creating ${1}"
    mkdir --parents "${1}"
}

create_nocow_directory() {
    create_directory "${1}" || return 1
    if [[ -z "$(find "${1}" -mindepth 1 -maxdepth 1 -print -quit \
        2> /dev/null)" ]]; then
        chattr +C "${1}" 2> /dev/null || true
    fi
}

remove_file() {
    log_debug "Removing ${1}"
    rm "${1}"
}

remove_directory() {
    log_debug "Removing directory ${1}"
    rmdir "${1}"
}

force_remove() {
    log_debug "Force removing ${1}"
    rm --force --recursive "${1}"
}

recursive_copy() {
    log_debug "Recursively copying ${1} to ${2}"
    cp --no-dereference --recursive --remove-destination "${1}" "${2}"
}

create_file() {
    log_debug "Creating file ${1}"
    printf "%s\n" "${2}" > "${1}"
}

create_symbolic_link() {
    log_debug "Creating symbolic link from ${1} to ${2}"
    ln --force --no-dereference --symbolic "${1}" "${2}"
}

_resolve_chroot_root() {
    local _rcr_root="${1:-}"
    local _rcr_path="${2:-}"
    local -n _rcr_out="${3}"

    if [[ "${_rcr_root}" == *[$'\n\r']* || \
        "${_rcr_path}" == *[$'\n\r']* ]]; then
        log_error "Refusing chroot path with newline or carriage return"
        return 1
    fi

    if [[ -z "${_rcr_root}" || ! -d "${_rcr_root}" ]]; then
        log_error "Invalid chroot target root: ${_rcr_root:-<empty>}"
        return 1
    fi

    local _rcr_real
    _rcr_real="$(realpath --canonicalize-existing -- "${_rcr_root}" \
        2> /dev/null)" || {
        log_error "Failed to resolve chroot target root: ${_rcr_root}"
        return 1
    }
    _rcr_real="${_rcr_real%/}"
    if [[ -z "${_rcr_real}" ]]; then
        log_error "Refusing filesystem root '/' as chroot target root"
        return 1
    fi

    _rcr_out="${_rcr_real}"
}

_parse_chroot_segments() {
    local _pcs_root="${1}"
    local _pcs_real_root="${2}"
    local _pcs_path="${3}"
    # shellcheck disable=SC2178 # Nameref targets caller array variable.
    local -n _pcs_out="${4}"

    local _pcs_root_clean="${_pcs_root%/}"
    local _pcs_path_clean="${_pcs_path%/}"
    local _pcs_rel=""
    if [[ "${_pcs_path_clean}" == "${_pcs_root_clean}/"* ]]; then
        _pcs_rel="${_pcs_path_clean#"${_pcs_root_clean}/"}"
    elif [[ "${_pcs_path_clean}" == "${_pcs_real_root}/"* ]]; then
        _pcs_rel="${_pcs_path_clean#"${_pcs_real_root}/"}"
    else
        log_error "Path '${_pcs_path}' is outside '${_pcs_root}'"
        return 1
    fi

    _pcs_out=()
    local _pcs_rem="${_pcs_rel}"
    local _pcs_part
    while [[ -n "${_pcs_rem}" ]]; do
        if [[ "${_pcs_rem}" == */* ]]; then
            _pcs_part="${_pcs_rem%%/*}"
            _pcs_rem="${_pcs_rem#*/}"
        else
            _pcs_part="${_pcs_rem}"
            _pcs_rem=""
        fi
        if [[ -z "${_pcs_part}" ]]; then
            continue
        fi
        if [[ "${_pcs_part}" == "." || "${_pcs_part}" == ".." ]]; then
            log_error \
                "Unsafe path component '${_pcs_part}' in '${_pcs_path}'"
            return 1
        fi
        _pcs_out+=("${_pcs_part}")
    done

    if (( ${#_pcs_out[@]} == 0 )); then
        log_error "Empty relative chroot path: ${_pcs_path}"
        return 1
    fi
}

_validate_chroot_segments() {
    local _vcs_real_root="${1}"
    local _vcs_display="${2}"
    local -n _vcs_out_cur="${3}"
    shift 3

    local _vcs_cur="${_vcs_real_root}"
    local _vcs_part
    for _vcs_part in "${@}"; do
        _vcs_cur="${_vcs_cur}/${_vcs_part}"
        if [[ -L "${_vcs_cur}" ]]; then
            log_error "Refusing to follow symlink inside chroot: ${_vcs_cur}"
            return 1
        fi
    done

    local _vcs_resolved
    _vcs_resolved="$(realpath --canonicalize-missing -- "${_vcs_cur}" \
        2> /dev/null)" || {
        log_error "Failed to canonicalize chroot path: ${_vcs_display}"
        return 1
    }
    if [[ "${_vcs_resolved}" != "${_vcs_real_root}/"* ]]; then
        log_error \
            "Path '${_vcs_display}' resolves outside '${_vcs_real_root}'"
        return 1
    fi

    _vcs_out_cur="${_vcs_cur}"
}

_validate_chroot_path_parts() {
    local _vcpp_root="${1:-}"
    local _vcpp_path="${2:-}"
    local -n _vcpp_out_root="${3}"
    # shellcheck disable=SC2178 # Nameref targets caller array variable.
    local -n _vcpp_out_parts="${4}"

    local _vcpp_real_root=""
    _resolve_chroot_root "${_vcpp_root}" "${_vcpp_path}" _vcpp_real_root \
        || return 1

    local -a _vcpp_parts=()
    _parse_chroot_segments "${_vcpp_root}" "${_vcpp_real_root}" \
        "${_vcpp_path}" _vcpp_parts || return 1

    local _vcpp_cur=""
    _validate_chroot_segments "${_vcpp_real_root}" "${_vcpp_path}" \
        _vcpp_cur "${_vcpp_parts[@]}" || return 1

    local _vcpp_resolved_target
    _vcpp_resolved_target="$(realpath --canonicalize-missing -- \
        "${_vcpp_path}" 2> /dev/null)" || {
        log_error "Failed to canonicalize chroot path: ${_vcpp_path}"
        return 1
    }
    if [[ "${_vcpp_resolved_target}" != "${_vcpp_real_root}/"* ]]; then
        log_error \
            "Path '${_vcpp_path}' resolves outside '${_vcpp_real_root}'"
        return 1
    fi

    _vcpp_out_root="${_vcpp_real_root}"
    _vcpp_out_parts=("${_vcpp_parts[@]}")
}

validate_chroot_path() {
    local target_root="${1:-}"
    local target_path="${2:-}"
    local real_root=""
    local -a parts=()

    _validate_chroot_path_parts "${target_root}" "${target_path}" \
        real_root parts
}

validate_chroot_read_path() {
    local target_root="${1:-}"
    local target_path="${2:-}"
    local real_root=""

    _resolve_chroot_root "${target_root}" "${target_path}" real_root \
        || return 1

    local real_path
    real_path="$(realpath --canonicalize-existing -- "${target_path}" \
        2> /dev/null)" || {
        log_error "Chroot read path not found: ${target_path}"
        return 1
    }
    if [[ "${real_path}" != "${real_root}/"* ]]; then
        log_error "Chroot read path '${target_path}' escapes '${real_root}'"
        return 1
    fi
}

chroot_validate_tree() {
    local target_root="${1}"
    local tree_path="${2}"
    local real_root=""
    local -a parts=()

    _validate_chroot_path_parts "${target_root}" "${tree_path}" \
        real_root parts || return 1
    if [[ ! -d "${tree_path}" ]]; then
        log_error "Chroot tree path is not a directory: ${tree_path}"
        return 1
    fi

    local link resolved find_fd find_pid
    exec {find_fd}< <(find "${tree_path}" -type l -print0)
    find_pid="${!}"
    while IFS= read -r -d '' link <&"${find_fd}"; do
        resolved="$(realpath --canonicalize-missing -- "${link}" \
            2> /dev/null)" || {
            log_error "Failed to resolve symlink inside chroot: ${link}"
            exec {find_fd}<&-
            wait "${find_pid}" || true
            return 1
        }
        if [[ "${resolved}" != "${real_root}" && \
            "${resolved}" != "${real_root}/"* ]]; then
            log_error "Refusing symlink escaping chroot: ${link}"
            exec {find_fd}<&-
            wait "${find_pid}" || true
            return 1
        fi
    done
    exec {find_fd}<&-
    wait "${find_pid}" || return 1
}

chroot_create_directory() {
    local target_root="${1:-}"
    local dir_path="${2:-}"
    local real_root=""
    local -a parts=()

    _validate_chroot_path_parts "${target_root}" "${dir_path}" \
        real_root parts || return 1

    local cur="${real_root}"
    local part
    for part in "${parts[@]}"; do
        cur="${cur}/${part}"
        if [[ -L "${cur}" ]]; then
            log_error "Refusing to follow symlink inside chroot: ${cur}"
            return 1
        fi
        if [[ -d "${cur}" ]]; then
            continue
        fi
        if [[ -e "${cur}" ]]; then
            log_error "Chroot path exists and is not a directory: ${cur}"
            return 1
        fi
        log_debug "Creating ${cur}"
        mkdir "${cur}" || return 1
    done
}

chroot_create_nocow_directory() {
    local target_root="${1}"
    local dir_path="${2}"

    chroot_create_directory "${target_root}" "${dir_path}" || return 1
    if [[ -z "$(find "${dir_path}" -mindepth 1 -maxdepth 1 -print -quit \
        2> /dev/null)" ]]; then
        chattr +C "${dir_path}" 2> /dev/null || true
    fi
}

chroot_chmod() {
    local target_root="${1}"
    local mode="${2}"
    local target_path="${3}"

    validate_chroot_path "${target_root}" "${target_path}" || return 1
    if [[ ! -e "${target_path}" || -L "${target_path}" ]]; then
        log_error "Refusing to chmod missing or symlink path: ${target_path}"
        return 1
    fi
    chmod "${mode}" "${target_path}"
}

_chroot_write_atomic_file() {
    local target_root="${1}"
    local file_path="${2}"
    local mode="${3}"
    local write_kind="${4}"
    local payload="${5:-}"

    validate_chroot_path "${target_root}" "${file_path}" || return 1
    if [[ "${write_kind}" == "append" ]]; then
        if [[ ! -f "${file_path}" || -L "${file_path}" ]]; then
            log_error \
                "Refusing to append to non-regular chroot file: ${file_path}"
            return 1
        fi
    fi

    local parent_dir
    parent_dir="$(dirname "${file_path}")" || return 1
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi

    if [[ "${write_kind}" != "append" && -d "${file_path}" ]]; then
        log_error "Refusing to overwrite directory with file: ${file_path}"
        return 1
    fi

    if [[ "${write_kind}" == "append" && -z "${mode}" ]]; then
        mode="$(stat --format="%a" "${file_path}")" || return 1
    fi

    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    register_temp_path "${tmp_file}"

    local write_ok=1
    case "${write_kind}" in
        empty)
            ;;
        content)
            printf "%s\n" "${payload}" > "${tmp_file}" || write_ok=0
            ;;
        copy)
            cp --dereference "${payload}" "${tmp_file}" || write_ok=0
            ;;
        append)
            if ! cat -- "${file_path}" > "${tmp_file}" || \
                ! printf "%s\n" "${payload}" >> "${tmp_file}"; then
                write_ok=0
            fi
            ;;
        *)
            log_error "Unknown chroot atomic write mode: ${write_kind}"
            write_ok=0
            ;;
    esac

    if (( write_ok == 0 )) || \
        ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${file_path}"; then
        rm --force "${tmp_file}" || true
        unregister_temp_path "${tmp_file}"
        return 1
    fi
    unregister_temp_path "${tmp_file}"
}

chroot_create_empty_file() {
    local target_root="${1}"
    local file_path="${2}"
    local mode="${3:-0644}"

    log_debug "Creating empty file ${file_path}"
    _chroot_write_atomic_file "${target_root}" "${file_path}" "${mode}" "empty"
}

chroot_create_file() {
    local target_root="${1}"
    local file_path="${2}"
    local content="${3}"
    local mode="${4:-0644}"

    log_debug "Creating file ${file_path}"
    _chroot_write_atomic_file "${target_root}" "${file_path}" "${mode}" \
        "content" "${content}"
}

chroot_install_file() {
    local target_root="${1}"
    local src_file="${2}"
    local dst_path="${3}"
    local mode="${4:-0644}"

    log_debug "Installing ${src_file} to ${dst_path}"
    _chroot_write_atomic_file "${target_root}" "${dst_path}" "${mode}" \
        "copy" "${src_file}"
}

chroot_append_file() {
    local target_root="${1}"
    local file_path="${2}"
    local content="${3}"
    local mode="${4:-}"

    log_debug "Appending to file ${file_path}"
    _chroot_write_atomic_file "${target_root}" "${file_path}" "${mode}" \
        "append" "${content}"
}

_resolve_chroot_parent_and_leaf() {
    local target_root="${1:-}"
    local target_path="${2:-}"
    local -n out_parent="${3}"
    local -n out_target="${4}"

    local _rcpl_root=""
    _resolve_chroot_root "${target_root}" "${target_path}" _rcpl_root \
        || return 1

    local -a _rcpl_parts=()
    _parse_chroot_segments "${target_root}" "${_rcpl_root}" "${target_path}" \
        _rcpl_parts || return 1

    local count="${#_rcpl_parts[@]}"
    local _resolved_parent="${_rcpl_root}"
    if (( count > 1 )); then
        _validate_chroot_segments "${_rcpl_root}" "${target_path}" \
            _resolved_parent "${_rcpl_parts[@]:0:count - 1}" || return 1
    fi

    # shellcheck disable=SC2034
    out_parent="${_resolved_parent}"
    # shellcheck disable=SC2034
    out_target="${_resolved_parent}/${_rcpl_parts[count - 1]}"
}

chroot_remove() {
    local target_root="${1}"
    local target_path="${2}"

    local parent_path="" target_clean=""
    _resolve_chroot_parent_and_leaf "${target_root}" "${target_path}" \
        parent_path target_clean || return 1

    if [[ ! -e "${target_clean}" && ! -L "${target_clean}" ]]; then
        return 0
    fi

    log_debug "Removing chroot path ${target_clean}"
    if [[ -L "${target_clean}" ]]; then
        rm --force -- "${target_clean}" || return "${?}"
        return 0
    fi

    validate_chroot_path "${target_root}" "${target_clean}" || return 1
    rm --force --recursive -- "${target_clean}"
}

chroot_managed_mount() {
    local target_root="${1}"
    local array_name="${2}"
    shift 2

    if (( $# < 2 )); then
        log_error "chroot_managed_mount requires mount arguments"
        return 1
    fi

    local mount_target="${*: -1}"
    validate_chroot_path "${target_root}" "${mount_target}" || return 1
    if [[ ! -d "${mount_target}" || -L "${mount_target}" ]]; then
        log_error "Chroot mountpoint is not a directory: ${mount_target}"
        return 1
    fi

    managed_mount "${array_name}" "${@}"
}

chroot_create_symlink() {
    local target_root="${1}"
    local link_target="${2}"
    local link_path="${3}"

    local parent_path="" target_clean=""
    _resolve_chroot_parent_and_leaf "${target_root}" "${link_path}" \
        parent_path target_clean || return 1

    if [[ ! -d "${parent_path}" || -L "${parent_path}" ]]; then
        log_error "Invalid parent directory for chroot symlink: ${parent_path}"
        return 1
    fi
    if [[ -d "${target_clean}" && ! -L "${target_clean}" ]]; then
        log_error \
            "Refusing to overwrite directory with symlink: ${target_clean}"
        return 1
    fi

    create_symbolic_link "${link_target}" "${target_clean}"
}
