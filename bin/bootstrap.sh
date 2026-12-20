#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# === CLI Arguments & Setup ===

required_commands=(
    "dirname"
    "mv"
    "realpath"
)

source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/common.sh")"
source "$(realpath \
    "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../lib/build.sh")"

cli_define_option "SEED_ARCH" "-a|--arch" \
    "Stage seed architecture (defaults from --profile)" 0 ""
cli_define_option "SEED_NAME" "-n|--name" \
    "Stage seed name (default: stage3-<arch>-systemd for arm64/amd64)" 0 ""
cli_define_option "SEED_STAGE" "-s|--seed-stage" \
    "Custom stage3 seed profile (conflicts with --arch/--name/--workaround)" \
    0 ""
cli_define_option "PROFILE" "-p|--profile" \
    "Profile in repository:profile format" 1
cli_define_flag "WORKAROUND" "-w|--workaround" \
    "Install clang/lld/aria2 on non-LLVM seed (conflicts with --seed-stage)"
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
if [[ -z "${SEED_STAGE}" ]]; then
    if [[ -z "${SEED_ARCH}" ]]; then
        SEED_ARCH="$(get_profile_arch "${PROFILE}")"
    fi
    if [[ -z "${SEED_NAME}" ]]; then
        case "${SEED_ARCH}" in
            arm64|amd64) SEED_NAME="stage3-${SEED_ARCH}-systemd" ;;
        esac
    fi
fi
readonly SEED_ARCH SEED_NAME SEED_STAGE PROFILE WORKAROUND SKIP_BINHOST_FIX \
    TIMEOUT START_TIME RESUME_ID RESUME NO_JOBS NO_RESUME_SAVE
init_timeout_deadline "${TIMEOUT}" "${START_TIME}"
init_build_parallelism "${NO_JOBS}"

if [[ -n "${SEED_STAGE}" ]]; then
    if [[ -n "${SEED_ARCH}" || -n "${SEED_NAME}" ]]; then
        log_error "--seed-stage cannot be used with --arch or --name."
        exit 1
    fi
    if (( WORKAROUND )); then
        log_error "--workaround cannot be used with --seed-stage."
        exit 1
    fi
else
    if [[ -z "${SEED_ARCH}" || -z "${SEED_NAME}" ]]; then
        log_error "Specify --seed-stage, or --name" \
            "(and --arch if not defaulted from --profile)."
        exit 1
    fi
fi

check_root
if [[ -n "${TIMEOUT}" || "${RESUME}" == "1" || \
    ( -v CHROOT_TIMEOUT && -n "${CHROOT_TIMEOUT}" ) || \
    ( -v CRIU_DIR && -n "${CRIU_DIR}" ) ]]; then
    required_commands+=("criu")
fi
check_required_commands

readonly SEED_DIR="${BUILD_DIR}/seed"
readonly STAGE_DIR="${BUILD_DIR}/stage"
readonly SEED_STAGE_BIND_DIR="${SEED_DIR}/tmp/stage"
SEED_CRIU_DIR="$(get_criu_dir "${SEED_DIR}")"
STAGE_CRIU_DIR="$(get_criu_dir "${STAGE_DIR}")"
readonly SEED_CRIU_DIR STAGE_CRIU_DIR

# === Resumption Phase Determination ===

resume_phase=""
if (( RESUME == 1 )); then
    if [[ -z "${RESUME_ID}" ]]; then
        log_error "Resume requested but no resume ID provided"
        exit 1
    fi
    resolve_rc=0
    resume_phase="$(resolve_resume_stage "${PROFILE}" \
        "${RESUME_ID}" "stage3" "stage3-init" "stage1" \
        "seed-ready" "seed-update")" || resolve_rc="${?}"
    if (( resolve_rc == 1 )); then
        log_error "No resume snapshot found for ${PROFILE} (${RESUME_ID})"
        exit 1
    elif (( resolve_rc != 0 )); then
        log_error "Failed to query S3 for resume snapshots of" \
            "${PROFILE} (${RESUME_ID})"
        exit "${resolve_rc}"
    fi
fi

# === Phase 1 & 2: Stage 1 Bootstrapping ===

if [[ "${resume_phase}" != "stage3" && \
      "${resume_phase}" != "stage3-init" ]]; then
    need_seed_update=0
    seed_cmd=""

    case "${resume_phase}" in
        stage1|seed-ready|seed-update)
            if [[ "${resume_phase}" != "seed-ready" && \
                  ( ! -d "${SEED_CRIU_DIR}" || -L "${SEED_CRIU_DIR}" ) ]]; then
                log_error "CRIU checkpoint not found in ${SEED_CRIU_DIR}"
                exit 1
            fi
            log_info "Resuming ${resume_phase} on mounted filesystem" \
                "for ${PROFILE}"
            mount_repos "${SEED_DIR}"
            if [[ "${resume_phase}" != "seed-update" ]] || \
                (( WORKAROUND == 1 )) || [[ -n "${SEED_STAGE}" ]]; then
                install_secureboot_keys "${SEED_DIR}"
            fi
            if [[ "${resume_phase}" == "seed-update" ]]; then
                need_seed_update=1
            fi
            ;;
        "")
            force_remove "${SEED_CRIU_DIR}"
            if [[ -n "${SEED_STAGE}" ]]; then
                prepare_chroot_environment \
                    --no-binpkgs \
                    --portage-conf "" \
                    --stage-profile "${SEED_STAGE}" \
                    "${SEED_DIR}" "${PROFILE}"
            else
                prepare_chroot_environment \
                    --no-binpkgs \
                    --portage-conf "" \
                    --seed-arch "${SEED_ARCH}" \
                    --seed-name "${SEED_NAME}" \
                    "${SEED_DIR}" "${PROFILE}"
            fi

            if (( WORKAROUND )); then
                source "${WORK_DIR}/lib/workaround.sh"
                need_seed_update=1
                seed_cmd='
                    MAKEOPTS="--jobs='"${make_jobs}"'"
                    MAKEOPTS+=" --load-average='"${make_jobs}"'"
                    export MAKEOPTS
                    emerge --jobs='"${emerge_jobs}"' \
                        --load-average='"${cpus}"' dev-lang/perl
                    emerge --deep --jobs='"${emerge_jobs}"' \
                        --load-average='"${cpus}"' \
                        --newuse --update @world
                    '
            else
                if [[ -n "${SEED_STAGE}" ]]; then
                    remove_portage_configuration "${SEED_DIR}"
                    configure_portage "${SEED_DIR}" "${PROFILE}" "stage1"
                    install_secureboot_keys "${SEED_DIR}"
                else
                    need_seed_update=1
                    seed_cmd='
                        MAKEOPTS="--jobs='"${make_jobs}"'"
                        MAKEOPTS+=" --load-average='"${make_jobs}"'"
                        export MAKEOPTS
                        emerge --deep --getbinpkg \
                            --jobs='"${emerge_jobs}"' \
                            --load-average='"${cpus}"' \
                            --newuse --update @world
                        '
                fi
            fi
            ;;
    esac

    if (( need_seed_update == 1 )); then
        seed_criu_resume=0
        if [[ "${resume_phase}" == "seed-update" ]]; then
            seed_criu_resume=1
        fi
        seed_exit=0
        CHROOT_CRIU_RESUME="${seed_criu_resume}" \
        CHROOT_TIMEOUT="$(get_remaining_timeout "${TIMEOUT}")" \
            chroot_run "${SEED_DIR}" "${seed_cmd}" || seed_exit="${?}"

        if (( seed_exit == 124 )); then
            log_warn "Seed update timed out (${TIMEOUT} budget)"
            unmount_repos
            if [[ -n "${RESUME_ID}" ]] && (( NO_RESUME_SAVE == 0 )); then
                publish_resume_stage "${SEED_DIR}" "${PROFILE}" \
                    "${RESUME_ID}" "seed-update" || exit 1
                exit 0
            fi
            if (( NO_RESUME_SAVE == 1 )); then
                log_error "Final attempt timed out during seed update;" \
                    "skipping resume snapshot upload"
                if [[ -n "${RESUME_ID}" ]]; then
                    if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
                        "seed-update"; then
                        log_warn "Failed to clear seed-update resume" \
                            "snapshot; continuing timeout cleanup"
                    fi
                fi
            fi
            exit 124
        elif (( seed_exit != 0 )); then
            if [[ -n "${RESUME_ID}" ]]; then
                if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
                    "seed-update"; then
                    log_warn "Failed to clear seed-update resume snapshot;" \
                        "continuing failure cleanup"
                fi
            fi
            unmount_repos
            unmount_signing_keys
            upload_portage_failure_logs "${seed_exit}"
            force_remove "${SEED_DIR}"
            force_remove "${SEED_CRIU_DIR}"
            exit "${seed_exit}"
        fi

        if (( WORKAROUND == 0 )) && [[ -z "${SEED_STAGE}" ]]; then
            remove_portage_configuration "${SEED_DIR}"
            configure_portage "${SEED_DIR}" "${PROFILE}" "stage1"
            install_secureboot_keys "${SEED_DIR}"
        fi

        if [[ -n "${RESUME_ID}" ]] && (( NO_RESUME_SAVE == 0 )) && \
            ! has_enough_timeout 600; then
            log_info "Seed update finished with <= 10m remaining;" \
                "uploading seed-ready snapshot and stopping."
            unmount_repos
            publish_resume_stage "${SEED_DIR}" "${PROFILE}" \
                "${RESUME_ID}" "seed-ready" || exit 1
            if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
                "seed-update"; then
                log_warn "Failed to clear seed-update resume snapshot;" \
                    "continuing seed-ready handoff"
            fi
            exit 0
        fi
    fi

    if [[ "${resume_phase}" != "stage1" ]]; then
        # --- Toolchain Bootstrapping into /tmp/stage ---
        chroot_install_file "${SEED_DIR}" "${WORK_DIR}/bin/build.py" \
            "${SEED_DIR}/tmp/build.py" "0755"
        chroot_create_directory "${SEED_DIR}" \
            "${SEED_STAGE_BIND_DIR}/etc/portage"

        chroot_run "${SEED_DIR}" '
            USE="build" emerge --nodeps --oneshot --root="/tmp/stage" \
                sys-apps/baselayout
            '
    fi

    stage1_criu_resume=0
    if [[ "${resume_phase}" == "stage1" ]]; then
        stage1_criu_resume=1
    fi
    stage1_exit=0
    CHROOT_CRIU_RESUME="${stage1_criu_resume}" \
    CHROOT_TIMEOUT="$(get_remaining_timeout "${TIMEOUT}")" \
        chroot_run "${SEED_DIR}" '
        buildpkgs=$(/tmp/build.py)
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
            --implicit-system-deps=n --oneshot --root="/tmp/stage" \
            ${buildpkgs}
        locale-gen --prefix "/tmp/stage"
        ' || stage1_exit="${?}"

    # --- Stage 1 Timeout & Failure Handling ---
    if (( stage1_exit == 124 )); then
        log_warn "Stage 1 build timed out (${TIMEOUT} budget)"
        unmount_repos
        if [[ -n "${RESUME_ID}" ]] && (( NO_RESUME_SAVE == 0 )); then
            publish_resume_stage "${SEED_DIR}" "${PROFILE}" \
                "${RESUME_ID}" "stage1" || exit 1
            if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
                "seed-ready" "seed-update"; then
                log_warn "Failed to clear prior seed resume snapshots;" \
                    "continuing stage1 handoff"
            fi
            exit 0
        fi
        if (( NO_RESUME_SAVE == 1 )); then
            log_error "Final attempt timed out during Stage 1;" \
                "skipping resume snapshot upload"
            if [[ -n "${RESUME_ID}" ]]; then
                if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
                    "stage1" "seed-ready" "seed-update"; then
                    log_warn "Failed to clear stage1 resume snapshots;" \
                        "continuing timeout cleanup"
                fi
            fi
        fi
        exit 124
    elif (( stage1_exit != 0 )); then
        if [[ -n "${RESUME_ID}" ]]; then
            if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
                "stage1" "seed-ready" "seed-update"; then
                log_warn "Failed to clear stage1 resume snapshots;" \
                    "continuing failure cleanup"
            fi
        fi
        unmount_repos
        unmount_signing_keys
        upload_portage_failure_logs "${stage1_exit}"
        force_remove "${SEED_DIR}"
        force_remove "${SEED_CRIU_DIR}"
        exit "${stage1_exit}"
    fi

    # --- Stage 1 Completion & Clean Handoff ---
    unmount_repos
    unmount_signing_keys
    force_remove "${STAGE_DIR}"
    force_remove "${STAGE_CRIU_DIR}"
    mv "${SEED_STAGE_BIND_DIR}" "${STAGE_DIR}"
    force_remove "${SEED_DIR}"
    force_remove "${SEED_CRIU_DIR}"
    force_remove "${STAGE_DIR}/var/cache/edb"

    if [[ -n "${RESUME_ID}" ]] && (( NO_RESUME_SAVE == 0 )) && \
        ! has_enough_timeout 600; then
        log_info "Stage 1 finished with <= 10m remaining;" \
            "uploading stage3-init snapshot and stopping."
        publish_resume_stage "${STAGE_DIR}" "${PROFILE}" \
            "${RESUME_ID}" "stage3-init" || exit 1
        if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
            "stage1" "seed-ready" "seed-update"; then
            log_warn "Failed to clear prior stage1 resume snapshots;" \
                "continuing stage3-init handoff"
        fi
        exit 0
    fi
fi

# === Phase 3: Stage 3 Finalizing Rebuild ===

if [[ "${resume_phase}" == "stage3" ]]; then
    if [[ ! -d "${STAGE_CRIU_DIR}" || -L "${STAGE_CRIU_DIR}" ]]; then
        log_error "CRIU checkpoint not found in ${STAGE_CRIU_DIR}"
        exit 1
    fi
    log_info "Resuming stage3 on mounted filesystem for ${PROFILE}"
    start_binary_packages_mount "${PROFILE}"
    if ! mount_repos "${STAGE_DIR}" \
        || ! install_portage_gpg_key "${STAGE_DIR}" \
        || ! install_secureboot_keys "${STAGE_DIR}"; then
        cancel_binary_packages_mount
        exit 1
    fi
    finish_binary_packages_mount "${STAGE_DIR}"
else
    force_remove "${STAGE_CRIU_DIR}"
    if [[ "${resume_phase}" == "stage3-init" ]]; then
        log_info "Resuming stage3-init on mounted filesystem for ${PROFILE}"
    fi
    start_binary_packages_mount "${PROFILE}"
    if ! create_directory "${STAGE_DIR}/etc/portage" \
        || ! configure_portage "${STAGE_DIR}" "${PROFILE}" "stage3" \
        || ! mount_repos "${STAGE_DIR}" \
        || ! install_portage_gpg_key "${STAGE_DIR}" \
        || ! install_secureboot_keys "${STAGE_DIR}"; then
        cancel_binary_packages_mount
        exit 1
    fi
    finish_binary_packages_mount "${STAGE_DIR}"
fi

stage3_criu_resume=0
if [[ "${resume_phase}" == "stage3" ]]; then
    stage3_criu_resume=1
fi
stage3_exit=0
CHROOT_CRIU_RESUME="${stage3_criu_resume}" \
CHROOT_TIMEOUT="$(get_remaining_timeout "${TIMEOUT}")" \
    chroot_run "${STAGE_DIR}" '
    if (( '"${SKIP_BINHOST_FIX}"' == 0 )) || \
        [[ ! -f /var/cache/binpkgs/Packages ]]; then
        emaint --fix binhost
    fi
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
    emerge --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
        --emptytree @system
    emerge --depclean
    ' || stage3_exit="${?}"

# === Stage 3 Timeout & Completion Handling ===

if (( stage3_exit == 124 )); then
    if [[ -n "${RESUME_ID}" ]]; then
        if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
            "stage3-init" "stage1" "seed-ready" "seed-update"; then
            log_warn "Failed to clear prior resume snapshots;" \
                "continuing timeout cleanup"
        fi
    fi
    handle_build_timeout "${STAGE_DIR}" "${PROFILE}" \
        "${TIMEOUT}" "${RESUME_ID}" "${NO_RESUME_SAVE}"
elif (( stage3_exit != 0 )); then
    if [[ -n "${RESUME_ID}" ]]; then
        if ! clear_resume_stage "${PROFILE}" "${RESUME_ID}" \
            "stage3-init" "stage1" "seed-ready" "seed-update"; then
            log_warn "Failed to clear prior resume snapshots;" \
                "continuing failure cleanup"
        fi
    fi
    handle_build_failure "${STAGE_DIR}" "${PROFILE}" \
        "${RESUME_ID}" "${stage3_exit}"
fi

finish_stage_build "${STAGE_DIR}" "${PROFILE}" "${RESUME_ID}" "stage3" \
    "stage3-init" "stage1" "seed-ready" "seed-update"
