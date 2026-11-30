"""Refuse incompatible source storage before changing a deployment."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deployment.compose import ComposeProject
from deployment.provider_deployment import main, render_deployment


class SourceCapacityEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.source = Path(__file__).resolve().parents[2]
        self.temporary = TemporaryDirectory(prefix="capacity-", dir=self.source / "qualification")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = self.root / "config/deployments/example"
        self.config.mkdir(parents=True, mode=0o700)
        self.recipe = self.root / "compose/provider.yml"
        self.recipe.parent.mkdir()
        self.recipe.write_bytes((self.source / "compose/provider.yml").read_bytes())
        self.provider = self.config / "provider.toml"
        self.provider.write_text((self.source / "config/provider.toml.example").read_text().replace(
            'project = "replace-me"', 'project = "capacity-fixture"'))
        self.provider.chmod(0o600)
        self.worker = self.config / "worker.toml"
        self.worker.write_text('device = "cpu"\n')
        self.worker.chmod(0o600)
        selected = self.config / "worker.mock-index.toml"
        selected.write_text('device = "cpu"\nmock_index = true\n')
        selected.chmod(0o600)
        endpoints = self.config / "interpreter.d"
        endpoints.mkdir(mode=0o700)
        endpoint = endpoints / "primary.toml"
        endpoint.write_text('url = "https://model.example.test/v1/chat/completions"\n'
                            'model = "fixture"\nkey_file = "/run/secrets/provider/interpreters/primary.key"\n')
        endpoint.chmod(0o600)
        (self.config / "network.toml").write_text('mode = "standard"\n')
        (self.config / "network.toml").chmod(0o600)
        self.env = self.config / "deployment.env"
        self.image = os.environ["DEPLOYMENT_TEST_IMAGE"]
        native = os.environ["DEPLOYMENT_NATIVE_TEST_IMAGE"]
        self.env.write_text(f"PROVIDER_IMAGE_REF={self.image}\nWORKER_IMAGE_REF={native}\n"
                            f"CHECKPOINT_DIRECTORY={self.root}\nMOLFORMER_CACHE_DIRECTORY={self.root}\n")
        self.env.chmod(0o600)

    def _rejection(self, operation):
        with self.assertRaises(RuntimeError) as caught:
            operation()
        evidence = self._evidence(caught.exception.__notes__)
        self.assertIn("SourceCapacityRejected", json.dumps(evidence))
        return json.dumps(evidence)

    def _evidence(self, notes):
        paths = [Path(match[1]) for note in notes
                 if (match := re.search(r"Private Docker diagnostic: (\S+)\.", note))]
        self.assertEqual(len(paths), 1)
        self.addCleanup(paths[0].unlink, missing_ok=True)
        return json.loads(paths[0].read_text())

    def test_canonical_default_and_full_or_mock_index_use_the_same_source_budget(self):
        self.provider.write_text(self.provider.read_text().replace('max_total_bytes = 268435456\n', ''))
        for mock_index in (False, True):
            with self.subTest(mock_index=mock_index):
                plan = render_deployment(self.root, "example", mock_index)
                self.assertEqual(plan["services"]["worker"]["environment"]["SECS_MOCK_INDEX"],
                                 "1" if mock_index else "0")

    def test_actual_runner_scratch_mount_and_memory_limit_are_checked(self):
        original = self.recipe.read_text()
        for recipe, fact in (
            (original.replace('SECS_RUNNER_SCRATCH: /tmp/native-scratch',
                              'SECS_RUNNER_SCRATCH: /modules/source'), "16777216"),
            (original.replace('mem_limit: 64g', 'mem_limit: 512m'), "536870912"),
        ):
            with self.subTest(fact=fact):
                self.recipe.write_text(recipe)
                evidence = self._rejection(lambda: render_deployment(self.root, "example", True))
                self.assertIn(fact, evidence)
        self.recipe.write_text(original.replace('size=576m', 'size=2g').replace('mem_limit: 64g', 'mem_limit: 1g'))
        render_deployment(self.root, "example", True)

    def test_upload_budget_refusal_precedes_grant_drain_pin_writes_and_start(self):
        self.provider.write_text(self.provider.read_text().replace(
            'max_total_bytes = 268435456', 'max_total_bytes = 536870912'))
        original_pins = self.env.read_bytes()
        for operation in ("up", "update", "grant"):
            with self.subTest(operation=operation), patch(
                "deployment.provider_deployment.__file__", str(self.root / "deployment/provider_deployment.py")
            ), patch.dict(os.environ, {"SECS_USE_MOCK_INDEX": "yes"}), patch(
                "deployment.provider_deployment._grant_runtime_inputs"
            ) as grant, patch.object(ComposeProject, "stop") as stop, patch.object(
                ComposeProject, "start"
            ) as start, redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                arguments = [operation, "example"]
                if operation == "update":
                    arguments += ["--provider-image-id", self.image]
                self.assertEqual(main(arguments), 1)
                evidence = self._evidence(errors.getvalue().splitlines())
                self.assertIn("SourceCapacityRejected", json.dumps(evidence))
                self.assertIn("retained_bytes=536870912", json.dumps(evidence))
                self.assertIn("required_bytes=872415232", json.dumps(evidence))
                self.assertIn("scratch_bytes=603979776", json.dumps(evidence))
                grant.assert_not_called()
                stop.assert_not_called()
                start.assert_not_called()
                self.assertEqual(self.env.read_bytes(), original_pins)
                self.assertFalse((self.root / "secrets").exists())

    def test_hello_only_and_mock_runner_have_no_source_budget(self):
        original = self.provider.read_text()
        self.provider.write_text(original.partition('[execution]')[0])
        render_deployment(self.root, "example", False)
        self.provider.write_text(original.replace('max_total_bytes = 268435456',
                                                 'max_total_bytes = 536870912'))
        self.worker.write_text('device = "cpu"\nmock_runner = true\n')
        plan = render_deployment(self.root, "example")
        self.assertEqual(plan["services"]["worker"]["environment"]["SECS_MOCK_RUNNER"], "1")
