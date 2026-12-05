"""SECS config markers remain domain inputs to the shared preflight transport."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from make.bootstrap.acquisition.tools.deployment import capacity_projection_request


class SecsCapacityTests(unittest.TestCase):
    def test_only_secs_mode_markers_reach_the_application(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            configuration_path = Path(temporary_directory) / 'provider.toml'

            configuration_path.write_text('schema_id = "secs.provider.config.v5"\n')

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
