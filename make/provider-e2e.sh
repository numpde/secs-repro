#!/usr/bin/env bash
# Exercise the real API session and native reader/model with the small fixture
# index. The shared operation owns both ephemeral containers and their inputs.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$root"
export NMR_SELECTED_DOCKER_ENDPOINT=$1
source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
source "${HUB_RELEASE_ROOT:?Run through make}/tools/image_build.sh"
operation_begin "$root" test provider-e2e tests.json
run=$operation_record_run
operation_call 'capture SECS fixture source' untimed stdio python3 -I -S -B \
    "${HUB_RELEASE_ROOT:?Run through make}/hub/image_build.py" source "$root" "$run" \
    tests/e2e tests/fixtures tools/materialize_molformer_cache.py molformer.lock.toml
fixture=$run/inputs/repository
stage=$run/inputs/e2e
mkdir -m 700 "$stage" "$stage/socket" "$stage/state"
touch "$stage/socket/.owner-session.lock"
chmod 600 "$stage/socket/.owner-session.lock"
image_current_inputs provider
package_project current-image "$root" "$run" provider "$NMR_SELECTED_DOCKER_ENDPOINT" \
    > "$run/inputs/provider.id"
image_current_inputs packages-cpu
package_project current-image "$root" "$run" packages-cpu "$NMR_SELECTED_DOCKER_ENDPOINT" \
    > "$run/inputs/worker.id"
provider=$(< "$run/inputs/provider.id") worker=$(< "$run/inputs/worker.id")
operation_host_identity "$run/inputs/hub" "$provider" /usr/local/bin/python "$(id -u)" "$(id -g)"
provider_user=$operation_host_uid:$operation_host_gid
operation_host_identity "$run/inputs/hub" "$worker" /usr/local/bin/python "$(id -u)" "$(id -g)"
worker_user=$operation_host_uid:$operation_host_gid
checkpoint=$(realpath -e -- "$2")
operation_call 'capture fixture checkpoint identity' untimed stdio cp -- "$checkpoint/manifest.json" "$run/inputs/checkpoint.manifest.json"
operation_create --init --pull never --network none --read-only --user "$worker_user" \
    --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 64 --cpus 2 --memory 3g --memory-swap 3g \
    --log-driver json-file --log-opt max-size=1m --log-opt max-file=1 --log-opt compress=false \
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
    --tmpfs "/run/config/worker:rw,nosuid,nodev,noexec,size=64k,uid=$operation_host_uid,gid=$operation_host_gid,mode=0700" \
    --tmpfs /modules:rw,nosuid,nodev,noexec,size=16m,mode=1777 \
    --env SECS_WORKER_DEVICE=cpu --env HF_HUB_CACHE=/cache/hub --env HF_HUB_OFFLINE=1 \
    --env TRANSFORMERS_OFFLINE=1 --env HF_MODULES_CACHE=/modules --env PYTHONDONTWRITEBYTECODE=1 \
    --env OMP_NUM_THREADS=2 --env OPENBLAS_NUM_THREADS=2 --env MKL_NUM_THREADS=2 --env TORCHINDUCTOR_CACHE_DIR=/tmp/torchinductor \
    --mount "type=bind,src=$fixture/molformer.lock.toml,dst=/input/molformer.lock.toml,readonly" \
    --mount "type=bind,src=$fixture/tools/materialize_molformer_cache.py,dst=/opt/materialize.py,readonly" \
    --mount "type=bind,src=$root/cache/molformer,dst=/cache,readonly" \
    --mount "type=bind,src=$checkpoint,dst=/checkpoint,readonly" \
    --mount "type=bind,src=$run/inputs/checkpoint.manifest.json,dst=/checkpoint/manifest.json,readonly" \
    --mount "type=bind,src=$stage/socket,dst=/run/secs/worker" --entrypoint /bin/sh "$worker" \
    -eu -c 'python -P /opt/materialize.py --verify-only --lock /input/molformer.lock.toml --output /cache;
        mkdir -m 700 /tmp/native-scratch /tmp/native-status;
        printf "device = \"cpu\"\nmock_index = true\n" > /run/config/worker/worker.toml;
        chmod 600 /run/config/worker/worker.toml;
        exec python -I -m provider_core.runner --role secs --socket /run/secs/worker/worker.sock \
            --scratch /tmp/native-scratch --status-directory /tmp/native-status --owner-session-lifetime --source-cache \
            --startup-seconds 2 --terminate-seconds 2 --kill-seconds 2 --cleanup-seconds 2 \
            -- python -I -B -m provider_core.process_worker'
native_container=$operation_container
printf '%s\n' "$native_container" > "$run/inputs/native-container.id"
operation_call 'start fixture native host' 30 stdio "${engine[@]}" start "$native_container"
operation_run untimed --init --pull never --network none --read-only --user "$provider_user" \
    --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 64 --cpus 1 --memory 512m --memory-swap 512m \
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
    --mount "type=bind,src=$fixture/tests/e2e,dst=/tests/e2e,readonly" \
    --mount "type=bind,src=$fixture/tests/fixtures,dst=/fixtures,readonly" \
    --mount "type=bind,src=$stage/socket,dst=/run/secs/worker,readonly" \
    --mount "type=bind,src=$stage/state,dst=/state" --entrypoint python "$provider" \
    -m unittest discover -v -s /tests/e2e -p test_provider_e2e.py
checkpoint_hash=$(sha256sum "$run/inputs/checkpoint.manifest.json")
molformer_hash=$(sha256sum "$fixture/molformer.lock.toml")
printf '{"checkpoint_manifest_sha256":"%s","molformer_lock_sha256":"%s","images":[{"profile":"provider","id":"%s"},{"profile":"packages-cpu","id":"%s"}]}\n' \
    "${checkpoint_hash%% *}" "${molformer_hash%% *}" "$provider" "$worker" > "$run/tests.json"
