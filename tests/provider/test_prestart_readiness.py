"""An idle native exit is settled before the serial runtime admits more work."""

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from provider_core.attempt_record import RecoveryScope
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts
from provider_core.ownership import AttemptClaims, LiveAttemptLimits
from secs_inference.provider.runtime import run_execution
from secs_inference.provider.main import _report_idle_exit_diagnostic
from secs_inference.provider.worker import NativeWorkerExited, WorkerClient


class PreStartReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_during_discovery_does_not_start_the_returned_job(self):
        stop, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        facts = FeedInputFacts("job:chosen", "nmr.job.specification.text.v1",
                               "sha256:" + sha256(b"C2H6O").hexdigest(), 5)
        events = []

        class Discovery:
            async def jobs(self, **_query):
                entered.set()
                await release.wait()
                return SimpleNamespace(jobs=(SimpleNamespace(input=facts),))

        class Worker:
            async def check_ready(self, *, deadline):
                events.append("worker readiness")

        def assemble(_pending):
            events.append("controller admission")
            raise AssertionError("A stopped service must not start a returned Job")

        task = asyncio.create_task(run_execution(
            api=Discovery(), scope=None, claims=None, stop=stop, poll_seconds=0.01,
            assemble=assemble, worker=Worker(), startup_seconds=5, prose_services=(),
        ))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            stop.set()
            release.set()
            await asyncio.wait_for(task, 2)
            self.assertEqual(events, [])
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_idle_retirement_does_not_consume_replacement_startup_window(self):
        stop, events = asyncio.Event(), []
        clock = [100.0]
        facts = FeedInputFacts("job:chosen", "nmr.job.specification.text.v1",
                               "sha256:" + sha256(b"C2H6O").hexdigest(), 5)

        class Discovery:
            async def jobs(self, **_query):
                return SimpleNamespace(jobs=(SimpleNamespace(input=facts),))

        class Worker:
            idle_exit_diagnostic_failure = None

            async def check_ready(self, *, deadline):
                events.append(("ready", deadline))
                if len(events) == 1:
                    runner = SimpleNamespace(original_exit=SimpleNamespace(returncode=70))
                    raise NativeWorkerExited(runner, RuntimeError("idle exit"))

            async def stop(self):
                events.append(("retired", clock[0]))
                clock[0] += 10

        class Controller:
            shutdown_ready = True

            async def run(self, _pending):
                events.append(("admitted", clock[0]))
                stop.set()

        claims = AttemptClaims.live(limits=LiveAttemptLimits(1, 131072, 2097152))
        worker = Worker()
        diagnostic = OSError("fixture diagnostic sink failure")
        with patch("secs_inference.provider.runtime.monotonic", side_effect=lambda: clock[0]), \
             patch("secs_inference.provider.runtime.failure_evidence", return_value={}), \
             patch("secs_inference.provider.runtime._LOG.warning", side_effect=diagnostic):
            await run_execution(
                api=Discovery(), scope=RecoveryScope("https://api.test", "provider:test", "secs", "idle"),
                claims=claims, stop=stop, poll_seconds=0.01, assemble=lambda _pending: Controller(),
                worker=worker, startup_seconds=5, prose_services=(),
            )
        self.assertEqual(events, [("ready", 105), ("retired", 100), ("ready", 115), ("admitted", 110)])
        exit_failure, sink_failure = worker.idle_exit_diagnostic_failure
        self.assertIsInstance(exit_failure, NativeWorkerExited)
        self.assertIs(sink_failure, diagnostic)
        with patch("secs_inference.provider.main.write_stderr") as notice:
            _report_idle_exit_diagnostic(worker)
        document = json.loads(notice.call_args.args[0])
        self.assertEqual(document["returncode"], 70)
        self.assertEqual(document["diagnostic_error_type"], "OSError")
        self.assertNotIn("fixture diagnostic sink failure", str(document))
        with patch("secs_inference.provider.main.write_stderr", side_effect=OSError("fallback failed")):
            _report_idle_exit_diagnostic(worker)

    async def test_unsettled_controller_blocks_discovery_of_another_job(self):
        stop, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        facts = FeedInputFacts("job:chosen", "nmr.job.specification.text.v1",
                               "sha256:" + sha256(b"C2H6O").hexdigest(), 5)
        queries = []

        class Discovery:
            async def jobs(self, **query):
                queries.append(query)
                return SimpleNamespace(jobs=(SimpleNamespace(input=facts),))

        class Controller:
            shutdown_ready = True

            async def run(self, _pending):
                entered.set()
                await release.wait()
                stop.set()

        class Worker:
            async def check_ready(self, *, deadline):
                pass

        claims = AttemptClaims.live(limits=LiveAttemptLimits(1, 131072, 2097152))
        task = asyncio.create_task(run_execution(
            api=Discovery(), scope=RecoveryScope("https://api.test", "provider:test", "secs", "serial"),
            claims=claims, stop=stop, poll_seconds=0.01, assemble=lambda _pending: Controller(),
            worker=Worker(), startup_seconds=5, prose_services=(),
        ))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.sleep(0.05)
            self.assertEqual(len(queries), 1)
            self.assertIs(queries[0]["has_provider_execution_attempt"], False)
            self.assertFalse(task.done())
        finally:
            release.set()
            await asyncio.wait_for(task, 2)

    async def test_idle_exit_is_retired_and_replaced_before_controller_admission(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for part in ("ipc", "scratch", "status"):
                (root / part).mkdir(mode=0o700)
            endpoint = root / "ipc/worker.sock"
            (endpoint.parent / ".owner-session.lock").touch(mode=0o600)
            pid_file = root / "worker.pid"
            supervisor = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-m", "provider_core.runner", "--role", "secs",
                "--socket", str(endpoint), "--scratch", str(root / "scratch"),
                "--status-directory", str(root / "status"), "--owner-session-lifetime",
                "--startup-seconds", "2", "--terminate-seconds", "2", "--kill-seconds", "2",
                "--cleanup-seconds", "2", "--", sys.executable, "-P",
                "/workspace/tests/integration/native_worker_fixture.py", "--mode", "normal",
                "--pid-file", str(pid_file), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            worker = WorkerClient(endpoint, startup_seconds=5, retirement_seconds=5, observation_seconds=1)
            descriptor = None
            try:
                await worker.check_ready(deadline=monotonic() + 5)
                idle_pid = (await worker.request({"operation": "pid"}, deadline=monotonic() + 2))["pid"]
                descriptor = os.pidfd_open(idle_pid)
                original_operation = worker.native.session.operation
                original = worker.native
                os.kill(idle_pid, signal.SIGKILL)
                async with asyncio.timeout(2):
                    while not select.select([descriptor], [], [], 0)[0]:
                        await asyncio.sleep(0.01)
                stop, admitted = asyncio.Event(), []
                facts = FeedInputFacts("job:chosen", "nmr.job.specification.text.v1",
                                       "sha256:" + sha256(b"C2H6O").hexdigest(), 5)
                class Discovery:
                    async def jobs(self, **_query):
                        return SimpleNamespace(jobs=(SimpleNamespace(input=facts),))
                class Controller:
                    shutdown_ready = True
                    async def run(self, _pending):
                        admitted.append((int(pid_file.read_text()), worker.native.session.operation))
                        stop.set()
                claims = AttemptClaims.live(limits=LiveAttemptLimits(1, 131072, 2097152))
                await run_execution(api=Discovery(), scope=RecoveryScope("https://api.test", "provider:test", "secs", "idle"),
                                    claims=claims, stop=stop, poll_seconds=0.01, assemble=lambda _pending: Controller(),
                                    worker=worker, startup_seconds=5, prose_services=())
                self.assertEqual(len(admitted), 1)
                self.assertNotEqual(admitted[0][0], idle_pid, "Controller admission borrowed an already-dead idle child")
                self.assertNotEqual(admitted[0][1], original_operation)
                self.assertTrue(original.reader.done())
                self.assertTrue(original.session.retirement.scratch_released)
                self.assertEqual(original.session.original_exit.returncode, -signal.SIGKILL)
                self.assertFalse(claims.live_owners())
            finally:
                try:
                    await worker.stop()
                finally:
                    if descriptor is not None:
                        os.close(descriptor)
                    if supervisor.returncode is None:
                        supervisor.terminate()
                    await asyncio.wait_for(supervisor.wait(), 10)
