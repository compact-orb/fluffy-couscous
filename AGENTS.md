# AGENTS.md

Agent onboarding and guardrails for `fluffy-couscous`. Keep this file concise
(`<=160` lines); put subsystem contracts, CLI flags, and pipeline details in
the `EGM.md` blueprints.

## What This Repo Is

Catalyst-free Gentoo `stage3` builder (`bin/bootstrap.sh`, `bin/update.sh`),
OverlayFS-backed BunnyCDN S3 binary package host (`bin/build.sh`), target image
builders for UEFI live ISO / GCE / OCI / PlayStation 4
(`bin/build-{install,gce,oci,ps4}.sh`), bare-metal GPT/LUKS2/TPM2/Btrfs
installer (`bin/install.sh`), CRIU-resumable GitHub Actions pipeline
(`.github/`), and PR-gated community overlay sync (`bin/sync-overlay.sh`).

## Read-First Blueprint Map

Read [EGM.md](./EGM.md) and the relevant subsystem blueprint before reading or
editing implementation files:

- [EGM.md](./EGM.md) — system overview, architecture diagram, `config/` +
  `portage/` + `keys/`, global invariants, boundaries
- [bin/EGM.md](./bin/EGM.md) — 10 CLI entrypoints (`bootstrap`, `update`,
  `build`, `build.py`, `install`, `build-{install,gce,oci,ps4}`,
  `sync-overlay`)
- [lib/EGM.md](./lib/EGM.md) — shared runtime (`core.sh`, `common.sh` ->
  `lib/common/*.sh`; `build.sh`, `image.sh`, `cloud-image.sh`, `storageto.sh`
  -> `lib/build/*.sh`; `chroot_proc.py`, `binpkg_upperdir.py`,
  `check_overlay_allowlist.py`, `lint_checks.py`, `workaround.sh`)
- [.github/EGM.md](./.github/EGM.md) — 8 dispatch + 2 reusable + 1 CI workflow
  and composite actions (`configure-apt-retries`, `setup-tools`,
  `run-resumable-attempt`)
- [README.md](./README.md) — user setup, image import instructions
  (GCE/OCI/PS4), and secrets overview

Whenever code changes affect CLI flags, config keys, Portage masks, workflows,
or invariants, update the corresponding `EGM.md` files and
[README.md](./README.md).

## Related Repositories

Sibling checkouts may exist alongside this repo at `../<repo>`:

- **Owned provisioning, overlays & CI actions:**
  - https://github.com/compact-orb/automatic-journey
    Public personal Gentoo overlay (profiles, package masks, custom ebuilds;
    binpkgs served via an off-GitHub Cloudflare Worker at `BINPKG_REPOS`).
  - https://github.com/compact-orb/potential-memory
    Gentoo `ansible-pull` repo (`ANSIBLE_PULL_URL`, verified against
    `keys/repo.asc` by `run_verified_ansible`).
  - https://github.com/compact-orb/gentoo-mirror (`stable`) and community
    overlay forks (`compact-orb/guru`, `compact-orb/steam-overlay`,
    `compact-orb/gentoo-zh`) synced by `.github/workflows/sync.yml` and
    `bin/sync-overlay.sh`.
  - Companion runner actions: `compact-orb/optimize-runner-network`,
    `compact-orb/maximize-runner-storage`, `compact-orb/switch-runner-mirror`.
- **Upstream read-only references:**
  - https://gitweb.gentoo.org/proj/catalyst.git/
    Gentoo Catalyst (`bin/build.py` derives from `targets/stage1/build.py`,
    `GPL-2.0-or-later`; rest of repo is Unlicense).
  - https://criu.org — CRIU checkpoint/restore used by `chroot_run_criu`.
  - https://gitlab.com/rmuxnet/linux and
    https://gitlab.com/gaycorp/thebe-initramfs — PS4 kernel and initramfs
    paired with `bin/build-ps4.sh`.

## Design Philosophy & Code Style

- **One canonical way:** Prefer the smallest complete change. Avoid redundant
  fallbacks, duplicate code paths, compatibility shims, or speculative
  abstractions.
- **Bash:** `set -euo pipefail`, `IFS=$'\n\t'` (`lib/common.sh`-based scripts),
  4-space indentation, zero tabs, `<=80` columns, sorted GNU `--long` flags
  where practical, single trailing newline, `bash -n` / `shellcheck` clean
  (enforced by `./lint.sh`).
- **Python (`lib/chroot_proc.py`, `lib/binpkg_upperdir.py`,
  `lib/check_overlay_allowlist.py`, `lib/lint_checks.py`, `tests/*.py`):**
  Python 3 standard library only (`unittest`, plus `PyYAML` in
  `lib/check_overlay_allowlist.py` and `lib/lint_checks.py workflow-yaml`),
  `<=80` columns.
- **GitHub Actions YAML (`.github/`):** Never interpolate `${{ inputs.* }}`
  directly inside `run:` shell blocks; pass via `env:` and validate before
  `sudo`.
- **Portage (`portage/`):** Keep `FEATURES` sorted alphabetically (enforced by
  `tests/test_chroot_proc.py`).

## Load-Bearing Invariants ("Do Not Break")

- **GPG trust-domain isolation:** Per-call isolated keyrings with primary `pub`
  `VALIDSIG` pinning (`keys/github.asc` only on GitHub HTTPS URLs); see
  `lib/EGM.md`.
- **Chroot sanitization & verified Ansible:** `env --ignore-environment`
  allowlisting in chroots and host-side GPG-verified `ansible-pull` bind-mount;
  see `lib/EGM.md`.
- **Tmpfs key isolation & scrubbed logs:** `SIGNING_KEY`/`SECUREBOOT_KEY` stay
  on `16m` `tmpfs` and out of snapshots/images (only `build-install.sh` embeds
  `S3_RO_SECRET_ACCESS_KEY`); failure logs upload only allowlisted files to S3
  `logs/`, never `storage.to`; see `lib/EGM.md` and `bin/EGM.md`.
- **Workflow, network & atom safety:** Pre-`sudo` `list_profiles` /
  `validate_package_atoms` checks, inline `RCLONE_S3_*` env vars, HTTPS-only
  seed fetches, and SHA-256-pinned `setup-tools`; see `.github/EGM.md` and
  `lib/EGM.md`.
- **CRIU, OverlayFS binpkgs & LIFO teardown:** CRIU safe-point waits and exit
  `124`; binpkg archives upload before `Packages`, `delta_delete` handles
  whiteouts/opaque dirs with `s3_rclone sync` fallback only; `unshare` +
  `managed_*` LIFO teardown; see `lib/EGM.md` and `bin/EGM.md`.
- **Default-deny community overlays:** Keep
  `*/*::{guru,steam-overlay,gentoo-zh}` masked in
  `portage/stage{1,3}/package.mask/overlays` and explicitly unmasked only in
  `portage/stage3/package.unmask/overlays` (symlinked into
  `portage/install/package.{mask,unmask}/overlays` and coupled to
  `bin/sync-overlay.sh`); see `EGM.md`.

## Verification

- Run lint checks and the full offline mocked test suite from the repo root via
  `./lint.sh` (runs `tests/run_tests.py` in parallel), or run individual suites
  with `PYTHONDONTWRITEBYTECODE=1` to avoid untracked `__pycache__/`:
  ```bash
  ./lint.sh
  PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py
  PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
  ./tests/test_binpkg_upload.sh
  ./tests/test_sparse_packaging.sh
  ```
- Do not run live builds/installers or mutate production S3, `storage.to`, or
  GitHub forks from agent sessions; rely on the offline test suite unless
  explicitly asked.

## Change Checklist

1. Sync affected `EGM.md` files and [README.md](./README.md) (keep `AGENTS.md`
   concise `<=160` lines).
2. Pass the offline Python and Bash suites and keep `.env`, `build/`, and
   `__pycache__/` out of git.
3. Update hardcoded test registries when adding target workflows
   (`TARGET_WORKFLOWS` in `tests/test_workflow_profile_validation.py`,
   `EXPECTED_WORKFLOWS` and `IMAGE_WORKFLOWS` in
   `tests/test_workflow_security.py`), community overlays/unmasks
   (`COMMUNITY_OVERLAYS`, `EXPECTED_UNMASKED`, `atom_re` in
   `tests/test_overlay_masking_and_sync.py`), or default pinned tool versions
   (`tests/test_setup_tools.py`).
4. Check `automatic-journey` and `potential-memory` parity when changing
   profiles, package sets, or target image setup.
5. Commit with Conventional Commits (`feat:`, `fix:`, `docs:`, `refactor:`,
   `test:`, `chore:`).
