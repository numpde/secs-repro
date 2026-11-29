"""SECS owns selection and delegates acquisition and receipt lifetime to the SDK."""

import asyncio
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import ssl
from tempfile import TemporaryDirectory
import httpcore
from provider_core.transport import HttpTransport
from provider_core.validation.upstream.nmr.v1.upload_response import ReadGrant, UploadMember, UploadSet
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.api import ApiFailure
from provider_core.transport import HttpResponse
from provider_core.upload_file import UploadFailed, UploadInputRejected
from provider_core.upload_workspace import UploadWorkspaceExpired
from secs_inference.provider.sources import AttemptSources, SourceDeadlineBeforeDispatch, SourceSetChanged


class Stream:
    def __init__(self, body, fail_read=False):
        self.body, self.fail_read = body, fail_read
    async def __aiter__(self):
        yield self.body
        if self.fail_read:
            raise httpcore.ReadTimeout("fixture interrupted body")
    async def aclose(self):
        pass


class Client:
    def __init__(self, status, body, headers, fail_read=False):
        self.status, self.body, self.headers = status, body, headers
        self.fail_read = fail_read
        self.requests = []
    async def handle_async_request(self, request):
        self.requests.append(request)
        return httpcore.Response(self.status, headers=self.headers, content=Stream(self.body, self.fail_read))
    async def aclose(self):
        pass


class SourceAcquisitionTests(unittest.IsolatedAsyncioTestCase):
    def sources(self):
        return AttemptSources(job_ref="job:fixture", api=object(), store=object(),
                              store_origin="https://store.example", directory=Path("/unused"),
                              max_upload_bytes=10, max_total_bytes=20, retirement_seconds=1,
                              file_retirement_seconds=1, stopping=asyncio.Event())

    async def test_open_delegates_workspace_and_membership_to_sdk(self):
        sources = self.sources()
        member = UploadMember("upload:fixture", "fixture", 1, None)
        observed = UploadSet("job:fixture", (member,))
        uploads = SimpleNamespace(inspect=AsyncMock(return_value=observed))
        workspace = SimpleNamespace(open=lambda: None, inspect=uploads.inspect, retire=AsyncMock())
        readers = AsyncMock()
        with patch("secs_inference.provider.sources.JobUploads", return_value=uploads), patch(
                "secs_inference.provider.sources.UploadWorkspace", return_value=workspace) as owner:
            await sources.open(deadline=monotonic() + 10, retire_readers=readers)
        self.assertEqual(sources.members, (member,))
        self.assertIs(sources.membership, observed)
        self.assertIs(owner.call_args.kwargs["retire_readers"], readers)
        await sources.retire()
        workspace.retire.assert_awaited_once()

    async def test_expired_model_window_does_not_start_upload_transfer(self):
        sources = self.sources()
        sources._workspace = SimpleNamespace(acquire=AsyncMock())
        with self.assertRaises(SourceDeadlineBeforeDispatch):
            await sources.acquire("upload:fixture", deadline=monotonic() - 1)
        sources._workspace.acquire.assert_not_awaited()

    async def test_cached_receipt_avoids_another_transfer(self):
        sources = self.sources()
        ref = "upload:fixture"
        receipt = object()
        sources.membership = UploadSet("job:fixture", (UploadMember(ref, "fixture", 1, None),))
        sources._workspace = SimpleNamespace(receipts={ref: receipt}, acquire=AsyncMock(), require_available=lambda: None)
        self.assertIs(await sources.acquire(ref, deadline=monotonic() + 1), receipt)
        sources._workspace.acquire.assert_not_awaited()

    async def test_expired_workspace_refuses_even_a_cached_receipt(self):
        sources = self.sources()
        ref = "upload:fixture"
        sources.membership = UploadSet("job:fixture", (UploadMember(ref, "fixture", 1, None),))
        def expired():
            raise UploadWorkspaceExpired("Fixture lifetime ended")
        sources._workspace = SimpleNamespace(receipts={ref: object()}, acquire=AsyncMock(),
                                             require_available=expired)
        with self.assertRaises(UploadWorkspaceExpired):
            await sources.acquire(ref, deadline=monotonic() + 1)
        sources._workspace.acquire.assert_not_awaited()

    async def test_sdk_rejection_prompts_selection_only_if_membership_changed(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                sources = self.sources()
                ref = "upload:fixture"
                member = SimpleNamespace(upload_ref=ref)
                sources.membership = UploadSet("job:fixture", (member,))
                rejection = UploadInputRejected("fixture rejection")
                members = () if changed else (member,)
                sources._workspace = SimpleNamespace(receipts={}, acquire=AsyncMock(side_effect=rejection),
                                                     inspect=AsyncMock(return_value=SimpleNamespace(members=members)),
                                                     require_available=lambda: None)
                with self.assertRaises(SourceSetChanged if changed else UploadInputRejected):
                    await sources.acquire(ref, deadline=monotonic() + 1)

    async def test_sdk_counts_failed_response_bytes_and_secs_reuses_successful_receipt(self):
        ref = "upload:sha256:" + "a" * 64
        digest = "sha256:" + sha256(b"x").hexdigest()
        member = UploadMember(ref, "fixture", 1, digest)
        grants = [ReadGrant("job:fixture", ref, 1, digest,
                            "https://store.example/upload/v1/uploads/" + ref + "/bytes", capability,
                            datetime.now(UTC) + timedelta(minutes=1)) for capability in ("first", "fresh")]
        api = SimpleNamespace(uploads=AsyncMock(return_value=UploadSet("job:fixture", (member,))),
                              read_grant=AsyncMock(side_effect=grants), retire=AsyncMock(), retirement_confirmed=True)
        headers = [(b"content-type", b"application/octet-stream"), (b"cache-control", b"no-store"),
                   (b"content-length", b"1"), (b"content-digest", b"sha-256=:" + b64encode(sha256(b"x").digest()) + b":")]
        clients = [Client(200, b"x", headers, fail_read=True), Client(200, b"x", headers)]
        store = HttpTransport(trust=ssl.create_default_context(), exchange_seconds=1, retirement_seconds=1)
        with TemporaryDirectory() as temporary:
            directory = Path(temporary) / "sources"
            sources = AttemptSources(job_ref="job:fixture", api=api, store=store, store_origin="https://store.example",
                                     directory=directory, max_upload_bytes=1, max_total_bytes=100,
                                     retirement_seconds=1, file_retirement_seconds=1, stopping=asyncio.Event())
            await sources.open(deadline=monotonic() + 5, retire_readers=AsyncMock())
            try:
                with patch("provider_core.transport.httpcore.AsyncConnectionPool", side_effect=clients):
                    receipt = await sources.acquire(ref, deadline=monotonic() + 5)
                    self.assertIs(await sources.acquire(ref, deadline=monotonic() + 5), receipt)
                self.assertEqual(api.read_grant.await_count, 2)
                self.assertEqual([{name.lower(): value for name, value in client.requests[0].headers}[b"authorization"]
                                  for client in clients],
                                 [b"Bearer first", b"Bearer fresh"])
                self.assertEqual(sources.uploads.received_bytes, 2)
                self.assertEqual((directory / receipt.name).read_bytes(), b"x")
                self.assertEqual(len(tuple(directory.iterdir())), 1)
                self.assertTrue(store.retirement_confirmed)

            finally:
                await sources.retire()
            self.assertFalse(directory.exists())
            self.assertEqual(sources.evidence()[ref], {"byte_length": 1, "content_hash": digest})

    async def test_membership_drift_and_removal_require_fresh_acquisition(self):
        for removed in (False, True):
            with self.subTest(removed=removed):
                sources = self.sources()
                ref = "upload:fixture"
                original = UploadMember(ref, "original", 1, None)
                replacement = UploadMember(ref, "renamed", 1, None)
                sources.membership = UploadSet("job:fixture", (original,))
                stale, fresh = object(), object()
                sources._workspace = SimpleNamespace(receipts={ref: stale}, acquire=AsyncMock(return_value=fresh),
                                                     require_available=lambda: None)
                sources._adopt(UploadSet("job:fixture", () if removed else (replacement,)))
                if removed:
                    sources._adopt(UploadSet("job:fixture", (original,)))
                self.assertEqual(sources.worker_inputs()["receipts"], {})
                self.assertIs(await sources.acquire(ref, deadline=monotonic() + 1), fresh)
                sources._workspace.acquire.assert_awaited_once_with(ref)

    async def test_only_admitted_missing_upload_refusal_refreshes_membership(self):
        for code in (None, "resource_not_found"):
            with self.subTest(problem_code=code):
                sources = self.sources()
                ref = "upload:fixture"
                sources.membership = UploadSet("job:fixture", (UploadMember(ref, "original", 1, None),))
                refusal = ApiFailure("request Upload access", "fixture refusal", response=HttpResponse(404, (), b""))
                refusal.problem_code = code
                failure = UploadFailed("fixture transfer refusal", cause=refusal)
                sources._workspace = SimpleNamespace(receipts={}, acquire=AsyncMock(side_effect=failure),
                                                     require_available=lambda: None,
                                                     inspect=AsyncMock(return_value=SimpleNamespace(members=())))
                with self.assertRaises(SourceSetChanged if code else UploadFailed):
                    await sources.acquire(ref, deadline=monotonic() + 1)
                if code:
                    sources._workspace.inspect.assert_awaited_once()
                else:
                    sources._workspace.inspect.assert_not_awaited()
