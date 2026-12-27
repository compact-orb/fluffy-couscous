# fluffy-couscous Blueprint

## System Overview

`fluffy-couscous` builds, updates, packages, and installs custom Gentoo Linux
systems without Gentoo Catalyst (using Elephant-and-Goldfish Model (`EGM`)
blueprints here alongside user-facing [`README.md`](./README.md)).

A full lifecycle starts with [`bin/bootstrap.sh`](./bin/bootstrap.sh) fetching
an upstream Gentoo or custom project `stage3` seed, compiling a Stage 1
toolchain inside the seed chroot via [`bin/build.py`](./bin/build.py), and
rebuilding `@system` into a versioned `stages/<profile_slug>/<version>/`
archive with a `.sig` file and clearsigned `stage3-<profile_slug>.latest.asc`
pointer on BunnyCDN S3.
From there, [`bin/update.sh`](./bin/update.sh) refreshes `@system` and
republishes `stage3`, [`bin/build.sh`](./bin/build.sh) compiles profile package
sets into an OverlayFS-backed S3 binary package host, and four target builders
assemble UEFI live ISOs ([`bin/build-install.sh`](./bin/build-install.sh)), GCE
raw disk archives ([`bin/build-gce.sh`](./bin/build-gce.sh)), OCI QCOW2 images
([`bin/build-oci.sh`](./bin/build-oci.sh)), and PlayStation 4 Btrfs disk images
([`bin/build-ps4.sh`](./bin/build-ps4.sh)).

On target hardware, [`bin/install.sh`](./bin/install.sh) partitions GPT storage
(with optional LUKS2 encryption and TPM2 PCR 7 PIN enrollment, binding unlock
to Secure Boot state), lays out 8 Btrfs subvolumes, installs the kernel and
`systemd-boot`, and runs GPG-verified `ansible-pull`. Long builds on GitHub
Actions (`ubuntu-26.04` and `ubuntu-26.04-arm`) checkpoint `emerge` with CRIU
(Checkpoint/Restore In Userspace) onto a `/btrfs.img` loopback filesystem
mounted at `/mnt/btrfs`, upload sparse snapshots to S3 `resumes/`, and chain up
to 8 attempts (`4` for `update`).

```mermaid
flowchart TD
    GHA["GitHub Actions (.github/workflows + actions)"]
    BinStage["bin/{bootstrap,update,build}.sh + build.py"]
    BinImg["bin/build-{install,gce,oci,ps4}.sh"]
    BinInst["bin/install.sh (Target Installer)"]
    BinSync["bin/sync-overlay.sh (PR-Gated Overlay Sync)"]
    Lib["lib/ ({core,common,build,image,cloud-image,storageto}.sh,
        chroot_proc.py, binpkg_upperdir.py, check_overlay_allowlist.py,
        lint_checks.py + lint/, workaround.sh)"]
    Cfg["config/, portage/, keys/, .env.example"]
    S3["BunnyCDN S3 (stage3, binpkgs, resumes, logs)"]
    StorageTo["storage.to (7-day ISO/GCE/OCI/PS4 images + .sig)"]
    Ext["External Repos & Mirrors (distfiles.gentoo.org, gentoo-mirror, automatic-journey, guru, steam-overlay, gentoo-zh, potential-memory)"]

    GHA -->|"dispatches resumable builds"| BinStage
    GHA -->|"dispatches image builds"| BinImg
    GHA -->|"dispatches fork & overlay sync"| BinSync
    BinStage -->|"sources runtime & CRIU"| Lib
    BinImg -->|"sources runtime & signing"| Lib
    BinInst -->|"sources common.sh & image.sh"| Lib
    BinSync -->|"reads package.unmask/overlays"| Cfg
    Lib -->|"reads profiles, masks, keys"| Cfg
    Lib -->|"reads/writes stages, binpkgs, logs"| S3
    Lib -->|"uploads signed images"| StorageTo
    Lib -->|"verifies HEAD & fetches/pulls"| Ext
    BinSync -->|"diffs & opens PRs"| Ext
```

## Configuration, Portage & Trust Keys

- **[`config/env`](./config/env)**: sourced by `lib/common.sh` and marked
  `readonly`. Defines `GENTOO_MIRROR_URL` (`https://distfiles.gentoo.org`),
  `REPOS` (newline-separated `<repo_name> <git_url> <key_file|no-verify>`
  entries for `gentoo`, `automatic-journey`, `guru`, `steam-overlay`, and
  `gentoo-zh`), `BINPKG_REPOS` (`<repo_name> <base_url>` for
  `automatic-journey`), `ANSIBLE_PULL_URL` (`potential-memory.git`), BunnyCDN
  S3 settings (`S3_ACCESS_KEY_ID`, `S3_REGION`, `S3_ENDPOINT`,
  `S3_BUCKET_NAME`), and `IMAGE_USER` (`compact-orb`).
- **[`config/profiles`](./config/profiles) & `config/packages/`**: maps 4
  `<repo:profile/path>` targets
  (`automatic-journey:amd64/{goldmont-plus,ps4,x86-64-v3}/gnome`,
  `automatic-journey:arm64/armv8.2-a/gnome`) to plain-text package-set files
  (`common`, `amd64`, `uefi`, `amd64-uefi`, `armv8.2-a`, `goldmont-plus`,
  `x86-64-v3`).
  `config/packages/pre` (`llvm-runtimes/clang-runtime:21`) is resolved by
  `resolve_pre_packages` (`lib/common.sh`) and emerged by `bin/build.sh` when
  both `--packages` and `--pre-packages` are empty.
- **`portage/`**: three Portage trees copied into `${target_root}/etc/portage`
  by `configure_portage`:
  - `portage/stage1/`: keeps `userpriv`, `userfetch`, and `usersync` enabled
    while disabling CRIU-incompatible sandboxes (`-cgroup`, `-ipc-sandbox`,
    `-mount-sandbox`, `-network-sandbox`, `-pid-sandbox`, `-sandbox`,
    `-usersandbox`) and `merge-sync` (`-merge-sync`), sets
    `PORTAGE_NICENESS="10"` and idle `PORTAGE_IONICE_COMMAND`, disables
    Profile-Guided Optimization (`PGO`, `*/* -pgo`), resolves bootstrap
    dependency cycles
    (`package.use/fluffy-couscous/{alternatives,circular-dependencies,no-pgo}`),
    and default-masks `*/*::{guru,steam-overlay,gentoo-zh}` in
    `package.mask/overlays`.
  - `portage/stage3/`: keeps `userpriv`, `userfetch`, and `usersync` enabled
    (isolating ebuild phases from root-only signing keys) while disabling
    CRIU-incompatible sandboxes (`-cgroup`, `-ipc-sandbox`, `-mount-sandbox`,
    `-network-sandbox`, `-pid-sandbox`, `-sandbox`, `-usersandbox`), enables
    `zstd` binary packages (`binpkgs`) with `binpkg-signing`
    (`BINPKG_GPG_SIGNING_GPG_HOME="/var/lib/portage/gnupg-sign"`), sets
    `PORTAGE_NICENESS="10"` and idle `PORTAGE_IONICE_COMMAND`, disables
    `merge-sync` (`-merge-sync`), binds `env/libreoffice`
    (`container="chroot"`) to `app-office/libreoffice` via
    `package.env/libreoffice`, default-masks the 3 overlays in
    `package.mask/overlays`, and unmasks only explicit atoms in
    `package.unmask/overlays` (also parsed by `bin/sync-overlay.sh`).
  - `portage/install/`: sets `CONFIG_PROTECT="-*"`, `PORTAGE_TRUST_HELPER=""`,
    and `FEATURES="-merge-sync -preserve-libs"` for target image and system
    installs. Symlinks `package.mask/overlays` and `package.unmask/overlays` to
    the corresponding `portage/stage3` files so target installs inherit the
    same default-deny community overlay policy.
- **`keys/` & [`.env.example`](./.env.example)**:
  - `keys/`: isolates public verification trust domains:
    - `gentoo-release.asc`: verifies upstream Gentoo seed `stage3`
      manifests/tarballs and `gentoo-mirror` `HEAD` commits.
    - `repo.asc`: verifies `automatic-journey` and `potential-memory` `HEAD`
      commits.
    - `overlay.asc`: verifies `guru`, `steam-overlay`, and `gentoo-zh` `HEAD`
      commits (contains primary key `3AF47EC70CD27137E91501F62C5FE00C0D72D365`
      with both signing subkeys plus maintainer key
      `4AE7DCC17F4ABB003EA160098950A0E3CC0E6D61`; omits `github.asc`, which
      `verify_git_commit` loads automatically for GitHub HTTPS URLs).
    - `signing.asc`: matches `SIGNING_KEY`; verifies `stage3`, CRIU resumes,
      and Portage binary packages (imported with ultimate ownertrust by
      `configure_portage` after `getuto` initializes `/etc/portage/gnupg`),
      while release images are signed (`sign_file`) with `.sig` for external
      verification.
    - `github.asc`: active GitHub web-flow signing key
      (`968479A1AFF927E37D1A566BB5690EEEBB952194`); never referenced in
      `config/env`, and loaded by `verify_git_commit` only for
      `https://github.com/<owner>/<repo>` repositories.
    - `secureboot.pem`: X.509 certificate matching `SECUREBOOT_KEY` for
      kernel/bootloader signing and DER export (`Secure Boot Certificate.der`).
  - `.env.example`, [`.gitignore`](./.gitignore) & [`LICENSE`](./LICENSE):
    `.env.example` documents untracked `.env` secrets (`SIGNING_KEY`,
    `SECUREBOOT_KEY`, `S3_SECRET_ACCESS_KEY` read-write,
    `S3_RO_SECRET_ACCESS_KEY` read-only fallback/live-ISO key,
    `RESUME_ENCRYPTION_KEY`, `STORAGETO_KEY` for 7-day `storage.to` image
    hosting, `IMAGE_SSH_PUBLIC_KEY` for GCE/OCI images, `DEBUG`), where
    pre-existing non-empty exported env vars override `.env`. `.gitignore`
    excludes `.env` and `build/`; repository code uses The Unlicense
    (`LICENSE`), except Catalyst-derived `bin/build.py` (`GPL-2.0-or-later`).

## Subdirectories & System Boundaries

- [bin](./bin/EGM.md) - User and CI CLI entrypoints (`bootstrap.sh`,
  `update.sh`, `build.sh`, `build.py`, `install.sh`,
  `build-{install,gce,oci,ps4}.sh`, `sync-overlay.sh`).
- [lib](./lib/EGM.md) - Shared Bash/Python runtime (`core.sh` and `common.sh`
  facades over `lib/common/*.sh`, `build.sh` and opt-in `image.sh`,
  `cloud-image.sh`, `storageto.sh` facades over `lib/build/*.sh`,
  `chroot_proc.py`, `binpkg_upperdir.py`, `check_overlay_allowlist.py`,
  `lint_checks.py` facade over `lib/lint/`, `workaround.sh`) handling
  validation, GPG isolation, LIFO teardown, OverlayFS binpkgs, and CRIU
  checkpoint/restore.
- [.github](./.github/EGM.md) - GitHub Actions workflows and composite actions
  (`configure-apt-retries`, `setup-tools`, `run-resumable-attempt`,
  `_resumable-pipeline.yml`, `_resumable-profile.yml`, dispatch entrypoints,
  `sync.yml`, and `ci.yml`).

## Global Invariants

- **Strict GPG domain isolation**: Per-call `0700` keyrings pin primary `pub`
  `VALIDSIG` fingerprints (`keys/github.asc` only on GitHub HTTPS repos); see
  `lib/EGM.md`.
- **Chroot environment sanitization**: `chroot_run` and `chroot_run_criu` use
  `env --ignore-environment` with explicit allowlisting; see `lib/EGM.md`.
- **Tmpfs key isolation & exclusion**: Private keys live only on `16m` `tmpfs`
  and stay out of snapshots and target artifacts (only `build-install.sh`
  embeds `S3_RO_SECRET_ACCESS_KEY`); see `lib/EGM.md` and `bin/EGM.md`.
- **CRIU safe-point handoff**: Timeout dumps wait for safe points, return
  sentinel `124`, and follow hosted vs. `--no-resume-save` rules; see
  `lib/EGM.md`.
- **LIFO cleanup & scrubbed failure logs**: `managed_cleanup_all` uploads
  allowlisted failure logs to S3 `logs/` before reverse-order teardown; see
  `lib/EGM.md`.
- **External interface contracts**:
  - **Repo signing**: all configured repositories (`gentoo-mirror`,
    `automatic-journey`, `guru`, `steam-overlay`, `gentoo-zh`, and
    `potential-memory`) must carry GPG-signed `HEAD` commits matching `keys/`.
  - **OverlayFS binpkg uploads**: new/updated archives upload before `Packages`,
    `delta_delete` handles whiteouts and opaque directories, and `s3_rclone
    sync` runs only as a fallback for missing/unreadable `lowerdir` or unsafe
    paths; see `lib/EGM.md`.
  - **Overlay sync PR gating**: `sync-overlay.sh` opens or updates a PR instead
    of pushing `<branch>` whenever upstream changes touch `eclass/`,
    `metadata/`, `profiles/`, or that overlay's entries in
    `portage/stage3/package.unmask/overlays`; see `bin/EGM.md`.

## Global Side Effects

- Creates and cleans `build/` staging trees, ephemeral `/run/fluffy-*` GnuPG
  directories, loop devices, LUKS2 `/dev/mapper/root`,
  Btrfs/FAT32/OverlayFS/rclone FUSE mounts, and `/btrfs.img` + `/mnt/btrfs`
  resume images.
- Reads/writes BunnyCDN S3 (`stages/<profile_slug>/<version>/` archives and
  `.sig` files, clearsigned `stage3-<profile_slug>.latest.asc` pointers with
  legacy root `stage3-<profile_slug>.tar.zst` fallback, `binpkgs/<profile>/`,
  `resumes/`, `logs/`), uploads signed release images to `storage.to` (`7d`
  expiry), and pushes/PRs GitHub overlay forks via `sync.yml`.
- `bin/install.sh` destructively wipes and repartitions the target
  `INSTALL_DRIVE`.

## System Verification

- Local entrypoint (`./lint.sh`): requires `shellcheck` and enforces
  `bash -n`, `shellcheck`, `py_compile`, and delegates style, shell invariant,
  and workflow/action YAML validation to the `lib/lint_checks.py` CLI facade
  over `lib/lint/` (`style`, `invariants`, `workflow-yaml`) — enforcing zero
  tabs, `<=80` columns, 4-space indentation across all `*.sh` (including
  colocated `.github/actions/*/*.sh` scripts), shell invariants
  (`required_commands`, `EXIT` traps, `mktemp` registration,
  `errexit`-suppression safety including `$(...)` pipelines, `"${arr[@]}"`
  array calls, and callback wrappers, and process-substitution `wait` checks)
  across non-test `*.sh` files, and workflow/action YAML parsing with inline
  `run:` `bash -n`/width/tab checks — then runs the full offline Python (via
  `tests/run_tests.py`) and Bash test suites (`./lint.sh --lint-only` runs
  static checks only; `tests/test_lint.py` covers `lint.sh`,
  `lib/lint_checks.py`, and `lib/lint/`).
- Automated CI (`.github/workflows/ci.yml`): runs on `pull_request`, `push` to
  `main`, daily `schedule`, and `workflow_dispatch` on `ubuntu-26.04` without
  secrets. Its `ci` job (skipped on `schedule`) executes
  `./lint.sh --lint-only`, the parallel offline Python runner
  (`PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py`), and the Bash suites
  below. Its `overlay-allowlist-drift` job checks out
  `compact-orb/potential-memory` (`fetch-depth: 1`) and runs
  `lib/check_overlay_allowlist.py` against
  `potential-memory/roles/portage/defaults/main.yml` (passing `--warn-only` on
  `pull_request` so PRs emit a `::warning::` annotation without deadlocking,
  and failing on `push` to `main`, `schedule`, and `workflow_dispatch`).
- Offline Python unit suite:
  `PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py` (parallel stdlib
  runner with per-module temp/GPG isolation) or
  `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests` (shared
  stdlib harness helpers live in `tests/helpers.py`).
- Offline Bash suites: `./tests/test_binpkg_upload.sh` and
  `./tests/test_sparse_packaging.sh`.
- Host prerequisites for the offline test suite: `python3`, `bash` 4+, `gpg`,
  `gpgconf`, `git`, `tar`, `sha256sum`, `unzip`, and GNU coreutils (`zstd`
  falls back to a `gzip` stub if absent; `mknod`/`sudo` fall back to a Python
  `os.lstat` mock and `user.overlay.opaque` xattrs; `criu` is mocked and not
  required).
