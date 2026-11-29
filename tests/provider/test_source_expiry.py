"""Fixed source expiry gates actual dispatch and joins readers before removal."""

import asyncio
import os
from pathlib import Path
import select
import socket
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.upload_workspace import UploadWorkspaceExpired
from provider_core.validation.upstream.nmr.v1.upload_response import UploadSet
from secs_inference.provider.session import SecsSession
from secs_inference.provider.sources import AttemptSources
from secs_inference.provider.worker import WorkerClient, WorkerError
from secs_inference.provider.worker_protocol import encode, receive_async
from test_sdk_session import admission


class SourceExpiryTests(unittest.IsolatedAsyncioTestCase):
    def session(self, root, worker, *, retirement_seconds=1, file_retirement_seconds=0.1):
        sources = AttemptSources(
            job_ref="job:chosen", api=object(), store=object(), store_origin="https://store.example",
            directory=root / "sources", max_upload_bytes=10, max_total_bytes=20,
            retirement_seconds=retirement_seconds, file_retirement_seconds=file_retirement_seconds,
            stopping=asyncio.Event(),
        )
        session = SecsSession(worker=worker, sources=sources,
                              interpreter_settings=SimpleNamespace(diagnostic_secrets=()),
                              work_seconds=10, interpretation_seconds=10, startup_seconds=5)
        session._acknowledged, _ = admission()
        return session

    async def open_sources(self, session, *, expires_at, retire_readers=None, retire_uploads=None):
        uploads = SimpleNamespace(inspect=AsyncMock(return_value=UploadSet("job:chosen", ())),
                                  retire=retire_uploads or AsyncMock())
        with patch("secs_inference.provider.sources.JobUploads", return_value=uploads):
            await session.sources.open(deadline=expires_at,
                                       retire_readers=retire_readers or session._retire_readers)

    async def channel(self, root):
        left, right = socket.socketpair()
        left.setblocking(False)
        right.setblocking(False)
        worker = WorkerClient(root / "worker.sock", startup_seconds=5,
                              retirement_seconds=1, observation_seconds=0.1)
        worker._reader, worker._writer = await asyncio.open_connection(sock=left)
        reader, writer = await asyncio.open_connection(sock=right)
        commands = []
        async def serve():
            try:
                while True:
                    command = await receive_async(reader)
                    commands.append(command["operation"])
                    writer.write(encode({"outcome": "ready" if command["operation"] == "ready" else "inspected"}))
                    await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()
        peer = asyncio.create_task(serve())
        self.addAsyncCleanup(peer_cleanup, worker, peer)
        return worker, commands

    async def test_idle_expiry_refuses_source_dispatch_but_preserves_warm_channel(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            worker, commands = await self.channel(root)
            session = self.session(root, worker)
            await self.open_sources(session, expires_at=monotonic() + 1.15)
            await asyncio.wait_for(session.sources._workspace.wait_closed(), 2)
            self.assertFalse(session.sources.directory.exists())
            self.assertEqual(await worker.request({"operation": "ready"}, deadline=monotonic() + 1),
                             {"outcome": "ready"})
            with self.assertRaises(UploadWorkspaceExpired):
                await session._request({"operation": "inspect"}, monotonic() + 1,
                                       require_execution=lambda: None)
            self.assertEqual(commands, ["ready"])

    async def test_expiry_between_request_and_final_write_refuses_the_frame(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            worker, commands = await self.channel(root)
            session = self.session(root, worker)
            waiting, retiring, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            original = worker._exchange
            async def delayed_exchange(*arguments):
                waiting.set()
                await retiring.wait()
                return await original(*arguments)
            async def retire_readers(*, deadline):
                retiring.set()
                await release.wait()
                await session._retire_readers(deadline=deadline)
            worker._exchange = delayed_exchange
            await self.open_sources(session, expires_at=monotonic() + 1.15, retire_readers=retire_readers)
            request = asyncio.create_task(session._request({"operation": "inspect"}, monotonic() + 2,
                                                           require_execution=lambda: None))
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                with self.assertRaises(UploadWorkspaceExpired):
                    await asyncio.wait_for(request, 1)
                self.assertEqual(commands, [])
            finally:
                release.set()
                await session.sources.retire()

    async def test_expiry_kills_and_reaps_original_reader_before_unlink(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for part in ("ipc", "scratch", "status"):
                (root / part).mkdir(mode=0o700)
            endpoint = root / "ipc/worker.sock"
            (endpoint.parent / ".owner-session.lock").touch(mode=0o600)
            pid_file = root / "worker.pid"
            worker = WorkerClient(endpoint, startup_seconds=5, retirement_seconds=10, observation_seconds=2)
            fixture = Path(__file__).parents[1] / "integration/native_worker_fixture.py"
            with (root / "supervisor.log").open("wb") as log:
                owner = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-m", "provider_core.runner", "--role", "secs",
                    "--socket", str(endpoint), "--scratch", str(root / "scratch"),
                    "--status-directory", str(root / "status"), "--owner-session-lifetime",
                    "--startup-seconds", "2", "--terminate-seconds", "2", "--kill-seconds", "2",
                    "--cleanup-seconds", "2", "--", sys.executable, "-I", str(fixture),
                    "--mode", "held_source", "--pid-file", str(pid_file), stdout=log, stderr=log,
                )
                descriptor = request = None
                try:
                    await worker.check_ready(deadline=monotonic() + 5)
                    descriptor = os.pidfd_open(int(pid_file.read_text()))
                    # Match main's production native/transport/file/filesystem
                    # reserves, while this fixture does not perform HTTP I/O.
                    session = self.session(root, worker, retirement_seconds=50, file_retirement_seconds=10)
                    source = session.sources.directory / "held.bin"
                    async def retired_uploads():
                        self.assertTrue(select.select([descriptor], [], [], 0)[0], "Reader is still alive")
                        self.assertTrue(worker.native.session.retirement.scratch_released)
                        self.assertTrue(source.exists(), "File was removed before native retirement")
                        self.assertLess(worker.native.retirement_deadline, expires_at - 30)
                    expires_at = monotonic() + 50.5
                    await self.open_sources(session, expires_at=expires_at, retire_uploads=retired_uploads)
                    source.write_bytes(b"x")
                    request = asyncio.create_task(session._request({"operation": "inspect"}, monotonic() + 5,
                                                                   require_execution=lambda: None))
                    async with asyncio.timeout(1):
                        while not Path(str(pid_file) + ".reading").exists():
                            await asyncio.sleep(0.01)
                    await asyncio.wait_for(session.sources._workspace.wait_closed(), 5)
                    self.assertLessEqual(monotonic(), expires_at)
                    self.assertFalse(source.parent.exists())
                    with self.assertRaises(WorkerError):
                        await request
                finally:
                    await asyncio.wait_for(worker.stop(), 12)
                    if request is not None:
                        await asyncio.gather(request, return_exceptions=True)
                    if descriptor is not None:
                        os.close(descriptor)
                    if owner.returncode is None:
                        owner.terminate()
                    await asyncio.wait_for(owner.wait(), 10)


async def peer_cleanup(worker, peer):
    await worker.stop()
    await peer
