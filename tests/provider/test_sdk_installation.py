"""The provider uses the selected installed SDK and its complete closure."""

from importlib import import_module
from importlib.metadata import distribution
from pathlib import Path
import json
import subprocess
import sys
import unittest


class SdkInstallationTests(unittest.TestCase):
    def test_selected_sdk_imports_from_its_installed_distribution(self):
        installed = distribution("provider-core")
        selected = json.loads(Path('/input/wheelhouse.lock').read_text())["resolution"]["packages"]
        sdk = next(item for item in selected if item["name"] == "provider-core")

        self.assertEqual(installed.version, sdk["version"])
        self.assertGreaterEqual(sys.version_info[:2], (3, 14))
        package = import_module("provider_core")

        self.assertEqual(
            Path(package.__file__).resolve(),
            Path(installed.locate_file("provider_core/__init__.py")).resolve()
        )

        for module in ("controller", "analysis", "shared_delivery_client", "shared_grants", "runner_session"):
            import_module("provider_core." + module)

        checked = subprocess.run(
            (sys.executable, "-m", "pip", "check"),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True
        )

        self.assertEqual(checked.returncode, 0, checked.stdout)


if __name__ == "__main__":
    unittest.main()
