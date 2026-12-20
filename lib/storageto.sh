# Sourced by image scripts that upload artifacts to storage.to
# (build-gce.sh, build-install.sh, build-oci.sh, build-ps4.sh).
# Requires lib/common.sh to be loaded.

_storageto_lib_dir="${BASH_SOURCE[0]%/*}"
if [[ "${_storageto_lib_dir}" == "${BASH_SOURCE[0]}" ]]; then
    _storageto_lib_dir="."
fi

if [[ ! -v _COMMON_SH_INCLUDED ]]; then
    # shellcheck source=common.sh
    source "${_storageto_lib_dir}/common.sh"
fi

required_commands+=(
    "chmod"
    "env"
    "find"
    "mktemp"
    "sed"
    "shred"
    "storageto"
)

# shellcheck source=build/storageto.sh
source "${_storageto_lib_dir}/build/storageto.sh"
unset _storageto_lib_dir
