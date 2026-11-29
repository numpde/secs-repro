"""Keep SECS scientific source selection around shared acquisition owners."""

import asyncio
from dataclasses import asdict
from pathlib import Path
from time import monotonic

from provider_core.api import ApiFailure
from provider_core.uploads import JobUploads, UploadFailed, UploadInputRejected, UploadLimits, UploadRecovery
from provider_core.upload_workspace import UploadWorkspace

from nmr_input.errors import InputReadError
from nmr_diagnostics import Sensitivity, sensitivity


class SourceSetChanged(InputReadError):
    """Return current membership to the same scientific selection conversation."""

    def __init__(self, members):
        self.members = members
        members_document = [asdict(member) for member in members]
        with sensitivity(Sensitivity.INPUT, independent=True):
            super().__init__(t"The available Uploads changed; choose from the current list: {members_document}")


class SourceDeadlineBeforeDispatch(Exception):
    """The model window expired before source acquisition began."""


class AttemptSources:
    """Keep scientific membership and selection around SDK-owned acquisition."""

    def __init__(self, *, job_ref, api, store, store_origin, directory: Path,
                 max_upload_bytes, max_total_bytes, retirement_seconds, file_retirement_seconds, stopping):
        self.job_ref, self.api, self.store = job_ref, api, store
        self.store_origin, self.directory = store_origin, directory
        self.max_upload_bytes, self.max_total_bytes = max_upload_bytes, max_total_bytes
        self.retirement_seconds, self.stopping = retirement_seconds, stopping
        self.file_retirement_seconds = file_retirement_seconds
        self.membership = None
        self._invalidated = set()
        self._workspace = None

    @property
    def members(self):
        return () if self.membership is None else self.membership.members

    async def open(self, *, deadline, retire_readers):
        self.uploads = JobUploads(
            self.job_ref, api=self.api, store=self.store, store_origin=self.store_origin,
            limits=UploadLimits(per_source_bytes=self.max_upload_bytes, total_bytes=self.max_total_bytes,
                                requests=1024, seconds=deadline - monotonic()),
            recovery=UploadRecovery(maximum_attempts=3, initial_seconds=1, maximum_seconds=300,
                                    stopping=self.stopping, on_retry=lambda failure, seconds: None),
        )
        self._workspace = UploadWorkspace(
            self.directory, uploads=self.uploads, retirement_seconds=self.retirement_seconds,
            file_retirement_seconds=self.file_retirement_seconds, expires_at=deadline,
            retire_readers=retire_readers,
        )
        self._workspace.open()
        self.membership = await self._workspace.inspect()

    def require_available(self):
        self._workspace.require_available()

    async def acquire(self, ref, *, deadline):
        if monotonic() >= deadline:
            raise SourceDeadlineBeforeDispatch()
        self.require_available()
        if not any(member.upload_ref == ref for member in self.members):
            raise InputReadError("Choose an Upload listed for this Job; the selected identity is not in that list.")
        if ref in self._workspace.receipts and ref not in self._invalidated:
            return self._workspace.receipts[ref]
        try:
            async with asyncio.timeout_at(deadline):
                receipt = await self._workspace.acquire(ref)
                self._invalidated.discard(ref)
                return receipt
        except UploadFailed as failure:
            if failure.cleanup_failures:
                raise
            cause = failure.cause if failure.cause is not None else failure
            if (isinstance(cause, UploadInputRejected)
                    or isinstance(cause, ApiFailure) and cause.status == 404
                    and cause.problem_code == "resource_not_found"):
                change = await self.reconcile()
                if change is not None:
                    raise change from None
            raise

    def _adopt(self, membership):
        previous = {member.upload_ref: member for member in self.members}
        current = {member.upload_ref: member for member in membership.members}
        self.membership = membership
        if current == previous:
            return None
        self._invalidated.update(ref for ref, member in previous.items() if current.get(ref) != member)
        return SourceSetChanged(membership.members)

    async def reconcile(self):
        return self._adopt(await self._workspace.inspect())

    def evidence(self):
        receipts = {} if self._workspace is None else self._workspace.receipts
        return {ref: {"byte_length": receipt.byte_length, "content_hash": receipt.content_hash}
                for ref, receipt in receipts.items()}

    def worker_inputs(self):
        members = {member.upload_ref for member in self.members}
        receipts = {ref: receipt for ref, receipt in self._workspace.receipts.items()
                    if ref in members and ref not in self._invalidated}
        return {"job_ref": self.job_ref, "directory": str(self.directory),
                "receipts": {ref: asdict(receipt) for ref, receipt in receipts.items()},
                "max_upload_bytes": self.max_upload_bytes, "max_total_bytes": self.max_total_bytes}

    async def retire(self):
        if self._workspace is not None:
            await self._workspace.retire()
