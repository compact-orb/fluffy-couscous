#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

REPO_ROOT="$(realpath "$(dirname "${BASH_SOURCE[0]}")/..")"
TMP_DIR="$(mktemp --directory)"
cleanup() {
    if [[ -d "${TMP_DIR}" ]]; then
        rm --force --recursive "${TMP_DIR}" 2> /dev/null || \
            sudo -n rm --force --recursive "${TMP_DIR}" 2> /dev/null || true
    fi
}
trap cleanup EXIT

required_commands=()
source "${REPO_ROOT}/lib/common.sh"
source "${REPO_ROOT}/lib/build.sh"

PROFILE="automatic-journey:amd64/x86-64-v3/gnome"
EXPECTED_REMOTE=":s3:${S3_BUCKET_NAME}/binpkgs/amd64/x86-64-v3/gnome"

CALL_LOG="${TMP_DIR}/rclone_calls.log"
s3_rclone() {
    local IFS=' '
    printf '%s\n' "$*" >> "${CALL_LOG}"
}

reset_log() {
    : > "${CALL_LOG}"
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

assert_no_sync() {
    local msg="${1}"
    if grep --quiet '^sync ' "${CALL_LOG}"; then
        printf 'FAIL: %s (unexpected s3_rclone sync call)\n' "${msg}" >&2
        cat "${CALL_LOG}" >&2
        exit 1
    fi
}

TARGET_ROOT="${TMP_DIR}/stage"
mkdir --parents "${TARGET_ROOT}/var/cache/binpkgs"

# 1. Missing upperdir -> zero rclone calls
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
    "${TMP_DIR}/missing_upper"
assert_eq "$(wc --lines < "${CALL_LOG}")" "0" \
    "missing upperdir must make zero rclone calls"

# 2. Empty upperdir (and empty subdirs only) -> zero rclone calls
UPPER_EMPTY="${TMP_DIR}/upper_empty"
mkdir --parents "${UPPER_EMPTY}/app-misc"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" "${UPPER_EMPTY}"
assert_eq "$(wc --lines < "${CALL_LOG}")" "0" \
    "empty upperdir must make zero rclone calls"

# 3. Additive upperdir (archives + Packages) -> copy --no-traverse,
#    archives before Packages, never sync
UPPER_BOTH="${TMP_DIR}/upper_both"
mkdir --parents "${UPPER_BOTH}/app-misc"
printf 'pkgdata\n' > "${UPPER_BOTH}/app-misc/foo-1.0-1.gpkg.tar"
printf 'PACKAGES\n' > "${UPPER_BOTH}/Packages"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" "${UPPER_BOTH}"
assert_no_sync "additive upperdir (archives + Packages)"
assert_eq "$(wc --lines < "${CALL_LOG}")" "2" \
    "additive upperdir with Packages must make 2 copy calls"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "copy --exclude /Packages --no-traverse ${UPPER_BOTH} ${EXPECTED_REMOTE}" \
    "first call must upload binary archives excluding /Packages"
assert_eq "$(sed --quiet '2p' "${CALL_LOG}")" \
    "copy --no-traverse ${UPPER_BOTH}/Packages ${EXPECTED_REMOTE}" \
    "second call must upload Packages index"

# 4. Additive upperdir (archives only, no Packages) -> single copy --no-traverse
UPPER_FILES="${TMP_DIR}/upper_files"
mkdir --parents "${UPPER_FILES}/sys-libs"
printf 'pkgdata\n' > "${UPPER_FILES}/sys-libs/bar-2.0-1.gpkg.tar"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" "${UPPER_FILES}"
assert_no_sync "additive upperdir (archives only)"
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "additive upperdir without Packages must make 1 copy call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "copy --no-traverse ${UPPER_FILES} ${EXPECTED_REMOTE}" \
    "archives-only upperdir must run copy --no-traverse"

# 5. Additive upperdir (Packages only) -> single copy --no-traverse on Packages
UPPER_PKGS="${TMP_DIR}/upper_pkgs"
mkdir --parents "${UPPER_PKGS}"
printf 'PACKAGES\n' > "${UPPER_PKGS}/Packages"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" "${UPPER_PKGS}"
assert_no_sync "additive upperdir (Packages only)"
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "Packages-only upperdir must make 1 copy call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "copy --no-traverse ${UPPER_PKGS}/Packages ${EXPECTED_REMOTE}" \
    "Packages-only upperdir must copy Packages directly"

# 6. Whiteout upperdir (0,0 char device) -> fallback to sync on merged mount
UPPER_WHITEOUT="${TMP_DIR}/upper_whiteout"
mkdir --parents "${UPPER_WHITEOUT}/app-misc"
printf 'PACKAGES\n' > "${UPPER_WHITEOUT}/Packages"
WHITEOUT_PATH="${UPPER_WHITEOUT}/app-misc/old-1.0-1.gpkg.tar"
whiteout_pypath=""
if mknod "${WHITEOUT_PATH}" c 0 0 2> /dev/null || \
    sudo -n mknod "${WHITEOUT_PATH}" c 0 0 2> /dev/null; then
    :
else
    # Containers without CAP_MKNOD cannot create char devices; simulate a
    # 0,0 char device via os.lstat for the designated whiteout path so the
    # real _inspect_binpkg_upperdir logic runs end-to-end.
    printf '' > "${WHITEOUT_PATH}"
    MOCK_PY="${TMP_DIR}/mock_whiteout_py"
    mkdir --parents "${MOCK_PY}"
    cat > "${MOCK_PY}/sitecustomize.py" <<'PYEOF'
import os
import stat

_target = os.environ.get("TEST_WHITEOUT_PATH", "")
_orig_lstat = os.lstat


class _WhiteoutStat:
    def __init__(self, st):
        self.st_mode = stat.S_IFCHR
        self.st_rdev = os.makedev(0, 0)
        self._st = st


def _patched_lstat(path, *args, **kwargs):
    st = _orig_lstat(path, *args, **kwargs)
    if _target and os.path.normpath(path) == os.path.normpath(_target):
        return _WhiteoutStat(st)
    return st


os.lstat = _patched_lstat
PYEOF
    whiteout_pypath="${MOCK_PY}"
fi
reset_log
if [[ -n "${whiteout_pypath}" ]]; then
    PYTHONPATH="${whiteout_pypath}" TEST_WHITEOUT_PATH="${WHITEOUT_PATH}" \
        upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
        "${UPPER_WHITEOUT}"
else
    upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
        "${UPPER_WHITEOUT}"
fi
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "whiteout upperdir must make 1 sync call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "sync ${TARGET_ROOT}/var/cache/binpkgs ${EXPECTED_REMOTE}" \
    "whiteout upperdir must fall back to s3_rclone sync on merged mount"

# 7. Opaque directory upperdir (trusted.overlay.opaque=y) -> fallback to sync
UPPER_OPAQUE="${TMP_DIR}/upper_opaque"
mkdir --parents "${UPPER_OPAQUE}/app-misc"
SETXATTR_PY='import os, sys; os.setxattr(sys.argv[1], sys.argv[2], b"y")'
if (( EUID == 0 )); then
    python3 -c "${SETXATTR_PY}" \
        "${UPPER_OPAQUE}/app-misc" "trusted.overlay.opaque"
elif sudo -n true 2> /dev/null; then
    sudo -n python3 -c "${SETXATTR_PY}" \
        "${UPPER_OPAQUE}/app-misc" "trusted.overlay.opaque"
else
    python3 -c "${SETXATTR_PY}" \
        "${UPPER_OPAQUE}/app-misc" "user.overlay.opaque"
fi
reset_log
if (( EUID == 0 )); then
    upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
        "${UPPER_OPAQUE}"
elif sudo -n true 2> /dev/null; then
    # trusted.* xattrs require CAP_SYS_ADMIN to read on Linux.
    mode="$(sudo -n bash -c \
        "required_commands=(); source '${REPO_ROOT}/lib/common.sh'; \
         source '${REPO_ROOT}/lib/build.sh'; \
         _inspect_binpkg_upperdir '${UPPER_OPAQUE}'")"
    assert_eq "${mode}" "sync" \
        "trusted.overlay.opaque=y must be detected as sync"
    # Also verify end-to-end upload_mounted_binary_packages via user xattr.
    python3 -c "${SETXATTR_PY}" \
        "${UPPER_OPAQUE}/app-misc" "user.overlay.opaque"
    upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
        "${UPPER_OPAQUE}"
else
    upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
        "${UPPER_OPAQUE}"
fi
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "opaque dir upperdir must make 1 sync call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "sync ${TARGET_ROOT}/var/cache/binpkgs ${EXPECTED_REMOTE}" \
    "opaque dir upperdir must fall back to s3_rclone sync on merged mount"

# 8. CLI help and --skip-binhost-fix guard checks
for script in bootstrap.sh build.sh update.sh; do
    help_out="$("${REPO_ROOT}/bin/${script}" --help)"
    if [[ "${help_out}" != *"--skip-binhost-fix"* ]]; then
        printf 'FAIL: bin/%s --help missing --skip-binhost-fix\n' \
            "${script}" >&2
        exit 1
    fi
    if ! grep --quiet '\[\[ ! -f /var/cache/binpkgs/Packages \]\]' \
        "${REPO_ROOT}/bin/${script}"; then
        printf 'FAIL: bin/%s missing Packages existence check\n' \
            "${script}" >&2
        exit 1
    fi
done

# 9. Composite action passes --skip-binhost-fix by default
if ! grep --quiet 'args+=(--skip-binhost-fix)' \
    "${REPO_ROOT}/.github/actions/run-resumable-attempt/action.yml"; then
    printf 'FAIL: %s missing --skip-binhost-fix\n' \
        'run-resumable-attempt/action.yml' >&2
    exit 1
fi

printf 'ALL TESTS PASSED\n'
