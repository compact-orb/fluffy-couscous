#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "dirname"
    "nproc"
    "realpath"
)

source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/common.sh")"
source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/build.sh")"

cli_define_option "PROFILE" "-p|--profile" \
    "Profile in repository:profile format" 1
cli_define_option "PACKAGES" "-P|--packages" \
    "Space-separated package atoms to emerge oneshot" 0 ""
cli_define_option "USEPKG_EXCLUDE" "-e|--usepkg-exclude" \
    "Binary packages to exclude" 0 ""
cli_define_flag "SKIP_SYSTEM" "-s|--skip-system" \
    "Skip @system update" 0
cli_define_flag "SKIP_BINHOST_FIX" "--skip-binhost-fix" \
    "Skip initial emaint --fix binhost" 0
cli_define_option "TIMEOUT" "-t|--timeout" \
    "Timeout duration for emerge (e.g. 330m)" 0 ""
cli_define_option "START_TIME" "--start-time" \
    "Job start epoch timestamp in seconds" 0 ""
cli_define_option "RESUME_ID" "-r|--resume-id" \
    "Unique ID for resume snapshots" 0 ""
cli_define_flag "RESUME" "-R|--resume" \
    "Resume build from a saved snapshot" 0
cli_define_flag "JOBS" "-j|--jobs" \
    "Enable parallel emerge jobs using nproc (defaults to 1)" 0

cli_parse "${@}"
readonly PROFILE PACKAGES USEPKG_EXCLUDE SKIP_SYSTEM SKIP_BINHOST_FIX \
    TIMEOUT START_TIME RESUME_ID RESUME JOBS
init_timeout_deadline "${TIMEOUT}" "${START_TIME}"

emerge_jobs=1
if (( JOBS == 1 )); then
    emerge_jobs="$(nproc)"
fi
readonly emerge_jobs
cpus="$(nproc)"
make_jobs=$(( cpus > 1 ? cpus - 1 : 1 ))
readonly cpus make_jobs

check_root
check_required_commands
readonly STAGE_DIR="${BUILD_DIR}/stage"

# === Environment Preparation ===

prepare_stage_environment "${STAGE_DIR}" "${PROFILE}" \
    "${RESUME}" "${RESUME_ID}"

# === System Update ===

# Optionally emerge oneshot packages first, then update @system unless
# --skip-system is set. Run @preserved-rebuild for library soname changes
# before the final depclean.
build_exit=0
CHROOT_TIMEOUT="$(get_remaining_timeout "${TIMEOUT}")" \
    chroot_run "${STAGE_DIR}" '
    if (( '"${SKIP_BINHOST_FIX}"' == 0 )); then
        emaint --fix binhost
    fi
    # Strip whitespace so empty or comment-only inputs skip emerge.
    if [[ -n "'"${PACKAGES//[[:space:]]/}"'" ]]; then
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            --oneshot \
            --usepkg-exclude="'"${USEPKG_EXCLUDE}"'" \
            '"${PACKAGES}"'
    fi
    if (( '"${SKIP_SYSTEM}"' == 0 )); then
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            --usepkg-exclude="'"${USEPKG_EXCLUDE}"'" \
            --deep --newuse --update @system
    fi
    emerge --depclean
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
    emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
        @preserved-rebuild
    emerge --depclean
    ' || build_exit="${?}"

# === Cleanup & Upload ===

if (( build_exit == 124 )); then
    handle_build_timeout "${STAGE_DIR}" "${PROFILE}" \
        "${TIMEOUT}" "${RESUME_ID}"
elif (( build_exit != 0 )); then
    handle_build_failure "${STAGE_DIR}" "${PROFILE}" \
        "${RESUME_ID}" "${build_exit}"
fi

finish_stage_build "${STAGE_DIR}" "${PROFILE}" "${RESUME_ID}" "stage3"
