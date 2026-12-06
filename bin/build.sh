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
    "Space-separated package atoms (defaults to config for --profile)" 0 ""
cli_define_option "PRE_PACKAGES" "-Q|--pre-packages" \
    "Package atoms to emerge before --packages" 0 ""
cli_define_option "USEPKG_EXCLUDE" "-e|--usepkg-exclude" \
    "Binary packages to exclude" 0 ""
cli_define_flag "CLEAN_BINPKGS" "-c|--clean" \
    "Remove old binary packages that are not installed" 0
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
if [[ -z "${PACKAGES//[[:space:]]/}" ]]; then
    PACKAGES="$(resolve_profile_packages "${PROFILE}")"
    if [[ -z "${PRE_PACKAGES//[[:space:]]/}" ]]; then
        PRE_PACKAGES="$(resolve_pre_packages)"
    fi
elif (( CLEAN_BINPKGS == 1 )); then
    log_error "--clean cannot be used with --packages."
    exit 1
fi
readonly PROFILE PACKAGES PRE_PACKAGES USEPKG_EXCLUDE CLEAN_BINPKGS \
    SKIP_BINHOST_FIX TIMEOUT START_TIME RESUME_ID RESUME JOBS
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

# === Build Packages ===

# Emerge requested packages, rebuild reverse dependencies from source
# (--usepkg=n) to fix broken links, then clean unused dependencies.
# With --clean, remove old binary packages and refresh the binhost index.
build_exit=0
CHROOT_TIMEOUT="$(get_remaining_timeout "${TIMEOUT}")" \
    chroot_run "${STAGE_DIR}" '
    if (( '"${SKIP_BINHOST_FIX}"' == 0 )); then
        emaint --fix binhost
    fi
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
    emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
        --usepkg-exclude="'"${USEPKG_EXCLUDE}"'" \
        app-portage/gentoolkit
    # Strip whitespace so empty or comment-only inputs skip emerge.
    if [[ -n "'"${PRE_PACKAGES//[[:space:]]/}"'" ]]; then
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            --usepkg-exclude="'"${USEPKG_EXCLUDE}"'" \
            '"${PRE_PACKAGES}"'
    fi
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
    emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
        --usepkg-exclude="'"${USEPKG_EXCLUDE}"'" \
        '"${PACKAGES}"'
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        revdep-rebuild.sh -- \
        --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' --usepkg=n
    emerge --depclean
    if (( '"${CLEAN_BINPKGS}"' == 1 )); then
        eclean-pkg --deep
        emaint --fix binhost
    fi
    ' || build_exit="${?}"

# === Cleanup & Upload ===

if (( build_exit == 124 )); then
    handle_build_timeout "${STAGE_DIR}" "${PROFILE}" \
        "${TIMEOUT}" "${RESUME_ID}"
elif (( build_exit != 0 )); then
    handle_build_failure "${STAGE_DIR}" "${PROFILE}" \
        "${RESUME_ID}" "${build_exit}"
fi

finish_stage_build "${STAGE_DIR}" "${PROFILE}" "${RESUME_ID}" ""
