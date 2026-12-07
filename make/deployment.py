"""Select SECS index modes, scientific grants and installed capacity hooks."""

import argparse
import json
import re
from pathlib import Path
from typing import Any

from hub.deployment import (
    capacity_native_request,
    capacity_probe,
    capacity_projection_request,
    service_probe,
    write_argv,
)


APPLICATION_PROJECTION = '''import json, sys
from pathlib import Path
from secs_inference.provider.config import source_capacity
request = json.loads(Path(sys.argv[1]).read_text())
print(json.dumps(source_capacity(request['configuration'].encode('utf-8'), request['environment'])))
'''

NATIVE_CAPACITY_CHECK = '''import json, sys
from pathlib import Path
from secs_inference.provider.worker_model import source_staging_bytes
from provider_core.deployment_capacity import require_source_capacity
from provider_core.deployment_errors import SourceCapacityRejected
from provider_core.diagnostics import failure_evidence, write_stderr
request = json.loads(Path(sys.argv[1]).read_text())
try:
    require_source_capacity(
        request['service'],
        scratch_path=request['scratch_path'],
        retained_bytes=request['retained_bytes'],
        staging_bytes=source_staging_bytes(),
        working_bytes=request['working_bytes'],
    )
except SourceCapacityRejected as error:
    write_stderr(json.dumps({
        'operation': 'check source deployment capacity',
        'failure': failure_evidence(error, secrets=()),
    }).encode())
    raise SystemExit(2) from None
print('true')
'''


def compose_argv(repository_root: Path, deployment_name: str) -> list[str]:
    """Select the checked-in SECS deployment, including its explicit mock mode."""
    repository_root = Path(repository_root).resolve(strict=True)
    deployment_directory = repository_root / 'deployments' / deployment_name

    if not (re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment_name) and deployment_directory.is_dir()):
        raise ValueError(f'Cannot select SECS deployment {deployment_name!r}: choose an existing deployment directory')

    return [
        'compose',
        '--project-directory',
        str(repository_root),
        '--env-file',
        '/dev/null',
        '-f',
        str(repository_root / 'compose/provider.yaml'),
        '-f',
        str(deployment_directory / 'compose.yaml'),
        '-f',
        str(deployment_directory / 'provider.yaml'),
    ]


def selected_roles(deployment_configuration: dict[str, Any]) -> tuple[str, ...]:
    """Hello-only has no worker; execution selects its actual Compose dependency."""

    return ('provider', *deployment_configuration['services']['provider'].get('depends_on', {}))


def config_probes(rendered_path: Path, image_facts_path: Path, probe_directory: Path) -> None:
    """Admit actual provider and native configuration without lifetime/socket grants."""
    deployment_configuration = json.loads(rendered_path.read_text())
    inspected_images = [json.loads(image_inspection) for image_inspection in image_facts_path.read_text().splitlines()]
    role_images = dict(zip(selected_roles(deployment_configuration), inspected_images, strict=True))
    provider_service = deployment_configuration['services']['provider']

    service_probe(
        deployment_configuration,
        'provider',
        role_images['provider'],
        probe_directory / 'provider',
        [*provider_service['command'], '--check-config'],
        [
            mount
            for mount in provider_service.get('volumes', [])
            if mount['type'] == 'bind'
        ],
    )

    if 'worker' in deployment_configuration['services']:
        worker_service = deployment_configuration['services']['worker']
        provider_environment = provider_service.get('environment', {})

        service_probe(
            deployment_configuration,
            'worker',
            role_images['worker'],
            probe_directory / 'worker',
            ['-I', '-c', 'from secs_inference.provider.worker_model import check_configuration; check_configuration()'],
            [
                mount
                for mount in worker_service.get('volumes', [])
                if mount['type'] == 'bind'
            ],
            entrypoint='python',
            include_devices=True,
            environment_overrides={
                mode_marker: provider_environment[mode_marker]
                for mode_marker in ('SECS_MOCK_INDEX', 'SECS_MOCK_RUNNER')
                if mode_marker in provider_environment
            },
        )


def main() -> None:
    """Project domain facts for the shared deployment owner's fixed preflight order."""
    argument_parser = argparse.ArgumentParser(description=__doc__)
    phases = argument_parser.add_subparsers(dest='phase', required=True)
    compose_phase = phases.add_parser('compose-argv')

    compose_phase.add_argument('repository_root', type=Path)
    compose_phase.add_argument('deployment_name')
    compose_phase.add_argument('output_path', type=Path)

    for phase_name in ('projection', 'native', 'images'):
        phase_parser = phases.add_parser(phase_name)

        phase_parser.add_argument('rendered_path', type=Path)
        phase_parser.add_argument('output_path', type=Path)

        if phase_name == 'native':
            phase_parser.add_argument('projection_path', type=Path)

    configuration_phase = phases.add_parser('config-probe')

    configuration_phase.add_argument('rendered_path', type=Path)
    configuration_phase.add_argument('image_facts_path', type=Path)
    configuration_phase.add_argument('output_path', type=Path)
    capacity_phase = phases.add_parser('require-capacity')

    capacity_phase.add_argument('result_path', type=Path)
    phase_arguments = argument_parser.parse_args()

    if phase_arguments.phase == 'compose-argv':
        write_argv(
            phase_arguments.output_path,
            compose_argv(phase_arguments.repository_root, phase_arguments.deployment_name)
        )
    elif phase_arguments.phase == 'require-capacity':
        if json.loads(phase_arguments.result_path.read_text()) is not True:
            raise ValueError('SECS native source capacity probe did not confirm admission')
    elif phase_arguments.phase == 'config-probe':
        config_probes(phase_arguments.rendered_path, phase_arguments.image_facts_path, phase_arguments.output_path)
    else:
        deployment_configuration = json.loads(phase_arguments.rendered_path.read_text())

        if phase_arguments.phase == 'projection':
            capacity_probe(
                phase_arguments.output_path,
                capacity_projection_request(
                    deployment_configuration,
                    environment_names=('SECS_MOCK_INDEX', 'SECS_MOCK_RUNNER'),
                ),
                APPLICATION_PROJECTION,
            )
        elif phase_arguments.phase == 'native':
            capacity_probe(
                phase_arguments.output_path,
                capacity_native_request(
                    deployment_configuration,
                    json.loads(phase_arguments.projection_path.read_text()),
                ),
                NATIVE_CAPACITY_CHECK,
            )
        else:
            write_argv(
                phase_arguments.output_path,
                [
                    deployment_configuration['services'][role]['image']
                    for role in selected_roles(deployment_configuration)
                ],
            )


if __name__ == '__main__':
    main()
