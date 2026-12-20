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
COPY_FLAGS="--no-check-dest --no-traverse"

CALL_LOG="${TMP_DIR}/rclone_calls.log"
MANIFEST_DIR="${TMP_DIR}/manifests"
mkdir --parents "${MANIFEST_DIR}"
CALL_COUNT=0
LAST_MANIFEST_PATH=""
s3_rclone() {
    local IFS=' '
    CALL_COUNT=$(( CALL_COUNT + 1 ))
    printf '%s\n' "$*" >> "${CALL_LOG}"
    local prev="" arg
    for arg in "$@"; do
        if [[ "${prev}" == "--files-from-raw" ]]; then
            LAST_MANIFEST_PATH="${arg}"
            if [[ -f "${arg}" ]]; then
                cp "${arg}" "${MANIFEST_DIR}/call_${CALL_COUNT}.txt"
            fi
        fi
        prev="${arg}"
    done
}

reset_log() {
    : > "${CALL_LOG}"
    CALL_COUNT=0
    LAST_MANIFEST_PATH=""
    rm --force "${MANIFEST_DIR}"/call_*.txt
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
BINPKGS_HOST_DIR="${TMP_DIR}/host_binpkgs"
HOST_MERGED="${BINPKGS_HOST_DIR}/merged"
mkdir --parents "${TARGET_ROOT}" "${HOST_MERGED}"
# Intentionally do NOT create ${TARGET_ROOT}/var/cache/binpkgs so every upload
# mode proves it works after the chroot bind mount is detached.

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

# 3. Additive upperdir (archives + Packages) -> copy --no-check-dest
#    --no-traverse, archives before Packages, never sync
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
    "copy --exclude /Packages ${COPY_FLAGS} ${UPPER_BOTH} ${EXPECTED_REMOTE}" \
    "first call must upload binary archives excluding /Packages"
assert_eq "$(sed --quiet '2p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_BOTH}/Packages ${EXPECTED_REMOTE}" \
    "second call must upload Packages index"

# 4. Additive upperdir (archives only, no Packages) -> single delta copy
UPPER_FILES="${TMP_DIR}/upper_files"
mkdir --parents "${UPPER_FILES}/sys-libs"
printf 'pkgdata\n' > "${UPPER_FILES}/sys-libs/bar-2.0-1.gpkg.tar"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" "${UPPER_FILES}"
assert_no_sync "additive upperdir (archives only)"
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "additive upperdir without Packages must make 1 copy call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_FILES} ${EXPECTED_REMOTE}" \
    "archives-only upperdir must run copy --no-check-dest --no-traverse"

# 5. Additive upperdir (Packages only) -> single delta copy on Packages
UPPER_PKGS="${TMP_DIR}/upper_pkgs"
mkdir --parents "${UPPER_PKGS}"
printf 'PACKAGES\n' > "${UPPER_PKGS}/Packages"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" "${UPPER_PKGS}"
assert_no_sync "additive upperdir (Packages only)"
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "Packages-only upperdir must make 1 copy call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_PKGS}/Packages ${EXPECTED_REMOTE}" \
    "Packages-only upperdir must copy Packages directly"

# Whiteout helper: uses real mknod when CAP_MKNOD is available, otherwise
# simulates (0,0) char devices via a PYTHONPATH sitecustomize.py wrapper.
MOCK_PY="${TMP_DIR}/mock_whiteout_py"
whiteout_pypath=""
ensure_whiteout_mock() {
    if [[ -n "${whiteout_pypath}" ]]; then
        return 0
    fi
    mkdir --parents "${MOCK_PY}"
    cat > "${MOCK_PY}/sitecustomize.py" <<'PYEOF'
import os
import stat

_targets = {
    os.path.normpath(p)
    for p in os.environ.get("TEST_WHITEOUT_PATH", "").split(":")
    if p
}
_orig_lstat = os.lstat


class _WhiteoutStat:
    def __init__(self, st):
        self.st_mode = stat.S_IFCHR
        self.st_rdev = os.makedev(0, 0)
        self._st = st


def _patched_lstat(path, *args, **kwargs):
    st = _orig_lstat(path, *args, **kwargs)
    if os.path.normpath(path) in _targets:
        return _WhiteoutStat(st)
    return st


os.lstat = _patched_lstat
PYEOF
    whiteout_pypath="${MOCK_PY}"
}

make_whiteout() {
    local target="${1}"
    if mknod "${target}" c 0 0 2> /dev/null || \
        sudo -n mknod "${target}" c 0 0 2> /dev/null; then
        return 0
    fi
    printf '' > "${target}"
    ensure_whiteout_mock
}

run_with_whiteouts() {
    local whiteout_paths="${1}"
    shift
    if [[ -n "${whiteout_pypath}" ]]; then
        PYTHONPATH="${whiteout_pypath}" \
            TEST_WHITEOUT_PATH="${whiteout_paths}" \
            upload_mounted_binary_packages "$@"
    else
        upload_mounted_binary_packages "$@"
    fi
}

# 6. File whiteout + Packages -> copy Packages then targeted delete, never sync
UPPER_WHITEOUT="${TMP_DIR}/upper_whiteout"
mkdir --parents "${UPPER_WHITEOUT}/app-misc"
printf 'PACKAGES\n' > "${UPPER_WHITEOUT}/Packages"
WHITEOUT_PATH="${UPPER_WHITEOUT}/app-misc/old-1.0-1.gpkg.tar"
make_whiteout "${WHITEOUT_PATH}"
reset_log
run_with_whiteouts "${WHITEOUT_PATH}" \
    "${TARGET_ROOT}" "${PROFILE}" "${UPPER_WHITEOUT}"
assert_no_sync "file whiteout + Packages"
assert_eq "$(wc --lines < "${CALL_LOG}")" "2" \
    "file whiteout + Packages must make 2 calls"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_WHITEOUT}/Packages ${EXPECTED_REMOTE}" \
    "first call must upload Packages index"
call2="$(sed --quiet '2p' "${CALL_LOG}")"
if [[ "${call2}" != \
    "delete --files-from-raw "*" --no-traverse ${EXPECTED_REMOTE}" ]]; then
    printf 'FAIL: second call must run targeted delete\n  actual: %s\n' \
        "${call2}" >&2
    exit 1
fi
assert_eq "$(cat "${MANIFEST_DIR}/call_2.txt")" \
    "app-misc/old-1.0-1.gpkg.tar" \
    "delete manifest must contain whiteout relative path"
if [[ -e "${LAST_MANIFEST_PATH}" ]]; then
    printf 'FAIL: temp manifest not removed: %s\n' \
        "${LAST_MANIFEST_PATH}" >&2
    exit 1
fi

# 7. Whiteouts with new archives + Packages -> copy archives, copy Packages,
#    then delete whiteouts, never sync
UPPER_MIXED="${TMP_DIR}/upper_mixed"
mkdir --parents "${UPPER_MIXED}/app-misc" "${UPPER_MIXED}/sys-libs"
printf 'newpkg\n' > "${UPPER_MIXED}/sys-libs/new-2.0-1.gpkg.tar"
printf 'PACKAGES\n' > "${UPPER_MIXED}/Packages"
MIXED_WHITEOUT="${UPPER_MIXED}/app-misc/old-1.0-1.gpkg.tar"
make_whiteout "${MIXED_WHITEOUT}"
reset_log
run_with_whiteouts "${MIXED_WHITEOUT}" \
    "${TARGET_ROOT}" "${PROFILE}" "${UPPER_MIXED}"
assert_no_sync "whiteouts with new archives + Packages"
assert_eq "$(wc --lines < "${CALL_LOG}")" "3" \
    "whiteout + new archives + Packages must make 3 calls"
call1="$(sed --quiet '1p' "${CALL_LOG}")"
copy_suffix="${COPY_FLAGS} ${UPPER_MIXED} ${EXPECTED_REMOTE}"
if [[ "${call1}" != "copy --files-from-raw "*" ${copy_suffix}" ]]; then
    printf 'FAIL: first call must copy upload manifest\n  actual: %s\n' \
        "${call1}" >&2
    exit 1
fi
assert_eq "$(cat "${MANIFEST_DIR}/call_1.txt")" \
    "sys-libs/new-2.0-1.gpkg.tar" \
    "upload manifest must contain only new archive"
assert_eq "$(sed --quiet '2p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_MIXED}/Packages ${EXPECTED_REMOTE}" \
    "second call must upload Packages index"
call3="$(sed --quiet '3p' "${CALL_LOG}")"
if [[ "${call3}" != \
    "delete --files-from-raw "*" --no-traverse ${EXPECTED_REMOTE}" ]]; then
    printf 'FAIL: third call must run targeted delete\n  actual: %s\n' \
        "${call3}" >&2
    exit 1
fi
assert_eq "$(cat "${MANIFEST_DIR}/call_3.txt")" \
    "app-misc/old-1.0-1.gpkg.tar" \
    "delete manifest must contain whiteout relative path"

# 8. Whiteouts only (no archives, no Packages) -> single targeted delete
UPPER_DEL_ONLY="${TMP_DIR}/upper_del_only"
mkdir --parents "${UPPER_DEL_ONLY}/app-misc"
DEL_ONLY_WHITEOUT="${UPPER_DEL_ONLY}/app-misc/pruned-1.0-1.gpkg.tar"
make_whiteout "${DEL_ONLY_WHITEOUT}"
reset_log
run_with_whiteouts "${DEL_ONLY_WHITEOUT}" \
    "${TARGET_ROOT}" "${PROFILE}" "${UPPER_DEL_ONLY}"
assert_no_sync "whiteouts only"
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "whiteouts-only upperdir must make 1 delete call"
call1="$(sed --quiet '1p' "${CALL_LOG}")"
if [[ "${call1}" != \
    "delete --files-from-raw "*" --no-traverse ${EXPECTED_REMOTE}" ]]; then
    printf 'FAIL: whiteouts-only call must run targeted delete\n'\
'  actual: %s\n' "${call1}" >&2
    exit 1
fi
assert_eq "$(cat "${MANIFEST_DIR}/call_1.txt")" \
    "app-misc/pruned-1.0-1.gpkg.tar" \
    "whiteouts-only delete manifest must contain whiteout path"

# 9. Directory whiteout backed by lowerdir -> expands lowerdir descendants
LOWER_DIR="${TMP_DIR}/lower_dir"
mkdir --parents "${LOWER_DIR}/app-misc/oldcat/sub"
printf 'a\n' > "${LOWER_DIR}/app-misc/oldcat/a-1.0-1.gpkg.tar"
printf 'b\n' > "${LOWER_DIR}/app-misc/oldcat/sub/b-2.0-1.gpkg.tar"
UPPER_DIR_WO="${TMP_DIR}/upper_dir_wo"
mkdir --parents "${UPPER_DIR_WO}/app-misc"
DIR_WHITEOUT="${UPPER_DIR_WO}/app-misc/oldcat"
make_whiteout "${DIR_WHITEOUT}"
reset_log
run_with_whiteouts "${DIR_WHITEOUT}" \
    "${TARGET_ROOT}" "${PROFILE}" "${UPPER_DIR_WO}" "${LOWER_DIR}"
assert_no_sync "directory whiteout backed by lowerdir"
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "directory whiteout must make 1 delete call"
expected_dir_deletes="$(printf '%s\n%s' \
    "app-misc/oldcat/a-1.0-1.gpkg.tar" \
    "app-misc/oldcat/sub/b-2.0-1.gpkg.tar")"
assert_eq "$(cat "${MANIFEST_DIR}/call_1.txt")" "${expected_dir_deletes}" \
    "directory whiteout must expand all lowerdir descendant files"

# 10. Unsafe path (newline in filename) -> fallback to sync --fast-list
UPPER_UNSAFE="${TMP_DIR}/upper_unsafe"
mkdir --parents "${UPPER_UNSAFE}/app-misc"
printf 'bad\n' > "${UPPER_UNSAFE}/app-misc/bad"$'\n'"name.gpkg.tar"
reset_log
sync_fallback_out="$(upload_mounted_binary_packages \
    "${TARGET_ROOT}" "${PROFILE}" "${UPPER_UNSAFE}")"
if [[ "${sync_fallback_out}" != \
    *"Delta inspection fell back to full sync for"* ]] || \
    [[ "${sync_fallback_out}" == \
    *"Opaque directories or unsafe paths detected in"* ]]; then
    printf 'FAIL: unexpected sync fallback log:\n%s\n' \
        "${sync_fallback_out}" >&2
    exit 1
fi
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "unsafe path must make 1 sync call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "sync --fast-list ${HOST_MERGED} ${EXPECTED_REMOTE}" \
    "unsafe path must fall back to s3_rclone sync --fast-list on host merged"

# 11. Opaque directory without lowerdir -> fallback to sync --fast-list
UPPER_OPAQUE="${TMP_DIR}/upper_opaque"
mkdir --parents "${UPPER_OPAQUE}/app-misc"
SETXATTR_PY='import os, sys; os.setxattr(sys.argv[1], sys.argv[2], b"y")'
set_opaque_dir() {
    local target="${1}"
    if (( EUID == 0 )); then
        python3 -c "${SETXATTR_PY}" "${target}" "trusted.overlay.opaque"
    else
        python3 -c "${SETXATTR_PY}" "${target}" "user.overlay.opaque"
    fi
}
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
        "trusted.overlay.opaque=y without lowerdir must be detected as sync"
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
    "opaque dir without lowerdir must make 1 sync call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "sync --fast-list ${HOST_MERGED} ${EXPECTED_REMOTE}" \
    "opaque dir without lowerdir must fall back to s3_rclone sync --fast-list"

# 12. Opaque dir with lowerdir: delete old, replace existing, add new + Packages
LOWER_OPQ="${TMP_DIR}/lower_opq"
mkdir --parents "${LOWER_OPQ}/app-misc/sub" "${LOWER_OPQ}/sys-libs"
printf 'old\n' > "${LOWER_OPQ}/app-misc/old-1.0-1.gpkg.tar"
printf 'oldsub\n' > "${LOWER_OPQ}/app-misc/sub/oldsub-1.0-1.gpkg.tar"
printf 'orig\n' > "${LOWER_OPQ}/app-misc/replace-1.0-1.gpkg.tar"
printf 'keep\n' > "${LOWER_OPQ}/sys-libs/untouched-1.0-1.gpkg.tar"
UPPER_OPQ="${TMP_DIR}/upper_opq"
mkdir --parents "${UPPER_OPQ}/app-misc"
set_opaque_dir "${UPPER_OPQ}/app-misc"
printf 'replaced\n' > "${UPPER_OPQ}/app-misc/replace-1.0-1.gpkg.tar"
printf 'new\n' > "${UPPER_OPQ}/app-misc/new-2.0-1.gpkg.tar"
printf 'PACKAGES\n' > "${UPPER_OPQ}/Packages"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
    "${UPPER_OPQ}" "${LOWER_OPQ}"
assert_no_sync "opaque dir with lowerdir (delete + replace + add + Packages)"
assert_eq "$(wc --lines < "${CALL_LOG}")" "3" \
    "opaque dir with uploads, Packages, and deletes must make 3 calls"
call1="$(sed --quiet '1p' "${CALL_LOG}")"
copy_suffix="${COPY_FLAGS} ${UPPER_OPQ} ${EXPECTED_REMOTE}"
if [[ "${call1}" != "copy --files-from-raw "*" ${copy_suffix}" ]]; then
    printf 'FAIL: first call must copy upload manifest\n  actual: %s\n' \
        "${call1}" >&2
    exit 1
fi
expected_opq_uploads="$(printf '%s\n%s' \
    "app-misc/new-2.0-1.gpkg.tar" \
    "app-misc/replace-1.0-1.gpkg.tar")"
assert_eq "$(cat "${MANIFEST_DIR}/call_1.txt")" "${expected_opq_uploads}" \
    "opaque dir upload manifest must contain new and replaced archives"
assert_eq "$(sed --quiet '2p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_OPQ}/Packages ${EXPECTED_REMOTE}" \
    "second call must upload Packages index before deletes"
call3="$(sed --quiet '3p' "${CALL_LOG}")"
if [[ "${call3}" != \
    "delete --files-from-raw "*" --no-traverse ${EXPECTED_REMOTE}" ]]; then
    printf 'FAIL: third call must run targeted delete\n  actual: %s\n' \
        "${call3}" >&2
    exit 1
fi
expected_opq_deletes="$(printf '%s\n%s' \
    "app-misc/old-1.0-1.gpkg.tar" \
    "app-misc/sub/oldsub-1.0-1.gpkg.tar")"
assert_eq "$(cat "${MANIFEST_DIR}/call_3.txt")" "${expected_opq_deletes}" \
    "opaque dir delete manifest must exclude surviving and untouched files"

# 13. Opaque dir over empty/missing lowerdir subtrees -> additive copy, no sync
LOWER_OPQ_EMPTY="${TMP_DIR}/lower_opq_empty"
mkdir --parents "${LOWER_OPQ_EMPTY}/app-empty" "${LOWER_OPQ_EMPTY}/sys-libs"
printf 'keep\n' > "${LOWER_OPQ_EMPTY}/sys-libs/untouched-1.0-1.gpkg.tar"
UPPER_OPQ_EMPTY="${TMP_DIR}/upper_opq_empty"
mkdir --parents "${UPPER_OPQ_EMPTY}/app-empty" "${UPPER_OPQ_EMPTY}/app-new"
set_opaque_dir "${UPPER_OPQ_EMPTY}/app-empty"
set_opaque_dir "${UPPER_OPQ_EMPTY}/app-new"
printf 'added\n' > "${UPPER_OPQ_EMPTY}/app-new/added-1.0-1.gpkg.tar"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
    "${UPPER_OPQ_EMPTY}" "${LOWER_OPQ_EMPTY}"
assert_no_sync "opaque dir over empty/missing lowerdir subtrees"
assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
    "opaque dir with no lowerdir deletions must make 1 copy call"
assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_OPQ_EMPTY} ${EXPECTED_REMOTE}" \
    "opaque dir with only new files must run copy --no-check-dest --no-traverse"

# 14. Nested opaque dirs and opaque dir replacing lowerdir file/symlink
LOWER_NESTED="${TMP_DIR}/lower_nested"
mkdir --parents "${LOWER_NESTED}/app-misc/nested"
printf 'oldtop\n' > "${LOWER_NESTED}/app-misc/old-top-1.0-1.gpkg.tar"
printf 'oldnest\n' > "${LOWER_NESTED}/app-misc/nested/old-nest-1.0-1.gpkg.tar"
printf 'file\n' > "${LOWER_NESTED}/replaced-file"
ln --symbolic "replaced-file" "${LOWER_NESTED}/replaced-link"
UPPER_NESTED="${TMP_DIR}/upper_nested"
mkdir --parents "${UPPER_NESTED}/app-misc/nested" \
    "${UPPER_NESTED}/replaced-file" "${UPPER_NESTED}/replaced-link"
set_opaque_dir "${UPPER_NESTED}/app-misc"
set_opaque_dir "${UPPER_NESTED}/app-misc/nested"
set_opaque_dir "${UPPER_NESTED}/replaced-file"
set_opaque_dir "${UPPER_NESTED}/replaced-link"
printf 'kept\n' > "${UPPER_NESTED}/app-misc/nested/kept-1.0-1.gpkg.tar"
printf 'child\n' > "${UPPER_NESTED}/replaced-file/child-1.0-1.gpkg.tar"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
    "${UPPER_NESTED}" "${LOWER_NESTED}"
assert_no_sync "nested opaque dirs and file/symlink replacement"
assert_eq "$(wc --lines < "${CALL_LOG}")" "2" \
    "nested opaque dirs without Packages must make 2 calls"
expected_nested_uploads="$(printf '%s\n%s' \
    "app-misc/nested/kept-1.0-1.gpkg.tar" \
    "replaced-file/child-1.0-1.gpkg.tar")"
assert_eq "$(cat "${MANIFEST_DIR}/call_1.txt")" "${expected_nested_uploads}" \
    "nested opaque dir upload manifest must match surviving upperdir files"
expected_nested_deletes="$(printf '%s\n%s\n%s\n%s' \
    "app-misc/nested/old-nest-1.0-1.gpkg.tar" \
    "app-misc/old-top-1.0-1.gpkg.tar" \
    "replaced-file" \
    "replaced-link")"
assert_eq "$(cat "${MANIFEST_DIR}/call_2.txt")" "${expected_nested_deletes}" \
    "nested opaque delete manifest must include replaced file/symlink once"

# 15. Opaque upperdir root with upperdir/Packages -> Packages uploaded, not del
LOWER_ROOT_OPQ="${TMP_DIR}/lower_root_opq"
mkdir --parents "${LOWER_ROOT_OPQ}/app-misc"
printf 'OLD_PKGS\n' > "${LOWER_ROOT_OPQ}/Packages"
printf 'old\n' > "${LOWER_ROOT_OPQ}/app-misc/old-1.0-1.gpkg.tar"
UPPER_ROOT_OPQ="${TMP_DIR}/upper_root_opq"
mkdir --parents "${UPPER_ROOT_OPQ}/app-misc"
set_opaque_dir "${UPPER_ROOT_OPQ}"
printf 'NEW_PKGS\n' > "${UPPER_ROOT_OPQ}/Packages"
printf 'new\n' > "${UPPER_ROOT_OPQ}/app-misc/new-2.0-1.gpkg.tar"
reset_log
upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
    "${UPPER_ROOT_OPQ}" "${LOWER_ROOT_OPQ}"
assert_no_sync "opaque upperdir root with Packages"
assert_eq "$(wc --lines < "${CALL_LOG}")" "3" \
    "opaque root with new archive, Packages, and old archive must make 3 calls"
assert_eq "$(cat "${MANIFEST_DIR}/call_1.txt")" \
    "app-misc/new-2.0-1.gpkg.tar" \
    "opaque root upload manifest must contain new archive"
assert_eq "$(sed --quiet '2p' "${CALL_LOG}")" \
    "copy ${COPY_FLAGS} ${UPPER_ROOT_OPQ}/Packages ${EXPECTED_REMOTE}" \
    "opaque root must upload Packages before deletes"
assert_eq "$(cat "${MANIFEST_DIR}/call_3.txt")" \
    "app-misc/old-1.0-1.gpkg.tar" \
    "opaque root delete manifest must exclude Packages"

# 16. Unreadable lowerdir under opaque dir -> fallback to sync --fast-list
if (( EUID != 0 )); then
    LOWER_UNREAD="${TMP_DIR}/lower_unread"
    mkdir --parents "${LOWER_UNREAD}/app-misc"
    printf 'old\n' > "${LOWER_UNREAD}/app-misc/old-1.0-1.gpkg.tar"
    UPPER_UNREAD="${TMP_DIR}/upper_unread"
    mkdir --parents "${UPPER_UNREAD}/app-misc"
    set_opaque_dir "${UPPER_UNREAD}/app-misc"
    chmod 000 "${LOWER_UNREAD}/app-misc"
    reset_log
    upload_mounted_binary_packages "${TARGET_ROOT}" "${PROFILE}" \
        "${UPPER_UNREAD}" "${LOWER_UNREAD}"
    chmod 755 "${LOWER_UNREAD}/app-misc"
    assert_eq "$(wc --lines < "${CALL_LOG}")" "1" \
        "unreadable lowerdir must make 1 sync call"
    assert_eq "$(sed --quiet '1p' "${CALL_LOG}")" \
        "sync --fast-list ${HOST_MERGED} ${EXPECTED_REMOTE}" \
        "unreadable lowerdir must fall back to s3_rclone sync --fast-list"
fi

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
    "${REPO_ROOT}/.github/actions/run-resumable-attempt/run-attempt.sh"; then
    printf 'FAIL: %s missing --skip-binhost-fix\n' \
        'run-resumable-attempt/run-attempt.sh' >&2
    exit 1
fi

printf 'ALL TESTS PASSED\n'
