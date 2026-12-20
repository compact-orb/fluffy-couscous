#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=digests.sh
source "${SCRIPT_DIR}/digests.sh"

require_commands \
    "aria2c" \
    "chmod" \
    "chown" \
    "cp" \
    "mkdir" \
    "mktemp" \
    "rm" \
    "sha256sum" \
    "sudo" \
    "tar" \
    "uname" \
    "unzip"

mapped_arch="$(map_runner_arch "${RUNNER_ARCH:-}")"

verify_sha256() {
    local expected="${1}"
    local target="${2}"
    local label="${3}"
    validate_sha256_format "${expected}" "${label}"
    if ! printf "%s  %s\n" "${expected}" "${target}" \
        | sha256sum --check --status -; then
        printf "ERROR: SHA-256 verification failed for %s (%s)\n" \
            "${label}" "${target}" >&2
        rm --force "${target}"
        exit 1
    fi
}

rclone_archive_sha256="${TOOL_RCLONE_ARCHIVE_SHA256:-}"
rclone_sha256="${TOOL_RCLONE_SHA256:-}"
resolve_tool_digests "rclone" "${TOOL_RCLONE_VERSION}" "${mapped_arch}" \
    rclone_archive_sha256 rclone_sha256
validate_sha256_format "${rclone_sha256}" \
    "rclone ${TOOL_RCLONE_VERSION} (${mapped_arch})"

storageto_archive_sha256="${TOOL_STORAGETO_ARCHIVE_SHA256:-}"
storageto_sha256="${TOOL_STORAGETO_SHA256:-}"
if [[ "${INSTALL_STORAGETO}" == "true" ]]; then
    resolve_tool_digests "storageto" "${TOOL_STORAGETO_VERSION}" \
        "${mapped_arch}" storageto_archive_sha256 storageto_sha256
    validate_sha256_format "${storageto_sha256}" \
        "storageto ${TOOL_STORAGETO_VERSION} (${mapped_arch})"
fi

dl_dir="$(mktemp --directory)"
trap 'rm --force --recursive "${dl_dir}"' EXIT

mkdir --parents "${HOME}/.cache/tools"
if [[ ! -x "${HOME}/.cache/tools/rclone" ]]; then
    validate_sha256_format "${rclone_archive_sha256}" \
        "rclone archive ${TOOL_RCLONE_VERSION} (${mapped_arch})"
    rclone_url="https://downloads.rclone.org/${TOOL_RCLONE_VERSION}"
    rclone_pkg="rclone-${TOOL_RCLONE_VERSION}-linux-${mapped_arch}.zip"
    aria2c --connect-timeout="15" --dir="${dl_dir}" --max-tries="5" \
        --retry-wait="5" --timeout="60" "${rclone_url}/${rclone_pkg}"
    verify_sha256 "${rclone_archive_sha256}" \
        "${dl_dir}/${rclone_pkg}" "rclone archive"
    unzip -j -o "${dl_dir}/${rclone_pkg}" \
        "*/rclone" -d "${HOME}/.cache/tools"
    rm --force "${dl_dir}/${rclone_pkg}"
    chmod 0755 "${HOME}/.cache/tools/rclone"
fi
verify_sha256 "${rclone_sha256}" \
    "${HOME}/.cache/tools/rclone" "rclone binary"
sudo mkdir --parents /usr/local/bin
sudo cp "${HOME}/.cache/tools/rclone" /usr/local/bin/
sudo chown root:root /usr/local/bin/rclone

if [[ "${INSTALL_STORAGETO}" == "true" ]]; then
    if [[ ! -x "${HOME}/.cache/tools/storageto" ]]; then
        validate_sha256_format "${storageto_archive_sha256}" \
            "storageto archive ${TOOL_STORAGETO_VERSION} (${mapped_arch})"
        sg_url="https://github.com/storageto/cli/releases/download"
        sg_pkg="storageto-linux-${mapped_arch}.tar.gz"
        aria2c --connect-timeout="15" --dir="${dl_dir}" --max-tries="5" \
            --retry-wait="5" --timeout="60" \
            "${sg_url}/${TOOL_STORAGETO_VERSION}/${sg_pkg}"
        verify_sha256 "${storageto_archive_sha256}" \
            "${dl_dir}/${sg_pkg}" "storageto archive"
        tar --directory="${HOME}/.cache/tools" --extract \
            --file="${dl_dir}/${sg_pkg}"
        rm --force "${dl_dir}/${sg_pkg}"
        chmod 0755 "${HOME}/.cache/tools/storageto"
    fi
    verify_sha256 "${storageto_sha256}" \
        "${HOME}/.cache/tools/storageto" "storageto binary"
    sudo cp "${HOME}/.cache/tools/storageto" /usr/local/bin/
    sudo chown root:root /usr/local/bin/storageto
fi
