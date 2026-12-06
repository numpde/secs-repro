#!/usr/bin/env bash
# The adapter supplies Compose arguments and admission, never stop/up/down.
# It defines deployment_compose_argv(root, deployment, output) and
# deployment_admit(root, rendered, run, endpoint, revision). Admission uses the
# plan, image inspection and probe helpers; the fixed lifecycle remains here.
# Call deployment_run directly: an if/&& context disables Bash's failure exit.
deployment_tools=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

deployment_plan() {
    operation_call --controller 'plan deployment' untimed stdio "$@"
}

deployment_images() {
    local output=$1
    shift
    _deployment_client image inspect --format \
        '{"id":{{json .Id}},"user":{{json (index .Config "User")}},"labels":{{json (index .Config "Labels")}},"os":{{json .Os}},"architecture":{{json .Architecture}}}' \
        "$@" > "$output"
}

deployment_volumes() {
    local output=$1
    shift
    _deployment_client volume inspect --format '{{json .Name}}' "$@" > "$output"
}

deployment_probe() {
    local name=$1 user
    local prefix="$run/inputs/$name"
    local -a images=() options=() grants=() application=() volumes=()
    mapfile -d '' -t images < "$prefix.image"
    mapfile -d '' -t options < "$prefix.options"
    mapfile -d '' -t grants < "$prefix.grants"
    mapfile -d '' -t application < "$prefix.application"
    mapfile -d '' -t volumes < "$prefix.volumes"
    [[ ${#images[@]} == 1 && -n ${images[0]} ]] || return 2
    if [[ ${#options[@]} == 0 ]]; then
        # Private capacity request files must be readable as their host owner.
        # The common identity operation owns mapping and its exact scope receipt.
        operation_host_identity "$bundle" "${images[0]}" /usr/local/bin/python "$(id -u)" "$(id -g)" || return "$?"
        user=$operation_host_uid:$operation_host_gid
    elif [[ ${#options[@]} == 2 && ${options[0]} == --container-user && ${options[1]} =~ ^[0-9]+:[0-9]+$ ]]; then
        user=${options[1]}
    else
        printf '%s\n' 'Cannot run deployment preflight: expected mapped host identity or one numeric container user.' >&2
        return 2
    fi
    if [[ ${#volumes[@]} != 0 ]]; then
        deployment_volumes "$run/logs/$name.volumes" "${volumes[@]}"
    fi
    # One operation owns worker creation, attachment, logs and retirement.
    # This preserves the projected offline grants without another worker scope.
    operation_run untimed --pull never --network none --user "$user" "${grants[@]}" \
        "${images[0]}" "${application[@]}" \
        > "$run/logs/$name.stdout" 2> "$run/logs/$name.stderr"
}

_deployment_client() {
    local -a effect_options=()
    if [[ ${1-} == --effect ]]; then effect_options=(--effect); shift; fi
    operation_call --controller "${effect_options[@]}" 'deployment client' untimed stdio "${engine[@]}" "$@"
}
_deployment_facts() { deployment_plan python3 -B "$deployment_tools/deployment.py" "$@"; }

_deployment_snapshot() {
    local phase=$1
    local prefix="$run/logs/containers.$phase"
    local -a selected
    _deployment_client "${compose[@]}" ps --all --quiet > "$prefix.ids" 2> "$prefix.ps.log"
    mapfile -t selected < "$prefix.ids"
    if [[ ${#selected[@]} != 0 ]]; then
        _deployment_client container inspect --format \
            '{"id":{{json .Id}},"working_dir":{{json (index .Config.Labels "com.docker.compose.project.working_dir")}},"project":{{json (index .Config.Labels "com.docker.compose.project")}},"service":{{json (index .Config.Labels "com.docker.compose.service")}},"name":{{json .Name}},"image":{{json .Image}},"status":{{json .State.Status}},"running":{{json .State.Running}},"exit_code":{{json .State.ExitCode}},"restarts":{{json .RestartCount}},"started_at":{{json .State.StartedAt}},"health":{{with (index .State "Health")}}{{json .Status}}{{else}}null{{end}}}' \
            "${selected[@]}" > "$prefix.jsonl.partial" 2> "$prefix.inspect.log"
    else
        : > "$prefix.jsonl.partial"
    fi
    # An interrupted observation stays partial, even if Compose already succeeded.
    mv -- "$prefix.jsonl.partial" "$prefix.jsonl"
}

# Read-only commands:
#   Select the deployment through its existing Compose callback.
#   Record config, status or recent logs using the shared command owner.
#   Finish without admitting images, stopping containers or starting services.
#
# One lease covers every admission, cooperative retirement and Compose mutation.
# Adapter callbacks run in this shell, so all their probes join before retirement.
deployment_run() {
    set -euo pipefail
    umask 077
    local root operation endpoint deployment bundle run revision provider
    local -a compose=() providers=()
    root=$(cd -- "$1" && pwd)
    operation=$2 endpoint=$3 deployment=$4
    case "$operation" in up|down|config|status|logs) ;; *) printf 'Unknown deployment operation: %s\n' "$operation" >&2; exit 2 ;; esac
    cd -- "$root"
    export PYTHONPATH=$root
    bundle=$(dirname -- "$deployment_tools")
    export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
    source "$deployment_tools/container_operation.sh"
    case "$operation" in
        up|down) operation_begin --exclusive "$root" deployment "$deployment/$operation" deployment.json ;;
        *) operation_begin "$root" inspection "$deployment/$operation" deployment.json ;;
    esac
    # These names are the existing domain-adapter contract. The operation owner
    # supplies the leased revision/run and performs all terminal publication.
    run=$operation_record_run revision=$operation_source_revision
    deployment_plan python3 -I -S -B "$bundle/acquisition_tool/source_update.py" \
        verify --source-dir "$bundle" > "$run/logs/source-verification.log" 2>&1
    deployment_compose_argv "$root" "$deployment" "$run/inputs/compose.argv"
    mapfile -d '' -t compose < "$run/inputs/compose.argv"
    case "$operation" in
        config)
            _deployment_client "${compose[@]}" config --format json > "$run/logs/config.json"
            operation_call 'show deployment config' untimed stdio cat -- "$run/logs/config.json"
            exit 0 ;;
        status)
            _deployment_snapshot status
            _deployment_client "${compose[@]}" ps --all > "$run/logs/status.txt"
            operation_call 'show deployment status' untimed stdio cat -- "$run/logs/status.txt"
            exit 0 ;;
        logs)
            _deployment_client "${compose[@]}" logs --no-color --tail 100 > "$run/logs/recent.log" 2>&1
            operation_call 'show recent deployment logs' untimed stdio cat -- "$run/logs/recent.log"
            exit 0 ;;
    esac
    _deployment_client "${compose[@]}" config --format json \
        > "$run/inputs/rendered.json" 2> "$run/logs/config.log"

    if [[ $operation == up ]]; then
        deployment_admit "$root" "$run/inputs/rendered.json" "$run" "$endpoint" "$revision"
    fi

    _deployment_snapshot before
    _deployment_facts inventory "$root" "$run/inputs/rendered.json" "$run/logs/containers.before.jsonl" "$run/inputs/provider.argv"
    mapfile -d '' -t providers < "$run/inputs/provider.argv"
    for provider in "${providers[@]}"; do
        _deployment_client --effect stop --signal SIGTERM --timeout -1 "$provider" > "$run/logs/stop.log" 2>&1
        _deployment_client container inspect --format '{"Running":{{json .State.Running}},"ExitCode":{{json .State.ExitCode}}}' \
            "$provider" > "$run/inputs/provider-state.json" 2> "$run/logs/state.log"
        _deployment_facts require-stopped "$run/inputs/provider-state.json"
        operation_effect_pending=false
    done
    if [[ $operation == up ]]; then
        _deployment_client --effect "${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 150 > "$run/logs/up.log" 2>&1
    else
        _deployment_client --effect "${compose[@]}" down > "$run/logs/down.log" 2>&1
    fi
    operation_effect_pending=false
    printf '0\n' > "$run/logs/$operation.exit-status"
    printf '{"operation":"%s","compose_completed":true}\n' "$operation" > "$run/deployment.json"
    # This phase already succeeded even if observation or private cleanup fails.
    # Report that fact once; the shared owner retains the later failure cause.
    printf -v operation_diagnostic '%sCompose %s completed.\n' "$operation_diagnostic" "$operation"
    _deployment_snapshot after
    exit 0
}
