"""SECS choice and outcome policy use the SDK call/source ports without local transport."""

from provider_core.diagnostic_reporting import AttemptDiagnostic, ReportingSettings

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from nmr_diagnostics import DiagnosticError, DiagnosticSnapshot, Sensitivity, render, sensitivity, snapshot
from nmr_input.errors import InputReadError
from nmr_input.inspection import InspectionIssue
from nmr_input.refs import SourceRef
from provider_core.analysis import AnalysisFailure, AnalysisOutcomeUnresolved, AnalysisSuccess, PreparedAnalysis
from provider_core.attempt_record import RecoveryScope, StartPending, acknowledge_start
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.chat_errors import ChatFailed
from provider_core.conversation import ToolRejected
from provider_core.contribution import NoInput
from provider_core.hosting import AdmissionCode, NotAdmitted, StartDeadlineExpired
from provider_core.interpreter import InterpretationFailed as ModelsExhausted, ModelReportedInterpretationProblem
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.scientific_call import AdmissionRejected
from provider_core.upload_file import UploadFileSet, UploadInputRejected
from provider_core.upload_workspace import UploadWorkspaceExpired
from provider_core.validation.upstream.nmr.v1.attempt_response import AttemptAdmission
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, VerifiedJobInput
from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember, UploadSet
from secs_inference.provider.analysis import ANALYSIS_KIND_REF
from secs_inference.provider.input_rejection import PreparationRejection
from tests.interpreter_policy import interpreter_policy
from secs_inference.provider.interpreter import InterpretationFailed
from secs_inference.provider.outcomes import FailureCode, require_execution_report
from secs_inference.provider.session import SecsSession
from secs_inference.provider.worker_model import InspectionResult, PreparationResult, SecsContribution
from test_async_interpretation import ScriptedCarrier, call, choice


def admission():
    specification = b"Find C2H6O"

    facts = FeedInputFacts(
        "job:chosen",
        "nmr.job.specification.text.v1",
        "sha256:" + sha256(specification).hexdigest(),
        len(specification)
    )

    provider = "provider:secs-test"

    start = StartPending(
        RecoveryScope("https://api.test", provider, "secs", "generation-one"),
        ANALYSIS_KIND_REF,
        facts,
        start_body(facts.job_ref, "request-one"),
    )

    acknowledged = acknowledge_start(
        start,
        AttemptAdmission(
            "execution_attempt:sha256:" + "b" * 64,
            facts.job_ref,
            ANALYSIS_KIND_REF,
            provider,
            "in_progress",
            datetime.now(timezone.utc),
            False,
        ),
    )

    return (acknowledged, VerifiedJobInput(facts, specification))


class Calls:
    """Supply typed values/refusals; native tests exercise the real SDK lifecycle."""

    def __init__(self, events, *responses):
        (self.events, self.responses) = (events, iter(responses))
        self.invocations = []
        self.last_failure = self.unreported_failure = None
        self.last_call_start_deadline_expired = False
        self.host = SimpleNamespace(reader_retirement_seconds=1, session=SimpleNamespace(original_exit=None))

    def source_workspace(self, *, expires_at):
        return SimpleNamespace(expires_at=expires_at)

    async def invoke(self, *, method, scientific_input=NoInput(), require_execution, start_not_after):
        try:
            require_execution()
            self.invocations.append((method, scientific_input))
            response = next(self.responses)

            if isinstance(response, BaseException):
                raise response

            return response
        except BaseException as failure:
            self.last_failure = failure

            raise

    async def close(self, *, deadline):
        self.events.append("calls-close")


class Sources:
    def __init__(self, events, *, job_ref="job:chosen"):
        self.job_ref = job_ref
        self.membership = UploadSet(job_ref, (UploadMember("upload:chosen", "chosen", 1, None),))
        self.members = self.membership.members
        self.events = events
        self.files = UploadFileSet(self.job_ref, "/unused-unit-source", (), 1024, 1024)
        self.unavailable = self.retirement_failure = None
        self.callback = None

    async def open(self, *, source, retire_readers):
        self.callback = retire_readers

        self.events.append("sources-open")

    async def acquire(self, ref, *, deadline):
        self.require_available()

    def selection(self, refs=None):
        self.require_available()

        return self.files

    def require_available(self, *, selection=None):
        if self.unavailable is not None:
            raise self.unavailable

    async def reconcile(self):
        return None

    def evidence(self):
        return {}

    async def retire(self):
        if self.callback is not None:
            await self.callback(deadline=monotonic() + 1)

        if self.retirement_failure is not None:
            raise self.retirement_failure

        self.events.append("sources-retired")


async def condition(_code):
    raise AssertionError("This scientific fixture does not report a public condition")


condition.require_execution = lambda: None


def report(*, empty=False):
    return {
        "outcome": "no_starting_candidates" if empty else "analysed",
        "analysis": {
            "candidates": [] if empty else [{"smiles": "CCO", "score": "1"}],
            "retrieval": {"starting_candidates": 0 if empty else 1},
            "search": {"outcome": "no_starting_candidates" if empty else "optimized"},
            "preparation": {},
            "inference": {},
        },
    }


class SdkSessionTests(unittest.IsolatedAsyncioTestCase):
    def make_session(self, *responses, turns=None, reporting=None, secrets=(), job_ref="job:chosen"):
        events = []
        calls = Calls(events, *responses)
        sources = Sources(events, job_ref=job_ref)
        carrier = ScriptedCarrier(*(turns or [[choice()]]))

        async def retire_chat():
            events.append("chat-retire")

        carrier.retire = retire_chat

        settings = InterpreterSettings(
            (lambda **_: carrier,),
            policy=interpreter_policy(timeout_seconds=3, context_bytes=1000000),
            secrets=secrets
        )

        session = SecsSession(
            new_calls=lambda *, reporting: calls,
            new_sources=lambda _job: sources,
            interpreter_settings=settings,
            work_seconds=10,
            interpretation_seconds=3,
            load_reporting=ReportingSettings if reporting is None else lambda: reporting,
        )

        return (session, calls, sources, carrier, events)

    async def prepare(self, session):
        (acknowledged, instructions) = admission()

        return await session.prepare(acknowledged, instructions, report_condition=condition)

    async def test_sourced_refusal_retains_current_job_facts_after_source_retirement(self):
        from dataclasses import replace

        secret = "SOURCE_CREDENTIAL_CANARY"
        with sensitivity(Sensitivity.INPUT, independent=True):
            expected_points, actual_points, credential_value = 128, 127, secret
            diagnostic = snapshot(InputReadError(t"Cannot pair spectrum coordinates: {expected_points=}, {actual_points=}; {credential_value=}."))
        with sensitivity(Sensitivity.INPUT, independent=True):
            foreign_value = "FOREIGN_JOB_SOURCE_CANARY"
            foreign = snapshot(DiagnosticError(t"{foreign_value=}"))
        diagnostic = replace(diagnostic, cause=foreign)
        rejected = PreparationResult(PreparationRejection((SourceRef("upload:chosen"),), diagnostic))
        (session, calls, sources, carrier, events) = self.make_session(
            rejected,
            turns=[[choice("invalid")], [call("report_interpretation_problem", {"explanation": "No executable selection remains."}, "report")]],
            secrets=(secret,),
        )
        try:
            outcome = await self.prepare(session)
            self.assertIsInstance(outcome, AnalysisFailure)
            await session.retire()
            self.assertTrue(session._retired)
            self.assertLess(events.index("calls-close"), events.index("sources-retired"))
            branch, = outcome.input_diagnostics
            self.assertEqual(diagnostic.occurrence, branch.failure_snapshot.occurrence)
            correction = json.dumps(carrier.requests[1])
            terminal = AttemptDiagnostic(session._acknowledged, outcome.error, reporting=session.reporting, input_diagnostics=outcome.input_diagnostics)
            for surface in (correction, terminal.job_text(session._acknowledged, outcome_summary=outcome.message), json.dumps(terminal.job_diagnostic(session._acknowledged))):
                self.assertIn("expected_points", surface)
                self.assertIn("128", surface)
                self.assertIn("actual_points", surface)
                self.assertIn("127", surface)
                self.assertNotIn(foreign_value, surface)
                self.assertNotIn(secret, surface)
            self.assertNotIn(secret.encode(), outcome.evidence.content)
            self.assertEqual([method for method, _ in calls.invocations], [SecsContribution.prepare_input])
        finally:
            await session.retire()

    async def test_another_jobs_source_owner_is_rejected_before_source_or_worker_work(self):
        (session, calls, sources, _, events) = self.make_session(job_ref="job:foreign")
        try:
            with self.assertRaisesRegex(ValueError, "another Job"):
                await self.prepare(session)
            self.assertEqual(calls.invocations, [])
            self.assertNotIn("sources-open", events)
            self.assertEqual((), session._input_diagnostics)
        finally:
            await session.retire()

    async def test_admitted_inspection_issue_reaches_terminal_with_its_original_occurrence(self):
        source = SourceRef("upload:chosen")
        with sensitivity(Sensitivity.INPUT, independent=True):
            coordinate_count = 128
            diagnostic = snapshot(InputReadError(t"Cannot inspect these source coordinates: {coordinate_count=}."))
        (session, _, _, carrier, _) = self.make_session(
            InspectionResult(InspectionIssue(source, diagnostic)),
            turns=[
                [call("inspect_source", {"source": {"upload_ref": source.upload_ref, "member": None}}, "inspect")],
                [call("report_interpretation_problem", {"explanation": "No inspectable selection remains."}, "report")],
            ],
        )
        try:
            outcome = await self.prepare(session)
            branch, = outcome.input_diagnostics
            self.assertEqual(diagnostic.occurrence, branch.failure_snapshot.occurrence)
            self.assertIn("coordinate_count=128", json.dumps(carrier.requests[1]))
            terminal = AttemptDiagnostic(session._acknowledged, outcome.error, reporting=session.reporting, input_diagnostics=outcome.input_diagnostics)
            self.assertIn("coordinate_count=128", terminal.job_text(session._acknowledged, outcome_summary=outcome.message))
        finally:
            await session.retire()

    async def test_source_retirement_failure_keeps_the_selected_interpretation_outcome(self):
        rejected = PreparationResult(PreparationRejection(
            (SourceRef("upload:chosen"),), DiagnosticSnapshot.from_message("This source cannot be prepared."),
        ))
        (session, _, sources, _, _) = self.make_session(
            rejected,
            turns=[[choice("invalid")], [call("report_interpretation_problem", {"explanation": "No executable selection remains."}, "report")]],
        )
        cleanup = OSError("Source retirement is not confirmed")
        sources.retirement_failure = cleanup
        try:
            outcome = await self.prepare(session)
            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual("InterpretationFailed", outcome.error.error_type)
            with self.assertRaises(OSError) as caught:
                await session.retire()
            self.assertIs(caught.exception, cleanup)
            self.assertFalse(session._retired)
            self.assertTrue(session._input_diagnostics)
        finally:
            sources.retirement_failure = None
            await session.retire()

    async def test_cancellation_during_source_retirement_keeps_interruption_and_known_outcome(self):
        rejected = PreparationResult(PreparationRejection(
            (SourceRef("upload:chosen"),), DiagnosticSnapshot.from_message("This source cannot be prepared."),
        ))
        (session, _, sources, _, _) = self.make_session(
            rejected,
            turns=[[choice("invalid")], [call("report_interpretation_problem", {"explanation": "No executable selection remains."}, "report")]],
        )
        outcome = await self.prepare(session)
        entered = asyncio.Event()
        original_retire = sources.retire

        async def blocked_retirement():
            entered.set()
            await asyncio.Future()

        sources.retire = blocked_retirement
        running = asyncio.create_task(session.retire())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await running
            self.assertTrue(running.cancelled())
            self.assertEqual("InterpretationFailed", outcome.error.error_type)
            self.assertIs(outcome.input_diagnostics[0], session._input_diagnostics[0])
            self.assertFalse(session._retired)
            self.assertTrue(session._input_diagnostics)
        finally:
            sources.retire = original_retire
            if not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
            await session.retire()

    async def test_declared_interpretation_failures_do_not_run_science(self):
        secret = "CONFIGURED_CREDENTIAL_CANARY"

        reporting = ReportingSettings.from_config(
            {
                "logging": {"level": "INFO"},
                "diagnostics": {
                    "operator": ["public", "external"],
                    "job": ["public", "input"],
                    "model": ["public", "input"],
                },
            }
        )

        cases = (
            (
                "exhaustion",
                [
                    [call("not_an_advertised_tool", {}, "rejected-1")],
                    [call("not_an_advertised_tool", {}, "rejected-2")],
                    [call("not_an_advertised_tool", {}, "rejected-3")],
                ],
            ),
            (
                "model_report",
                [
                    [
                        call(
                            "report_interpretation_problem",
                            {"explanation": "MODEL_REPORT_CANARY"},
                            "report",
                        )
                    ]
                ],
            ),
            (
                "credential_refusal",
                [
                    [
                        call(
                            "report_interpretation_problem",
                            {"explanation": "MODEL_REPORT_CANARY " + secret},
                            "report-secret",
                        )
                    ]
                ],
            ),
        )

        for (name, turns) in cases:
            with self.subTest(case=name):
                (session, calls, _, carrier, events) = self.make_session(
                    turns=turns,
                    reporting=reporting,
                    secrets=(secret,),
                )

                try:
                    outcome = await self.prepare(session)

                    self.assertIsInstance(outcome, AnalysisFailure)
                    self.assertEqual(outcome.code, FailureCode.INTERPRETATION_FAILED)
                    self.assertIs(outcome.reporting, reporting)
                    self.assertEqual((), outcome.input_diagnostics)
                    self.assertEqual(outcome.error.error_type, "InterpretationFailed")
                    self.assertEqual(calls.invocations, [])
                    self.assertEqual(len(carrier.requests), len(turns))
                    external = render(outcome.error, allowed=frozenset({Sensitivity.EXTERNAL}))

                    self.assertNotIn(secret, external)
                    self.assertNotIn(secret.encode(), outcome.evidence.content)

                    if name == "model_report":
                        self.assertIn("InterpretationProblemReport", external)
                        self.assertIn("MODEL_REPORT_CANARY", external)
                        self.assertNotIn("MODEL_REPORT_CANARY", render(outcome.error))
                finally:
                    await session.retire()

                self.assertIn("chat-retire", events)
                self.assertIn("sources-retired", events)
                self.assertIn("calls-close", events)

    async def test_only_the_current_problem_reaches_authorized_job_text(self) -> None:
        """Model advice requires both disclosure grants and must belong to this conversation."""
        explanation = "Specify a proton spectrum and molecular formula."
        for categories in (["public", "input"], ["public", "external"], ["public", "input", "external"]):
            with self.subTest(categories=categories):
                reporting = ReportingSettings.from_config({
                    "logging": {"level": "INFO"}, "diagnostics": {"job": categories},
                })
                (session, calls, _, _, _) = self.make_session(
                    turns=[[call("report_interpretation_problem", {"explanation": explanation}, "report")]],
                    reporting=reporting,
                )
                self.addAsyncCleanup(session.retire)
                outcome = await self.prepare(session)
                self.assertEqual(FailureCode.INTERPRETATION_FAILED, outcome.code)
                self.assertEqual([], calls.invocations)

                acknowledged = session._acknowledged
                terminal = AttemptDiagnostic(acknowledged, outcome.error, reporting=reporting)
                text = terminal.job_text(acknowledged, outcome_summary=outcome.message)
                self.assertIn("Scientific search did not start", text)
                self.assertEqual(int({"external", "input"}.issubset(categories)), text.count(explanation))
                self.assertNotIn(explanation, json.dumps(terminal.job_diagnostic(acknowledged)))

    async def test_a_chained_problem_from_another_conversation_is_not_the_current_report(self) -> None:
        """A matching exception type alone gives no authority over a different source."""
        foreign = ModelReportedInterpretationProblem(model_summary="FOREIGN_REPORT")
        failure = InterpretationFailed("selecting an input representation", "no usable selection")
        failure.__cause__ = ModelsExhausted(((1, foreign),), ())
        reporting = ReportingSettings.from_config({
            "logging": {"level": "INFO"}, "diagnostics": {"job": ["public", "input", "external"]},
        })
        (session, calls, _, carrier, _) = self.make_session(reporting=reporting)
        self.addAsyncCleanup(session.retire)
        session._prepare_choice = AsyncMock(side_effect=failure)
        outcome = await self.prepare(session)
        terminal = AttemptDiagnostic(session._acknowledged, outcome.error, reporting=reporting)
        self.assertNotIn("FOREIGN_REPORT", terminal.job_text(session._acknowledged, outcome_summary=outcome.message))
        self.assertNotIn("FOREIGN_REPORT", json.dumps(terminal.job_diagnostic(session._acknowledged)))
        self.assertEqual([], carrier.requests)
        self.assertEqual([], calls.invocations)

    async def test_secs_and_sdk_interpretation_failures_keep_current_advice_without_history(self):
        """Both exceptions freeze as InterpretationFailed. Preserve each owner's public context."""
        reporting = ReportingSettings.from_config({
            "logging": {"level": "INFO"},
            "diagnostics": {"job": ["public", "input", "external"]},
        })
        (session, calls, _, first, _) = self.make_session(
            turns=[[call("report_interpretation_problem", {"explanation": "STALE_FORMULA"}, "report")]],
            reporting=reporting,
        )
        self.addAsyncCleanup(session.retire)
        last = ScriptedCarrier(ChatFailed("http_status", "PRIVATE_REFUSAL", response=SimpleNamespace(status=403, headers=())))
        session.interpreter_settings = InterpreterSettings(
            (lambda **_: first, lambda **_: last),
            policy=interpreter_policy(timeout_seconds=3, context_bytes=1000000),
            secrets=(),
        )

        outcome = await self.prepare(session)
        self.assertEqual(FailureCode.INTERPRETATION_FAILED, outcome.code)
        self.assertEqual((1, 1), (len(first.requests), len(last.requests)))
        self.assertEqual([], calls.invocations)

        terminal = AttemptDiagnostic(session._acknowledged, outcome.error, reporting=reporting)
        text = terminal.job_text(session._acknowledged, outcome_summary=outcome.message)
        graph = terminal.job_diagnostic(session._acknowledged)

        self.assertIn("Contact the provider", text)
        self.assertIn("selecting an input representation", text)
        self.assertIn("Scientific search did not start", text)
        self.assertEqual(2, sum(node["error_type"] == "InterpretationFailed" for node in graph["nodes"]))

        for surface in (text, json.dumps(graph)):
            self.assertNotIn("STALE_FORMULA", surface)
            self.assertNotIn("PRIVATE_REFUSAL", surface)

    async def test_unknown_cancelled_and_grouped_preparation_failures_propagate(self):
        declared = InterpretationFailed(
            "selecting an input representation",
            "the interpreter produced no usable selection",
        )

        failures = (
            RuntimeError("Original operational failure"),
            asyncio.CancelledError("Original cancellation"),
            ExceptionGroup(
                "Interpretation and independent cleanup failed",
                [
                    declared,
                    OSError("Original cleanup failure"),
                ],
            ),
        )

        for original in failures:
            with self.subTest(kind=type(original).__name__):
                (session, calls, sources, carrier, _) = self.make_session()
                sources.open = AsyncMock(side_effect=original)

                try:
                    with self.assertRaises(type(original)) as caught:
                        await self.prepare(session)

                    self.assertIs(caught.exception, original)
                    self.assertEqual(calls.invocations, [])
                    self.assertEqual(carrier.requests, [])
                finally:
                    await session.retire()

    async def test_correction_preserves_one_analysis_then_consumes_the_prepared_identity_once(self):
        rejected = PreparationResult(PreparationRejection((), DiagnosticSnapshot.from_message("Choose proton data.")))

        (session, calls, _, _, events) = self.make_session(
            rejected,
            PreparationResult(None),
            report(),
            turns=[[choice("first")], [choice("corrected")]]
        )

        self.assertIsNone(session.calls, "Analysis opened before acknowledged preparation")
        prepared = await self.prepare(session)

        self.assertIs(session.calls, calls)

        with self.assertRaises(RuntimeError):
            await session.execute(PreparedAnalysis(prepared.identity), report_condition=condition)

        result = await session.execute(prepared, report_condition=condition)

        self.assertIsInstance(result, AnalysisSuccess)
        self.assertTrue(json.loads(result.result.content)["input_choices"][-1]["used"])

        self.assertEqual(
            [
                method
                for (method, _) in calls.invocations
            ],
            [SecsContribution.prepare_input, SecsContribution.prepare_input, SecsContribution.execute_prepared],
        )

        with self.assertRaises(RuntimeError):
            await session.execute(prepared, report_condition=condition)

        await session.retire()
        self.assertLess(events.index("calls-close"), events.index("sources-retired"))

    async def test_typed_start_deadline_needs_the_original_call_owners_confirmation(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                failure = StartDeadlineExpired("Fixture call did not start")
                (session, calls, _, _, _) = self.make_session(failure)
                calls.last_call_start_deadline_expired = confirmed

                try:
                    if confirmed:
                        result = await self.prepare(session)

                        self.assertIsInstance(result, AnalysisFailure)
                        self.assertEqual(result.code, FailureCode.WORK_DEADLINE_EXCEEDED)
                    else:
                        with self.assertRaises(StartDeadlineExpired) as caught:
                            await self.prepare(session)

                        self.assertIs(caught.exception, failure)
                finally:
                    await session.retire()

    async def test_clean_acquisition_refusal_is_correctable_but_cleanup_failure_is_operational(self):
        for cleanup in ((), (OSError("Unsettled source close"),)):
            with self.subTest(cleanup=bool(cleanup)):
                failure = UploadInputRejected("Unclassified SDK reason", cleanup_failures=cleanup)
                (session, calls, sources, _, _) = self.make_session()
                (session._acknowledged, _) = admission()
                (session.calls, session.sources) = (calls, sources)
                sources.acquire = AsyncMock(side_effect=failure)

                if cleanup:
                    with self.assertRaises(UploadInputRejected) as caught:
                        await session._inspect(SourceRef("upload:chosen"), monotonic() + 1, lambda: None)

                    self.assertIs(caught.exception, failure)
                else:
                    with self.assertRaises(ToolRejected) as caught:
                        await session._inspect(SourceRef("upload:chosen"), monotonic() + 1, lambda: None)

                    self.assertIs(caught.exception.__cause__, failure)
                    self.assertIn("another listed Upload", render(caught.exception.error))

                self.assertEqual(calls.invocations, [])

    async def test_stale_final_selection_requests_reinspection_without_claiming_membership_changed(self):
        failure = UploadInputRejected("Stale verified selection")

        (session, _, sources, carrier, _) = self.make_session(
            failure,
            PreparationResult(None),
            turns=[[choice("stale")], [choice("current")]]
        )

        prepared = await self.prepare(session)

        self.assertIsInstance(prepared, PreparedAnalysis)
        correction = next(item['content'] for item in carrier.requests[1] if item.get('role') == 'tool')

        self.assertIn("Inspect the Upload again", correction)
        self.assertNotIn("available Uploads changed", correction)
        await session.retire()

    async def test_closed_admission_rechecks_actual_source_cutoff_without_treating_active_error_as_expiry(self):
        (session, calls, sources, _, _) = self.make_session(PreparationResult(None))
        prepared = await self.prepare(session)
        expired = UploadWorkspaceExpired("Fixture fixed source window ended")
        refusal = AdmissionRejected(NotAdmitted(AdmissionCode.CLOSED, "Owned call session is sealed"))

        async def closed(**_options):
            sources.unavailable = expired

            raise refusal

        calls.invoke = closed
        result = await session.execute(prepared, report_condition=condition)

        self.assertIsInstance(result, AnalysisFailure)
        self.assertEqual(result.code, FailureCode.WORK_DEADLINE_EXCEEDED)
        await session.retire()

    async def test_late_call_error_is_retained_alongside_independent_source_cleanup_failure(self):
        (session, calls, sources, _, _) = self.make_session(PreparationResult(None))

        await self.prepare(session)
        late = OSError("Late scientific work failed")
        cleanup = PermissionError("Source cleanup failed independently")
        calls.unreported_failure = late
        sources.retirement_failure = cleanup

        with self.assertRaises(ExceptionGroup) as caught:
            await session.retire()

        self.assertEqual(caught.exception.exceptions, (cleanup, late))
        sources.retirement_failure = None

        with self.assertRaises(OSError) as caught:
            await session.retire()

        self.assertIs(caught.exception, late)
        await session.retire()

    async def test_unexpected_scientific_error_remains_original_without_a_public_fail(self):
        original = RuntimeError("Unresolved scientific outcome")
        (session, calls, _, _, _) = self.make_session(PreparationResult(None), original)
        prepared = await self.prepare(session)

        with self.assertRaises(RuntimeError) as caught:
            await session.execute(prepared, report_condition=condition)

        self.assertIs(caught.exception, original)
        self.assertIs(calls.last_failure, original)
        await session.retire()

    async def test_valid_empty_retrieval_is_a_scientific_failure_not_invalid_chemistry(self):
        (session, _, _, _, _) = self.make_session(PreparationResult(None), report(empty=True))
        prepared = await self.prepare(session)
        result = await session.execute(prepared, report_condition=condition)

        self.assertIsInstance(result, AnalysisFailure)
        self.assertEqual(result.code, FailureCode.NO_STARTING_CANDIDATES)
        self.assertIn("does not establish", result.message)
        await session.retire()

    def test_malformed_or_contradictory_reports_never_select_a_public_outcome(self):
        valid = report()
        analysis = valid['analysis']

        cases = (
            None,
            [],
            {'outcome': True},
            {'outcome': 'unknown'},
            {'outcome': 'analysed', 'analysis': {}},
            {'outcome': 'no_starting_candidates', 'analysis': analysis},
            valid | {'analysis': analysis | {'candidates': []}},
            valid | {'analysis': analysis | {'retrieval': {'starting_candidates': True}}},
            valid | {'analysis': analysis | {'candidates': [{'smiles': 'C', 'score': 1}]}},
        )

        for value in cases:
            with self.subTest(value=value), self.assertRaises(AnalysisOutcomeUnresolved):
                require_execution_report(value)
