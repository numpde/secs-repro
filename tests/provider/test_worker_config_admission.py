"""The SDK child captures SECS configuration before initializing any model."""

from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from nmr_diagnostics import Sensitivity, render
from provider_core.diagnostic_reporting import admit_diagnostic
from provider_core.process_wire import frame, receive
from provider_core.startup_file import StartupFileRejected
from secs_inference.provider import main, worker_model, mock_runner
from secs_inference.provider.configuration_error import ConfigurationError


class WorkerConfigAdmissionTests(unittest.TestCase):
    def test_sdk_transport_preserves_configuration_reason_without_public_operator_labels(self):
        endpoint_name = 'operator-endpoint-fixture'
        with tempfile.TemporaryDirectory(prefix=endpoint_name) as directory:
            root = Path(directory)
            (root / 'first.toml').write_bytes(b'key = PRIVATE_PAYLOAD_CANARY')
            with patch.object(main, 'INTERPRETER_DIRECTORY', root):
                with self.assertRaises(ConfigurationError) as caught:
                    main._read_chat_settings(10, 1)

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
