#!/usr/bin/env bash
# Observe the exact scientific worker. The shared operation starts and joins
# this read-only monitor; a contaminated or unreadable GPU observation fails it.
set -euo pipefail
gpu=$1 output=$2 container=$3
while true; do
    compute_pids=$(nvidia-smi -i "$gpu" --query-compute-apps=pid --format=csv,noheader,nounits)
    while IFS= read -r process_id; do
        [[ -n $process_id ]] || continue
        if process_cgroup=$(cat "/proc/$process_id/cgroup" 2>/dev/null); then
            [[ $process_cgroup == *"$container"* ]] || {
                printf 'GPU %s has a foreign compute process %s outside qualification worker %s.\n' "$gpu" "$process_id" "$container" >&2
                exit 2
            }
        elif [[ -e /proc/$process_id ]]; then
            printf 'Cannot verify GPU %s compute-process ownership for PID %s.\n' "$gpu" "$process_id" >&2
            exit 2
        fi
    done <<< "$compute_pids"
    measurement=$(nvidia-smi -i "$gpu" --query-gpu=uuid,name,memory.total,memory.used,utilization.gpu --format=csv,noheader,nounits)
    printf '%s|%s\n' "$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)" "$measurement" >> "$output"
    sleep 5
done
