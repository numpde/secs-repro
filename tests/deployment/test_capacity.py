"""Capacity requests bind application policy to the selected native source runner."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from make.capacity import MAXIMUM_CONFIGURATION_BYTES, native_request, projection_request


class CapacityPlanTests(TestCase):
    def test_deployment_projection_uses_private_shared_request_transport(self) -> None:
        """The real planner captures one private request despite a permissive umask."""
        repository_root = Path(__file__).resolve().parents[2]
        rendered_path = self.root / 'rendered.json'
        probe_prefix = self.root / 'projection'

        rendered_path.write_text(json.dumps(self.rendered))
        (image_reference, expected_request) = projection_request(self.rendered)

        projection_capture = subprocess.run(
            [
                sys.executable,
                '-B',
                '-c',
                "import os,runpy;os.umask(0);runpy.run_module('make.deployment',run_name='__main__')",
                'projection',
                str(rendered_path),
                str(probe_prefix),
            ],
            cwd=repository_root,
            env={**os.environ, 'PYTHONPATH': str(repository_root)},
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(0, projection_capture.returncode, msg=projection_capture.stderr)
        self.assertEqual(expected_request, probe_prefix.with_suffix('.json').read_bytes())
        self.assertEqual(0o600, probe_prefix.with_suffix('.json').stat().st_mode & 0o777)
        self.assertEqual([image_reference.encode()], probe_prefix.with_suffix('.image').read_bytes().split(b'\0')[:-1])
        worker_grants = probe_prefix.with_suffix('.grants').read_bytes().decode().split('\0')[:-1]

        request_mounts = [
            worker_grants[argument_index + 1]
            for (argument_index, worker_grant) in enumerate(worker_grants[:-1])
            if worker_grant == '--mount'
        ]

        self.assertEqual(
            [f'type=bind,src={probe_prefix.with_suffix(".json")},dst=/request.json,readonly'],
            request_mounts
        )

        self.assertEqual(b'', probe_prefix.with_suffix('.volumes').read_bytes())

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.configuration = self.root / 'selected-provider.toml'

        self.configuration.write_text('# This exact configuration goes only to the API image.\n')

        self.rendered = {
            'services': {
                'provider': {
                    'image': 'selected-provider:local',
                    'command': ['--config', '/configuration/chosen.toml'],
                    'configs': [{'source': 'chosen', 'target': '/configuration/chosen.toml'}],
                },
                'input-worker': {
                    'image': 'selected-reader:local',
                    'entrypoint': ['python', '-m', 'provider_core.runner', '--source-cache'],
                    'command': [
                        '--scratch',
                        '/private/source-scratch',
                        '--',
                        'worker',
                        '--scratch',
                        '/unrelated-child-option',
                    ],
                    'tmpfs': ['/private/source-scratch:size=512m'],
                    'mem_limit': '2147483648',
                },
            },
            'configs': {'chosen': {'file': str(self.configuration)}},
        }

        self.projection = {'service': 'input-worker', 'retained_bytes': 1048576, 'working_bytes': 2097152}

    def test_projection_captures_exact_config_for_the_selected_image(self):
        (image, payload) = projection_request(self.rendered)

        self.assertEqual(image, 'selected-provider:local')
        self.assertEqual(json.loads(payload), {'configuration': self.configuration.read_text(), 'environment': {}})

    def test_explicit_no_source_declaration_needs_no_native_image(self):
        del self.rendered['services']['input-worker']
        self.assertIsNone(native_request(self.rendered, None))

    def test_native_request_uses_actual_image_scratch_and_application_allowance(self):
        (image, payload) = native_request(self.rendered, self.projection)
        request = json.loads(payload)

        self.assertEqual(image, 'selected-reader:local')

        self.assertEqual(
            request,
            {
                'service': self.rendered['services']['input-worker'],
                'scratch_path': '/private/source-scratch',
                'retained_bytes': 1048576,
                'working_bytes': 2097152,
            },
        )

        self.assertNotIn('configuration', request)

    def test_malformed_projection_cannot_skip_native_admission(self):
        for projection in ({}, [], False, 'null', {'service': 'input-worker'}):
            with self.subTest(projection=projection):
                with self.assertRaisesRegex(ValueError, 'Application source capacity declaration'):
                    native_request(self.rendered, projection)

    def test_oversized_configuration_is_refused_before_dispatch(self):
        self.configuration.write_bytes(b'x' * (MAXIMUM_CONFIGURATION_BYTES + 1))

        with self.assertRaisesRegex(ValueError, "provider.*chosen.toml.*exceeds"):
            projection_request(self.rendered)

    def test_invalid_utf8_configuration_cannot_be_dispatched(self):
        self.configuration.write_bytes(b'\xff')

        with self.assertRaises(UnicodeDecodeError):
            projection_request(self.rendered)

    def test_duplicate_scratch_option_is_refused(self):
        self.rendered['services']['input-worker']['command'] = [
            '--scratch',
            '/first',
            '--scratch',
            '/second',
            '--',
            'worker',
        ]

        with self.assertRaisesRegex(ValueError, 'Cannot resolve preflight argument.*--scratch'):
            native_request(self.rendered, self.projection)

    def test_missing_runner_child_boundary_cannot_admit_child_scratch(self):
        self.rendered['services']['input-worker']['command'] = ['worker', '--scratch', '/child-path']

        with self.assertRaisesRegex(ValueError, 'runner/child -- separator'):
            native_request(self.rendered, self.projection)

    def test_source_flag_in_child_arguments_does_not_enable_custody(self):
        self.rendered['services']['input-worker']['entrypoint'] = ['python', '-m', 'provider_core.runner']

        self.rendered['services']['input-worker']['command'].append('--source-cache')

        with self.assertRaisesRegex(ValueError, '--source-cache on the selected runner'):
            native_request(self.rendered, self.projection)

    def test_entrypoint_child_separator_precedes_command_flags(self):
        self.rendered['services']['input-worker']['entrypoint'] = ['python', '-m', 'provider_core.runner', '--']

        self.rendered['services']['input-worker']['command'].insert(0, '--source-cache')

        with self.assertRaisesRegex(ValueError, '--source-cache on the selected runner'):
            native_request(self.rendered, self.projection)

    def test_unmatched_configuration_binding_is_refused(self):
        self.rendered['services']['provider']['command'] = ['--config', '/not-mounted.toml']

        with self.assertRaisesRegex(ValueError, "provider.*not-mounted.toml.*expected one host source, found 0"):
            projection_request(self.rendered)

    def test_projection_captures_only_supported_provider_mode_markers(self):
        self.rendered['services']['provider']['environment'] = {
            'SECS_MOCK_INDEX': '1',
            'SECS_MOCK_RUNNER': '0',
            'UNRELATED': 'private-value',
        }

        (_, payload) = projection_request(self.rendered)

        self.assertEqual({'SECS_MOCK_INDEX': '1', 'SECS_MOCK_RUNNER': '0'}, json.loads(payload)['environment'])
