"""Project captured checkpoint facts for the fixed shared checkpoint recipe."""

import argparse
import hashlib
import sys
from pathlib import Path

from image_build import acquired_image, selected_build_image
from work import read_record, write_record

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from acquisition_tool.context import materialize_checkout


def capture(*, repository_root: Path, operation_run: Path) -> None:
    """Retain one coherent source selection before any worker borrows it."""

    source_identity = materialize_checkout(
        repository_root=repository_root,
        capture_directory=operation_run / 'inputs/repository',
    )

    write_record(operation_run / 'weights.json', {'source_sha256': source_identity})


def prepare(operation_run: Path, checkpoint_action: str) -> None:
    """Select declared grants; acquisition supplies network and worker retirement."""
    captured_inputs = operation_run / 'inputs'
    composition = read_record(captured_inputs / 'compose.json')
    image_declarations = read_record(captured_inputs / 'images.json')
    checkpoint_volume = composition['volumes']['checkpoints']['name']
    operation_request = read_record(captured_inputs / 'request.json')
    repository_root = operation_run.parent.parent
    engine_endpoint = operation_request['engine']

    # Resolve declarations to the images actually imported or built in this store.
    python_base = acquired_image(
        repository_root,
        engine_endpoint,
        image_declarations['x-build-targets']['provider']['x-package']['base'],
    )

    (captured_inputs / 'base.txt').write_text(python_base + '\n')
    (captured_inputs / 'volume.txt').write_text(checkpoint_volume + '\n')

    if checkpoint_action == 'watch':
        write_record(
            operation_run / 'weights.json',
            read_record(operation_run / 'weights.json')
            | {
                'operation': checkpoint_action,
                'volume': checkpoint_volume,
                'image': python_base,
            },
        )

        return

    volume_declaration = {'checkpoints': {'external': True, 'name': checkpoint_volume}}
    checkpoint_service = dict(composition['services'][checkpoint_action])

    checkpoint_service.pop('build', None)
    checkpoint_service.pop('depends_on', None)
    checkpoint_service.pop('network_mode', None)

    if checkpoint_action == 'download':
        checkpoint_service['image'] = acquired_image(repository_root, engine_endpoint, checkpoint_service['image'])
    else:
        checkpoint_service['image'] = selected_build_image(repository_root, 'weights-sanitize', engine_endpoint)

    worker_role = 'worker-online' if checkpoint_action == 'download' else 'worker-offline'
    worker_declaration = {'services': {worker_role: checkpoint_service}, 'volumes': volume_declaration}

    write_record(captured_inputs / 'worker.json', worker_declaration)

    if checkpoint_action == 'download':
        initialization_service = dict(composition['services']['volume-init'])

        initialization_service.pop('network_mode', None)

        initialization_service['image'] = acquired_image(
            repository_root,
            engine_endpoint,
            initialization_service['image']
        )

        write_record(
            captured_inputs / 'initialize.json',
            {'services': {'worker-offline': initialization_service}, 'volumes': volume_declaration},
        )

    write_record(
        operation_run / 'weights.json',
        read_record(operation_run / 'weights.json')
        | {
            'operation': checkpoint_action,
            'volume': checkpoint_volume,
            'configuration_sha256': hashlib.sha256((captured_inputs / 'worker.json').read_bytes()).hexdigest(),
        },
    )


def main() -> None:
    """Run one pure phase of the fixed checkpoint transaction."""
    argument_parser = argparse.ArgumentParser(description=__doc__)
    subcommands = argument_parser.add_subparsers(dest='phase', required=True)
    capture_arguments = subcommands.add_parser('capture')

    capture_arguments.add_argument('repository_root', type=Path)
    capture_arguments.add_argument('operation_run', type=Path)
    prepare_arguments = subcommands.add_parser('prepare')

    prepare_arguments.add_argument('operation_run', type=Path)
    prepare_arguments.add_argument('checkpoint_action', choices=('download', 'verify', 'sanitize', 'watch'))
    selected_arguments = argument_parser.parse_args()

    if selected_arguments.phase == 'capture':
        capture(repository_root=selected_arguments.repository_root, operation_run=selected_arguments.operation_run)
    else:
        prepare(selected_arguments.operation_run, selected_arguments.checkpoint_action)


if __name__ == '__main__':
    main()
