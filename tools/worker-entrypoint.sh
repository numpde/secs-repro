#!/bin/sh
# Verify the selected offline cache before the SDK owns the scientific child.
set -eu
python -I /usr/local/libexec/verify-molformer.py --verify-only --lock /input/molformer.lock.toml --output /cache
exec python -I -m provider_core.runner "$@"
