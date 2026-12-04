#!/usr/bin/env bash
# The adapter supplies Compose arguments and admission, never stop/up/down.
# It defines deployment_compose_argv(root, deployment, output) and
# deployment_admit(root, rendered, run, endpoint, revision). Admission uses the
# plan, image inspection and probe helpers; the fixed lifecycle remains here.
# Call deployment_run directly: an if/&& context disables Bash's failure exit.
deployment_tools=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

deployment_plan() {
    controller_native 'plan deployment' untimed stdio "$@"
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
    local name=$1 status=0
    local -a volumes
    mapfile -d '' -t volumes < "$run/inputs/$name.volumes"
    if [[ ${#volumes[@]} != 0 ]]; then
        deployment_volumes "$run/logs/$name.volumes" "${volumes[@]}"
    fi
    probe_pending=true
    if controller_native 'offline deployment preflight' untimed stdio \
        bash "$deployment_tools/deployment_probe.sh" "$bundle" "$endpoint" \
        "$run/inputs/$name" "$run/logs/$name.retired" \
        > "$run/logs/$name.stdout" 2> "$run/logs/$name.stderr"; then :; else status=$?; fi
    if "$inference_retirement_confirmed" && [[ -f $run/logs/$name.retired && ! -L $run/logs/$name.retired ]] \
        && cmp -s "$run/logs/$name.retired" <(printf 'retired\n'); then
        probe_pending=false
    else
        printf 'Cannot confirm offline %s preflight retirement; retained %s.\n' "$name" "$run" >&2
        if [[ $status == 0 ]]; then status=2; fi
    fi
    return "$status"
}

_deployment_work() { python3 -B "$deployment_tools/work.py" --root "$root" "$@"; }
_deployment_client() { controller_native 'deployment client' untimed stdio "${engine[@]}" "$@"; }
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

_deployment_finish() {
    local status=$? cleanup_status
    trap - EXIT
    trap '' HUP INT TERM
    if "$inference_retirement_confirmed"; then
        if docker_client_cleanup; then :; else
            cleanup_status=$?
            if [[ $status == 0 ]]; then status=$cleanup_status; fi
        fi
    fi
    if "$completed" && [[ $status != 0 ]]; then
        printf 'Compose %s completed. Later deployment logging or client cleanup failed (status %s); inspect the retained deployment logs.\n' "$operation" "$status" >&2
    fi
    if [[ -n $run ]]; then
        if "$inference_retirement_confirmed" && ! "$probe_pending" && ! "$mutation_pending"; then
            if [[ $status == 0 ]] && "$completed"; then
                _deployment_work complete "$run" || status=$?
            elif [[ $status != 0 ]]; then
                _deployment_work fail "$run" --exit-status "$status" || :
            fi
        fi
        printf 'Deployment evidence: %s (terminal publication may have renamed this directory).\n' "$run" >&2
    fi
    exit "$status"
}

# One lease covers every admission, cooperative retirement and Compose mutation.
# Adapter callbacks run in this shell, so all their probes join before retirement.
deployment_run() {
    set -euo pipefail
    umask 077
    root=$(cd -- "$1" && pwd)
    operation=$2 endpoint=$3 deployment=$4
    case "$operation" in up|down) ;; *) printf 'Unknown deployment operation: %s\n' "$operation" >&2; exit 2 ;; esac
    exec {lease}< "$root"
    flock --exclusive --nonblock --conflict-exit-code 75 "$lease"
    cd -- "$root"
    export PYTHONPATH=$root
    bundle=$(dirname -- "$deployment_tools")
    source "$deployment_tools/inference_native.sh"
    source "$deployment_tools/docker_client.sh"
    inference_retirement_confirmed=true
    docker_client_directory=
    run= probe_pending=false mutation_pending=false completed=false
    trap _deployment_finish EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM

    # Ambient Git selection must not change the checkout whose lease we hold.
    for variable in "${!GIT_@}"; do unset "$variable"; done
    revision=$(git -C "$root" rev-parse --verify HEAD)
    run=$(_deployment_work begin --operation deployment --profile "$deployment/$operation" \
        --engine "$endpoint" --revision "$revision" --output deployment.json)
    deployment_plan python3 -I -S -B "$bundle/acquisition_tool/source_update.py" \
        verify --source-dir "$bundle" > "$run/logs/source-verification.log" 2>&1
    NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
    if docker_client_prepare run; then :; else
        printf '%s' "$docker_client_diagnostic" >&2
        exit 2
    fi
    deployment_compose_argv "$root" "$deployment" "$run/inputs/compose.argv"
    mapfile -d '' -t compose < "$run/inputs/compose.argv"
    _deployment_client "${compose[@]}" config --format json \
        > "$run/inputs/rendered.json" 2> "$run/logs/config.log"

    if [[ $operation == up ]]; then
        deployment_admit "$root" "$run/inputs/rendered.json" "$run" "$endpoint" "$revision"
    fi

    _deployment_snapshot before
    _deployment_facts inventory "$root" "$run/inputs/rendered.json" "$run/logs/containers.before.jsonl" "$run/inputs/provider.argv"
    mapfile -d '' -t providers < "$run/inputs/provider.argv"
    for provider in "${providers[@]}"; do
        mutation_pending=true
        _deployment_client stop --signal SIGTERM --timeout -1 "$provider" > "$run/logs/stop.log" 2>&1
        _deployment_client container inspect --format '{"Running":{{json .State.Running}},"ExitCode":{{json .State.ExitCode}}}' \
            "$provider" > "$run/inputs/provider-state.json" 2> "$run/logs/state.log"
        _deployment_facts require-stopped "$run/inputs/provider-state.json"
        mutation_pending=false
    done
    mutation_pending=true
    if [[ $operation == up ]]; then
        _deployment_client "${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 150 > "$run/logs/up.log" 2>&1
    else
        _deployment_client "${compose[@]}" down > "$run/logs/down.log" 2>&1
    fi
    mutation_pending=false
    printf '0\n' > "$run/logs/$operation.exit-status"
    printf '{"operation":"%s","compose_completed":true}\n' "$operation" > "$run/deployment.json"
    completed=true
    _deployment_snapshot after
    exit 0
}
