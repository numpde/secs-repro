#!/bin/sh
# The curl worker has POSIX sh only. Complete this byte-owner entrypoint before
# the shell reads the Bash host transaction below.
if [ "${1-}" = --transfer ]; then
    shift
    set -eu

    download_proxy=${HTTPS_PROXY:?Run make weights/download to acquire checkpoints through the selected route}
    checkpoint_release_url=${CHECKPOINT_RELEASE_URL:?Set the pinned checkpoint release URL}
    receipt_file=${CHECKPOINT_RECEIPT_FILE:?Set the checkpoint bundle receipt filename}
    checksum_file=$1

    # Reject links and special files before opening paths in the reused volume.
    non_regular_entry=$(find . -xdev ! -type d ! -type f -print -quit)
    if test -n "$non_regular_entry"; then
        printf 'Cannot download checkpoints: volume contains a non-regular entry: %s\n' "$non_regular_entry" >&2
        exit 1
    fi

    chmod 0755 .
    while read -r expected_sha256 maximum_file_bytes checkpoint_file; do
        case "$expected_sha256" in ''|'#'*) continue ;; esac
        checkpoint_directory=$(dirname "$checkpoint_file")

        # Directories must be traversable by the model's different non-root user.
        umask 022
        mkdir -p "$checkpoint_directory"
        chmod 0755 "$checkpoint_directory"

        if test -f "$checkpoint_file"; then
            if printf '%s  %s\n' "$expected_sha256" "$checkpoint_file" | sha256sum -c - >/dev/null 2>&1; then
                continue
            fi
            printf 'Restoring pinned source %s\n' "$checkpoint_file"
        fi

        partial_file=$checkpoint_file.part

        # Partial files stay private until their checksum matches.
        umask 077
        # Resume partial files; force the acquisition route and bound each transfer.
        printf 'Downloading %s (resuming any partial file)\n' "$checkpoint_file"
        curl --disable --fail --location --show-error --no-progress-meter \
            --proxy "$download_proxy" --noproxy '' \
            --proto '=https' --proto-redir '=https' \
            --retry 5 --retry-all-errors --retry-delay 2 --retry-max-time 7200 \
            --connect-timeout 15 --max-time 3600 \
            --speed-limit 1024 --speed-time 60 --max-filesize "$maximum_file_bytes" \
            --continue-at - --output "$partial_file" "$checkpoint_release_url/$checkpoint_file"

        printf '%s  %s\n' "$expected_sha256" "$partial_file" | sha256sum -c -
        chmod 0444 "$partial_file"
        # Changing any bundle member invalidates that bundle's receipt.
        rm -f "$checkpoint_directory/$receipt_file"
        sync
        mv "$partial_file" "$checkpoint_file"
    done < "$checksum_file"

    # sha256sum consumes only the hash and path, not the per-file download cap.
    awk 'NF && $1 !~ /^#/ { print $1 "  " $3 }' "$checksum_file" | sha256sum -c -

    # Seal only after all files pass verification.
    while read -r expected_sha256 maximum_file_bytes checkpoint_file; do
        case "$expected_sha256" in ''|'#'*) continue ;; esac
        checkpoint_directory=$(dirname "$checkpoint_file")
        chmod 0444 "$checkpoint_file"
        chmod 0555 "$checkpoint_directory"
    done < "$checksum_file"
    chmod 0555 .
    exit 0
fi
if [ -z "${BASH_VERSION-}" ]; then exec bash "$0" "$@"; fi

# Checkpoint phase choices stay here; the common operation owns every borrower,
# cancellation, retained log and terminal publication.
set -euo pipefail
umask 077
[[ $# -ge 4 && $1 == --operation ]] || {
    printf '%s\n' 'Usage: weights.sh --operation ROOT ENDPOINT {download|verify|sanitize|watch} [ROUTE]' >&2
    exit 2
}
weights_root=$2 weights_endpoint=$3 weights_action=$4 weights_route=${5-none}
case $weights_action in download|verify|sanitize|watch) ;; *) exit 2 ;; esac
[[ $weights_action != download || ( $# == 5 && $weights_route != none ) ]] || exit 2
weights_tools=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
export NMR_SELECTED_DOCKER_ENDPOINT=$weights_endpoint
source "$weights_tools/container_operation.sh"
operation_begin "$weights_root" "weights-$weights_action" checkpoints weights.json
weights_run=$operation_record_run
operation_call --controller 'capture checkpoint source' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash \
    python3 -I -S -B "$weights_tools/weights.py" capture "$weights_root" "$weights_run"
weights_source=$weights_run/inputs/repository
operation_call 'render checkpoint grants' 30 stdio "${engine[@]}" compose \
    --project-directory "$weights_source" --env-file /dev/null \
    -f "$weights_source/compose/weights.yaml" -f "$weights_source/model/weights.yaml" \
    config --format json > "$weights_run/inputs/compose.json" 2> "$weights_run/logs/compose.log"
operation_call 'render checkpoint base' 30 stdio "${engine[@]}" compose \
    --project-directory "$weights_source" --env-file /dev/null \
    -f "$weights_source/compose/images.yaml" config --format json \
    > "$weights_run/inputs/images.json" 2> "$weights_run/logs/images.log"
operation_call 'project checkpoint phases' 30 stdio python3 -I -S -B \
    "$weights_tools/weights.py" prepare "$weights_run" "$weights_action"
read -r weights_base < "$weights_run/inputs/base.txt"
read -r weights_volume < "$weights_run/inputs/volume.txt"
if [[ $weights_action == download ]]; then
    # This is the durable scientific output, not an operation resource. Its
    # exact Engine result admits creation before the isolated ownership setup.
    operation_call --effect 'create checkpoint destination' 30 stdio "${engine[@]}" volume create "$weights_volume" \
        > "$weights_run/logs/volume-create.log" 2>&1
    operation_metadata "$weights_run/inputs/volume.json" volume inspect --format '{{json .Name}}' "$weights_volume"
    operation_effect_pending=false
    operation_call --controller --acquisition-receipt "$weights_run/logs/initialize.retired" \
        'initialize checkpoint ownership' untimed stdio bash "$weights_tools/acquire.sh" \
        "$weights_endpoint" "$weights_base" none --retired-receipt "$weights_run/logs/initialize.retired" \
        --offline --compose "$weights_run/inputs/initialize.json" worker-offline \
        > "$weights_run/logs/initialize.log" 2>&1
else
    # Verification and inspection must never create an empty checkpoint volume.
    operation_metadata "$weights_run/inputs/volume.json" volume inspect --format '{{json .Name}}' "$weights_volume"
fi
if [[ $weights_action == watch ]]; then
    # Stream observations until interrupted; the common owner joins the worker
    # and retains its bounded log before publishing the cancellation.
    operation_run untimed --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user 65532:65532 --pids-limit 16 --memory 64m --memory-swap 64m --cpus 0.25 \
        --mount "type=volume,source=$weights_volume,target=/checkpoints,readonly,volume-nocopy" \
        --entrypoint /bin/sh "$weights_base" -c \
        'while :; do find /checkpoints -type f -exec ls -lh {} +; sleep 2; done'
    exit
fi
weights_mode=--offline weights_service=worker-offline
if [[ $weights_action == download ]]; then weights_mode=; weights_service=worker-online; fi
weights_mode_arguments=()
if [[ -n $weights_mode ]]; then weights_mode_arguments+=("$weights_mode"); fi
operation_call --controller --acquisition-receipt "$weights_run/logs/checkpoints.retired" \
    "checkpoint $weights_action" untimed stdio bash "$weights_tools/acquire.sh" \
    "$weights_endpoint" "$weights_base" "$weights_route" --retired-receipt "$weights_run/logs/checkpoints.retired" \
    "${weights_mode_arguments[@]}" --compose "$weights_run/inputs/worker.json" "$weights_service" \
    > "$weights_run/logs/checkpoints.log" 2>&1
operation_call 'show checkpoint result' untimed stdio cat -- "$weights_run/logs/checkpoints.log"
