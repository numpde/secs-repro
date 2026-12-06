#!/usr/bin/env bash
# Maintained main-checkout borrowers hold a shared directory lock until cleanup.
image_lifecycle_lock() {
    local mode=$1 project_root=$2
    exec {image_lifecycle_fd}< "$project_root"
    if [[ $mode == shared ]]; then
        flock --shared --wait 60 "$image_lifecycle_fd" || return 75
    elif [[ $mode == exclusive ]]; then
        flock --exclusive --nonblock "$image_lifecycle_fd" || return 75
    else
        return 2
    fi
}

image_lifecycle_unlock() {
    exec {image_lifecycle_fd}<&-
    unset image_lifecycle_fd
}
