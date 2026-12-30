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
    local rendered=$2 run=$3
    deployment_plan python3 -B -m make.deployment prepare \
        "$rendered" "$run/inputs"
    deployment_probe projection
    deployment_plan python3 -B -m make.deployment native \
        "$rendered" "$run/inputs/native" "$run/logs/projection.stdout"
    if [[ ! -f $run/inputs/native.skip ]]; then
        deployment_probe native
        deployment_plan python3 -B -m make.deployment require-capacity "$run/logs/native.stdout"
    fi

    deployment_probe provider
    if [[ ! -f $run/inputs/worker.skip ]]; then
        deployment_probe worker
    fi
}

deployment_run "$root" "$@"
