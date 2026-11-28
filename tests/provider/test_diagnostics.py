"""Scientific startup failures use the SDK sink before loading any model."""

import errno
import json
import unittest
from unittest.mock import patch

from secs_inference.provider import worker_model


class DiagnosticTests(unittest.TestCase):
    def test_configuration_parse_failure_keeps_its_cause_without_echoing_configuration(self):
        with (patch.object(worker_model, 'read_startup_file', return_value=b'private-input = [broken'),
              patch.object(worker_model, 'ScientificWorkerConfig') as load,
              patch.object(worker_model, 'write_stderr') as output):
            status = worker_model.main(['--session-fd', '3', '--lease-fd', '4', '--operation', 'fixture'])
        self.assertEqual(status, 1)
        load.assert_not_called()
        emitted = output.call_args.args[0]
        document = json.loads(emitted)
        self.assertIn('parsing scientific worker configuration', document['operation'])
        self.assertEqual(document['failure']['exception_type'], 'ConfigurationError')
        self.assertIn('TOMLDecodeError', emitted.decode())
        self.assertNotIn(b'private-input', emitted)

    def test_configuration_read_failure_preserves_the_observed_os_error(self):
        error = OSError(errno.EIO, 'private path supplied by the storage layer')
        with (patch.object(worker_model, 'read_startup_file', side_effect=error),
              patch.object(worker_model, 'ScientificWorkerConfig') as load,
              patch.object(worker_model, 'write_stderr') as output):
            status = worker_model.main(['--session-fd', '3', '--lease-fd', '4', '--operation', 'fixture'])
        self.assertEqual(status, 1)
        load.assert_not_called()
        emitted = output.call_args.args[0]
        document = json.loads(emitted)
        self.assertIn('reading scientific worker configuration', document['operation'])
        self.assertEqual(document['failure']['errno'], errno.EIO)
        self.assertNotIn(b'private path', emitted)

    def test_reporting_failure_retains_startup_failure_without_a_raw_traceback(self):
        original = OSError(errno.EIO, 'private storage detail')
        reporting = OSError(errno.ENOSPC, 'diagnostic sink unavailable')
        with (patch.object(worker_model, 'read_startup_file', side_effect=original),
              patch.object(worker_model, 'write_stderr', side_effect=reporting)):
            with self.assertRaises(SystemExit) as stopped:
                worker_model.main(['--session-fd', '3', '--lease-fd', '4', '--operation', 'fixture'])
        self.assertEqual(stopped.exception.code, 1)
        retained = stopped.exception.__cause__
        self.assertEqual(retained.exceptions, (original, reporting))
