"""Select SECS index modes, scientific grants and installed capacity hooks."""

import json
import sys
from pathlib import Path
from typing import Any

from hub.deployment import (
    capacity_native_request,
    capacity_probe,
    capacity_projection_request,
    compose_argv,
    configuration_probe,
    observed_service_images,
    service_probe,
    write_argv,
)


APPLICATION_PROJECTION = '''import json, sys
from pathlib import Path
from secs_inference.provider.config import source_capacity
request = json.loads(Path(sys.argv[1]).read_text())
print(json.dumps(source_capacity(request['configuration'].encode('utf-8'), request['environment'])))
'''


def selected_roles(deployment_configuration: dict[str, Any]) -> tuple[str, ...]:
    """Hello-only has no worker; execution selects its actual Compose dependency."""

    return ('provider', *deployment_configuration['services']['provider'].get('depends_on', {}))


def config_probes(deployment_configuration: dict[str, Any], probe_directory: Path) -> None:
    """Admit actual provider and native configuration without lifetime/socket grants."""

    role_images = observed_service_images(
        deployment_configuration,
        selected_roles(deployment_configuration),
        image_facts_path=probe_directory / 'image-facts.json',
    )

    provider_service = deployment_configuration['services']['provider']

    configuration_probe(deployment_configuration, 'provider', role_images['provider'], probe_directory / 'provider')

    if 'worker' in role_images:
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
    else:
        (probe_directory / 'worker.skip').touch(mode=0o600, exist_ok=False)


def main() -> None:
    """Match the exact positional calls made by make/deploy.sh."""

    match sys.argv[1:]:
        case ['compose-argv', repository_root, deployment, argv_path]:
            write_argv(argv_path, compose_argv(repository_root, deployment, inference=False, provider=True))
        case ['prepare', rendered_path, inputs_path]:
            probe_directory = Path(inputs_path)
            rendered_deployment = json.loads(Path(rendered_path).read_text())

            config_probes(rendered_deployment, probe_directory)

            capacity_probe(
                probe_directory / 'projection',
                capacity_projection_request(
                    rendered_deployment,
                    environment_names=('SECS_MOCK_INDEX', 'SECS_MOCK_RUNNER'),
                ),
                ['-c', APPLICATION_PROJECTION],
            )
        case ['native', rendered_path, native_prefix, projection_path]:
            rendered_deployment = json.loads(Path(rendered_path).read_text())
            capacity_projection = json.loads(Path(projection_path).read_text())
            native_request = capacity_native_request(rendered_deployment, capacity_projection)

            # A missing image plan is a failure. Only an explicit null permits a skip.
            if native_request is None:
                Path(native_prefix).with_suffix('.skip').touch(mode=0o600, exist_ok=False)

                return

            capacity_probe(
                native_prefix,
                native_request,
                ['-m', 'provider_core.deployment_capacity', 'secs_inference.provider.worker_model'],
            )
        case ['require-capacity', result_path]:
            if not (json.loads(Path(result_path).read_text()) is True):
                raise ValueError('SECS native source capacity probe did not confirm admission. Inspect logs/native.stdout.')
        case _:
            raise SystemExit('Invalid deployment planner arguments. Check the call in make/deploy.sh.')


if __name__ == '__main__':
    main()
