"""Prove explicit runtime installation and direct secret admission without starting SECS."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deployment.compose import ComposeProject
from deployment.provider_deployment import (
    _admit_direct_credentials, _grant_runtime_inputs, install_secret, main, render_deployment,
)
from deployment.rootless_access import private_owner_acl


class RuntimeCredentialEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.source = Path(__file__).resolve().parents[2]
        temporary = TemporaryDirectory(prefix="credentials-", dir=self.source / "qualification")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "tools").mkdir()
        for relative in ("molformer.lock.toml", "tools/materialize_molformer_cache.py"):
            path = self.root / relative
            path.write_bytes((self.source / relative).read_bytes())
            path.chmod(0o600)
        self.config = self.root / "config/deployments/example"
        self.config.mkdir(parents=True, mode=0o700)
        self.config.parent.chmod(0o700)
        self.config.parent.parent.chmod(0o700)
        for name in ("checkpoint", "cache"):
            (self.root / name).mkdir(mode=0o700)
        recipe = self.root / "compose/provider.yml"
        recipe.parent.mkdir()
        recipe.write_bytes((self.source / "compose/provider.yml").read_bytes())
        self._write(self.config / "provider.toml", (self.source / "config/provider.toml.example").read_text().replace(
            'project = "replace-me"', 'project = "credential-fixture"'))
        self._write(self.config / "worker.toml", 'device = "cuda:0"\n')
        self._write(self.root / "config/host.toml", (self.source / "config/host.toml").read_text())
        self._write(self.config / "network.toml", 'mode = "standard"\n')
        endpoints = self.config / "interpreter.d"
        endpoints.mkdir(mode=0o700)
        self._write(endpoints / "primary.toml", 'url = "https://model.example.test/v1/chat/completions"\n'
                    'model = "fixture"\nkey_file = "/run/secrets/provider/interpreters/primary.key"\n')
        self.directory = self.root / "runtime-credentials"
        self.directory.mkdir(mode=0o700)
        self.image = os.environ["DEPLOYMENT_TEST_IMAGE"]
        native = os.environ["DEPLOYMENT_NATIVE_TEST_IMAGE"]
        self.env = self.config / "deployment.env"
        self._write(self.env, f"PROVIDER_IMAGE_REF={self.image}\nWORKER_IMAGE_REF={native}\n"
                    f"CHECKPOINT_DIRECTORY={self.root / 'checkpoint'}\nMOLFORMER_CACHE_DIRECTORY={self.root / 'cache'}\n"
                    f"RUNTIME_CREDENTIALS_DIRECTORY={self.directory}\n")
        # Keep the verified UID-map tool at its admitted checkout identity;
        # deployment inputs and recipe are still isolated under the fixture.
        self.project = ComposeProject(self.source, "secs-credential-fixture", ())
        self.enterContext(patch("deployment.provider_deployment._project", return_value=self.project))

    def _write(self, path, value):
        path.write_text(value)
        path.chmod(0o600)

    def test_explicit_install_then_direct_binds_without_originals_or_recopies(self):
        originals = []
        for filename in ("provider.signing.private.json", "primary.key"):
            source = self.root / filename
            self._write(source, "synthetic test credential; never sent to a service")
            originals.append(source)
            installed = install_secret(self.root, "example", filename, source)
            self.assertEqual(installed, self.directory / filename)
            self.assertTrue(private_owner_acl(self.directory, owner_permissions="rwx"))
        plan = render_deployment(self.root, "example")
        secret_mounts = [mount for mount in plan["services"]["provider"]["volumes"]
                         if mount["target"].startswith("/run/secrets/provider/")]
        self.assertEqual({Path(mount["source"]) for mount in secret_mounts},
                         {self.directory / path.name for path in originals})
        for mount in secret_mounts:
            self.assertTrue(mount["read_only"])
            self.assertFalse(mount["bind"]["create_host_path"])
        _admit_direct_credentials(self.project, plan)
        with patch("deployment.provider_deployment._publish_runtime_secret", side_effect=AssertionError("unexpected recopy")):
            access = _grant_runtime_inputs(self.project, plan, self.root, "example")
        self.assertEqual(access["secret_copies"], {})
        self.assertFalse((self.root / "secrets").exists())
        for source in originals:
            self.assertTrue(source.exists())

    def test_invalid_direct_files_block_grant_update_and_start_before_effects(self):
        # These operator-owned originals would pass an ordinary host read, but
        # fail the SDK's runtime-owner check under the actual rootless mapping.
        for filename in ("provider.signing.private.json", "primary.key"):
            self._write(self.directory / filename, "synthetic wrong-owner credential")
        pins = self.env.read_bytes()
        for operation in ("grant", "up", "update"):
            with self.subTest(operation=operation), patch(
                "deployment.provider_deployment.__file__", str(self.root / "deployment/cli.py")
            ), patch("deployment.provider_deployment._ensure_mapped_directory") as grant, patch.object(
                ComposeProject, "stop"
            ) as stop, patch.object(ComposeProject, "start") as start, \
                    redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                arguments = [operation, "example"]
                if operation == "update":
                    arguments.extend(("--provider-image-id", self.image))
                self.assertEqual(main(arguments), 1)
                paths = re.findall(r"Private Docker diagnostic: (/[^\n]+?\.log)\.", errors.getvalue())
                self.assertEqual(len(paths), 1, errors.getvalue())
                diagnostic = Path(paths[0])
                try:
                    self.assertIn("StartupFileRejected", diagnostic.read_text())
                finally:
                    diagnostic.unlink()
                grant.assert_not_called()
                stop.assert_not_called()
                start.assert_not_called()
                self.assertEqual(self.env.read_bytes(), pins)

    def test_compose_owns_absent_empty_and_quoted_directory_selection(self):
        original = self.env.read_text()
        self.env.write_text(original.partition("RUNTIME_CREDENTIALS_DIRECTORY=")[0])
        plan = render_deployment(self.root, "example")
        self.assertEqual(plan["x-secs-runtime-credentials-directory"], "")
        self.env.write_text(original.partition("RUNTIME_CREDENTIALS_DIRECTORY=")[0]
                            + "RUNTIME_CREDENTIALS_DIRECTORY=\n")
        with self.assertRaisesRegex(RuntimeError, "RUNTIME_CREDENTIALS_DIRECTORY"):
            render_deployment(self.root, "example")
        self.env.write_text(original.partition("RUNTIME_CREDENTIALS_DIRECTORY=")[0]
                            + f'RUNTIME_CREDENTIALS_DIRECTORY="{self.directory}"\n')
        plan = render_deployment(self.root, "example")
        self.assertEqual(plan["x-secs-runtime-credentials-directory"], str(self.directory))

    def test_legacy_install_does_not_require_selected_images_or_runtime_configuration(self):
        self.env.write_text("PROVIDER_IMAGE_REF=\nWORKER_IMAGE_REF=\n"
                            "CHECKPOINT_DIRECTORY=\nMOLFORMER_CACHE_DIRECTORY=\n")
        source = self.root / "synthetic.key"
        self._write(source, "synthetic legacy credential")
        with patch("deployment.provider_deployment.render_deployment", side_effect=AssertionError("unexpected runtime preflight")):
            installed = install_secret(self.root, "example", "primary.key", source)
        self.assertEqual(installed, self.root / "secrets/deployments/example/primary.key")
        self.assertEqual(installed.read_bytes(), source.read_bytes())
        self.assertEqual(installed.stat().st_uid, os.getuid())
        self.assertEqual(installed.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
