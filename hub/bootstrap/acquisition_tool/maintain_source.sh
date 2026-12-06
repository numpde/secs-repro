#!/usr/bin/env bash
# Cold commands own host setup; normal commands inherit one verified release lease.
set -euo pipefail
umask 077
operation=${1:?Supply the maintenance operation.}
shift
package_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
python_command=(python3 -I -S -B -c '
import runpy
import sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module(sys.argv.pop(1), run_name="__main__", alter_sys=True)
' "$package_root")

case "$operation" in
    shell)
        # Parse-time $(shell ...) does not inherit variables exported by Make.
        # Pass its checkout and complete recipe as data, including newlines.
        [[ $# == 2 ]] || { printf '%s\n' 'Make must supply its checkout and one complete shell recipe.' >&2; exit 2; }
        exec "${python_command[@]}" acquisition_tool.source_update exec \
            --root "$1" -- /bin/bash -eu -o pipefail -c "$2" ;;
    exec|verify|bootstrap-update|remove|clean)
        exec "${python_command[@]}" acquisition_tool.source_update "$operation" "$@" ;;
    setup|setup-import) ;;
    *) printf 'Unknown maintenance operation: %s.\n' "$operation" >&2; exit 2 ;;
esac

if [[ $operation == setup ]]; then
    if [[ ${1-} == --help || ${1-} == -h ]]; then
        exec "${python_command[@]}" acquisition_tool.source_update begin-setup "$@"
    fi
    # Reusing this host's authenticated installation needs no network choice.
    network_device=
    if "${python_command[@]}" acquisition_tool.source_update verify-if-installed "$@" >/dev/null; then :; else
        cache_status=$?
        [[ $cache_status == 3 ]] || exit "$cache_status"
        source "$package_root/tools/operator.sh" "$PWD"
        network_device=$(choose_network_interface "${NETWORK_INTERFACE_INPUT-}" "${NETWORK_INTERFACE_INPUT_ORIGIN-}")
        if [[ $network_device == system ]]; then
            printf '%s\n' 'Source updates require a named NETWORK_INTERFACE; default routing is not supported.' >&2
            exit 2
        fi
    fi
fi

# Input capture defers cancellation until it returns its run path. Thereafter,
# a signal outside the native owner exits before another command can start.
# The EXIT handler owns finalization in this same shell; its process-local run
# and the native owner's retirement fact must survive both kinds of exit.
source "$package_root/tools/inference_native.sh"
setup_cancellation=0
trap 'setup_cancellation=129' HUP
trap 'setup_cancellation=130' INT
trap 'setup_cancellation=143' TERM
setup_run=$(trap '' HUP INT TERM; exec "${python_command[@]}" acquisition_tool.source_update begin-setup "$@")
inference_retirement_confirmed=true

finish_host_setup() {
    local setup_status=$1 completed_run publication_status
    trap - EXIT
    trap '' HUP INT TERM
    if [[ ${inference_cancellation_status-0} != 0 ]]; then
        setup_status=$inference_cancellation_status
    elif [[ $setup_cancellation != 0 ]]; then
        setup_status=$setup_cancellation
    fi

    if [[ -n ${inference_diagnostic-} ]]; then
        printf '%s' "$inference_diagnostic" >> "$setup_run/logs/setup.stderr" || {
            if [[ $setup_status == 0 ]]; then setup_status=2; fi
        }
    fi

    if "$inference_retirement_confirmed"; then
        if completed_run=$("${python_command[@]}" acquisition_tool.source_update finish-setup \
            --run "$setup_run" --status "$setup_status"); then
            printf 'Setup record: %s\n' "$completed_run"
        else
            publication_status=$?
            printf '%s\n' 'Setup finalization failed; see the preceding diagnostic for the published record or retained inputs.' >&2
            if [[ $setup_status == 0 ]]; then setup_status=$publication_status; fi
        fi
    else
        printf 'Setup retirement is unconfirmed; retained inputs and logs: %s\n' "$setup_run" >&2
        if [[ $setup_status == 0 ]]; then setup_status=2; fi
    fi
    exit "$setup_status"
}

trap 'finish_host_setup "$?"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ $setup_cancellation != 0 ]]; then exit "$setup_cancellation"; fi

if [[ $operation == setup ]]; then
    setup_module=acquisition_tool.source_download
    setup_arguments=(setup --run "$setup_run" --interface "$network_device")
else
    setup_module=acquisition_tool.source_update
    setup_arguments=(install-setup --run "$setup_run")
fi
setup_status=0
inference_native 'host tools setup' untimed stdio "${python_command[@]}" \
    "$setup_module" "${setup_arguments[@]}" \
    > "$setup_run/logs/setup.stdout" 2> "$setup_run/logs/setup.stderr" || setup_status=$?
exit "$setup_status"
