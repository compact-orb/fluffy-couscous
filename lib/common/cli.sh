# === CLI Argument Parsing ===

declare -a _cli_keys=()
declare -A _cli_opt_map=()
declare -A _cli_short_map=()
declare -A _cli_long_map=()
declare -A _cli_desc_map=()
declare -A _cli_req_map=()
declare -A _cli_def_map=()
declare -A _cli_flag_map=()
declare -a _cli_env_keys=()
declare -A _cli_env_desc_map=()
declare -A _cli_env_req_map=()

cli_define_option() {
    local var_name="${1}"
    local switches="${2}"
    local desc="${3}"
    local required="${4:-0}"
    local default="${5:-}"

    _cli_keys+=("${var_name}")
    _cli_desc_map["${var_name}"]="${desc}"
    _cli_req_map["${var_name}"]="${required}"
    _cli_def_map["${var_name}"]="${default}"
    _cli_flag_map["${var_name}"]=0

    local switch
    local -a parts=()
    IFS="|" read -ra parts <<< "${switches}"
    for switch in "${parts[@]}"; do
        _cli_opt_map["${switch}"]="${var_name}"
        if [[ "${switch}" =~ ^-- ]]; then
            _cli_long_map["${var_name}"]="${switch}"
        elif [[ "${switch}" =~ ^-[a-zA-Z0-9]$ ]]; then
            _cli_short_map["${var_name}"]="${switch}"
        fi
    done
}

cli_define_flag() {
    local var_name="${1}"
    local switches="${2}"
    local desc="${3}"
    local default="${4:-0}"

    cli_define_option "${var_name}" "${switches}" "${desc}" 0 "${default}"
    _cli_flag_map["${var_name}"]=1
}

cli_define_env() {
    local var_name="${1}"
    local desc="${2}"
    local required="${3:-0}"

    _cli_env_keys+=("${var_name}")
    _cli_env_desc_map["${var_name}"]="${desc}"
    _cli_env_req_map["${var_name}"]="${required}"
}

cli_show_help() {
    local script_name
    script_name="$(basename "${0}")"
    printf "Usage: %s [options]\n\nOptions:\n" "${script_name}"

    local -a sw_combs=()
    local max_width=24
    local key
    for key in "${_cli_keys[@]}"; do
        local sw_short="${_cli_short_map[${key}]:-}"
        local sw_long="${_cli_long_map[${key}]:-}"
        local sw_comb="${sw_long:-${sw_short}}"
        if [[ -n "${sw_short}" && -n "${sw_long}" ]]; then
            sw_comb="${sw_short}, ${sw_long}"
        fi
        if (( _cli_flag_map[${key}] == 0 )); then
            sw_comb="${sw_comb} <val>"
        fi
        sw_combs+=("${sw_comb}")
        if (( ${#sw_comb} > max_width )); then
            max_width="${#sw_comb}"
        fi
    done

    local idx
    for (( idx = 0; idx < ${#_cli_keys[@]}; idx++ )); do
        key="${_cli_keys[idx]}"
        local sw_comb="${sw_combs[idx]}"
        local suffix=""
        if (( _cli_flag_map[${key}] == 1 )); then
            if [[ -n "${_cli_def_map[${key}]}" && \
                  "${_cli_def_map[${key}]}" != "0" ]]; then
                suffix=" (default: ${_cli_def_map[${key}]})"
            fi
        elif (( _cli_req_map[${key}] == 1 )); then
            suffix=" (required)"
        elif [[ -n "${_cli_def_map[${key}]}" ]]; then
            suffix=" (default: ${_cli_def_map[${key}]})"
        fi

        printf "  %-*s %s%s\n" "${max_width}" "${sw_comb}" \
            "${_cli_desc_map[${key}]}" "${suffix}"
    done
    printf "  %-*s %s\n" "${max_width}" "-h, --help" \
        "Show this help message and exit"

    if (( ${#_cli_env_keys[@]} > 0 )); then
        local env_width=24
        local env_key
        for env_key in "${_cli_env_keys[@]}"; do
            if (( ${#env_key} > env_width )); then
                env_width="${#env_key}"
            fi
        done
        printf "\nEnvironment:\n"
        for env_key in "${_cli_env_keys[@]}"; do
            local env_suffix=""
            if (( _cli_env_req_map[${env_key}] == 1 )); then
                env_suffix=" (required)"
            fi
            printf "  %-*s %s%s\n" "${env_width}" "${env_key}" \
                "${_cli_env_desc_map[${env_key}]}" "${env_suffix}"
        done
    fi
}

cli_parse() {
    local key
    for key in "${_cli_keys[@]}"; do
        printf -v "${key}" "%s" "${_cli_def_map[${key}]}"
    done

    local -A _cli_seen=()

    while (( $# > 0 )); do
        local opt="${1}"
        case "${opt}" in
            -h|--help)
                cli_show_help
                exit 0
                ;;
            --)
                shift
                if (( $# > 0 )); then
                    printf "Error: Unexpected argument '%s'\n" "${1}" >&2
                    cli_show_help >&2
                    exit 1
                fi
                break
                ;;
            --*=* | -[a-zA-Z0-9]=*)
                local opt_name="${opt%%=*}"
                local var_name="${_cli_opt_map[${opt_name}]:-}"
                if [[ -z "${var_name}" ]]; then
                    printf "Error: Unknown option '%s'\n" "${opt_name}" >&2
                    cli_show_help >&2
                    exit 1
                fi
                if (( _cli_flag_map[${var_name}] == 1 )); then
                    printf "Error: Option '%s' is a flag and takes no value\n" \
                        "${opt_name}" >&2
                    cli_show_help >&2
                    exit 1
                fi
                printf -v "${var_name}" "%s" "${opt#*=}"
                _cli_seen["${var_name}"]=1
                shift
                ;;
            --* | -[a-zA-Z0-9])
                local var_name="${_cli_opt_map[${opt}]:-}"
                if [[ -z "${var_name}" ]]; then
                    printf "Error: Unknown option '%s'\n" "${opt}" >&2
                    cli_show_help >&2
                    exit 1
                fi
                if (( _cli_flag_map[${var_name}] == 1 )); then
                    printf -v "${var_name}" "%s" 1
                    _cli_seen["${var_name}"]=1
                    shift
                else
                    if (( $# < 2 )); then
                        printf "Error: Option '%s' requires an argument\n" \
                            "${opt}" >&2
                        cli_show_help >&2
                        exit 1
                    fi
                    printf -v "${var_name}" "%s" "${2}"
                    _cli_seen["${var_name}"]=1
                    shift 2
                fi
                ;;
            *)
                printf "Error: Unexpected argument '%s'\n" "${opt}" >&2
                cli_show_help >&2
                exit 1
                ;;
        esac
    done

    for key in "${_cli_keys[@]}"; do
        if (( _cli_req_map[${key}] == 1 )) && \
           [[ -z "${_cli_seen[${key}]:-}" ]]; then
            local sw_display="${_cli_long_map[${key}]:-}"
            sw_display="${sw_display:-${_cli_short_map[${key}]:-${key}}}"
            printf "Error: Missing required option '%s'\n" \
                "${sw_display}" >&2
            cli_show_help >&2
            exit 1
        fi
    done
}
