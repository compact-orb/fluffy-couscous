#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

REPO_ROOT="$(realpath "$(dirname "${BASH_SOURCE[0]}")/..")"
TMP_DIR="$(mktemp --directory)"
cleanup() {
    if [[ -d "${TMP_DIR}" ]]; then
        rm --force --recursive "${TMP_DIR}" 2> /dev/null || true
    fi
}
trap cleanup EXIT

required_commands=()
source "${REPO_ROOT}/lib/common.sh"
source "${REPO_ROOT}/lib/build.sh"

PROFILE="automatic-journey:amd64/x86-64-v3/gnome"
RESUME_ID="424242"
STAGE_TYPE="stage3"
EXPECTED_NAME="stage3-amd64-x86-64-v3-gnome-resume-${RESUME_ID}.img.tar.zst.gpg"
EXPECTED_REMOTE=":s3:${S3_BUCKET_NAME}/resumes"
export RESUME_ENCRYPTION_KEY="test-sparse-resume-key"

TAR_LOG="${TMP_DIR}/tar.log"
RCLONE_LOG="${TMP_DIR}/rclone.log"
FILES_FROM_LOG="${TMP_DIR}/files-from.log"

import_signing_key() { :; }
fstrim() { :; }
btrfs() { :; }
sync() { :; }
mount() { :; }
sign_file() {
    if [[ "${1}" == "-" ]]; then
        cat > /dev/null
    fi
    printf 'fake-sig' > "${2}"
}
tar() {
    local arg out=""
    printf '%s\n' "${@}" > "${TAR_LOG}"
    for arg in "${@}"; do
        case "${arg}" in
            --file=*) out="${arg#--file=}" ;;
        esac
    done
    if [[ "${out}" == "-" ]]; then
        printf 'fake-tar'
    else
        printf 'fake-tar' > "${out}"
    fi
}
s3_rclone() {
    local IFS=' '
    printf '%s\n' "$*" >> "${RCLONE_LOG}"
    if [[ -n "$(find "${TMP_DIR}" \
        \( -name '*.img.tar.zst' -o -name '*.img.tar.zst.gpg' \))" ]]; then
        printf 'FAIL: archive materialized on disk\n' >&2
        return 1
    fi
    if [[ "${1}" == "rcat" ]]; then
        cat > /dev/null
        return 0
    fi
    local prev="" arg
    for arg in "${@}"; do
        if [[ "${prev}" == "--files-from-raw" ]]; then
            cat "${arg}" >> "${FILES_FROM_LOG}"
        fi
        prev="${arg}"
    done
    if [[ "${1}" == "lsf" ]]; then
        printf '%s\n' "${EXPECTED_NAME}"
    fi
}

assert_eq() {
    local actual="${1}"
    local expected="${2}"
    local msg="${3}"
    if [[ "${actual}" != "${expected}" ]]; then
        printf 'FAIL: %s\n  expected: %s\n  actual:   %s\n' \
            "${msg}" "${expected}" "${actual}" >&2
        exit 1
    fi
}

assert_log_has() {
    local file="${1}"
    local needle="${2}"
    local msg="${3}"
    if ! grep --fixed-strings --line-regexp --quiet -- \
        "${needle}" "${file}"; then
        printf 'FAIL: %s (missing: %s)\n' "${msg}" "${needle}" >&2
        cat "${file}" >&2
        exit 1
    fi
}

# 1. publish_resume_stage uses sparse tar + fast zstd and .img.tar.zst name
TARGET_ROOT="${TMP_DIR}/stage"
mkdir --parents "${TARGET_ROOT}"
: > "${RCLONE_LOG}"
: > "${FILES_FROM_LOG}"
TMPDIR="${TMP_DIR}" publish_resume_stage "${TARGET_ROOT}" "${PROFILE}" \
    "${RESUME_ID}" "${STAGE_TYPE}"

assert_log_has "${TAR_LOG}" "--create" "tar must use --create"
assert_log_has "${TAR_LOG}" "--directory=/" "tar must use --directory=/"
assert_log_has "${TAR_LOG}" "--file=-" "tar must stream to stdout via --file=-"
assert_log_has "${TAR_LOG}" "--sparse" "tar must use --sparse"
assert_log_has "${TAR_LOG}" \
    "--use-compress-program=zstd --fast=1 --threads=0" \
    "tar must use fast multi-threaded zstd"
assert_eq "$(tail --lines=1 "${TAR_LOG}")" "btrfs.img" \
    "tar must archive btrfs.img"

rcat_call="$(sed --quiet '1p' "${RCLONE_LOG}")"
assert_eq "${rcat_call}" "rcat ${EXPECTED_REMOTE}/${EXPECTED_NAME}" \
    "publish_resume_stage must stream archive via rclone rcat"
sig_upload_call="$(sed --quiet '2p' "${RCLONE_LOG}")"
if [[ "${sig_upload_call}" != *"--files-from-raw"* \
    || "${sig_upload_call}" != *"${EXPECTED_REMOTE}" ]]; then
    printf 'FAIL: unexpected .sig upload: %s\n' "${sig_upload_call}" >&2
    exit 1
fi
assert_eq "$(wc --lines < "${FILES_FROM_LOG}")" "1" \
    "copy upload must only transfer .sig file"
assert_eq "$(sed --quiet '1p' "${FILES_FROM_LOG}")" "${EXPECTED_NAME}.sig" \
    "copy upload must include .img.tar.zst.gpg.sig"

# 2. has_resume_stage queries the exact same .img.tar.zst object
: > "${RCLONE_LOG}"
has_resume_stage "${PROFILE}" "${RESUME_ID}" "${STAGE_TYPE}"
assert_eq "$(sed --quiet '1p' "${RCLONE_LOG}")" \
    "lsf ${EXPECTED_REMOTE}/${EXPECTED_NAME}" \
    "has_resume_stage must query .img.tar.zst"

# 3. clear_resume_stage deletes the exact same .img.tar.zst and .sig objects
: > "${RCLONE_LOG}"
: > "${FILES_FROM_LOG}"
clear_resume_stage "${PROFILE}" "${RESUME_ID}" "${STAGE_TYPE}"
delete_call="$(sed --quiet '1p' "${RCLONE_LOG}")"
if [[ "${delete_call}" != *"delete"* \
    || "${delete_call}" != *"--files-from-raw"* \
    || "${delete_call}" != *"--no-traverse"* \
    || "${delete_call}" == *"--include"* ]]; then
    printf 'FAIL: unexpected batched delete: %s\n' "${delete_call}" >&2
    exit 1
fi
assert_eq "$(sed --quiet '1p' "${FILES_FROM_LOG}")" "${EXPECTED_NAME}" \
    "batched delete must include .img.tar.zst"
assert_eq "$(sed --quiet '2p' "${FILES_FROM_LOG}")" "${EXPECTED_NAME}.sig" \
    "batched delete must include .img.tar.zst.sig"

# 4. package_sparse_image handles PS4 linux.img path cleanly
PS4_RAW_DIR="${TMP_DIR}/ps4/raw"
mkdir --parents "${PS4_RAW_DIR}"
package_sparse_image "${PS4_RAW_DIR}/linux.img" \
    "${TMP_DIR}/ps4/linux.img.tar.zst"
assert_log_has "${TAR_LOG}" "--directory=${PS4_RAW_DIR}" \
    "package_sparse_image must set --directory to image parent"
assert_log_has "${TAR_LOG}" "--file=${TMP_DIR}/ps4/linux.img.tar.zst" \
    "package_sparse_image must set --file to output archive"
assert_log_has "${TAR_LOG}" "--sparse" \
    "package_sparse_image must pass --sparse"
assert_log_has "${TAR_LOG}" \
    "--use-compress-program=zstd --fast=1 --threads=0" \
    "package_sparse_image must pass fast zstd"
assert_eq "$(tail --lines=1 "${TAR_LOG}")" "linux.img" \
    "package_sparse_image must archive basename linux.img"

# 5. package_sparse_image streams to stdout when output_archive is '-'
stream_out="$(package_sparse_image "${PS4_RAW_DIR}/linux.img" -)"
assert_eq "${stream_out}" "fake-tar" \
    "package_sparse_image must write archive bytes to stdout for '-'"
assert_log_has "${TAR_LOG}" "--file=-" \
    "package_sparse_image must pass --file=- for stdout"

printf 'ALL SPARSE PACKAGING TESTS PASSED\n'
