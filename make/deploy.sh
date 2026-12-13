#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/deployment.sh"
deployment_compose_argv() {
    local root=$1 deployment=$2 output=$3
    deployment_plan python3 -B -m make.deployment compose-argv \
        "$root" "$deployment" "$output"
}

deployment_admit() {
    local root=$1 rendered=$2 run=$3 endpoint=$4 revision=$5
    local -a images=()
    deployment_plan python3 -B -m make.deployment images "$rendered" "$run/inputs/images.argv"
    mapfile -d '' -t images < "$run/inputs/images.argv"
    deployment_images "$run/inputs/image-facts.json" "${images[@]}"
    # Preserve SECS's app-owned projection and native source-capacity checks.
    deployment_plan python3 -B -m make.deployment projection \
        "$rendered" "$run/inputs/projection"
    deployment_probe projection
    deployment_plan python3 -B -m make.deployment native \
        "$rendered" "$run/inputs/native" "$run/logs/projection.stdout"
    if [[ -s $run/inputs/native.image ]]; then
        deployment_probe native
        deployment_plan python3 -B -m make.deployment require-capacity "$run/logs/native.stdout"
    fi

    deployment_plan python3 -B -m make.deployment config-probe \
        "$rendered" "$run/inputs/image-facts.json" "$run/inputs"
    deployment_probe provider
    if [[ -f $run/inputs/worker.image ]]; then
        deployment_probe worker
    fi
}

deployment_run "$root" "$@"
