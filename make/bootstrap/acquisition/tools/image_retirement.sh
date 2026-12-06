#!/usr/bin/env bash
# Remove obsolete images using the shared command and cleanup owner.
# Python compares build records with Docker metadata and selects candidate IDs.
# This shell rechecks each candidate and asks Docker to remove it without force.
# Commands stay here so cancellation and cleanup use the existing shell owner.
# A repository may supply its image-ownership facts through retirement_facts.
retirement_tools=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)

# Bound metadata written by an engine client without limiting later cleanup.
retirement_read() {
    local description=$1
    shift
    operation_call "$description" 30 stdio bash -eu -c 'ulimit -f 2048; exec "$@"' bash "$@"
}

retirement_facts() {
    operation_call 'render image declarations' 30 stdio "${engine[@]}" compose \
        --project-directory "$retirement_root" --env-file /dev/null \
        -f "$retirement_root/compose/images.yaml" config --no-path-resolution --format json \
        > "$retirement_run/inputs/declaration.json"
    operation_call 'select owned image outputs' 30 stdio python3 -I -S -B \
        "$retirement_tools/image_retirement.py" facts "$retirement_run" "$retirement_root" "$NMR_SELECTED_DOCKER_ENDPOINT"
}

retirement_inspect() {
    retirement_read 'inspect exact image' "${engine[@]}" image inspect --format \
        '{"Id":{{json .Id}},"Labels":{{json (index .Config "Labels")}},"RepoTags":{{json .RepoTags}},"RepoDigests":{{json .RepoDigests}}}' "$1"
}

image_retirement_run() {
    set -euo pipefail
    umask 077
    local retirement_root=$1 endpoint=$2 automatic=${3-false} begin_status identifier
    local retirement_run
    local -a identifiers=() candidates=()
    export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
    source "$retirement_tools/container_operation.sh"
    # Do not wrap the complete function in if/||: that disables failure exit.
    if operation_begin --exclusive "$retirement_root" retire images retirement.json; then :; else
        begin_status=$?
        if [[ $automatic == true && $begin_status == 75 ]]; then return 0; fi
        return "$begin_status"
    fi
    retirement_root=$operation_project_root retirement_run=$operation_record_run
    operation_call 'admit settled image owners' 30 stdio python3 -I -S -B \
        "$retirement_tools/image_retirement.py" guard "$retirement_run" "$retirement_root" "$endpoint"
    retirement_read 'inventory engine images' "${engine[@]}" image ls --all --quiet --no-trunc \
        > "$retirement_run/inputs/image-ids"
    mapfile -t identifiers < "$retirement_run/inputs/image-ids"
    : > "$retirement_run/inputs/images.jsonl"
    for identifier in "${identifiers[@]}"; do
        [[ $identifier =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
        retirement_inspect "$identifier" >> "$retirement_run/inputs/images.jsonl"
    done
    retirement_facts > "$retirement_run/inputs/ownership.json"
    operation_call 'select obsolete image IDs' 30 stdio python3 -I -S -B \
        "$retirement_tools/image_retirement.py" select "$retirement_run" "$retirement_run/inputs/images.jsonl" \
        > "$retirement_run/inputs/candidates"
    mapfile -t candidates < "$retirement_run/inputs/candidates"
    for identifier in "${candidates[@]}"; do
        [[ -n $identifier ]] || continue
        retirement_read 'inspect image borrowers' "${engine[@]}" ps --all --quiet --no-trunc \
            --filter "ancestor=$identifier" > "$retirement_run/inputs/borrowers"
        [[ ! -s $retirement_run/inputs/borrowers ]] || continue
        retirement_inspect "$identifier" > "$retirement_run/inputs/current-image.jsonl"
        retirement_facts > "$retirement_run/inputs/ownership.json"
        operation_call 'recheck image eligibility' 30 stdio python3 -I -S -B \
            "$retirement_tools/image_retirement.py" select "$retirement_run" "$retirement_run/inputs/current-image.jsonl" \
            > "$retirement_run/inputs/eligible"
        [[ $(< "$retirement_run/inputs/eligible") == "$identifier" ]] || continue
        operation_call --effect 'remove exact obsolete image' 30 stdio "${engine[@]}" image rm --no-prune "$identifier" \
            >> "$retirement_run/logs/removals.log" 2>&1
        operation_effect_pending=false
        operation_call 'record removed image' 30 stdio python3 -I -S -B \
            "$retirement_tools/image_retirement.py" removed "$retirement_run" "$identifier"
    done
    operation_success='Image retirement completed; current selections, aliases and container borrowers remain protected.'
    exit 0
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then image_retirement_run "$@"; fi
