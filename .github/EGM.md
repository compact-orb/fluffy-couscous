# .github (GitHub Actions Workflows and Composite Actions)

## Overview

`.github/` orchestrates automated Gentoo stage builds, updates, image assembly,
Pull Request (PR)-gated repository mirroring, and offline CI verification under
`.github/workflows/` and `.github/actions/`. Eight `workflow_dispatch`
entrypoints feed either the reusable CRIU-resumable pipeline
([`_resumable-pipeline.yml`](./workflows/_resumable-pipeline.yml) ->
[`_resumable-profile.yml`](./workflows/_resumable-profile.yml) ->
[`run-resumable-attempt`](./actions/run-resumable-attempt/action.yml)),
single-job image workflows using SHA-256-pinned tools from
[`setup-tools`](./actions/setup-tools/action.yml), or the fork/overlay
[`sync.yml`](./workflows/sync.yml) workflow; [`ci.yml`](./workflows/ci.yml)
runs offline validation and unit tests on `pull_request`, `push` to `main`,
and `workflow_dispatch`, plus a cross-repo `overlay-allowlist-drift` check on
`pull_request`, `push` to `main`, daily `schedule`, and `workflow_dispatch`.

All eleven workflows declare `permissions: contents: read`, set
`persist-credentials: false` on every `actions/checkout@v7` step, and scope
secrets to individual steps (no workflow-level secret `env:` or
`secrets: inherit`); all eight dispatch workflows declare workflow-level
`concurrency` with `cancel-in-progress: false`, `ci.yml` declares PR-scoped
`concurrency` (`cancel-in-progress: ${{ github.event_name == 'pull_request' }}`),
reusable `workflow_call` workflows omit `concurrency`, every execution job
declares an explicit `timeout-minutes` limit, only `ci.yml` defines a
`schedule` trigger (for daily `overlay-allowlist-drift` checks), and no
workflow defines input `choices`.

## Interface

### Composite Actions (`.github/actions/`)

- **`configure-apt-retries/action.yml`**: writes
  `/etc/apt/apt.conf.d/80-retries` (`Acquire::Retries "5"`,
  `Acquire::http::Timeout "30"`, `Acquire::https::Timeout "30"`,
  `DPkg::Lock::Timeout "60"`) before `eclipse-score/apt-install@c1b9a8ff`
  across `run-resumable-attempt`, `_resumable-pipeline.yml` (`prune`),
  `_resumable-profile.yml` (`cleanup`), and `build-{install,gce,oci,ps4}.yml`,
  and before `apt-get` in `ci.yml`.
- **`setup-tools/action.yml`** (with colocated `digests.sh`,
  `resolve-digests.sh`, and `install-tools.sh` invoked via
  `${{ github.action_path }}`):
  - Installs `rclone` (default `v1.75.2`) and optionally `storageto` (default
    `v0.5.0`; `storageto: "true"`) on `amd64` or `arm64`.
  - Downloads archives via `aria2c` with `--connect-timeout="15"
    --max-tries="5" --retry-wait="5" --timeout="60"`.
  - Caches `~/.cache/tools` via `actions/cache@v6` when `use-cache == 'true'`
    using 12-char binary SHA-256 prefixes in the key
    `tools-${os}-${arch}-${rclone-version}-${rclone-prefix}-${storageto-version}-${storageto-prefix}`.
  - Shares one canonical pinned-digest lookup table in `digests.sh` across
    `resolve-digests.sh` and `install-tools.sh`, verifies archive and binary
    SHA-256 digests against pinned entries or explicit `*-sha256` /
    `*-archive-sha256` inputs, and installs binaries into `/usr/local/bin/` as
    `root:root`.
- **`run-resumable-attempt/action.yml`** (with colocated `init-btrfs.sh`,
  `restore-resume.sh`, and `run-attempt.sh` invoked via
  `${{ github.action_path }}` with all inputs and `GITHUB_RUN_ID` passed via
  `env:`): executes one resumable build, update, or bootstrap attempt:
  - **Inputs**: accepts required `attempt` (1-based), `profile`, `config` (JSON
    string carrying `_resumable-pipeline.yml` inputs: `mode`, `timeout`,
    `use_avrea`, `no_jobs`, `seed_arch`, `seed_name`, `seed_stage`,
    `workaround`, `pre_packages`, `packages`, `usepkg_exclude`,
    `clean_binpkgs`, `fix_binhost`, `skip_system`), `github_hosted`, secret
    inputs
    (`signing_key`, `s3_secret_access_key`, `secureboot_key`,
    `resume_encryption_key`), and optional `allow_resume_save` (default
    `"true"`) and `resume_stage` (default `stage3`).
  - **Host prep**: records `JOB_START_TIME`, optimizes runner network/storage
    (passing the 14 host apt packages via `keep-packages` to preserve
    pre-installed ones during cleanup)/apt mirror when
    `github_hosted == 'true'`, configures APT retries via
    `configure-apt-retries`, installs 14 host apt packages (including
    `btrfs-progs`, `criu`, `cryptsetup`, `fuse3`, `zstd`), and sets
    `kernel.io_uring_disabled=2` (required by CRIU), all without secrets in
    `env:`.
  - **Workspace & `/btrfs.img` (`init-btrfs.sh`)**: standalone script (runs
    before full repo checkout on attempt 1) that mounts `/btrfs.img` at
    `/mnt/btrfs` (sized `avail_bytes - 1 GiB`) and bind-mounts
    `/mnt/btrfs/workspace` -> `${GITHUB_WORKSPACE}` so chroots and host-side
    `build/.<stage>.criu` state persist across runner attempts without
    shadowing `/usr/local/bin`.
  - **Resume restore (`attempt > 1`, `restore-resume.sh`)**: sources
    `lib/common.sh` and `lib/build/binpkgs-mount.sh`, runs
    `check_required_commands` and
    `strip_env_carriage_returns "${SUDO_PRESERVE_ENV:-}"`, and registers
    `cleanup_resume_restore` via `register_exit_hook` (preserving
    `managed_cleanup_all` for ephemeral GnuPG and secret temp paths);
    pre-warms root-owned `rclone mount --daemon` + async `rclone rc
    vfs/refresh` under `/tmp/fluffy-binpkgs.XXXXXX` via shared
    `prewarm_binary_packages_mount` for `build`, `update`, and `bootstrap`
    `stage3`/`stage3-init`; downloads only `.sig` to `/tmp/resume`; runs a
    dedicated verification pass over
    `${RESUME_STAGE}-${profile_slug}-resume-${GITHUB_RUN_ID}.img.tar.zst.gpg`
    with bounded retries (`RESUME_MAX_ATTEMPTS:-3`, backoff
    `RESUME_RETRY_DELAY:-5`) via `s3_rclone cat | tee <0600 verify.fifo> |
    sha256sum` with fail-closed `verify_file` against `keys/signing.asc` before
    starting a second streaming pass (`s3_rclone cat | tee <0600 hash.fifo> |
    decrypt_resume_file - | sudo tar --directory=/tmp/resume-extract --extract
    --sparse --use-compress-program="zstd --threads=0"`) that pins the
    ciphertext SHA-256 digest to reject TOCTOU swaps; moves `btrfs.img` to
    `/btrfs.img` only after `PIPESTATUS` and the pinned digest match; exports
    `BINPKGS_HOST_DIR` via `GITHUB_ENV`/`SUDO_PRESERVE_ENV`; tears down staging
    dirs and any pre-warmed mount on error via the registered exit hook.
  - **Execution & outputs (`run-attempt.sh`)**: sources `lib/core.sh`, runs
    `check_required_commands` and
    `strip_env_carriage_returns "${SUDO_PRESERVE_ENV:-}"`, and
    normalizes/validates `packages`, `pre_packages`, and `usepkg_exclude` via
    canonical `validate_package_atoms` (`lib/common/validate.sh`) before
    `sudo`, maps positive `fix_binhost != 'true'` to `--skip-binhost-fix`, runs
    `bin/{bootstrap,build,update}.sh` with `--start-time=${JOB_START_TIME}` and
    `--timeout=${effective_timeout}` (clearing the default `"330m"` timeout
    when `USE_AVREA == 'true'` while preserving custom durations; adding
    `--resume-id=${GITHUB_RUN_ID}` only
    when `github_hosted == 'true'`, plus `--no-resume-save` when
    `github_hosted == 'true'` and `allow_resume_save != 'true'`), and outputs
    `has_resume` (`true`/`false`) + `resume_stage` read from
    `RESUME_STAGE_FILE` (`${runner.temp}/resume-stage`).

### Reusable Resumable Orchestration (`.github/workflows/`)

- **`_resumable-pipeline.yml` (`workflow_call`)**:
  - Requires `mode` (`bootstrap|build|update`); accepts `max_attempts` (default
    `8`), `runner` (default `ubuntu-26.04`), `arm_runner` (default
    `ubuntu-26.04-arm`), `github_hosted` (default `true`), `use_avrea` (default
    `false`), `timeout` (default `"330m"`), mode-specific inputs, and explicit
    `workflow_call` `secrets` (`SIGNING_KEY`, `S3_SECRET_ACCESS_KEY`,
    `SECUREBOOT_KEY`, `RESUME_ENCRYPTION_KEY`).
  - `setup` (`timeout-minutes: 10`, always on `ubuntu-26.04`) runs a sparse
    checkout of `config` and `lib` and builds `profiles` JSON (single
    `inputs.profile` for `bootstrap`, else `resolve_profiles` over optional
    space-separated `inputs.profiles` validated against `list_profiles` /
    `config/profiles`, defaulting to all configured profiles when empty).
  - Parallel `prune` job (`timeout-minutes: 15`, always on `ubuntu-26.04`,
    `if: ${{ inputs.github_hosted && !inputs.use_avrea }}`, no `needs:` link
    from `profile`) runs
    `configure-apt-retries`, installs host `aria2` and `unzip` packages,
    installs `rclone` (`storageto: "false"`), and prunes
    `:s3:${S3_BUCKET_NAME}/resumes/` snapshots older than `24h` (failing closed
    on S3 delete errors without `|| true`, with `S3_SECRET_ACCESS_KEY` scoped
    to the `Prune Stale Snapshots` step).
  - `profile` fans out with `fail-fast: false` into `_resumable-profile.yml`
    with explicit `secrets:`, switching `runner` to
    `avrea-ubuntu-26.04-32-vcpu`, `arm_runner` to
    `avrea-ubuntu-26.04-arm-16-vcpu`, and `github_hosted` to
    `inputs.github_hosted && !inputs.use_avrea` when `inputs.use_avrea` is
    `true`.
- **`_resumable-profile.yml` (`workflow_call`)**:
  - Requires `profile`, `mode`, `max_attempts`, `runner`, `arm_runner`,
    `github_hosted`, `config`, and explicit `workflow_call` `secrets`
    (`SIGNING_KEY`, `S3_SECRET_ACCESS_KEY`, `SECUREBOOT_KEY`,
    `RESUME_ENCRYPTION_KEY`); sets `CRIU_CPU_CLAMP: "auto"`.
  - Chains up to 8 static jobs (`attempt-1` with
    `timeout-minutes: ${{ inputs.github_hosted && 360 || 1440 }}`, and
    `attempt-2`..`attempt-8` each with `timeout-minutes: 360`), gating
    `attempt-N` on `inputs.github_hosted &&
    inputs.max_attempts >= N && needs.attempt-(N-1).outputs.has_resume ==
    'true'`, routing `arm64` profiles to `inputs.arm_runner` and others to
    `inputs.runner`, passing
    `allow_resume_save: ${{ inputs.max_attempts > N }}` for
    `attempt-1`..`attempt-7` and `"false"` for `attempt-8` so the final
    allowed attempt skips snapshot upload and fails with exit `124` on
    timeout, and passing secrets via `run-resumable-attempt` inputs.
  - `cleanup` (`timeout-minutes: 15`, always on `ubuntu-26.04`,
    `always() && inputs.github_hosted`) runs
    `configure-apt-retries`, installs host `aria2` and `unzip` packages,
    installs `rclone` (`storageto: "false"`), and deletes run-scoped S3 resume
    snapshots on cancellation, on failure with `has_resume == 'true'`, or after
    defensive `max_attempts` exhaustion with `has_resume == 'true'` (failing
    closed on S3 delete errors without `|| true` and exiting non-zero if
    `EXHAUSTED == 'true'`, with `S3_SECRET_ACCESS_KEY` scoped to
    `Purge Run Snapshots`).

### Dispatch & CI Workflows (`.github/workflows/`)

- **`bootstrap.yml`** (`workflow_dispatch`): calls `_resumable-pipeline.yml`
  (`mode: bootstrap`, `max_attempts: 8`), requiring `profile` and exposing
  `seed_arch`, `seed_name`, `seed_stage`, `workaround`, `fix_binhost`,
  `no_jobs`, `timeout`, `use_avrea`.
- **`build.yml`** (`workflow_dispatch`): calls `_resumable-pipeline.yml`
  (`mode: build`, `max_attempts: 8`), exposing `profiles`, `packages`,
  `pre_packages`, `usepkg_exclude`, `clean_binpkgs`, `fix_binhost`, `no_jobs`,
  `timeout`, `use_avrea`.
- **`update.yml`** (`workflow_dispatch`): calls `_resumable-pipeline.yml`
  (`mode: update`, `max_attempts: 4`), exposing `profiles`, `packages`,
  `usepkg_exclude`, `skip_system`, `fix_binhost`, `no_jobs`, `timeout`,
  `use_avrea`.
- **`build-{install,gce,oci,ps4}.yml`** (`workflow_dispatch`): each takes
  required `profile`, sets `timeout-minutes: 180`, routes `arm64` profiles to
  `ubuntu-26.04-arm` (except `build-ps4.yml` fixed on `ubuntu-26.04`), runs
  `configure-apt-retries`, installs sorted host `apt-install` packages (the 13
  shared packages from `run-resumable-attempt` minus `criu` plus
  target-specific packages), then runs `setup-tools`, validates
  `TARGET_PROFILE` against `list_profiles` **before** `sudo`, and runs
  `bin/build-{install,gce,oci,ps4}.sh` with explicit `SUDO_PRESERVE_ENV`
  secrets (`build-install.yml` and `build-ps4.yml` pass
  `S3_RO_SECRET_ACCESS_KEY`; `build-gce.yml` and `build-oci.yml` pass
  `IMAGE_SSH_PUBLIC_KEY`).
- **`sync.yml`** (`workflow_dispatch`): runs on `ubuntu-26.04` with
  `timeout-minutes: 30`, using step-scoped `secrets.SYNC_FORK_PAT` (`GH_TOKEN`)
  and `secrets.SIGNING_KEY` (`SIGNING_KEY`), configures `gh auth setup-git`,
  and runs four parallel retried subshells with repository-prefixed log lines
  (`[<repo>]`) to force-sync `${github.repository_owner}/gentoo-mirror`
  (`stable` from `gentoo-mirror/gentoo`) and execute
  `./bin/sync-overlay.sh --sign` on `master` for `guru` (`gentoo/guru`),
  `steam-overlay` (`anyc/steam-overlay`), and `gentoo-zh` (`gentoo-zh/overlay`).
- **`ci.yml`** (`pull_request`, `push` to `main`, daily `schedule` at
  `0 6 * * *`, and `workflow_dispatch`): declares PR-scoped `concurrency`
  (`cancel-in-progress: ${{ github.event_name == 'pull_request' }}`) and runs
  two jobs on `ubuntu-26.04` without secrets:
  - `ci` (`timeout-minutes: 15`, `if: ${{ github.event_name != 'schedule' }}`):
    runs offline, calling `./.github/actions/configure-apt-retries`, installing
    `shellcheck` and `python3-yaml` with `DEBIAN_FRONTEND=noninteractive` if
    absent, running `./lint.sh --lint-only` (requires `shellcheck` and fails
    closed when missing; runs `bash -n`, `shellcheck`, `python3 -m py_compile`
    with a temporary `PYTHONPYCACHEPREFIX`, zero tabs, `<=80`
    columns, 4-space indentation on all `*.sh` including colocated composite
    action scripts, static invariant checks rejecting unused
    `required_commands=(` declarations and top-level `EXIT` trap overwrites in
    scripts sourcing `lib/common.sh`, and enforcing `mktemp` / `sudo mktemp`
    registration across `lib/` and `lib/common.sh` callers, plus YAML parsing
    and inline `run:` `bash -n`/width/tab checks on `.github/workflows/*.yml`
    and `.github/actions/*/action.yml`),
    `PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py` (parallel stdlib
    runner over `tests/test_*.py`), `./tests/test_binpkg_upload.sh`, and
    `./tests/test_sparse_packaging.sh`.
  - `overlay-allowlist-drift` (`timeout-minutes: 10`): checks out this
    repository and `compact-orb/potential-memory` (both with `fetch-depth: 1`
    and `persist-credentials: false`), configures APT retries and installs
    `python3-yaml` if missing, and runs `lib/check_overlay_allowlist.py`
    comparing `portage/stage3/package.{mask,unmask}/overlays` against
    `potential-memory/roles/portage/defaults/main.yml`. On `pull_request`,
    tolerates transient checkout or PyYAML install errors with a warning and
    passes `--warn-only` so drift emits a `::warning::` annotation and exits
    `0` without deadlocking cross-repo PRs; on `push` to `main`, `schedule`,
    and `workflow_dispatch`, fails non-zero on network errors or when the
    allowlists diverge.

## Invariants

- **Pre-`sudo` input sanitization**: `build-{install,gce,oci,ps4}.yml` strip
  `\r` from `TARGET_PROFILE` and `SUDO_PRESERVE_ENV` and validate
  `TARGET_PROFILE` against `list_profiles` before invoking `sudo` (never
  interpolating `${{ inputs.* }}` directly into `run:` shell code). `build.yml`
  and `update.yml` resolve matrix profiles via `resolve_profiles` against
  `list_profiles` (defaulting to all profiles in `config/profiles` when
  `profiles` is empty and rejecting unknown entries before fanning out), and
  `run-resumable-attempt` strips `\r` from `SUDO_PRESERVE_ENV` and validates
  `packages`, `pre_packages`, and `usepkg_exclude` via `validate_package_atoms`
  before `sudo` (`bootstrap.yml` forwards `inputs.profile` and string options
  such as `seed_arch`, `seed_name`, `seed_stage`, and `timeout` directly to
  `bin/bootstrap.sh` without pre-`sudo` `list_profiles` checks).
- **Tool & resume supply-chain verification**: `setup-tools` enforces 64-hex
  SHA-256 checksums on downloaded archives and cached/installed binaries;
  `run-resumable-attempt` verifies downloaded S3 resume archives against
  `keys/signing.asc` before extraction onto `/btrfs.img`.
- **Least-privilege permissions & step-scoped secrets**: All eleven workflows
  declare `permissions: contents: read`, set `persist-credentials: false` on
  `actions/checkout@v7`, avoid `secrets: inherit`, keep `${{ secrets.* }}` out
  of workflow/job `env:` blocks, keep `compact-orb/*` and `actions/*` on
  version tags, and pin third-party actions (`eclipse-score/apt-install`) to
  40-char commit SHAs.
- **Resource-scoped workflow concurrency with queueing**: All eight dispatch
  workflows set workflow-level `concurrency` with `cancel-in-progress: false`
  so in-flight S3 uploads and Git pushes are never terminated mid-mutation:
  `build.yml`, `update.yml`, and `bootstrap.yml` share
  `group: s3-binhost-pipeline` at the caller level (preventing multi-attempt
  CRIU chains from interleaving), `build-{install,gce,oci,ps4}.yml` use target-
  and profile-scoped `group: build-<target>-${{ inputs.profile }}`, and
  `sync.yml` uses `group: sync-overlays`. `ci.yml` declares PR-scoped
  `concurrency` (`group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}`,
  `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`) so
  superseded PR runs cancel while `main` pushes complete. Reusable workflows
  (`_resumable-pipeline.yml`, `_resumable-profile.yml`) do not declare
  top-level or per-attempt `concurrency` locks.
- **Explicit job timeouts**: Every execution job declares an explicit
  `timeout-minutes` limit (`10` for `setup` and `overlay-allowlist-drift`, `15`
  for `ci`, `prune`, and `cleanup`, `30` for `sync`, `180` for
  `build-{install,gce,oci,ps4}`, `360` when `github_hosted` is `true` or `1440`
  when `false` for `attempt-1`, and `360` for `attempt-2`..`attempt-8`).
- **CRIU host compatibility**: `run-resumable-attempt` sets
  `kernel.io_uring_disabled=2` and `_resumable-profile.yml` sets
  `CRIU_CPU_CLAMP="auto"` before running resumable chroots.
- **Arch runner routing**: Profiles containing `arm64` execute on
  `inputs.arm_runner` (`ubuntu-26.04-arm` by default, or
  `avrea-ubuntu-26.04-arm-16-vcpu` when `use_avrea` is `true`, while `amd64`
  uses `avrea-ubuntu-26.04-32-vcpu`) in `_resumable-profile.yml`, and on
  `ubuntu-26.04-arm` across `build-install.yml`, `build-gce.yml`, and
  `build-oci.yml`. `setup`, `prune`, and `cleanup` in the resumable pipeline
  always run on GitHub-hosted `ubuntu-26.04`.

### Extension Boundaries

- **Adding a resumable mode or CLI input**: Update `inputs` in
  `_resumable-pipeline.yml` (serialized via `toJson(inputs)` into `config`),
  pass any new `env:` mapping in
  `.github/actions/run-resumable-attempt/action.yml`, unpack and validate it
  pre-`sudo` in `.github/actions/run-resumable-attempt/run-attempt.sh`'s
  `case "${MODE}"` block, and update the resumable-pipeline test modules
  (`tests/test_resumable_workflow.py`, `tests/test_publish_resume_stage.py`,
  `tests/test_resume_streaming_restore.py`,
  `tests/test_resumable_bootstrap.py`, `tests/test_resumable_hardening.py`) /
  `tests/test_package_atom_validation.py`.
- **Supporting `max_attempts > 8`**: Add static `attempt-N` jobs and update
  `cleanup`'s `needs` and `if` expressions in `_resumable-profile.yml`.
- **Adding a target image workflow (`build-<target>.yml`)**: Mirror
  `build-gce.yml`: include workflow-level `concurrency`
  (`group: build-<target>-${{ inputs.profile }}`, `cancel-in-progress: false`),
  `timeout-minutes: 180`, `configure-apt-retries`, sorted `apt-install` host
  packages (the shared host packages from `run-resumable-attempt` minus `criu`
  plus target-specific packages), and then `setup-tools` (default
  `storageto: "true"`), `TARGET_PROFILE` env-var validation against
  `list_profiles` before `sudo`, and `SUDO_PRESERVE_ENV` (`SIGNING_KEY`,
  `S3_SECRET_ACCESS_KEY`, `STORAGETO_KEY`, plus
  `SECUREBOOT_KEY`/`IMAGE_SSH_PUBLIC_KEY` if used); register the new workflow
  in `TARGET_WORKFLOWS` inside `tests/test_workflow_profile_validation.py`, in
  `EXPECTED_WORKFLOWS` and `IMAGE_WORKFLOWS` inside
  `tests/test_workflow_security.py`, and in `IMAGE_WORKFLOW_EXTRA_PACKAGES`
  inside `tests/test_image_workflow_host_deps.py` so profile-validation,
  permissions, concurrency, step-order, and host-package tests cover it.
- **Bumping pinned tools**: Updating `rclone` or `storageto` versions without
  caller-supplied SHA-256 inputs requires updating the default inputs in
  `.github/actions/setup-tools/action.yml`, the single canonical digest lookup
  table in `.github/actions/setup-tools/digests.sh`, and the pinned default
  assertions in `tests/test_setup_tools.py`.
- **Adding a community overlay to `sync.yml`**: Update `REPOS` in `config/env`,
  `portage/stage{1,3}/package.mask/overlays`, and
  `portage/stage3/package.unmask/overlays` (if unmasking packages from it;
  `portage/install/package.mask/overlays` and
  `portage/install/package.unmask/overlays` symlink to the `portage/stage3`
  files and stay in sync automatically). Add a `./bin/sync-overlay.sh` call
  (passing `--branch` explicitly; `sync.yml` uses `--branch "master"`) in
  `sync.yml`, and update `COMMUNITY_OVERLAYS` and `atom_re` in
  `tests/test_overlay_masking_and_sync.py`.

## Side Effects

- `run-resumable-attempt` and image workflows install Ubuntu apt packages
  (`run-resumable-attempt` also sets `kernel.io_uring_disabled=2` and runs
  `setup-tools` with `storageto: "false"` to write `/usr/local/bin/rclone` even
  when `github_hosted == 'false'`); when `github_hosted == 'true'`,
  `run-resumable-attempt` also mounts `/btrfs.img` over `${GITHUB_WORKSPACE}`
  and adds git `safe.directory` entries.
- Reads/writes/deletes S3 `:s3:${S3_BUCKET_NAME}/resumes/` snapshots (24h age
  pruning in parallel `prune` job; run-scoped deletion in `cleanup`).
- `sync.yml` force-syncs `gentoo-mirror` (`stable`) and pushes branches / opens
  PRs on overlay forks under `${github.repository_owner}`.

## Verification

- Automated CI: `.github/workflows/ci.yml` runs `./lint.sh --lint-only` and all
  offline Python and Bash test suites on `pull_request`, `push` to `main`, and
  `workflow_dispatch` (reproducible locally via `./lint.sh`), plus the
  cross-repo `overlay-allowlist-drift` job on `pull_request`, `push` to `main`,
  daily `schedule`, and `workflow_dispatch`.
- Offline workflow, tool-pinning, and dispatch validation tests:
  ```bash
  PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
    tests.test_workflow_profile_validation \
    tests.test_workflow_security \
    tests.test_image_workflow_host_deps \
    tests.test_setup_tools \
    tests.test_publish_resume_stage \
    tests.test_resume_streaming_restore \
    tests.test_resumable_workflow \
    tests.test_resumable_bootstrap \
    tests.test_resumable_hardening \
    tests.test_overlay_allowlist_drift \
    tests.test_overlay_masking_and_sync \
    tests.test_package_atom_validation
  ```
