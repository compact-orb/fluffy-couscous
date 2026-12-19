# === File and Directory Helpers ===

create_directory() {
    if [[ -d "${1}" ]]; then
        return
    fi
    log_debug "Creating ${1}"
    mkdir --parents "${1}"
}

create_nocow_directory() {
    create_directory "${1}"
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

copy_file() {
    log_debug "Copying ${1} to ${2}"
    cp --dereference "${1}" "${2}"
}

recursive_copy() {
    log_debug "Recursively copying ${1} to ${2}"
    cp --no-dereference --recursive --remove-destination "${1}" "${2}"
}

create_empty_file() {
    log_debug "Creating empty file ${1}"
    : > "${1}"
}

create_file() {
    log_debug "Creating file ${1}"
    printf "%s\n" "${2}" > "${1}"
}

create_symbolic_link() {
    log_debug "Creating symbolic link from ${1} to ${2}"
    ln --force --no-dereference --symbolic "${1}" "${2}"
}

validate_chroot_path() {
    local target_root="${1:-}"
    local target_path="${2:-}"

    if [[ "${target_root}" == *[$'\n\r']* || \
        "${target_path}" == *[$'\n\r']* ]]; then
        log_error "Refusing chroot path with newline or carriage return"
        return 1
    fi

    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error "Invalid chroot target root: ${target_root:-<empty>}"
        return 1
    fi

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}" \
        2> /dev/null)" || {
        log_error "Failed to resolve chroot target root: ${target_root}"
        return 1
    }
    real_root="${real_root%/}"
    if [[ -z "${real_root}" ]]; then
        log_error "Refusing filesystem root '/' as chroot target root"
        return 1
    fi

    local root_clean="${target_root%/}"
    local path_clean="${target_path%/}"
    local rel_path=""
    if [[ "${path_clean}" == "${root_clean}/"* ]]; then
        rel_path="${path_clean#"${root_clean}/"}"
    elif [[ "${path_clean}" == "${real_root}/"* ]]; then
        rel_path="${path_clean#"${real_root}/"}"
    else
        log_error "Path '${target_path}' is outside '${target_root}'"
        return 1
    fi

    local -a parts=()
    IFS='/' read -r -d '' -a parts < <(printf '%s\0' "${rel_path}")
    local cur="${real_root}"
    local has_part=0
    local part
    for part in "${parts[@]}"; do
        if [[ -z "${part}" ]]; then
            continue
        fi
        if [[ "${part}" == "." || "${part}" == ".." ]]; then
            log_error "Unsafe path component '${part}' in '${target_path}'"
            return 1
        fi
        has_part=1
        cur="${cur}/${part}"
        if [[ -L "${cur}" ]]; then
            log_error "Refusing to follow symlink inside chroot: ${cur}"
            return 1
        fi
    done

    if (( has_part == 0 )); then
        log_error "Empty relative chroot path: ${target_path}"
        return 1
    fi

    local resolved resolved_target
    resolved="$(realpath --canonicalize-missing -- "${cur}" 2> /dev/null)" || {
        log_error "Failed to canonicalize chroot path: ${target_path}"
        return 1
    }
    if [[ "${resolved}" != "${real_root}/"* ]]; then
        log_error "Path '${target_path}' resolves outside '${real_root}'"
        return 1
    fi

    resolved_target="$(realpath --canonicalize-missing -- "${target_path}" \
        2> /dev/null)" || {
        log_error "Failed to canonicalize chroot path: ${target_path}"
        return 1
    }
    if [[ "${resolved_target}" != "${real_root}/"* ]]; then
        log_error "Path '${target_path}' resolves outside '${real_root}'"
        return 1
    fi
}

validate_chroot_read_path() {
    local target_root="${1:-}"
    local target_path="${2:-}"

    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error "Invalid chroot target root: ${target_root:-<empty>}"
        return 1
    fi

    local real_root real_path
    real_root="$(realpath --canonicalize-existing -- "${target_root}" \
        2> /dev/null)" || return 1
    real_root="${real_root%/}"
    if [[ -z "${real_root}" ]]; then
        log_error "Refusing filesystem root '/' as chroot target root"
        return 1
    fi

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

    validate_chroot_path "${target_root}" "${tree_path}" || return 1
    if [[ ! -d "${tree_path}" ]]; then
        log_error "Chroot tree path is not a directory: ${tree_path}"
        return 1
    fi

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}")"
    real_root="${real_root%/}"

    local link resolved
    while IFS= read -r -d '' link; do
        resolved="$(realpath --canonicalize-missing -- "${link}" \
            2> /dev/null)" || {
            log_error "Failed to resolve symlink inside chroot: ${link}"
            return 1
        }
        if [[ "${resolved}" != "${real_root}" && \
            "${resolved}" != "${real_root}/"* ]]; then
            log_error "Refusing symlink escaping chroot: ${link}"
            return 1
        fi
    done < <(find "${tree_path}" -type l -print0)
}

chroot_create_directory() {
    local target_root="${1:-}"
    local dir_path="${2:-}"

    if [[ "${target_root}" == *[$'\n\r']* || \
        "${dir_path}" == *[$'\n\r']* ]]; then
        log_error "Refusing chroot path with newline or carriage return"
        return 1
    fi

    validate_chroot_path "${target_root}" "${dir_path}" || return 1

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}")"
    real_root="${real_root%/}"
    local root_clean="${target_root%/}"
    local path_clean="${dir_path%/}"
    local rel_path=""
    if [[ "${path_clean}" == "${root_clean}/"* ]]; then
        rel_path="${path_clean#"${root_clean}/"}"
    else
        rel_path="${path_clean#"${real_root}/"}"
    fi

    local -a parts=()
    IFS='/' read -r -d '' -a parts < <(printf '%s\0' "${rel_path}")
    local cur="${real_root}"
    local part
    for part in "${parts[@]}"; do
        if [[ -z "${part}" ]]; then
            continue
        fi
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
        mkdir "${cur}"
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

chroot_create_empty_file() {
    local target_root="${1}"
    local file_path="${2}"
    local mode="${3:-0644}"

    validate_chroot_path "${target_root}" "${file_path}" || return 1
    local parent_dir
    parent_dir="$(dirname "${file_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -d "${file_path}" ]]; then
        log_error "Refusing to overwrite directory with file: ${file_path}"
        return 1
    fi

    log_debug "Creating empty file ${file_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${file_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

chroot_create_file() {
    local target_root="${1}"
    local file_path="${2}"
    local content="${3}"
    local mode="${4:-0644}"

    validate_chroot_path "${target_root}" "${file_path}" || return 1
    local parent_dir
    parent_dir="$(dirname "${file_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -d "${file_path}" ]]; then
        log_error "Refusing to overwrite directory with file: ${file_path}"
        return 1
    fi

    log_debug "Creating file ${file_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! printf "%s\n" "${content}" > "${tmp_file}" || \
        ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${file_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

chroot_install_file() {
    local target_root="${1}"
    local src_file="${2}"
    local dst_path="${3}"
    local mode="${4:-0644}"

    validate_chroot_path "${target_root}" "${dst_path}" || return 1
    local parent_dir
    parent_dir="$(dirname "${dst_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -d "${dst_path}" ]]; then
        log_error "Refusing to overwrite directory with file: ${dst_path}"
        return 1
    fi

    log_debug "Installing ${src_file} to ${dst_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! cp --dereference "${src_file}" "${tmp_file}" || \
        ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${dst_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

chroot_append_file() {
    local target_root="${1}"
    local file_path="${2}"
    local content="${3}"
    local mode="${4:-}"

    validate_chroot_path "${target_root}" "${file_path}" || return 1
    if [[ ! -f "${file_path}" || -L "${file_path}" ]]; then
        log_error "Refusing to append to non-regular chroot file: ${file_path}"
        return 1
    fi
    local parent_dir
    parent_dir="$(dirname "${file_path}")"
    if [[ ! -d "${parent_dir}" || -L "${parent_dir}" ]]; then
        log_error "Invalid parent directory for chroot file: ${parent_dir}"
        return 1
    fi
    if [[ -z "${mode}" ]]; then
        mode="$(stat --format="%a" "${file_path}")" || return 1
    fi

    log_debug "Appending to file ${file_path}"
    local tmp_file
    tmp_file="$(mktemp --tmpdir="${parent_dir}" ".fluffy-tmp.XXXXXX")" || \
        return 1
    if ! cat -- "${file_path}" > "${tmp_file}" || \
        ! printf "%s\n" "${content}" >> "${tmp_file}" || \
        ! chmod "${mode}" "${tmp_file}" || \
        ! mv --no-target-directory "${tmp_file}" "${file_path}"; then
        rm --force "${tmp_file}"
        return 1
    fi
}

_resolve_chroot_parent_and_leaf() {
    local target_root="${1:-}"
    local target_path="${2:-}"
    local -n out_parent="${3}"
    local -n out_target="${4}"

    if [[ "${target_root}" == *[$'\n\r']* || \
        "${target_path}" == *[$'\n\r']* ]]; then
        log_error "Refusing chroot path with newline or carriage return"
        return 1
    fi

    if [[ -z "${target_root}" || ! -d "${target_root}" ]]; then
        log_error "Invalid chroot target root: ${target_root:-<empty>}"
        return 1
    fi

    local real_root
    real_root="$(realpath --canonicalize-existing -- "${target_root}" \
        2> /dev/null)" || {
        log_error "Failed to resolve chroot target root: ${target_root}"
        return 1
    }
    real_root="${real_root%/}"
    if [[ -z "${real_root}" ]]; then
        log_error "Refusing filesystem root '/' as chroot target root"
        return 1
    fi

    local root_clean="${target_root%/}"
    local path_clean="${target_path%/}"
    local rel_path=""
    if [[ "${path_clean}" == "${root_clean}/"* ]]; then
        rel_path="${path_clean#"${root_clean}/"}"
    elif [[ "${path_clean}" == "${real_root}/"* ]]; then
        rel_path="${path_clean#"${real_root}/"}"
    else
        log_error "Path '${target_path}' is outside '${target_root}'"
        return 1
    fi

    local -a raw_parts=()
    local -a parts=()
    IFS='/' read -r -d '' -a raw_parts < <(printf '%s\0' "${rel_path}")
    local part
    for part in "${raw_parts[@]}"; do
        if [[ -z "${part}" ]]; then
            continue
        fi
        if [[ "${part}" == "." || "${part}" == ".." ]]; then
            log_error "Unsafe path component '${part}' in '${target_path}'"
            return 1
        fi
        parts+=("${part}")
    done

    local count="${#parts[@]}"
    if (( count == 0 )); then
        log_error "Empty relative chroot path: ${target_path}"
        return 1
    fi

    local _resolved_parent="${real_root}"
    local idx
    for (( idx = 0; idx < count - 1; idx++ )); do
        _resolved_parent="${_resolved_parent}/${parts[idx]}"
    done

    if (( count > 1 )); then
        validate_chroot_path "${target_root}" "${_resolved_parent}" || return 1
    fi

    # shellcheck disable=SC2034
    out_parent="${_resolved_parent}"
    # shellcheck disable=SC2034
    out_target="${_resolved_parent}/${parts[count - 1]}"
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
        rm --force -- "${target_clean}"
        return "${?}"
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
