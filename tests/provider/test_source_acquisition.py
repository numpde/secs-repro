"""SECS reselects only after actual membership changes; SDK owns cache validity."""

import asyncio
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from provider_core.api import ApiFailure
from provider_core.transport import HttpResponse
from provider_core.upload_file import UploadFailed, UploadInputRejected
from provider_core.uploads import UploadRecovery
from provider_core.upload_workspace import UploadWorkspaceExpired
from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember, UploadSet
from secs_inference.provider.sources import AttemptSources, SourceDeadlineBeforeDispatch, SourceSetChanged


class SourceAcquisitionTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_preserves_configured_request_and_recovery_limits(self):
        sources = self.sources()
        sources.requests = 17
        workspace = SimpleNamespace(open=AsyncMock(), inspect=AsyncMock(return_value=object()))
        source = SimpleNamespace(expires_at=monotonic() + 20)

        with (
            patch('secs_inference.provider.sources.JobUploads', return_value=object()) as uploads,
            patch('secs_inference.provider.sources.UploadWorkspace', return_value=workspace),
        ):
            await sources.open(source=source, retire_readers=Mock())

        self.assertEqual(17, uploads.call_args.kwargs['limits'].requests)
        self.assertGreater(uploads.call_args.kwargs['limits'].seconds, 0)
        self.assertLessEqual(uploads.call_args.kwargs['limits'].seconds, 20)
        self.assertIs(sources.recovery, uploads.call_args.kwargs['recovery'])

    def sources(self):
        return AttemptSources(
            job_ref="job:fixture",
            api=object(),
            store=object(),
            store_origin="https://store.example",
            max_upload_bytes=10,
            max_total_bytes=20,
            retirement_seconds=1,
            requests=1024,
            recovery=UploadRecovery(
                maximum_attempts=3,
                initial_seconds=1,
                maximum_seconds=300,
                stopping=asyncio.Event(),
                on_retry=lambda *_: None,
            ),
        )

    async def test_expired_model_window_does_not_start_upload_transfer(self):
        sources = self.sources()
        sources._workspace = SimpleNamespace(acquire=AsyncMock(), require_available=lambda **_: None)

        with self.assertRaises(SourceDeadlineBeforeDispatch):
            await sources.acquire("upload:fixture", deadline=monotonic() - 1)

        sources._workspace.acquire.assert_not_awaited()

    async def test_global_source_expiry_precedes_model_window_handoff(self):
        sources = self.sources()
        ref = "upload:fixture"
        sources.membership = UploadSet("job:fixture", (UploadMember(ref, "fixture", 1, None),))

        def expired(**_options):
            raise UploadWorkspaceExpired("Fixture lifetime ended")

        sources._workspace = SimpleNamespace(receipts={ref: object()}, acquire=AsyncMock(), require_available=expired)

        with self.assertRaises(UploadWorkspaceExpired):
            await sources.acquire(ref, deadline=monotonic() - 1)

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

                sources._workspace = SimpleNamespace(
                    receipts={},
                    acquire=AsyncMock(side_effect=rejection),
                    inspect=AsyncMock(return_value=SimpleNamespace(members=members)),
                    require_available=lambda **_: None,
                )

                with self.assertRaises(SourceSetChanged if changed else UploadInputRejected):
                    await sources.acquire(ref, deadline=monotonic() + 1)

    async def test_only_admitted_missing_upload_refusal_refreshes_membership(self):
        for code in (None, "resource_not_found"):
            with self.subTest(problem_code=code):
                sources = self.sources()
                ref = "upload:fixture"
                sources.membership = UploadSet("job:fixture", (UploadMember(ref, "original", 1, None),))
                refusal = ApiFailure("request Upload access", "fixture refusal", response=HttpResponse(404, (), b""))
                refusal.problem_code = code
                failure = UploadFailed("fixture transfer refusal", cause=refusal)

                sources._workspace = SimpleNamespace(
                    receipts={},
                    acquire=AsyncMock(side_effect=failure),
                    require_available=lambda **_: None,
                    inspect=AsyncMock(return_value=SimpleNamespace(members=())),
                )

                with self.assertRaises(SourceSetChanged if code else UploadFailed):
                    await sources.acquire(ref, deadline=monotonic() + 1)

                if code:
                    sources._workspace.inspect.assert_awaited_once()
                else:
                    sources._workspace.inspect.assert_not_awaited()
