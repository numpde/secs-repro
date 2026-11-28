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
            causes = [item["failure"] for item in evidence["relationships"]]
            self.assertTrue(any(cause.get("errno") == errno.ENOENT for cause in causes))
            self.assertNotIn("private-worker-path.toml", json.dumps(evidence))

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
            self.assertEqual(json.loads(output.call_args.args[0])["failure"]["maximum_bytes"], 65536)
            self.assertIn("reading scientific worker configuration", output.call_args.args[0].decode())


if __name__ == "__main__":
    unittest.main()
