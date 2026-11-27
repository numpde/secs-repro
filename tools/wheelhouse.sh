#!/usr/bin/env bash
# Run the pinned Wheelhouse in target Python, using the existing engine/network owners.

capture_wheelhouse() {
    local profile=$1 destination=$2
    shift 2
    mkdir -p "$destination/output"
    python3 -B tools/wheelhouse_inputs.py capture "$destination" \
        --repository "$REPOSITORY_ROOT" --pool "$wheelhouse_directory" --profile "$profile" "$@"
}

wheelhouse_run() {
    local image=$1 captured=$2 network=$3 pool_access=$4
    shift 4
    local identity
    identity=$(python3 -m deployment.rootless_access "$image") || return $?
    local -a grants=(--read-only --cap-drop ALL --security-opt no-new-privileges:true
        --pids-limit 128 --cpus 2 --memory 2g --memory-swap 2g
        --tmpfs /tmp:rw,nosuid,nodev,size=1g,mode=1777
        --env HOME=/tmp
        --mount "type=bind,src=$wheelhouse_directory,dst=/pool$pool_access"
        --mount "type=bind,src=$captured,dst=/input,readonly"
        --mount "type=bind,src=$captured/output,dst=/output"
        --entrypoint python)
    local -a application=(-I -S /input/wheelhouse.pyz "$@")
    begin_retained_engine "$stage"
    if [[ $network == online ]]; then
        source tools/acquisition.sh
        secs_acquire "$image" grants application
    else
        "$REPOSITORY_ROOT/tools/docker.sh" run --rm --pull never --network none \
            --user "$identity" "${grants[@]}" "$image" "${application[@]}"
    fi
    secs_engine_active=0
    unset SECS_RETIREMENT_RECEIPT
}

select_wheels() {
    local profile=$1 role=$2 image=$3
    local captured="$stage/$role"
    capture_wheelhouse "$profile" "$captured"
    wheelhouse_run "$image" "$captured" offline ,readonly \
        check --lock /input/wheelhouse.lock --pool /pool > "$captured/checked.json"
    python3 -B tools/wheelhouse_inputs.py map "$captured" --role "$role" > "$stage/$role.json"
    wheelhouse_run "$image" "$captured" offline ,readonly \
        check --lock /input/wheelhouse.lock --pool /pool \
        --destination-map /input/destinations.json --requirements /output/install.txt > /dev/null
    cp "$captured/output/install.txt" "$stage/$role.lock"
}
