"""SECS config markers remain domain inputs to the shared preflight transport."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hub.deployment import capacity_projection_request
from make import deployment


class SecsCapacityTests(unittest.TestCase):
    def test_only_secs_mode_markers_reach_the_application(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            configuration_path = Path(temporary_directory) / 'provider.toml'

            configuration_path.write_text('schema_id = "secs.provider.config.v6"\n')

            deployment_configuration = {
                'services': {
                    'provider': {
                        'image': 'secs-provider-image',
                        'command': ['--config', '/config/provider.toml'],
                        'configs': [{'source': 'policy', 'target': '/config/provider.toml'}],
                        'environment': {
                            'SECS_MOCK_INDEX': '1',
                            'SECS_MOCK_RUNNER': '0',
                            'UNRELATED_SECRET': 'excluded',
                        },
                    }
                },
                'configs': {'policy': {'file': str(configuration_path)}},
            }

            (provider_image_reference, captured_request) = capacity_projection_request(
                deployment_configuration,
                environment_names=('SECS_MOCK_INDEX', 'SECS_MOCK_RUNNER'),
            )

            self.assertEqual('secs-provider-image', provider_image_reference)

            self.assertEqual(
                {
                    'configuration': configuration_path.read_text(),
                    'environment': {'SECS_MOCK_INDEX': '1', 'SECS_MOCK_RUNNER': '0'},
                },
                json.loads(captured_request),
            )

    def test_native_plan_binds_the_selected_image_request_and_installed_reader(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            rendered = directory / 'rendered.json'
            projection = directory / 'projection.json'
            output = directory / 'native'

            service = {
                'image': 'selected-native-image',
                'command': ['--source-cache', '--scratch', '/native-scratch', '--', 'reader'],
                'tmpfs': ['/native-scratch:size=16m'],
                'mem_limit': 16777216,
            }

            rendered.write_text(json.dumps({'services': {'worker': service}}))

            projection.write_text(
                json.dumps(
                    {
                        'service': 'worker',
                        'retained_bytes': 4096,
                        'working_bytes': 1024,
                    }
                )
            )

            with patch('sys.argv', ['deployment', 'native', str(rendered), str(output), str(projection)]):
                deployment.main()

            self.assertFalse(output.with_suffix('.skip').exists())
            self.assertEqual(b'selected-native-image\0', output.with_suffix('.image').read_bytes())

            # The host supplies the request path after the installed reader.
            probe_arguments = output.with_suffix('.application').read_text().removesuffix('\0').split('\0')

            self.assertEqual(
                ['-B', '-m', 'provider_core.deployment_capacity', 'secs_inference.provider.worker_model'],
                probe_arguments[:-1],
            )

            self.assertEqual(
                {
                    'service': service,
                    'scratch_path': '/native-scratch',
                    'retained_bytes': 4096,
                    'working_bytes': 1024,
                },
                json.loads(output.with_suffix('.json').read_bytes()),
            )
