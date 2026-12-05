#!/usr/bin/env bash
# The science pipeline runs inside one owned worker; no host pipe joins two
# independently retiring containers. Weights are published only after admission.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$root"
action=$1 endpoint=$2 specification=$3 route=$4
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$root/make/bootstrap/acquisition/tools/container_operation.sh"
operation_begin --exclusive "$root" checkpoint "${specification%/*}" checkpoint.json
run=$operation_record_run
specification=$(realpath --relative-to="$root" -e -- "$specification")
[[ $specification == checkpoints/*/checkpoint.toml ]] || { printf '%s\n' 'Select checkpoints/<model>/checkpoint.toml.' >&2; exit 2; }
directory=$root/${specification%/*}
[[ -z ${ARCHIVE_INPUT:-} || -z ${ARCHIVE_URL_INPUT:-} ]] || { printf '%s\n' 'ARCHIVE and ARCHIVE_URL are alternatives.' >&2; exit 2; }
operation_call 'capture checkpoint recipe' untimed stdio python3 -I -S -B \
    "$root/make/bootstrap/acquisition/tools/image_build.py" source "$root" "$run" \
    "$specification" tools/extract_checkpoint.py tools/convert_checkpoint.py tools/write_checkpoint_manifest.py \
    make/bootstrap/acquisition/acquisition_tool/__init__.py make/bootstrap/acquisition/acquisition_tool/adapters
mkdir -m 700 "$run/outputs"
[[ $(stat -c %d "$run/outputs") == $(stat -c %d "$directory") ]] || { printf '%s\n' 'Checkpoint publication requires the same filesystem.' >&2; exit 2; }
image=secs-repro/packages-cpu:local
operation_metadata "$run/inputs/image.id" image inspect --format '{{.Id}}' "$image"
image=$(< "$run/inputs/image.id")
operation_host_identity "$root/make/bootstrap/acquisition" "$image" python "$(id -u)" "$(id -g)"
grants=(--init --pull never --read-only --cap-drop ALL --security-opt no-new-privileges:true
    --pids-limit 64 --cpus 2 --memory 6g --memory-swap 6g
    --tmpfs /scratch:rw,noexec,nosuid,nodev,size=4g,mode=1777
    --mount "type=bind,src=$run/inputs/repository,dst=/recipe,readonly"
    --mount "type=bind,src=$run/inputs/repository/make/bootstrap/acquisition/acquisition_tool,dst=/shared/acquisition_tool,readonly"
    --env PYTHONPATH=/shared
    --mount "type=bind,src=$run/outputs,dst=/output"
    --entrypoint /bin/bash)
source_arguments=()
if [[ -n ${ARCHIVE_INPUT:-} ]]; then
    archive=$(realpath -e -- "$ARCHIVE_INPUT")
    grants+=(--mount "type=bind,src=$archive,dst=/input/archive.tar.gz,readonly")
    source_arguments=(--archive /input/archive.tar.gz)
elif [[ -n ${ARCHIVE_URL_INPUT:-} ]]; then
    source_arguments=(--url "$ARCHIVE_URL_INPUT")
fi
reference_repository=$(git -C "$root" config -f .gitmodules --get submodule.secs.url)
reference_revision=$(git -C "$root" rev-parse "$operation_source_revision:secs")
if [[ $action == checkpoint ]]; then
    [[ ! -e $directory/secs-v3.safetensors && ! -L $directory/secs-v3.safetensors ]] || { printf '%s\n' 'Checkpoint weights already exist; refusing replacement.' >&2; exit 2; }
    member_source=archive
    if [[ $route != none ]]; then
        mkdir -m 700 "$run/inputs/source"
        operation_metadata "$run/inputs/extractor.id" image inspect --format '{{.Id}}' secs-repro/checkpoint-extractor:local
        extractor=$(< "$run/inputs/extractor.id")
        extraction_grants=(--init --read-only --cap-drop ALL --security-opt no-new-privileges:true
            --pids-limit 32 --cpus 1 --memory 2304m --memory-swap 2304m
            --tmpfs /scratch:rw,noexec,nosuid,nodev,size=2g,mode=1777
            --mount "type=bind,src=$run/inputs/repository,dst=/recipe,readonly"
            --mount "type=bind,src=$run/inputs/source,dst=/output" --entrypoint /bin/bash)
        operation_call --controller --acquisition-receipt "$run/logs/acquisition.retired" \
            'acquire admitted checkpoint member' untimed stdio \
            bash "$root/make/bootstrap/acquisition/tools/acquire.sh" "$endpoint" "$extractor" "$route" \
            --retired-receipt "$run/logs/acquisition.retired" "${extraction_grants[@]}" -- \
            -euo pipefail -c 'spec=$1; shift; exec python -P /recipe/tools/extract_checkpoint.py \
                --spec "/recipe/$spec" --scratch-directory /scratch "$@" > /output/member.ckpt' \
            extract "$specification" "${source_arguments[@]}"
        grants+=(--mount "type=bind,src=$run/inputs/source/member.ckpt,dst=/input/member.ckpt,readonly")
        member_source=retained
    fi
    application=(-euo pipefail -c '
        spec=$1; model=$2; precision=$3; repository=$4; revision=$5; member_source=$6; shift 6
        precision_arguments=(); [[ -z $precision ]] || precision_arguments=(--precision "$precision")
        if [[ $member_source == retained ]]; then cat /input/member.ckpt; else
            python -P /recipe/tools/extract_checkpoint.py --spec "/recipe/$spec" --scratch-directory /scratch "$@"; fi |
            python -P /recipe/tools/convert_checkpoint.py --spec "/recipe/$spec" --run-name "$model" \
                --scratch-directory /scratch --weights-output /output/secs-v3.safetensors "${precision_arguments[@]}"
        python -P /recipe/tools/write_checkpoint_manifest.py --weights /output/secs-v3.safetensors \
            --manifest-output /output/manifest.json --spec "/recipe/$spec" \
            --reference-repository "$repository" --reference-revision "$revision"
    ' checkpoint "$specification" "${directory##*/}" "${CHECKPOINT_PRECISION_INPUT:-}" \
        "$reference_repository" "$reference_revision" "$member_source" "${source_arguments[@]}")
    operation_run untimed --network none --user "$operation_host_uid:$operation_host_gid" "${grants[@]}" "$image" "${application[@]}"
    chmod 0644 "$run/outputs/secs-v3.safetensors"
    # A hard link refuses an existing destination; publish weights last.
    mv -f -- "$run/outputs/manifest.json" "$directory/manifest.json"
    ln -- "$run/outputs/secs-v3.safetensors" "$directory/secs-v3.safetensors"
else
    [[ $action == checkpoint/manifest ]] || exit 2
    grants+=(--mount "type=bind,src=$directory,dst=/checkpoint,readonly")
    operation_run untimed --network none --user "$operation_host_uid:$operation_host_gid" "${grants[@]}" "$image" \
        -euo pipefail -c 'exec python -P /recipe/tools/write_checkpoint_manifest.py \
            --weights /checkpoint/secs-v3.safetensors --existing-manifest /checkpoint/manifest.json \
            --manifest-output /output/manifest.json --spec "/recipe/$1" \
            --reference-repository "$2" --reference-revision "$3"' \
        manifest "$specification" "$reference_repository" "$reference_revision"
    mv -f -- "$run/outputs/manifest.json" "$directory/manifest.json"
fi
printf '{"checkpoint":"%s"}\n' "${specification%/*}" > "$run/checkpoint.json"
