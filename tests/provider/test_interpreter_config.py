"""SECS composes captured endpoint material through the shared SDK owner."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from provider_core.startup_file import read_startup_file

from provider_core.interpreter_settings import InterpreterSettings, read_interpreter_endpoints


class InterpreterConfigTests(TestCase):
    def test_endpoint_files_are_selected_in_order(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)

            for name in ('10-strong', '00-fast'):
                path = root / (name + '.toml')

                path.write_text(
                    'url = "https://model.example/v1/chat/completions"\n'
                    'model = "model"\n'
                    'key_file = "model.key"\n'
                )

                path.chmod(0o600)

            (root / 'ignored.toml.example').write_text('not TOML')
            endpoints = read_interpreter_endpoints(root, read_definition=read_startup_file)

            self.assertEqual([endpoint['configuration_id'] for endpoint in endpoints], ['00-fast', '10-strong'])

    def test_key_must_name_a_sibling_file(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)

            (root / 'first.toml').write_text('url="https://model.example"\n'
                'model="m"\n'
                'key_file="/tmp/key"\n')

            with self.assertRaisesRegex(ValueError, 'sibling file'):
                read_interpreter_endpoints(root)

    def test_example_supports_hello_only_without_execution_or_interpreter(self):
        from secs_inference.provider.config import decode_provider_config

        example = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_text()
        hello_only = example.split('[execution]', 1)[0].encode()

        self.assertIsNone(decode_provider_config(hello_only).execution)

    def test_ordered_endpoints_capture_distinct_keys_and_fresh_carriers(self):
        from secs_inference.provider.main import _read_chat_settings

        with TemporaryDirectory() as directory:
            root = Path(directory)

            for name in ('fast', 'strong'):
                key = root / (name + '.key')

                key.write_text(name + '-key')
                key.chmod(0o600)
                path = root / (name + '.toml')

                path.write_text(
                    f'url = "https://{name}.example/v1/chat/completions"\n'
                    f'model = "{name}"\n'
                    f'key_file = "{key.name}"\n'
                )

                path.chmod(0o600)

            with (
                patch('secs_inference.provider.main.INTERPRETER_DIRECTORY', root),
                patch('secs_inference.provider.main.read_startup_file', wraps=read_startup_file) as read_material,
                patch.object(InterpreterSettings, 'from_config', wraps=InterpreterSettings.from_config) as configure,
            ):
                settings = _read_chat_settings(30, 2, proxy_socket="/run/nmr-api-proxy/proxy.sock")

                self.assertEqual(
                    configure.call_args.args[0]['transport']['proxy_socket'],
                    '/run/nmr-api-proxy/proxy.sock',
                )

                self.assertEqual(
                    [
                        (root / name)
                        for name in ('fast.toml', 'strong.toml', 'fast.key', 'strong.key')
                    ],
                    [
                        Path(call.args[0])
                        for call in read_material.call_args_list
                    ],
                )

                self.assertEqual(
                    [False, False, True, True],
                    [
                        call.kwargs.get('secret', False)
                        for call in read_material.call_args_list
                    ],
                )

        (services, secrets) = (settings.services, settings.diagnostic_secrets)

        self.assertEqual(secrets, ('fast-key', 'strong-key'))
        carriers = [service(exchange_seconds=5, connect_seconds=2) for service in services]

        self.assertEqual([carrier.spec.model for carrier in carriers], ['fast', 'strong'])
        self.assertEqual([carrier.spec.api_key for carrier in carriers], list(secrets))
        self.assertIsNot(carriers[0], services[0](exchange_seconds=5, connect_seconds=2))
