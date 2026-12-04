#!/usr/bin/env bash
# Sourced by Make recipes: select explicit inputs or ask through the terminal.

operator_root=$(cd -- "${1:?Supply the owning checkout root when sourcing the operator helper}" && pwd -P)

choose() {
    local name=$1 choices=${2:-} input="REPRO_$1" value option number valid
    local -a options=()
    # Discovery commands may return one choice per line.
    read -ra options <<< "${choices//$'\n'/ }"
    if [[ " $REPRO_EXPLICIT_INPUTS " == *" $name "* ]]; then
        value=${!input}
    else
        if [[ $name == PROFILE ]]; then
            local recent_profile recent_profiles
            local -a ordered=()
            recent_profiles=$(python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/work.py" --root "$operator_root" profiles) || return $?
            while IFS= read -r recent_profile; do
                for option in "${options[@]}"; do
                    if [[ $option == "$recent_profile" ]]; then ordered+=("$option"); fi
                done
            done <<< "$recent_profiles"
            for option in "${options[@]}"; do
                if [[ " ${ordered[*]} " != *" $option "* ]]; then ordered+=("$option"); fi
            done
            options=("${ordered[@]}")
        fi
        if ! { exec 3<>/dev/tty; } 2>/dev/null; then
            printf 'Supply %s=<value> on the make command line; a terminal is required to ask for it.\n' "$name" >&2
            return 2
        fi
        if [[ $name == WHEELHOUSE && -z $choices ]]; then
            local recent_wheelhouses
            recent_wheelhouses=$(python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/work.py" --root "$operator_root" wheelhouses) || return $?
            options=()
            while IFS= read -r option; do
                if [[ -n $option ]]; then options+=("$option"); fi
            done <<< "$recent_wheelhouses"
        fi
        for number in "${!options[@]}"; do
            printf '  %s) %s\n' "$((number+1))" "${options[number]}" >&3
        done
        if [[ -z $choices ]]; then
            printf 'Select %s or enter a new value (Enter cancels) > ' "$name" >&3
        else
            printf 'Select %s (Enter cancels) > ' "$name" >&3
        fi
        IFS= read -r value <&3 || value=
        exec 3>&-
        for number in "${!options[@]}"; do
            if [[ $value == "$((number+1))" ]]; then
                value=${options[number]}
                break
            fi
        done
    fi
    if [[ -z $value ]]; then
        printf '%s selection cancelled.\n' "$name" >&2
        return 2
    fi
    if [[ -n $choices ]]; then
        valid=
        for option in "${options[@]}"; do
            if [[ $value == "$option" ]]; then valid=yes; break; fi
        done
        if [[ -z $valid ]]; then
            printf 'Invalid %s=%s. Choose from %s.\n' "$name" "$value" "${options[*]}" >&2
            return 2
        fi
    fi
    printf '%s\n' "$value"
}

_network_interface_available() {
    [[ $1 =~ ^[A-Za-z0-9_.:-]{1,15}$ && $1 != . && $1 != .. && -d /sys/class/net/$1 ]]
}

# The caller supplies captured input and its origin; ambient operator variables
# cannot choose a route. This selects a device, not connectivity or a fallback.
choose_network_interface() {
    local supplied_value=$1 input_origin=$2 path name selected
    local REPRO_EXPLICIT_INPUTS= REPRO_NETWORK_INTERFACE=
    local -a choices=(system)
    if [[ -n $supplied_value || $input_origin == 'command line' ]]; then
        REPRO_EXPLICIT_INPUTS=NETWORK_INTERFACE
        REPRO_NETWORK_INTERFACE=$supplied_value
        if [[ -n $supplied_value && $supplied_value != system ]] && ! _network_interface_available "$supplied_value"; then
            printf 'Cannot acquire artifacts or packages: NETWORK_INTERFACE=%q is not an available network interface.\n' "$supplied_value" >&2
            return 2
        fi
    fi
    for path in /sys/class/net/*; do
        name=${path##*/}
        if _network_interface_available "$name"; then choices+=("$name"); fi
    done
    selected=$(choose NETWORK_INTERFACE "${choices[*]}") || return "$?"
    if [[ $selected != system ]] && ! _network_interface_available "$selected"; then
        printf 'Cannot acquire artifacts or packages: NETWORK_INTERFACE=%q is no longer available.\n' "$selected" >&2
        return 2
    fi
    printf '%s\n' "$selected"
}

select_docker() {
    local variable context endpoint contexts=
    for variable in ${!DOCKER_@} ${!COMPOSE_@} ${!BUILDX_@} ${!BUILDKIT_@}; do
        unset "$variable"
    done
    if [[ " $REPRO_EXPLICIT_INPUTS " != *' DOCKER_CONTEXT '* ]]; then
        contexts=$(docker context ls --format '{{.Name}}')
    fi
    context=$(choose DOCKER_CONTEXT "$contexts")
    endpoint=$(docker context inspect "$context" --format '{{.Endpoints.docker.Host}}')
    case $endpoint in
        unix:///*) ;;
        *) printf 'Docker context %s must use a local Unix socket.\n' "$context" >&2; return 2 ;;
    esac
    printf 'Using Docker context %s (%s)\n' "$context" "$endpoint" >&2
    for variable in ${!REPRO_@}; do unset "$variable"; done
    unset MAKEFLAGS MFLAGS GNUMAKEFLAGS MAKEOVERRIDES
    docker=(docker --host "$endpoint")
    docker_host=$endpoint
    docker_context=$context
}

# CUDA builds are a host-placement policy; this does not qualify GPU execution.
check_gpu() {
    local assume_gpu=$1 devices
    case $assume_gpu in
        1)
            printf '%s\n' 'ASSUME_GPU=1: skipping the host NVIDIA GPU probe.' >&2
            return 0
            ;;
        0) ;;
        *)
            printf 'ASSUME_GPU must be 0 or 1; received %q.\n' "$assume_gpu" >&2
            return 2
            ;;
    esac
    if ! command -v nvidia-smi >/dev/null 2>&1; then
        printf '%s\n' 'Cannot confirm a host NVIDIA GPU: nvidia-smi is unavailable. Use a GPU host or ASSUME_GPU=1 for an intentional cross-build.' >&2
        return 2
    fi
    if devices=$(nvidia-smi --query-gpu=uuid,name --format=csv,noheader); then :; else
        printf '%s\n' 'Cannot confirm a host NVIDIA GPU: nvidia-smi failed. Use a GPU host or ASSUME_GPU=1 for an intentional cross-build.' >&2
        return 2
    fi
    if [[ -z ${devices//[[:space:]]/} ]]; then
        printf '%s\n' 'Cannot confirm a host NVIDIA GPU: nvidia-smi returned no devices. Use a GPU host or ASSUME_GPU=1 for an intentional cross-build.' >&2
        return 2
    fi
    printf '%s\n' "$devices"
}
