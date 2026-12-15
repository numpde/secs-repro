"""SECS's scientific roles select complete, intentionally separate environments."""

import tomllib
import unittest
from pathlib import Path


class CompleteEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository_root = Path(__file__).resolve().parents[2]

        provider_project = tomllib.loads((self.repository_root / 'builds/provider/pyproject.toml').read_text())

        self.api_sdk_requirement = next(
            requirement
            for requirement in provider_project['project']['dependencies']
            if requirement.startswith('provider-core[api]==')
        )

        self.native_sdk_requirement = self.api_sdk_requirement.replace('[api]', '')
        self.sdk_source = provider_project['tool']['wheelhouse']['sources']['provider-core']

        self.input_requirement = next(
            requirement
            for requirement in provider_project['project']['dependencies']
            if requirement.startswith('nmr-input==')
        )

    def test_cpu_and_gpu_include_the_native_sdk_and_current_input_contract(self) -> None:
        inference_project = tomllib.loads((self.repository_root / 'pyproject.toml').read_text())

        self.assertIn('nmr-input[scientific]', inference_project['project']['dependencies'])
        scientific_requirement = self.input_requirement.replace('nmr-input', 'nmr-input[scientific]')

        for environment_profile in ('packages-cpu', 'packages-gpu'):
            with self.subTest(environment_profile=environment_profile):
                environment_project = tomllib.loads(
                    (self.repository_root / 'builds' / environment_profile / 'pyproject.toml').read_text()
                )

                environment_requirements = environment_project['project']['dependencies']

                self.assertIn(self.native_sdk_requirement, environment_requirements)
                self.assertIn(scientific_requirement, environment_requirements)
                self.assertEqual('==3.14.10', environment_project['project']['requires-python'])
                self.assertEqual(self.sdk_source, environment_project['tool']['wheelhouse']['sources']['provider-core'])
                self.assertIn('nmr-input', environment_project['tool']['wheelhouse']['sources'])

    def test_input_handoff_tests_resolve_the_api_extra_as_part_of_the_complete_environment(self) -> None:
        environment_project = tomllib.loads((self.repository_root / 'builds/packages-cpu/pyproject.toml').read_text())

        self.assertEqual([self.api_sdk_requirement], environment_project['dependency-groups']['input-test'])
