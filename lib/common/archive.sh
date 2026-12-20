# === Archive Helpers ===

tar_extract() {
    local archive="${1}"
    local target_dir="${2}"
    shift 2

    local -a compress_opts=()
    if [[ "${archive}" == *.tar.zst || "${archive}" == *.zst ]]; then
        compress_opts=(--use-compress-program="zstd --long=31")
    fi

    tar --directory="${target_dir}" \
        --extract \
        --file="${archive}" \
        --no-overwrite-dir \
        --numeric-owner \
        --preserve-permissions \
        "${compress_opts[@]}" \
        --xattrs-include="*.*" \
        "${@}"
}

tar_create() {
    local archive="${1}"
    local source_dir="${2}"
    shift 2

    local compress_program
    compress_program="${TAR_COMPRESS_PROGRAM:-zstd --threads=0 -3}"

    tar --create \
        --directory="${source_dir}" \
        --file="${archive}" \
        --numeric-owner \
        --preserve-permissions \
        --use-compress-program="${compress_program}" \
        --xattrs-include="*.*" \
        "${@}"
}
