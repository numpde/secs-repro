#!/usr/bin/env bash
# Translate an artifact command into the shared acquisition lifecycle.
set -euo pipefail
bundle=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
if [[ ${1-} == --images ]]; then
    shift
    [[ $# -ge 3 ]] || { printf '%s\n' 'Usage: acquire.sh --images ROOT ENDPOINT ROUTE [IMAGE...]' >&2; exit 2; }
    checkout_root=$1 endpoint=$2 route=$3
    shift 3
    export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
    source "$bundle/tools/container_operation.sh"
    # Capture and import the whole request under one owner. Publish only after
    # every selected image is admitted; cancellation cannot launch another batch
    # after a per-image finalizer has deliberately ignored cleanup signals.
    operation_begin --exclusive "$checkout_root" image-acquire declared-images images.json
    image_references=("$@")
    if [[ ${#image_references[@]} == 0 ]]; then
        # Ordinary acquisition selects from the same captured declaration that
        # its record identifies. Standalone recipes may supply explicit sources.
        operation_call 'capture image acquisition declaration' 30 stdio python3 -I -S -B \
            "$bundle/tools/image_build.py" source "$checkout_root" "$operation_record_run" compose/images.yaml
        declared_root=$operation_record_run/inputs/repository
        operation_call 'render acquired image declarations' 30 stdio "${engine[@]}" compose \
            --project-directory "$declared_root" --env-file /dev/null -f "$declared_root/compose/images.yaml" \
            config --no-path-resolution --format json > "$operation_record_run/inputs/images.json"
        operation_call 'select declared immutable images' 30 stdio python3 -I -S -B \
            "$bundle/tools/image_build.py" image-sources "$operation_record_run/inputs/images.json" \
            > "$operation_record_run/inputs/image-references"
        mapfile -t image_references < "$operation_record_run/inputs/image-references"
        [[ ${#image_references[@]} != 0 && -n ${image_references[0]} ]] || {
            printf '%s\n' 'Cannot acquire images: compose/images.yaml declares no immutable image sources.' >&2
            exit 2
        }
    fi
    transfer_directory=$operation_record_run/inputs/oci
    operation_call 'interface-bound OCI transfer' untimed stdio \
        env PYTHONPATH="$bundle" python3 -P -S -B -m acquisition_tool.source_download images \
        --interface "$route" --destination "$transfer_directory" "${image_references[@]}" \
        > "$operation_record_run/logs/acquisition.log" 2>&1
    python3 -I -S -B -c 'import json,sys; print("\n".join(image["id"] for image in json.load(open(sys.argv[1]))))' \
        "$transfer_directory/selection.json" > "$operation_record_run/inputs/selected.ids"
    mapfile -t selected_images < "$operation_record_run/inputs/selected.ids"
    for image_index in "${!selected_images[@]}"; do
        selected_image=${selected_images[$image_index]}
        operation_call --effect 'load acquired OCI content' untimed stdio "${engine[@]}" load --input "$transfer_directory/$image_index.tar" \
            > "$operation_record_run/logs/import-$image_index.log" 2>&1
        operation_metadata "$operation_record_run/inputs/loaded-$image_index.id" image inspect --format '{{.Id}}' "$selected_image"
        cmp -s "$operation_record_run/inputs/loaded-$image_index.id" <(printf '%s\n' "$selected_image")
        operation_effect_pending=false
        # Keep the verified identity; the selected store owns the actual image.
        operation_call 'release OCI transport archive' 30 discard rm -- "$transfer_directory/$image_index.tar"
    done
    python3 -I -S -B - "$transfer_directory/selection.json" "$operation_record_run/images.json" <<'PY'
import json
import sys
from pathlib import Path

selection = json.loads(Path(sys.argv[1]).read_text())
Path(sys.argv[2]).write_text(json.dumps({'images': selection}, indent=2) + '\n')
PY
    exit 0
fi
endpoint=$1 image=$2 route=$3
shift 3
receipt_args=()
network_mode=online
bootstrap_image=$image
while [[ ${1-} == --retired-receipt || ${1-} == --bootstrap-image || ${1-} == --offline ]]; do
    case $1 in
        --retired-receipt) receipt_args=(--retired-receipt "$2"); shift 2 ;;
        --bootstrap-image) bootstrap_image=$2; shift 2 ;;
        --offline) network_mode=offline; shift ;;
    esac
done
mode=argv
if [[ $1 == --compose ]]; then
    mode=compose
    shift
    composition=("$@")
else
    grants=()
    while [[ $1 != -- ]]; do grants+=("$1"); shift; done
    shift
    application=("$@")
fi
if [[ $network_mode == online && $route == none ]]; then
    printf '%s\n' 'Online acquisition requires the explicitly selected network route.' >&2
    exit 2
fi
printf '%s\n' 'Checking acquisition support files' >&2
python3 -I -S -B "$bundle/acquisition_tool/source_update.py" verify --source-dir "$bundle"
source "$bundle/acquisition_tool/owner.sh"
run_acquisition() {
    local status
    acquisition_set_route "$route"
    if [[ $mode == compose ]]; then
        acquisition_compose_worker "$network_mode" status "${composition[@]}"
    else
        acquisition_worker "$network_mode" status "$image" grants application
    fi
    printf 'Acquisition worker exited with status %s; retiring network helpers\n' "$status" >&2
    return "$status"
}
printf '%s\n' 'Starting acquisition session: preparing identity, network route and worker' >&2
acquisition_scope --endpoint "$endpoint" --bootstrap-image "$bootstrap_image" "${receipt_args[@]}" -- run_acquisition
printf '%s\n' 'Acquisition session retired' >&2
