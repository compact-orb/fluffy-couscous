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
cli_define_flag "NO_JOBS" "--no-jobs" \
    "Disable parallel emerge jobs (force 1 instead of nproc)" 0
cli_define_flag "NO_RESUME_SAVE" "--no-resume-save" \
    "Skip resume snapshot upload on timeout and exit 124" 0

cli_parse "${@}"
validate_package_atoms "${PACKAGES}" "--packages"
validate_package_atoms "${USEPKG_EXCLUDE}" "--usepkg-exclude"
readonly PROFILE PACKAGES USEPKG_EXCLUDE SKIP_SYSTEM SKIP_BINHOST_FIX \
    TIMEOUT START_TIME RESUME_ID RESUME NO_JOBS NO_RESUME_SAVE

# === Environment Preparation ===

init_stage_build "${NO_JOBS}" "${TIMEOUT}" "${START_TIME}" \
    "${PROFILE}" "${RESUME}" "${RESUME_ID}"

# === System Update ===

packages_tokens=()
IFS=$' \t' read -r -a packages_tokens <<< "${PACKAGES}"
quoted_packages=""
if (( ${#packages_tokens[@]} > 0 )); then
    printf -v quoted_packages '%q ' "${packages_tokens[@]}"
fi

quoted_usepkg_exclude=""
printf -v quoted_usepkg_exclude '%q' "${USEPKG_EXCLUDE}"

# Optionally emerge oneshot packages first, then update @system unless
# --skip-system is set. Run @preserved-rebuild and a second depclean only when
# Portage recorded preserved libraries.
build_exit=0
CHROOT_CRIU_RESUME="${RESUME}" \
CHROOT_TIMEOUT="$(get_remaining_timeout "${TIMEOUT}")" \
    chroot_run "${STAGE_DIR}" '
    if (( '"${SKIP_BINHOST_FIX}"' == 0 )) || \
        [[ ! -f /var/cache/binpkgs/Packages ]]; then
        emaint --fix binhost
    fi
    # Skip emerge when no packages were provided.
    if (( '"${#packages_tokens[@]}"' > 0 )); then
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            --oneshot \
            --usepkg-exclude='"${quoted_usepkg_exclude}"' '"${quoted_packages}"'
    fi
    if (( '"${SKIP_SYSTEM}"' == 0 )); then
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            --usepkg-exclude='"${quoted_usepkg_exclude}"' \
            --deep --newuse --update @system
    fi
    emerge --depclean
    preserved_registry="/var/lib/portage/preserved_libs_registry"
    preserved_state=""
    if [[ -s "${preserved_registry}" ]]; then
        preserved_state="$(tr --delete "[:space:]" < "${preserved_registry}")"
    fi
    if [[ -n "${preserved_state}" && "${preserved_state}" != "{}" ]]; then
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            @preserved-rebuild
        emerge --depclean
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

finish_stage_build "${STAGE_DIR}" "${PROFILE}" "${RESUME_ID}" "stage3"
