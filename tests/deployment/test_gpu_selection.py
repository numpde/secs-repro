"""The GPU declaration must match the interpreter used by installed SECS code."""

import json
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from make.deployment import config_probes


class GpuEnvironmentTests(unittest.TestCase):
    def test_gpu_environment_matches_the_current_source_interpreter_floor(self) -> None:
        repository_root = Path(__file__).resolve().parents[2]
        source_project = tomllib.loads((repository_root / 'pyproject.toml').read_text())
        gpu_environment = tomllib.loads((repository_root / 'builds/packages-gpu/pyproject.toml').read_text())

        self.assertEqual('>=3.14, <3.15', source_project['project']['requires-python'])
        self.assertEqual('==3.14.10', gpu_environment['project']['requires-python'])
        self.assertIn('torch==2.14.1', gpu_environment['project']['dependencies'])

    def test_worker_probe_preserves_declared_devices_without_granting_them_to_provider(self) -> None:
        """Project the worker's GPU request while leaving CPU and provider grants unchanged."""

        for (select_worker, use_gpu) in ((False, False), (True, False), (True, True)):
            with self.subTest(select_worker=select_worker, use_gpu=use_gpu), TemporaryDirectory() as probe_workspace:
                probe_directory = Path(probe_workspace)
                worker_service = {'image': 'secs-worker-image'}
                expected_worker_grants = ['--entrypoint', 'python']

                if use_gpu:
                    worker_service['deploy'] = {
                        'resources': {
                            'reservations': {
                                'devices': [
                                    {
                                        'driver': 'nvidia',
                                        'device_ids': ['GPU-secs-probe'],
                                        'capabilities': ['gpu'],
                                    }
                                ],
                            },
                        },
                    }

                    expected_worker_grants = ['--gpus', '"device=GPU-secs-probe"', *expected_worker_grants]

                rendered_path = probe_directory / 'rendered.json'

                rendered_path.write_text(
                    json.dumps(
                        {
                            'services': {
                                'provider': {
                                    'image': 'secs-provider-image',
                                    'command': ['--check-config'],
                                    'depends_on': {'worker': {}} if select_worker else {},
                                },
                                'worker': worker_service,
                            },
                        }
                    )
                )

                image_facts_path = probe_directory / 'image-facts.json'

                image_facts_path.write_text(
                    json.dumps(
                        {
                            'secs-worker-image': {'id': 'sha256:' + 'b' * 64, 'user': '65532:65532'},
                            'secs-provider-image': {'id': 'sha256:' + 'a' * 64, 'user': '65532:65532'},
                        }
                    )
                )

                config_probes(rendered_path, image_facts_path, probe_directory)

                if select_worker:
                    self.assertEqual(
                        expected_worker_grants,
                        (probe_directory / 'worker.grants').read_bytes().decode().split('\0')[:-1],
                    )
                else:
                    self.assertFalse((probe_directory / 'worker.image').exists())

                self.assertNotIn(
                    '--gpus',
                    (probe_directory / 'provider.grants').read_bytes().decode().split('\0')[:-1],
                )
