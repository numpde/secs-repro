#!/usr/bin/env bash
# Build a captured plan inside the existing operation. Domain artifact recipes
# may supply derived contexts; the same owner admits the exact resulting image.
build_tools=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
# Package resolution uses this same build phase for its resolver image. Avoid
# re-entering package.sh's direct CLI when that already-loaded owner calls us.
if ! declare -F package_capture >/dev/null; then source "$build_tools/package.sh"; fi

image_build_run() {
    local image_profile=$1 plan_filename=${2-bake.json} borrowed_context build_stage=$operation_record_run/inputs built_image_id
    local image_identifier image_alias alias_index
    local -a image_aliases=() borrowed_contexts=() context_grants=()
    mkdir -p -- "$build_stage/scratch"
    package_project build-aliases "$operation_record_run" "$plan_filename"
    mapfile -d '' -t image_aliases < "$build_stage/build-aliases.argv"
    for ((alias_index=0; alias_index<${#image_aliases[@]}; alias_index+=2)); do
        image_identifier=${image_aliases[alias_index]} image_alias=${image_aliases[alias_index+1]}
        operation_bind_image "$image_identifier" "$image_alias"
    done
    if [[ -f $build_stage/borrowed-contexts.argv ]]; then
        mapfile -d '' -t borrowed_contexts < "$build_stage/borrowed-contexts.argv"
        for borrowed_context in "${borrowed_contexts[@]}"; do context_grants+=(--allow "fs.read=$borrowed_context"); done
    fi
    operation_call --effect 'offline image build' untimed stdio "${engine[@]}" buildx bake --builder default \
        -f "$build_stage/build-execution.json" "$image_profile" --allow "fs.read=$build_stage" \
        "${context_grants[@]}" \
        --set '*.network=none' --set '*.pull=false' \
        --load --metadata-file "$build_stage/scratch/build-result.json" > "$operation_record_run/logs/build.log" 2>&1
    package_project identity "$operation_record_run" "$image_profile" build-result.json
    read -r built_image_id < "$build_stage/candidate.id"
    operation_metadata "$build_stage/image-observed" image inspect --format '{{.Id}}' "$built_image_id"
    package_project admit "$operation_record_run" "$image_profile"
    operation_effect_pending=false
    # The operation removes admitted input aliases after all builds/borrowers
    # settle, including later phases that fail before another build starts.
}

image_environment() {
    # Install one complete environment without inventing an application image.
    # Its caller retains the lease through the subsequent test/artifact phase.
    local image_profile=$1
    package_install
    package_project environment "$package_run" "$image_profile"
    image_build_run "$image_profile"
}

image_build_main() {
    set -euo pipefail
    umask 077
    [[ $# == 4 ]] || { printf '%s\n' 'Usage: image_build.sh ROOT ENDPOINT PROFILE WHEELHOUSE' >&2; return 2; }
    local checkout_root=$1 engine_endpoint=$2 image_profile=$3 wheel_pool=$4
    package_begin build "$checkout_root" "$engine_endpoint" "$wheel_pool" --profile "$image_profile"
    if [[ -e $package_stage/environment-only ]]; then
        image_environment "$image_profile"
        return
    fi
    if [[ -e $package_stage/base.txt ]]; then package_install; fi
    operation_call 'Bake plan' 30 stdio "${engine[@]}" buildx bake \
        -f "$package_stage/declaration/compose/images.yaml" --print "$image_profile" > "$package_stage/target.json"
    package_project contexts "$package_root" "$package_run" "$image_profile"
    image_build_run "$image_profile"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then image_build_main "$@"; fi
