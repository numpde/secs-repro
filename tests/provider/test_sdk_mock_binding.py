"""The SDK hosts the model-less offering without the legacy scientific frames."""

import asyncio
import os
from pathlib import Path
import select
import sys
from tempfile import TemporaryDirectory
import unittest

from provider_core.execution_setup import ExecutionSettings
from provider_core.runner_session import RunnerSession
from secs_inference.provider.mock_runner import MESSAGE, RESULT_SCHEMA_ID, MockRunner, construct


class SdkMockBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_sdk_worker_reuses_the_mock_contribution_and_retires_its_scratch(self):
        with TemporaryDirectory() as temporary:
            configuration = Path("/tmp/native-config")
            configuration.mkdir(mode=0o700)
            self.addCleanup(configuration.rmdir)
            snapshot = configuration / "worker.toml"
            snapshot.write_text('device = "cpu"\nmock_runner = true\n')
            snapshot.chmod(0o600)
            self.addCleanup(snapshot.unlink)
            root = Path(temporary)
            for name in ('ipc', 'scratch', 'status'):
                (root / name).mkdir(mode=0o700)
            lease = root / 'ipc/.owner-session.lock'
            lease.touch(mode=0o600)
            facts = lease.stat()
            endpoint = root / 'ipc/worker.sock'
            settings = ExecutionSettings({
                'backend': 'process',
                'host': {'input_bytes': 1024, 'result_bytes': 4096, 'state_values': 1,
                         'progress_records': 1, 'initialization_seconds': 4, 'retirement_seconds': 1},
                'operation_policy': {'queue_stop_request_seconds': 2, 'execution_stop_request_seconds': 2,
                                     'cleanup_overdue_flag_seconds': 1, 'reject_encoded_input_over_bytes': 1024,
                                     'reject_encoded_result_over_bytes': 2048},
                'resource_requirement': [],
            })
            session = RunnerSession(endpoint, role='secs-mock-binding',
                                    expected_lock_identity=(facts.st_dev, facts.st_ino),
                                    startup_seconds=4, retirement_seconds=4)
            with (root / 'native.log').open('wb') as log:
                runner = await asyncio.create_subprocess_exec(
                    sys.executable, '-I', '-m', 'provider_core.runner', '--role', 'secs-mock-binding',
                    '--socket', str(endpoint), '--scratch', str(root / 'scratch'),
                    '--status-directory', str(root / 'status'), '--owner-session-lifetime',
                    '--startup-seconds', '2', '--terminate-seconds', '1', '--kill-seconds', '1',
                    '--cleanup-seconds', '1', '--', sys.executable, '-I', '-B', '-m',
                    'provider_core.process_worker', stdout=log, stderr=log,
                )
                descriptor = None
                try:
                    async with settings.open_contribution(
                        contribution_type=MockRunner, constructor=construct, startup={}, process_session=session,
                    ) as (host, contribution):
                        call = settings.bind_call(host=host, contribution=contribution, method=MockRunner.run)
                        expected = {'schema_id': RESULT_SCHEMA_ID, 'mock_runner': True, 'message': MESSAGE}
                        self.assertEqual(await call(require_execution=lambda: None), expected)
                        pid = host.process_id
                        descriptor = os.pidfd_open(pid)
                        self.assertEqual(await call(require_execution=lambda: None), expected)
                        self.assertEqual(host.process_id, pid)
                    self.assertTrue(select.select([descriptor], [], [], 0)[0], 'Original worker is still alive')
                    self.assertTrue(session.retirement.scratch_released)
                    self.assertEqual(list((root / 'scratch').iterdir()), [])
                finally:
                    if descriptor is not None:
                        os.close(descriptor)
                    if runner.returncode is None:
                        runner.terminate()
                    await asyncio.wait_for(runner.wait(), 6)
