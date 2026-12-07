#!/usr/bin/env bash
# Run the actual sampled index experiment through shared worker lifetimes.
# Sampling, metrics, GPU isolation and reference admission remain SECS policy.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$root"
endpoint=$1 checkpoint_relative=$2
[[ ${QUALIFICATION_GPU_INPUT:-} =~ ^GPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] || { printf '%s\n' 'Select CANDIDATE_GPU=GPU-<uuid>.' >&2; exit 2; }
[[ ${QUALIFICATION_CPUS_INPUT:-} =~ ^[1-9][0-9]*$ ]] || { printf '%s\n' 'CANDIDATE_CPUS must be a positive integer.' >&2; exit 2; }
[[ ${QUALIFICATION_MEMORY_INPUT:-} =~ ^[1-9][0-9]*[mg]$ ]] || { printf '%s\n' 'CANDIDATE_MEMORY must be a positive whole number of MiB or GiB.' >&2; exit 2; }
case ${QUALIFICATION_DTYPE_INPUT:-} in float32|bfloat16) ;; *) printf '%s\n' 'Select float32 or bfloat16 compute.' >&2; exit 2;; esac
archive=$(realpath -e -- "${ARCHIVE_INPUT:?Set ARCHIVE to the pinned archive}")
[[ -f $archive ]] || { printf '%s\n' 'ARCHIVE must select a regular archive file.' >&2; exit 2; }
checkpoint=$(realpath -e -- "$checkpoint_relative")
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
operation_begin --exclusive "$root" qualification "${checkpoint##*/}" qualification.json
run=$operation_record_run
stage=$run/inputs/qualification
mkdir -m 700 "$stage" "$stage/evidence"
run_id=${run##*/}
run_id=${run_id%.in-progress}
operation_call 'capture qualification recipe' untimed stdio python3 -I -S -B \
    "${HUB_RELEASE_ROOT:?Run through make}/hub/image_build.py" source "$root" "$run" \
    "$checkpoint_relative/checkpoint.toml" "$checkpoint_relative/candidates.toml" "$checkpoint_relative/candidate-qualification.toml" \
    molformer.lock.toml contracts/upstream/frontend_reference.json tests/fixtures/frontend/F3697-1.json \
    tools/build_candidate_index.py tools/qualify_candidate_index.py tools/extract_checkpoint.py \
    tools/materialize_molformer_cache.py tools/frontend_reference_lock.py tools/observe_candidate_gpu.sh \
    containers/frontend-reference/Dockerfile containers/frontend-reference/Dockerfile.dockerignore tools/generate_frontend_reference.ts
recipe=$run/inputs/repository
operation_call 'admit exclusive GPU' 30 stdio nvidia-smi -i "$QUALIFICATION_GPU_INPUT" \
    --query-compute-apps=pid --format=csv,noheader,nounits > "$run/logs/gpu-before.txt"
[[ ! -s $run/logs/gpu-before.txt ]] || { printf '%s\n' 'The selected GPU already has compute processes.' >&2; exit 2; }
operation_call 'identify frontend reference' 30 stdio python3 -B "$recipe/tools/frontend_reference_lock.py" \
    producer-id frontend "$recipe" > "$run/inputs/frontend-reference.id"
frontend_build=$(< "$run/inputs/frontend-reference.id")
operation_call 'admit frontend spectrum' 30 stdio python3 -B "$recipe/tools/frontend_reference_lock.py" verify-oracle \
    "$recipe/contracts/upstream/frontend_reference.json" "$frontend_build" "$recipe/tests/fixtures/frontend/F3697-1.json"
operation_metadata "$run/inputs/package.id" image inspect --format '{{.Id}}' secs-repro/packages-gpu:local
operation_metadata "$run/inputs/extractor.id" image inspect --format '{{.Id}}' secs-repro/checkpoint-extractor:local
image=$(< "$run/inputs/package.id") extractor=$(< "$run/inputs/extractor.id")
operation_host_identity "$run/inputs/hub" "$image" /usr/local/bin/python "$(id -u)" "$(id -g)"
container_user=$operation_host_uid:$operation_host_gid
security=(--init --pull never --network none --read-only --user "$container_user" --cap-drop ALL --security-opt no-new-privileges:true)
operation_run 1800 "${security[@]}" --pids-limit 64 --cpus 1 --memory 2304m --memory-swap 2304m \
    --tmpfs /scratch:rw,noexec,nosuid,nodev,size=2g --mount "type=bind,src=$archive,dst=/archive/input.tar.gz,readonly" \
    --mount "type=bind,src=$recipe,dst=/recipe,readonly" --mount "type=bind,src=$stage,dst=/stage" \
    --entrypoint /bin/bash "$extractor" -euo pipefail -c 'exec python -P /recipe/tools/extract_checkpoint.py \
        --archive /archive/input.tar.gz --spec "/recipe/$1/checkpoint.toml" --member-spec "/recipe/$1/candidates.toml" \
        --scratch-directory /scratch > /stage/source.parquet' extract "$checkpoint_relative"
operation_run 1800 "${security[@]}" --pids-limit 128 --cpus 8 --memory 16g --memory-swap 16g \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1g --mount "type=bind,src=$stage,dst=/stage" \
    --mount "type=bind,src=$recipe,dst=/recipe,readonly" --entrypoint python "$image" \
    -P /recipe/tools/qualify_candidate_index.py sample-source --source /stage/source.parquet \
    --candidate-spec "/recipe/$checkpoint_relative/candidates.toml" \
    --qualification-spec "/recipe/$checkpoint_relative/candidate-qualification.toml" --output-directory /stage
rm -- "$stage/source.parquet"
science=("${security[@]}" --gpus "device=$QUALIFICATION_GPU_INPUT"
    --env HF_HUB_OFFLINE=1 --env TRANSFORMERS_OFFLINE=1 --env HF_HUB_CACHE=/cache/hub --env HF_MODULES_CACHE=/modules
    --env PYTHONDONTWRITEBYTECODE=1 --tmpfs /modules:rw,noexec,nosuid,nodev,size=128m --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1g
    --mount "type=bind,src=$checkpoint,dst=/checkpoint,readonly"
    --mount "type=bind,src=$root/cache/molformer,dst=/cache,readonly"
    --mount "type=bind,src=$recipe,dst=/recipe,readonly" --mount "type=bind,src=$stage,dst=/stage")
for profile in functional scale; do
    deadline=1800
    [[ $profile != scale ]] || deadline=7200
    mkdir -m 700 "$stage/$profile-bundle"
    gpu_monitor=(bash "$recipe/tools/observe_candidate_gpu.sh" "$QUALIFICATION_GPU_INPUT" "$stage/evidence/$profile-gpu.csv")
    operation_run --monitor gpu_monitor "$deadline" "${science[@]}" --pids-limit 512 \
        --cpus "$QUALIFICATION_CPUS_INPUT" --memory "$QUALIFICATION_MEMORY_INPUT" --memory-swap "$QUALIFICATION_MEMORY_INPUT" \
        --tmpfs /scratch:rw,noexec,nosuid,nodev,size=2g --entrypoint /bin/bash "$image" -euo pipefail -c '
        profile=$1; run_id=$2; image=$3; dtype=$4; threads=$5; checkpoint=$6
        started_at=$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ); started_ns=$(date +%s%N)
        python -P /recipe/tools/materialize_molformer_cache.py --verify-only --lock /recipe/molformer.lock.toml --output /cache
        set +e
        python -P /recipe/tools/build_candidate_index.py --archive-spec "/recipe/$checkpoint/checkpoint.toml" \
            --candidate-spec "/recipe/$checkpoint/candidates.toml" --checkpoint-manifest /checkpoint/manifest.json \
            --molformer-lock /recipe/molformer.lock.toml --scratch-directory /scratch --output-directory "/stage/$profile-bundle" \
            --source-kind local --device cuda:0 --compute-dtype "$dtype" --threads "$threads" --package-image-id "$image" \
            < "/stage/$profile.parquet" 2>&1 |
        while IFS= read -r line; do printf "%s|%s\n" "$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)" "$line"; done \
            > "/stage/evidence/$profile-builder.log"
        pipeline_status=("${PIPESTATUS[@]}"); status=${pipeline_status[0]}
        if [[ $status == 0 ]]; then status=${pipeline_status[1]}; fi
        finished_ns=$(date +%s%N); finished_at=$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)
        manifest_sha256=""
        if [[ -f /stage/$profile-bundle/manifest.json ]]; then manifest_sha256=$(sha256sum "/stage/$profile-bundle/manifest.json"); manifest_sha256=${manifest_sha256%% *}; fi
        printf "{\"run_id\":\"%s\",\"builder_manifest_sha256\":\"%s\",\"started_at\":\"%s\",\"finished_at\":\"%s\",\"elapsed_nanoseconds\":%s,\"memory_peak_bytes\":%s,\"memory_limit_bytes\":%s,\"exit_status\":%s}\n" \
            "$run_id" "$manifest_sha256" "$started_at" "$finished_at" "$((finished_ns-started_ns))" \
            "$(cat /sys/fs/cgroup/memory.peak)" "$(cat /sys/fs/cgroup/memory.max)" "$status" > "/stage/$profile-bundle/run-metrics.json"
        exit "$status"' builder "$profile" "$run_id" "$image" "$QUALIFICATION_DTYPE_INPUT" "$QUALIFICATION_CPUS_INPUT" "$checkpoint_relative"
    operation_run 2700 "${science[@]}" --pids-limit 256 --cpus 4 --memory 16g --memory-swap 16g \
        --entrypoint /bin/bash "$image" -euo pipefail -c '
        python -P /recipe/tools/materialize_molformer_cache.py --verify-only --lock /recipe/molformer.lock.toml --output /cache
        exec python -P /recipe/tools/qualify_candidate_index.py verify-profile --profile "$1" \
            --qualification-spec "/recipe/$6/candidate-qualification.toml" --samples-receipt /stage/samples.json \
            --candidate-spec "/recipe/$6/candidates.toml" --checkpoint-manifest /checkpoint/manifest.json \
            --molformer-lock /recipe/molformer.lock.toml --builder /recipe/tools/build_candidate_index.py \
            --bundle "/stage/$1-bundle" --frontend-spectrum /recipe/tests/fixtures/frontend/F3697-1.json \
            --frontend-reference-lock /recipe/contracts/upstream/frontend_reference.json --frontend-reference-build "$7" \
            --metrics "/stage/$1-bundle/run-metrics.json" --builder-log "/stage/evidence/$1-builder.log" \
            --gpu-log "/stage/evidence/$1-gpu.csv" --compute-dtype "$4" --threads "$5" --package-image-id "$2" \
            --run-id "$3" --output "/stage/$1-report.json"' verify "$profile" "$image" "$run_id" \
        "$QUALIFICATION_DTYPE_INPUT" "$QUALIFICATION_CPUS_INPUT" "$checkpoint_relative" "$frontend_build"
    chmod a=r "$stage/evidence/$profile-builder.log" "$stage/evidence/$profile-gpu.csv"
    rm -rf -- "$stage/$profile-bundle"
    rm -- "$stage/$profile.parquet"
done
operation_run 120 "${security[@]}" --pids-limit 32 --cpus 1 --memory 1g --memory-swap 1g \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m --mount "type=bind,src=$checkpoint,dst=/checkpoint,readonly" \
    --mount "type=bind,src=$recipe,dst=/recipe,readonly" --mount "type=bind,src=$stage,dst=/stage" \
    --entrypoint python "$image" -P /recipe/tools/qualify_candidate_index.py write-receipt \
    --qualification-spec "/recipe/$checkpoint_relative/candidate-qualification.toml" --samples-receipt /stage/samples.json \
    --functional-report /stage/functional-report.json --scale-report /stage/scale-report.json --evidence-directory /stage/evidence \
    --checkpoint-manifest /checkpoint/manifest.json --molformer-lock /recipe/molformer.lock.toml --production-output-directory /checkpoint \
    --repository-revision "$operation_source_revision" --run-id "$run_id" \
    --discarded-path /stage/source.parquet --discarded-path /stage/functional.parquet --discarded-path /stage/scale.parquet \
    --discarded-path /stage/functional-bundle --discarded-path /stage/scale-bundle --output /stage/evidence/receipt.json
mv -- "$stage/evidence" "$run/evidence"
receipt_hash=$(sha256sum "$run/evidence/receipt.json")
printf '{"evidence":"evidence","receipt_sha256":"%s"}\n' "${receipt_hash%% *}" > "$run/qualification.json"
