"""Interpreter endpoints are provider-owned and selected in filename order."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from provider_core.startup_file import read_startup_file

from secs_inference.provider.interpreter_config import InterpreterConfigurationError
from secs_inference.provider.interpreter_config import decode_endpoint, read_endpoints


class InterpreterConfigTests(TestCase):
    def test_endpoint_files_are_selected_in_order(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('10-strong', '00-fast'):
                path = root / (name + '.toml')
                path.write_text(
                    'url = "https://model.example/v1/chat/completions"\n'
                    'model = "model"\nkey_file = "/run/secrets/provider/interpreters/model.key"\n')
                path.chmod(0o600)
            (root / 'ignored.toml.example').write_text('not TOML')
            endpoints = read_endpoints(root, read_startup_file)
            self.assertEqual([endpoint.name for endpoint in endpoints], ['00-fast', '10-strong'])

    def test_key_must_be_an_installed_interpreter_secret(self):
        raw = b'url = "https://model.example"\nmodel = "m"\nkey_file = "/tmp/key"\n'
        with self.assertRaisesRegex(InterpreterConfigurationError, 'installed interpreter key'):
            decode_endpoint('00-fast', raw)

    def test_example_supports_hello_only_without_execution_or_interpreter(self):
        from secs_inference.provider.config import decode_provider_config

        example = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_text()
        hello_only = example.split('[execution]', 1)[0].encode()
        self.assertIsNone(decode_provider_config(hello_only).execution)

    def test_ordered_endpoints_capture_distinct_keys_and_fresh_carriers(self):
        from secs_inference.provider.main import _read_chat_settings

        with TemporaryDirectory() as directory:
            root = Path(directory)
            keys = root / 'keys'
            keys.mkdir(mode=0o700)
            for name in ('fast', 'strong'):
                key = keys / (name + '.key')
                key.write_text(name + '-key')
                key.chmod(0o600)
                path = root / (name + '.toml')
                path.write_text(
                    f'url = "https://{name}.example/v1/chat/completions"\n'
                    f'model = "{name}"\nkey_file = "{key}"\n')
                path.chmod(0o600)
            with patch('secs_inference.provider.main.INTERPRETER_DIRECTORY', root), \
                    patch('secs_inference.provider.interpreter_config.KEY_DIRECTORY', keys):
                settings = _read_chat_settings(30, 2)
        services, secrets = settings.services, settings.diagnostic_secrets
        self.assertEqual(secrets, ('fast-key', 'strong-key'))
        carriers = [service(exchange_seconds=5, connect_seconds=2) for service in services]
        self.assertEqual([carrier.spec.model for carrier in carriers], ['fast', 'strong'])
        self.assertEqual([carrier.spec.api_key for carrier in carriers], list(secrets))
        self.assertIsNot(carriers[0], services[0](exchange_seconds=5, connect_seconds=2))

