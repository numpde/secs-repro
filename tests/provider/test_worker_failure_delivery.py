"""Scientific failure delivery keeps the original cause if the peer disappears."""

import json
import socket
import struct
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from provider_core.diagnostic_reporting import admit_diagnostic
from nmr_diagnostics import DiagnosticCodec, Sensitivity, render
from provider_core.startup_file import read_startup_file
from secs_inference.provider.worker_protocol import WorkerError, receive, send, serve_scientific_session, scientific_worker_failure


class WorkerFailureDeliveryTests(unittest.TestCase):
    def test_worker_failure_keeps_an_explicit_read_cause_suppressed_from_text_tracebacks(self):
        client, server = socket.socketpair()
        with TemporaryDirectory() as directory:
            private = Path(directory) / 'private-worker-source.toml'

            def load_handler():
                read_startup_file(private, maximum_bytes=16)

            thread = threading.Thread(target=serve_scientific_session, args=(server, load_handler))
            thread.start()
            try:
                frame = receive(client)
                captured = scientific_worker_failure(frame).diagnostic
                self.assertEqual(captured.error_type, 'StartupFileRejected')
                self.assertEqual(len(captured.children), 1)
                self.assertEqual(captured.children[0].error_type, 'FileNotFoundError')
                self.assertEqual(captured.occurrence, scientific_worker_failure(frame).diagnostic.occurrence)
                operator_view = render(captured, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR}))
                self.assertIn('read_startup_file', operator_view)
                self.assertIn(private.name, operator_view)
                self.assertNotIn(private.name, render(captured, allowed=frozenset({Sensitivity.PUBLIC})))
            finally:
                client.close()
                thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_invalid_json_frame_is_a_worker_error_with_original_cause(self):
        for payload, cause_type in ((b'{"token":"private-fixture', json.JSONDecodeError),
                                    (b"\xff", UnicodeDecodeError)):
            with self.subTest(length=len(payload)):
                reader, writer = socket.socketpair()
                try:
                    writer.sendall(struct.pack("!I", len(payload)) + payload)
                    with self.assertRaises(WorkerError) as caught:
                        receive(reader)
                    self.assertIs(type(caught.exception.__cause__), cause_type)
                    self.assertNotIn("private-fixture", str(caught.exception))
                    self.assertNotIn("private-fixture", DiagnosticCodec().encode(admit_diagnostic(caught.exception)[0]).decode())
                finally:
                    reader.close()
                    writer.close()

    def test_disconnected_peer_retains_original_failure_without_private_text(self):
        client, server = socket.socketpair()
        entered, release = threading.Event(), threading.Event()
        original = RuntimeError("private scientific result 987654.321")
        observed = []

        def handler(_command):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release handler")
            raise original

        def run():
            try:
                serve_scientific_session(server, lambda: handler)
            except Exception as error:
                observed.append(error)

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertEqual(receive(client), {"outcome": "ready"})
            send(client, {"operation": "execute"})
            self.assertTrue(entered.wait(5))
            client.close()
            release.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(observed), 1)
            self.assertIsInstance(observed[0], OSError)
            self.assertIs(observed[0].__context__, original)
            captured, _ = admit_diagnostic(observed[0])
            self.assertEqual(captured.context.error_type, "RuntimeError")
            evidence = DiagnosticCodec().encode(captured).decode()
            self.assertNotIn("987654.321", evidence)
        finally:
            client.close()
            release.set()
            thread.join(5)


if __name__ == "__main__":
    unittest.main()
