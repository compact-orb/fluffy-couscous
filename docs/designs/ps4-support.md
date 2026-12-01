# PlayStation 4 / PS4 Pro Support (Profile, Patches and Rootfs Tarball)

*   **Author:** compact-orb
*   **Status:** Proposed
*   **Date:** 2026-12-01

--------------------------------------------------------------------------------

## Overview

This repository builds Gentoo binary packages for a fixed set of `config/profiles` rows, publishes a
`stage3` seed per row, and ships two image builders: `bin/build-gce.sh` for a cloud image and
`bin/build-install.sh` for a live installer ISO. Every row so far targets a machine this project also
boots with its own kernel, its own UEFI Secure Boot chain and its own firmware packages.

The PlayStation 4 and PS4 Pro are a different kind of target. They run an AMD Jaguar CPU (`btver2`) with
an AMD Liverpool (base) or Gladius (Pro) GPU, they cannot boot without a community kernel that is not in
mainline Linux, and their GPU firmware is not in `linux-firmware`. The existing third-party installer for
these consoles consumes exactly one artifact: an `xz`-compressed rootfs tarball named `distro.tar.xz`. So
this design adds a third image builder that produces that tarball, one profile tuned for the console, and
the minimum upstream patch work needed to make the GPU work.

The kernel and initramfs stay outside this project. They come prebuilt from the tutorial the author
already uses, `dionkill.github.io/ps4-linux-tutorial`.

Terms used throughout: a **row** is a line in `config/profiles` mapping a profile to package sets; a **set** is a file under `config/packages/`; a **mixin** is an `arch/.../make.defaults` appended to a parent chain; **Liverpool** and **Gladius** are the PS4 and PS4 Pro GPU ASICs. "The brief" refers to `concepts_brief-ps4.md`.

The kernel is the tutorial's prebuilt 7.3.4 `bzImage` (21,390,336 bytes) with its matching `initramfs.cpio.gz`; the installer unpacks `distro.tar.xz` at `/user/system/boot/` and expects an ext4/btrfs root labelled `psxitarch`. The installer requires no `/boot`, `/etc/kernel`, `/etc/portage`, `/var/db/repos` or `/lib/firmware` content in the archive and no `/lib/modules` (the initramfs supplies them).

## The Problem

1. **No profile can describe this machine.** `profiles/arch/amd64/x86-64-v3` sets `-march=x86-64-v3`,
   which requires AVX2. Jaguar has no AVX2, so the first AVX instruction fetched from a `v3` binary
   would fault. `goldmont-plus` is Intel-only. Nothing in the tree targets `btver2` under a CPU that
   genuinely lacks SSE4a (the CI runners are Intel and do not have it).
2. **`common` cannot be subtracted from.** `resolve_profile_packages` concatenates the sets a row lists,
   and `features/optimize` turns on `dist-kernel modules-sign secureboot tpm` for everyone. A console row
   that lists `common` inherits `sys-kernel/gentoo-kernel`, `sys-kernel/installkernel`, `sys-boot/shim`,
   `sys-boot/mokutil`, `sys-boot/plymouth`, `sys-firmware/sof-firmware`, `sys-apps/fwupd` and
   `net-vpn/amneziawg-modules`. The kernel atoms cannot build or boot here at all, and the image strips
   `/boot` anyway. Dropping `common` from the console row is not an option either: it carries the GNOME
   desktop the console is meant to run.
3. **The GPU driver does not exist upstream.** Mesa needs `liverpool`/`gladius` device ids and the
   vertex-fetch workaround; `libdrm` needs the ASIC name table entries; `xf86-video-amdgpu` needs its
   cursor fix. Upstream Gentoo's stable `mesa-26.1.8`, `libdrm-2.4.134` and
   `xf86-video-amdgpu-25.0.0-r1` have none of it, and the community patches were written against
   `mesa-26.0.8`: five hunks already fail to apply.
4. **The patch hook silently skips profile patches.** `_apply_profile_patches` in
   `features/optimize/profile.bashrc` derives its directory from `${BASH_SOURCE[0]}`, so it only ever
   looks inside the optimize feature. Patches placed in a leaf profile are never applied, and `eapply` is
   called without `|| die`. The failure mode is not a broken build; it is a published tarball containing
   stock Mesa, which on this hardware means a black screen.
5. **The pipeline cannot emit the artifact.** `publish_stage_archive` fixes the filename to
   `.tar.zst` and `tar_create` fixes the compressor to zstd; `bin/build.sh` passes an empty
   `publish_stage` and publishes no archive at all. Neither existing image builder can be pointed at a
   rootfs tarball.

## Goals

*   **G1 — A working console profile.** `config/profiles` gains
  `automatic-journey:amd64/ps4/gnome common`, resolving to a profile at
  `profiles/amd64/ps4/gnome/` with a flags/CPU mixin at `profiles/arch/amd64/ps4/`. `emerge --info` in
  that profile reports `-march=btver2`, no `sse4a` in `CPU_FLAGS_X86`, `GOAMD64=v2`,
  `VIDEO_CARDS="amdgpu radeonsi"`, and `USE` without `dist-kernel modules-sign secureboot tpm`.
*   **G2 — The consoles' GPU driver actually builds.** Mesa, `libdrm` and `xf86-video-amdgpu` carry the
  ported PS4 patches for 64- and 32-bit, the patches apply to the stable versions in the tree, and a
  failed patch stops the build instead of shipping stock Mesa.
*   **G3 — `common` stops meaning "UEFI host".** A new `config/packages/uefi` set holds the eleven atoms
  that only make sense with this project's own kernel and boot chain. Both existing rows list `common
  uefi`; the console row lists `common` alone, and the two existing rows still resolve to
  byte-identical atom sets before and after the split.
*   **G4 — One command produces the installer's artifact.** `bin/build-ps4.sh` takes a profile row and
  writes `distro.tar.xz`: a rootfs with no `/boot` content, no kernel, no initramfs, no firmware and no
  bootloader. The same script signs it and uploads it with the pipeline's `upload_to_storageto` helper,
  and `.github/workflows/build-ps4.yml` runs it from a workflow dispatch. The tree carries a root account
  and nothing else: no `IMAGE_USER`, no autologin account, and an empty root password so the console's
  terminal lets the author in. First boot is a manual step: log in as root, create the account, add it to
  `wheel`, then lock root. The image is insecure until that last step, and the documentation has to say
  so.
*   **G5 — Accepted on hardware.** On both a PS4 and a PS4 Pro: the console boots the community kernel,
  `dmesg | grep -i amdgpu` shows the Liverpool or Gladius device initialising, `glxinfo -B` reports a
  hardware renderer with the patched driver, and `/usr/lib32/dri/radeonsi_dri.so` exists.

## Non-Goals

*   Building, configuring, signing or shipping a kernel or initramfs. The tutorial's prebuilt 7.3.4
  kernel stays the boot path; this project builds userspace only.
*   A PS4-specific installer, or changes to the third-party installer. The existing one stays the entry
  point and its `distro.tar.xz` contract is taken as fixed.
*   A separate PS4 Pro profile. Pro shares the CPU and differs in GPU ASIC id and raster configuration,
  which the Mesa patch already distinguishes per family.
*   A generic `btver2` or `arch/amd64/btver2` profile for non-console Jaguar machines. The console needs
  its own package-set and patch behaviour, so the profile is named for the device.
*   Shipping GPU or Wi-Fi firmware in the artifact. The recommended kernel already embeds the blobs the
  display needs; redistribution of Sony-sourced blobs is out of scope either way.
*   `~amd64` keywords anywhere *new*. This profile adds no `package.accept_keywords`; the `features/optimize` set's existing accept_keywords are inherited unchanged and are not extended. Stable versions are patched instead.
*   Anything in `bin/install.sh`, `get_efi_arch` or `potential-memory` for the console. They stay
  UEFI-only and unreachable on this path.
*   Upstreaming the patches, or supporting more than one console user.

## Open Questions

*   **What does `abi_x86_32` cost for Mesa's LLVM dependency?** `arch/amd64/common/package.use` already
    sets `abi_x86_32` for Mesa and `libdrm`, but the 32-bit build may drag `REQUIRED_USE` constraints in
    on LLVM and friends. Unmeasured; it is answered by building the three driver packages 64- and
    32-bit before any full run.
*   **Does the booted system need `/lib/modules` from the archive?** The design assumes not: the
    installer's initramfs already unpacks the console's modules and extra firmware, and the recommended
    kernel embeds the GPU blobs. Resolved by checking `modprobe amdgpu` and `lsmod` on the first boot; if
    modules are missing the fix is a documented manual copy onto the author's console, not a change to
    the artifact.

--------------------------------------------------------------------------------

## Critical User Journeys (CUJs)

### CUJ 1: Build and publish the rootfs on a cloud runner

*   **Given**: the `amd64/ps4/gnome` row in `config/profiles` is active, its `stage3` seed and binpkgs are
    published in the S3 bucket, with `STORAGETO_KEY`, `SIGNING_KEY`, `S3_SECRET_ACCESS_KEY` and
    `S3_RO_SECRET_ACCESS_KEY` set as workflow secrets, the GPG signing key imported, and `storageto`,
    `rclone` and the build host tooling installed.
*   **When**: the author runs the `Build PS4` workflow with `profile=automatic-journey:amd64/ps4/gnome`.
*   **Then**: the job finishes green and its log prints storage.to links for `distro.tar.xz` and
    `distro.tar.xz.sig`.     The archive contains no `/boot`, `/etc/kernel`, `/etc/portage`, `/var/db/repos` or `/lib/firmware`
    content.

### CUJ 2: Install on the console and get a working desktop

*   **Given**: a PS4 or PS4 Pro with the tutorial's kernel and initramfs on it, a downloaded
    `distro.tar.xz` copied to `/user/system/boot/distro.tar.xz`, and the installer's
    `install-linux-int.sh`.
*   **When**: the author runs the installer, chooses ext4, and boots the console.
*   **Then**: the console reaches a login prompt; `root` with no password logs in; `dmesg | grep -i amdgpu`
    names the Liverpool or Gladius device and no firmware request fails; `glxinfo -B` reports a hardware
    renderer rather than `llvmpipe`; `/usr/lib32/dri/radeonsi_dri.so` exists and is a valid ELF32.

### CUJ 3: First-boot hardening

*   **Given**: the freshly installed system, logged in as root.
*   **When**: the author creates an account, adds it to `wheel`, and locks root's password.
*   **Then**: the new account can use privilege escalation, can log in from GNOME's greeter, and root no
    longer accepts a login.

### CUJ 4: Rebuilding without a new seed

*   **Given**: the row is active and its stage3 exists.
*   **When**: `bin/update.sh` or `bin/build.sh` runs for the profile, then `bin/build-ps4.sh` runs again.
*   **Then**: the new tarball is produced from existing binpkgs plus whatever changed, and nothing in the
    existing `goldmont-plus` or `x86-64-v3` namespaces moves.

--------------------------------------------------------------------------------

## Technical Plan (Architecture)

Five workstreams, in dependency order. Each one is independently reviewable; only the last one needs the
console.

```text
 config/packages/            automatic-journey profiles/        fluffy-couscous
 +--------------+            +--------------------------+      +--------------------+
 | common       |            | amd64/ps4/gnome (leaf)   |      | bin/build-ps4.sh   |
 | uefi  <- new |            |   parent chain:          |      |  stage3 + emerge   |
 | amd64        |            |       arch/amd64/ps4     |      |  -> distro.tar.xz  |
 | x86-64-v3    |<-----------|       features/optimize  |<-----|  -> sign -> storage.to     |
 | goldmont-plus|  atoms     |       arch/amd64/common  |      +--------------------+
    | pre          |            |   patches/ps4/...        |                ^
 +--------------+            +--------------------------+                |
        ^                              ^                     .github/workflows/
        |                              |                        build-ps4.yml
        +--- profile row in config/profiles ----------------------------+
```

### Workstream A: split `uefi` out of `common`

One file created, two touched. No change to any atom's version, USE flag or keyword.

A new `config/packages/uefi` holds exactly the atoms that need this project's own kernel, UEFI boot chain
or a TPM:

| Atom | Why it moves |
| :--- | :--- |
| `sys-kernel/gentoo-kernel` | The console boots a community kernel; this one targets hardware the console does not have. |
| `sys-kernel/installkernel` | Installs kernels into `/boot`, which the artifact does not carry. |
| `sys-kernel/linux-firmware` | The recommended kernel embeds the blobs it needs; the rest is dead weight in a tarball. |
| `sys-boot/shim`, `sys-boot/mokutil` | Secure Boot is a UEFI concept and is switched off in this profile. |
| `sys-boot/plymouth` | Boot splash for a boot chain this project does not own. |
| `sys-firmware/sof-firmware` | Intel audio firmware. |
| `sys-apps/fwupd` | Needs an ESRT/UEFI capsule interface. |
| `app-crypt/tpm2-tools` | No TPM on the console. |
| `app-admin/eclean-kernel` | Nothing to clean without kernel packages. |
| `net-vpn/amneziawg-modules` | Out-of-tree module; cannot build against a kernel this repo does not configure. |

`config/packages/common` keeps everything else, including `virt-manager`, `virtiofsd`, `cloud-init`,
`heimdall`, Android tooling, CUPS and `flatpak`. Those still build and still run; splitting them out would
only shorten a build the author runs rarely, and would force a per-atom judgement with nothing to base it
on.

`config/profiles` changes: both existing rows append `uefi` next to `common`; the new row lists `common`
only.

`config/packages/amd64` is not touched. The console row does not list it, so `intel-microcode` and
`steam-launcher` never enter the tarball, while `arch/amd64/common/package.use` still supplies the
`abi_x86_32` flags that 32-bit Mesa needs.

A separate commit after the split verification adds `x11-apps/mesa-progs` to `config/packages/common` so
`glxinfo` exists on the image for hardware acceptance (CUJ 2); keeping it out of the pure-move commit is
what lets Workstream A's byte-identical check pass. It is a small debugging tool and is harmless on the
other profiles.

### Workstream B: the profile

Four new files in the `automatic-journey` repository, all in one pull request.

1. `profiles/amd64/ps4/gnome/eapi` -- `8`, matching every other leaf profile.
2. `profiles/amd64/ps4/gnome/parent` -- the chain, in order:
   `gentoo:default/linux/amd64/23.0/llvm`, `../../../features/llvm-libstdc++`,
   `gentoo:features/hardened/amd64`, `../../../targets/gnome`, `../../../arch/amd64/common`,
   `../../../features/optimize`, `../../../arch/amd64/ps4`. Same order as `amd64/x86-64-v3/gnome`, so the
   only difference is the last line.
3. `profiles/arch/amd64/ps4/eapi` -- `8`.
4. `profiles/arch/amd64/ps4/make.defaults` -- the device mixin, appended the way
   `arch/amd64/goldmont-plus/make.defaults` appends, never written flat:

   | Variable | Value | Reason |
   | :--- | :--- | :--- |
   | `CFLAGS`, `CXXFLAGS`, `FFLAGS`, `FCFLAGS` | `CFLAGS="${CFLAGS} -march=btver2 -mno-sse4a"` (and the same for the others) | Jaguar. Appending keeps `features/optimize`'s `-O3`, Polly, `-flto=thin` and section flags; Portage `make.defaults` uses assignment, not `+=`. |
   | `RUSTFLAGS` | `RUSTFLAGS="${RUSTFLAGS} --codegen target-cpu=btver2"` | The optimize feature uses `--codegen`, so the mixin matches its form. |
   | `GOAMD64` | `v2` | `v3` requires AVX2. |
   | `CPU_FLAGS_X86` | `aes mmx mmxext pclmul popcnt sse sse2 sse3 sse4_1 sse4_2 ssse3` | Goldmont-plus list minus `sha` and `rdrand` (Jaguar has neither SHA extensions nor RDRAND); keeps `-mno-sse4a` and the flag list from contradicting each other. |
   | `VIDEO_CARDS` | `-* amdgpu radeonsi` | `radeonsi` builds the driver, `amdgpu` builds `libdrm_amdgpu`, which Mesa links. |
   | `USE` | `-dist-kernel -modules-sign -secureboot -tpm` | Turns off what `features/optimize` turns on for hosts. |
   | `PROFILE_PATCH_NAMESPACE` | `ps4` | See workstream C. |

`profiles/profiles.desc` gains `amd64 amd64/ps4/gnome exp`, like the arm64 row already there.

The `automatic-journey` repository requires GPG-signed commits (`config/env` marks it `no-verify`-free),
so the profile commit must be signed with a key listed in `keys/repo.asc` before merging; otherwise
`mount_repos` fails on every build script.

`config/profiles` gains `automatic-journey:amd64/ps4/gnome common`, added **commented**, below the existing
   commented arm64 row, with the same indentation. Uncommenting is the last step of the rollout, because the
   row is what makes `resolve_profile_packages` work and a `stage3` has to exist first, and because an
   uncommented row makes `list_profiles` launch a matrix job that fails in `fetch_project_stage`.

Deliberately absent: no `package.use` in the mixin, no `package.accept_keywords`, no `package.mask`.
Nothing in this profile may pull a *new* keyword change; the `features/optimize` set's existing
accept_keywords are inherited unchanged. `arch/amd64/common/package.use` already covers `abi_x86_32`.

### Workstream C: patches that actually apply

The existing hook is fixed in `profiles/features/optimize/profile.bashrc`:

*   `_apply_profile_patches` adds one more candidate directory in addition to the shared ones:
    `patches/${PROFILE_PATCH_NAMESPACE}/${CATEGORY}/${PN}` and its `P`/`PF` variants, guarded by a
    non-empty namespace check.
*   `eapply "${p}"` becomes `eapply "${p}" || die "Failed to apply profile patch ${p}"`, so a port that
    drifts against a future Mesa release stops the build instead of shipping stock Mesa.
*   Everything else in the file stays as it is: one definition of `post_src_prepare`, the glibc,
    libapparmor and mutter patches untouched, kernel-config snippets untouched.

The namespace is a single word, not a path. A path would have to name the chroot's repository layout
(`/var/db/repos/automatic-journey/...`) inside `make.defaults`, which is a hardcoded layout assumption; a
namespace is resolved relative to the hook file that already exists and already owns the shared patches.
This is narrower than the brief's "patch-directory list", chosen because Portage does not hand the ebuild
environment the location of the profile that is active.

Patch files, four of them, under `profiles/features/optimize/patches/ps4/`:

| File | Package | State today | Work |
| :--- | :--- | :--- | :--- |
| `ps4-mesa.patch` | `media-libs/mesa` | 5 of 7 hunks apply | Port 2: the `ac_gpu_info.c` `switch (family)` block and the `clc_helpers.cpp` LLVM API call. |
| `ps4-vertex-fetch.patch` | `media-libs/mesa` | 3 of 6 hunks apply | Port 3: `ac_gpu_info.c`, the `ac_gpu_info.h` bitfield reorder, and `aco_ir.cpp`'s `compiler_info` rename. |
| `libdrm.patch` | `x11-libs/libdrm` | 0 of 1 | Reproduce the ASIC name table entry against 2.4.134's moved `6FDF` block. |
| `xf86-video-amdgpu.patch` | `x11-drivers/xf86-video-amdgpu` | applies with offset -5 | Regenerate against 25.0.0-r1 so the offset is gone. |

Patch sources (now hardcoded in the overlay at
`profiles/features/optimize/patches/ps4/<category>/<pn>/`, copied from DionKill/ps4-video-archlinux):

| File | Source path | Source commit |
| :--- | :--- | :--- |
| `ps4-mesa.patch` | `mesa-ps4/ps4-mesa.patch` | `051e0e5e0e4cf53a3806d7fb5c57e43111a1fbf4` |
| `ps4-vertex-fetch.patch` | `mesa-ps4/ps4-vertex-fetch.patch` | `051e0e5e0e4cf53a3806d7fb5c57e43111a1fbf4` |
| `libdrm.patch` | `libdrm-ps4/ps4-libdrm.patch` | `051e0e5e0e4cf53a3806d7fb5c57e43111a1fbf4` |
| `xf86-video-amdgpu.patch` | `xf86-video-amdgpu-ps4/ps4-xf86-video-amdgpu.patch` | `051e0e5e0e4cf53a3806d7fb5c57e43111a1fbf4` |

Source versions: mesa 26.0.8, libdrm 2.4.131 (DionKill's tree; the Gentoo-stable target is 2.4.134),
xf86-video-amdgpu 25.0.0. Porting rules unchanged: port only moved context, never bump to `~amd64`.

Porting rules: keep the PS4-specific behaviour identical to the community set, port only what the diff
context moved, and never bump a package to a `~amd64` version to make a patch fit. If a hunk's upstream
code has genuinely changed meaning (the `aco_ir.cpp` `compiler_info` rename), the port is a rename, not a
rewrite.

### Workstream D: `bin/build-ps4.sh`

A third image script next to `build-gce.sh` and `build-install.sh`, modelled on the latter. Same sourcing,
`cli_define_option PROFILE`, `check_root`, `check_required_commands` opening. Steps:

1. Required commands: `awk chmod date dirname realpath sed tar xz` -- no `mkfs.fat`, `mksquashfs` or
   `xorriso`, because nothing here is bootable.
2. `STAGE_DIR=${BUILD_DIR}/stage`, output `${BUILD_DIR}/distro.tar.xz` and `.sig`.
3. `fetch_project_stage` with type `stage3`, which resolves to `stage3-amd64-ps4-gnome.tar.zst` -- the
   profile-derived name, so no new logic.
4. `configure_portage "${STAGE_DIR}" "${PROFILE}" install`, reusing the existing `portage/install`
   settings (`CONFIG_PROTECT=-*`, `--package-moves=n`, no pause/beep).
5. `mount_repos`, then `mount_binary_packages`, which mounts `binpkgs/amd64/ps4/gnome` by deriving the
   name from the profile.
6. Empty `/etc/machine-id`.
7. Inside the chroot, in one call: `emerge --jobs=$(nproc)` over a minimal `install_packages`
   list (ansible, sudo, nano, git, networkmanager, apparmor, zram, btrfs-progs, dosfstools, audit),
   then `emerge --depclean`, then `passwd --delete root`, then enable `NetworkManager`,
   `NetworkManager-wait-online` and `systemd-resolved`, disable `systemd-networkd` and
   `systemd-networkd-wait-online`, then run `ansible-pull --url="${ANSIBLE_PULL_URL}"` for the base
   configuration, then `/usr/lib/systemd/systemd-update-done`. Pass `--buildpkg=n --usepkgonly`
   explicitly (as `bin/build-install.sh` does) so the run does not depend on `EMERGE_DEFAULT_OPTS` from
   `features/optimize/make.defaults`. Run `systemctl preset-all` before the
   enable/disable lines so `gdm.service` is enabled. `--usepkgonly` makes a missing binpkg fail at that
   atom instead of silently building from source for hours.
8. `finalize_target_portage`, `unmount_binary_packages`. Then remove machine-specific
   identifiers (machine-id, hostname, dbus machine-id, ssh host keys, root/.ansible) and point
   `/etc/resolv.conf` at the systemd-resolved stub, as `build-gce.sh` does.
9. Strip what the artifact must not carry: `./boot/*`, `./etc/kernel`, `./etc/dracut.conf.d`,
   `./etc/portage`, `./var/db/repos`, `./var/tmp/*`, `./var/cache/*`, `./var/log/*`,
   `./var/lib/systemd/catalog/database`, `./lib/firmware/*`, `./usr/lib/firmware/*`, `./tmp/*`, `./root/*`,
   and the Portage GPG and Secure Boot key directories.
10. Archive: `tar_create` in `lib/common.sh` honours `TAR_COMPRESS_PROGRAM` when set (default
    `zstd --long=31 --threads=0 -9`), passed to `tar` via `--use-compress-program`. `bin/build-ps4.sh`
    sets `TAR_COMPRESS_PROGRAM='xz --threads=0 -9'` before calling it. `publish_stage_archive` is
    unchanged and never sets it, so its zstd default still applies. Everything else it does --
    `--directory`, `--numeric-owner`, `--preserve-permissions`, `--xattrs-include="*.*"`, pass-through of
    extra tar arguments -- is what a rootfs tarball needs. The `.` root and the exclude list described in
    step 9 are passed as usual. Choosing the compressor from the archive's extension instead was
    rejected: zstd's `--long=31` has no xz equivalent, so the options still have to be named explicitly,
    and a filename rule would hide which ones are in play.
11. `sign_file`, then `upload_to_storageto` for the archive and the signature. The link expires after
    seven days, which is accepted: rebuilding the tarball takes a few tens of minutes (unmeasured; the
    author's estimate). S3 is still used
    for reading `stage3` and for the binpkg mount; it is not the artifact host. Remove `${STAGE_DIR}`
    and the uploaded `distro.tar.xz` / `.sig` afterwards, as `build-install.sh` does.

The script duplicates the stage3 / Portage / mount / chroot / cleanup sequence from `build-install.sh` on
purpose. A shared helper is a refactor of two scripts that currently work, and it would be reviewed on
its own, not inside this change.

### Workstream E: the workflow

`.github/workflows/build-ps4.yml`, a copy of `build-install.yml` with three differences:

*   Job name and script are `Build PS4` / `bin/build-ps4.sh`.
*   `runs-on: ubuntu-26.04` unconditionally: the build is `amd64`, and a `btver2` target runs on the
    runner's own ISA without emulation.
*   `workflow_dispatch` input `profile` defaults to `automatic-journey:amd64/ps4/gnome`; the host
    dependency step copies the `apt install` step from `build-install.yml` (`criu xorriso`) with `xorriso`
    dropped; `rclone`, `storageto` and the remaining tooling come from `./.github/actions/setup-tools`, plus
    the carriage-return workaround and the `/run/user/0` mkdir.

    `STORAGETO_KEY` stays in `SUDO_PRESERVE_ENV` because the tarball goes to storage.to. It must be set:
    without it, `upload_to_storageto` falls back to an anonymous upload that still expires in seven days
    but is not attributable. So do `SIGNING_KEY`,
`S3_SECRET_ACCESS_KEY` and `S3_RO_SECRET_ACCESS_KEY`, which the stage fetch and the binpkg mount still
need.

### Rollout order

1. Workstream A alone, verified by the atom-set diff. It changes both working rows, so it lands first and
   independently.
2. Workstreams B and C with the patches, still with the console row commented out. `bootstrap.sh` does
   not read `config/profiles`; it takes the profile explicitly, so it works while the row is commented.
3. `sudo bin/bootstrap.sh --arch amd64 --name stage3-amd64-systemd --profile automatic-journey:amd64/ps4/gnome --workaround`
   to publish `stage3-amd64-ps4-gnome`. The row stays commented until the stage3 exists, as Decision 12
   requires.
4. Three-package evidence run first, before any full build: `sudo ./bin/build.sh --profile automatic-journey:amd64/ps4/gnome --jobs --packages "media-libs/mesa x11-libs/libdrm x11-drivers/xf86-video-amdgpu" --usepkg-exclude="media-libs/mesa x11-libs/libdrm x11-drivers/xf86-video-amdgpu"`,
   for both ABIs, to read the patch log.
5. Uncomment the row in `config/profiles` (safe now that `stage3-amd64-ps4-gnome` exists), then the full
   binpkg build: `sudo bin/build.sh --profile automatic-journey:amd64/ps4/gnome --jobs` to fill
   `binpkgs/amd64/ps4/gnome`. `bin/update.sh` is only for refreshing `@system`.
6. Add `bin/build-ps4.sh` and the workflow, run it, publish `distro.tar.xz`.
7. Hardware acceptance (CUJ 2 and CUJ 3).

Rollback at any stage is a revert of the profile commit plus purging `binpkgs/amd64/ps4/gnome` and the
`stage3` object; nothing shared is overwritten.

--------------------------------------------------------------------------------

## Alternatives Considered

### Alternative A: Build our own PS4 kernel

*   **Pros**: One artifact instead of two, no dependence on a third party's release cadence, and the
    modules would certainly match the kernel that boots.
*   **Cons**: The PS4 trees (`codedwrench` → `feeRnt` → `rmuxnet`'s Strawberry builds) carry MTS Ethernet,
    Aeolia/Belize LED and fan hwmon, the Panasonic MN864729 HDMI bridge, PCIe ASPM and clock tuning, and
    the GPU firmware names. Porting and maintaining that is a second project with its own hardware test
    loop, and the firmware has to be fetched into `CONFIG_EXTRA_FIRMWARE` before the kernel will compile.
*   **Reason for Rejection**: Rejected by author: the recommended prebuilt kernel is already optimized and
    working, and porting the console kernel is out of scope for a userspace repository.

### Alternative B: A separate PS4 Pro profile

*   **Pros**: Pro-only tuning, such as raster configuration and clock behaviour, gets its own home.
*   **Cons**: A second `config/profiles` row, a second `stage3` seed, a second binpkg namespace and a
    second full world rebuild, all for a machine that differs from the base console only in GPU ASIC id
    and raster setup.
*   **Reason for Rejection**: Rejected by author: the consoles share a CPU, and the Mesa patch already
    distinguishes Liverpool from Gladius per family, so one profile covers both.

### Alternative C: Publish a disk image instead of a tarball

*   **Pros**: Partitioning, a filesystem label and boot files could be laid out once, exactly as
    `build-gce.sh` does it.
*   **Cons**: The console's installer does not consume disk images; it unpacks a rootfs tarball at
    `/user/system/boot/distro.tar.xz` with `install-linux-int.sh` and formats the target itself. A disk
    image would require replacing that installer.
*   **Reason for Rejection**: Rejected by author: build for the installer that exists rather than writing
    a second one.

### Alternative D: Accept `~amd64` Mesa so the made-for-26.0.8 patches fit

*   **Pros**: The community patch set would apply as published, with no porting work for Mesa.
*   **Cons**: Accepting a testing keyword in one profile means the binpkg namespace carries unstable
    versions the rest of the pipeline never sees, and every future Mesa bump drags more of the tree
    along. The patches also fail for reasons unrelated to being one release behind: `clc_helpers.cpp`
    fails on an LLVM API change, and `ac_gpu_info.c` on a `switch (family)` that upstream rewrote as
    `||` comparisons. Neither is fixed by moving back one minor version.
*   **Reason for Rejection**: Rejected: not needed. Gentoo stable already carries `mesa-26.1.8`, and the
    five failing hunks are mechanical to port.

### Alternative E: Name the profile `arch/amd64/btver2`

*   **Pros**: The name states the ISA, and any other Jaguar machine could use it unchanged.
*   **Cons**: The console does not need a CPU profile, it needs a device profile: package-set exclusions,
    `VIDEO_CARDS`, `USE` overrides and patches that mean nothing on a Jaguar laptop. A generic profile
    would either carry PS4 behaviour for everybody or grow a device flag, which is the same thing under
    a different name. `get_profile_arch` also takes `${repo_profile%%/*}`, so an `arch/...` row resolves to
    the architecture `arch` and bootstrap fails.
*   **Reason for Rejection**: Rejected: the btver2 ISA does not capture the device, and the name breaks
    a pipeline assumption.

### Alternative F: Use only the `modesetting` DDX, skip the patched `xf86-video-amdgpu`

*   **Pros**: One patch fewer, one less package to port on every version bump.
*   **Cons**: The cursor fix in that patch is the only part of the community set verified to apply
    cleanly today, and dropping it means debugging an untested cursor path on hardware the author
    cannot iterate on quickly, alongside everything else that is new on day one.
*   **Reason for Rejection**: Not chosen: day one should minimise unknowns, so the working patch ships and
    can be dropped later if modesetting proves sufficient.

### Alternative G: Assume the patches apply across Mesa versions

*   **Pros**: No porting work, no per-version patch maintenance in the repository.
*   **Cons**: Measured against `mesa-26.1.8`: `ps4-mesa.patch` fails 2 of 7 hunks and
    `ps4-vertex-fetch.patch` fails 3 of 6. A hook that does not die on failure would publish a tarball
    containing stock Mesa.
*   **Reason for Rejection**: Rejected by measurement, not opinion.

### Alternative H: Copy or symlink `features/optimize/profile.bashrc` into the PS4 profile

*   **Pros**: The leaf profile appears self-contained, and a reader finds its patches next to it.
*   **Cons**: A copy defines `post_src_prepare` twice, and the leaf definition silently drops the glibc,
    libapparmor and mutter patches the optimize feature applies. A symlink avoids the duplicate but only
    works if Portage sources exactly one `profile.bashrc` and resolves the path it was given rather than
    the link target, which makes the console profile depend on another feature's internals with nothing
    in the repository saying so.
*   **Reason for Rejection**: Rejected: one shared function plus a profile namespace does the same job
    with one definition to reason about.

### Alternative I: Give the PS4 row an exclusion list

*   **Pros**: `common` would not change, so the two working rows would not be touched at all.
*   **Cons**: Sets are purely additive. `resolve_profile_packages` concatenates the files a row lists and
    nothing can subtract; adding a per-row exclusion mechanism means a new parser path, a new file
    format and a new failure mode in the one function every build depends on.
*   **Reason for Rejection**: Rejected: moving eleven atoms to a set that both existing rows also list is
    smaller, and verifiable by diffing resolved atom sets.

### Alternative J: Also split a `workstation` set

*   **Pros**: A shorter PS4 package build and a smaller tarball, once `virt-manager`, `cloud-init`,
    Android tooling, CUPS and `flatpak` are out.
*   **Cons**: Every remaining atom would need a common-versus-workstation decision with no second class of
    profile to justify it, and the savings only matter if PS4 build time or tarball size becomes a
    problem.
*   **Reason for Rejection**: Rejected by author: every profile is a workstation for now, so the boundary
    would be invented rather than observed.

### Alternative K: Set `PROFILE_PATCH_DIRS` to patch paths in `make.defaults`

*   **Pros**: The patches could sit next to the profile that uses them, and the mechanism is named for
    exactly what it holds.
*   **Cons**: `make.defaults` cannot express "this profile's own directory". A path there has to name the
    chroot's repository layout, and Portage does not export the active profile's location to the ebuild
    environment, so the only workable value is a hardcoded `/var/db/repos/...` path that breaks wherever
    the repository lives elsewhere.
*   **Reason for Rejection**: Rejected in favour of a single-word `PROFILE_PATCH_NAMESPACE` resolved
    relative to the hook that already owns the shared patches.

### Alternative L: Publish the tarball to the S3 bucket

*   **Pros**: Durable: the object stays until it is deleted, and the bucket already hosts `stage3`
    archives and binpkgs, so the credentials and the destination are familiar.
*   **Cons**: The artifact lives beside the packages the pipeline needs to function, and a durable copy of
    a one-off console rootfs has no reader once the console is installed.
*   **Reason for Rejection**: Rejected by author: a seven-day download is enough, because rebuilding the
    tarball takes a few tens of minutes (unmeasured; the author's estimate); `upload_to_storageto` already uploads in the other
    image scripts, and `sign_file` is the separate step that signs; so the shorter path is also the smaller change.

--------------------------------------------------------------------------------

## Non-Functional Requirements

*   **Security.** The image ships root with an empty password by design, so until the author's first-boot
    sequence completes, anyone at the console is root. No network service is exposed before that: `sshd`
    is not enabled and `NetworkManager` comes up without a remote-shell daemon. The documentation states
    the exposure in the same place it states the install steps.
*   **No redistribution of vendor firmware.** The artifact carries no `/lib/firmware` content and no
    kernel. Nothing in the build downloads Sony blobs.
*   **Rollback.** Every change is a file revert. The only shared state created is
    `stage3-amd64-ps4-gnome.tar.zst`, `binpkgs/amd64/ps4/gnome/` and a storage.to upload that expires in
    seven days. No existing namespace, profile or atom changes version.
*   **Build cost.** One full world rebuild for a new binpkg namespace, unavoidable because
    `-march=btver2` shares no objects with `x86-64-v3` or `goldmont-plus`. Subsequent builds reuse the
    namespace through `EMERGE_DEFAULT_OPTS=--getbinpkgonly`.
*   **Failure visibility.** A patch that stops applying ends the build with the failing file and package
    named in the log; it cannot produce a tarball that silently lacks the GPU patches.

--------------------------------------------------------------------------------

## Risks and Mitigations

*   **Empty root password until first-boot hardening.** Anyone at the console is root until the author
    creates an account, adds it to `wheel` and locks root. Mitigated by no `sshd` and the documented
    sequence in CUJ 3; the exposure is stated next to the install steps.
*   **Silent stock-Mesa tarball if a patch stops applying.** Mitigated by `eapply ... || die` in
    `_apply_profile_patches` and by the three-package evidence run in the rollout.
*   **storage.to 7-day expiry.** Mitigated by the rebuild time (a few tens of minutes, unmeasured) and by
    requiring `STORAGETO_KEY` so the upload is attributable rather than anonymous; the artifact is
    reproducible from existing binpkgs.
*   **`/lib/modules` absent from the archive.** Mitigated by the first-boot `modprobe amdgpu` check and
    the documented manual copy onto the console.
*   **`btver2` flag or patch drift on future Mesa bumps.** Mitigated by the three-package evidence run and
    by keeping the ports mechanical (renames, not rewrites).

--------------------------------------------------------------------------------

## Detailed Implementation Plan

Two repositories. `fluffy-couscous` holds package sets, the build script and the workflow;
`automatic-journey` holds the profile, the patch hook and the patches. Nothing in `potential-memory`
changes.

### Target Files to Create/Modify

#### 1. `fluffy-couscous/config/packages/uefi` (Create)

*   **Type / Scope**: Package set, one atom per line, same format and ordering style as
    `config/packages/common`.
*   **Proposed Changes**: The eleven atoms listed in workstream A. Grouped alphabetically like the other
    sets, with no comments beyond a one-line header saying the set is for profiles that boot this
    project's own kernel with UEFI Secure Boot.

#### 2. `fluffy-couscous/config/packages/common` (Modify)

*   **Type / Scope**: Package set.
*   **Proposed Changes**: Delete the same eleven atom lines. No other line changes, so the diff reads as a
    pure move and a reviewer can verify it by concatenating old and new sets. The `x11-apps/mesa-progs`
    addition is a separate commit after this verification, not part of the move.

#### 3. `fluffy-couscous/config/profiles` (Modify)

*   **Type / Scope**: Profile-to-set mapping, read by `resolve_profile_packages`.
*   **Proposed Changes**: Append `uefi` to the two active rows, after `common` and before the arch set, so
    the row still reads common-first.     Add the console row
    `automatic-journey:amd64/ps4/gnome common`, commented out, below the existing commented arm64 row, with
    the same indentation. It is uncommented in the final step of the rollout.

#### 4. `fluffy-couscous/lib/common.sh` (Modify)

*   **Type / Scope**: Shared shell library, `tar_create` at line 372.
*   **Proposed Changes**: Honour `TAR_COMPRESS_PROGRAM` when set (default `zstd --long=31 --threads=0 -9`),
    passed to `tar` via `--use-compress-program`. `bin/build-ps4.sh` sets
    `TAR_COMPRESS_PROGRAM='xz --threads=0 -9'` before calling it. `publish_stage_archive` is unchanged and
    never sets it, so its zstd default still applies. Keep the pass-through contract intact: everything
    after the first two positionals still reaches `tar` verbatim.

#### 5. `fluffy-couscous/bin/build-ps4.sh` (Create)

*   **Type / Scope**: Executable build script, `bash`, `set -euo pipefail`, `IFS=$'\n\t'`, mirroring
    `bin/build-install.sh`'s structure, `realpath`-based `source` of `lib/common.sh` and `lib/build.sh`.
*   **Proposed Changes**: The eleven steps in workstream D. Its `required_commands` array is trimmed to
    what it actually calls. It resolves atoms with `resolve_profile_packages "${PROFILE}"` and passes
    them to `emerge` inside the chroot instead of an inline list. It calls `tar_create` with the `xz`
    compressor and the step 9 exclude list. The header comment states that the artifact is a rootfs for the third-party installer and carries no
    kernel, initramfs or firmware.

#### 6. `fluffy-couscous/.github/workflows/build-ps4.yml` (Create)

*   **Type / Scope**: GitHub Actions workflow, `workflow_dispatch` only.
*   **Proposed Changes**: Workstream E. Steps: `optimize-runner-network`, `switch-runner-mirror`,
    `actions/checkout`, `./.github/actions/setup-tools`, then `sudo apt install --no-install-recommends
    --yes criu` (the `build-install.yml` step minus `xorriso`), then the carriage-return workaround and the
    `/run/user/0` mkdir, then `sudo --preserve-env` on `bin/build-ps4.sh` with the `profile` input
    defaulted to `automatic-journey:amd64/ps4/gnome`.

#### 7. `fluffy-couscous/README.md` (Modify)

*   **Type / Scope**: User documentation.
*   **Proposed Changes**: One bullet in the script list next to the installer ISO and GCE image, saying
    what the script produces and who consumes it (`distro.tar.xz` for the PS4 installer, kernel stays
    external), and one command example under the build examples. State there that the image has only a
    root account with an empty password and how to secure it after first boot.

#### 8. `automatic-journey/profiles/amd64/ps4/gnome/eapi` (Create)

*   **Type / Scope**: Profile metadata.
*   **Proposed Changes**: The single line `8`.

#### 9. `automatic-journey/profiles/amd64/ps4/gnome/parent` (Create)

*   **Type / Scope**: Profile inheritance chain.
*   **Proposed Changes**: The seven lines in workstream B, in the same order as
    `profiles/amd64/x86-64-v3/gnome/parent`, ending with `../../../arch/amd64/ps4`.

#### 10. `automatic-journey/profiles/arch/amd64/ps4/eapi` (Create)

*   **Type / Scope**: Profile metadata.
*   **Proposed Changes**: The single line `8`.

#### 11. `automatic-journey/profiles/arch/amd64/ps4/make.defaults` (Create)

*   **Type / Scope**: Portage profile defaults, the device mixin.
*   **Proposed Changes**: The variables in the table in workstream B. Every compiler variable appends to its
    inherited value. No `USE` flags are added, only the four removed. `VIDEO_CARDS` resets with `-*`
    before listing, the way `arch/amd64/goldmont-plus/make.defaults` does, so the broad `x86-64-v3` list
    cannot leak in through any future parent reorder.

#### 12. `automatic-journey/profiles/profiles.desc` (Modify)

*   **Type / Scope**: Profile index read by `eselect profile` and Portage.
*   **Proposed Changes**: One added line: `amd64 amd64/ps4/gnome exp`.

#### 13. `automatic-journey/profiles/features/optimize/profile.bashrc` (Modify)

*   **Type / Scope**: Portage ebuild-shell hook, one function.
*   **Proposed Changes**: In `_apply_profile_patches`, build the candidate directory list from the shared
    `patches/<category>/<package>` paths plus, when `PROFILE_PATCH_NAMESPACE` is non-empty,
    `patches/<namespace>/<category>/<package>` for `PN`, `P` and `PF`. Add `|| die` to the `eapply` call
    with the patch path in the message. Nothing else in the file changes; the kernel-config snippet path
    and `_source_profile_package_env` are untouched.

#### 14-17. `automatic-journey/profiles/features/optimize/patches/ps4/` (Create, 4 files)

*   **Type / Scope**: Ported upstream patches, `-p1` diffs against the release tarballs.
*   **Proposed Changes**:
    *   `media-libs/mesa/ps4-mesa.patch` — the community set with the `ac_gpu_info.c` family switch ported
        to 26.1.8's comparison form and the `clc_helpers.cpp` hunk ported to the current LLVM API.
    *   `media-libs/mesa/ps4-vertex-fetch.patch` — with `ac_gpu_info.c`, the `ac_gpu_info.h` bitfield block
        and the `aco_ir.cpp` `compiler_info` rename ported.
    *   `x11-libs/libdrm/libdrm.patch` — the ASIC name table entry reproduced against 2.4.134's moved
        block, since the single hunk does not apply at all.
    *   `x11-drivers/xf86-video-amdgpu/xf86-video-amdgpu.patch` — unchanged apart from regenerating it
        against 25.0.0-r1 so the offset is gone and a future `patch --dry-run` check is meaningful.

### Verification Plan

Checks are listed with the workstream that makes them possible. Nothing here runs the console except the
last group.

**Workstream A — the split changed nothing for working rows.**

*   Capture `resolve_profile_packages` output for both active rows before the change and after; the two
    files must be byte-identical.
*   Confirm `grep -c` of atoms across `common` plus `uefi` equals the old `common` count, and that no atom
    appears twice.

**Workstreams B and C — the profile and the hook.**

*   `emerge --info` inside a chroot configured for the new profile reports `-march=btver2 -mno-sse4a`,
    no `sse4a` in `CPU_FLAGS_X86`, `GOAMD64=v2`, `VIDEO_CARDS=amdgpu radeonsi`, and `USE` without
    `dist-kernel modules-sign secureboot tpm`.
*   `emerge --info` also shows `-O3` and `-flto=thin` still present, proving the mixin appended rather
    than replaced.
*   Deliberately corrupt one patch and confirm the build fails with the `die` message naming the file.
    This is the only way to prove the silent-stock-Mesa failure mode is closed.
*   Build `media-libs/mesa`, `x11-libs/libdrm` and `x11-drivers/xf86-video-amdgpu` for `amd64` and `x86`
    with `--usepkg=n` and read the log: one `Applying profile patches from` line per package directory, no rejects.
*   `strings` the built `libdrm_amdgpu` and `radeonsi_dri.so` for the Liverpool/Gladius names, so a hook
    that runs but patches nothing is still caught.

**Workstreams D and E — the artifact.**

*   `tar -tvf` the archive: no members under `./boot/`, `./etc/kernel`, `./etc/portage`, `./var/db/repos`
    or `./lib/firmware/` (the empty directory entries may remain), and `./etc/machine-id` is 0 bytes.
*   Extract the archive into a scratch directory and confirm the 32-bit DRI megadriver exists
    (`/usr/lib32/dri/radeonsi_dri.so` or the `libgallium_dri.so` name Mesa 26 uses) and the 64-bit one does too.
*   `gpg --verify distro.tar.xz.sig distro.tar.xz` with the project's public key.
*   The job log prints storage.to links; fetch the archive back once over HTTPS and compare its sha256
    with the local file.

**Hardware — CUJ 2 and CUJ 3.**

*   Boot, log in as root, run `modprobe amdgpu`, `dmesg | grep -i amdgpu`, `glxinfo -B`, and check that
    `/usr/lib32/dri/radeonsi_dri.so` and `/usr/lib32/libdrm_amdgpu.so.1` exist. Record the renderer string for the PS4 and the Pro separately.
*   Create the account, add it to `wheel`, lock root, reboot, and confirm the greeter path works.
