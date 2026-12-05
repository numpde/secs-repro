"""The GPU declaration must match the interpreter used by installed SECS code."""

import tomllib
import unittest
from pathlib import Path


class GpuEnvironmentTests(unittest.TestCase):
    def test_gpu_environment_matches_the_current_source_interpreter_floor(self) -> None:
        repository_root = Path(__file__).resolve().parents[2]
        source_project = tomllib.loads((repository_root / 'pyproject.toml').read_text())
        gpu_environment = tomllib.loads((repository_root / 'builds/packages-gpu/pyproject.toml').read_text())

        self.assertEqual('>=3.14, <3.15', source_project['project']['requires-python'])
        self.assertEqual('==3.14.10', gpu_environment['project']['requires-python'])
        self.assertIn('torch==2.14.1', gpu_environment['project']['dependencies'])
