"""The scientific child admits its actual configuration before loading a model."""

import errno
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from secs_inference.provider import worker_model


class WorkerConfigAdmissionTests(unittest.TestCase):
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
