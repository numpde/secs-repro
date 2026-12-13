"""The real SECS dispatch guard and reader callback share the SDK's fixed lifetime."""

from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.uploads import UploadRecovery

import asyncio
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from dataclasses import dataclass
import os
from pathlib import Path
import select
import ssl
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpcore

from provider_core.analysis import ObservedWorkerCrash
from provider_core.analysis_calls import AnalysisCalls
from provider_core.execution_setup import ExecutionSettings
from provider_core.runner_session import RunnerSession
from provider_core.process_wire import RemoteScienceError
from provider_core.scientific import Contribution, operation
from provider_core.transport import HttpTransport
from provider_core.upload_file import UploadFileSet
from provider_core.upload_workspace import UploadWorkspaceExpired
from provider_core.validation.upstream.nmr.v1.upload_response import ReadGrant, UploadMember, UploadSet
from secs_inference.provider.session import SecsSession
from secs_inference.provider.sources import AttemptSources
from test_sdk_session import admission


@dataclass(frozen=True, slots=True)
class Result:
    closed: bool


class HeldReader(Contribution):
    def __init__(self, root):
        super().__init__()
        self.root = Path(root)

    @operation()
    def hold(self, *, files: UploadFileSet) -> Result:
        import time

        files.read()

        # Retain the acquired file after its verified snapshot so the real SDK
        # close callback must establish reader exit before source retirement.
        (receipt,) = files.receipts

        with (Path(files.directory) / receipt.name).open("rb") as reader:
            (self.root / "reading").write_text(str(os.getpid()))

            while True:
                reader.seek(0)
                reader.read()
                time.sleep(0.01)


def construct(*, startup):
    return HeldReader(startup["root"])


class Body:
    async def __aiter__(self):
        yield b"x"

    async def aclose(self):
        pass


class StoreReply:
    async def handle_async_request(self, request):
        digest = b64encode(sha256(b"x").digest())

        return httpcore.Response(
            200,
            headers=[
                (b"content-type", b"application/octet-stream"),
                (b"cache-control", b"no-store"),
                (b"content-length", b"1"),
                (b"content-digest", b"sha-256=:" + digest + b":"),
            ],
            content=Body(),
        )

    async def aclose(self):
        pass


class SourceExpiryTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_expiry_closes_real_calls_before_unlink_and_refuses_later_secs_dispatch(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)

            for name in ("ipc", "scratch", "status"):
                (root / name).mkdir(mode=0o700)

            lease = root / "ipc/.owner-session.lock"

            lease.touch(mode=0o600)
            identity = lease.stat()
            endpoint = root / "ipc/worker.sock"

            settings = ExecutionSettings(
                {
                    "backend": "process",
                    "host": {
                        "input_bytes": 4096,
                        "result_bytes": 4096,
                        "state_values": 1,
                        "progress_records": 1,
                        "initialization_seconds": 3,
                        "retirement_seconds": 0.2,
                    },
                    "operation_policy": {
                        "queue_stop_request_seconds": 0.2,
                        "execution_stop_request_seconds": 0.2,
                        "cleanup_overdue_flag_seconds": 0.2,
                        "reject_encoded_input_over_bytes": 4096,
                        "reject_encoded_result_over_bytes": 4096,
                    },
                    "resource_requirement": [],
                }
            )

            native = RunnerSession(
                endpoint,
                role="secs-source-expiry",
                expected_lock_identity=(identity.st_dev, identity.st_ino),
                startup_seconds=3,
                retirement_seconds=3,
            )

            with (root / "native.log").open("wb") as log:
                runner = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-I",
                    "-m",
                    "provider_core.runner",
                    "--role",
                    "secs-source-expiry",
                    "--socket",
                    str(endpoint),
                    "--scratch",
                    str(root / "scratch"),
                    "--status-directory",
                    str(root / "status"),
                    "--owner-session-lifetime",
                    "--source-cache",
                    "--startup-seconds",
                    "2",
                    "--terminate-seconds",
                    "0.2",
                    "--kill-seconds",
                    "0.2",
                    "--cleanup-seconds",
                    "0.2",
                    "--",
                    sys.executable,
                    "-B",
                    "-c",
                    "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "from provider_core.process_worker import main; raise SystemExit(main())",
                    env=os.environ
                    | {"PYTHONPATH": str(Path(__file__).parent) + os.pathsep + os.environ.get("PYTHONPATH", "")},
                    stdout=log,
                    stderr=log,
                )

                pending = descriptor = None

                try:
                    host = settings.create_host(process_session=native)

                    await host.__aenter__()

                    contribution = await settings.start_contribution(
                        host=host,
                        contribution_type=HeldReader,
                        constructor=construct,
                        startup={"root": str(root)}
                    )

                    try:
                        reporting = ReportingSettings()

                        calls = AnalysisCalls(
                            host=host,
                            contribution=contribution,
                            operation_policy=settings.operation_policy,
                            reporting=reporting,
                        )

                        ref = "upload:sha256:" + sha256(b"x").hexdigest()
                        digest = "sha256:" + sha256(b"x").hexdigest()

                        api = SimpleNamespace(
                            uploads=AsyncMock(
                                return_value=UploadSet("job:fixture", (UploadMember(ref, "fixture", 1, digest),))
                            ),
                            read_grant=AsyncMock(
                                return_value=ReadGrant(
                                    "job:fixture",
                                    ref,
                                    1,
                                    digest,
                                    "https://store.test/upload/v1/uploads/" + ref + "/bytes",
                                    "fixture-capability",
                                    datetime.now(UTC) + timedelta(minutes=1),
                                )
                            ),
                            retire=AsyncMock(),
                            retirement_confirmed=True,
                        )

                        store = HttpTransport(
                            trust=ssl.create_default_context(),
                            exchange_seconds=1,
                            retirement_seconds=0.2
                        )

                        sources = AttemptSources(
                            job_ref="job:fixture",
                            api=api,
                            store=store,
                            store_origin="https://store.test",
                            max_upload_bytes=10,
                            max_total_bytes=20,
                            retirement_seconds=5,
                            requests=1024,
                            recovery=UploadRecovery(
                                maximum_attempts=3, initial_seconds=1, maximum_seconds=300,
                                stopping=asyncio.Event(), on_retry=lambda *_: None,
                            ),
                        )

                        session = SecsSession(
                            new_calls=lambda *, reporting: calls,
                            new_sources=lambda _job: sources,
                            interpreter_settings=SimpleNamespace(diagnostic_secrets=()),
                            work_seconds=6,
                            interpretation_seconds=6,
                            load_reporting=lambda: reporting,
                        )

                        (session.calls, session.sources) = (calls, sources)
                        (session._acknowledged, _) = admission()

                        async def retire_api():
                            self.assertTrue(
                                select.select([descriptor], [], [], 0)[0],
                                "Reader process has not exited before API retirement",
                            )

                        api.retire = retire_api
                        expiry = monotonic() + 6
                        source = calls.source_workspace(expires_at=expiry)

                        await sources.open(source=source, retire_readers=calls.close)

                        with patch("provider_core.transport.httpcore.AsyncConnectionPool", return_value=StoreReply()):
                            receipt = await sources.acquire(ref, deadline=expiry)

                        files = sources.selection()

                        pending = asyncio.create_task(
                            session._call(
                                HeldReader.hold,
                                files=files,
                                scientific_input=files,
                                deadline=expiry,
                                require_execution=lambda: None,
                                phase="preparing",
                            )
                        )

                        async with asyncio.timeout(2):
                            while not (root / "reading").exists():
                                if pending.done():
                                    await pending

                                await asyncio.sleep(0.01)

                        descriptor = os.pidfd_open(int((root / "reading").read_text()))

                        await asyncio.wait_for(sources._workspace.wait_closed(), 5)

                        self.assertTrue(
                            select.select([descriptor], [], [], 0)[0],
                            "Reader process has not exited after source retirement",
                        )

                        self.assertTrue(source.closed)
                        self.assertEqual(sources.evidence()[ref]["content_hash"], receipt.content_hash)
                        self.assertLess(monotonic(), expiry)
                        self.assertTrue(native.retirement.scratch_released)

                        with self.assertRaises((RemoteScienceError, ObservedWorkerCrash)) as failed:
                            await pending

                        original = (
                            failed.exception.cause
                            if isinstance(failed.exception, ObservedWorkerCrash)
                            else failed.exception
                        )

                        self.assertIs(original, calls.last_failure)

                        with self.assertRaises(UploadWorkspaceExpired):
                            await session._call(
                                HeldReader.hold,
                                files=files,
                                scientific_input=files,
                                deadline=monotonic() + 1,
                                require_execution=lambda: None,
                                phase="preparing",
                            )

                        self.assertTrue((await calls.close(deadline=monotonic() + 2)).settled)
                    finally:
                        settled = await host.retire_worker(deadline=monotonic() + 3)

                        self.assertTrue(settled.settled)
                        self.assertTrue(settled.failures, "Forced retirement lost its historical failures")
                        native.close()
                finally:
                    if (pending is not None) and not pending.done():
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)

                    if descriptor is not None:
                        os.close(descriptor)

                    if runner.returncode is None:
                        runner.terminate()

                    await asyncio.wait_for(runner.wait(), 5)
