"""Deployment capacity follows the configured Upload duty in every SECS mode."""

from pathlib import Path
import unittest

from secs_inference.provider.config import source_capacity
from secs_inference.provider.configuration_error import ConfigurationError


class SourceCapacityTests(unittest.TestCase):
    def configuration(self):
        return (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_bytes()

    def test_normal_and_mock_index_require_the_configured_upload_allowance(self):
        raw = self.configuration().replace(b'max_total_bytes = 268435456', b'max_total_bytes = 314572800')
        for environment in ({}, {'SECS_MOCK_INDEX': '1'}, {'SECS_MOCK_INDEX': '0', 'SECS_MOCK_RUNNER': '0'}):
            with self.subTest(environment=environment):
                self.assertEqual(source_capacity(raw, environment), {
                    'service': 'worker', 'retained_bytes': 314572800,
                    'working_bytes': 64 * 1024 * 1024,
                })

    def test_mock_runner_has_no_uploaded_file_staging(self):
        self.assertIsNone(source_capacity(self.configuration(), {'SECS_MOCK_RUNNER': '1'}))

    def test_hello_only_has_no_uploaded_file_staging(self):
        raw = self.configuration().split(b'[execution]', 1)[0]
        self.assertIsNone(source_capacity(raw, {}))
        self.assertIsNone(source_capacity(raw, {'SECS_MOCK_INDEX': '1'}))

    def test_invalid_mode_cannot_bypass_capacity_admission(self):
        for environment in ({'SECS_MOCK_INDEX': 'yes'}, {'SECS_MOCK_RUNNER': 'true'},
                            {'SECS_MOCK_INDEX': '1', 'SECS_MOCK_RUNNER': '1'}):
            with self.subTest(environment=environment):
                with self.assertRaises(ConfigurationError):
                    source_capacity(self.configuration(), environment)

    def test_mock_runner_still_requires_valid_provider_configuration(self):
        raw = self.configuration().replace(b'max_total_bytes = 268435456', b'max_total_bytes = 0')
        with self.assertRaises(ConfigurationError):
            source_capacity(raw, {'SECS_MOCK_RUNNER': '1'})
