#!/usr/bin/env bash
# One offline preflight: the acquisition scope owns mapping, worker and retirement.
set -euo pipefail
bundle=$1 endpoint=$2 prefix=$3 receipt=$4
mapfile -d '' -t images < "$prefix.image"
mapfile -d '' -t options < "$prefix.options"
mapfile -d '' -t grants < "$prefix.grants"
mapfile -d '' -t application < "$prefix.application"
source "$bundle/acquisition_tool/owner.sh"
probe() {
    local status
    acquisition_worker "${options[@]}" offline status "${images[0]}" grants application || return "$?"
    return "$status"
}
acquisition_scope --endpoint "$endpoint" --bootstrap-image "${images[0]}" \
    --retired-receipt "$receipt" -- probe
