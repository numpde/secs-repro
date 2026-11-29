"""Typed inspection crosses the worker channel before SDK model projection."""

from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

from nmr_diagnostics import DiagnosticError, DiagnosticSnapshot, Sensitivity, sensitivity
from nmr_input.errors import InputReadError
from nmr_input.inspection import InspectionIssue
from nmr_input.access import SourceAccess
from nmr_input.refs import SourceRef
from nmr_input.session import InputSession
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.model_feedback import feedback_document
from provider_core.upload_file import VerifiedUploadFile
from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember, UploadSet

from secs_inference.provider.input_observation import INVENTORY_CODEC, REJECTION_CODEC, PREPARATION_CODEC, inspection_feedback, inspection_rejection
from secs_inference.provider.input_rejection import PreparationRejection
from secs_inference.provider.interpreter import InterpretationSession
from secs_inference.provider.interpreter_config import interpreter_policy
from secs_inference.provider.session import SecsSession
from secs_inference.provider.worker_protocol import FrameBuffer, encode
from secs_inference.provider.worker_model import ScientificHandler, ScientificWorkerConfig
from input.adapters.test_interpreter import tool


class ScriptedChat:
    identity = '{}'
    retirement_confirmed = True

    def __init__(self, *turns):
        self.turns = iter(turns)
        self.requests = []

    async def complete(self, messages, tools, *, not_after=None):
        self.requests.append(deepcopy(messages))
        return next(self.turns)

    async def retire(self):
        pass


def selection(*, representation_id):
    return tool('select_representation', {
        'representation_id': representation_id, 'formula': 'C2H6O',
        'formula_evidence': {'kind': 'job_specification', 'quote': 'C2H6O'},
        'processing': 'as_stored', 'explanation': 'Use the selected proton spectrum.',
    })


class InputObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.ref = "upload:sha256:" + "a" * 64
        self.job = "job:fixture"
        payload = BytesIO()
        state = {"version": 21, "data": {"spectra": [{"id": "proton", "info": {"dimension": 1, "nucleus": "1H"},
                                      "data": {"x": [0, 1], "re": [1, 2]}}]}}
        with ZipFile(payload, "w") as archive:
            archive.writestr("spectrum.nmrium", json.dumps(state))
            archive.writestr("oversized.dat", b"x" * 2048)
        self.access = SourceAccess({self.ref: payload.getvalue()}, Path(self.directory.name), max_member_bytes=1024)
        self.inputs = InputSession()
        self.inventory = self.inputs.discover(self.access, "attempt:fixture", SourceRef(self.ref))
        self.membership = UploadSet(self.job, (UploadMember(self.ref, "fixture", len(payload.getvalue()), None),))

    async def test_real_discovery_reaches_tool_reply_and_history_without_private_wire_data(self):
        self.assertFalse(self.inventory.complete)
        self.assertEqual(len(self.inventory.issues), 1)
        self.assertEqual(len(self.inventory.representations), 1)
        response = {"outcome": "inspected", "facts": INVENTORY_CODEC.encode(self.inventory).decode("utf-8")}
        packet = encode(response)
        frames = FrameBuffer()
        self.assertEqual(frames.feed(packet[:7]), [])
        decoded = frames.feed(packet[7:])[0]
        worker = SimpleNamespace(request=AsyncMock(return_value=decoded))
        sources = SimpleNamespace(job_ref=self.job, membership=self.membership, acquire=AsyncMock(), worker_inputs=lambda: {})
        identity = self.inventory.representations[0].id
        chat = ScriptedChat(
            tool("inspect_source", {"source": {"upload_ref": self.ref, "member": None}}),
            tool("read_interpretation_records", {"records": [{"ref": "record-1"}]}),
            selection(representation_id=identity),
        )
        settings = InterpreterSettings((lambda **_: chat,), policy=interpreter_policy(timeout_seconds=10, context_bytes=1000000), secrets=())
        session = SecsSession(worker=worker, sources=sources, interpreter_settings=settings,
                              work_seconds=10, interpretation_seconds=10, startup_seconds=1)
        session._acknowledged = SimpleNamespace(admission=SimpleNamespace(execution_attempt_ref="attempt:fixture"))
        conversation = InterpretationSession(settings, "Find C2H6O", self.membership.members,
            lambda source, deadline: session._inspect(source, deadline, lambda: None), deadline=monotonic() + 10)

        async def accept(decision):
            self.inputs.resolve(self.access, "attempt:fixture", decision.representation_id)
            return decision

        decision = await conversation.run(accept)
        self.assertEqual(decision.representation_id, identity)
        sources.acquire.assert_awaited_once()
        observation = next(json.loads(message["content"])["value"] for message in chat.requests[1]
                           if message.get("role") == "tool")
        self.assertEqual(observation["complete"], self.inventory.complete)
        self.assertEqual([item["id"] for item in observation["representations"]], [identity])
        self.assertEqual(len(observation["issues"]), 1)
        diagnostic = observation["issues"][0]["diagnostic"]
        self.assertEqual(diagnostic["diagnostic_ref"], self.inventory.issues[0].diagnostic.occurrence)
        for evidence in ("2048", "1024", "exceeds"):
            self.assertIn(evidence, diagnostic["message"])
        replies = [json.loads(message["content"])["value"] for message in chat.requests[2]
                   if message.get("role") == "tool"]
        history = json.loads(replies[-1]["records"][0]["json_text"])
        self.assertEqual(history["value"], observation)
        self.assertNotIn('"origin"', json.dumps(history))
        self.assertNotIn('"frames"', json.dumps(history))

    async def test_foreign_representation_or_issue_upload_refuses_whole_feedback(self):
        foreign = SourceRef("upload:foreign")
        original = self.inventory.representations[0]
        representation = replace(original, sources=(*original.sources, foreign))
        issue = replace(self.inventory.issues[0], source=foreign)
        cases = {
            "later source of a representation": replace(self.inventory, representations=(representation,)),
            "later representation": replace(self.inventory, representations=(original, representation)),
            "later issue": replace(self.inventory, issues=(*self.inventory.issues, issue)),
        }
        for boundary, inventory in cases.items():
            with self.subTest(boundary=boundary), self.assertRaises(DiagnosticError) as caught:
                inspection_feedback(inventory, source=SourceRef(self.ref), job_ref=self.job, uploads=self.membership, secrets=())
            self.assertIs(type(caught.exception), DiagnosticError)

    async def test_sdk_freezes_metadata_and_applies_whole_projected_byte_limit(self):
        feedback = inspection_feedback(self.inventory, source=SourceRef(self.ref), job_ref=self.job, uploads=self.membership, secrets=())
        self.inventory.representations[0].metadata["large"] = "x" * (256 * 1024)
        self.assertNotIn("large", feedback_document(feedback)["representations"][0]["metadata"])
        with self.assertRaises(ValueError):
            inspection_feedback(self.inventory, source=SourceRef(self.ref), job_ref=self.job, uploads=self.membership, secrets=())

    async def test_root_attribution_does_not_adopt_foreign_cause_or_configured_secret(self):
        foreign_value = "other-job-private-value"
        local_value = "selected-source-value"
        with sensitivity(Sensitivity.INPUT, independent=True):
            try:
                raise InputReadError(t"Foreign source contains {foreign_value=}.")
            except InputReadError as foreign:
                with sensitivity(Sensitivity.INPUT, independent=True):
                    try:
                        raise InputReadError(t"Selected source contains {local_value=}.") from foreign
                    except InputReadError as local:
                        issue = InspectionIssue(SourceRef(self.ref), local)
        self.inventory.representations[0].metadata["note"] = "fixture-credential"
        inventory = replace(self.inventory, issues=(issue,))
        feedback = inspection_feedback(inventory, source=SourceRef(self.ref), job_ref=self.job, uploads=self.membership,
                                       secrets=("fixture-credential",))
        document = feedback_document(feedback)
        self.assertIn(local_value, document["issues"][0]["diagnostic"]["message"])
        self.assertNotIn(foreign_value, json.dumps(document))
        self.assertNotIn("fixture-credential", json.dumps(document))

    async def test_oversized_inventory_allows_exact_member_correction(self):
        payload = BytesIO()
        state = {"version": 21, "data": {"spectra": [{"id": "proton", "info": {"dimension": 1, "nucleus": "1H"},
                                                     "data": {"x": [0, 1], "re": [1, 2]}}]}}
        with ZipFile(payload, "w") as archive:
            for index in range(2048):
                archive.writestr(f"spectrum-{index:04}.nmrium", json.dumps(state))
        access = SourceAccess({self.ref: payload.getvalue()}, Path(self.directory.name))
        inputs = InputSession()
        broad = inputs.discover(access, "attempt:fixture", SourceRef(self.ref))
        narrow = inputs.discover(access, "attempt:fixture", SourceRef(self.ref, "spectrum-0000.nmrium"))
        membership = UploadSet(self.job, (UploadMember(self.ref, "fixture", len(payload.getvalue()), None),))
        self.assertTrue(broad.complete)
        self.assertEqual(len(broad.representations), 2048)

        async def request(command, **_kwargs):
            inventory = broad if command["source"]["member"] is None else narrow
            packet = encode({"outcome": "inspected", "facts": INVENTORY_CODEC.encode(inventory).decode("utf-8")})
            return FrameBuffer().feed(packet)[0]

        sources = SimpleNamespace(job_ref=self.job, membership=membership, acquire=AsyncMock(), worker_inputs=lambda: {})
        worker = SimpleNamespace(request=request)
        chat = ScriptedChat(
            tool("inspect_source", {"source": {"upload_ref": self.ref, "member": None}}),
            tool("inspect_source", {"source": {"upload_ref": self.ref, "member": "spectrum-0000.nmrium"}}),
            selection(representation_id=narrow.representations[0].id),
        )
        settings = InterpreterSettings((lambda **_: chat,), policy=interpreter_policy(timeout_seconds=30, context_bytes=1000000), secrets=())
        session = SecsSession(worker=worker, sources=sources, interpreter_settings=settings,
                              work_seconds=30, interpretation_seconds=30, startup_seconds=1)
        session._acknowledged = SimpleNamespace(admission=SimpleNamespace(execution_attempt_ref="attempt:fixture"))
        conversation = InterpretationSession(settings, "Find C2H6O", membership.members,
            lambda source, deadline: session._inspect(source, deadline, lambda: None), deadline=monotonic() + 30)

        async def accept(decision):
            inputs.resolve(access, "attempt:fixture", decision.representation_id)
            return decision

        decision = await conversation.run(accept)
        self.assertEqual(decision.representation_id, narrow.representations[0].id)
        self.assertEqual(sources.acquire.await_count, 2)
        correction = next(message["content"] for message in chat.requests[1] if message.get("role") == "tool")
        self.assertIn("262144", correction)
        self.assertIn("encoded_bytes", correction)
        self.assertIn("exact member", correction.lower())
        self.assertEqual(len(broad.representations), 2048)
        self.assertTrue(broad.complete)

    async def test_rejected_member_preserves_useful_correction_before_next_selection(self):
        narrow = self.inputs.discover(self.access, "attempt:fixture", SourceRef(self.ref, "spectrum.nmrium"))
        rejected = []

        async def request(command, **_kwargs):
            source = SourceRef(**command["source"])
            if source.member == "second-missing.jdx":
                try:
                    with self.access.open(SourceRef(self.ref, "first-private-member.jdx")):
                        pass
                except InputReadError:
                    try:
                        with self.access.open(source):
                            pass
                    except InputReadError as error:
                        issue = InspectionIssue(source, error)
                        rejected.append(issue.diagnostic.occurrence)
                response = {"outcome": "input_rejected", "rejection": REJECTION_CODEC.encode(issue).decode("utf-8")}
            else:
                response = {"outcome": "inspected", "facts": INVENTORY_CODEC.encode(narrow).decode("utf-8")}
            return FrameBuffer().feed(encode(response))[0]

        sources = SimpleNamespace(job_ref=self.job, membership=self.membership, acquire=AsyncMock(), worker_inputs=lambda: {})
        chat = ScriptedChat(
            tool("inspect_source", {"source": {"upload_ref": self.ref, "member": "second-missing.jdx"}}),
            tool("inspect_source", {"source": {"upload_ref": self.ref, "member": "spectrum.nmrium"}}),
            selection(representation_id=narrow.representations[0].id),
        )
        settings = InterpreterSettings((lambda **_: chat,), policy=interpreter_policy(timeout_seconds=10, context_bytes=1000000), secrets=())
        session = SecsSession(worker=SimpleNamespace(request=request), sources=sources, interpreter_settings=settings,
                              work_seconds=10, interpretation_seconds=10, startup_seconds=1)
        session._acknowledged = SimpleNamespace(admission=SimpleNamespace(execution_attempt_ref="attempt:fixture"))
        conversation = InterpretationSession(settings, "Find C2H6O", self.membership.members,
            lambda source, deadline: session._inspect(source, deadline, lambda: None), deadline=monotonic() + 10)

        async def accept(decision):
            self.inputs.resolve(self.access, "attempt:fixture", decision.representation_id)
            return decision

        decision = await conversation.run(accept)
        self.assertEqual(decision.representation_id, narrow.representations[0].id)
        correction = next(message["content"] for message in chat.requests[1] if message.get("role") == "tool")
        self.assertIn("second-missing.jdx", correction)
        self.assertIn("matching_member_count=0", correction)
        self.assertNotIn("first-private-member.jdx", correction)
        retained = conversation.conversation.correction_failures[0][2]
        self.assertEqual(retained.occurrence, rejected[0])
        self.assertTrue(retained.context is not None or retained.cause is not None)
        self.assertEqual(sources.acquire.await_count, 2)

    async def test_rejection_for_another_requested_scope_is_not_correctable(self):
        issue = self.inventory.issues[0]
        with self.assertRaises(ValueError) as caught:
            inspection_rejection(issue, source=SourceRef(self.ref, "different-scope"),
                                 job_ref=self.job, uploads=self.membership, secrets=())
        self.assertIs(type(caught.exception), ValueError)

    async def _preparation_correction(self, *, unissued, unbound_diagnostic=None):
        payload = BytesIO()
        with ZipFile(payload, "w") as archive:
            for name, nucleus in (("carbon.nmrium", "13C"), ("proton.nmrium", "1H")):
                archive.writestr(name, json.dumps({"version": 21, "data": {"spectra": [
                    {"info": {"dimension": 1, "nucleus": nucleus}, "data": {"x": [0, 1], "re": [1, 2]}}
                ]}}))
        contents = payload.getvalue()
        path = Path(self.directory.name) / "preparation.zip"
        path.write_bytes(contents)
        receipt = VerifiedUploadFile(self.job, self.ref, len(contents), "sha256:" + sha256(contents).hexdigest(), path.name)
        worker_inputs = {"job_ref": self.job, "directory": self.directory.name,
                         "receipts": {self.ref: asdict(receipt)}, "max_upload_bytes": 1024 * 1024,
                         "max_total_bytes": 1024 * 1024}
        handler = ScientificHandler(Mock(), Mock(), ScientificWorkerConfig("unused", "unused", device="cpu"))
        inspected = handler(worker_inputs | {"operation": "inspect", "attempt_ref": "attempt:fixture",
                                            "source": {"upload_ref": self.ref, "member": None}})
        inventory = INVENTORY_CODEC.decode(inspected["facts"].encode("utf-8"))
        choices = {item.metadata["nucleus"]: item.id for item in inventory.representations}
        membership = UploadSet(self.job, (UploadMember(self.ref, "fixture", len(contents), None),))
        sources = SimpleNamespace(job_ref=self.job, membership=membership, acquire=AsyncMock(),
                                  reconcile=AsyncMock(return_value=None), evidence=lambda: {},
                                  retire=AsyncMock(), worker_inputs=lambda: worker_inputs)
        worker = SimpleNamespace(stopped=False)

        async def request(command, **_kwargs):
            if unbound_diagnostic is not None and command.get("selection", {}).get("representation_id") == "unissued-selection":
                rejection = PreparationRejection((), unbound_diagnostic)
                response = {"outcome": "input_rejected", "rejection": PREPARATION_CODEC.encode(rejection).decode("utf-8")}
            else:
                response = handler(command)
            return FrameBuffer().feed(encode(response))[0]

        async def stop():
            handler._prepared = None
            worker.stopped = True

        worker.request, worker.stop = request, stop
        first = "unissued-selection" if unissued else choices["13C"]
        chat = ScriptedChat(selection(representation_id=first), selection(representation_id=choices["1H"]))
        settings = InterpreterSettings((lambda **_: chat,), policy=interpreter_policy(timeout_seconds=10, context_bytes=1000000), secrets=())
        session = SecsSession(worker=worker, sources=sources, interpreter_settings=settings,
                              work_seconds=10, interpretation_seconds=10, startup_seconds=1)
        session._acknowledged = SimpleNamespace(admission=SimpleNamespace(execution_attempt_ref="attempt:fixture"))
        session._deadline = monotonic() + 10
        session._conversation = InterpretationSession(settings, "Find C2H6O", membership.members,
            lambda source, deadline: session._inspect(source, deadline, lambda: None), deadline=session._deadline)
        self.addAsyncCleanup(session.retire)
        # Formula parsing is outside this source-attribution proof; no model is loaded.
        with patch.object(handler.input_adapter, "_verify_formula_evidence", return_value="C2H6O") as verify_formula:
            prepared = await session._prepare_choice(lambda: None)
        self.assertIs(prepared, session._prepared)
        self.assertEqual(handler._prepared.spectrum.formula, "C2H6O")
        self.assertEqual(verify_formula.call_count, 1 if unissued else 2)
        correction = next(message["content"] for message in chat.requests[1] if message.get("role") == "tool")
        record = session._choices[0]["reading_error"]
        self.assertEqual(record["diagnostic_ref"], session._conversation.conversation.correction_failures[0][2].occurrence)
        if unbound_diagnostic is not None:
            self.assertIn("Unbound condition", correction)
            self.assertNotIn("UNSCOPED-READ-DETAIL", correction)
            retained = session._conversation.conversation.correction_failures[0][2]
            self.assertIn(b"UNSCOPED-READ-DETAIL", PREPARATION_CODEC.encode(PreparationRejection((), retained)))
            self.assertEqual(record["sources"], [])
        elif unissued:
            self.assertIn("not issued", correction)
            self.assertEqual(record["sources"], [])
        else:
            self.assertIn("13C", correction)
            self.assertIn("1H", correction)
            self.assertEqual(record["sources"], [{"upload_ref": self.ref, "member": "carbon.nmrium"}])
        self.assertEqual(session._conversation.rejections, [{"diagnostic_ref": record["diagnostic_ref"]}])
        self.assertEqual(handler.inference.mock_calls, [])
        self.assertEqual(handler.candidates.mock_calls, [])

    async def test_unissued_preparation_is_literal_correction_without_invented_source(self):
        await self._preparation_correction(unissued=True)

    async def test_preparation_metadata_failure_keeps_resolved_source_and_recovers(self):
        await self._preparation_correction(unissued=False)

    async def test_unsourced_worker_condition_does_not_authorize_input_fields(self):
        unbound_value = "UNSCOPED-READ-DETAIL"
        with sensitivity(Sensitivity.INPUT, independent=True):
            diagnostic = DiagnosticSnapshot.from_message(t"Unbound condition: {unbound_value=}.")
        await self._preparation_correction(unissued=True, unbound_diagnostic=diagnostic)
