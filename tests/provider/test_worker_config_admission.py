"""The scientific child admits its actual configuration before loading a model."""

import errno
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from nmr_diagnostics import Sensitivity, render
from provider_core.diagnostic_reporting import admit_diagnostic
from provider_core.process_wire import frame, receive
from secs_inference.provider import main, worker_model
from secs_inference.provider.configuration_error import ConfigurationError
from secs_inference.provider.interpreter_config import decode_endpoint


class WorkerConfigAdmissionTests(unittest.TestCase):
    def test_sdk_transport_preserves_configuration_reason_without_public_operator_labels(self):
        endpoint_name = 'operator-endpoint-fixture'
        def malformed_endpoint(*arguments):
            return (decode_endpoint(endpoint_name, b'key = PRIVATE_PAYLOAD_CANARY'),)
        with patch.object(main, 'read_endpoints', side_effect=malformed_endpoint):
            with self.assertRaises(ConfigurationError) as caught:
                main._read_chat_settings(10, 1)
        original = admit_diagnostic(caught.exception)[0]
        client, server = socket.socketpair()
        try:
            client.sendall(frame(caught.exception))
            received = admit_diagnostic(receive(server))[0]
        finally:
            client.close()
            server.close()
        self.assertEqual(received.occurrence, original.occurrence)
        operator = render(received, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR}))
        self.assertIn('is not valid TOML', operator)
        self.assertIn(endpoint_name, operator)
        self.assertIn('TOMLDecodeError', operator)
        self.assertNotIn('PRIVATE_PAYLOAD_CANARY', operator)
        public = render(received, allowed=frozenset({Sensitivity.PUBLIC}))
        self.assertNotIn(endpoint_name, public)
        self.assertNotIn('PRIVATE_PAYLOAD_CANARY', public)

    def test_missing_configuration_reports_safe_original_cause(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-worker-path.toml"
            with (patch.object(worker_model, "Path", return_value=path),
                  patch.object(worker_model, "write_stderr") as output):
                status = worker_model.main(["--session-fd", "-1", "--lease-fd", "-1", "--operation", "test"])
            evidence = json.loads(output.call_args.args[0])["failure"]
            self.assertEqual(status, 1)
            self.assertEqual(evidence["exception_type"], "StartupFileRejected")
            self.assertTrue(evidence["diagnostic_ref"])
            self.assertIn("FileNotFoundError", evidence["message"])
            self.assertIn(f"['errno', {errno.ENOENT}]", evidence["message"])
            self.assertIn(path.name, evidence["message"])

    def test_valid_configuration_reaches_session_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "worker.toml"
            path.write_text('checkpoint_directory = "/checkpoint"\nmolformer_lock = "/input/lock.toml"\n')
            path.chmod(0o600)
            with (patch.object(worker_model, "Path", return_value=path),
                  patch.object(worker_model, "write_stderr") as output):
                status = worker_model.main(["--session-fd", "-1", "--lease-fd", "-1", "--operation", "test"])
            self.assertEqual(status, 1)
            self.assertIn("adopting the inherited scientific socket", output.call_args.args[0].decode())
            self.assertIn("require distinct open descriptors", output.call_args.args[0].decode())

    def test_oversized_configuration_is_rejected_at_child_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "worker.toml"
            path.write_bytes(b" " * 65537)
            with (patch.object(worker_model, "Path", return_value=path),
                  patch.object(worker_model, "write_stderr") as output):
                status = worker_model.main(["--session-fd", "-1", "--lease-fd", "-1", "--operation", "test"])
            self.assertEqual(status, 1)
            evidence = json.loads(output.call_args.args[0])["failure"]
            self.assertEqual(evidence["exception_type"], "StartupFileRejected")
            self.assertTrue(evidence["diagnostic_ref"])
            self.assertIn("file_bytes=65537", evidence["message"])
            self.assertIn("allowed_file_bytes=65536", evidence["message"])
            self.assertIn("reading scientific worker configuration", output.call_args.args[0].decode())


if __name__ == "__main__":
    unittest.main()
