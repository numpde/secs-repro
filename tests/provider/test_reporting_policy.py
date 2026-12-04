"""One admitted SECS policy governs retention before each destination projects."""

from functools import partial
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nmr_diagnostics import DiagnosticSnapshot, Sensitivity, render, sensitivity
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.payload import JsonDataclassCodec

from secs_inference.provider.interpreter_config import interpreter_policy
from secs_inference.provider.mock_runner_session import MockRunnerSession
from secs_inference.provider.outcomes import FailureCode
from secs_inference.provider.session import AnalysisEvidence, SecsSession
from secs_inference.provider.worker_model import PreparationResult
from test_sdk_session import Calls, Sources, admission, condition, report
from test_shared_interpreter import Endpoint, call


def policy(*, external_destination=None):
    categories = {destination: ["public", "input"] for destination in ("operator", "job", "model")}

    if external_destination is not None:
        categories[external_destination].append("external")

    return ReportingSettings.from_config({"logging": {"level": "INFO"}, "diagnostics": categories})


class ReportingPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def completed_session(self, reporting=None, *, load_reporting=None):
        requested_reporting = reporting
        credential = "configured-credential-canary"
        explanation = "untrusted-model-explanation"
        failed = Endpoint(call("report_interpretation_problem", {"explanation": explanation}))

        selected = Endpoint(
            call(
                "select_representation",
                {
                    "representation_id": "spectrum",
                    "formula": "C2H6O",
                    "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
                    "processing": "as_stored",
                    "explanation": "Use proton data.",
                },
            )
        )

        settings = InterpreterSettings(
            (lambda **_: failed, lambda **_: selected),
            policy=interpreter_policy(timeout_seconds=3, context_bytes=1000000),
            secrets=(credential,),
        )

        calls = Calls([], PreparationResult(None), report())
        sources = Sources([])
        new_calls = Mock(return_value=calls)

        if load_reporting is None:
            load_reporting = Mock(return_value=reporting)

        session = SecsSession(
            new_calls=new_calls,
            new_sources=lambda _job: sources,
            interpreter_settings=settings,
            work_seconds=10,
            interpretation_seconds=3,
            load_reporting=load_reporting,
        )

        self.addAsyncCleanup(session.retire)
        (acknowledged, instructions) = admission()
        prepared = await session.prepare(acknowledged, instructions, report_condition=condition)
        outcome = await session.execute(prepared, report_condition=condition)

        reporting = session.reporting

        if requested_reporting is not None:
            self.assertIs(reporting, requested_reporting)

        self.assertIs(session._conversation.conversation.reporting, reporting)
        load_reporting.assert_called_once_with()
        new_calls.assert_called_once_with(reporting=reporting)

        evidence = JsonDataclassCodec(format="secs.analysis.evidence.v2", value_type=AnalysisEvidence).decode(
            outcome.evidence.content
        )

        self.assertNotIn(credential.encode(), outcome.evidence.content)

        return (session, outcome, evidence)

    async def test_each_session_uses_its_current_selected_config_reporting_snapshot(self) -> None:
        """A new Session sees the selected file's current policy, not a stale startup copy."""
        example_config_path = Path(__file__).resolve().parents[2] / "config/provider.toml.example"

        with tempfile.TemporaryDirectory(prefix="secs-session-reporting-") as reporting_directory:
            config_path = Path(reporting_directory) / "provider.toml"

            config_path.write_bytes(example_config_path.read_bytes())
            config_path.chmod(0o600)

            first_loader = Mock(wraps=partial(ReportingSettings.load, config_path))
            (first_session, _, _) = await self.completed_session(load_reporting=first_loader)
            first_reporting = first_session.reporting

            self.assertNotIn(Sensitivity.EXTERNAL, first_reporting.diagnostic_categories.job_categories)

            config_path.write_text(
                config_path
                .read_text()
                .replace(
                    'job = ["public", "input"]',
                    'job = ["public", "input", "external"]',
                )
            )

            second_loader = Mock(wraps=partial(ReportingSettings.load, config_path))
            (second_session, _, _) = await self.completed_session(load_reporting=second_loader)

            self.assertIsNot(first_session.reporting, second_session.reporting)
            self.assertNotIn(Sensitivity.EXTERNAL, first_session.reporting.diagnostic_categories.job_categories)
            self.assertIn(Sensitivity.EXTERNAL, second_session.reporting.diagnostic_categories.job_categories)

    async def test_external_retention_uses_destination_union_without_granting_other_destinations(self):
        for destination in ("operator", "job", "model", None):
            with self.subTest(destination=destination):
                reporting = policy(external_destination=destination)
                (session, outcome, evidence) = await self.completed_session(reporting)
                marker = "untrusted-model-explanation"

                self.assertEqual(marker.encode() in outcome.evidence.content, destination is not None)
                self.assertTrue(evidence.interpretation_reports)

                for sink in ("operator", "job", "model"):
                    allowed = getattr(reporting.diagnostic_categories, sink + "_categories")
                    projected = "\n".join(render(item, allowed=allowed) for item in evidence.interpretation_reports)

                    self.assertEqual(marker in projected, destination == sink)

                self.assertTrue(all(item.occurrence for item in evidence.interpretation_reports))
                await session.retire()

    async def test_failure_keeps_original_session_policy_and_mock_index_provenance(self):
        reporting = policy(external_destination="operator")
        (session, _, _) = await self.completed_session(reporting)
        session._mock_index = True

        with patch.object(ReportingSettings, "load", side_effect=AssertionError("policy reloaded")):
            outcome = session._failure(FailureCode.NO_STARTING_CANDIDATES, "No starting candidates.")

        self.assertIs(outcome.reporting, reporting)
        self.assertTrue(outcome.message.startswith("MOCK INDEX:"))
        self.assertEqual(outcome.code, FailureCode.NO_STARTING_CANDIDATES)

    def test_retained_evidence_redacts_known_key_without_reclassifying_occurrence(self):
        credential = "retained-diagnostic-key-canary"
        detail = "untrusted-native-evidence-canary"

        with sensitivity(Sensitivity.EXTERNAL, independent=True):
            original = DiagnosticSnapshot.from_message(t"Native driver detail: {detail=}; {credential=}.")

        self.assertIn(credential, render(original, allowed=frozenset({Sensitivity.EXTERNAL})))
        reporting = policy(external_destination="operator")

        session = SecsSession(
            new_calls=None,
            new_sources=None,
            interpreter_settings=SimpleNamespace(diagnostic_secrets=(credential,)),
            work_seconds=10,
            interpretation_seconds=3,
            load_reporting=lambda: reporting,
        )

        session._conversation = SimpleNamespace(rejections=[], conversation=SimpleNamespace(failures=((0, original),)))
        retained = session._evidence()

        decoded = JsonDataclassCodec(format="secs.analysis.evidence.v2", value_type=AnalysisEvidence).decode(
            retained.content
        )

        self.assertNotIn(credential.encode(), retained.content)
        self.assertIn(detail.encode(), retained.content)
        self.assertEqual(decoded.interpretation_reports[0].occurrence, original.occurrence)
        self.assertEqual(decoded.interpretation_reports[0].origin, original.origin)

    async def test_mock_runner_captures_once_and_passes_policy_to_calls_and_failure(self):
        reporting = policy()
        load_reporting = Mock(return_value=reporting)
        calls = Calls([])
        new_calls = Mock(return_value=calls)
        session = MockRunnerSession(new_calls=new_calls, work_seconds=10, load_reporting=load_reporting)

        self.addAsyncCleanup(session.retire)
        (acknowledged, instructions) = admission()
        prepared = await session.prepare(acknowledged, instructions, report_condition=condition)

        from provider_core.hosting import StartDeadlineExpired

        calls.responses = iter((StartDeadlineExpired("fixture pre-dispatch deadline"),))
        calls.last_call_start_deadline_expired = True

        with patch.object(ReportingSettings, "load", side_effect=AssertionError("policy reloaded")):
            outcome = await session.execute(prepared, report_condition=condition)

        self.assertIs(outcome.reporting, reporting)
        load_reporting.assert_called_once_with()
        new_calls.assert_called_once_with(reporting=reporting)
