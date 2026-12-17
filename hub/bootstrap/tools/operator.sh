#!/usr/bin/env bash
# Sourced by Make recipes: select explicit inputs or ask through the terminal.

operator_root=$(cd -- "${1:?Supply the owning checkout root when sourcing the operator helper}" && pwd -P)

provider_declaration() {
    env -u COMPOSE_FILE -u COMPOSE_PROFILES -u COMPOSE_ENV_FILES docker --host "$NMR_SELECTED_DOCKER_ENDPOINT" \
        compose --project-directory "$operator_root" --env-file /dev/null -f "$operator_root/compose/images.yaml" \
        config --no-path-resolution --format json
}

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
            recent_profiles=$(python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/../hub/work.py" --root "$operator_root" profiles) || return $?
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
            if [[ ${#options[@]} != 0 ]]; then printf 'Available %s values: %s\n' "$name" "${options[*]}" >&2; fi
            return 2
        fi
        if [[ $name == WHEELHOUSE && -z $choices ]]; then
            local recent_wheelhouses
            recent_wheelhouses=$(python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/../hub/work.py" --root "$operator_root" wheelhouses) || return $?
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
    local supplied_value=$1 input_origin=$2 allow_system=${3-true} path name selected
    local REPRO_EXPLICIT_INPUTS= REPRO_NETWORK_INTERFACE=
    local -a choices=()
    if [[ $allow_system == true ]]; then choices=(system); fi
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
        if [[ $name != system ]] && _network_interface_available "$name"; then choices+=("$name"); fi
    done
    if [[ ${#choices[@]} == 0 ]]; then
        printf '%s\n' 'No named network interface is available for NETWORK_INTERFACE.' >&2
        return 2
    fi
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

# Cache selection shares the explicit CLI/terminal operator boundary.
# Free-text operator selection follows Magnet's controlling-terminal owner:
# https://github.com/numpde/magnet-deploy/blob/0619d9ffd92a4326758b442c532aa09496161098/scripts/operator-input.sh#L19-L66
# Callers own creation and mounts. This resolves data only, without a default.

select_wheelhouse() {
    local tty_fd directory
    if [[ -v WHEELHOUSE_INPUT_ORIGIN && $WHEELHOUSE_INPUT_ORIGIN == 'command line' ]]; then
        wheelhouse_directory=
        if [[ -v WHEELHOUSE_INPUT ]]; then wheelhouse_directory=$WHEELHOUSE_INPUT; fi
    else
        if ! { exec {tty_fd}<>/dev/tty; } 2>/dev/null; then
            printf '%s\n' 'WHEELHOUSE must be set on the make command line when no interactive terminal is available: WHEELHOUSE=/absolute/cache/root' >&2
            return 2
        fi
        printf 'WHEELHOUSE (absolute or relative path): ' >&"$tty_fd"
        if ! IFS= read -r wheelhouse_directory <&"$tty_fd"; then
            exec {tty_fd}>&-
            printf '%s\n' 'WHEELHOUSE input ended before a path was read.' >&2
            return 2
        fi
        exec {tty_fd}>&-
    fi
    if [[ -z $wheelhouse_directory ]]; then
        printf '%s\n' 'WHEELHOUSE cannot be empty; select a cache path. There is no default.' >&2
        return 2
    fi
    # Resolve relative input where Make runs (after -C), before any caller cd:
    # https://www.gnu.org/software/make/manual/html_node/Recursion.html
    # Docker receives the resolved target, including operator-selected symlinks.
    # Missing cache directories are allowed; acquisition owns their creation.
    # https://www.gnu.org/software/coreutils/manual/html_node/realpath-invocation.html
    # NUL output preserves a trailing newline introduced by a symlink target,
    # so the mount-delimiter check below can reject it without changing its name.
    if ! IFS= read -r -d '' wheelhouse_directory < <(realpath -zm -- "$wheelhouse_directory"); then
        printf '%s\n' 'Cannot resolve WHEELHOUSE to an absolute cache path.' >&2
        return 2
    fi
    if [[ $wheelhouse_directory == / || $wheelhouse_directory == *','* \
        || $wheelhouse_directory == *$'\n'* || $wheelhouse_directory == *$'\r'* ]]; then
        printf 'Cannot use resolved WHEELHOUSE=%q: select a cache directory below the filesystem root without commas or line breaks.\n' "$wheelhouse_directory" >&2
        return 2
    fi
    directory=$wheelhouse_directory
    while [[ -n $directory ]]; do
        if [[ -L $directory || ( -e $directory && ! -d $directory ) ]]; then
            printf 'Cannot use WHEELHOUSE: expected a directory without a symlink at %q.\n' "$directory" >&2
            return 2
        fi
        directory=${directory%/*}
    done
}

require_wheelhouse_pool() {
    if [[ ! -d $wheelhouse_directory ]]; then
        printf 'Cannot use WHEELHOUSE=%q: the shared pool directory is missing.\n' "$wheelhouse_directory" >&2
        return 2
    fi
}
