# bin (CLI Entrypoints, Image Builders, and Overlay Sync)

## Overview

`bin/` provides the 10 executable entrypoints covering the full Gentoo
lifecycle: Stage 1 + Stage 3 bootstrapping ([`bootstrap.sh`](./bootstrap.sh)),
Stage 3 updates ([`update.sh`](./update.sh)), profile/package binary building
([`build.sh`](./build.sh)), Catalyst-derived Stage 1 package resolution
([`build.py`](./build.py)), target disk installation
([`install.sh`](./install.sh)), UEFI/cloud/console image assembly
([`build-install.sh`](./build-install.sh), [`build-gce.sh`](./build-gce.sh),
[`build-oci.sh`](./build-oci.sh), [`build-ps4.sh`](./build-ps4.sh)), and Pull
Request (PR)-gated upstream overlay syncing
([`sync-overlay.sh`](./sync-overlay.sh)). All host scripts source
`../lib/common.sh`, enforce root execution (`check_root`) and host-tool checks
(`check_required_commands`), and rely on `managed_cleanup_all` (`EXIT` trap)
for teardown; `sync-overlay.sh` sources the lightweight `../lib/core.sh` facade
(plus `../lib/common/gpg.sh` when `--sign` is set) and enforces
`check_required_commands` without root or host-disk dependencies.

## Interface

### Stage & Package Lifecycle

- **`bin/bootstrap.sh`**:
  - `required_commands`: `dirname`, `mv`, `realpath`, plus `lib/common.sh` and
    `lib/build.sh` tools.
  - Flow: fetches an upstream Gentoo (`fetch_seed_stage`) or custom project
    (`fetch_project_stage`) `stage3` into `${SEED_DIR}`, updates `@world` with
    upstream binpkgs before applying `portage/stage1` on default upstream seeds
    (or applies `portage/stage1` immediately for `--seed-stage`, or runs
    `lib/workaround.sh` for `--workaround`), copies `bin/build.py` to
    `${SEED_DIR}/tmp/build.py` to compile Stage 1 packages into
    `${SEED_DIR}/tmp/stage`, moves `${SEED_DIR}/tmp/stage` to `${STAGE_DIR}`,
    switches to `portage/stage3`, rebuilds `@system` with `--emptytree`, and
    publishes versioned `stages/<profile_slug>/<version>/` archives (`.tar.zst`
    and `.sig`), updates the clearsigned `stage3-<profile_slug>.latest.asc`
    pointer, and uploads binpkgs to S3 (where `<profile_slug>` is
    `<repo_profile>` from `parse_profile` with `/` replaced by `-`).
  - Required option: `-p|--profile <repo:profile>` (`PROFILE`).
  - Optional options: `-a|--arch` (`SEED_ARCH`, defaults via `get_profile_arch`
    when `--seed-stage` is unset), `-n|--name` (`SEED_NAME`, defaults to
    `stage3-${SEED_ARCH}-systemd` for `amd64`/`arm64` when `--seed-stage` is
    unset), `-s|--seed-stage` (`SEED_STAGE`, default `""`), `-t|--timeout`
    (`TIMEOUT`, default `""`), `--start-time` (`START_TIME`, default `""`),
    `-r|--resume-id` (`RESUME_ID`, default `""`).
  - Flags (default `0`): `-w|--workaround` (`WORKAROUND`, sources
    `lib/workaround.sh` to install `clang`/`lld`/`aria2` when an upstream seed
    lacks current toolchain support), `--skip-binhost-fix`
    (`SKIP_BINHOST_FIX`), `-R|--resume` (`RESUME`), `--no-jobs` (`NO_JOBS`,
    forces `emerge_jobs=1` instead of `$(nproc)`), `--no-resume-save`
    (`NO_RESUME_SAVE`, skips resume snapshot uploads and low-budget early stops
    on timeout, clearing prior snapshots and exiting `124`).
  - Validation & checkpoints: rejects `--seed-stage` combined with
    `--arch`/`--name` or `--workaround`; requires `RESUME_ID` when `RESUME=1`;
    searches resume stages in order `stage3`, `stage3-init`, `stage1`,
    `seed-ready`, `seed-update`. Both `seed-ready` and `stage3-init`
    checkpoints trigger only when `RESUME_ID` is set, `NO_RESUME_SAVE=0`, and
    10 minutes or less remain (`! has_enough_timeout 600`), delegating
    snapshot publish, non-fatal prior-stage clearing, and exit handling to
    `handoff_resume_stage` in `lib/build/lifecycle.sh` (with `unmount_repos`
    before `seed-ready`); otherwise execution continues directly into the next
    phase in the same attempt. Early-phase
    timeouts and failures (`seed-update`, `stage1`) delegate to
    `handle_bootstrap_timeout` and `handle_bootstrap_failure`; Phase 3
    mount/key setup delegates to `prepare_stage3_mounts_and_keys`, and Phase 3
    timeout and failure paths pass prior bootstrap stages (`stage3-init`,
    `stage1`, `seed-ready`, `seed-update`) to `handle_build_timeout` and
    `handle_build_failure` in `lib/build/lifecycle.sh`.
- **`bin/update.sh`**:
  - `required_commands`: `dirname`, `realpath`, plus `lib/common.sh` and
    `lib/build.sh`.
  - Flow: calls `init_stage_build`, runs `emaint --fix binhost` (unless
    `--skip-binhost-fix` is set and `Packages` exists), optionally emerges
    `--oneshot` `--packages`, runs `--deep --newuse --update @system` (unless
    `--skip-system` is set), `--depclean`, and `@preserved-rebuild` followed by
    a second `--depclean` only when `/var/lib/portage/preserved_libs_registry`
    contains entries, then republishes versioned
    `stages/<profile_slug>/<version>/` archives (`.tar.zst` and `.sig`),
    clearsigned `stage3-<profile_slug>.latest.asc` pointers, and binpkgs via
    `finish_stage_build`.
  - Required option: `-p|--profile` (`PROFILE`).
  - Optional options: `-P|--packages` (`PACKAGES`, default `""`),
    `-e|--usepkg-exclude` (`USEPKG_EXCLUDE`, default `""`), `-t|--timeout`,
    `--start-time`, `-r|--resume-id`.
  - Flags (default `0`): `-s|--skip-system` (`SKIP_SYSTEM`),
    `--skip-binhost-fix` (`SKIP_BINHOST_FIX`), `-R|--resume` (`RESUME`,
    requires `RESUME_ID`), `--no-jobs` (`NO_JOBS`), `--no-resume-save`
    (`NO_RESUME_SAVE`, passed to `handle_build_timeout` to skip resume snapshot
    upload, clear prior snapshots, upload binpkgs, and exit `124`).
- **`bin/build.sh`**:
  - `required_commands`: `dirname`, `realpath`, plus `lib/common.sh` and
    `lib/build.sh`.
  - Flow: calls `init_stage_build`, runs `emaint --fix binhost` (unless
    `--skip-binhost-fix` is set and `Packages` exists), emerges optional
    `PRE_PACKAGES`, then emerges `app-portage/gentoolkit` with `PACKAGES` in
    one `emerge` call before `--depclean` and
    `revdep-rebuild.sh -- --usepkg=n`, optionally runs `eclean-pkg --deep` +
    `emaint --fix binhost`, and calls `finish_stage_build` with
    `publish_stage=""` (syncing binpkgs to S3 without overwriting `stage3`).
  - Required option: `-p|--profile` (`PROFILE`).
  - Optional options: `-P|--packages` (`PACKAGES`; falls back to
    `resolve_profile_packages` if whitespace-only), `-Q|--pre-packages`
    (`PRE_PACKAGES`; falls back to `resolve_pre_packages` only when both
    `PACKAGES` and `PRE_PACKAGES` are whitespace-only), `-e|--usepkg-exclude`,
    `-t|--timeout`, `--start-time`, `-r|--resume-id`.
  - Flags (default `0`): `-c|--clean` (`CLEAN_BINPKGS`, rejected only when
    `PACKAGES` contains non-whitespace characters), `--skip-binhost-fix`,
    `-R|--resume`, `--no-jobs`, `--no-resume-save` (`NO_RESUME_SAVE`, passed to
    `handle_build_timeout` to skip resume snapshot upload, clear prior
    snapshots, upload binpkgs, and exit `124`).
- **`bin/build.py`**:
  - Catalyst `targets/stage1/build.py` derivative (`GPL-2.0-or-later`, zero CLI
    args), invoked inside the seed chroot during `bootstrap.sh` Stage 1.
  - `scan_profile` stacks `packages` and `packages.build` across
    `portage.settings.profiles`, resolves `<cat>/<pkg>` via `dep_getkey`,
    strips leading `*`, and prints space-separated atoms to `stdout` for
    `emerge --root="/tmp/stage"`.

### Target Disk Installer (`bin/install.sh`)

- `required_commands`: `blkid`, `btrfs`, `dirname`, `mkfs.btrfs`, `mkfs.fat`,
  `realpath`, `sfdisk`, `sync`, `udevadm`, `wipefs` (plus `base32`, `chmod`,
  `cryptsetup`, `fold`, `head`, `mktemp`, `paste`, `shred`,
  `systemd-cryptenroll` when `--encrypt` is set, plus `lib/common.sh`; also
  sources `lib/image.sh`).
- Required options: `-p|--profile`, `-d|--drive`, `-s|--swap` (non-negative
  integer swapfile size in GiB, validated against `^[0-9]+$`).
- Optional options & flags: `-e|--encrypt` (flag, default `0`), `-u|--user`
  (`USERNAME`, validated unconditionally via `validate_username` against
  `^[a-z_][a-z0-9_-]*$` and `!= "root"` for both CLI and interactive input),
  `--password-file` (`PASSWORD_FILE`, preferred), `--password` (`PASSWORD`,
  deprecated with argv-exposure warning; prompted if empty), `--pin-file`
  (`TPM2_PIN_FILE`, preferred), `--pin` (`TPM2_PIN`, deprecated with
  argv-exposure warning; prompted if `ENCRYPT=1` and empty).
- Execution flow:
  - **Privilege & partitioning**: Re-execs under
    `unshare --mount --propagation private` via
    `reexec_private_mount_namespace "_INSTALL_UNSHARED"`, traps `INT`/`TERM`
    to run `managed_cleanup_all`, partitions GPT (`1GiB` EFI System Partition
    (`ESP`), `type=U` + Discoverable Partitions Specification (`DPS`) root via
    `get_root_partition_type`), waits for partition block devices via
    `wait_for_partition_devices`, and if `--encrypt` is set,
    generates and validates a non-empty 20-byte base32 `EMERGENCY RECOVERY KEY`
    before creating `luks_key_file` or running `cryptsetup luksFormat`,
    initializes LUKS2 with temp secrets in `/run` (falling back to
    `${TMPDIR:-/tmp}`) registered for `EXIT` shredding via
    `register_secret_temp_file`/`register_secret_temp_dir`, prints the recovery
    key and waits interactively for `[Enter]`, and enrolls TPM2 PCR 7 with PIN
    (`systemd-cryptenroll --tpm2-device=auto --tpm2-pcrs=7
    --tpm2-with-pin=yes`). Validates non-empty `BOOT_UUID` and `ROOT_UUID`
    immediately after `udevadm settle` and `blkid`.
  - **Subvolumes & packages**: Creates 8 Btrfs subvolumes (`@`, `@home`,
    `@var_log`, `@var_tmp`, `@var_tmp_portage`, `@var_cache_binpkgs`,
    `@var_cache_binhost`, `@swap`), fetches `stage3`, configures
    `portage/install` + `BINPKG_REPOS`, and emerges `@world` +
    `IMAGE_BASE_PACKAGES` (from `lib/image.sh`) + installer-specific packages
    (plus `sys-boot/mokutil`, `sys-firmware/intel-microcode`, and
    `sys-firmware/sof-firmware` on `amd64`/`x86_64`).
  - **Boot & config**: Sets Plymouth `bgrt` before emerging
    `sys-kernel/gentoo-kernel` and running `--depclean`, generates `/etc/fstab`
    + `Secure Boot Certificate.der`, persists repos (`move` mode), and installs
    `systemd-boot` (`bootctl --no-variables install`).
  - **Provisioning**: Runs `run_verified_ansible`, locks `root`, creates
    `USERNAME` in `wheel`, and flushes target storage (`btrfs filesystem sync`
    + `sync`) before unmounting and, when `--encrypt` is set, closing LUKS.

### Image Builders

All four (`bin/build-install.sh`, `bin/build-gce.sh`, `bin/build-oci.sh`,
`bin/build-ps4.sh`) accept only required `-p|--profile` (`PROFILE`), source
`lib/common.sh`, `lib/build.sh`, and `lib/storageto.sh` (plus `lib/image.sh`
for disk image builders and `lib/cloud-image.sh` for GCE/OCI), sign outputs via
`sign_file` (or single-pass `write_and_sign_stream` for streaming tar archives
in `build-gce.sh` and `build-ps4.sh`), upload output + `.sig` to `storage.to`
(`upload_to_storageto`, 7-day temporary image hosting), and remove build
artifacts on completion.

- **`bin/build-install.sh`**:
  - `required_commands` adds `awk`, `date`, `dirname`, `du`, `mkfs.fat`,
    `mksquashfs`, `realpath`, `sed`, `truncate`, `xorriso` (sources
    `lib/common.sh`, `lib/build.sh`, `lib/storageto.sh`).
  - Calls `reexec_private_mount_namespace "_INSTALL_ISO_UNSHARED"` and builds
    `install-<profile>-<YYYYMMDD>.iso`.
  - **Packages & config**: Emerges live packages (`--buildpkg=n --usepkgonly`),
    deletes `root` password, enables `NetworkManager*` +
    `systemd-resolved.service`, copies repo code into `/opt/fluffy-couscous`
    (symlinked at `/usr/local/bin/install.sh`) with a `0600` `.env` containing
    **only** read-only `S3_RO_SECRET_ACCESS_KEY` so `install.sh` can fetch
    `stage3` and binpkgs from S3.
  - **Bootloader & packaging**: Builds FAT32 `esp.img` with Shim
    (`BOOT${EFI_ARCH^^}.EFI`, `mm${EFI_ARCH}.efi`) chainloading
    `systemd-boot${EFI_ARCH}.efi.signed` (named `grub${EFI_ARCH}.efi` per
    Shim's default second-stage path) + `Secure Boot Certificate.der`,
    compresses zstd SquashFS (`LiveOS/squashfs.img`), and packs a hybrid UEFI
    ISO with `xorriso`.
- **`bin/build-gce.sh`**:
  - `required_commands` adds `awk`, `date`, `dirname`, `du`, `realpath`, `tar`
    (sources `lib/common.sh`, `lib/build.sh`, `lib/image.sh`,
    `lib/cloud-image.sh`, `lib/storageto.sh`).
  - Thin entrypoint that requires `IMAGE_USER` and `IMAGE_SSH_PUBLIC_KEY`,
    calls `reexec_private_mount_namespace "_GCE_UNSHARED"` and
    `start_binary_packages_mount "${PROFILE}"`, delegates 10 GiB GPT/Btrfs disk
    setup, package installation, `install_secureboot_cert`
    (`--secureboot-cert`), `bootctl`, `run_verified_ansible`, `IMAGE_USER` SSH
    provisioning, and machine-ID scrubbing to `build_cloud_disk_image` with
    serial console `ttyS0,38400n8d`, and streams
    `gce-<profile>-<YYYYMMDD>.tar.gz` + `.sig` in one pass via
    `write_and_sign_stream` with `tar --format=oldgnu --sparse` (`pigz` or
    `gzip`).
- **`bin/build-oci.sh`**:
  - `required_commands` adds `awk`, `date`, `dirname`, `du`, `qemu-img`,
    `realpath` (swaps `tar` for `qemu-img` vs. `build-gce.sh`; sources
    `lib/common.sh`, `lib/build.sh`, `lib/image.sh`, `lib/cloud-image.sh`,
    `lib/storageto.sh`).
  - Thin entrypoint that selects arch-specific serial console
    (`ttyAMA0,115200` for `arm64`/`aarch64`, `ttyS0,115200` for
    `amd64`/`x86_64`), calls `reexec_private_mount_namespace "_OCI_UNSHARED"`,
    `start_binary_packages_mount "${PROFILE}"`, and `build_cloud_disk_image`
    (omitting `--secureboot-cert`), and converts `disk.raw` via
    `qemu-img convert -c -m 16 -W -f raw -O qcow2` to
    `oci-<profile>-<YYYYMMDD>.qcow2` + `sign_file`.
- **`bin/build-ps4.sh`**:
  - `required_commands` adds `awk`, `blkid`, `date`, `dirname`, `du`,
    `mkfs.btrfs`, `realpath`, `truncate`, `udevadm` (sources `lib/common.sh`,
    `lib/build.sh`, `lib/image.sh`, `lib/storageto.sh`; omits
    `lib/cloud-image.sh` so `dosfstools`/`sfdisk` are not required).
  - Calls `reexec_private_mount_namespace "_PS4_UNSHARED"` and
    `start_binary_packages_mount "${PROFILE}"`.
  - **Disk & config**: Formats 10 GiB unpartitioned `linux.img` (`PS4LINUX`
    Btrfs label, no swap/ESP/kernel/bootloader), runs `udevadm settle` before
    reading and validating non-empty `ROOT_UUID` via `blkid`, emerges
    `IMAGE_BASE_PACKAGES`, runs `run_verified_ansible`, deletes `root`
    password, writes `/etc/xdg/monitors.xml` +
    `/etc/skel/.config/monitors.xml` (LG TV `HDMI-1` workaround) and
    `/etc/environment.d/99-ps4-mutter-cursor.conf`
    (`MUTTER_DEBUG_DISABLE_HW_CURSORS=1` for software cursor capture).
  - **Packaging**: Stages ebuild repositories on
    `${TARGET_ROOT}/var/db/.repos-tmp` (`mount_target_repo_staging`), calls
    `configure_portage_profile`, `configure_portage_overlay_masks`,
    `persist_ebuild_repositories` in `move` mode
    (`unmount_target_repo_staging`), and empty `make.conf`, strips machine
    identifiers via `scrub_target_machine_id`, and streams
    `${BUILD_DIR}/ps4/linux.img.tar.zst` + `.sig` (un-dated fixed filename
    expected by PS4 `thebe-initramfs`) in one pass via `write_and_sign_stream`
    with `package_sparse_image "${RAW_IMAGE}" -`.

### PR-Gated Overlay Sync (`bin/sync-overlay.sh`)

- `required_commands`: `awk`, `cat`, `dirname`, `gh`, `git`, `mktemp`,
  `realpath`, `rm`, `sort`, plus `lib/core.sh` tools (and conditionally
  `chmod`, `gpg`, `gpgconf` + `lib/common/gpg.sh` when `--sign` is set).
- Required options: `--overlay <name>`, `--fork <owner/repo>`,
  `--upstream <owner/repo>` (parsed via `lib/common/cli.sh`).
- Optional options: `--branch <branch>` (default `master`), `--sign` (sign
  non-sensitive sync merge commits using `SIGNING_KEY` in an isolated ephemeral
  `GNUPGHOME` via `_create_empty_isolated_gnupghome` /
  `cleanup_ephemeral_gnupghome` and verify commits via
  `_check_validsig_fingerprint`), `--unmask-file <path>` (default
  `${WORK_DIR}/portage/stage3/package.unmask/overlays`), `--fork-url <url>`,
  `--upstream-url <url>`, `-h|--help`.
- Behavior: extracts `<cat>/<pkg>` matching `::<overlay>` from `--unmask-file`
  (`parse_sensitive_prefixes`, stripping operators/slots/USE flags and always
  adding `eclass`, `metadata`, and `profiles` since shared
  eclasses/metadata/profiles affect unmasked packages). Diffs
  `fork/<branch>..upstream/<branch>` using `git_network_retry` from
  `lib/common/retry.sh` (with per-call `-c http.lowSpeedLimit` /
  `-c http.lowSpeedTime` stall timeouts and retries across `ls-remote`,
  `fetch`, and `push`): pushes `fork/<branch>` with `--force-with-lease` when
  no allowlisted paths changed (creating a GPG-signed merge commit via
  `git commit-tree` when `--sign` is enabled), or pushes
  `sync/upstream-<branch>` and creates/updates a GitHub PR (`gh pr list`,
  `gh pr create`, and `gh pr edit` via `retry_command` using
  `GH_RETRY_MAX_ATTEMPTS` and `GH_RETRY_DELAY`) listing up to 50 matched paths.

## Invariants

- All `bin/*.sh` scripts using `lib/common.sh` reject unknown options and
  unexpected positional arguments (`cli_parse`), validate package atoms via
  `validate_package_atoms`, and pass atoms safely via `printf -v ... '%q'` or
  positional args to `chroot_run`.
- `build-gce.sh`, `build-install.sh`, `build-oci.sh`, `build-ps4.sh`, and
  `install.sh` run `cli_parse`, `check_root`, and `check_required_commands`
  first, then re-exec under `unshare --mount --propagation private` with a
  unique `_${TARGET}_UNSHARED=1` guard via `reexec_private_mount_namespace`
  and register mounts/cryptsetup/loops with `managed_*` so
  `managed_cleanup_all` tears down in Last-In, First-Out (`LIFO`) order.
- The disk image builders (`build-gce.sh`, `build-oci.sh`, `build-ps4.sh`) call
  idempotent `start_binary_packages_mount "${PROFILE}"` right after `unshare`
  so S3 `vfs/refresh` warmup overlaps local disk and Btrfs preparation.
- Signing keys (`SIGNING_KEY`, `SECUREBOOT_KEY`) and read-write S3 credentials
  (`S3_SECRET_ACCESS_KEY`) never enter built target images or live ISOs
  (`build-install.sh` writes only `S3_RO_SECRET_ACCESS_KEY`).
- GCE, OCI, and PS4 images strip `/etc/machine-id`, `/var/lib/dbus/machine-id`,
  `/etc/hostname`, `/root/.ansible`, and `/etc/ssh/ssh_host_*` via
  `scrub_target_machine_id` before packaging.
- All `bin/*.sh` scripts separate `readonly`/`local`/`export`/`declare`
  declarations from command substitutions (ShellCheck SC2155) so failed lookups
  (`get_profile_arch`, `get_efi_arch`, `blkid`, `date`, recovery keygen)
  propagate non-zero exit status under `set -euo pipefail`.
- `build-gce.sh`, `build-oci.sh`, and `install.sh` validate non-empty
  `BOOT_UUID` and `ROOT_UUID` immediately after `udevadm settle` and `blkid`;
  `build-ps4.sh` runs `udevadm settle` after `mkfs.btrfs` and validates
  non-empty `ROOT_UUID`; `install.sh` validates non-empty `RECOVERY_KEY` before
  writing `luks_key_file` or running `cryptsetup luksFormat`.
- `sync-overlay.sh` deletes its temp directory on `EXIT`, fails closed on
  prefix-parser (`parse_sensitive_prefixes`) or `git diff` errors before
  signing or pushing, and guards direct branch pushes with
  `--force-with-lease`.

### Extension Boundaries

- **Adding CLI options (`common.sh`-based scripts)**: Call
  `cli_define_option var_name switches desc [required=0] [default=""]`,
  `cli_define_flag var_name switches desc [default=0]` (supports long-only
  switches like `--skip-binhost-fix`), or
  `cli_define_env var_name desc [required=0]` before `cli_parse "${@}"`, mark
  variables `readonly` after validation, and validate atoms/paths via
  `validate_*`. On `--resume`, CRIU restores the running `emerge` tree inside
  `/btrfs.img`, so options affecting post-`emerge` steps (`--clean`,
  `--packages` in `update.sh`) take effect only after restore completes,
  whereas initial `configure_portage`/seed options only run before the first
  checkpoint.
- **Adding a target image builder**: Create `bin/build-<target>.sh`, declare
  only the script's direct host tools in `required_commands=()` before sourcing
  `lib/common.sh`, `lib/build.sh`, and the needed opt-in facades
  (`lib/image.sh`, `lib/cloud-image.sh`, `lib/storageto.sh`), re-exec under
  `unshare --mount --propagation private` after `check_required_commands` via
  `reexec_private_mount_namespace`, reuse `build_cloud_disk_image` for
  GPT/Btrfs cloud targets (or `IMAGE_BASE_PACKAGES`,
  `prepare_chroot_environment`, `chroot_run`, `run_verified_ansible`,
  `configure_portage_overlay_masks` / `finalize_target_portage`,
  `scrub_target_machine_id`, and `finalize_target_image` for custom layouts
  like `build-ps4.sh`), then package, sign (`sign_file` or
  `write_and_sign_stream`), and upload via `upload_to_storageto`.
- **Extending `sync-overlay.sh`**: Define CLI options and environment variables
  via `cli_define_option`, `cli_define_flag`, and
  `cli_define_env var_name desc [required=0]` (`lib/common/cli.sh`) before
  `cli_parse "${@}"` and keep direct tool dependencies declared in
  `required_commands`.

## Side Effects

- Mutates `${BUILD_DIR}` subdirectories (`seed/`, `stage/`, `repos/`, `esp/`,
  `iso/`, `gce/`, `oci/`, `ps4/`, `target/`, `install/`), host binpkg overlay
  directories (`BINPKGS_HOST_DIR` or `/tmp/fluffy-binpkgs.*`), host
  loop/LUKS2/FUSE/OverlayFS/Btrfs mounts, and `/btrfs.img` + `/mnt/btrfs` under
  CRIU resume mode.
- Writes/deletes S3 objects (`stages/<profile_slug>/<version>/` archives and
  `.sig` files, clearsigned `stage3-<profile_slug>.latest.asc` pointers with
  legacy root `stage3-<profile_slug>.tar.zst` fallback, `binpkgs/<profile>/`,
  `resumes/`, `logs/`), uploads target images + `.sig` to `storage.to`, and,
  via `sync-overlay.sh`, mutates Git branches and GitHub PRs.
- `install.sh` destructively wipes and formats `INSTALL_DRIVE`.

## Verification

- Run static checks and the full offline mocked suite from repo root via
  `./lint.sh` (or run Python tests directly with
  `PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py`, also compatible with
  `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests`).
- Coverage spans `tests/test_*.py` and `tests/test_*.sh`, including `bin/` CLI
  contracts, `lint.sh` style rules, `build-install.sh` SquashFS flags,
  `install.sh` validation/secrets/Plymouth emerge order, shared image builder
  and FIFO signing helpers, cleanup/resource hardening, parallel finish stage,
  SC2155/UUID validation, `sync-overlay.sh` PR gating, atom/profile
  validation, and chroot env passing.
