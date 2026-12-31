"""SECS config markers remain domain inputs to the shared preflight transport."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from make import deployment


class SecsCapacityTests(unittest.TestCase):
    """Check the provider and native plans consumed by the deployment shell."""

    def setUp(self) -> None:
        """Use a fresh input directory for each admission."""
        self.probe_directory = Path(self.enterContext(TemporaryDirectory()))
        self.rendered_path = self.probe_directory / 'rendered.json'
        self.projection_path = self.probe_directory / 'projection.stdout'
        self.native_prefix = self.probe_directory / 'native'

    def test_only_secs_mode_markers_reach_the_application(self) -> None:
        """Check the actual projection request prepared for a provider image."""
        configuration_path = self.probe_directory / 'provider.toml'
        image_facts_path = self.probe_directory / 'image-facts.json'

        configuration_path.write_text('schema_id = "secs.provider.config.v6"\n')
        image_facts_path.write_text(json.dumps({'secs-provider-image': {'id': 'provider-id', 'user': '1000:1000'}}))

        provider_service = {
            'image': 'secs-provider-image',
            'command': ['--config', '/config/provider.toml'],
            'configs': [{'source': 'policy', 'target': '/config/provider.toml'}],
            'environment': {'SECS_MOCK_INDEX': '1', 'SECS_MOCK_RUNNER': '0', 'UNRELATED_SECRET': 'excluded'},
        }

        deployment_configuration = {
            'services': {'provider': provider_service},
            'configs': {'policy': {'file': str(configuration_path)}},
        }

        self.rendered_path.write_text(json.dumps(deployment_configuration))

        with patch('sys.argv', ['deployment', 'prepare', str(self.rendered_path), str(self.probe_directory)]):
            deployment.main()

        self.assertEqual(b'secs-provider-image\0', (self.probe_directory / 'projection.image').read_bytes())

        self.assertEqual(
            {
                'configuration': configuration_path.read_text(),
                'environment': {'SECS_MOCK_INDEX': '1', 'SECS_MOCK_RUNNER': '0'},
            },
            json.loads((self.probe_directory / 'projection.json').read_bytes()),
        )

    def test_only_explicit_null_skips_native_admission(self) -> None:
        """A missing or mismatched reader must not leave a skip decision."""
        self.rendered_path.write_text(json.dumps({'services': {}}))

        native_argv = ['deployment', 'native', str(self.rendered_path), str(self.native_prefix), str(self.projection_path)]

        with patch('sys.argv', native_argv):
            for capacity_reply in (False, {'service': 'PRIVATE-CANARY', 'retained_bytes': 4096, 'working_bytes': 1024}):
                with self.subTest(capacity_reply=capacity_reply):
                    self.projection_path.write_text(json.dumps(capacity_reply))

                    with self.assertRaises(ValueError) as capacity_error:
                        deployment.main()

                    self.assertNotIn('PRIVATE-CANARY', str(capacity_error.exception))
                    self.assertFalse(self.native_prefix.with_suffix('.skip').exists())

            self.projection_path.write_text('null')
            deployment.main()

        self.assertTrue(self.native_prefix.with_suffix('.skip').is_file())
        self.assertFalse(self.native_prefix.with_suffix('.image').exists())

    def test_native_plan_binds_the_selected_image_request_and_installed_reader(self) -> None:
        """Use the declared worker's own scratch grant and reader module."""

        worker_service = {
            'image': 'selected-native-image',
            'command': ['--source-cache', '--scratch', '/native-scratch', '--', 'reader'],
            'tmpfs': ['/native-scratch:size=16m'],
            'mem_limit': 16777216,
        }

        self.rendered_path.write_text(json.dumps({'services': {'worker': worker_service}}))
        self.projection_path.write_text(json.dumps({'service': 'worker', 'retained_bytes': 4096, 'working_bytes': 1024}))

        with patch('sys.argv', ['deployment', 'native', str(self.rendered_path), str(self.native_prefix), str(self.projection_path)]):
            deployment.main()

        self.assertFalse(self.native_prefix.with_suffix('.skip').exists())
        self.assertEqual(b'selected-native-image\0', self.native_prefix.with_suffix('.image').read_bytes())

        # The host supplies the request path after the installed reader.
        probe_arguments = self.native_prefix.with_suffix('.application').read_text().removesuffix('\0').split('\0')

        self.assertEqual(
            ['-B', '-m', 'provider_core.deployment_capacity', 'secs_inference.provider.worker_model'],
            probe_arguments[:-1],
        )

        self.assertEqual(
            {
                'service': worker_service,
                'scratch_path': '/native-scratch',
                'retained_bytes': 4096,
                'working_bytes': 1024,
            },
            json.loads(self.native_prefix.with_suffix('.json').read_bytes()),
        )
