#!/usr/bin/env bash
set -euo pipefail

# Workaround for stripping carriage return characters from GitHub
# Actions environment variables set via the web interface.
IFS="," read -r -a preserve_vars <<< "${SUDO_PRESERVE_ENV}"
for var in "${preserve_vars[@]}"; do
    var="${var//[[:space:]]/}"
    if [[ -z "${var}" ]]; then
        continue
    fi
    if [[ -v "${var}" ]]; then
        # shellcheck disable=SC2178 # Nameref updates env var by name.
        declare -n ref="${var}"
        ref="${ref//$'\r'/}"
    fi
done
unset -n ref

required_commands=(
    "rm"
    "sed"
    "sudo"
    "tr"
)

source lib/core.sh
check_required_commands

# Workaround for missing `/run/user/0`.
sudo mkdir --mode="0700" --parents "/run/user/0"
rm --force "${RESUME_STAGE_FILE}"

normalize_atoms() {
    sed 's/#.*//; s/\r//' <<< "${1}" | tr '\n' ' '
}

args=(
    --profile="${TARGET_PROFILE}"
    --start-time="${JOB_START_TIME}"
    --timeout="${BUILD_TIMEOUT}"
)
if [[ "${NO_JOBS}" == "true" ]]; then
    args+=(--no-jobs)
fi
if [[ "${GITHUB_HOSTED}" == "true" ]]; then
    args+=(--resume-id="${GITHUB_RUN_ID}")
    if [[ "${ALLOW_RESUME_SAVE}" != "true" ]]; then
        args+=(--no-resume-save)
    fi
fi
if (( ATTEMPT_NUM > 1 )); then
    args+=(--resume)
fi
if [[ "${FIX_BINHOST}" != "true" ]]; then
    args+=(--skip-binhost-fix)
fi

case "${MODE}" in
    bootstrap)
        if [[ -n "${SEED_ARCH}" ]]; then
            args+=(--arch="${SEED_ARCH}")
        fi
        if [[ -n "${SEED_NAME}" ]]; then
            args+=(--name="${SEED_NAME}")
        fi
        if [[ -n "${SEED_STAGE}" ]]; then
            args+=(--seed-stage="${SEED_STAGE}")
        fi
        if [[ "${WORKAROUND}" == "true" ]]; then
            args+=(--workaround)
        fi
        script="bin/bootstrap.sh"
        ;;
    build)
        pkgs="$(normalize_atoms "${INPUT_PACKAGES}")"
        pre_pkgs="$(normalize_atoms "${INPUT_PRE_PACKAGES}")"
        exclude_pkgs="$(normalize_atoms "${BUILD_USEPKG_EXCLUDE}")"
        validate_package_atoms "${pkgs}" "packages"
        validate_package_atoms "${pre_pkgs}" "pre_packages"
        validate_package_atoms "${exclude_pkgs}" "usepkg_exclude"
        if [[ -n "${pkgs//[[:space:]]/}" ]]; then
            args+=(--packages="${pkgs}")
        fi
        if [[ -n "${pre_pkgs//[[:space:]]/}" ]]; then
            args+=(--pre-packages="${pre_pkgs}")
        fi
        args+=(
            --usepkg-exclude="${exclude_pkgs}"
        )
        if [[ "${CLEAN_BINPKGS}" == "true" ]]; then
            args+=(--clean)
        fi
        script="bin/build.sh"
        ;;
    update)
        pkgs="$(normalize_atoms "${INPUT_PACKAGES}")"
        exclude_pkgs="$(normalize_atoms "${BUILD_USEPKG_EXCLUDE}")"
        validate_package_atoms "${pkgs}" "packages"
        validate_package_atoms "${exclude_pkgs}" "usepkg_exclude"
        args+=(
            --packages="${pkgs}"
            --usepkg-exclude="${exclude_pkgs}"
        )
        if [[ "${SKIP_SYSTEM}" == "true" ]]; then
            args+=(--skip-system)
        fi
        script="bin/update.sh"
        ;;
    *)
        log_error "Unknown mode: ${MODE}"
        exit 1
        ;;
esac

script_exit=0
sudo --preserve-env="${SUDO_PRESERVE_ENV}" "${script}" "${args[@]}" \
    || script_exit="${?}"

if [[ "${GITHUB_HOSTED}" == "true" && -s "${RESUME_STAGE_FILE}" ]]; then
    resume_stage="$(tr --delete '\r\n' < "${RESUME_STAGE_FILE}")"
    rm --force "${RESUME_STAGE_FILE}" 2> /dev/null || true
    echo "has_resume=true" >> "${GITHUB_OUTPUT}"
    echo "resume_stage=${resume_stage}" >> "${GITHUB_OUTPUT}"
else
    rm --force "${RESUME_STAGE_FILE}" 2> /dev/null || true
    echo "has_resume=false" >> "${GITHUB_OUTPUT}"
    echo "resume_stage=" >> "${GITHUB_OUTPUT}"
fi

exit "${script_exit}"
