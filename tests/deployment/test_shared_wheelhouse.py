"""SECS's scientific roles select complete, intentionally separate environments."""

import tomllib
import unittest
from pathlib import Path


class CompleteEnvironmentTests(unittest.TestCase):
    def test_cpu_and_gpu_include_the_native_sdk_and_current_input_contract(self) -> None:
        repository_root = Path(__file__).resolve().parents[2]

        for environment_profile in ('packages-cpu', 'packages-gpu'):
            with self.subTest(environment_profile=environment_profile):
                environment_project = tomllib.loads(
                    (repository_root / 'builds' / environment_profile / 'pyproject.toml').read_text()
                )

                environment_requirements = environment_project['project']['dependencies']

                self.assertIn('provider-core==0.15.10', environment_requirements)
                self.assertIn('nmr-input[scientific]==0.2.6', environment_requirements)
                self.assertEqual('==3.14.10', environment_project['project']['requires-python'])
                self.assertIn('provider-core', environment_project['tool']['wheelhouse']['sources'])
                self.assertIn('nmr-input', environment_project['tool']['wheelhouse']['sources'])

    def test_input_handoff_tests_resolve_the_api_extra_as_part_of_the_complete_environment(self) -> None:
        repository_root = Path(__file__).resolve().parents[2]
        environment_project = tomllib.loads((repository_root / 'builds/packages-cpu/pyproject.toml').read_text())

        self.assertEqual(['provider-core[api]==0.15.10'], environment_project['dependency-groups']['input-test'])
