#!/usr/bin/env bash
# Route, identity and grant policy over the common operation owner.

_acq_bundle_path() { (cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P); }


_acq_fail() {
    operation_worker_status=2
    printf -v operation_diagnostic '%s%s\n' "$operation_diagnostic" "$*"
    return 2
}

acquisition_project_ids() {
    if [[ $# -lt 5 ]]; then
        printf '%s\n' 'Identity projection requires an output array, count, endpoint, image and retirement receipt path.' >&2
        return 2
    fi
    local _acq_project_name=$1 _acq_project_count=$2 _acq_project_endpoint=$3 _acq_project_image=$4 _acq_project_receipt=$5
    shift 5
    if [[ ! $_acq_project_name =~ ^[a-zA-Z_][a-zA-Z_0-9]*$ || ! $_acq_project_count =~ ^[1-9][0-9]{0,2}$ ]] \
        || (( _acq_project_count > 512 )) || [[ -z $_acq_project_endpoint || -z $_acq_project_image ]]; then
        printf '%s\n' 'Identity projection requires an output array, 1 to 512 values, and an explicit endpoint and image.' >&2
        return 2
    fi
    # Bash locals are dynamically scoped; these names belong to this helper
    # and its native owner, so they cannot also name the caller's output.
    if [[ $_acq_project_name == _acq_project_* || $_acq_project_name == inference_* ]]; then
        printf '%s\n' 'Identity projection output names must not use the reserved _acq_project_ or inference_ prefixes.' >&2
        return 2
    fi
    local -n _acq_project_output=$_acq_project_name
    local -a _acq_project_candidates=()
    local _acq_project_in_scope=false _acq_project_bundle _acq_project_directory _acq_project_status=0
    local _acq_project_diagnostic= _acq_project_line= _acq_project_value
    if [[ -v _acq_active ]]; then
        case $_acq_active in
            true) _acq_project_in_scope=true ;;
            false) ;;
            *) printf '%s\n' 'Cannot map identity: acquisition scope state is invalid.' >&2; return 2 ;;
        esac
    fi
    if [[ $_acq_project_in_scope == true ]]; then
        if [[ ! -v _acq_endpoint || $_acq_project_endpoint != "$_acq_endpoint" ]]; then
            printf '%s\n' 'Identity projection endpoint must match its active acquisition scope.' >&2
            return 2
        fi
        operation_can_dispatch || { operation_worker_status=2; return 2; }
    fi
    local inference_retirement_confirmed=true inference_cancellation_status=0 inference_diagnostic=
    _acq_project_bundle=$(_acq_bundle_path) || return 2
    source "$_acq_project_bundle/tools/inference_native.sh"
    _acq_project_directory=$(umask 077; mktemp -d /tmp/acquisition-map.XXXXXXXX) || return 2
    if controller_native 'acquisition identity probe' untimed stdio bash -eu -c '
        output=$1; shift; umask 077; exec "$@" > "$output" 2> "$output.stderr"
    ' bash "$_acq_project_directory/output" python3 -I -S -B "$_acq_project_bundle/acquisition_tool/identity_main.py"         --endpoint "$_acq_project_endpoint" --image "$_acq_project_image"         "$@"         --retired-receipt "$_acq_project_directory/retired"; then :; else _acq_project_status=$?; fi
    _acq_project_diagnostic=$inference_diagnostic
    if [[ -s $_acq_project_directory/output.stderr ]]; then
        _acq_project_diagnostic+=$(<"$_acq_project_directory/output.stderr")
        _acq_project_diagnostic+=$'\n'
    fi
    if [[ $_acq_project_in_scope == true ]]; then operation_diagnostic+=$_acq_project_diagnostic; fi
    if ! "$inference_retirement_confirmed" || ! cmp -s "$_acq_project_directory/retired" <(printf 'retired\n'); then
        if [[ $_acq_project_in_scope == true ]]; then retain_operation=true; operation_worker_status=2; fi
        if [[ $_acq_project_in_scope == true ]]; then
            printf -v operation_diagnostic '%sCannot confirm identity probe retirement; retained evidence at %q.\n' "$operation_diagnostic" "$_acq_project_directory"
        else
            printf '%s' "$_acq_project_diagnostic" >&2
            printf 'Cannot confirm identity probe retirement; retained evidence at %q.\n' "$_acq_project_directory" >&2
        fi
        if [[ $inference_cancellation_status != 0 ]]; then
            if [[ $_acq_project_in_scope == true ]]; then
                exit "$inference_cancellation_status"
            fi
            return "$inference_cancellation_status"
        fi
        return 2
    fi
    if [[ $_acq_project_status == 0 && $inference_cancellation_status == 0 ]]; then
        IFS=' ' read -r -a _acq_project_candidates < "$_acq_project_directory/output" || _acq_project_status=2
        if [[ ${#_acq_project_candidates[@]} != "$_acq_project_count" ]]; then _acq_project_status=2; fi
        for _acq_project_value in "${_acq_project_candidates[@]}"; do
            if [[ ! $_acq_project_value =~ ^(0|[1-9][0-9]{0,9})$ ]] || (( _acq_project_value > 4294967294 )); then
                _acq_project_status=2
            fi
        done
        printf -v _acq_project_line '%s ' "${_acq_project_candidates[@]}"
        if ! cmp -s "$_acq_project_directory/output" <(printf '%s\n' "${_acq_project_line% }"); then
            _acq_project_status=2
        fi
        if [[ $_acq_project_status != 0 ]]; then
            _acq_project_diagnostic+=$'Identity probe output does not match the requested count of canonical Linux IDs.\n'
            if [[ $_acq_project_in_scope == true ]]; then
                operation_diagnostic+=$'Identity probe output does not match the requested count of canonical Linux IDs.\n'
            fi
        fi
    fi
    if [[ $inference_cancellation_status != 0 ]]; then _acq_project_status=$inference_cancellation_status; fi
    if rm -rf -- "$_acq_project_directory"; then :; else
        [[ $_acq_project_status != 0 ]] || _acq_project_status=2
    fi
    if [[ -n $_acq_project_receipt ]]; then
        if (umask 077; set -o noclobber; printf 'retired\n' > "$_acq_project_receipt"); then :; else
            [[ $_acq_project_status != 0 ]] || _acq_project_status=2
        fi
    fi
    if [[ $_acq_project_in_scope == false ]]; then printf '%s' "$_acq_project_diagnostic" >&2; fi
    if [[ $_acq_project_in_scope == true && ( $_acq_project_status == 129 || $_acq_project_status == 130 || $_acq_project_status == 143 ) ]]; then
        exit "$_acq_project_status"
    fi
    [[ $_acq_project_status == 0 ]] || return "$_acq_project_status"
    _acq_project_output=("${_acq_project_candidates[@]}")
}

acquisition_map_owner() {
    [[ $# == 3 || $# == 5 ]] || {
        printf '%s\n' 'Identity mapping requires output names, an image, and optionally a host UID and GID pair.' >&2
        return 2
    }
    local _acq_uid_name=$1 _acq_gid_name=$2 _acq_map_image=$3
    local _acq_host_uid _acq_host_gid _acq_map_in_scope=false _acq_map_endpoint
    local -a _acq_owner_values=()
    if [[ $# == 3 ]]; then
        _acq_host_uid=$(id -u) || return "$?"
        _acq_host_gid=$(id -g) || return "$?"
    else
        _acq_host_uid=$4
        _acq_host_gid=$5
        [[ -n $_acq_host_uid && -n $_acq_host_gid ]] || {
            printf '%s\n' 'Identity mapping requires a nonempty host UID and GID pair.' >&2
            return 2
        }
    fi
    # Keep probe diagnostics and cancellation attached to the calling scope.
    if [[ -v _acq_active ]]; then
        case $_acq_active in
            true) _acq_map_in_scope=true ;;
            false) ;;
            *) printf '%s\n' 'Cannot map identity: acquisition scope state is invalid.' >&2; return 2 ;;
        esac
    fi
    if "$_acq_map_in_scope"; then
        [[ -v _acq_endpoint ]] || {
            printf '%s\n' 'Identity mapping requires the active scope endpoint.' >&2
            return 2
        }
        _acq_map_endpoint=$_acq_endpoint
    else
        [[ -v NMR_SELECTED_DOCKER_ENDPOINT ]] || {
            printf '%s\n' 'Identity mapping requires an explicitly selected endpoint.' >&2
            return 2
        }
        _acq_map_endpoint=$NMR_SELECTED_DOCKER_ENDPOINT
    fi
    [[ -n $_acq_map_endpoint ]] || { printf '%s\n' 'Identity mapping requires an explicitly selected endpoint.' >&2; return 2; }
    acquisition_project_ids _acq_owner_values 2 "$_acq_map_endpoint" "$_acq_map_image" '' \
        --host-uid "$_acq_host_uid" --host-gid "$_acq_host_gid" || return "$?"
    printf -v "$_acq_uid_name" '%s' "${_acq_owner_values[0]}"
    printf -v "$_acq_gid_name" '%s' "${_acq_owner_values[1]}"
}

_acq_ready() {
    local _acq_ready_role=$1 _acq_ready_file=$2 _acq_ready_cid=${_acq_cids[$1]} _acq_ready_status=0
    local _acq_log_status=0 _acq_ready_reason= _acq_ready_explanation='readiness observation did not complete'
    local _acq_ready_directory=$operation_directory/$1
    mkdir -m 700 -- "$_acq_ready_directory" || return 2
    operation_metadata "$_acq_ready_directory/start" start "$_acq_ready_cid" || return "$?"
    operation_call "acquisition $_acq_ready_role readiness" 30 stdio bash -eu -c '
        ready=$1 directory=$2 cid=$3 bundle=$4; shift 4; umask 077; ulimit -f 4
        for _ in {1..100}; do
            if [[ -f "$ready" && ! -L "$ready" && -s "$ready" ]]; then exit 0; fi
            if "$@" inspect --format "{{.State.Running}}" "$cid" > "$directory/state" 2> "$directory/state.stderr"; then :; else
                status=$?
                printf "inspect-failed %s\n" "$status" > "$directory/readiness-reason"
                exit 2
            fi
            if cmp -s "$directory/state" <(printf "%s\n" false); then
                printf "stopped\n" > "$directory/readiness-reason"
                exit 2
            fi
            if ! cmp -s "$directory/state" <(printf "%s\n" true); then
                printf "invalid-state\n" > "$directory/readiness-reason"
                exit 2
            fi
            sleep 0.05
        done
        printf "checks-exhausted\n" > "$directory/readiness-reason"
        exit 2
    ' bash "$_acq_ready_file" "$_acq_ready_directory" "$_acq_ready_cid" "$_acq_bundle" "${engine[@]}" || _acq_ready_status=$?
    if [[ $_acq_ready_status != 0 ]]; then
        operation_preserve_private=true
        # Publish only the authored reason, never raw engine output.
        if operation_private_receipt "$_acq_ready_directory/readiness-reason"; then
            _acq_ready_reason=$(<"$_acq_ready_directory/readiness-reason")
            case $_acq_ready_reason in
                stopped) _acq_ready_explanation='container stopped before becoming ready' ;;
                invalid-state) _acq_ready_explanation='container running state could not be verified' ;;
                checks-exhausted) _acq_ready_explanation='container did not become ready after 100 checks' ;;
                *)
                    if [[ $_acq_ready_reason =~ ^inspect-failed\ ([0-9]{1,3})$ ]]; then
                        _acq_ready_explanation="container running state could not be verified (inspect status ${BASH_REMATCH[1]})"
                    fi ;;
            esac
        fi
        _acq_fail "Cannot start acquisition: $_acq_ready_role readiness failed: $_acq_ready_explanation (status $_acq_ready_status)."
        # Only a retired observation permits another native command. Log
        # collection is secondary and cannot replace the readiness failure.
        if "$inference_retirement_confirmed" && ! "$retain_operation"; then
            operation_metadata "$_acq_ready_directory/logs" logs --tail 80 "$_acq_ready_cid" || _acq_log_status=$?
            if (umask 077; printf '%s\n' "$_acq_log_status" > "$_acq_ready_directory/log-status"); then :; else
                _acq_fail "Cannot save acquisition $_acq_ready_role log retrieval status."
            fi
            if [[ $_acq_log_status != 0 ]]; then
                _acq_fail "Cannot collect complete acquisition $_acq_ready_role logs (status $_acq_log_status)."
            fi
        fi
        return "$_acq_ready_status"
    fi
    operation_private_receipt "$_acq_ready_file"
}

acquisition_set_route() {
    [[ -v _acq_active && $_acq_active == true ]] || return 2
    [[ $# == 1 && -n $1 ]] || return 2
    [[ -z $_acq_route || $_acq_route == "$1" ]] || { _acq_fail 'Cannot change route in an active acquisition scope.'; return 2; }
    _acq_route=$1
}

_acq_scope_identity() {
    [[ -z $_acq_scope_uid ]] || return 0
    # Mapping belongs to the selected engine's default user namespace. All
    # scope containers use that policy; application images need no interpreter.
    acquisition_map_owner _acq_scope_uid _acq_scope_gid "$_acq_bootstrap_image"
}

_acq_capture_resolver() {
    # Proxy transport owns DNS selection; interface DNS capture does not apply.
    if [[ $_acq_route == *://* ]]; then
        : > "$1"
    else
        operation_call 'acquisition resolver capture' 10 stdio python3 -I -S -B "$_acq_bundle/acquisition_tool/dns.py" \
            --interface "$_acq_route" --output "$1"
    fi
}

_acq_start_route() {
    if [[ -v '_acq_cids[relay]' ]]; then
        [[ -n ${_acq_cids[relay]} ]] || return 2
        [[ -n $_acq_port ]] || {
            _acq_fail 'Cannot reuse acquisition route: relay setup did not complete.'
            return 2
        }
        return 0
    fi
    [[ -n $_acq_route ]] || { _acq_fail 'Select an explicit acquisition route before online work.'; return 2; }
    _acq_scope_identity || { operation_worker_status=2; return 2; }
    _acq_capture_resolver "$operation_directory/resolv.conf" || { operation_worker_status=2; return 2; }
    mkdir -m 700 -- "$operation_directory/gateway-socket" "$operation_directory/gateway-ready" "$operation_directory/relay-ready" || return 2
    local -a _acq_base_options=(--pull never --read-only --user "$_acq_scope_uid:$_acq_scope_gid"
        --cap-drop ALL --security-opt no-new-privileges:true --cpus 1 --memory 128m --memory-swap 128m --pids-limit 64
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=16m --env PROVIDER_CORE_IN_CONTAINER=1
        --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/bootstrap
        --mount "type=bind,src=$_acq_bundle,dst=/bootstrap,readonly" --entrypoint python3)
    local -a _acq_gateway_options=("${_acq_base_options[@]}" --network host
        --mount "type=bind,src=$operation_directory/gateway-socket,dst=/gateway"
        --mount "type=bind,src=$operation_directory/gateway-ready,dst=/ready")
    _acq_gateway_options+=(--mount "type=bind,src=$operation_directory/resolv.conf,dst=/gateway-resolv.conf,readonly")
    local -a _acq_gateway_args=(-P -B -m acquisition_tool.gateway --route "$_acq_route"
        --resolver-file /gateway-resolv.conf
        --unix-socket /gateway/proxy.sock --ready-file /ready/socket)
    operation_create "${_acq_gateway_options[@]}" "$_acq_bootstrap_image" "${_acq_gateway_args[@]}" || return "$?"
    _acq_cids[gateway]=$operation_container
    _acq_ready gateway "$operation_directory/gateway-ready/socket" || return "$?"
    cmp -s "$operation_directory/gateway-ready/socket" <(printf '/gateway/proxy.sock\n')         && [[ -S $operation_directory/gateway-socket/proxy.sock ]] || { _acq_fail 'Gateway Unix readiness is invalid.'; return 2; }
    local -a _acq_relay_options=("${_acq_base_options[@]}" --network none
        --mount "type=bind,src=$operation_directory/gateway-socket,dst=/gateway,readonly"
        --mount "type=bind,src=$operation_directory/relay-ready,dst=/ready")
    local -a _acq_relay_args=(-P -B -m provider_core.bound_http_proxy --relay-socket /gateway/proxy.sock --port 0 --ready-file /ready/port)
    operation_create "${_acq_relay_options[@]}" "$_acq_bootstrap_image" "${_acq_relay_args[@]}" || return "$?"
    _acq_cids[relay]=$operation_container
    _acq_ready relay "$operation_directory/relay-ready/port" || return "$?"
    local _acq_candidate_port
    IFS= read -r _acq_candidate_port < "$operation_directory/relay-ready/port" || return 2
    [[ $_acq_candidate_port =~ ^[1-9][0-9]{0,4}$ && $_acq_candidate_port -le 65535 ]] \
        && cmp -s "$operation_directory/relay-ready/port" <(printf '%s\n' "$_acq_candidate_port") \
        || { _acq_fail 'Relay readiness is not one port.'; return 2; }
    docker_inspect_container_network_running "$operation_directory/relay/mode" "${_acq_cids[relay]}" || return "$?"
    cmp -s "$operation_directory/relay/mode" <(printf '%s %s\n' none true) || {
        operation_preserve_private=true
        _acq_fail 'Cannot start acquisition: relay network and running state could not be verified.'
        return 2
    }
    # Publish the usable route only after every initial setup check succeeds.
    _acq_port=$_acq_candidate_port
}

acquisition_worker() {
    local _acq_budget=untimed _acq_container_user= _acq_user_part _acq_timeout_set=false
    [[ $# -gt 0 ]] || return 2
    while [[ ${1-} == --timeout || ${1-} == --container-user ]]; do
        [[ $# -ge 2 ]] || return 2
        if [[ $1 == --timeout ]]; then
            [[ $_acq_timeout_set == false ]] || return 2
            _acq_timeout_set=true
            _acq_budget=$2
        else
            [[ -z $_acq_container_user && $2 == *:* && ${2#*:} != *:* ]] || return 2
            _acq_container_user=$2
            for _acq_user_part in "${2%%:*}" "${2#*:}"; do
                if [[ ! $_acq_user_part =~ ^(0|[1-9][0-9]{0,9})$ ]] || (( _acq_user_part > 4294967294 )); then
                    _acq_fail 'Worker container user requires a canonical numeric UID:GID pair.'; return 2
                fi
            done
        fi
        shift 2
    done
    [[ $# == 5 ]] || return 2
    [[ -v _acq_active && $_acq_active == true ]] || return 2
    local _acq_mode=$1 _acq_result_name=$2 _acq_image=$3 _acq_create_name=$4 _acq_app_name=$5
    local _acq_token _acq_attach_status=0 _acq_running _acq_exit _acq_extra
    local -n _acq_create_ref=$_acq_create_name _acq_app_ref=$_acq_app_name
    [[ $_acq_result_name =~ ^[A-Za-z_][A-Za-z0-9_]*$ && $_acq_result_name != _acq_* ]] || return 2
    [[ $_acq_mode == offline || $_acq_mode == online ]] || return 2
    for _acq_token in "${_acq_create_ref[@]}"; do
        case "$_acq_token" in
            --network|--network=*|--net|--net=*|--cidfile|--cidfile=*|--user|--user=*|--userns|--userns=*)
                _acq_fail 'Worker creation network, user namespace, user and CID belong to the acquisition owner.'; return 2 ;;
        esac
    done
    if [[ -z $_acq_container_user || $_acq_mode == online ]]; then
        _acq_scope_identity || { operation_worker_status=2; return 2; }
    fi
    # Execution identity is an explicit container grant. Mapping still owns the
    # scope's helpers and remains the worker default for host-owned outputs.
    local -a _acq_worker_options=(--pull never --user "${_acq_container_user:-$_acq_scope_uid:$_acq_scope_gid}" "${_acq_create_ref[@]}")
    if [[ $_acq_mode == online ]]; then
        _acq_start_route || { operation_worker_status=2; return 2; }
        _acq_worker_options+=(--network "container:${_acq_cids[relay]}"
            --env "HTTP_PROXY=http://127.0.0.1:$_acq_port" --env "HTTPS_PROXY=http://127.0.0.1:$_acq_port"
            --env "http_proxy=http://127.0.0.1:$_acq_port" --env "https_proxy=http://127.0.0.1:$_acq_port"
            --env NO_PROXY= --env no_proxy= --env ALL_PROXY= --env all_proxy=)
    else
        _acq_worker_options+=(--network none)
    fi
    _acq_sequence=$((_acq_sequence + 1))
    local _acq_worker_role=worker-$_acq_sequence
    mkdir -m 700 -- "$operation_directory/$_acq_worker_role" || return 2
    operation_create "${_acq_worker_options[@]}" "$_acq_image" "${_acq_app_ref[@]}" || { operation_worker_status=2; return 2; }
    _acq_cids[$_acq_worker_role]=$operation_container
    docker_inspect_container_network "$operation_directory/$_acq_worker_role/mode" "${_acq_cids[$_acq_worker_role]}" || { operation_worker_status=2; return 2; }
    local _acq_expected_mode=none
    [[ $_acq_mode != online ]] || _acq_expected_mode=container:${_acq_cids[relay]}
    cmp -s "$operation_directory/$_acq_worker_role/mode" <(printf '%s\n' "$_acq_expected_mode") || { operation_worker_status=2; return 2; }
    operation_attach "${_acq_cids[$_acq_worker_role]}" "$_acq_budget" || { operation_worker_status=2; return 2; }
    _acq_exit=$operation_attached_status
    if ! operation_remove "${_acq_cids[$_acq_worker_role]}"; then
        operation_worker_status=2
        if [[ $_acq_exit != 0 ]]; then
            printf -v operation_diagnostic '%sWorker %s exited with status %s before its removal failed.\n' \
                "$operation_diagnostic" "${_acq_cids[$_acq_worker_role]}" "$_acq_exit"
            return "$_acq_exit"
        fi
        return 2
    fi
    printf -v "$_acq_result_name" '%s' "$_acq_exit"
}

acquisition_scope() {
    [[ ${_acq_active-false} == false && ${operation_active-false} == false ]] || {
        printf '%s\n' 'Cannot start acquisition: another operation is still active.' >&2
        return 2
    }
    # Bash may unwind function locals before EXIT. Only domain state stays here;
    # the common operation retains its own process-global cleanup authority.
    declare -g _acq_endpoint= _acq_bootstrap_image= _acq_retired_receipt=
    # Admit the scope arguments before preparing a client or replacing traps.
    while [[ $# != 0 ]]; do
        case $1 in
            --endpoint|--bootstrap-image|--retired-receipt)
                [[ $# -ge 2 ]] || {
                    printf 'Cannot start acquisition: %s requires a value.\n' "$1" >&2
                    return 2
                }
                case $1 in
                    --endpoint) _acq_endpoint=$2 ;;
                    --bootstrap-image) _acq_bootstrap_image=$2 ;;
                    --retired-receipt) _acq_retired_receipt=$2 ;;
                esac
                shift 2 ;;
            --) shift; break ;;
            *) printf '%s\n' 'Cannot start acquisition: unknown scope option.' >&2; return 2 ;;
        esac
    done
    [[ -n $_acq_endpoint && -n $_acq_bootstrap_image && $# != 0 ]] || {
        printf '%s\n' 'Cannot start acquisition: provide --endpoint, --bootstrap-image and a callback after --.' >&2
        return 2
    }
    declare -g _acq_bundle= _acq_route= _acq_port= _acq_sequence=0 _acq_active=false _acq_scope_uid= _acq_scope_gid=
    declare -g _acq_compose_directory= _acq_compose_port=1 _acq_compose_topology=
    declare -ga _acq_compose=()
    declare -gA _acq_cids=()
    _acq_bundle=$(_acq_bundle_path) || return 2
    source "$_acq_bundle/tools/container_operation.sh"
    source "$_acq_bundle/acquisition_tool/compose.sh"
    _acq_compose_topology=$_acq_bundle/compose/acquisition.yml
    [[ -f $_acq_compose_topology ]] || _acq_compose_topology=$_acq_bundle/../compose/acquisition.yml
    if operation_begin_scope "$_acq_endpoint" "$_acq_retired_receipt"; then :; else
        local preparation_status=$?
        if [[ ${operation_active-false} == true ]]; then operation_finish "$preparation_status" || :; fi
        return "$preparation_status"
    fi
    _acq_active=true
    "$@"
    local callback_status=$?
    local final_status=0
    operation_finish "$callback_status" || final_status=$?
    if ! "$operation_active"; then _acq_active=false; fi
    return "$final_status"
}
