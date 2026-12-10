#!/usr/bin/env bash
# Cold commands own maintenance; normal commands borrow one verified release.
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
            --root "$1" -- /bin/bash --norc -eu -o pipefail -c "$2" ;;
    exec|verify|bootstrap-update|remove|clean|finish-setup|finish-update)
        exec "${python_command[@]}" acquisition_tool.source_update "$operation" "$@" ;;
    setup|setup-import|update) ;;
    *) printf 'Unknown maintenance operation: %s.\n' "$operation" >&2; exit 2 ;;
esac

# Self-update renames this code directory. Hold its inode so acquisition and
# finalization keep using the same release, including across child exec calls.
exec {source_directory_fd}<"$package_root"
package_root=/proc/$BASHPID/fd/$source_directory_fd
python_command[-1]=$package_root

if [[ $operation == setup || $operation == update ]]; then
    if [[ ${1-} == --help || ${1-} == -h ]]; then
        if [[ $operation == update ]]; then
            exec "${python_command[@]}" acquisition_tool.source_update begin-update "$@"
        fi
        exec "${python_command[@]}" acquisition_tool.source_update begin-setup "$@"
    fi
    # Reusing this host's authenticated installation needs no network choice.
    network_device=
    if [[ $operation == setup ]] && "${python_command[@]}" acquisition_tool.source_update verify-if-installed "$@" >/dev/null; then :; else
        cache_status=$?
        if [[ $operation == setup ]]; then [[ $cache_status == 3 ]] || exit "$cache_status"; fi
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
maintenance_cancellation=0
trap 'maintenance_cancellation=129' HUP
trap 'maintenance_cancellation=130' INT
trap 'maintenance_cancellation=143' TERM
begin_operation=begin-setup
finish_operation=finish-setup
if [[ $operation == update ]]; then begin_operation=begin-update; finish_operation=finish-update; fi
maintenance_run=$(trap '' HUP INT TERM; exec "${python_command[@]}" acquisition_tool.source_update "$begin_operation" "$@")
inference_retirement_confirmed=true

finish_maintenance() {
    local maintenance_status=$1 completed_run publication_status retry_source
    trap - EXIT
    trap '' HUP INT TERM
    if [[ ${inference_cancellation_status-0} != 0 ]]; then
        maintenance_status=$inference_cancellation_status
    elif [[ $maintenance_cancellation != 0 ]]; then
        maintenance_status=$maintenance_cancellation
    fi

    if [[ -n ${inference_diagnostic-} ]]; then
        printf '%s' "$inference_diagnostic" >> "$maintenance_run/logs/setup.stderr" || {
            if [[ $maintenance_status == 0 ]]; then maintenance_status=2; fi
        }
    fi

    if "$inference_retirement_confirmed"; then
        if completed_run=$("${python_command[@]}" acquisition_tool.source_update "$finish_operation" \
            --run "$maintenance_run" --status "$maintenance_status"); then
            if [[ $operation == update ]]; then
                printf 'Update record: %s\n' "$completed_run"
            else
                printf 'Setup record: %s\n' "$completed_run"
            fi
        else
            publication_status=$?
            printf '%s\n' 'Host maintenance finalization failed; see the preceding diagnostic for the published record or retained inputs.' >&2
            if [[ -d $maintenance_run ]] && retry_source=$(readlink -f -- "$package_root"); then
                printf 'Acquisition is retired. After correcting the error, resume finalization:\n  bash %q %s --run %q --status %s\n' \
                    "$retry_source/acquisition_tool/maintain_source.sh" "$finish_operation" "$maintenance_run" "$maintenance_status" >&2
            fi
            if [[ $maintenance_status == 0 ]]; then maintenance_status=$publication_status; fi
        fi
    else
        printf 'Host maintenance retirement is unconfirmed; retained inputs and logs: %s\n' "$maintenance_run" >&2
        if [[ $maintenance_status == 0 ]]; then maintenance_status=2; fi
    fi
    exit "$maintenance_status"
}

trap 'finish_maintenance "$?"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ $maintenance_cancellation != 0 ]]; then exit "$maintenance_cancellation"; fi

if [[ $operation == update ]]; then
    maintenance_module=acquisition_tool.source_download
    maintenance_arguments=(update --run "$maintenance_run" --interface "$network_device")
elif [[ $operation == setup ]]; then
    maintenance_module=acquisition_tool.source_download
    maintenance_arguments=(setup --run "$maintenance_run" --interface "$network_device")
else
    maintenance_module=acquisition_tool.source_update
    maintenance_arguments=(install-setup --run "$maintenance_run")
fi
maintenance_status=0
inference_native "host maintenance $operation" untimed stdio "${python_command[@]}" \
    "$maintenance_module" "${maintenance_arguments[@]}" \
    > "$maintenance_run/logs/setup.stdout" 2> "$maintenance_run/logs/setup.stderr" || maintenance_status=$?
exit "$maintenance_status"
