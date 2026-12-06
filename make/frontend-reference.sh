#!/usr/bin/env bash
# Prepare the locked frontend/npm environment and scientific producer facts.
# Git, acquisition and publication use shared owners; the ordinary declared
# build consumes this prepared environment and these scientific producer facts.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$root"
endpoint=$1 route=$2
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
bundle=${HUB_RELEASE_ROOT:?Run through make}
source "$bundle/tools/container_operation.sh"
operation_begin --exclusive "$root" frontend-prepare reference frontend.json
run=$operation_record_run
mkdir -m 700 "$run/outputs"
operation_call 'capture frontend reference recipe' untimed stdio python3 -I -S -B "$bundle/hub/image_build.py" source "$root" "$run" \
    compose/images.yaml contracts/upstream/frontend_reference.json containers/frontend-reference/Dockerfile \
    containers/frontend-reference/Dockerfile.dockerignore tools/generate_frontend_reference.ts \
    tools/generate_secs_input_references.mjs tools/frontend_reference_lock.py
recipe=$run/inputs/repository
operation_call 'read frontend source identity' 30 stdio python3 -B "$recipe/tools/frontend_reference_lock.py" \
    values "$recipe/contracts/upstream/frontend_reference.json" > "$run/inputs/source.values"
mapfile -t reference < "$run/inputs/source.values"
operation_call 'select acquired Node image' 30 stdio python3 -I -S -B "$bundle/hub/image_build.py" \
    acquired-image "$root" "$endpoint" "${reference[0]}" > "$run/inputs/node.id"
operation_call 'select acquired identity bootstrap' 30 stdio python3 -I -S -B "$bundle/hub/image_build.py" \
    acquired-image "$root" "$endpoint" \
    docker.io/library/python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d \
    > "$run/inputs/bootstrap.id"
node_image=$(< "$run/inputs/node.id") bootstrap_image=$(< "$run/inputs/bootstrap.id")
operation_call 'read declared reference environment' 30 stdio "${engine[@]}" compose \
    --project-directory "$recipe" --env-file /dev/null -f "$recipe/compose/images.yaml" config --no-path-resolution --format json \
    > "$run/inputs/declaration.json"
operation_call 'bind scientific reference facts' 30 stdio python3 -B "$recipe/tools/frontend_reference_lock.py" \
    prepared-facts "$recipe" "$run"
operation_call --controller 'acquire pinned frontend source' untimed stdio \
    env PYTHONPATH="$run/inputs/hub" python3 -P -S -B -m acquisition_tool.source_download git \
    --interface "$route" --repository "${reference[2]}" --revision "${reference[1]}" --destination "$run/outputs/source" \
    > "$run/logs/git-source.log" 2>&1
mkdir -m 700 "$run/outputs/npm"
operation_call --controller --acquisition-receipt "$run/logs/npm.retired" 'prepare locked npm environment' untimed stdio \
    bash "$bundle/tools/acquire.sh" "$endpoint" "$node_image" "$route" \
    --bootstrap-image "$bootstrap_image" --retired-receipt "$run/logs/npm.retired" \
    --init --read-only --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 256 --cpus 2 --memory 4g --memory-swap 4g \
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=2g,mode=1777 --env HOME=/tmp \
    --mount "type=bind,src=$run/outputs/source,dst=/frontend,readonly" \
    --mount "type=bind,src=$run/outputs/npm,dst=/output" --workdir /output --entrypoint /bin/sh -- \
    -eu -c 'cp /frontend/package.json /frontend/package-lock.json /output/; exec npm ci --ignore-scripts --omit=dev --cache /tmp/npm' \
    > "$run/logs/npm.log" 2>&1
