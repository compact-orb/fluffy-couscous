# fluffy-couscous Blueprint

## System Overview
`fluffy-couscous` builds, updates, packages, and installs custom Gentoo Linux systems without Gentoo Catalyst (using Elephant-and-Goldfish Model (`EGM`) blueprints here alongside user-facing [`README.md`](./README.md)).

A full lifecycle starts with [`bin/bootstrap.sh`](./bin/bootstrap.sh) fetching an upstream Gentoo or custom project `stage3` seed, compiling a Stage 1 toolchain inside the seed chroot via [`bin/build.py`](./bin/build.py), and rebuilding `@system` into a signed `stage3-<profile>.tar.zst` on BunnyCDN S3. From there, [`bin/update.sh`](./bin/update.sh) refreshes `@system` and republishes `stage3`, [`bin/build.sh`](./bin/build.sh) compiles profile package sets into an OverlayFS-backed S3 binary package host, and four target builders assemble UEFI live ISOs ([`bin/build-install.sh`](./bin/build-install.sh)), GCE raw disk archives ([`bin/build-gce.sh`](./bin/build-gce.sh)), OCI QCOW2 images ([`bin/build-oci.sh`](./bin/build-oci.sh)), and PlayStation 4 Btrfs disk images ([`bin/build-ps4.sh`](./bin/build-ps4.sh)).

On target hardware, [`bin/install.sh`](./bin/install.sh) partitions GPT storage (with optional LUKS2 encryption and TPM2 PCR 7 PIN enrollment, binding unlock to Secure Boot state), lays out 8 Btrfs subvolumes, installs the kernel and `systemd-boot`, and runs GPG-verified `ansible-pull`. Long builds on GitHub Actions (`ubuntu-26.04` and `ubuntu-26.04-arm`) checkpoint `emerge` with CRIU (Checkpoint/Restore In Userspace) onto a `/btrfs.img` loopback filesystem mounted at `/mnt/btrfs`, upload sparse snapshots to S3 `resumes/`, and chain up to 8 attempts (`4` for `update`).

```mermaid
flowchart TD
    GHA["GitHub Actions (.github/workflows + actions)"]
    BinStage["bin/{bootstrap,update,build}.sh + build.py"]
    BinImg["bin/build-{install,gce,oci,ps4}.sh"]
    BinInst["bin/install.sh (Target Installer)"]
    BinSync["bin/sync-overlay.sh (PR-Gated Overlay Sync)"]
    Lib["lib/ (common.sh -> common/, build.sh -> build/, chroot_proc.py, binpkg_upperdir.py, workaround.sh)"]
    Cfg["config/, portage/, keys/, .env.example"]
    S3["BunnyCDN S3 (stage3, binpkgs, resumes, logs)"]
    StorageTo["storage.to (7-day ISO/GCE/OCI/PS4 images + .sig)"]
    Ext["External Repos & Mirrors (distfiles.gentoo.org, gentoo-mirror, automatic-journey, guru, steam-overlay, gentoo-zh, potential-memory)"]

    GHA -->|"dispatches resumable builds"| BinStage
    GHA -->|"dispatches image builds"| BinImg
    GHA -->|"dispatches fork & overlay sync"| BinSync
    BinStage -->|"sources runtime & CRIU"| Lib
    BinImg -->|"sources runtime & signing"| Lib
    BinInst -->|"sources common.sh"| Lib
    BinSync -->|"reads package.unmask/overlays"| Cfg
    Lib -->|"reads profiles, masks, keys"| Cfg
    Lib -->|"reads/writes stages, binpkgs, logs"| S3
    Lib -->|"uploads signed images"| StorageTo
    Lib -->|"verifies HEAD & fetches/pulls"| Ext
    BinSync -->|"diffs & opens PRs"| Ext
```

## Configuration, Portage & Trust Keys
- **[`config/env`](./config/env)**: sourced by `lib/common.sh` and marked `readonly`. Defines `GENTOO_MIRROR_URL` (`https://distfiles.gentoo.org`), `REPOS` (newline-separated `<repo_name> <git_url> <key_file|no-verify>` entries for `gentoo`, `automatic-journey`, `guru`, `steam-overlay`, and `gentoo-zh`), `BINPKG_REPOS` (`<repo_name> <base_url>` for `automatic-journey`), `ANSIBLE_PULL_URL` (`potential-memory.git`), BunnyCDN S3 settings (`S3_ACCESS_KEY_ID`, `S3_REGION`, `S3_ENDPOINT`, `S3_BUCKET_NAME`), and `IMAGE_USER` (`compact-orb`).
- **[`config/profiles`](./config/profiles) & `config/packages/`**: maps 4 `<repo:profile/path>` targets (`automatic-journey:amd64/{goldmont-plus,ps4,x86-64-v3}/gnome`, `automatic-journey:arm64/armv8.2-a/gnome`) to plain-text package-set files (`common`, `amd64`, `uefi`, `amd64-uefi`, `goldmont-plus`, `x86-64-v3`). `config/packages/pre` (`llvm-runtimes/clang-runtime:21`) is resolved by `resolve_pre_packages` (`lib/common.sh`) and emerged by `bin/build.sh` when both `--packages` and `--pre-packages` are empty.
- **`portage/`**: three Portage trees copied into `${target_root}/etc/portage` by `configure_portage`:
  - `portage/stage1/`: keeps `userpriv`, `userfetch`, and `usersync` enabled while disabling CRIU-incompatible sandboxes (`-cgroup`, `-ipc-sandbox`, `-mount-sandbox`, `-network-sandbox`, `-pid-sandbox`, `-sandbox`, `-usersandbox`) and `merge-sync` (`-merge-sync`), sets `PORTAGE_NICENESS="10"` and idle `PORTAGE_IONICE_COMMAND`, disables Profile-Guided Optimization (`PGO`, `*/* -pgo`), resolves bootstrap dependency cycles (`package.use/fluffy-couscous/{alternatives,circular-dependencies,no-pgo}`), and default-masks `*/*::{guru,steam-overlay,gentoo-zh}` in `package.mask/overlays`.
  - `portage/stage3/`: keeps `userpriv`, `userfetch`, and `usersync` enabled (isolating ebuild phases from root-only signing keys) while disabling CRIU-incompatible sandboxes (`-cgroup`, `-ipc-sandbox`, `-mount-sandbox`, `-network-sandbox`, `-pid-sandbox`, `-sandbox`, `-usersandbox`), enables `zstd` binary packages (`binpkgs`) with `binpkg-signing` (`BINPKG_GPG_SIGNING_GPG_HOME="/var/lib/portage/gnupg-sign"`), sets `PORTAGE_NICENESS="10"` and idle `PORTAGE_IONICE_COMMAND`, disables `merge-sync` (`-merge-sync`), binds `env/libreoffice` (`container="chroot"`) to `app-office/libreoffice` via `package.env/libreoffice`, default-masks the 3 overlays in `package.mask/overlays`, and unmasks only explicit atoms in `package.unmask/overlays` (also parsed by `bin/sync-overlay.sh`).
  - `portage/install/`: sets `CONFIG_PROTECT="-*"`, `PORTAGE_TRUST_HELPER=""`, and `FEATURES="-merge-sync -preserve-libs"` for target image and system installs.
- **`keys/` & [`.env.example`](./.env.example)**:
  - `keys/`: isolates public verification trust domains:
    - `gentoo-release.asc`: verifies upstream Gentoo seed `stage3` manifests/tarballs and `gentoo-mirror` `HEAD` commits.
    - `repo.asc`: verifies `automatic-journey` and `potential-memory` `HEAD` commits.
    - `overlay.asc`: verifies `guru`, `steam-overlay`, and `gentoo-zh` `HEAD` commits (contains primary key `3AF47EC70CD27137E91501F62C5FE00C0D72D365` with both signing subkeys plus maintainer key `4AE7DCC17F4ABB003EA160098950A0E3CC0E6D61`; omits `github.asc`, which `verify_git_commit` loads automatically for GitHub HTTPS URLs).
    - `signing.asc`: matches `SIGNING_KEY`; verifies `stage3`, CRIU resumes, and Portage binary packages (imported with ultimate ownertrust by `configure_portage` after `getuto` initializes `/etc/portage/gnupg`), while release images are signed (`sign_file`) with `.sig` for external verification.
    - `github.asc`: active GitHub web-flow signing key (`968479A1AFF927E37D1A566BB5690EEEBB952194`); never referenced in `config/env`, and loaded by `verify_git_commit` only for `https://github.com/<owner>/<repo>` repositories.
    - `secureboot.pem`: X.509 certificate matching `SECUREBOOT_KEY` for kernel/bootloader signing and DER export (`Secure Boot Certificate.der`).
  - `.env.example`, [`.gitignore`](./.gitignore) & [`LICENSE`](./LICENSE): `.env.example` documents untracked `.env` secrets (`SIGNING_KEY`, `SECUREBOOT_KEY`, `S3_SECRET_ACCESS_KEY` read-write, `S3_RO_SECRET_ACCESS_KEY` read-only fallback/live-ISO key, `STORAGETO_KEY` for 7-day `storage.to` image hosting, `IMAGE_SSH_PUBLIC_KEY`, `DEBUG`), where pre-existing non-empty exported env vars override `.env`. `.gitignore` excludes `.env` and `build/`; repository code uses The Unlicense (`LICENSE`), except Catalyst-derived `bin/build.py` (`GPL-2.0-or-later`).

## Subdirectories & System Boundaries
- [bin](./bin/EGM.md) - User and CI CLI entrypoints (`bootstrap.sh`, `update.sh`, `build.sh`, `build.py`, `install.sh`, `build-{install,gce,oci,ps4}.sh`, `sync-overlay.sh`).
- [lib](./lib/EGM.md) - Shared Bash/Python runtime (`common.sh` facade over `lib/common/*.sh`, `build.sh` facade over `lib/build/*.sh`, `chroot_proc.py`, `binpkg_upperdir.py`, `workaround.sh`) handling validation, GPG isolation, LIFO teardown, OverlayFS binpkgs, and CRIU checkpoint/restore.
- [.github](./.github/EGM.md) - GitHub Actions workflows and composite actions (`setup-tools`, `run-resumable-attempt`, `_resumable-pipeline.yml`, `_resumable-profile.yml`, dispatch entrypoints, `sync.yml`, and `ci.yml`).

## Global Invariants
- **Strict GPG domain isolation**: Verification functions create per-call `0700` keyrings importing a single key file and assert a matching primary `pub` fingerprint in `VALIDSIG`, except `verify_git_commit` also imports `keys/github.asc` (pinning its primary `pub` fingerprint) only for `https://github.com/<owner>/<repo>` repositories; `github.asc` is never referenced by `config/env`.
- **Chroot environment sanitization**: `chroot_run` and `chroot_run_criu` run `env --ignore-environment` with an explicit allowlist (`HOME`, `PATH`, `TERM`, optional `GLIBC_TUNABLES`, and validated `--env` args) so host secrets never enter target chroots.
- **Tmpfs key isolation & exclusion**: Private `SIGNING_KEY` and `SECUREBOOT_KEY` materials live only on `16m` `tmpfs` mounts (`PORTAGE_GPG_DIR`, `PORTAGE_SECUREBOOT_DIR`), are unmounted before `/btrfs.img` resume snapshots, and are excluded from `stage3` tarballs and target images. Only `build-install.sh` embeds `S3_RO_SECRET_ACCESS_KEY` in `/opt/fluffy-couscous/.env` so `bin/install.sh` can fetch `stage3` and binpkgs from the live ISO.
- **CRIU safe-point handoff**: On timeout, `wait_for_criu_safe_point` waits until unsafe binaries, critical `ebuild.sh` phases, or open file descriptors (`FDs`) to binpkgs, distfiles, or keys clear, kills GnuPG daemons, removes `S.*` Unix sockets, and runs `criu dump`; `chroot_run_criu` returns sentinel exit code `124` (checkpointed cleanly, skipping failure-log upload) so non-final hosted attempts upload `/btrfs.img` to S3 `resumes/` via `publish_resume_stage` and exit `0`, while final hosted attempts (`--no-resume-save`) and non-resumable/self-hosted runs skip snapshot upload, upload built binpkgs, clear prior snapshots when `resume_id` is set, and exit `124`.
- **Last-In, First-Out (`LIFO`) cleanup & scrubbed failure logs**: `managed_cleanup_all` (`EXIT` trap) runs failure hooks (`upload_portage_failure_logs`, collecting only allowlisted `build.log`/`emerge*.log`/host-side `.<root>.criu/*.log` files while excluding `environment*` dumps) before unmounting filesystems, closing LUKS2 mappers, and detaching loop devices in reverse order.
- **External interface contracts**:
  - **Repo signing**: all configured repositories (`gentoo-mirror`, `automatic-journey`, `guru`, `steam-overlay`, `gentoo-zh`, and `potential-memory`) must carry GPG-signed `HEAD` commits matching `keys/`.
  - **OverlayFS binpkg uploads**: New/updated archives are uploaded before the `Packages` index (preventing broken client fetches), switching to `s3_rclone sync` when OverlayFS whiteouts or opaque directories exist.
  - **Overlay sync PR gating**: `sync-overlay.sh` opens or updates a Pull Request instead of pushing `<branch>` whenever upstream changes touch `eclass/`, `metadata/`, `profiles/`, or that overlay's entries in `portage/stage3/package.unmask/overlays`.

## Global Side Effects
- Creates and cleans `build/` staging trees, ephemeral `/run/fluffy-*` GnuPG directories, loop devices, LUKS2 `/dev/mapper/root`, Btrfs/FAT32/OverlayFS/rclone FUSE mounts, and `/btrfs.img` + `/mnt/btrfs` resume images.
- Reads/writes BunnyCDN S3 (`stage3-*.tar.zst(.sig)`, `binpkgs/<profile>/`, `resumes/`, `logs/`), uploads signed release images to `storage.to` (`7d` expiry), and pushes/PRs GitHub overlay forks via `sync.yml`.
- `bin/install.sh` destructively wipes and repartitions the target `INSTALL_DRIVE`.

## System Verification
- Local entrypoint (`./lint.sh`): enforces `bash -n`, `shellcheck`, zero tabs, `<=80` columns, 4-space indentation, workflow/action YAML parsing, and runs the full offline Python and Bash test suites (`./lint.sh --lint-only` runs static checks only).
- Automated CI (`.github/workflows/ci.yml`): runs on every `pull_request` and `push` to `main` on `ubuntu-26.04` without secrets, executing `./lint.sh --lint-only` and the offline Python and Bash suites below.
- Offline Python unit suite: `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests` (shared stdlib harness helpers live in `tests/helpers.py`)
- Offline Bash suites: `./tests/test_binpkg_upload.sh` and `./tests/test_sparse_packaging.sh`
- Host prerequisites for the offline test suite: `python3`, `bash` 4+, `gpg`, `gpgconf`, `git`, `tar`, `sha256sum`, `unzip`, and GNU coreutils (`zstd` falls back to a `gzip` stub if absent; `mknod`/`sudo` fall back to a Python `os.lstat` mock and `user.overlay.opaque` xattrs; `criu` is mocked and not required).
