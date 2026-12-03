#!/usr/bin/env bash
# Call the shared acquisition owner; optional fifth argument retains engine inputs.

secs_acquire() {
    local _secs_mode=$1 _secs_image=$2 _secs_grants=$3 _secs_application=$4
    local _secs_retained_inputs=${5:-}
    case $_secs_mode in
        offline|online) ;;
        *) printf '%s\n' 'Cannot launch acquisition worker: select offline or online before the image and grant arrays.' >&2; return 2 ;;
    esac
    local _secs_root _secs_endpoint
    _secs_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P) || return 2
    python3 -I -S -B "$_secs_root/make/bootstrap/acquisition/acquisition_tool/source_update.py" verify --source-dir "$_secs_root/make/bootstrap/acquisition" || return $?
    if [[ $_secs_mode == online ]]; then
        source "$_secs_root/tools/network_interface.sh"
        select_network_interface || return $?
    fi
    _secs_endpoint=$(python3 -B "$_secs_root/tools/docker_context.py" --inherited-endpoint) || return $?
    source "$_secs_root/make/bootstrap/acquisition/acquisition_tool/owner.sh"
    _secs_acquisition_worker() {
        local _secs_worker_status
        if [[ $_secs_mode == online ]]; then
            acquisition_set_route "$SECS_SELECTED_INTERFACE" || return $?
        fi
        acquisition_worker "$_secs_mode" _secs_worker_status "$_secs_image" "$_secs_grants" "$_secs_application" || return $?
        return "$_secs_worker_status"
    }
    local -a _secs_scope=(--endpoint "$_secs_endpoint" --bootstrap-image "${SECS_BOOTSTRAP_IMAGE:?Pinned bootstrap image is required}")
    if [[ -n $_secs_retained_inputs ]]; then
        begin_retained_engine "$_secs_retained_inputs" || return $?
    fi
    if [[ -n ${SECS_RETIREMENT_RECEIPT:-} ]]; then
        _secs_scope+=(--retired-receipt "$SECS_RETIREMENT_RECEIPT")
    fi
    acquisition_scope "${_secs_scope[@]}" -- _secs_acquisition_worker
}
