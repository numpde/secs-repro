#!/usr/bin/env bash
# Checkpoint recipes share the same Compose project, volume and selected engine.

source "$(dirname -- "${BASH_SOURCE[0]}")/operator.sh" "$1"

weights_compose() {
    "${docker[@]}" compose --project-directory "$operator_root" --env-file /dev/null \
        -f "$operator_root/compose/weights.yaml" -f "$operator_root/model/weights.yaml" "$@"
}

weights_run() {
    weights_compose run --rm --no-deps -T "$@"
}

# Python prepares declarations only; this shell joins the actual acquisition owner.
weights_download() (
    local route=$1 run= active=false status=0 image revision
    local bundle="$operator_root/make/bootstrap/acquisition"
    local -a work=(python3 -B "$bundle/tools/work.py" --root "$operator_root")
    umask 077
    weights_finish() {
        local result=$1 publication=0
        trap - EXIT
        if [[ -n $run ]]; then
            if ! "$active"; then
                "${work[@]}" fail "$run" --exit-status "$result" || publication=$?
            elif [[ $inference_retirement_confirmed == true && -f $run/inputs/retired && ! -L $run/inputs/retired ]] \
                && cmp -s "$run/inputs/retired" <(printf 'retired\n'); then
                if [[ $result == 0 ]]; then
                    "${work[@]}" complete "$run" || publication=$?
                else
                    "${work[@]}" fail "$run" --exit-status "$result" || publication=$?
                fi
            else
                printf 'Checkpoint acquisition retirement is unconfirmed; inspect retained run %s.\n' "$run" >&2
                [[ $result != 0 ]] || result=1
            fi
        fi
        [[ $result != 0 ]] || result=$publication
        exit "$result"
    }
    trap 'weights_finish $?' EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    revision=$(git -C "$operator_root" rev-parse --verify HEAD)
    run=$("${work[@]}" begin --operation weights-download --profile checkpoints \
        --engine "$docker_host" --revision "$revision" --output weights.json)
    weights_compose config --format json > "$run/inputs/compose.json"
    "${docker[@]}" buildx bake -f "$operator_root/compose/images.yaml" --print provider > "$run/inputs/bake.json"
    image=$(python3 -B "$bundle/tools/weights.py" "$run")
    source "$bundle/tools/inference_native.sh"
    inference_retirement_confirmed=false
    # Cancellation from here may precede dispatch; no receipt means uncertainty, not live work.
    active=true
    controller_native 'download checkpoint artifacts' untimed stdio \
        bash "$bundle/tools/acquire.sh" "$docker_host" "$image" "$route" \
        --retired-receipt "$run/inputs/retired" --compose "$run/inputs/worker.json" \
        worker-online "${IMAGE_NAMESPACE}-weights-writer" > "$run/logs/download.log" 2>&1 || status=$?
    exit "$status"
)
