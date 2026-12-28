# lib (Shared Runtime, Portage, Trust Isolation, and CRIU Orchestration)

## Overview

`lib/` provides all reusable Bash and Python runtime modules:
- [`core.sh`](./core.sh): thin lightweight core facade loader over 4 pure
  domain modules in `lib/common/`: `logging.sh`, `cli.sh`, `validate.sh`, and
  `retry.sh` (zero `.env`/`config/env`, host-tool, or `EXIT`-trap coupling).
- [`common.sh`](./common.sh): thin host facade loader that auto-sources
  `lib/core.sh` if unset and loads the remaining 10 pure domain modules in
  `lib/common/`: `fs.sh`, `archive.sh`, `resources.sh`, `repos.sh`, `gpg.sh`,
  `s3.sh`, `portage.sh`, `chroot.sh`, `ansible.sh`, and `target.sh`.
- [`build.sh`](./build.sh): thin core facade loader over 8 pure domain modules
  in `lib/build/`: `logs.sh`, `keys.sh`, `stages.sh`, `binpkgs-mount.sh`,
  `binpkgs-upload.sh`, `criu-timeout.sh`, `criu.sh`, and `lifecycle.sh`.
- [`storageto.sh`](./storageto.sh): thin opt-in facade loader over
  `lib/build/storageto.sh` (`storage.to` uploads).
- [`image.sh`](./image.sh): thin opt-in facade loader over `lib/build/image.sh`
  (target image scrubbing helper `scrub_target_machine_id` and
  `IMAGE_BASE_PACKAGES`).
- [`cloud-image.sh`](./cloud-image.sh): thin opt-in facade loader over
  `lib/build/cloud-image.sh` (GPT/Btrfs cloud disk image builder).
- [`chroot_proc.py`](./chroot_proc.py): `/proc` chroot scanner for CRIU safe
  points and process teardown.
- [`binpkg_upperdir.py`](./binpkg_upperdir.py): OverlayFS binary-package
  `upperdir` inspector for S3 delta/sync planning.
- [`check_overlay_allowlist.py`](./check_overlay_allowlist.py): cross-repo
  overlay allowlist drift checker comparing
  `portage/stage3/package.{mask,unmask}/overlays` against
  `potential-memory/roles/portage/defaults/main.yml`.
- [`lint_checks.py`](./lint_checks.py): thin static lint CLI facade (`style`,
  `invariants`, `workflow-yaml`) invoked by `lint.sh`, backed by modular
  analyzers in `lib/lint/` (`__init__.py`, `scanner.py`, `style.py`,
  `invariants.py`, `errexit_parser.py`, `errexit.py`, `workflow_yaml.py`).
- [`workaround.sh`](./workaround.sh): Clang/LLD/aria2 bootstrap workaround.

## Interface

### `lib/core.sh`

Thin lightweight core facade loader: sets include guard `_CORE_SH_INCLUDED=1`
and `readonly WORK_DIR`, appends only the 8 non-built-in commands directly
invoked by `lib/core.sh` and its 4 core modules (`awk`, `basename`, `dirname`,
`find`, `git`, `realpath`, `rm`, `sleep`) to `required_commands`, and sources
`logging.sh`, `cli.sh`, `validate.sh`, and `retry.sh` under `lib/common/`. Does
not source `.env` or `config/env`, does not install an `EXIT` trap, and never
appends host/disk/chroot tools (`btrfs`, `cryptsetup`, `losetup`, `mount`,
`rclone`, `unshare`).

### `lib/common.sh`

Thin host facade loader: auto-sources `lib/core.sh` if `_CORE_SH_INCLUDED` is
unset, sets include guard `_COMMON_SH_INCLUDED=1`, appends the 40 host tools
directly invoked by `lib/common.sh` and its 10 host modules to
`required_commands`, loads `.env` while preserving pre-existing exported env
vars, sources `config/env` marking its variables `readonly`, sources the
remaining 10 pure domain modules under `lib/common/`, marks
`_CHROOT_DEFAULT_PATH` and `*_MOUNT_OPTIONS` `readonly`, and installs
`trap managed_cleanup_all "EXIT"`. Each module under `lib/common/` can also be
sourced individually with no load-time traps or `readonly` mutations.

- **Logging & checks (`lib/common/logging.sh`)**:
  - `log_info`, `log_warn`, `log_error`, `log_debug` (enabled via
    `DEBUG`/`FLUFFY_DEBUG`).
  - `check_required_commands`.
- **CLI parser (`lib/common/cli.sh`)**:
  - `cli_define_option(var_name, switches, desc, required=0, default="")`,
    `cli_define_flag(var_name, switches, desc, default=0)`,
    `cli_define_env(var_name, desc, required=0)`, `cli_show_help()`,
    `cli_parse("$@")` (handles `--opt=val`, `-o=val`, `--`, `-h|--help`,
    dynamic switch column width, optional `Environment:` section, rejects
    unknown flags, positional args including any trailing args after `--`, and
    missing required options while allowing bare `--`).
- **Filesystem (`lib/common/fs.sh`) & archives (`lib/common/archive.sh`)**:
  - Host helpers: `create_directory`, `create_nocow_directory` (best-effort
    `chattr +C` on empty directories), `remove_file`, `remove_directory`,
    `force_remove`, `recursive_copy`
    (`cp --no-dereference --recursive --remove-destination`), `create_file`,
    `create_symbolic_link`.
  - Chroot-safe helpers (backed by `_resolve_chroot_root`,
    `_parse_chroot_segments`, `_validate_chroot_segments`,
    `_validate_chroot_path_parts`, and `_resolve_chroot_parent_and_leaf` for
    newline/CR rejection, component-wise symlink rejection, canonical root
    containment, and atomic temp-file writes): `validate_chroot_path`,
    `validate_chroot_read_path`, `chroot_validate_tree` (awaits its `find`
    producer PID via `wait` so `EACCES` or scan errors fail closed),
    `chroot_create_directory`, `chroot_create_nocow_directory`, `chroot_chmod`,
    `chroot_create_empty_file`, `chroot_create_file`, `chroot_install_file`,
    `chroot_append_file` (backed by `_chroot_write_atomic_file`),
    `chroot_remove`, `chroot_managed_mount`, `chroot_create_symlink`.
  - Archives: `tar_extract` (`--no-overwrite-dir --numeric-owner
    --preserve-permissions --xattrs-include="*.*"`, `zstd --long=31` for
    `.tar.zst`/`.zst`), `tar_create` (`TAR_COMPRESS_PROGRAM` default
    `zstd --threads=0 -3`).
- **GPG domain isolation & resume encryption (`lib/common/gpg.sh`)**:
  - Keyring lifecycle: `_create_private_gnupg_dir` (shared `/run` fallback
    `mktemp --directory` and `chmod 0700`), `ensure_ephemeral_gnupghome`,
    `_create_empty_isolated_gnupghome`, `_create_resume_gnupghome` (delegating
    to `_create_empty_isolated_gnupghome`), `create_isolated_gnupghome`,
    `cleanup_isolated_gnupghome`, `cleanup_ephemeral_gnupghome`,
    `_extract_primary_fingerprints` (primary `pub` fingerprints only, ignoring
    `sub`), `_check_validsig_fingerprint`, `_is_github_https_url`,
    `_log_git_verify_failure_details`.
  - Verification: `verify_file(sig, file, key_file)` (`-` reads signed payload
    from stdin), `verify_clearsigned_text(key_file)`,
    `verify_git_commit(repo_dir, commit, key_file, [repo_url])` (checks
    `repo_url` or `origin` remote URL via `_is_github_https_url`, additionally
    trusts `GITHUB_PUBLIC_KEY_FILE` (`keys/github.asc`) only for
    `https://github.com/<owner>/<repo>` repositories, and logs GPG verification
    status details on failure).
  - Resume encryption (isolated `GNUPGHOME` using CI-only
    `RESUME_ENCRYPTION_KEY` via FD 3): `encrypt_resume_file(in, out)` (`-` for
    stdin/stdout; OpenPGP AEAD AES-256-OCB via `gpg --cipher-algo AES256
    --compress-algo none --force-ocb --symmetric`),
    `decrypt_resume_file(in, [out])` (`-` for stdin/stdout; validates leading
    OpenPGP symmetric packet header tags 3/18/20 before stdout, enforces
    `--status-fd` `BEGIN_DECRYPTION` + `DECRYPTION_OKAY`, removes partial output
    files on failure, and supports both AEAD OCB and legacy CFB archives).
- **Validators & profile/package resolvers (`lib/common/validate.sh`)**:
  - `validate_path_segment`, `validate_non_negative_integer`,
    `validate_username`, `validate_relative_path`, `validate_package_atoms`,
    `normalize_target_root`, `strip_env_carriage_returns` (strips `\r` from
    comma-separated environment variable names via namerefs).
  - `parse_profile` (defaults repo to `gentoo` when `:` omitted),
    `parse_profile_vars(target_profile, out_repo_var, out_profile_var)`
    (populates caller variables via `parse_profile` with
    `validate_path_segment` and `validate_relative_path`), `get_profile_arch`
    (extracts first segment of `repo_profile`), `get_root_partition_type`,
    `get_efi_arch`, `list_profiles`, `resolve_profiles` (validates and
    deduplicates whitespace-separated profile overrides against
    `list_profiles`, defaulting to all configured profiles when empty),
    `read_package_list`, `resolve_profile_packages`, `resolve_pre_packages`.
- **LIFO managed resources & hooks (`lib/common/resources.sh`)**:
  - `check_root` (marks `WORK_DIR` `rprivate` if in `/proc/mounts`).
  - `reexec_private_mount_namespace(guard_var, script_path, args...)`
    (validates `guard_var` and re-execs under
    `unshare --mount --propagation private` when `${!guard_var:-0} != "1"`).
  - `register_mount_array(array_name)`, `managed_mount(array_name, args...)`,
    `managed_unmount_all(array_name)`.
  - `managed_cryptsetup(open|close|...)` (`close` closes only devices tracked
    in `_active_crypt_devices` and preserves tracking on failure),
    `managed_cryptsetup_close_all` (guards `udevadm settle` and
    `cryptsetup close`).
  - `managed_losetup(attach|detach|...)` (`detach` retries up to
    `_LOSETUP_DETACH_RETRIES` default `5` with `_LOSETUP_DETACH_RETRY_DELAY`
    default `0.5`s after `udevadm settle`, retains the device in
    `_active_loop_devices` on failure, and returns non-zero),
    `managed_losetup_detach_all` (guards `udevadm settle` and warns on detach
    failures).
  - `register_failure_hook(fn)`, `register_exit_hook(fn)` (registers LIFO exit
    callbacks invoked with `exit_code` under `set +e`),
    `register_temp_path(path)`, `unregister_temp_path(path)`,
    `cleanup_temp_paths` (LIFO non-secret temp-path cleanup invoked by
    `managed_cleanup_all` and `_cleanup_background_worker`),
    `register_secret_temp_file(path)`, `register_secret_temp_dir(path)`,
    `cleanup_secret_temp_paths`, `managed_cleanup_all` (disables `errexit` via
    `set +e`, runs `_failure_hooks` on non-zero exit, runs `_exit_hooks` in
    LIFO order, guards every teardown helper with warnings, runs
    `cleanup_temp_paths` and `cleanup_secret_temp_paths`, and exits with the
    saved `exit_code`).
- **Retries (`lib/common/retry.sh`), repos (`lib/common/repos.sh`) & S3
  (`lib/common/s3.sh`)**:
  - Retries (`lib/common/retry.sh`, loaded by `lib/core.sh`):
    `retry_command(max_attempts, base_delay, cmd...)` (bounded exponential
    backoff retry helper), `_git_network_attempt`, and `git_network_retry`
    (injects `-c http.lowSpeedLimit` default `1000` and
    `-c http.lowSpeedTime` default `60` via `GIT_HTTP_LOW_SPEED_{LIMIT,TIME}`
    and retries via `retry_command` using `GIT_RETRY_MAX_ATTEMPTS` default `3`
    and `GIT_RETRY_DELAY` default `2`, with optional `--portage-dir`,
    `--remove-dir`, and `--clean-dir`).
  - Ebuild repos (`lib/common/repos.sh`): `load_ebuild_repositories`,
    `_is_portage_owned_repo`, `_can_sync_repo_as_portage`, `_run_portage_git`,
    `_sync_ebuild_repository` (clones and updates with `git_network_retry`,
    `-c checkout.workers=0`, and `--no-tags` as `250:250` via `setpriv` when
    root can traverse the staging dir, cleaning partial clone directories
    between retries and falling back to root `git -c safe.directory=...` +
    worker `chown --recursive 250:250`), `_validate_positive_job_limit`,
    `_run_repo_worker_pool` (shared bounded-concurrency FIFO worker pool used
    by `_sync_repo_entry_worker` / `download_ebuild_repositories` and
    `_persist_repo_entry_worker` / `persist_ebuild_repositories`),
    `download_ebuild_repositories` (`REPO_SYNC_JOBS` default `5`; sets
    `250:250` on `LOCAL_REPOS_DIR` when root),
    `start_ebuild_repositories_download` /
    `finish_ebuild_repositories_download` /
    `cancel_ebuild_repositories_download` (background repo sync with isolated
    `GNUPGHOME` cleanup trap and parent-shell guard update), plus shared
    `/proc` process helpers (`_collect_process_children`, `_is_process_alive`,
    `_wait_for_pids_exit`, `_signal_pids`, `_terminate_background_worker`).
  - Repo mounts & config: `configure_ebuild_repositories` (writes
    `/etc/portage/repos.conf/<repo>.conf` without `clone-depth` or `sync-depth`
    because Portage's `git` sync module (`portage(5)` /
    `portage.sync.modules.git.GitSync`) defaults both to `1` for non-volatile
    `/var/db/repos/*` repos owned by `root` or `portage`),
    `mount_repos(target_root)` (read-only (`RO`)), `unmount_repos`,
    `mount_target_repo_staging(staging_dir)` /
    `unmount_target_repo_staging(staging_dir)` (bind-mounts `${staging_dir}`
    over `${LOCAL_REPOS_DIR}` in `_active_repo_cache_mounts` for target-side
    staging and LIFO cleanup).
  - S3 helpers: `s3_rclone` (`--checkers 16`, `--contimeout 30s`,
    `--low-level-retries 10`, `--multi-thread-streams 16`, `--retries 5`,
    `--retries-sleep 5s`, `--s3-chunk-size 32M`, `--s3-upload-concurrency 8`,
    `--timeout 5m`, `--transfers 16`,
    `RCLONE_S3_SECRET_ACCESS_KEY="${S3_SECRET_ACCESS_KEY:-${S3_RO_SECRET_ACCESS_KEY}}"`
    via inline env), `_s3_rclone_batch_op` (shared `--files-from-raw
    --no-traverse` temp-list runner behind `s3_rclone_copy_files` and
    `s3_rclone_delete_files`), `_s3_rclone_is_not_found` (treats `rclone` exit
    codes `3`/`4` as genuine not-found), `_s3_rclone_lsf` (captures `s3_rclone
    lsf` stdout via nameref and stderr in a registered temp file cleaned on
    every exit path, returning `0` with empty output on `3`/`4` and replaying
    stderr with the exact exit code on transport/auth errors).
  - `fetch_project_stage(target_root, profile, stage_type)`: delegates to
    `_s3_create_stage_download_dir` (`TMPDIR` space probe + `chattr +C`),
    `_s3_resolve_stage_archive_key` (bucket-root pointer lookup via
    `_s3_rclone_lsf` and legacy fallback), and
    `_s3_fetch_verified_stage_pointer` (`s3_rclone cat`,
    `verify_clearsigned_text` against `SIGNING_PUBLIC_KEY_FILE`, and
    `validate_relative_path`/`validate_path_segment` checks for
    `stages/<profile_slug>/<version>/<stage_filename>`), failing closed on
    `lsf`/`cat`/signature/key errors before downloading, verifying, and
    extracting the matched archive and `.sig`.
- **Portage (`lib/common/portage.sh`) & chroot (`lib/common/chroot.sh`)**:
  - `remove_portage_configuration`, `configure_portage_profile`,
    `configure_portage_overlay_masks`, `load_binpkg_repositories`,
    `configure_portage_binary_packages`.
  - `configure_portage(target_root, profile, portage_conf_name)`: delegates to
    `_install_portage_config_tree` (verifies `src_conf_dir` exists before
    creating target dirs, rejects dangling symlinks under `find -L`, and
    awaits both `find` producer PIDs via `wait`), `_prepare_portage_cache_dirs`,
    `_configure_portage_gpg_keyring`, and `_mask_chroot_installkernel` to set
    profile, copy `portage/<name>/.`, create `250:250` `0775`
    `var/cache/distfiles` and `var/tmp/portage`, run `getuto`, stage
    `SIGNING_PUBLIC_KEY_FILE` import in a host-isolated `0700` temp homedir
    with `--no-options` and symlink checks before writing `0755`
    `etc/portage/gnupg` and `0644` keyring files, and mask
    `05-check-chroot.install`.
  - `prepare_chroot_filesystem(target_root)`: creates minimal chroot
    directories, `250:250` `0775` nocow `var/cache/distfiles` and
    `var/tmp/portage`, `1777` `var/tmp`, device nodes, and
    `/dev/{ptmx,fd,stdin,stdout,stderr}` symlinks without host bind-mounts.
  - Process & execution: `is_chroot_process`, `kill_chroot_processes`,
    `_validate_chroot_env_entry`, `_parse_chroot_run_options`
    (`caller_name, out_env_array, out_args_array, args...`; shared
    `--env`/`--` option parser for `chroot_run` and `chroot_run_criu`),
    `chroot_run([--env KEY=VAL]..., [--], target_root, cmd...)` (`env
    --ignore-environment` allowlist inside
    `unshare --fork --ipc --mount --pid --uts` with `pivot_root` and private
    `proc`/`devpts`/`tmpfs` mounts for `/run` and `/dev/shm`, or delegates to
    `chroot_run_criu` when `CHROOT_TIMEOUT`, `CHROOT_CRIU_RESUME=1`, or
    `CRIU_DIR` is set).
- **Ansible (`lib/common/ansible.sh`) & target setup (`lib/common/target.sh`)**:
  - `run_verified_ansible(target_root, repo_url, key_file)`: delegates to
    `_ansible_validate_inputs`, `_ansible_clone_and_verify_repo` (retried host
    clone with stall timeouts via `git_network_retry --clean-dir` +
    `verify_git_commit`), `_ansible_run_in_chroot` (RO bind-mount +
    `ansible-pull --purge --url=file://...` + `managed_unmount_all`),
    `_ansible_seed_checkout` (`/var/lib/ansible/potential-memory` on success),
    and `_ansible_cleanup` (unified guarded teardown across all exit paths that
    logs warnings on removal failure and retains `chroot_mount_dir` in
    `_active_temp_paths` on unmount failure for exit retry).
  - `wait_for_partition_devices(disk_dev, part_dev...)` (runs `partx --update`
    logging failures, settles `udevadm`, and waits up to
    `PARTITION_READY_TIMEOUT_SECONDS` default `30`s for all partition block
    devices to exist).
  - `prepare_target_subvolumes(dev)` (mounts via `managed_mount` in
    `_active_btrfs_setup_mounts` for LIFO cleanup, creates `@`, `@home`,
    `@var_log`, `@var_tmp`, `@var_tmp_portage`, `@var_cache_binpkgs` `+C`,
    `@var_cache_binhost` `+C`, `@swap`, and unmounts via
    `managed_unmount_all`), `mount_target_subvolumes`
    (`array_name, dev, boot_part, target_root, swap_gib=0`).
  - `generate_target_fstab(target_root, root_uuid, boot_uuid, swap_gib=0)`
    (requires non-empty `root_uuid`, returning `1` without writing `/etc/fstab`
    if empty, while permitting empty `boot_uuid` for PS4; sets
    `nodev,nosuid,noexec` on `/tmp`, `/dev/shm`, `/var/log`, `/var/tmp`,
    `/var/cache/binpkgs`, `/var/cache/binhost`, `/swap`).
  - `install_secureboot_cert(target_root)` (PEM -> DER via `openssl x509`),
    `_persist_ebuild_repository` (skips recursive `chown` in
    `move`/`copy-reflink` when `_is_portage_owned_repo` succeeds),
    `_persist_repo_entry_worker`, `persist_ebuild_repositories`
    (`target_root, mode="copy", source_repos_dir="${LOCAL_REPOS_DIR}"`;
    validates `REPO_PERSIST_JOBS` default `5` via
    `_validate_positive_job_limit` and runs via `_run_repo_worker_pool`;
    `move`, `copy-reflink`, or `copy-tar`),
    `finalize_target_portage`
    (`target_root, profile, persist_mode="copy",
    source_repos_dir="${LOCAL_REPOS_DIR}"`).

### `lib/build.sh`

Thin core facade loader: auto-sources `lib/common.sh` if `_COMMON_SH_INCLUDED`
is unset, sets `_BUILD_SH_INCLUDED=1`, appends 41 tools directly invoked by
`lib/build.sh` and its 8 core modules to `required_commands` (omitting `criu`,
which is appended conditionally by `register_criu_required_command`, and
omitting optional image/`storage.to` tools), sources `logs.sh`, `keys.sh`,
`stages.sh`, `binpkgs-mount.sh`, `binpkgs-upload.sh`, `criu-timeout.sh`,
`criu.sh`, and `lifecycle.sh` under `lib/build/`, and registers
`upload_portage_failure_logs` failure hook on load. Each module under
`lib/build/` can also be sourced individually with no load-time traps,
`readonly`, or `required_commands` mutations.

- **Failure logs (`lib/build/logs.sh`)**:
  - `_is_safe_chroot_file(root, path)` (verifies regular non-symlink file whose
    `realpath` stays under `${real_root}/`),
    `_read_chroot_exit_code(exit_file)` (reads a single line from a readable
    regular non-symlink file, strips trailing whitespace under `LC_ALL=C` and
    leading zeros, and validates base-10 `0`..`255` before host evaluation or
    logging), `_collect_root_failure_logs`.
  - `upload_portage_failure_logs`: skips `exit_code == 124`, idempotent via
    `_portage_failure_logs_uploaded`, validates via `_is_safe_chroot_file` and
    `_read_chroot_exit_code` before reading or archiving
    `var/tmp/portage/*/*/temp/build.log`, `emerge.log`, `emerge-fetch.log`,
    `.fluffy-chroot.exit`, `.fluffy-chroot.log`, and host-side
    `$(get_criu_dir <root>)/{dump,restore}.log` while excluding
    `environment`/`environment.bz2`, and uploads
    `portage-failure-logs-<timestamp>.tar.zst` to `:s3:${S3_BUCKET_NAME}/logs`.
- **Ephemeral signing & Secure Boot keys (`lib/build/keys.sh`)**:
  - `import_signing_key`, `install_portage_gpg_key` (mounts `16m` `tmpfs` at
    `PORTAGE_GPG_DIR=/var/lib/portage/gnupg-sign`, stages secret key import in
    a host-isolated `0700` temp homedir with `--no-options` before copying
    keyring files into `tmpfs`, awaits the `private-keys-v1.d` `find` PID with
    temp-homedir cleanup on failure, and sets `BINPKG_GPG_SIGNING_KEY`),
    `sign_file(file, [sig_file])` (`-` reads stdin with explicit `sig_file`),
    `clearsign_text(output_file)` (clearsigns stdin using
    `_signing_key_fingerprint`).
  - `_fifo_signing_run_stream` / `run_fifo_signing_pipeline`:
    (`--no-import`, `sig_file`, `--filter cmd... --`,
    `--output file | --sink cmd... --`, `--`, `producer...`) single reusable
    FIFO signing pipeline; imports signing key unless `--no-import` is passed,
    creates a `0600` FIFO in a temp dir, runs background
    `sign_file - <sig_file>`, checks `PIPESTATUS` across all stages, kills
    `sign_pid` on pipeline failure, waits, cleans up the temp FIFO dir, and
    removes partial outputs and `<sig_file>` on failure.
  - `_stream_and_sign_stdin(sig_file, output_file, [sink_cmd...])` (stdin
    wrapper over `run_fifo_signing_pipeline --no-import`),
    `write_and_sign_stream(output_file, sig_file, cmd...)` (thin wrapper over
    `run_fifo_signing_pipeline --output`).
  - `install_secureboot_keys` (`16m` `tmpfs` at
    `PORTAGE_SECUREBOOT_DIR=/var/lib/portage/secureboot`, writes
    `db.key`/`db.pem` and `SECUREBOOT_SIGN_*`/`MODULES_SIGN_*`),
    `unmount_signing_keys` (terminates lingering chroot processes via
    `kill_chroot_processes` before unmounting `tmpfs`).
- **Stages & resumes (`lib/build/stages.sh`)**:
  - `fetch_seed_stage(out_dir, arch, name)`: enforces `https://` on
    `GENTOO_MIRROR_URL`, runs `curl --connect-timeout 15 --max-time 60
    --retry 4 --retry-all-errors --retry-delay 2 --tlsv1.2`,
    `verify_clearsigned_text`, `aria2c --connect-timeout=15 --max-tries=5
    --retry-wait=5 --timeout=60`, `verify_file`.
  - `list_resume_objects`, `resolve_resume_stage` (delegates `rclone lsf` to
    `_s3_rclone_lsf`, distinguishing missing objects—empty output or `rclone`
    exit `3`/`4`—from S3 transport/auth failures and propagating distinct exit
    code `2` on S3 errors), `package_sparse_image(src_img, out_archive)`
    (`tar --sparse` + `zstd --fast=1 --threads=0`; `-` streams to stdout).
  - `_prune_old_stage_versions` (lists immutable versions via `_s3_rclone_lsf`,
    retains at least the current and previous version under
    `stages/<profile_slug>/`, and warns on list/delete errors),
    `_cleanup_failed_stage_publish`, `_publish_stage_pointer`.
  - `publish_stage_archive`: excludes keys, `.criu`, `.oldroot`, `/boot/*`,
    `/var/cache/*`, `/var/db/repos/*`, logs, temp; streams `tar_create - <root>`
    through `run_fifo_signing_pipeline` to
    `s3_rclone rcat :s3:<bucket>/stages/<profile_slug>/<version>/<stage>` so no
    `.tar.zst` touches disk, uploads `<stage>.sig` under the same immutable
    version prefix, clearsigns `<archive_key>` into
    `<stage_type>-<profile_slug>.latest.asc` and publishes it at the bucket
    root only after both immutable objects succeed (removing partial immutable
    objects and leaving the live pointer untouched on any earlier failure),
    then prunes older versions via `_prune_old_stage_versions`.
  - `_quiesce_btrfs_for_snapshot`, `publish_resume_stage`: requires
    `RESUME_ENCRYPTION_KEY`, runs `unmount_signing_keys`, removes key dirs,
    aborts if `btrfs filesystem sync /mnt/btrfs` or
    `mount --options remount,ro /mnt/btrfs` fails while keeping `fstrim`
    best-effort with a warning, streams `package_sparse_image /btrfs.img -`
    with `--filter encrypt_resume_file - -` through `run_fifo_signing_pipeline`
    to `s3_rclone rcat` at
    `:s3:${S3_BUCKET_NAME}/resumes/<stage>-<profile_slug>-resume-<id>.img.tar.zst.gpg`
    so no `.img.tar.zst` or `.img.tar.zst.gpg` touches disk, uploads `.sig` via
    `s3_rclone_copy_files`, deletes any partial remote object via
    `s3_rclone_delete_files` with a warning if rollback cleanup fails, and
    writes `RESUME_STAGE_FILE`.
  - `clear_resume_stage` (surfaces S3 delete failures with `log_error` and
    non-zero return; `handle_build_failure` logs cleanup errors without
    blocking binary package or failure log uploads),
    `finalize_target_image(target_root, array_name, [loop_dev])`.
- **OverlayFS binpkgs mount (`lib/build/binpkgs-mount.sh`)**:
  - `get_host_binpkgs_dir`, `_validate_binpkg_mount_pid`,
    `_terminate_binpkg_mount_process` (reuses `_collect_process_children` and
    `_wait_for_pids_exit`), `cleanup_binary_packages_dir`,
    `_adopt_prewarmed_binpkg_mount`, `_binpkg_rclone_mount`,
    `_binpkg_start_vfs_refresh`, `prewarm_binary_packages_mount` (shared
    read-only `s3_rclone mount` flag list and `vfs/refresh` helpers reused by
    both `start_binary_packages_mount` and
    `.github/actions/run-resumable-attempt/restore-resume.sh`).
  - `start_binary_packages_mount(profile)` (delegates directory setup and FUSE
    readiness polling to `_ensure_host_binpkgs_dir` and
    `_wait_for_binpkg_fuse_mount`): idempotent for the active
    `_binpkg_mount_profile` and fails on mismatched profiles while mounted;
    creates `lower`, `upper` `+C`, `work` `+C`, `merged`, `rc.sock`, and
    `rclone-mount.log` under `BINPKGS_HOST_DIR` or
    `/tmp/fluffy-binpkgs.XXXXXX` outside `/mnt/btrfs` (allowed by Ubuntu's
    `fusermount3` AppArmor profile). If `lower` is already mounted in
    `_PROC_MOUNTS_FILE`, adopts it via `_adopt_prewarmed_binpkg_mount` into
    `_active_binpkg_mounts` for LIFO cleanup, records `_binpkg_mount_profile`,
    loads any saved `rclone-mount.pid` into `_binpkg_mount_pid` (clearing it
    when absent), and loads any saved `vfs-refresh.jobid` instead of starting
    a new mount/scan. Otherwise runs `rclone mount` RO of
    `:s3:${S3_BUCKET_NAME}/binpkgs/${repo_profile}` onto `lower` capturing
    output to `rclone-mount.log`, waits up to 30s distinguishing premature exit
    with reaped exit code from timeout while surfacing the tail of
    `rclone-mount.log` on failure, registers `_active_binpkg_mounts` via
    `register_mount_array`, records `_binpkg_mount_profile` and
    `_binpkg_mount_pid`, and launches background `vfs/refresh`.
  - `finish_binary_packages_mount(target_root)`: waits up to
    `BINPKG_REFRESH_TIMEOUT_SECONDS` default `300`s on `_binpkg_refresh_pid`
    via `_wait_for_binpkg_refresh_pid` (using `_is_process_alive`) or polls
    `rclone rc job/status` via `_wait_for_binpkg_refresh_job` for an adopted
    async job ID, terminating the refresh worker or sending
    `rclone rc job/stop` on timeout; validates/creates
    `${target_root}/var/cache/binpkgs`, mounts writable `overlay` onto host
    `merged` in `_active_binpkg_mounts`, and bind-mounts `merged` onto
    `${target_root}/var/cache/binpkgs` in `_active_binpkg_chroot_mounts`.
  - `cancel_binary_packages_mount` (terminates background refresh worker or
    sends `rclone rc job/stop` for an adopted async job ID),
    `unmount_binary_packages_chroot` (detaches only
    `_active_binpkg_chroot_mounts`), `unmount_binary_packages` (clears
    `_binpkg_mount_profile` and `_binpkg_mount_pid` on clean unmount;
    terminates a wedged `_binpkg_mount_pid` via
    `_terminate_binpkg_mount_process` and retries unmount if FUSE unmount
    fails).
- **OverlayFS binpkgs S3 upload (`lib/build/binpkgs-upload.sh`)**:
  - `cancel_binary_packages_upload`, `_inspect_binpkg_upperdir` (delegates to
    `lib/binpkg_upperdir.py`, returning `empty`, `sync`, `delta_delete`,
    `copy_both`, `copy_files_only`, or `copy_packages_only`),
    `_upload_binpkg_sync`, `_upload_binpkg_delta_delete`,
    `_upload_binpkg_copy_both`, `upload_mounted_binary_packages`.
- **Timeout & CRIU helpers (`lib/build/criu-timeout.sh`)**:
  - `register_criu_required_command(timeout="", resume=0)` (shared conditional
    helper called by `bin/bootstrap.sh` and `init_stage_build` before
    `check_required_commands` to append `criu` when `timeout`, `resume=1`,
    `CHROOT_TIMEOUT`, or `CRIU_DIR` is active).
  - `parse_duration_seconds`, `init_timeout_deadline`, `get_remaining_timeout`
    (clamped `>= 1s`), `has_enough_timeout` (default `600s`),
    `prepare_criu_chroot_filesystem`, `collect_criu_ext_mount_maps`,
    `_cleanup_criu_gpg_sockets` (shared helper removing `S.*` sockets under
    `/root/.gnupg` and `PORTAGE_GPG_DIR`), `wait_for_criu_safe_point`,
    `get_criu_glibc_tunables` (`CRIU_CPU_CLAMP=auto` on `x86_64` masks
    AVX-512/RTM/HLE for portable checkpoints across GitHub runners),
    `get_criu_dir` (resolves host-only `0700` sibling `.<basename>.criu`
    outside `target_root`, or explicit `CRIU_DIR`).
- **CRIU execution (`lib/build/criu.sh`)**:
  - `chroot_run_criu`: parses options via `_parse_chroot_run_options`,
    validates paths via `_criu_validate_paths`, resolves verbosity via
    `_criu_resolve_verbosity`, and delegates to `_tail_safe_chroot_file`,
    `_stop_chroot_log_tail`, `_criu_restore_chroot` (reusing
    `_cleanup_criu_gpg_sockets`, and failing closed via `log_error`,
    `kill_chroot_processes`, and return `1` if `chroot_proc.py resume` exits
    non-zero), `_criu_stage_start_files`,
    `_criu_wait_for_ns_init_pid`, `_criu_launch_chroot`, `_criu_dump_chroot`,
    `_criu_wait_or_dump`, and `_criu_finalize_exit`. Restores host-side CRIU
    state only when `CHROOT_CRIU_RESUME=1`, or starts `setsid unshare` +
    `pivot_root` with `.oldroot` detached, mounting `/proc`, read-only `/sys`
    (`sysfs`), and `/dev/pts` so CRIU sees a clean mount tree. When
    `CRIU_CPU_CLAMP` sets `GLIBC_TUNABLES`, stages
    `/var/tmp/.fluffy-criu-py/sitecustomize.py` via `PYTHONPATH` so Portage
    preserves `GLIBC_TUNABLES` across post-`setup` ebuild phases while
    filtering that helper `PYTHONPATH`. Uses `CRIU_VERBOSITY` `1`–`4`
    defaulting to `2`, removes `${criu_dir}/dump.log` after successful
    `criu dump`, and returns `124` on `criu dump`.
- **Stage lifecycle (`lib/build/lifecycle.sh`)**:
  - `init_build_parallelism` (sets `readonly` `cpus=$(nproc)`,
    `make_jobs=${cpus}`, and `emerge_jobs=${cpus}` unless `no_jobs=1` forces
    `1`), `init_stage_build`, `prepare_chroot_environment` (delegates to
    `_fetch_chroot_stage_with_prefetch` and `_setup_chroot_target_config` to
    overlap stage/seed fetch, background repo cloning, and S3 binpkg
    `vfs/refresh` warmup before target-side Portage/key/OverlayFS setup),
    `prepare_stage3_mounts_and_keys` (overlaps `start_binary_packages_mount`
    with optional `stage3` `create_directory` + `configure_portage`,
    `mount_repos`, `install_portage_gpg_key`, and `install_secureboot_keys`,
    cancelling the background binpkg mount on any error before
    `finish_binary_packages_mount`), `prepare_stage_environment` (delegates its
    resume branch to `prepare_stage3_mounts_and_keys`).
  - `_clear_resume_stages_warn(profile, resume_id, warn_msg, stages...)`:
    skips empty `resume_id` or empty stage lists, calls `clear_resume_stage`,
    and logs `warn_msg` via `log_warn` on failure without aborting the caller.
  - `_cleanup_final_attempt_timeout(profile, resume_id, phase_label,
    resume_stage, prior_stages...)`: logs the final-attempt timeout error and
    delegates clearing `resume_stage` and `prior_stages` to
    `_clear_resume_stages_warn`.
  - `handoff_resume_stage([--upload-binpkgs], target_dir, profile, resume_id,
    resume_stage, prior_stages...)`: publishes `resume_stage` directly (or
    overlapped with `upload_mounted_binary_packages` via
    `_upload_binpkgs_with_publish` when `--upload-binpkgs` is passed), clears
    any `prior_stages` via `_clear_resume_stages_warn` on publish success, and
    exits with the handoff status (`0` on success).
  - `handle_bootstrap_timeout`: accepts `target_dir`, `profile`, `timeout`,
    `resume_id`, `no_resume_save` (default `0`), `phase_label`, `resume_stage`,
    and optional `prior_stages...`; when `resume_id` is set and
    `no_resume_save=0`, fails closed on `unmount_repos` and delegates to
    `handoff_resume_stage`; on non-publish timeout exits (`no_resume_save=1` or
    empty `resume_id`), guards `unmount_repos` with a warning, delegates
    `no_resume_save=1` cleanup to `_cleanup_final_attempt_timeout`, and exits
    `124`.
  - `handle_bootstrap_failure`: accepts `target_dir`, `profile`, `resume_id`,
    `exit_code`, and optional `resume_stages...`; delegates snapshot clearing
    to `_clear_resume_stages_warn`, wraps `unmount_repos`,
    `unmount_signing_keys`, `upload_portage_failure_logs`, and `force_remove`
    on `target_dir` and its CRIU directory in warning guards, then exits with
    the original `exit_code`.
  - `handle_build_timeout`: accepts `stage_dir`, `profile`, `timeout`,
    `resume_id`, optional `no_resume_save` defaulting to `0`, and optional
    `prior_stages...`; when `resume_id` is set and `no_resume_save=0`, fails
    closed on `unmount_binary_packages_chroot` and `unmount_repos` and
    delegates to `handoff_resume_stage --upload-binpkgs` (overlapping
    `upload_mounted_binary_packages` with `publish_resume_stage` via
    `_upload_binpkgs_with_publish`); when `no_resume_save=1` or `resume_id` is
    empty, guards `unmount_binary_packages_chroot`, `unmount_repos`, and
    post-upload `unmount_binary_packages` with warnings, delegates
    `no_resume_save=1` cleanup to `_cleanup_final_attempt_timeout`, uploads
    built binpkgs, and exits `124`.
  - `handle_build_failure` (accepts `stage_dir`, `profile`, `resume_id`,
    `exit_code`, and optional `prior_stages...`; delegates batched `stage3` and
    `prior_stages` clearing to `_clear_resume_stages_warn`, guards every
    best-effort cleanup step with warnings, still removes stage and CRIU
    directories, and exits with the caller's original `exit_code`),
    `finish_stage_build` (unmounts
    repos/Portage/signing keys first, overlaps background
    `upload_mounted_binary_packages` with parent-shell `publish_stage_archive`
    via `_upload_binpkgs_with_publish`, unmounts binpkgs after both stop, and
    overlaps batched `clear_resume_stage` with local directory cleanup, logging
    a warning if resume cleanup fails without failing the completed build).

### `lib/storageto.sh`

Thin opt-in facade loader: auto-sources `lib/common.sh` if unset, appends its 7
direct host tools (`chmod`, `env`, `find`, `mktemp`, `sed`, `shred`,
`storageto`) to `required_commands`, and sources `lib/build/storageto.sh`:
- `_storageto_upload_attempt`, `upload_to_storageto` (`--expire="7d"`,
  `--no-token` if `STORAGETO_KEY` empty; retries via `retry_command` using
  `STORAGETO_RETRY_MAX_ATTEMPTS` default `3` and `STORAGETO_RETRY_DELAY`
  default `2` while reusing a single `temp_config_dir` shredded on return or
  interrupt).

### `lib/image.sh`

Thin opt-in facade loader: auto-sources `lib/common.sh` if unset, sets
`_IMAGE_SH_INCLUDED=1`, declares readonly `IMAGE_BASE_PACKAGES` (shared base
package list used by `bin/install.sh` and the GCE, OCI, and PS4 image
builders), and sources `lib/build/image.sh`:
- `scrub_target_machine_id(target_root)` (empties `/etc/machine-id` and removes
  `/var/lib/dbus/machine-id`, `/etc/hostname`, `/root/.ansible`, and
  `/etc/ssh/ssh_host_*` with `validate_chroot_path`).

### `lib/cloud-image.sh`

Thin opt-in facade loader: auto-sources `lib/common.sh`, `lib/build.sh`, and
`lib/image.sh` if unset, appends its 7 direct host tools (`blkid`, `dirname`,
`mkfs.btrfs`, `mkfs.fat`, `sfdisk`, `truncate`, `udevadm`) to
`required_commands`, and sources `lib/build/cloud-image.sh`:
- `_cloud_image_prepare_disk`, `_cloud_image_configure_user`,
  `build_cloud_disk_image` (`[--secureboot-cert], profile, arch, raw_image,
  target_root, serial_console`): shared 10 GiB GPT/Btrfs disk setup,
  `wait_for_partition_devices`, UUID validation, `prepare_chroot_environment`,
  kernel cmdline, cloud package installation including `IMAGE_BASE_PACKAGES` +
  microcode on `amd64`/`x86_64`, fstab, optional `install_secureboot_cert`,
  `finalize_target_portage`, `bootctl`, `run_verified_ansible`, `IMAGE_USER`
  SSH setup with `unset IMAGE_SSH_PUBLIC_KEY`, `scrub_target_machine_id`, and
  `finalize_target_image`.

### Standalone Python Helpers & Workaround

- **`lib/binpkg_upperdir.py`** (stdlib Python 3 CLI invoked by
  `_inspect_binpkg_upperdir`):
  - **CLI**:
    `binpkg_upperdir.py upperdir [lowerdir [upload_list [delete_list]]]`
  - **Behavior**: walks `upperdir` without following symlinks, detects `(0, 0)`
    char-device whiteouts and
    `trusted.overlay.opaque`/`user.overlay.opaque=y` opaque directories, diffs
    opaque/whiteout directories against `lowerdir`, falls back to `sync` on
    missing/unreadable `lowerdir` opaque dirs or CR/LF paths, writes sorted
    deduplicated `upload_list` and `delete_list` files, and prints `empty`,
    `sync`, `delta_delete`, `copy_both`, `copy_files_only`, or
    `copy_packages_only`.
- **`lib/chroot_proc.py`** (stdlib Python 3 CLI with three subcommands):
  - `wait-safe-point`:
    - **Flags**: `--target-root` (req), `--binpkgs-dir` (`""`),
      `--compiler-drain-attempts` (`240`), `--gpg-dir` (`""`),
      `--secureboot-dir` (`""`), `--proc-root` (`"/proc"`), `--max-attempts`
      (`1200`), `--poll-interval` (`0.5`), `--agent-attempts` (`20`),
      `--agent-poll-interval` (`0.2`).
    - **Behavior**: blocks while any chroot process runs `UNSAFE_BINARIES`
      (`gpg`, `gpgsm`, `wget`, `curl`, `aria2c`), `bash`/`sh` in `ebuild.sh`
      `UNSAFE_EBUILD_PHASES` (`fetch`, `pretend`, `setup`, `qmerge`, `preinst`,
      `postinst`, `prerm`, `postrm`), or holds file descriptors (`FDs`) in
      `/var/cache/binpkgs`, `/var/cache/distfiles`, `/build/binpkgs/`,
      `--binpkgs-dir`, `--gpg-dir`, or `--secureboot-dir` (returning `1` if
      unsafe processes remain after `--max-attempts`), then pauses build
      drivers (`ninja`, `make`, `gmake`, `samu`, and nearest non-compiler
      ancestors of active compilers) with `SIGSTOP` to drain active
      `clang`/`gcc`/`cc1` frontends (resuming paused drivers on drain timeout
      so `criu dump` proceeds best-effort), re-checks `has_unsafe_process`
      after compiler drain and after terminating `GPG_DAEMONS` (`gpg-agent`,
      `scdaemon`, `dirmngr`) with `SIGTERM` escalating to `SIGKILL` within the
      shared `--max-attempts` and `--compiler-drain-attempts` budgets, and
      resumes any `SIGSTOP`-paused drivers (`stopped_pids`) via `SIGCONT`
      before retrying or failing closed with `1` on unsafe-process timeout or
      surviving GPG daemons.
  - `kill`:
    - **Flags**: `--target-root` (req), `--proc-root` (`"/proc"`),
      `--term-attempts` (`30`), `--kill-attempts` (`10`), `--poll-interval`
      (`0.5`).
    - **Behavior**: refuses `/` or empty root; escalates `SIGTERM` ->
      `SIGKILL`, returning `1` if any chroot process survives.
  - `resume`:
    - **Flags**: `--target-root` (req), `--proc-root` (`"/proc"`).
    - **Behavior**: refuses `/` or empty root; sends `SIGCONT` to any stopped
      (`T`/`t`) chroot processes after `criu restore`.
- **`lib/check_overlay_allowlist.py`** (PyYAML-backed Python 3 CLI invoked by
  the `overlay-allowlist-drift` job in `.github/workflows/ci.yml`):
  - **Flags**: `--defaults-file <path>` (req), `--mask-file <path>` (optional),
    `--unmask-file <path>` (req), `--warn-only` (optional flag).
  - **Behavior**: parses `category/package::repo` atoms (including single-word
    categories like `virtual/*`) from `--unmask-file` (and `*/*::<overlay>`
    masks from `--mask-file` when provided, rejecting unmasked overlays absent
    from the mask file), loads `--defaults-file` with `yaml.safe_load` and
    strict schema validation (requiring boolean `community_overlay`, rejecting
    duplicate repo names, allowing `null` or empty `unmask_packages`), and
    compares both the community overlay sets and `category/package::repo` atom
    sets. Exits `0` on match, `2` on I/O, YAML, or schema errors (even with
    `--warn-only`), and on drift prints a sorted diff and either emits
    `::warning::` with exit `0` (`--warn-only`) or `::error::` with exit `1`
    (strict mode).
- **`lib/lint_checks.py` & `lib/lint/`** (thin Python 3 CLI facade and
  compatibility re-export layer invoked by `lint.sh`, stdlib-only except for a
  lazy `PyYAML` import in `workflow-yaml`):
  - **`lib/lint/scanner.py`**: shared character-level `BashLineScanner`,
    `ScannedLine`, `scan_bash_lines`, `FUNC_DEF_RE`, `MAX_REPORTED_ERRORS`,
    `has_odd_trailing_backslashes`, and shared quote-parsing helpers
    (`scan_single_quoted`, `skip_cmd_subst`, `scan_double_quoted`,
    `skip_quoted_or_escape`, `read_quoted_word_part`) tracking heredoc
    delimiters (`<<`/`<<-` with optional quotes), single quotes, double quotes
    with backslash escapes and nested `$(...)`, `$'...'` ANSI-C strings,
    unquoted backslash escapes, inline `#` comments outside quotes, and
    odd-count trailing backslash continuation parity.
  - **`lib/lint/style.py`** (`style`): enforces zero tabs and `<=80` columns
    on all `*.sh`/`*.py` files plus 4-space indentation on `*.sh` files
    (50-error cap with overflow summary).
  - **`lib/lint/invariants.py`** (`invariants`): reads and scans each `.sh`
    file once via `scan_bash_lines`, enforces `required_commands` /
    `check_required_commands` pairing, prohibits top-level `EXIT` traps in
    `lib/common.sh` callers, requires `mktemp` / `sudo mktemp` registration in
    `lib/` and `lib/common.sh` callers (matching code outside inline comments
    while honoring `# lint: allow-untracked-mktemp`), feeds the pre-scanned
    lines into `check_errexit_suppression`, and runs `check_proc_subst_waits`
    to reject unannotated `done < <(...)` loops and verify `exec {fd}< <(...)`
    process-substitution descriptors across non-test `*.sh` files capture the
    producer PID (`$!`) immediately and await it via `wait` in the same scope
    unless annotated with `# lint: allow-unchecked` (50-error cap with
    overflow summary).
  - **`lib/lint/errexit_parser.py` & `lib/lint/errexit.py`**: parses logical
    statements and function definitions from pre-scanned lines and flags
    unchecked non-tail commands inside shell functions reachable from
    `errexit`-suppressed contexts (`||`, `&&`, `if`, `if !`, `elif`, `while`,
    `until`, `!`, any `$(...)` command substitution including non-conditional
    assignments since scripts do not enable `shopt -s inherit_errexit`,
    per-scope `"${arr[@]}"` indirect array calls, or callback wrappers) unless
    benign (including named `_BENIGN_EXEC_FD_PATTERNS` and `echo`/`printf`
    without file output redirection) or annotated with
    `# lint: allow-unchecked`. Splits top-level `;` lists to validate every
    non-tail sub-statement, requires `||` chains to have no fallible trailing
    `&&` segment, and only treats a subshell's final command as tail when the
    closing `)` is error-checked, backgrounded, or in function tail position.
  - **`lib/lint/workflow_yaml.py`** (`workflow-yaml`): lazily imports `yaml`
    to validate `.github/workflows/*.yml` and
    `.github/actions/*/action.yml` mappings, reports `yaml.YAMLError` parse
    failures cleanly to stderr with exit code `1`, and checks inline `run:`
    block tabs, 80-column limits, and `bash -n` syntax (50-error cap with
    overflow summary).
  - **`lib/lint/__init__.py`**: re-exports public symbols (`BashLineScanner`,
    `ScannedLine`, `MAX_REPORTED_ERRORS`, `has_odd_trailing_backslashes`,
    `check_style_rules`, `check_shell_invariants`, `check_workflow_yaml`,
    `iter_run_blocks`) for `lib/lint_checks.py` and tests.
- **`lib/workaround.sh`**: guards against direct execution (falling back to
  stderr when `log_error` is undefined), requires non-empty `SEED_DIR`,
  `PROFILE`, `make_jobs`, `emerge_jobs`, and `cpus`, validates optional
  `WORKAROUND_EXTRA_PACKAGES` (default `net-misc/aria2` when unset, skippable
  when empty) via `validate_package_atoms`, writes `default-lld`/`polly`
  `package.use` files via `chroot_create_directory` and `chroot_create_file`,
  emerges `clang`/`clang-common`/`clang-linker-config`/`lld`/`clang-runtime`
  and any `WORKAROUND_EXTRA_PACKAGES`, validates `LLVM_MAJOR` digits and
  `llvm_bin` directory existence before symlinking 32-bit clang binaries on
  `amd64`/`x86`, updates `@world`, unmerges `llvm-core/llvmgold`, re-applies
  `portage/stage1`, and runs `install_secureboot_keys`.

## Invariants

- **Input, UUID & SC2155 safety (`lib/common/*.sh`, `lib/build/*.sh`)**:
  `validate_path_segment`, `validate_relative_path`, and
  `validate_package_atoms` all evaluate under `LC_ALL=C` to reject path
  traversal, newlines, flags, and shell metacharacters. `generate_target_fstab`
  rejects an empty `root_uuid` with exit status `1` before writing `/etc/fstab`
  (preserving optional empty `boot_uuid` for PS4). All `lib/**/*.sh` scripts
  separate `readonly`/`local`/`export`/`declare` declarations from command
  substitutions (ShellCheck SC2155) so command failures are not masked.
- **Pure domain modules (`lib/common/*.sh`, `lib/build/*.sh`)**: Domain modules
  contain pure function definitions and non-`readonly` state initializers
  without load-time `EXIT` traps, `readonly` mutations, `.env`/`config/env`
  sourcing, or `required_commands` appends; those side effects stay exclusively
  in the `lib/core.sh`, `lib/common.sh`, `lib/build.sh`, `lib/storageto.sh`,
  `lib/image.sh`, and `lib/cloud-image.sh` facade loaders.
- **GPG trust-domain isolation (`lib/common.sh`, `lib/build.sh`)**: Every
  verification creates an isolated `0700` keyring (`create_isolated_gnupghome`)
  importing a single key file and asserts a matching primary `pub` fingerprint
  in `VALIDSIG`, except `verify_git_commit` additionally imports
  `GITHUB_PUBLIC_KEY_FILE` (`keys/github.asc`) and pins its primary `pub`
  fingerprint only when the repository URL is
  `https://github.com/<owner>/<repo>`; `signing.asc`, `repo.asc`,
  `overlay.asc`, and `gentoo-release.asc` never share a trust store, and
  `verify_file`, `verify_clearsigned_text`, and non-GitHub repositories never
  trust `github.asc`. Host `gpg` and `gpgconf` never receive a `--homedir` path
  inside `target_root`.
- **Chroot env isolation (`lib/common.sh`, `lib/build.sh`)**: `chroot_run` and
  `chroot_run_criu` run `env --ignore-environment` with only `HOME=/root`,
  `PATH`, `TERM`, optional `GLIBC_TUNABLES` (plus ephemeral
  `/var/tmp/.fluffy-criu-py` `PYTHONPATH` when `GLIBC_TUNABLES` is set), and
  `_validate_chroot_env_entry`-checked `--env` args.
- **OverlayFS binpkg upload ordering
  (`lib/build.sh:upload_mounted_binary_packages`)**: `copy_both` and
  `delta_delete` upload non-`Packages` archives **before** `Packages` using
  `--no-check-dest --no-traverse` (skipping redundant `HeadObject` checks on
  the fresh `upperdir`) so clients never read an index pointing to missing
  archives; `delta_delete` then deletes `(0,0)` whiteout targets and obsolete
  entries from opaque directories (`*.overlay.opaque=y` diffed against
  `lowerdir`) via `--files-from-raw --no-traverse`, while missing/unreadable
  `lowerdir` opaque dirs or unsafe paths fall back to
  `s3_rclone sync --fast-list` (with destination checks enabled) from the host
  `merged` directory (independent of `/mnt/btrfs` or
  `${target_root}/var/cache/binpkgs`).
- **CRIU safe-point handoff (`lib/build/criu-timeout.sh`, `lib/build/criu.sh`,
  `lib/build/lifecycle.sh`)**:
  On timeout, `wait_for_criu_safe_point` waits until unsafe binaries, critical
  `ebuild.sh` phases, or open file descriptors (`FDs`) to binpkgs, distfiles,
  or keys clear, pauses build drivers (`SIGSTOP`) to drain active C/C++
  compiler frontends (avoiding post-restore Btrfs `st_dev` `#pragma once`
  mismatches), kills GnuPG daemons, re-verifies `has_unsafe_process` after
  compiler drain and GPG daemon shutdown (resuming `stopped_pids` on retry or
  failure), removes `S.*` Unix sockets, and runs `criu dump`;
  `_criu_restore_chroot` calls `chroot_proc.py resume` (`SIGCONT`) right after
  `criu restore` and fails closed via `kill_chroot_processes` if resume fails.
  `chroot_run_criu` returns sentinel exit code `124` (checkpointed cleanly,
  skipping failure-log upload) so non-final hosted attempts upload `/btrfs.img`
  to S3 `resumes/` via `publish_resume_stage` and exit `0`, while final hosted
  attempts (`--no-resume-save`) and non-resumable/self-hosted runs skip
  snapshot upload, upload built binpkgs, clear prior snapshots when
  `resume_id` is set, and exit `124`.
- **`errexit`-suppression safety (`lint.sh:check_shell_invariants`,
  `lib/**/*.sh`, `bin/*.sh`)**: Bash disables `set -e` across the entire call
  tree of any function invoked on the left-hand side of `||` / `&&`, inside
  `if`/`elif`/`while`/`until` conditions, after `!`, inside any `$(...)`
  command substitution (conditional or non-conditional, since scripts run with
  default `shopt -u inherit_errexit`), via per-scope `"${arr[@]}"` indirect
  array calls in suppressed contexts, or through callback wrappers
  (`retry_command`, `_run_repo_worker_pool`, `_upload_binpkgs_with_publish`,
  `run_fifo_signing_pipeline`, `write_and_sign_stream`, `register_exit_hook`,
  `register_failure_hook`). Every non-benign, non-tail command (including
  assignments containing `$(...)`, non-tail `;`-separated sub-statements,
  `|| ... &&` chains with fallible trailing segments, and unchecked subshells
  not in function tail position) inside such functions and their transitive
  local callees must explicitly handle errors (`|| return 1`, `if ! ...`,
  `|| rc=$?`, etc.) so internal failures never fall through silently;
  intentional best-effort cleanup statements use `# lint: allow-unchecked` or
  `|| true`.
- **Process-substitution `wait` safety (`lint.sh:check_shell_invariants`,
  `lib/**/*.sh`, `bin/*.sh`)**: Because Bash discards the exit status of
  process substitutions feeding `while ... done < <(...)` loops, every non-test
  `done < <(...)` loop must capture and `wait` on the producer PID (`$!`) so
  `find`/producer failures fail closed (including
  `_install_portage_config_tree`, `chroot_validate_tree`, and
  `install_portage_gpg_key`), unless annotated with `# lint: allow-unchecked`
  for intentional best-effort or trivial builtin producers.
- **Temp-path registration (`lint.sh:check_shell_invariants`,
  `lib/` and `lib/common.sh` callers)**: Every `mktemp` and `sudo mktemp`
  assignment in scripts under `lib/` or any caller that sources `lib/common.sh`
  must register the path via `register_temp_path`, `register_secret_temp_file`,
  or `register_secret_temp_dir` (and call `unregister_temp_path` after
  successful removal for non-secret paths), unless annotated with
  `# lint: allow-untracked-mktemp` for a dedicated tracker (`lib/common/gpg.sh`
  GnuPG homes, `lib/build/binpkgs-mount.sh` `_host_binpkgs_dir`, and
  `.github/actions/run-resumable-attempt/restore-resume.sh`
  `cleanup_resume_restore`).
- **LIFO cleanup & non-zero failure logs (`lib/common.sh:managed_cleanup_all`,
  `lib/build.sh:upload_portage_failure_logs`)**: On non-zero exit (excluding
  timeout sentinel `124`), failure hooks collect only allowlisted scrubbed logs
  (excluding `environment*` dumps) to S3 `logs/` **before** mounts, LUKS2
  mappers, and loop devices tear down in reverse order.
- **Tmpfs key exclusion (`lib/build.sh`)**: Signing and Secure Boot keys sit
  only on `16m` `tmpfs` (`PORTAGE_GPG_DIR`, `PORTAGE_SECUREBOOT_DIR`), are
  unmounted before `/btrfs.img` snapshots (`publish_resume_stage`), and are
  excluded from stage tarballs (`publish_stage_archive`) and target images.

### Extension Boundaries

- New config constants belong in `config/env` (read-only on source) and
  `.env.example` (secrets); callers declare `required_commands=(...)` before
  sourcing `lib/common.sh`.
- Callers needing CRIU timeout support must source `lib/build.sh` before
  `chroot_run` (`chroot_run` checks `declare -F chroot_run_criu`).
- New failure diagnostics register via `register_failure_hook` and must avoid
  leaking secrets or staging directories outside allowlisted paths.
- Callers needing custom `EXIT` teardown register callbacks via
  `register_exit_hook` (and register non-secret `mktemp` paths via
  `register_temp_path` / `unregister_temp_path`) instead of overwriting
  `lib/common.sh`'s `EXIT` trap.

## Side Effects

- Sourcing `lib/core.sh` sets `readonly _CORE_SH_INCLUDED` and `WORK_DIR` and
  appends 8 core commands to `required_commands` without sourcing `.env`,
  `config/env`, or installing an `EXIT` trap.
- Sourcing `lib/common.sh` auto-sources `lib/core.sh`, reads `.env` +
  `config/env`, marks config constants `readonly`, mutates `required_commands`,
  and replaces any existing `EXIT` trap with `managed_cleanup_all`.
- Sourcing `lib/build.sh` appends to `required_commands` and registers
  `upload_portage_failure_logs`; sourcing `lib/storageto.sh`, `lib/image.sh`,
  or `lib/cloud-image.sh` appends each capability's direct host tools (and
  `lib/image.sh` declares readonly `IMAGE_BASE_PACKAGES`).
- Runtime helpers create `/run/fluffy-gnupg.*` and `/run/fluffy-gpg-verify.*`
  (isolated from chroots via private mount namespaces), mount
  `tmpfs`/FUSE/OverlayFS/Btrfs filesystems, spawn parallel repo sync/persist
  subshells, send `SIGTERM`/`SIGKILL` via `chroot_proc.py`, remount
  `/mnt/btrfs` read-only during `publish_resume_stage`, and mutate S3
  (`stage3`, `binpkgs`, `resumes`, `logs`) and `storage.to`.

## Verification

- Full local verification from repo root: `./lint.sh` (runs static checks,
  the parallel offline Python runner
  `PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py`, and the standalone
  shell suites).
- Standalone runners: `PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py`
  (also compatible with
  `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests`),
  `./tests/test_binpkg_upload.sh`, and `./tests/test_sparse_packaging.sh`.
- Module coverage spans all `tests/test_*.py` (sharing stdlib harness helpers
  in `tests/helpers.py`) and `tests/test_*.sh` files (requiring `python3`,
  `bash` 4+, `gpg`/`gpgconf`, `git`, `tar`, `sha256sum`, `unzip`, and GNU
  coreutils; `zstd` falls back to a `gzip` stub, `mknod`/`sudo` fall back to a
  Python `os.lstat` mock and `user.overlay.opaque` xattrs, and `criu` is
  mocked).
