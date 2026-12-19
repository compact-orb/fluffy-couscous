# This file is sourced by bootstrap.sh — do not execute directly.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    if declare -F log_error > /dev/null 2>&1; then
        log_error "workaround.sh must be sourced, not executed directly."
    else
        printf 'ERROR: %s\n' \
            "workaround.sh must be sourced, not executed directly." >&2
    fi
    exit 1
fi

if [[ -z "${SEED_DIR:-}" || -z "${PROFILE:-}" || -z "${make_jobs:-}" \
    || -z "${emerge_jobs:-}" || -z "${cpus:-}" ]]; then
    _workaround_msg="workaround.sh requires SEED_DIR, PROFILE, make_jobs,"
    _workaround_msg+=" emerge_jobs, and cpus to be set."
    if declare -F log_error > /dev/null 2>&1; then
        log_error "${_workaround_msg}"
    else
        printf 'ERROR: %s\n' "${_workaround_msg}" >&2
    fi
    unset _workaround_msg
    return 1
fi

_workaround_extra_packages="${WORKAROUND_EXTRA_PACKAGES-net-misc/aria2}"
validate_package_atoms "${_workaround_extra_packages}" \
    "WORKAROUND_EXTRA_PACKAGES" || {
    unset _workaround_extra_packages
    return 1
}

# Prepare a non-LLVM seed for an LLVM stage without a full Portage
# reconfiguration and package rebuild first.

chroot_create_directory "${SEED_DIR}" "${SEED_DIR}/etc/portage/package.use"
chroot_create_file "${SEED_DIR}" \
    "${SEED_DIR}/etc/portage/package.use/clang-common" \
    "llvm-core/clang-common default-lld"
chroot_create_file "${SEED_DIR}" \
    "${SEED_DIR}/etc/portage/package.use/clang-linker-config" \
    "llvm-core/clang-linker-config default-lld"
chroot_create_file "${SEED_DIR}" \
    "${SEED_DIR}/etc/portage/package.use/clang-runtime" \
    "llvm-runtimes/clang-runtime default-lld polly"

chroot_run "${SEED_DIR}" '
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --getbinpkg --quiet-build \
        --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
        llvm-core/clang llvm-core/clang-common llvm-core/clang-linker-config \
        llvm-core/lld llvm-runtimes/clang-runtime
    '

case "$(get_profile_arch "${PROFILE}")" in
    amd64|x86)
        # Clang binary package might not have abi_x86_32 forced, which might
        # mean that 32-bit symlinks were not created.
        chroot_run "${SEED_DIR}" '
            LLVM_MAJOR="$(clang -dumpversion \
                | cut --delimiter="." --fields="1")"
            if [[ ! "${LLVM_MAJOR}" =~ ^[0-9]+$ ]]; then
                printf "ERROR: Invalid LLVM major version: %s\n" \
                    "${LLVM_MAJOR}" >&2
                exit 1
            fi
            llvm_bin="/usr/lib/llvm/${LLVM_MAJOR}/bin"
            if [[ ! -d "${llvm_bin}" ]]; then
                printf "ERROR: LLVM bin directory not found: %s\n" \
                    "${llvm_bin}" >&2
                exit 1
            fi
            ln --force --symbolic "clang-${LLVM_MAJOR}" \
                "${llvm_bin}/i686-pc-linux-gnu-clang-${LLVM_MAJOR}"
            ln --force --symbolic "clang++-${LLVM_MAJOR}" \
                "${llvm_bin}/i686-pc-linux-gnu-clang++-${LLVM_MAJOR}"
            '
        ;;
esac

# Install extra packages needed by the profile (default: net-misc/aria2).
_workaround_extra_tokens=()
IFS=$' \t' read -r -a _workaround_extra_tokens \
    <<< "${_workaround_extra_packages}"
if (( ${#_workaround_extra_tokens[@]} > 0 )); then
    _workaround_quoted_packages=""
    printf -v _workaround_quoted_packages '%q ' "${_workaround_extra_tokens[@]}"
    chroot_run "${SEED_DIR}" '
        MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
            emerge --getbinpkg --quiet-build --jobs='"${emerge_jobs}"' \
            --load-average='"${cpus}"' '"${_workaround_quoted_packages}"'
        '
fi
unset _workaround_extra_packages _workaround_extra_tokens \
    _workaround_quoted_packages

chroot_run "${SEED_DIR}" '
    MAKEOPTS="--jobs='"${make_jobs}"' --load-average='"${make_jobs}"'" \
        emerge --deep --getbinpkg --newuse --quiet-build \
        --jobs='"${emerge_jobs}"' --load-average='"${cpus}"' \
        --update @world
    '

# The custom profile might disable binutils-plugin for LLVM. Since
# llvm-core/llvmgold requires binutils-plugin for LLVM, it has to be
# unmerged.
chroot_run "${SEED_DIR}" \
    'CLEAN_DELAY=0 EMERGE_WARNING_DELAY=0 emerge --unmerge llvm-core/llvmgold'

remove_portage_configuration "${SEED_DIR}"

configure_portage "${SEED_DIR}" "${PROFILE}" "stage1"
install_secureboot_keys "${SEED_DIR}"
