# Shared pinned-digest table and helpers for setup-tools scripts.

require_commands() {
    local cmd
    for cmd in "${@}"; do
        if ! command -v "${cmd}" > /dev/null 2>&1; then
            printf "ERROR: Required command not found: %s\n" "${cmd}" >&2
            exit 1
        fi
    done
}

map_runner_arch() {
    local raw_arch="${1:-}"
    if [[ -z "${raw_arch}" ]]; then
        raw_arch="$(uname --machine)" || return 1
    fi
    case "${raw_arch}" in
        X64|x86_64|amd64)
            printf "amd64\n"
            ;;
        ARM64|aarch64|arm64)
            printf "arm64\n"
            ;;
        *)
            printf "ERROR: Unsupported runner arch: %s\n" "${raw_arch}" >&2
            exit 1
            ;;
    esac
}

validate_sha256_format() {
    local digest="${1}"
    local label="${2}"
    if [[ ! "${digest}" =~ ^[0-9a-fA-F]{64}$ ]]; then
        printf "ERROR: Missing or invalid SHA-256 digest for %s\n" \
            "${label}" >&2
        exit 1
    fi
}

# Resolves pinned archive and binary SHA-256 digests for a tool, preserving
# explicit caller overrides when non-empty.
resolve_tool_digests() {
    local tool="${1}"
    local version="${2}"
    local arch="${3}"
    # shellcheck disable=SC2178 # Nameref targets caller scalar variables.
    local -n out_archive="${4}"
    # shellcheck disable=SC2178 # Nameref targets caller scalar variables.
    local -n out_binary="${5}"

    local pinned_archive="" pinned_binary=""
    case "${tool}:${version}:${arch}" in
        rclone:v1.75.2:amd64)
            pinned_archive="349ac8fba6ff65d6247043f1750cdcb5"
            pinned_archive+="18ec5d500ef91463a10d37c0ccdf3702"
            pinned_binary="ed7ab1f17876bb006c3df3949a304495"
            pinned_binary+="9671afd9112362dacaa5dd1647735bc1"
            ;;
        rclone:v1.75.2:arm64)
            pinned_archive="7e1e8d69654941b7b7df84ee74c5f7fb"
            pinned_archive+="09cce7d5496947fb7bf16b55ff427d10"
            pinned_binary="5aa85195f836e62f76e9dbb94dada612"
            pinned_binary+="bd08be892f8f4196ec54ed7fee01a3c0"
            ;;
        storageto:v0.5.0:amd64)
            pinned_archive="ae2232b04e2ea5dd08454308dc9652f2"
            pinned_archive+="2e00e9f64d77d7294eaca685569549fe"
            pinned_binary="80690843cfdcdb4878b4e945e8259394"
            pinned_binary+="f30ab985b5bba1fcfa4f30228ab848a8"
            ;;
        storageto:v0.5.0:arm64)
            pinned_archive="dc45f5ae591d4c3494d278d640eb8017"
            pinned_archive+="fc98afda015aae1b4a273a99b4fcae74"
            pinned_binary="7df80bee146c00bd5fc462e60ad49bdc"
            pinned_binary+="08be3dec87ad717e330c23f32431ae74"
            ;;
    esac

    out_archive="${out_archive:-${pinned_archive}}"
    out_binary="${out_binary:-${pinned_binary}}"
}
