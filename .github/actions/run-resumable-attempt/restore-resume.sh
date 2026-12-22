#!/usr/bin/env bash
set -euo pipefail

required_commands=(
    "chmod"
    "chown"
    "git"
    "id"
    "mkdir"
    "mkfifo"
    "mktemp"
    "mount"
    "mv"
    "rm"
    "sha256sum"
    "sleep"
    "sudo"
    "tar"
    "tee"
    "umount"
    "zstd"
)

source lib/common.sh
source lib/build/binpkgs-mount.sh

check_required_commands
strip_env_carriage_returns "${SUDO_PRESERVE_ENV:-}"

restore_complete=0
prewarm_binpkgs_dir=""
cleanup_resume_restore() {
    local rc="${1:-0}"
    sudo rm --force --recursive /tmp/resume /tmp/resume-extract \
        2> /dev/null || true
    if (( rc != 0 || restore_complete == 0 )); then
        if [[ -n "${prewarm_binpkgs_dir}" ]]; then
            sudo umount "${prewarm_binpkgs_dir}/lower" 2> /dev/null || true
            sudo rm --force --recursive "${prewarm_binpkgs_dir}" \
                2> /dev/null || true
        fi
    fi
}
register_exit_hook cleanup_resume_restore

parsed_profile="$(parse_profile "${TARGET_PROFILE}")"
IFS=" " read -r _ repo_profile <<< "${parsed_profile}"
validate_relative_path "${repo_profile}" "profile path"

prewarm_binpkgs=0
case "${MODE}" in
    build|update)
        prewarm_binpkgs=1
        ;;
    bootstrap)
        if [[ "${RESUME_STAGE}" == "stage3" \
            || "${RESUME_STAGE}" == "stage3-init" ]]; then
            prewarm_binpkgs=1
        fi
        ;;
esac

if (( prewarm_binpkgs == 1 )); then
    # lint: allow-untracked-mktemp (cleanup_resume_restore)
    prewarm_binpkgs_dir="$(sudo mktemp --directory --tmpdir="/tmp" \
        "fluffy-binpkgs.XXXXXX")"
    prewarm_binary_packages_mount "${repo_profile}" "${prewarm_binpkgs_dir}"
fi

stage_prefix="${RESUME_STAGE}-${repo_profile//\//-}"
image_filename="${stage_prefix}-resume-${GITHUB_RUN_ID}.img.tar.zst.gpg"
sig_filename="${image_filename}.sig"

rm --force --recursive /tmp/resume
sudo rm --force --recursive /tmp/resume-extract
mkdir --parents /tmp/resume
chmod 0700 /tmp/resume

s3_rclone_copy_files ":s3:${S3_BUCKET_NAME}/resumes" /tmp/resume \
    "${sig_filename}"

verify_fifo="/tmp/resume/verify.fifo"
verify_hash_file="/tmp/resume/verified.sha256"
resume_max_attempts="${RESUME_MAX_ATTEMPTS:-3}"
resume_attempt=1
resume_delay="${RESUME_RETRY_DELAY:-5}"
resume_verified=0
verified_sha256=""

while (( resume_attempt <= resume_max_attempts )); do
    rm --force "${verify_fifo}" "${verify_hash_file}"
    mkfifo --mode=0600 "${verify_fifo}"

    verify_file "/tmp/resume/${sig_filename}" - \
        "${SIGNING_PUBLIC_KEY_FILE}" < "${verify_fifo}" &
    verify_pid="${!}"

    pipe_status=()
    if s3_rclone cat ":s3:${S3_BUCKET_NAME}/resumes/${image_filename}" \
        | tee "${verify_fifo}" \
        | sha256sum > "${verify_hash_file}"; then
        pipe_status=("${PIPESTATUS[@]}")
    else
        pipe_status=("${PIPESTATUS[@]}")
    fi

    pipeline_failed=0
    for rc in "${pipe_status[@]}"; do
        if (( rc != 0 )); then
            pipeline_failed=1
            break
        fi
    done

    # Unblock background verify_file if tee failed before opening FIFO.
    if (( pipeline_failed != 0 )); then
        kill "${verify_pid}" 2> /dev/null || true
    fi

    verify_rc=0
    wait "${verify_pid}" || verify_rc="${?}"

    if (( pipeline_failed == 0 && verify_rc == 0 )); then
        verified_sha256=""
        if [[ -f "${verify_hash_file}" ]]; then
            IFS=" " read -r verified_sha256 _ < "${verify_hash_file}" || true
        fi
        if [[ "${verified_sha256}" =~ ^[0-9a-f]{64}$ ]]; then
            resume_verified=1
            break
        fi
    fi

    # Fail closed immediately on signature failure for a complete stream.
    if (( pipeline_failed == 0 && verify_rc != 0 )); then
        log_error "Resume snapshot signature verification failed"
        exit 1
    fi

    if (( resume_attempt < resume_max_attempts )); then
        log_warn \
            "Resume verify attempt ${resume_attempt}/${resume_max_attempts}" \
            "failed; retrying in ${resume_delay}s"
        if (( resume_delay > 0 )); then
            sleep "${resume_delay}"
        fi
        resume_delay=$(( resume_delay * 2 ))
    fi
    resume_attempt=$(( resume_attempt + 1 ))
done

if (( resume_verified == 0 )); then
    log_error "Resume snapshot signature verification failed"
    exit 1
fi

hash_fifo="/tmp/resume/hash.fifo"
extract_hash_file="/tmp/resume/extract.sha256"
resume_attempt=1
resume_delay="${RESUME_RETRY_DELAY:-5}"
resume_restored=0

while (( resume_attempt <= resume_max_attempts )); do
    sudo rm --force --recursive /tmp/resume-extract
    sudo mkdir --parents /tmp/resume-extract
    sudo chmod 0700 /tmp/resume-extract
    rm --force "${hash_fifo}" "${extract_hash_file}"
    mkfifo --mode=0600 "${hash_fifo}"

    sha256sum < "${hash_fifo}" > "${extract_hash_file}" &
    hash_pid="${!}"

    pipe_status=()
    if s3_rclone cat ":s3:${S3_BUCKET_NAME}/resumes/${image_filename}" \
        | tee "${hash_fifo}" \
        | decrypt_resume_file - \
        | sudo tar --directory="/tmp/resume-extract" --extract --file="-" \
            --sparse --use-compress-program="zstd --threads=0"; then
        pipe_status=("${PIPESTATUS[@]}")
    else
        pipe_status=("${PIPESTATUS[@]}")
    fi

    pipeline_failed=0
    for rc in "${pipe_status[@]}"; do
        if (( rc != 0 )); then
            pipeline_failed=1
            break
        fi
    done

    # Unblock background sha256sum if tee failed before opening FIFO.
    if (( pipeline_failed != 0 )); then
        kill "${hash_pid}" 2> /dev/null || true
    fi

    hash_rc=0
    wait "${hash_pid}" || hash_rc="${?}"

    if (( pipeline_failed == 0 && hash_rc == 0 )); then
        extract_sha256=""
        if [[ -f "${extract_hash_file}" ]]; then
            IFS=" " read -r extract_sha256 _ < "${extract_hash_file}" || true
        fi
        if [[ "${extract_sha256}" != "${verified_sha256}" ]]; then
            sudo rm --force --recursive /tmp/resume-extract
            log_error "Resume snapshot digest changed after verification"
            exit 1
        fi
        if sudo test -f /tmp/resume-extract/btrfs.img \
            && ! sudo test -L /tmp/resume-extract/btrfs.img; then
            resume_restored=1
            break
        fi
    fi

    if (( resume_attempt < resume_max_attempts )); then
        log_warn \
            "Resume stream attempt ${resume_attempt}/${resume_max_attempts}" \
            "failed; retrying in ${resume_delay}s"
        if (( resume_delay > 0 )); then
            sleep "${resume_delay}"
        fi
        resume_delay=$(( resume_delay * 2 ))
    fi
    resume_attempt=$(( resume_attempt + 1 ))
done

if (( resume_restored == 0 )); then
    log_error "Resume snapshot verification or extraction failed"
    exit 1
fi

sudo mv --force /tmp/resume-extract/btrfs.img /btrfs.img
rm --force --recursive /tmp/resume
sudo rm --force --recursive /tmp/resume-extract

sudo mkdir --parents /mnt/btrfs
sudo mount \
    --options=loop,noatime,compress=zstd:3 \
    /btrfs.img /mnt/btrfs

sudo mkdir --parents /mnt/btrfs/workspace "${GITHUB_WORKSPACE}"
sudo mount --bind /mnt/btrfs/workspace "${GITHUB_WORKSPACE}"
sudo chown "$(id --user):$(id --group)" "${GITHUB_WORKSPACE}"

git config --add --global safe.directory "${GITHUB_WORKSPACE}"
sudo git config --add --global safe.directory "${GITHUB_WORKSPACE}"

if (( prewarm_binpkgs == 1 )); then
    printf "BINPKGS_HOST_DIR=%s\n" "${prewarm_binpkgs_dir}" \
        >> "${GITHUB_ENV}"
fi
restore_complete=1
