"""The same SDK native wheel works without changing scientific dependencies."""

from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


class NativeInstallationTests(unittest.TestCase):
    def test_native_profile_preserves_scientific_pins_and_needs_no_api_dependencies(self):
        self.assertEqual(sys.prefix, "/usr/local")
        scientific = json.loads(Path('/input/scientific-wheelhouse.lock').read_text())["resolution"]["packages"]
        for package in scientific:
            with self.subTest(package=package["name"]):
                self.assertEqual(version(package["name"]), package["version"])
        selected = json.loads(Path('/input/wheelhouse.lock').read_text())["resolution"]["packages"]
        sdk = next(item for item in selected if item["name"] == "provider-core")
        self.assertEqual(version("provider-core"), sdk["version"])
        self.assertFalse(Path("/opt/native").exists())
        science = subprocess.run((sys.executable, "-I", "-m", "pip", "check"),
                                 capture_output=True, text=True)
        self.assertEqual(science.returncode, 0, science.stdout + science.stderr)

        # Isolated Python must ignore an ambient import path while using installed packages.
        checked = subprocess.run(
            (sys.executable, "-I", str(Path(__file__).with_name("native_installation_probe.py"))),
            env=os.environ | {"PYTHONPATH": "/not-a-granted-import-path"},
            capture_output=True, text=True, timeout=45,
        )
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        facts = json.loads(checked.stdout)
        self.assertEqual(facts["native_prefix"], "/usr/local")
        self.assertEqual(facts["sdk_version"], sdk["version"])
        self.assertEqual(facts["science_prefix"], "/usr/local")
        self.assertEqual(facts["science_executable"], "/usr/local/bin/python")
        self.assertTrue(facts["same_child_reused"])
        self.assertTrue(facts["scratch_released"])

