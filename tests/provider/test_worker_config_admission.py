"""The SDK child captures SECS configuration before initializing any model."""

from pathlib import Path
from dataclasses import dataclass
from types import SimpleNamespace
import asyncio
import json
import logging
import os
import socket
import ssl
import tempfile
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.api_config import ApiSettings, HttpsSettings

from nmr_diagnostics import Sensitivity, render
from provider_core.configuration import ConfigurationSnapshot
from provider_core.diagnostic_reporting import admit_diagnostic
from provider_core.process_wire import frame, receive
from provider_core.startup_file import StartupFileRejected
from provider_core.scientific import Contribution, operation
from secs_inference.provider import main, worker_model, mock_runner
from secs_inference.provider.configuration_error import ConfigurationError
from secs_inference.provider.config import decode_provider_config
from tests.interpreter_policy import interpreter_configuration


@dataclass(frozen=True, slots=True)
class StartupProbeResult:
    ready: bool


class StartupPolicyWitness(Contribution):
    def __init__(self, *, startup):
        super().__init__()

        Path(os.environ['SECS_REPORTING_STARTUP_WITNESS']).write_text(
            json.dumps(
                {
                    'root': logging.getLogger().getEffectiveLevel(),
                    'namespace': logging.getLogger('secs_startup_policy').getEffectiveLevel(),
                }
            )
        )

    @operation()
    def ready(self) -> StartupProbeResult:
        return StartupProbeResult(True)


def construct_startup_policy_witness(*, startup):
    return StartupPolicyWitness(startup=startup)


class StartupReportingHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_installed_native_constructor_observes_configured_startup_policy(self):
        raw = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_bytes()

        raw = (
            raw
            .replace(b'level = "INFO"', b'level = "ERROR"')
            .replace(
                b'[diagnostics]',
                b'[logging.namespaces]\n'
                b'secs_startup_policy = "DEBUG"\n'
                b'\n'
                b'[diagnostics]',
            )
        )

        config = decode_provider_config(raw)

        startup = main.Startup(
            config=config,
            clients=SimpleNamespace(
                settings=SimpleNamespace(http=SimpleNamespace(retirement_seconds=10, exchange_seconds=30)),
                provider_ref='provider:fixture',
            ),
            mock_index=False,
            mock_runner=True,
            interpreter_settings=None,
            store_http=None,
        )

        directory = self.enterContext(tempfile.TemporaryDirectory(prefix='secs-startup-policy-'))
        root = Path(directory)
        (endpoint, scratch, status) = ((root / name) for name in ('endpoint', 'scratch', 'status'))

        for path in (endpoint, scratch, status):
            path.mkdir(mode=0o700)

        (endpoint / '.owner-session.lock').touch(mode=0o600)
        witness = root / 'witness.json'
        socket_path = endpoint / 'worker.sock'

        environment = dict(
            os.environ,
            PYTHONPATH=str(Path(__file__).parent) + os.pathsep + os.environ.get('PYTHONPATH', ''),
            SECS_REPORTING_STARTUP_WITNESS=str(witness),
        )

        runner = await asyncio.create_subprocess_exec(
            sys.executable,
            '-B',
            '-m',
            'provider_core.runner',
            '--role',
            'secs',
            '--socket',
            str(socket_path),
            '--scratch',
            str(scratch),
            '--status-directory',
            str(status),
            '--owner-session-lifetime',
            '--startup-seconds',
            '10',
            '--terminate-seconds',
            '2',
            '--kill-seconds',
            '1',
            '--cleanup-seconds',
            '2',
            '--',
            sys.executable,
            '-B',
            '-m',
            'provider_core.process_worker',
            env=environment,
        )

        async def retire_runner():
            if runner.returncode is None:
                runner.terminate()

            await asyncio.wait_for(runner.wait(), 15)

        self.addAsyncCleanup(retire_runner)

        async with asyncio.timeout(10):
            while not socket_path.exists():
                self.assertIsNone(runner.returncode)
                await asyncio.sleep(0.01)

        async def serve(*, lifetime, resources, new_service, diagnostic_secrets, load_reporting):
            async with resources:
                self.assertEqual(json.loads(witness.read_text()), {'root': logging.ERROR, 'namespace': logging.DEBUG})

        with (
            patch.object(main, 'WORKER_SOCKET', socket_path),
            patch.object(main, 'ProviderLifetime'),
            patch.object(main, 'serve_provider', side_effect=serve),
            patch.object(
                main,
                'selected_contribution',
                return_value=(StartupPolicyWitness, construct_startup_policy_witness)
            ),
        ):
            await main.run_provider(startup, load_reporting=lambda: startup.config.reporting)

    async def test_original_startup_policy_reaches_native_host_before_contribution_start(self):
        raw = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_bytes()
        config = decode_provider_config(raw.replace(b'level = "INFO"', b'level = "ERROR"'))

        startup = main.Startup(
            config=config,
            clients=SimpleNamespace(
                settings=SimpleNamespace(http=SimpleNamespace(retirement_seconds=10, exchange_seconds=30)),
                provider_ref='provider:fixture',
            ),
            mock_index=False,
            mock_runner=True,
            interpreter_settings=None,
            store_http=None,
        )

        native = SimpleNamespace(close=Mock())
        host = AsyncMock()
        captured = []

        def create_host(*, process_session, load_reporting):
            self.assertIs(process_session, native)
            captured.append(load_reporting())

            return host

        execution = SimpleNamespace(
            create_host=create_host,
            start_contribution=AsyncMock(return_value=object()),
            operation_policy=object()
        )

        async def serve(*, lifetime, resources, new_service, diagnostic_secrets, load_reporting):
            self.assertIs(load_reporting(), config.reporting)
            self.assertEqual(diagnostic_secrets, ())

            async with resources as started:
                self.assertIs(started[0], host)
                self.assertEqual(captured, [config.reporting])

        with (
            patch.object(main, 'ExecutionSettings', return_value=execution),
            patch.object(main.RunnerSession, 'from_config', return_value=native),
            patch.object(main, 'ProviderLifetime'),
            patch.object(main, 'serve_provider', side_effect=serve),
        ):
            await main.run_provider(startup, load_reporting=lambda: config.reporting)

        self.assertEqual(len(captured), 1)
        self.assertIs(captured[0], config.reporting)
        execution.start_contribution.assert_awaited_once()
        self.assertEqual(captured[0].logging_level_name, 'ERROR')


class WorkerConfigAdmissionTests(unittest.TestCase):
    def test_startup_captures_configured_reporting_once_without_live_file_refresh(self):
        example = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_text()
        configuration = self.configuration(example.split('[execution]', 1)[0])

        settings = ApiSettings(
            SigningIdentity('https://api.test', 'credential:fixture', Ed25519PrivateKey.generate()),
            HttpsSettings(ssl.create_default_context(), 30, 10),
            'dev-local',
        )

        with (
            patch.object(main, 'api_settings_with_material', return_value=(settings, 'provider:fixture', object())),
            patch.dict(main.os.environ, {'SECS_MOCK_INDEX': '0', 'SECS_MOCK_RUNNER': '0'}),
            patch.object(ConfigurationSnapshot, 'load', wraps=ConfigurationSnapshot.load) as read,
        ):
            startup = main.capture_startup(configuration)

        read.assert_called_once_with(configuration)
        admitted = startup.config.reporting

        configuration.write_text(configuration.read_text().replace('level = "INFO"', 'level = "DEBUG"'))
        self.assertIs(startup.config.reporting, admitted)
        self.assertEqual(admitted.logging_level_name, 'INFO')

    def test_configuration_check_does_not_refuse_or_modify_retired_journal_state(self):
        example = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_text()
        configuration = self.configuration(example.split('[execution]', 1)[0])
        state = configuration.parent / 'state'

        state.mkdir(mode=0o700)
        journal = state / 'journal'

        journal.write_bytes(b'uninterpreted retired state')

        settings = ApiSettings(
            SigningIdentity('https://api.test', 'credential:fixture', Ed25519PrivateKey.generate()),
            HttpsSettings(ssl.create_default_context(), 30, 10),
            'dev-local',
        )

        with (
            patch.object(main, 'LIFETIME_DIRECTORY', state),
            patch.object(main, 'api_settings_with_material', return_value=(settings, 'provider:fixture', object())),
            patch.dict(main.os.environ, {'SECS_MOCK_INDEX': '0', 'SECS_MOCK_RUNNER': '0'}),
            patch.object(
                main,
                'serve_provider',
                side_effect=AssertionError('configuration check entered service')
            ) as serve,
        ):
            self.assertEqual(main.main(['--config', str(configuration), '--check-config']), 0)

        serve.assert_not_called()
        self.assertEqual(journal.read_bytes(), b'uninterpreted retired state')
        self.assertEqual(list(state.iterdir()), [journal])

    def test_sdk_transport_preserves_configuration_reason_without_public_operator_labels(self):
        endpoint_name = 'operator-endpoint-fixture'

        with tempfile.TemporaryDirectory(prefix=endpoint_name) as directory:
            root = Path(directory)

            (root / 'first.toml').write_bytes(b'key = PRIVATE_PAYLOAD_CANARY')

            configuration = interpreter_configuration()
            configuration['directory'] = str(root)

            with self.assertRaises(ConfigurationError) as caught:
                main._read_chat_settings(configuration, proxy_socket=None)

        original = admit_diagnostic(caught.exception)[0]
        (client, server) = socket.socketpair()

        try:
            client.sendall(frame(caught.exception))
            received = admit_diagnostic(receive(server))[0]
        finally:
            client.close()
            server.close()

        self.assertEqual(received.occurrence, original.occurrence)
        operator = render(received, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR}))

        self.assertIn('Cannot configure interpreter endpoints', operator)
        self.assertIn(endpoint_name, operator)
        self.assertIn('TOMLDecodeError', operator)
        self.assertNotIn('PRIVATE_PAYLOAD_CANARY', operator)
        public = render(received, allowed=frozenset({Sensitivity.PUBLIC}))

        self.assertNotIn(endpoint_name, public)
        self.assertNotIn('PRIVATE_PAYLOAD_CANARY', public)

    def configuration(self, document):
        directory = tempfile.TemporaryDirectory()

        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "worker.toml"

        path.write_text(document)
        path.chmod(0o600)

        return path

    def test_full_factory_captures_settings_without_loading_science(self):
        path = self.configuration(
            'checkpoint_directory = "/checkpoint"\n'
            'molformer_lock = "/input/lock.toml"\n'
            'device = "cpu"\n'
        )

        with (
            patch.object(worker_model, "Path", return_value=path),
            patch.dict(worker_model.os.environ, {"SECS_WORKER_DEVICE": "cpu"}),
        ):
            contribution = worker_model.construct(startup={})

        self.assertIs(type(contribution), worker_model.SecsContribution)
        self.assertIsNone(contribution.inference)
        self.assertIsNone(contribution.candidates)
        self.assertEqual(contribution.config.device, "cpu")

    def test_selected_contribution_must_match_the_captured_worker_mode(self):
        path = self.configuration('device = "cpu"\n'
            'mock_index = true\n')

        with (
            patch.object(worker_model, "Path", return_value=path),
            patch.dict(worker_model.os.environ, {"SECS_WORKER_DEVICE": "cpu"}),
        ):
            with self.assertRaises(ConfigurationError):
                worker_model.construct(startup={})

            contribution = worker_model.construct_mock_index(startup={})

        self.assertIs(type(contribution), worker_model.MockIndexContribution)
        self.assertEqual((contribution.config.initial_population_size, contribution.config.max_generations), (8, 1))

        with patch.object(mock_runner, "Path", return_value=path):
            with self.assertRaises(ConfigurationError):
                mock_runner.construct(startup={})

    def test_child_read_preserves_missing_and_oversized_configuration_failures(self):
        path = self.configuration(' ' * 65537)

        with patch.object(worker_model, "Path", return_value=path):
            with self.assertRaises(StartupFileRejected):
                worker_model.construct(startup={})

            path.unlink()

            with self.assertRaises(StartupFileRejected) as caught:
                worker_model.construct(startup={})

        self.assertIsInstance(caught.exception.cause, FileNotFoundError)

    def test_factory_diagnostic_keeps_schema_and_cause_without_private_configuration_text(self):
        path = self.configuration('PRIVATE_CONFIGURATION_CANARY = "secret"\n')

        with patch.object(worker_model, "Path", return_value=path):
            with self.assertRaises(ConfigurationError) as caught:
                worker_model.construct(startup={})

        evidence = admit_diagnostic(caught.exception)[0]
        projected = render(evidence, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR}))

        self.assertIn("checkpoint_directory", projected)
        self.assertIn("TypeError", projected)
        self.assertNotIn("PRIVATE_CONFIGURATION_CANARY", projected)
        self.assertNotIn('"secret"', projected)
