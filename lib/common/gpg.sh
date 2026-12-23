# === GPG and Security ===

_ephemeral_gnupghome=""
_active_isolated_gnupghomes=()

_gpg_remove_path() {
    if declare -F force_remove > /dev/null 2>&1; then
        force_remove "${1}"
    else
        rm --force --recursive -- "${1}"
    fi
}

_create_private_gnupg_dir() {
    local _gpg_dir_prefix="${1}"
    local -n _gpg_dir_out="${2}"

    local _gpg_dir=""
    # Prefer RAM-backed /run when writable; chroot_run mounts a private tmpfs
    # on /run inside its mount namespace, so host /run is never shared.
    if [[ -d "/run" && -w "/run" ]]; then
        # lint: allow-untracked-mktemp (dedicated GnuPG tracker)
        _gpg_dir="$(mktemp --directory --tmpdir="/run" \
            "${_gpg_dir_prefix}.XXXXXX")" || return 1
    else
        # lint: allow-untracked-mktemp (dedicated GnuPG tracker)
        _gpg_dir="$(mktemp --directory --tmpdir \
            "${_gpg_dir_prefix}.XXXXXX")" || return 1
    fi
    chmod 0700 "${_gpg_dir}" || return 1
    _gpg_dir_out="${_gpg_dir}"
}

ensure_ephemeral_gnupghome() {
    if [[ -n "${_ephemeral_gnupghome}" && -d "${_ephemeral_gnupghome}" ]]; then
        export GNUPGHOME="${_ephemeral_gnupghome}"
        return 0
    fi

    _create_private_gnupg_dir "fluffy-gnupg" _ephemeral_gnupghome || return 1
    export GNUPGHOME="${_ephemeral_gnupghome}"
}

_create_empty_isolated_gnupghome() {
    local _empty_iso_prefix="${1:-fluffy-gpg-verify}"
    local -n _empty_iso_out="${2}"

    local _empty_iso_dir=""
    _create_private_gnupg_dir "${_empty_iso_prefix}" _empty_iso_dir || return 1
    _active_isolated_gnupghomes+=("${_empty_iso_dir}")
    _empty_iso_out="${_empty_iso_dir}"
}

create_isolated_gnupghome() {
    local _iso_key_file="${1:-}"
    local -n _iso_out_var="${2}"

    if [[ -z "${_iso_key_file}" || ! -f "${_iso_key_file}" ]]; then
        log_error "Key file not found: ${_iso_key_file:-<empty>}"
        return 1
    fi

    local _iso_dir=""
    _create_empty_isolated_gnupghome "fluffy-gpg-verify" _iso_dir || return 1

    if ! gpg --batch --homedir "${_iso_dir}" --import --quiet \
        -- "${_iso_key_file}"; then
        cleanup_isolated_gnupghome "${_iso_dir}" || true
        log_error "Failed to import PGP key file ${_iso_key_file}"
        return 1
    fi

    _iso_out_var="${_iso_dir}"
}

cleanup_isolated_gnupghome() {
    local target_dir="${1:-}"
    if [[ -z "${target_dir}" ]]; then
        return 0
    fi

    gpgconf --homedir "${target_dir}" --kill all 2> /dev/null || true
    _gpg_remove_path "${target_dir}" || true

    local -a remaining=()
    local d
    for d in "${_active_isolated_gnupghomes[@]}"; do
        if [[ "${d}" != "${target_dir}" ]]; then
            remaining+=("${d}")
        fi
    done
    _active_isolated_gnupghomes=("${remaining[@]}")
}

_extract_primary_fingerprints() {
    local gnupg_dir="${1}"
    local key_file="${2}"

    gpg --batch --homedir "${gnupg_dir}" --show-keys --with-colons \
        -- "${key_file}" | \
        awk -F: '
            $1 == "pub" { want_fpr = 1; next }
            $1 == "sub" { want_fpr = 0; next }
            want_fpr && $1 == "fpr" { print $10; want_fpr = 0 }
        '
}

_check_validsig_fingerprint() {
    local status_output="${1}"
    local expected_fprs="${2}"

    if [[ -z "${expected_fprs}" ]]; then
        return 1
    fi

    awk -v expected="${expected_fprs}" '
        BEGIN {
            n = split(expected, arr, "\n")
            for (i = 1; i <= n; i++) {
                if (arr[i] != "") {
                    allowed[arr[i]] = 1
                }
            }
            matched = 0
        }
        $1 == "[GNUPG:]" && $2 == "VALIDSIG" {
            fpr = ($12 != "" ? $12 : $3)
            if (fpr in allowed) {
                matched = 1
                exit 0
            }
        }
        END {
            exit (matched ? 0 : 1)
        }
    ' <<< "${status_output}"
}

cleanup_ephemeral_gnupghome() {
    local rc=0
    if [[ -n "${_ephemeral_gnupghome:-}" ]]; then
        gpgconf --homedir "${_ephemeral_gnupghome}" --kill all \
            2> /dev/null || true
        if ! _gpg_remove_path "${_ephemeral_gnupghome}"; then
            log_warn "Failed to remove ephemeral GnuPG directory" \
                "${_ephemeral_gnupghome}"
            rc=1
        fi
        _ephemeral_gnupghome=""
    fi

    local d
    for d in "${_active_isolated_gnupghomes[@]}"; do
        if [[ -n "${d}" ]]; then
            gpgconf --homedir "${d}" --kill all 2> /dev/null || true
            if ! _gpg_remove_path "${d}"; then
                log_warn "Failed to remove isolated GnuPG directory ${d}"
                rc=1
            fi
        fi
    done
    _active_isolated_gnupghomes=()
    return "${rc}"
}

verify_file() {
    local sig_file="${1:-}"
    local file="${2:-}"
    local key_file="${3:-}"

    if [[ -z "${sig_file}" || -z "${file}" || -z "${key_file}" ]]; then
        log_error "verify_file requires <sig_file> <file> <key_file>"
        return 1
    fi

    if [[ ! -f "${key_file}" ]]; then
        log_error "Verification key file not found: ${key_file}"
        return 1
    fi

    local target_label="${file}"
    if [[ "${file}" == "-" ]]; then
        target_label="stdin"
    fi
    local key_name
    key_name="$(basename "${key_file}")" || return 1
    log_info "Verifying signature for ${target_label} using ${key_name}"

    local tmp_gnupg=""
    create_isolated_gnupghome "${key_file}" tmp_gnupg || return 1

    local expected_fprs=""
    expected_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
        "${key_file}")" || true
    if [[ -z "${expected_fprs}" ]]; then
        cleanup_isolated_gnupghome "${tmp_gnupg}" || true
        log_error "No primary PGP fingerprints found in ${key_file}"
        return 1
    fi

    local status_output=""
    local gpg_rc=0
    status_output="$(gpg --batch --homedir "${tmp_gnupg}" --status-fd 1 \
        --verify -- "${sig_file}" "${file}")" || gpg_rc="${?}"

    cleanup_isolated_gnupghome "${tmp_gnupg}" || true

    if (( gpg_rc != 0 )); then
        log_error "GPG signature verification failed for ${target_label}"
        return 1
    fi

    if ! _check_validsig_fingerprint "${status_output}" "${expected_fprs}"; then
        log_error \
            "Signature for ${target_label} did not match any key in ${key_file}"
        return 1
    fi
}

verify_clearsigned_text() {
    local key_file="${1:-}"

    if [[ -z "${key_file}" || ! -f "${key_file}" ]]; then
        log_error "Verification key file not found: ${key_file:-<empty>}"
        return 1
    fi

    local tmp_gnupg=""
    create_isolated_gnupghome "${key_file}" tmp_gnupg || return 1

    local expected_fprs=""
    expected_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
        "${key_file}")" || true
    if [[ -z "${expected_fprs}" ]]; then
        cleanup_isolated_gnupghome "${tmp_gnupg}" || true
        log_error "No primary PGP fingerprints found in ${key_file}"
        return 1
    fi

    local status_file="" decrypted="" status_output="" gpg_rc=0
    if ! status_file="$(mktemp --tmpdir "fluffy-gpg-status.XXXXXX")"; then
        cleanup_isolated_gnupghome "${tmp_gnupg}" || true
        return 1
    fi
    register_temp_path "${status_file}"
    if chmod 0600 "${status_file}"; then
        decrypted="$(gpg --batch --decrypt --homedir "${tmp_gnupg}" --quiet \
            --status-fd 3 3>"${status_file}")" || gpg_rc="${?}"
        if [[ -f "${status_file}" ]]; then
            status_output="$(<"${status_file}")" || status_output=""
        fi
    else
        gpg_rc=1
    fi
    _gpg_remove_path "${status_file}" || true
    unregister_temp_path "${status_file}"
    cleanup_isolated_gnupghome "${tmp_gnupg}" || true

    if (( gpg_rc != 0 )); then
        log_error "GPG clearsigned verification failed using ${key_file}"
        return 1
    fi

    if ! _check_validsig_fingerprint "${status_output}" "${expected_fprs}"; then
        log_error "Clearsigned payload did not match any key in ${key_file}"
        return 1
    fi

    printf '%s\n' "${decrypted}"
}

_is_github_https_url() {
    local url="${1:-}"
    local LC_ALL=C
    local re='^https://github\.com/[^[:space:]/?#@]+/[^[:space:]/?#@]+/?$'

    [[ "${url}" =~ ${re} ]]
}

_log_git_verify_failure_details() {
    local raw_status="${1:-}"

    if [[ -z "${raw_status}" ]]; then
        log_error "No GPG signature status output (commit may be unsigned)"
        return 0
    fi

    local line
    while IFS= read -r line; do
        if [[ -n "${line}" ]]; then
            log_error "GPG status: ${line}"
        fi
    done <<< "${raw_status}"
}

verify_git_commit() {
    local repo_dir="${1:-}"
    local commit="${2:-HEAD}"
    local key_file="${3:-}"
    local repo_url="${4:-}"

    if [[ -z "${repo_dir}" || -z "${key_file}" || ! -f "${key_file}" ]]; then
        log_error \
            "verify_git_commit requires <repo_dir> <commit> <existing_key_file>"
        return 1
    fi

    if [[ -z "${repo_url}" ]]; then
        repo_url="$(git -C "${repo_dir}" -c safe.directory="${repo_dir}" \
            remote get-url origin 2> /dev/null)" || true
    fi

    local tmp_gnupg=""
    create_isolated_gnupghome "${key_file}" tmp_gnupg || return 1

    local expected_fprs=""
    expected_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
        "${key_file}")" || true
    if [[ -z "${expected_fprs}" ]]; then
        cleanup_isolated_gnupghome "${tmp_gnupg}" || true
        log_error "No primary PGP fingerprints found in ${key_file}"
        return 1
    fi

    local github_key_imported=0
    if _is_github_https_url "${repo_url}"; then
        if [[ ! -f "${GITHUB_PUBLIC_KEY_FILE}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            log_error \
                "GitHub key file not found: ${GITHUB_PUBLIC_KEY_FILE}"
            return 1
        fi
        if ! gpg --batch --homedir "${tmp_gnupg}" --import --quiet \
            -- "${GITHUB_PUBLIC_KEY_FILE}"; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            log_error \
                "Failed to import PGP key file ${GITHUB_PUBLIC_KEY_FILE}"
            return 1
        fi
        local github_fprs=""
        github_fprs="$(_extract_primary_fingerprints "${tmp_gnupg}" \
            "${GITHUB_PUBLIC_KEY_FILE}")" || true
        if [[ -z "${github_fprs}" ]]; then
            cleanup_isolated_gnupghome "${tmp_gnupg}" || true
            log_error \
                "No primary PGP fingerprints in ${GITHUB_PUBLIC_KEY_FILE}"
            return 1
        fi
        expected_fprs="${expected_fprs}"$'\n'"${github_fprs}"
        github_key_imported=1
    fi

    local raw_status=""
    local git_rc=0
    raw_status="$(GNUPGHOME="${tmp_gnupg}" git -C "${repo_dir}" \
        -c safe.directory="${repo_dir}" \
        verify-commit --raw "${commit}" 2>&1)" || git_rc="${?}"

    cleanup_isolated_gnupghome "${tmp_gnupg}" || true

    if (( git_rc != 0 )); then
        log_error "Git commit verification failed for ${repo_dir} (${commit})"
        _log_git_verify_failure_details "${raw_status}" || true
        return 1
    fi

    if ! _check_validsig_fingerprint "${raw_status}" "${expected_fprs}"; then
        local checked_keys="${key_file}"
        if (( github_key_imported == 1 )); then
            checked_keys="${key_file} or ${GITHUB_PUBLIC_KEY_FILE}"
        fi
        log_error \
            "Git commit ${commit} in ${repo_dir} did not match ${checked_keys}"
        _log_git_verify_failure_details "${raw_status}" || true
        return 1
    fi
}

_create_resume_gnupghome() {
    _create_empty_isolated_gnupghome "fluffy-gpg-resume" "${1}"
}

encrypt_resume_file() {
    local input_file="${1:-}"
    local output_file="${2:-}"

    if [[ -z "${input_file}" || -z "${output_file}" ]]; then
        log_error "encrypt_resume_file requires <input_file> <output_file>"
        return 1
    fi
    if [[ -z "${RESUME_ENCRYPTION_KEY:-}" ]]; then
        log_error "RESUME_ENCRYPTION_KEY is not set or empty"
        return 1
    fi

    local tmp_gnupg=""
    _create_resume_gnupghome tmp_gnupg || return 1

    local -a out_args=()
    if [[ "${output_file}" != "-" ]]; then
        out_args=(--output "${output_file}")
    fi
    local -a in_args=()
    if [[ "${input_file}" != "-" ]]; then
        in_args=(-- "${input_file}")
    fi

    local gpg_rc=0
    gpg --batch --cipher-algo AES256 --compress-algo none --force-ocb \
        --homedir "${tmp_gnupg}" --no-symkey-cache "${out_args[@]}" \
        --passphrase-fd 3 --pinentry-mode loopback --symmetric --yes \
        "${in_args[@]}" 3<<< "${RESUME_ENCRYPTION_KEY}" || gpg_rc="${?}"

    cleanup_isolated_gnupghome "${tmp_gnupg}" || true

    if (( gpg_rc != 0 )); then
        if [[ "${output_file}" != "-" ]]; then
            _gpg_remove_path "${output_file}" || true
        fi
        log_error "Failed to encrypt resume archive ${input_file}"
        return 1
    fi
}

_check_decryption_status() {
    local status_output="${1:-}"

    awk '
        $1 == "[GNUPG:]" && $2 == "BEGIN_DECRYPTION" { began = 1 }
        $1 == "[GNUPG:]" && $2 == "DECRYPTION_OKAY" { okay = 1 }
        END { exit (began && okay ? 0 : 1) }
    ' <<< "${status_output}"
}

# OpenPGP header: 0x80=packet marker, 0x40=new/old tag format;
# tags 3=SKESK, 18=SEIPD, 20=AEAD.
_gpg_validate_symmetric_header_file() {
    local input_file="${1}"

    python3 -c '
import sys
try:
    with open(sys.argv[1], "rb") as fh:
        b = fh.read(1)
except OSError:
    sys.exit(1)
if not b or (b[0] & 0x80) == 0:
    sys.exit(1)
tag = (b[0] & 0x3F) if (b[0] & 0x40) else ((b[0] >> 2) & 0x0F)
if tag not in (3, 18, 20):
    sys.exit(1)
' "${input_file}"
}

# Same OpenPGP 0x80/0x40/tag (3,18,20) check; exits 2 on reject.
_gpg_stream_symmetric_packet() {
    python3 -c '
import os, sys
b = os.read(0, 1)
if not b or (b[0] & 0x80) == 0:
    sys.exit(2)
tag = (b[0] & 0x3F) if (b[0] & 0x40) else ((b[0] >> 2) & 0x0F)
if tag not in (3, 18, 20):
    sys.exit(2)
os.write(1, b)
os.execvp("cat", ["cat"])
'
}

decrypt_resume_file() {
    local input_file="${1:-}"
    local output_file="${2:-}"

    if [[ -z "${input_file}" ]]; then
        log_error "decrypt_resume_file requires <input_file> [output_file]"
        return 1
    fi
    if [[ -z "${RESUME_ENCRYPTION_KEY:-}" ]]; then
        log_error "RESUME_ENCRYPTION_KEY is not set or empty"
        return 1
    fi

    if [[ "${input_file}" != "-" ]] \
        && ! _gpg_validate_symmetric_header_file "${input_file}"; then
        if [[ -n "${output_file}" && "${output_file}" != "-" ]]; then
            _gpg_remove_path "${output_file}" || true
        fi
        log_error "Resume archive ${input_file} is not symmetrically encrypted"
        return 1
    fi

    local status_file="" tmp_gnupg=""
    status_file="$(mktemp --tmpdir "fluffy-gpg-status.XXXXXX")" || return 1
    register_temp_path "${status_file}"
    if ! chmod 0600 "${status_file}" \
        || ! _create_resume_gnupghome tmp_gnupg; then
        _gpg_remove_path "${status_file}" || true
        unregister_temp_path "${status_file}"
        return 1
    fi

    local -a out_args=()
    if [[ -n "${output_file}" && "${output_file}" != "-" ]]; then
        out_args=(--output "${output_file}" --yes)
    fi
    local header_rc=0 gpg_rc=0
    if [[ "${input_file}" == "-" ]]; then
        local -a pipe_status=()
        if _gpg_stream_symmetric_packet \
            | gpg --batch --decrypt --homedir "${tmp_gnupg}" \
                --no-symkey-cache "${out_args[@]}" --passphrase-fd 3 \
                --pinentry-mode loopback --quiet --status-fd 4 \
                3<<< "${RESUME_ENCRYPTION_KEY}" 4>"${status_file}"; then
            pipe_status=("${PIPESTATUS[@]}")
        else
            pipe_status=("${PIPESTATUS[@]}")
        fi
        header_rc="${pipe_status[0]:-1}"
        gpg_rc="${pipe_status[1]:-1}"
    else
        gpg --batch --decrypt --homedir "${tmp_gnupg}" --no-symkey-cache \
            "${out_args[@]}" --passphrase-fd 3 --pinentry-mode loopback \
            --quiet --status-fd 4 -- "${input_file}" \
            3<<< "${RESUME_ENCRYPTION_KEY}" 4>"${status_file}" \
            || gpg_rc="${?}"
    fi

    local status_output=""
    if [[ -f "${status_file}" ]]; then
        status_output="$(<"${status_file}")" || status_output=""
    fi
    _gpg_remove_path "${status_file}" || true
    unregister_temp_path "${status_file}"
    cleanup_isolated_gnupghome "${tmp_gnupg}" || true

    if (( header_rc != 0 || gpg_rc != 0 )) \
        || ! _check_decryption_status "${status_output}"; then
        if [[ -n "${output_file}" && "${output_file}" != "-" ]]; then
            _gpg_remove_path "${output_file}" || true
        fi
        if (( header_rc == 2 )); then
            log_error \
                "Resume archive ${input_file} is not symmetrically encrypted"
        else
            log_error "Failed to decrypt resume archive ${input_file}"
        fi
        return 1
    fi
}
