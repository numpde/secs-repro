"""The actual SECS adapter must settle physical readers before source release."""

import asyncio
import errno
import json
import os
from pathlib import Path
import select
import signal
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from secs_inference.provider.worker import NativeWorkerExited, WorkerClient, WorkerDeadlineBeforeDispatch, WorkerError, WorkerStopUnconfirmed
from secs_inference.provider.worker_protocol import failure_response, scientific_worker_failure, InvalidFailureEnvelope, ScientificWorkerFailed, encode
from secs_inference.provider.worker_config_snapshot import capture


class WorkerDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_original_exchange_deadline_refuses_before_write(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            with self.assertRaises(WorkerDeadlineBeforeDispatch):
                await worker._exchange({"operation": "inspect"}, monotonic() - 1, lambda: None)
            worker._writer.write.assert_not_called()

    async def test_wait_timeout_does_not_claim_late_prewrite_refusal(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            original = worker._exchange
            entered, release = asyncio.Event(), asyncio.Event()
            async def delayed(command, deadline, permission):
                entered.set()
                await release.wait()
                return await original(command, deadline, permission)
            worker._exchange = delayed
            request = asyncio.create_task(worker.request({"operation": "inspect"}, deadline=monotonic() + 0.1,
                                                         require_execution=lambda: None))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                with self.assertRaises(TimeoutError) as caught:
                    await request
                self.assertIs(type(caught.exception), TimeoutError)
                release.set()
                await asyncio.gather(worker._pending, return_exceptions=True)
                self.assertIs(type(worker._pending.exception()), WorkerError)
                worker._writer.write.assert_not_called()
            finally:
                release.set()
                await worker.stop()

    async def test_retirement_does_not_retain_its_own_startup_stop_error(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            async def interrupted_open():
                raise WorkerError("SECS native startup was interrupted during scientific channel adoption")
            worker._opening = asyncio.create_task(interrupted_open())
            await asyncio.gather(worker._opening, return_exceptions=True)
            await worker.stop()
            self.assertTrue(worker.stopped)

    async def test_denied_attempt_startup_does_not_construct_runner(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            worker._lease_identity = AsyncMock(return_value=(1, 2))
            refusal = RuntimeError("fixture permission withdrawn")
            def deny():
                raise refusal
            with patch("secs_inference.provider.worker.AsyncRunnerSession") as runner:
                with self.assertRaises(RuntimeError) as caught:
                    await worker.check_ready(deadline=monotonic() + 5, require_execution=deny)
                self.assertIs(caught.exception, refusal)
                runner.assert_not_called()
                self.assertIsNone(worker.native)
                await worker.stop()
                self.assertTrue(worker.stopped)

    def client(self, directory):
        worker = WorkerClient(Path(directory) / "worker.sock", startup_seconds=10, retirement_seconds=10)
        worker._reader = object()
        worker._writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock(), wait_closed=AsyncMock())
        return worker

    async def cancel_before_reply_is_consumed(self, worker, frame):
        worker._reader = asyncio.StreamReader()
        dispatched = asyncio.Event()
        worker._writer.write.side_effect = lambda _frame: dispatched.set()
        request = asyncio.create_task(worker.request({"operation": "inspect"}, deadline=monotonic() + 5,
                                                     require_execution=lambda: None))
        await asyncio.wait_for(dispatched.wait(), 1)
        original = worker._pending
        original.add_done_callback(lambda _task: request.cancel("original caller interruption"))
        worker._reader.feed_data(encode(frame))
        with self.assertRaises(asyncio.CancelledError) as cancelled:
            await request
        self.assertEqual(cancelled.exception.args, ("original caller interruption",))
        self.assertIs(worker._pending, original)
        self.assertEqual(original.result(), frame)

    async def test_cancelled_caller_does_not_discard_a_completed_scientific_failure_frame(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            error = RuntimeError()
            error.__cause__ = OSError(errno.EIO, "private path")
            frame = failure_response(error)
            await self.cancel_before_reply_is_consumed(worker, frame)
            with self.assertRaises(ScientificWorkerFailed) as failure:
                await worker.stop()
            self.assertEqual(failure.exception.diagnostic.occurrence, scientific_worker_failure(frame).diagnostic.occurrence)
            self.assertTrue(worker.stopped)
            worker._writer.wait_closed.assert_awaited_once()

    async def test_cancelled_caller_retains_malformed_failure_as_unconfirmed(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            await self.cancel_before_reply_is_consumed(worker, {"outcome": "failed"})
            with self.assertRaises(WorkerError) as caught:
                await worker.stop()
            self.assertIs(type(caught.exception), InvalidFailureEnvelope)
            self.assertTrue(worker.stopped)

    async def test_completed_scientific_failure_survives_independent_native_retirement_failure(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            frame = failure_response(RuntimeError())
            await self.cancel_before_reply_is_consumed(worker, frame)
            cleanup = RuntimeError("Original native retirement remains unconfirmed")
            worker.native = SimpleNamespace(request_stop=Mock(), retirement_deadline=monotonic() + 5)
            with patch.object(worker, "_retire_native", new=AsyncMock(side_effect=cleanup)):
                with self.assertRaises(WorkerStopUnconfirmed) as failure:
                    await worker.stop()
            retained = failure.exception.__cause__
            self.assertIsInstance(retained, BaseExceptionGroup)
            self.assertEqual(retained.exceptions[0].diagnostic.occurrence, scientific_worker_failure(frame).diagnostic.occurrence)
            self.assertIs(retained.exceptions[1], cleanup)
            self.assertFalse(worker.stopped)
            worker._writer.wait_closed.assert_not_awaited()

    async def test_cancelled_caller_with_a_completed_success_does_not_invent_a_failure(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            await self.cancel_before_reply_is_consumed(worker, {"outcome": "inspected", "facts": {}})
            await worker.stop()
            self.assertTrue(worker.stopped)
            worker._writer.wait_closed.assert_awaited_once()

    async def test_expired_deadline_does_not_start_another_scientific_exchange(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            try:
                with self.assertRaises(TimeoutError):
                    await worker.request({"operation": "inspect"}, deadline=monotonic() - 1,
                                         require_execution=lambda: None)
                worker._writer.write.assert_not_called()
            finally:
                await worker.stop()

    async def test_queued_scientific_task_cannot_write_after_its_deadline_and_stop(self):
        with TemporaryDirectory() as temporary:
            worker = self.client(temporary)
            entered, release = asyncio.Event(), asyncio.Event()
            own = worker._own
            def deferred(operation, *arguments):
                async def delayed():
                    entered.set()
                    await release.wait()
                    return await operation(*arguments)
                return own(delayed)
            worker._own = deferred
            try:
                request = asyncio.create_task(worker.request({"operation": "inspect"}, deadline=monotonic() + 0.2,
                                                             require_execution=lambda: None))
                await asyncio.wait_for(entered.wait(), 1)
                with self.assertRaises(TimeoutError):
                    await request
                release.set()
                await asyncio.sleep(0)
                worker._writer.write.assert_not_called()
            finally:
                release.set()
                await worker.stop()


class NativeWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.workspace = TemporaryDirectory(prefix="secs-native-binding-")
        self.root = Path(self.workspace.name)
        for part in ("ipc", "scratch", "status"):
            (self.root / part).mkdir(mode=0o700)
        self.endpoint = self.root / "ipc/worker.sock"
        (self.endpoint.parent / ".owner-session.lock").touch(mode=0o600)
        self.pid_file = self.root / "worker.pid"
        self.owner = self.worker = None
        self.log = (self.root / "supervisor.log").open("wb")

    async def start(self, mode="normal", *, scratch="scratch", config_file=None):
        config_arguments = () if config_file is None else ("--config-file", str(config_file))
        self.owner = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-m", "provider_core.runner", "--role", "secs",
            "--socket", str(self.endpoint), "--scratch", str(self.root / scratch),
            "--status-directory", str(self.root / "status"), "--owner-session-lifetime",
            "--startup-seconds", "2", "--terminate-seconds", "2", "--kill-seconds", "2",
            "--cleanup-seconds", "2", "--", sys.executable, "-I",
            str(Path(__file__).with_name("native_worker_fixture.py")), "--mode", mode,
            "--pid-file", str(self.pid_file), *config_arguments, stdout=self.log, stderr=self.log,
        )
        if self.worker is None:
            self.worker = WorkerClient(self.endpoint, startup_seconds=10, retirement_seconds=10, observation_seconds=2)

    async def asyncTearDown(self):
        try:
            if self.worker is not None:
                try:
                    await asyncio.wait_for(self.worker.stop(), 12)
                except Exception:
                    # Post-assertion containment does not establish a test's proof.
                    pass
            if self.owner is not None and self.owner.returncode is None:
                self.owner.terminate()
                await asyncio.wait_for(self.owner.wait(), 20)
        finally:
            self.log.close()
            self.workspace.cleanup()

    def assert_retired(self, descriptor):
        self.assertTrue(select.select([descriptor], [], [], 0)[0], "The original PID remains alive")
        self.assertTrue(self.worker.native.session.retirement.scratch_released)
        self.assertEqual(list((self.root / "scratch").iterdir()), [])

    async def test_dispatched_execution_timeout_retires_original_native_owner(self):
        await self.start("unconfirmed_execute")
        await self.worker.check_ready(deadline=monotonic() + 10)
        pid = int(self.pid_file.read_text())
        descriptor = os.pidfd_open(pid)
        try:
            with self.assertRaises(TimeoutError):
                await self.worker.request({"operation": "execute"}, deadline=monotonic() + 1,
                                          require_execution=lambda: None)
            self.assertTrue(Path(str(self.pid_file) + ".entered").exists())
            await self.worker.stop()
            self.assert_retired(descriptor)
        finally:
            os.close(descriptor)

    async def test_fresh_children_read_one_worker_config_snapshot(self):
        source, snapshot = self.root / "operator.toml", self.root / "snapshot.toml"
        source.write_text("seed = 42\n")
        source.chmod(0o600)
        capture(source, snapshot, "cuda:0")
        await self.start(config_file=snapshot)
        await self.worker.check_ready(deadline=monotonic() + 10)
        first = await self.worker.request({"operation": "config"}, deadline=monotonic() + 3)
        source.write_text("seed = 99\n")
        await self.worker.stop()
        await self.worker.check_ready(deadline=monotonic() + 10)
        second = await self.worker.request({"operation": "config"}, deadline=monotonic() + 3)
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertEqual((first["config"], second["config"]), ("seed = 42\n", "seed = 42\n"))
        self.assertEqual(source.read_text(), "seed = 99\n")

    async def test_cancelled_startup_waiter_retains_the_original_failed_frame(self):
        await self.start("startup_failure")
        own = self.worker._own
        def cancel_after_open(operation, *arguments):
            original = own(operation, *arguments)
            if operation == self.worker._open:
                original.add_done_callback(lambda _task: caller.cancel("original startup interruption"))
            return original
        self.worker._own = cancel_after_open
        caller = asyncio.create_task(self.worker.check_ready(deadline=monotonic() + 10))
        with self.assertRaises(asyncio.CancelledError) as cancelled:
            await caller
        self.assertEqual(cancelled.exception.args, ("original startup interruption",))
        original_failure = self.worker._opening.exception()
        self.assertIsInstance(original_failure, ScientificWorkerFailed)
        with self.assertRaises(ScientificWorkerFailed) as observed:
            await self.worker.stop()
        self.assertIs(observed.exception, original_failure)
        self.assertTrue(self.worker.stopped)
        self.assertTrue(self.worker.native.session.retirement.scratch_released)

    async def test_observed_startup_failure_is_not_reported_again_during_retirement(self):
        await self.start("startup_failure")
        with self.assertRaises(ScientificWorkerFailed):
            await self.worker.check_ready(deadline=monotonic() + 10)
        await self.worker.stop()
        self.assertTrue(self.worker.stopped)
        self.assertTrue(self.worker.native.session.retirement.scratch_released)

    async def test_malformed_startup_failure_is_not_an_admitted_child_failure(self):
        await self.start("startup_malformed")
        with self.assertRaises(WorkerError) as caught:
            await self.worker.check_ready(deadline=monotonic() + 10)
        self.assertIs(type(caught.exception), InvalidFailureEnvelope)
        await self.worker.stop()
        self.assertTrue(self.worker.stopped)

    async def test_cancelled_startup_waiter_retains_malformed_failure(self):
        await self.start("startup_malformed")
        own = self.worker._own
        def cancel_after_open(operation, *arguments):
            original = own(operation, *arguments)
            if operation == self.worker._open:
                original.add_done_callback(lambda _task: caller.cancel("original startup interruption"))
            return original
        self.worker._own = cancel_after_open
        caller = asyncio.create_task(self.worker.check_ready(deadline=monotonic() + 10))
        with self.assertRaises(asyncio.CancelledError):
            await caller
        original_failure = self.worker._opening.exception()
        self.assertIs(type(original_failure), InvalidFailureEnvelope)
        with self.assertRaises(WorkerError) as caught:
            await self.worker.stop()
        self.assertIs(caught.exception, original_failure)
        self.assertTrue(self.worker.stopped)

    async def fatal_probe(self, mode):
        await self.start()
        probe = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(Path(__file__).with_name("native_fatal_probe.py")), str(self.endpoint), mode,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(probe.communicate(), 20)
        self.assertEqual(probe.returncode, 0, stderr.decode())
        self.assertEqual(json.loads(stdout), {"retired": True, "fatal_observed": True})

    async def test_contained_scientific_task_exit_is_retained_through_physical_retirement(self):
        await self.fatal_probe("science")

    async def test_original_control_future_fatal_requires_physical_proof_under_the_same_deadline(self):
        await self.fatal_probe("control")

    async def test_healthy_serial_work_reuses_one_loaded_child(self):
        await self.start()
        await self.worker.check_ready(deadline=monotonic() + 10)
        first = await self.worker.request({"operation": "pid"}, deadline=monotonic() + 3)
        generation = self.worker.native.session.operation
        await self.worker.check_ready(deadline=monotonic() + 3)
        second = await self.worker.request({"operation": "pid"}, deadline=monotonic() + 3)
        self.assertEqual(first["pid"], second["pid"])
        self.assertEqual(second["calls"], 2)
        self.assertEqual(self.worker.native.session.operation, generation)
        descriptor = os.pidfd_open(first["pid"])
        try:
            await self.worker.stop()
            self.assert_retired(descriptor)
        finally:
            os.close(descriptor)

    async def test_deadline_stops_a_resistant_child_while_an_api_observer_is_blocked(self):
        await self.start()
        await self.worker.check_ready(deadline=monotonic() + 10)
        pid = (await self.worker.request({"operation": "pid"}, deadline=monotonic() + 3))["pid"]
        descriptor = os.pidfd_open(pid)
        release, waiting = asyncio.Event(), asyncio.Event()
        async def api_observer():
            waiting.set()
            await release.wait()
        observer = asyncio.create_task(api_observer())
        entered = self.root / "entered"
        deadline = monotonic() + 2
        request = asyncio.create_task(self.worker.request({"operation": "hang", "entered": str(entered)}, deadline=deadline))
        try:
            await asyncio.wait_for(waiting.wait(), 1)
            async with asyncio.timeout(2):
                while not entered.exists():
                    await asyncio.sleep(0.01)
            with self.assertRaises(TimeoutError):
                await request
            await self.worker.stop()
            self.assert_retired(descriptor)
            self.assertFalse(observer.done(), "Native cleanup depended on the blocked API observer")
            self.assertLess(monotonic() - deadline, 10)
            self.assertEqual(self.worker.native.session.retirement.returncode, -signal.SIGKILL)
            self.assertIsNone(self.worker.native.session.original_exit)
        finally:
            release.set()
            await asyncio.gather(observer, request, return_exceptions=True)
            os.close(descriptor)

    async def test_actual_child_failure_retains_structural_causes_without_private_messages(self):
        await self.start()
        await self.worker.check_ready(deadline=monotonic() + 10)
        pid = (await self.worker.request({"operation": "pid"}, deadline=monotonic() + 3))["pid"]
        descriptor = os.pidfd_open(pid)
        try:
            response = await self.worker.request({"operation": "fail"}, deadline=monotonic() + 3)
            self.assertEqual(response["outcome"], "failed")
            captured = scientific_worker_failure(response).diagnostic
            self.assertEqual(captured.error_type, "RuntimeError")
            self.assertEqual(captured.cause.error_type, "OSError")
            self.assertNotIn("private fixture", json.dumps(response))
            await self.worker.stop()
            self.assert_retired(descriptor)
        finally:
            os.close(descriptor)

    async def test_repeated_retired_generations_release_the_shared_control_threads(self):
        await self.start()
        tasks = Path("/proc/self/task")
        baseline = len(tuple(tasks.iterdir()))
        generations = []
        for _generation in range(5):
            await self.worker.check_ready(deadline=monotonic() + 10)
            generations.append(self.worker.native.session.operation)
            await self.worker.stop()
            async with asyncio.timeout(1):
                while len(tuple(tasks.iterdir())) > baseline:
                    await asyncio.sleep(0.01)
            self.assertEqual(len(tuple(tasks.iterdir())), baseline)
        self.assertEqual(len(set(generations)), 5)

    async def test_replacement_supervisor_cannot_prove_cleanup_of_the_original_scratch(self):
        await self.start()
        await self.worker.check_ready(deadline=monotonic() + 10)
        pid = (await self.worker.request({"operation": "pid"}, deadline=monotonic() + 3))["pid"]
        original = self.worker.native.session
        retained = tuple((self.root / "scratch").iterdir())
        self.assertTrue(retained)
        with self.assertRaises(TimeoutError):
            await self.worker.native.observe_retirement(wait_seconds=0.01)
        reader = self.worker.native.reader
        descriptor = os.pidfd_open(pid)
        try:
            self.owner.kill()
            await self.owner.wait()
            if not select.select([descriptor], [], [], 0)[0]:
                os.kill(pid, signal.SIGKILL)
            async with asyncio.timeout(3):
                while not reader.done() or not select.select([descriptor], [], [], 0)[0]:
                    await asyncio.sleep(0.01)
            self.assertIsNotNone(self.worker.native.retirement_failure)
            replacement = self.root / "replacement-scratch"
            replacement.mkdir(mode=0o700)
            await self.start(scratch=replacement.name)
            with self.assertRaises(WorkerStopUnconfirmed):
                await self.worker.stop()
            self.assertFalse(self.worker.stopped)
            self.assertIs(self.worker.native.reader, reader)
            self.assertEqual(original.expected_lock_identity, self.worker.proof.session.lock_identity)
            self.assertNotEqual(original.generation, self.worker.proof.session.generation)
            self.assertEqual(tuple((self.root / "scratch").iterdir()), retained)
            self.assertTrue(self.worker.proof.session.retirement.scratch_released)
        finally:
            os.close(descriptor)

    async def test_startup_exit_is_observed_before_local_interruption_and_survives_cleanup(self):
        await self.start("startup_exit")
        opening = asyncio.create_task(self.worker.check_ready(deadline=monotonic() + 10))
        async with asyncio.timeout(3):
            while not self.pid_file.exists():
                await asyncio.sleep(0.01)
        descriptor = os.pidfd_open(int(self.pid_file.read_text()))
        try:
            Path(str(self.pid_file) + ".exit").touch()
            with self.assertRaises(NativeWorkerExited) as caught:
                await opening
            original = caught.exception.runner.original_exit
            self.assertEqual(original.returncode, 23)
            await self.worker.stop()
            self.assertIs(caught.exception.runner.original_exit, original)
            self.assert_retired(descriptor)
        finally:
            os.close(descriptor)

    async def test_startup_science_eof_with_a_live_child_joins_one_control_reader_after_stop(self):
        await self.start("startup_eof_alive")
        with self.assertRaises(WorkerError):
            await self.worker.check_ready(deadline=monotonic() + 10)
        original = self.worker.native.reader
        self.assertFalse(original.done())
        descriptor = os.pidfd_open(int(self.pid_file.read_text()))
        try:
            await self.worker.stop()
            self.assertIs(self.worker.native.reader, original)
            self.assert_retired(descriptor)
            self.assertIsNone(self.worker.native.session.original_exit)
        finally:
            os.close(descriptor)
