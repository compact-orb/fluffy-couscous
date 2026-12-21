# Lightweight core facade for scripts and CI helpers that only need
# logging, CLI parsing, validation, and generic/Git retry helpers without
# host, disk, chroot, or EXIT-trap side effects.
if [[ -v _CORE_SH_INCLUDED ]]; then
    return 0
fi

required_commands+=(
    "awk"
    "basename"
    "dirname"
    "find"
    "git"
    "realpath"
    "rm"
    "sleep"
)

readonly _CORE_SH_INCLUDED=1
WORK_DIR="$(realpath "$(dirname "${BASH_SOURCE[0]}")/..")"
readonly WORK_DIR

_core_lib_dir="${BASH_SOURCE[0]%/*}"
if [[ "${_core_lib_dir}" == "${BASH_SOURCE[0]}" ]]; then
    _core_lib_dir="."
fi
for _core_module in \
    "logging.sh" \
    "cli.sh" \
    "validate.sh" \
    "retry.sh"; do
    # shellcheck disable=SC1090
    source "${_core_lib_dir}/common/${_core_module}"
done
unset _core_lib_dir _core_module
