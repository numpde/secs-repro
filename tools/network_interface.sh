#!/usr/bin/env bash
# SECS accepts captured command-line or environment input; the SDK owns choices.

select_network_interface() {
    local input_origin=${SECS_NETWORK_INTERFACE_ORIGIN:-undefined} supplied_value=
    case $input_origin in
        'command line'|environment) supplied_value=${SECS_NETWORK_INTERFACE_INPUT-} ;;
        undefined) ;;
        *) printf '%s\n' 'Supply NETWORK_INTERFACE in the environment or on the make command line, or choose interactively.' >&2; return 2 ;;
    esac
    # A supplied empty environment value is a refusal, never an interactive request.
    if [[ $input_origin == environment && -z $supplied_value ]]; then
        printf '%s\n' "NETWORK_INTERFACE='' is not an available network interface." >&2
        return 2
    fi
    SECS_SELECTED_INTERFACE=$(
        local root
        root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P) || exit "$?"
        source "$root/make/bootstrap/acquisition/tools/operator.sh" "$root" || exit "$?"
        choose_network_interface "$supplied_value" "$input_origin"
    ) || return "$?"
}
