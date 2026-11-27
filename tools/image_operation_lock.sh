#!/usr/bin/env bash
# Builds and deployment handoffs share the checkout lock with image retirement.
hold_image_operation_lock() {
    exec {secs_image_lock_fd}< "$1"
    if ! flock --shared --wait 60 "$secs_image_lock_fd"; then
        printf '%s\n' 'Cannot begin image work: the checkout image lock is busy. Retry after retirement completes.' >&2
        return 1
    fi
}

# Nested builders defer to their outer borrower; successful callers retry after release.
retire_images_after_operation() {
    local root=$1
    exec {secs_image_lock_fd}<&-
    if (cd -- "$root" && python3 -B -m tools.retire_images --automatic) >&2; then :; else
        printf '%s\n' 'Operation completed; image retirement failed. Retry make packages/images/retire with the same Docker context.' >&2
    fi
}
