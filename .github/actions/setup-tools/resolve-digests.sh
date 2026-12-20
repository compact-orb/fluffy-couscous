#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=digests.sh
source "${SCRIPT_DIR}/digests.sh"

require_commands "uname"

mapped_arch="$(map_runner_arch "${RUNNER_ARCH:-}")"

rclone_archive_sha256=""
rclone_sha256="${TOOL_RCLONE_SHA256:-}"
resolve_tool_digests "rclone" "${TOOL_RCLONE_VERSION}" "${mapped_arch}" \
    rclone_archive_sha256 rclone_sha256
validate_sha256_format "${rclone_sha256}" \
    "rclone ${TOOL_RCLONE_VERSION} (${mapped_arch})"
rclone_prefix="${rclone_sha256:0:12}"

storageto_prefix="none"
if [[ "${INSTALL_STORAGETO}" == "true" ]]; then
    storageto_archive_sha256=""
    storageto_sha256="${TOOL_STORAGETO_SHA256:-}"
    resolve_tool_digests "storageto" "${TOOL_STORAGETO_VERSION}" \
        "${mapped_arch}" storageto_archive_sha256 storageto_sha256
    validate_sha256_format "${storageto_sha256}" \
        "storageto ${TOOL_STORAGETO_VERSION} (${mapped_arch})"
    storageto_prefix="${storageto_sha256:0:12}"
fi

printf "rclone-prefix=%s\n" "${rclone_prefix}" >> "${GITHUB_OUTPUT}"
printf "storageto-prefix=%s\n" "${storageto_prefix}" >> "${GITHUB_OUTPUT}"
