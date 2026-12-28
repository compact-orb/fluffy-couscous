# fluffy-couscous

[![CodeFactor](https://www.codefactor.io/repository/github/compact-orb/fluffy-couscous/badge)](https://www.codefactor.io/repository/github/compact-orb/fluffy-couscous)

Automated Gentoo `stage3` builder, binary package host, UEFI Secure Boot live
ISO generator, GCE/OCI/PS4 disk image builder, and system installer.

## Overview

This project builds, updates, and installs custom Gentoo systems without Gentoo
Catalyst:

- **Bootstrap (`bin/bootstrap.sh`)**: Builds an initial base `stage3` archive
  and binary package repository from an official Gentoo seed stage or a custom
  `stage3` archive.
- **System Updates (`bin/update.sh`)**: Updates `@system` packages, rebuilds
  preserved libraries, and refreshes the base `stage3` archive on S3.
- **Package Builds (`bin/build.sh`)**: Builds target packages inside the
  profile's `stage3` and syncs new binary packages to S3.
- **Live Installer ISO (`bin/build-install.sh`)**: Builds a bootable UEFI Secure
  Boot live installer ISO containing the installer scripts and binary
  repository configs.
- **Google Cloud Image (`bin/build-gce.sh`)**: Thin entrypoint over shared cloud
  image provisioning in `lib/cloud-image.sh` that builds a Google Compute Engine
  (GCE) custom raw disk image (`disk.raw`) packaged as `.tar.gz` with UEFI
  direct `systemd-boot` and Secure Boot certificate installation.
- **Oracle Cloud Image (`bin/build-oci.sh`)**: Thin entrypoint over shared cloud
  image provisioning in `lib/cloud-image.sh` that builds an Oracle Cloud
  Infrastructure (OCI) custom QCOW2 disk image (`.qcow2`) with arch-specific
  serial console settings and UEFI direct `systemd-boot`.
- **PlayStation 4 Image (`bin/build-ps4.sh`)**: Builds a compressed Btrfs raw
  disk image (`linux.img.tar.zst`) for PlayStation 4 / PS4 Pro with
  `thebe-initramfs`, reusing the shared mount-namespace helper from
  `lib/common.sh` and base package / machine-ID scrubbing helpers from
  `lib/image.sh`.
- **System Installer (`bin/install.sh`)**: Installs Gentoo onto target storage
  using binary packages, with automatic GPT partitioning (DPS), shared
  mount-namespace isolation and partition-device readiness waits from
  `lib/common.sh`, LUKS2 encryption, TPM2 unlock, and Btrfs subvolumes.

## External Components

This project uses four external services or repositories:

1. **Custom Ebuild Overlay**: Supplies target profiles, package masks, and
   custom ebuilds (`HEAD` commits must be GPG-signed unless marked with
   `no-verify`).
2. **Ansible Repository**: Run with `ansible-pull` by `bin/install.sh`,
   `bin/build-gce.sh`, `bin/build-oci.sh`, and `bin/build-ps4.sh` to finish
   system setup.
3. **S3 Object Storage**: Hosts binary packages (`binpkgs/<profile>/`),
   published `stage3` archives, resumable build snapshots (`resumes/`), and
   Portage build failure logs (`logs/`).
4. **storage.to**: Used for temporary (7-day) uploads of live installer ISOs,
   GCE, OCI, and PS4 disk images, and their detached PGP signatures (`.sig`).

## Quick Start

### 1. Configuration

Non-secret configuration is tracked directly in the repository:

- **`config/env`**: Mirror URL, ebuild/binary package repositories, Ansible
  repository URL, S3 endpoint/region/bucket/access key ID, and `IMAGE_USER`.
- **`config/profiles`**: Target profiles and their package sets
  (`<repo:profile/path> <package_set ...>`). Used by `bin/build.sh` and the
  `Build`, `Update`, `Build Install`, `Build GCE`, `Build OCI`, and `Build PS4`
  GitHub Actions workflows.
- **`config/packages/`**: Plain-text package lists (one atom per line, `#`
  comments supported). `config/packages/pre` is emerged first in a separate
  `emerge` call before the profile's configured sets (`common`, `goldmont-plus`,
  `x86-64-v3`, etc.).
- **`keys/`**: Bundled public PGP keys (`*.asc`, including `signing.asc` for
  binary package and stage verification, `repo.asc` for repository commit
  verification, `overlay.asc` for community overlay commit verification, and
  `github.asc` for GitHub web-flow commits on `https://github.com`
  repositories) and the Secure Boot public certificate (`secureboot.pem`).

Secrets stay out of git. For local runs, copy `.env.example` to `.env` and fill
in your private keys and credentials:

```bash
cp .env.example .env
chmod 0600 .env
```

### 2. Common Usage

All scripts require `root` privileges and support `-h` / `--help` for option
details:

```bash
# Bootstrap from an official Gentoo seed stage (AMD64)
sudo ./bin/bootstrap.sh \
  --arch amd64 \
  --name stage3-amd64-systemd \
  --profile "automatic-journey:amd64/x86-64-v3/gnome" \
  --workaround

# Or bootstrap for ARM64 (defaults to stage3-arm64-systemd automatically)
sudo ./bin/bootstrap.sh \
  --profile "automatic-journey:arm64/armv8.2-a/gnome" \
  --workaround

# Or bootstrap using an existing custom stage3 as seed
sudo ./bin/bootstrap.sh \
  --profile "automatic-journey:amd64/x86-64-v3/gnome" \
  --seed-stage \
  "automatic-journey:amd64/x86-64-v3/base"

# Update base system packages and refresh the stage3 archive
sudo ./bin/update.sh --profile "automatic-journey:amd64/x86-64-v3/gnome"
sudo ./bin/update.sh --profile "automatic-journey:arm64/armv8.2-a/gnome"

# Build the profile's configured package sets from config/
sudo ./bin/build.sh --profile "automatic-journey:amd64/x86-64-v3/gnome"
sudo ./bin/build.sh --profile "automatic-journey:arm64/armv8.2-a/gnome"

# Or build a custom list of packages (skips config/packages/*)
sudo ./bin/build.sh \
  --packages "app-admin/ansible sys-kernel/gentoo-kernel" \
  --profile "automatic-journey:amd64/x86-64-v3/gnome"

# Build live installer ISO
sudo ./bin/build-install.sh --profile "automatic-journey:amd64/x86-64-v3/gnome"
sudo ./bin/build-install.sh --profile "automatic-journey:arm64/armv8.2-a/gnome"

# Build Google Cloud custom image
sudo ./bin/build-gce.sh --profile "automatic-journey:amd64/x86-64-v3/gnome"
sudo ./bin/build-gce.sh --profile "automatic-journey:arm64/armv8.2-a/gnome"

# Build Oracle Cloud custom image
sudo ./bin/build-oci.sh --profile "automatic-journey:amd64/x86-64-v3/gnome"
sudo ./bin/build-oci.sh --profile "automatic-journey:arm64/armv8.2-a/gnome"

# Build PlayStation 4 disk image
sudo ./bin/build-ps4.sh --profile "automatic-journey:amd64/ps4/gnome"

# Install target system from booted live media (install.sh is on PATH there)
sudo install.sh \
  --drive /dev/nvme0n1 \
  --encrypt \
  --profile "automatic-journey:amd64/x86-64-v3/gnome" \
  --swap 16
```

## Downstream Gentoo Mirror (GitHub Actions Only)

To keep the ebuild tree consistent across system updates, package builds, and
installed systems, you can maintain your own fork of `gentoo-mirror/gentoo` (for
example, `<owner>/gentoo-mirror`).

The `Sync` workflow ([`.github/workflows/sync.yml`](.github/workflows/sync.yml))
updates your forks on demand in GitHub Actions:

- **Trigger**: Manually dispatched (`workflow_dispatch`) via GitHub Actions.
- **Authentication**: Requires a `SYNC_FORK_PAT` repository secret with write
  access to the forks under `${{ github.repository_owner }}` and `SIGNING_KEY`
  to GPG-sign overlay mirror merge commits.
- **Operation**: Runs `gh repo sync --force` for `gentoo-mirror` (`stable`) and
  PR-gated signed sync (`bin/sync-overlay.sh --sign`) for `guru` (`master`),
  `steam-overlay` (`master`), and `gentoo-zh` (`master`). Community overlay
  updates that touch allowlisted packages in
  `portage/stage3/package.unmask/overlays`, `eclass/`, `metadata/`, or
  `profiles/` open or update a Pull Request for review instead of updating the
  default branch directly.

## CI/CD Workflows (GitHub Actions Only)

The `Bootstrap`
([`.github/workflows/bootstrap.yml`](.github/workflows/bootstrap.yml)),
`Build` ([`.github/workflows/build.yml`](.github/workflows/build.yml)), and
`Update` ([`.github/workflows/update.yml`](.github/workflows/update.yml))
workflows run on GitHub-hosted runners using the profiles in `config/profiles`
and package sets in `config/packages/` (`Build` and `Update` accept an optional
space-separated `profiles` input to target a subset of `config/profiles`, and
`Build` also supports custom package overrides). No GitHub Actions repository
variables are used; configuration
relies only on repository secrets (`SIGNING_KEY`, `SECUREBOOT_KEY`,
`S3_SECRET_ACCESS_KEY`, `S3_RO_SECRET_ACCESS_KEY`, `RESUME_ENCRYPTION_KEY`,
`STORAGETO_KEY`, `IMAGE_SSH_PUBLIC_KEY`, and `SYNC_FORK_PAT`).

Those resumable workflows set a 5.5-hour timer (`--timeout="330m"`) by default.
When a build times out, CRIU (`criu dump` / `criu restore`) saves the running
`emerge` processes, uploads the intermediate Btrfs image to S3, and resumes on
the next job (up to 8 attempts for `Build` and `Bootstrap`, and up to 4
attempts for `Update`). Old snapshots are deleted automatically, though setting
a 1-2 day expiration rule on `resumes/` in S3 is recommended. Passing
`use_avrea: true` keeps `setup` on GitHub-hosted `ubuntu-26.04`, routes build
attempts to `avrea-ubuntu-26.04-32-vcpu` (`amd64`) or
`avrea-ubuntu-26.04-arm-16-vcpu` (`arm64`, since Avrea's ARM64 tier caps at 16
vCPU), raises `attempt-1`'s job timeout to 24 hours (`1440` minutes), disables
GitHub-hosted runner prep/CRIU resume, and auto-clears the default `330m`
timeout (custom timeout values are preserved).

## Google Cloud Custom Images (Secure Boot)

The `Build GCE` workflow
([`.github/workflows/build-gce.yml`](.github/workflows/build-gce.yml)) and
`bin/build-gce.sh` produce compressed raw disk archives (`disk.raw` in
`.tar.gz`) configured with direct `systemd-boot`.

To import the image into Google Cloud and run it with Shielded VM Secure Boot:

1. Upload the built `.tar.gz` archive to a Google Cloud Storage bucket:

   ```bash
   gcloud storage cp gce-<profile>-<date>.tar.gz gs://<bucket-name>/
   ```

2. Convert `keys/secureboot.pem` to DER format if needed:

   ```bash
   openssl x509 -in keys/secureboot.pem -outform DER \
     -out "Secure Boot Certificate.der"
   ```

   Then create the custom image with UEFI and Shielded VM custom Secure Boot
   (add `--architecture=ARM64` when importing ARM64 images):

   ```bash
   # For x86_64:
   gcloud compute images create <image-name> \
     --source-uri="gs://<bucket-name>/gce-<profile>-<date>.tar.gz" \
     --guest-os-features="GVNIC,IDPF,UEFI_COMPATIBLE,VIRTIO_SCSI_MULTIQUEUE" \
     --signature-database-file="Secure Boot Certificate.der"

   # For ARM64:
   gcloud compute images create <image-name> \
     --architecture=ARM64 \
     --source-uri="gs://<bucket-name>/gce-<profile>-<date>.tar.gz" \
     --guest-os-features="GVNIC,IDPF,UEFI_COMPATIBLE,VIRTIO_SCSI_MULTIQUEUE" \
     --signature-database-file="Secure Boot Certificate.der"
   ```

3. Launch a VM instance with Shielded VM Secure Boot enabled:

   ```bash
   gcloud compute instances create <instance-name> \
     --image=<image-name> \
     --shielded-secure-boot \
     --shielded-vtpm \
     --shielded-integrity-monitoring
   ```

Because `systemd-boot` is signed directly with `SECUREBOOT_KEY`, UEFI firmware
checks `BOOTX64.EFI` (or `BOOTAA64.EFI` on ARM64) against your custom signature
database without needing Microsoft third-party UEFI CA certificates.

## Oracle Cloud Custom Images

The `Build OCI` workflow
([`.github/workflows/build-oci.yml`](.github/workflows/build-oci.yml)) and
`bin/build-oci.sh` produce compressed QCOW2 disk images
(`oci-<profile>-<date>.qcow2`) with GPT partitioning, UEFI direct
`systemd-boot`, and `IMAGE_USER` / `IMAGE_SSH_PUBLIC_KEY` baked in.

Because plain `.qcow2` imports default to BIOS in OCI, configure the image for
UEFI and paravirtualized devices when importing:

1. Upload `oci-<profile>-<date>.qcow2` to an OCI Object Storage bucket.
2. Import the object as a `QCOW2` custom image in `PARAVIRTUALIZED` (or
   `CUSTOM`) mode, then edit its image capabilities to set firmware to
   `UEFI_64` and boot volume, network, and remote data volume types to
   `PARAVIRTUALIZED`.
3. For ARM64 images (such as `VM.Standard.A1.Flex`), add the target shape to
   the image's compatible shapes list before launching an instance.

OCI Shielded Instances do not support custom images, so Secure Boot must remain
disabled.

## PlayStation 4 / PS4 Pro

`bin/build-ps4.sh` builds a 10 GiB unpartitioned Btrfs disk image packaged as
`linux.img.tar.zst`, intended for the
[`rmuxnet/linux`](https://gitlab.com/rmuxnet/linux) kernel and
[`thebe-initramfs`](https://gitlab.com/gaycorp/thebe-initramfs). For payload
setup and boot file paths, see the
[PS4 Linux Tutorial](https://dionkill.github.io/ps4-linux-tutorial/).

### Installation

1. Copy `bzImage` and the latest `thebe-initramfs` (`initramfs.cpio.gz`) to the
   PS4 boot directory.
2. Extract the sparse disk image on your PC:

   ```bash
   tar --extract --file="linux.img.tar.zst" --sparse \
     --use-compress-program="zstd"
   ```

3. Copy the 10 GiB `linux.img` to the PS4 (bypassing `install-linux-int.sh`):
   - To keep the 10 GiB size, copy it directly to `/user/app/linux.img`.
   - To use a larger size without transferring zeros over the network, copy it
     to `/user/app/linux.img.new` so `thebe-initramfs` drops to its rescue
     shell, then expand it sparsely on the PS4 (example: 64 GiB):

     ```sh
     mv /ps4hdd/app/linux.img.new /ps4hdd/app/linux.img
     truncate -s 64G /ps4hdd/app/linux.img
     mount -o loop /ps4hdd/app/linux.img /newroot
     exit
     ```

4. Boot into Linux, log in as `root` (empty password), create a user in
   `wheel`, and lock `root` (`passwd --lock root`). If you expanded `linux.img`
   in step 3, grow the filesystem online:

   ```bash
   sudo btrfs filesystem resize max /
   ```

### `bootargs.txt`

Example `bootargs.txt` (enables PS4 swap and hides post-initramfs boot text):

```text
quiet systemd.show_status=false vt.global_cursor_default=0 rd.swap video=HDMI-A-1:1920x1080@60D
```

Note: `video=HDMI-A-1:1920x1080@60D` is a workaround for the author's TV only;
remove it unless your display needs a forced 1080p60 mode.

## Attribution

- Repository code is dedicated to the public domain under [LICENSE](LICENSE)
  (The Unlicense), except `bin/build.py`, which is derived from
  `targets/stage1/build.py` in
  [Gentoo Catalyst](https://gitweb.gentoo.org/proj/catalyst.git/) (Copyright
  1999-2024 Gentoo Authors) and licensed under `GPL-2.0-or-later`.

## Architecture & Development

Shared shell runtime libraries are split into pure domain modules under
`lib/common/` and `lib/build/` behind thin facade loaders (lightweight core
`lib/core.sh`, host `lib/common.sh`, `lib/build.sh`, and opt-in
`lib/image.sh`, `lib/cloud-image.sh`, `lib/storageto.sh`), alongside
standalone Python 3 helpers (`lib/chroot_proc.py`, `lib/binpkg_upperdir.py`,
`lib/check_overlay_allowlist.py`, and the `lib/lint_checks.py` CLI facade over
`lib/lint/`). For component contracts, invariants, side effects, and
verification workflows, see [EGM.md](./EGM.md) and [lib/EGM.md](./lib/EGM.md).

Run `./lint.sh` to execute offline static checks (`bash -n`, `shellcheck`,
`py_compile`, style rules, shell invariant checks including `errexit` and
process-substitution `wait` enforcement, and workflow YAML validation), the
parallel offline Python unit suite
(`PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py`, also compatible with
`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests`), and the
offline Bash suites (`./tests/test_binpkg_upload.sh`,
`./tests/test_sparse_packaging.sh`). In GitHub Actions,
[`.github/workflows/ci.yml`](.github/workflows/ci.yml) also runs a cross-repo
`overlay-allowlist-drift` job that checks out `compact-orb/potential-memory`
and runs `lib/check_overlay_allowlist.py` to warn on PR drift and fail on
`main` pushes or daily scheduled runs when overlay allowlists diverge.
