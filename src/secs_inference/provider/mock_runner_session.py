"""Run the model-less contribution through the SDK's ordinary Attempt owner."""

import json
from time import monotonic

from provider_core.analysis import (
    AnalysisFailure,
    AnalysisOutcomeUnresolved,
    AnalysisSuccess,
    ObservedWorkerCrash,
    PreparedAnalysis,
)

from provider_core.attempt_record import ProtectedEvidence
from provider_core.failure_collection import FailureCollector
from provider_core.hosting import StartDeadlineExpired
from provider_core.payload import EncodedPayload
from provider_core.process_wire import RemoteScienceError

from secs_inference.provider.mock_runner import MESSAGE, RESULT_SCHEMA_ID, MockRunner
from secs_inference.provider.outcomes import FailureCode
from secs_inference.provider.result_codec import ResultCodec


class MockRunnerSession:
    """Prepare literal provenance and consume one marked, model-less call."""

    def __init__(self, *, new_calls, work_seconds, load_reporting):
        self.new_calls = new_calls
        self.reporting = load_reporting()
        self.work_seconds = work_seconds
        self.calls = None
        self._acknowledged = self._prepared = self._deadline = None
        self._retired = False

    def _evidence(self):
        admission = self._acknowledged.admission

        content = (
            json
            .dumps(
                {
                    "mock_runner": True,
                    "job_ref": admission.job_ref,
                    "execution_attempt_ref": admission.execution_attempt_ref,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            .encode()
        )

        return ProtectedEvidence("secs.mock_runner.evidence.v1", content)

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if (self._acknowledged is not None) or self._retired:
            raise RuntimeError("Cannot prepare mock runner: the session was already used or retired")

        self._acknowledged = acknowledged

        report_condition.require_execution()
        self.calls = self.new_calls(reporting=self.reporting)
        self._deadline = monotonic() + self.work_seconds
        self._prepared = PreparedAnalysis(self._evidence())

        return self._prepared

    async def execute(self, prepared, *, report_condition):
        if (prepared is not self._prepared) or (prepared is None) or self._retired:
            raise RuntimeError("Cannot execute mock runner: no matching prepared input is owned")

        self._prepared = None

        try:
            response = await self.calls.invoke(
                method=MockRunner.run,
                require_execution=report_condition.require_execution,
                start_not_after=self._deadline,
            )
        except StartDeadlineExpired as cause:
            if not self.calls.last_call_start_deadline_expired:
                raise

            return AnalysisFailure(
                code=FailureCode.WORK_DEADLINE_EXCEEDED,
                message=MESSAGE + " The request expired before dispatch.",
                error=cause,
                reporting=self.reporting,
                diagnostic_secrets=(),
            )
        except RemoteScienceError as cause:
            if (cause is not self.calls.last_failure) or (self.calls.host.session.original_exit is None):
                raise

            raise ObservedWorkerCrash.from_session(
                self._acknowledged,
                phase="running",
                owner=self,
                runner=self.calls.host.session,
                evidence=self._evidence(),
                cause=cause,
                reporting=self.reporting,
                diagnostic_secrets=(),
            ) from cause

        expected = {"schema_id": RESULT_SCHEMA_ID, "mock_runner": True, "message": MESSAGE}

        if (type(response) is not dict) or (response.get("mock_runner") is not True) or (response != expected):
            raise AnalysisOutcomeUnresolved("Cannot confirm the marked mock runner result")

        return AnalysisSuccess(
            result=EncodedPayload(codec=ResultCodec(RESULT_SCHEMA_ID), value=response),
            evidence=self._evidence()
        )

    async def retire(self):
        if self._retired:
            return

        failures = FailureCollector(message="Mock runner retirement retained failures")

        with failures.capture():
            if self.calls is not None:
                await self.calls.close(deadline=monotonic() + self.calls.host.reader_retirement_seconds)

            self._retired = True

        with failures.capture():
            if (self.calls is not None) and (self.calls.unreported_failure is not None):
                raise self.calls.unreported_failure

        failures.raise_if_any()
