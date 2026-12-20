#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "dirname"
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
    "Pre-emerge atoms (defaults to config/packages/pre without --packages)" \
    0 ""
cli_define_option "USEPKG_EXCLUDE" "-e|--usepkg-exclude" \
    "Binary packages to exclude" 0 ""
cli_define_flag "CLEAN_BINPKGS" "-c|--clean" \
    "Remove unused binary packages (conflicts with --packages)" 0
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
cli_define_flag "NO_JOBS" "--no-jobs" \
    "Disable parallel emerge jobs (force 1 instead of nproc)" 0
cli_define_flag "NO_RESUME_SAVE" "--no-resume-save" \
    "Skip resume snapshot upload on timeout and exit 124" 0

cli_parse "${@}"
validate_package_atoms "${PACKAGES}" "--packages"
validate_package_atoms "${PRE_PACKAGES}" "--pre-packages"
validate_package_atoms "${USEPKG_EXCLUDE}" "--usepkg-exclude"
if [[ -z "${PACKAGES//[[:space:]]/}" ]]; then
    PACKAGES="$(resolve_profile_packages "${PROFILE}")"
    validate_package_atoms "${PACKAGES}" "profile packages"
    if [[ -z "${PRE_PACKAGES//[[:space:]]/}" ]]; then
        PRE_PACKAGES="$(resolve_pre_packages)"
        validate_package_atoms "${PRE_PACKAGES}" "pre-packages"
    fi
elif (( CLEAN_BINPKGS == 1 )); then
    log_error "--clean cannot be used with --packages."
    exit 1
fi
readonly PROFILE PACKAGES PRE_PACKAGES USEPKG_EXCLUDE CLEAN_BINPKGS \
    SKIP_BINHOST_FIX TIMEOUT START_TIME RESUME_ID RESUME NO_JOBS \
    NO_RESUME_SAVE

# === Environment Preparation ===

init_stage_build "${NO_JOBS}" "${TIMEOUT}" "${START_TIME}" \
    "${PROFILE}" "${RESUME}" "${RESUME_ID}"

# === Build Packages ===

pre_packages_tokens=()
IFS=$' \t' read -r -a pre_packages_tokens <<< "${PRE_PACKAGES}"
quoted_pre_packages=""
if (( ${#pre_packages_tokens[@]} > 0 )); then
    printf -v quoted_pre_packages '%q ' "${pre_packages_tokens[@]}"
fi

packages_tokens=()
IFS=$' \t' read -r -a packages_tokens <<< "${PACKAGES}"
quoted_packages=""
if (( ${#packages_tokens[@]} > 0 )); then
    printf -v quoted_packages '%q ' "${packages_tokens[@]}"
fi

quoted_usepkg_exclude=""
printf -v quoted_usepkg_exclude '%q' "${USEPKG_EXCLUDE}"

# Emerge requested packages, clean unused dependencies, then rebuild
# reverse dependencies from source (--usepkg=n) to fix broken links.
# With --clean, remove old binary packages and refresh the binhost index.
build_exit=0
CHROOT_CRIU_RESUME="${RESUME}" \
CHROOT_TIMEOUT="$(get_remaining_timeout "${TIMEOUT}")" \
    chroot_run "${STAGE_DIR}" '
    if (( '"${SKIP_BINHOST_FIX}"' == 0 )) || \
        [[ ! -f /var/cache/binpkgs/Packages ]]; then
        emaint --fix binhost
    fi
    # Skip emerge when no pre-packages were provided.
    if (( '"${#pre_packages_tokens[@]}"' > 0 )); then
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            --usepkg-exclude='"${quoted_usepkg_exclude}"' \
            '"${quoted_pre_packages}"'
    fi
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
    emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
        --usepkg-exclude='"${quoted_usepkg_exclude}"' \
        app-portage/gentoolkit '"${quoted_packages}"'
    emerge --depclean
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        revdep-rebuild.sh -- \
        --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' --usepkg=n
    if (( '"${CLEAN_BINPKGS}"' == 1 )); then
        eclean-pkg --deep
        emaint --fix binhost
    fi
    ' || build_exit="${?}"

# === Cleanup & Upload ===

if (( build_exit == 124 )); then
    handle_build_timeout "${STAGE_DIR}" "${PROFILE}" \
        "${TIMEOUT}" "${RESUME_ID}" "${NO_RESUME_SAVE}"
elif (( build_exit != 0 )); then
    handle_build_failure "${STAGE_DIR}" "${PROFILE}" \
        "${RESUME_ID}" "${build_exit}"
fi

finish_stage_build "${STAGE_DIR}" "${PROFILE}" "${RESUME_ID}" ""
