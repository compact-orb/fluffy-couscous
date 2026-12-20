#!/usr/bin/env bash
set -euo pipefail

for cmd in chown df id mkdir mkfs.btrfs mount sudo tail truncate; do
    if ! command -v "${cmd}" > /dev/null 2>&1; then
        printf "ERROR: Required command not found: %s\n" "${cmd}" >&2
        exit 1
    fi
done

free_bytes="$(df --block-size=1 --output=avail / | tail --lines=1)"
image_size=$(( free_bytes - 1073741824 ))

sudo truncate --size="${image_size}" /btrfs.img
sudo mkfs.btrfs --metadata single /btrfs.img

sudo mkdir --parents /mnt/btrfs
sudo mount \
    --options=loop,noatime,compress=zstd:3 \
    /btrfs.img /mnt/btrfs

sudo mkdir --parents /mnt/btrfs/workspace "${GITHUB_WORKSPACE}"
sudo mount --bind /mnt/btrfs/workspace "${GITHUB_WORKSPACE}"
sudo chown "$(id --user):$(id --group)" "${GITHUB_WORKSPACE}"
