#!/usr/bin/env bash
set -euo pipefail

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
    "chmod"
    "git"
    "id"
    "mkdir"
    "mkfifo"
    "mktemp"
    "mount"
    "mv"
    "rm"
    "sleep"
    "sudo"
    "tar"
    "tee"
    "umount"
    "zstd"
)

source lib/common.sh
source lib/build/binpkgs-mount.sh

restore_complete=0
prewarm_binpkgs_dir=""
cleanup_resume_restore() {
    local rc="${?}"
    sudo rm --force --recursive /tmp/resume /tmp/resume-extract \
        2> /dev/null || true
    if (( rc != 0 || restore_complete == 0 )); then
        if [[ -n "${prewarm_binpkgs_dir}" ]]; then
            sudo umount "${prewarm_binpkgs_dir}/lower" 2> /dev/null || true
            sudo rm --force --recursive "${prewarm_binpkgs_dir}" \
                2> /dev/null || true
        fi
    fi
    cleanup_ephemeral_gnupghome 2> /dev/null || true
    exit "${rc}"
}
trap cleanup_resume_restore EXIT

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
resume_attempt=1
resume_max_attempts="${RESUME_MAX_ATTEMPTS:-3}"
resume_delay="${RESUME_RETRY_DELAY:-5}"
resume_restored=0

while (( resume_attempt <= resume_max_attempts )); do
    sudo rm --force --recursive /tmp/resume-extract
    sudo mkdir --parents /tmp/resume-extract
    sudo chmod 0700 /tmp/resume-extract
    rm --force "${verify_fifo}"
    mkfifo --mode=0600 "${verify_fifo}"

    verify_file "/tmp/resume/${sig_filename}" - \
        "${SIGNING_PUBLIC_KEY_FILE}" < "${verify_fifo}" &
    verify_pid="${!}"

    pipe_status=()
    if s3_rclone cat ":s3:${S3_BUCKET_NAME}/resumes/${image_filename}" \
        | tee "${verify_fifo}" \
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

    # Unblock background verify_file if tee failed before opening FIFO.
    if (( pipeline_failed != 0 )); then
        kill "${verify_pid}" 2> /dev/null || true
    fi

    verify_rc=0
    wait "${verify_pid}" || verify_rc="${?}"

    if (( pipeline_failed == 0 && verify_rc == 0 )) \
        && sudo test -f /tmp/resume-extract/btrfs.img \
        && ! sudo test -L /tmp/resume-extract/btrfs.img; then
        resume_restored=1
        break
    fi

    # Fail closed immediately on signature failure for a complete stream.
    if (( pipeline_failed == 0 && verify_rc != 0 )); then
        log_error "Resume snapshot signature verification failed"
        exit 1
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
