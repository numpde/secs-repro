"""Inspection feedback cannot expand its requested Upload to other Job members."""

from dataclasses import replace
import json
from time import monotonic
from types import SimpleNamespace
import unittest

from nmr_input.inspection import InspectionIssue, Inventory, Representation
from nmr_diagnostics import DiagnosticError
from nmr_input.refs import SourceRef
from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember, UploadSet
from provider_core.diagnostics import failure_evidence
from secs_inference.provider.input_observation import INVENTORY_CODEC
from secs_inference.provider.session import SecsSession
from test_sdk_session import Sources, Worker, admission


class InspectionScopeTests(unittest.IsolatedAsyncioTestCase):
    async def inspect(self, inventory):
        worker = Worker([], {"outcome": "inspected", "facts": INVENTORY_CODEC.encode(inventory).decode("utf-8")})
        sources = Sources([])
        sources.membership = UploadSet("job:chosen", (
            UploadMember("upload:chosen", "chosen.zip", 1, None),
            UploadMember("upload:other", "other.zip", 1, None),
        ))
        session = SecsSession(worker=worker, sources=sources,
                              interpreter_settings=SimpleNamespace(diagnostic_secrets=()),
                              work_seconds=10, interpretation_seconds=10, startup_seconds=10)
        session._acknowledged, _ = admission()
        return await session._inspect(SourceRef("upload:chosen"), monotonic() + 1, lambda: None)

    async def test_other_current_job_upload_cannot_enter_inspection_feedback(self):
        chosen, other = SourceRef("upload:chosen"), SourceRef("upload:other")
        representation = Representation("selection", "spectrum", (chosen,), {}, ())
        cases = (
            Inventory((replace(representation, sources=(chosen, other)),), True, ()),
            Inventory((representation, replace(representation, id="other", sources=(other,))), True, ()),
            Inventory((representation,), False, (InspectionIssue(other, "Fixture issue"),)),
        )
        for inventory in cases:
            with self.subTest(inventory=inventory), self.assertRaises(DiagnosticError) as caught:
                await self.inspect(inventory)
            emitted = json.dumps(failure_evidence(caught.exception, secrets=()))
            self.assertIn("Cannot admit inspection feedback", emitted)
            self.assertNotIn("upload:other", emitted)

    async def test_related_archive_members_remain_in_the_requested_upload(self):
        representation = Representation("selection", "spectrum", (
            SourceRef("upload:chosen", "pdata/1/1r"),
            SourceRef("upload:chosen", "pdata/1/procs"),
        ), {}, ())
        inventory = Inventory((representation,), False, (
            InspectionIssue(SourceRef("upload:chosen", "another/spectrum.jdx"), "Fixture issue"),
        ))
        self.assertIsNotNone(await self.inspect(inventory))
