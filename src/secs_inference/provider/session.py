"""Bind one SECS Attempt to the SDK's original analysis and source owners."""

from dataclasses import asdict, dataclass
import json
from time import monotonic
from typing import LiteralString

from nmr_diagnostics import DiagnosticSnapshot
from nmr_input.inspection import InspectionIssue
from nmr_input.refs import source_document
from provider_core.analysis import AnalysisFailure, AnalysisSuccess, ObservedWorkerCrash, PreparedAnalysis
from provider_core.attempt_record import ProtectedEvidence
from provider_core.conversation import ToolRejected
from provider_core.contribution import NoInput
from provider_core.diagnostic_reporting import AttemptDiagnostic, admit_diagnostic
from provider_core.failure_collection import FailureCollector
from provider_core.failure_projection import current_model_report
from provider_core.hosting import AdmissionCode, StartDeadlineExpired
from provider_core.scientific_call import AdmissionRejected
from provider_core.interpreter import ModelWindowExpired
from provider_core.model_feedback import ModelFeedbackBudgetExceeded
from provider_core.payload import EncodedPayload, JsonDataclassCodec
from provider_core.process_wire import RemoteScienceError
from provider_core.upload_file import UploadInputRejected
from provider_core.upload_workspace import UploadWorkspaceExpired

from secs_inference.provider.input_observation import inspection_feedback, inspection_rejection, preparation_rejection
from secs_inference.provider.input_operations import SelectedRepresentation
from secs_inference.provider.interpreter import InterpretationFailed, InterpretationSession, PreparationRejected

from secs_inference.provider.outcomes import (
    AnalysisOutcome,
    FailureCode,
    NO_STARTING_CANDIDATES_MESSAGE,
    require_execution_report,
)

from secs_inference.provider.result_codec import ResultCodec
from secs_inference.provider.sources import SourceDeadlineBeforeDispatch
from secs_inference.provider.worker_model import InspectInput, PrepareInput, SecsContribution

RESULT_SCHEMA_ID = "secs.elucidation.result.v1"


def _document(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class AnalysisEvidence:
    input_choices: tuple[dict, ...]
    interpretation_rejections: tuple[dict, ...]
    interpretation_reports: tuple[DiagnosticSnapshot, ...]
    acquired_uploads: dict


_EVIDENCE_CODEC = JsonDataclassCodec(format="secs.analysis.evidence.v2", value_type=AnalysisEvidence)


class SecsSession:
    """Keep scientific choice while SDK owns call settlement and file lifetime."""

    def __init__(
        self,
        *,
        new_calls,
        new_sources,
        interpreter_settings,
        work_seconds,
        interpretation_seconds,
        load_reporting,
        mock_index=False,
    ):
        (self.new_calls, self.new_sources) = (new_calls, new_sources)
        self.interpreter_settings = interpreter_settings
        self.reporting = load_reporting()

        (self.work_seconds, self.interpretation_seconds) = (work_seconds, interpretation_seconds)
        self._secrets = interpreter_settings.diagnostic_secrets
        self._mock_index = mock_index
        self.calls = self.sources = None
        self._acknowledged = self._conversation = self._prepared = self._deadline = None
        self._choices = []
        self._input_diagnostics: tuple[AttemptDiagnostic, ...] = ()
        self._retired = False

    def _evidence(self):
        reports = (
            ()
            if self._conversation is None
            else tuple(
                admit_diagnostic(failure, reporting=self.reporting, diagnostic_secrets=self._secrets)[0]
                for (_, failure) in self._conversation.conversation.failures
            )
        )

        value = AnalysisEvidence(
            tuple(self._choices),
            () if self._conversation is None else tuple(self._conversation.rejections),
            reports,
            {} if self.sources is None else self.sources.evidence(),
        )

        return ProtectedEvidence(_EVIDENCE_CODEC.format, _EVIDENCE_CODEC.encode(value))

    def _failure(self, code, message: LiteralString, cause=None, *, input_diagnostics: tuple[AttemptDiagnostic, ...] = ()):
        if self._mock_index:
            prefix = (
                "MOCK INDEX: the starting index contains eight demonstration molecules, not the full candidate set. "
            )

            message = prefix + message

        error = DiagnosticSnapshot.from_message(message) if cause is None else cause

        return AnalysisFailure(
            code=code,
            message=message,
            error=error,
            reporting=self.reporting,
            diagnostic_secrets=self._secrets,
            input_diagnostics=input_diagnostics,
        )

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if (self._acknowledged is not None) or self._retired:
            raise RuntimeError("Cannot prepare SECS input: this session was already used or retired")

        self._acknowledged = acknowledged

        report_condition.require_execution()

        try:
            self.calls = self.new_calls(reporting=self.reporting)
            self.sources = self.new_sources(instructions.job_ref)

            if not (self.sources.job_ref == acknowledged.start.input.job_ref):
                raise ValueError("Cannot bind input diagnostics: the source owner belongs to another Job")

            self._deadline = monotonic() + self.work_seconds

            source = self.calls.source_workspace(expires_at=self._deadline)

            await self.sources.open(source=source, retire_readers=self.calls.close)

            self._conversation = InterpretationSession(
                self.interpreter_settings,
                instructions.specification_text,
                self.sources.members,
                lambda source, deadline: self._inspect(source, deadline, report_condition.require_execution),
                deadline=min(self._deadline, monotonic() + self.interpretation_seconds),
                reporting=self.reporting,
            )

            return await self._prepare_choice(report_condition.require_execution)
        except InterpretationFailed as cause:
            # Only this conversation's final model report can supply a Job
            # explanation. Let the SDK apply its source and disclosure checks.
            exhausted = cause.__cause__
            if (
                (current_model_report(exhausted) is not None) and
                (self._conversation is not None) and
                (self._conversation.conversation.last_failure is exhausted)
            ):
                cause = exhausted

            # The SDK binds this known failure before retiring this Session.
            # Its original owner keeps cleanup failures and retries settlement.
            return self._failure(
                FailureCode.INTERPRETATION_FAILED,
                "SECS could not establish an executable spectrum and formula. Scientific search did not start.",
                cause,
                input_diagnostics=self._input_diagnostics,
            )
        except UploadWorkspaceExpired as cause:
            return self._failure(
                FailureCode.WORK_DEADLINE_EXCEEDED,
                "The source work window ended before the scientific request was admitted.",
                cause,
            )
        except StartDeadlineExpired as cause:
            if not self.calls.last_call_start_deadline_expired:
                raise

            return self._failure(
                FailureCode.WORK_DEADLINE_EXCEEDED,
                "The scientific request deadline elapsed before the worker request was sent.",
                cause,
            )

    async def _inspect(self, source, deadline, require_execution):
        try:
            await self.sources.acquire(source.upload_ref, deadline=deadline)
        except SourceDeadlineBeforeDispatch as cause:
            raise ModelWindowExpired() from cause
        except UploadInputRejected as cause:
            if cause.cleanup_failures:
                raise

            raise ToolRejected(
                "The selected Upload could not be acquired. Choose another listed Upload within this analysis's per-file input limit."
            ) from cause

        try:
            files = self.sources.selection((source.upload_ref,))
            request = InspectInput(files, self._acknowledged.admission.execution_attempt_ref, source)

            inspected = await self._call(
                SecsContribution.inspect_input,
                deadline=deadline,
                require_execution=require_execution,
                scientific_input=request,
                files=files,
                phase="preparing",
            )
        except StartDeadlineExpired as cause:
            if not self.calls.last_call_start_deadline_expired:
                raise

            raise ModelWindowExpired() from cause
        except UploadInputRejected as cause:
            if cause.cleanup_failures:
                raise

            change = await self.sources.reconcile()

            if change is not None:
                raise change from cause

            raise ToolRejected(
                "The verified Upload selection is no longer current. Inspect the Upload again before selecting a representation."
            ) from cause

        if isinstance(inspected.value, InspectionIssue):
            rejection = inspection_rejection(
                inspected.value,
                source=source,
                job_ref=self.sources.job_ref,
                uploads=self.sources.membership,
                secrets=self._secrets,
                reporting=self.reporting,
            )
            self._retain_input_rejection(rejection)
            raise rejection

        try:
            return inspection_feedback(
                inspected.value,
                source=source,
                job_ref=self.sources.job_ref,
                uploads=self.sources.membership,
                secrets=self._secrets,
                reporting=self.reporting,
            )
        except ModelFeedbackBudgetExceeded as error:
            raise ToolRejected(error) from error

    async def _prepare_choice(self, require_execution):
        async def prepare(decision):
            if not isinstance(decision, SelectedRepresentation):
                raise TypeError("Cannot prepare SECS input: interpretation returned no representation selection")

            choice = asdict(decision)

            self._choices.append(choice)
            change = await self.sources.reconcile()

            if change is not None:
                rejection = PreparationRejected(change)
                choice["reading_error"] = {"diagnostic_ref": rejection.error.occurrence}

                self._require_interpretation_window()
                raise rejection from change

            try:
                files = self.sources.selection()

                response = await self._call(
                    SecsContribution.prepare_input,
                    deadline=self._deadline,
                    require_execution=require_execution,
                    scientific_input=PrepareInput(files, self._acknowledged.admission.execution_attempt_ref, decision),
                    files=files,
                    phase="preparing",
                )
            except UploadInputRejected as cause:
                if cause.cleanup_failures:
                    raise

                change = await self.sources.reconcile()

                rejection = PreparationRejected(
                    change
                    if change is not None
                    else "The verified Upload selection is no longer current. Inspect the Upload again before selecting a representation."
                )

                choice["reading_error"] = {"diagnostic_ref": rejection.error.occurrence}

                self._require_interpretation_window()
                raise rejection from cause

            rejected = response.rejection

            if rejected is not None:
                rejection = preparation_rejection(
                    rejected,
                    job_ref=self.sources.job_ref,
                    uploads=self.sources.membership,
                    secrets=self._secrets,
                    reporting=self.reporting,
                )
                if rejected.sources:
                    self._retain_input_rejection(rejection)

                choice["reading_error"] = {
                    "diagnostic_ref": rejected.diagnostic.occurrence,
                    "sources": [
                        source_document(source)
                        for source in rejected.sources
                    ],
                }

                self._require_interpretation_window()
                raise rejection

            self._prepared = PreparedAnalysis(
                ProtectedEvidence(
                    "secs.prepared.input.v1",
                    _document(
                        {
                            "execution_attempt_ref": self._acknowledged.admission.execution_attempt_ref,
                            "selection": choice,
                            "acquired_uploads": self.sources.evidence(),
                        }
                    ),
                )
            )

            return self._prepared

        return await self._conversation.run(prepare)

    def _retain_input_rejection(self, rejection: ToolRejected) -> None:
        """Keep a rejection only after the existing source helper admits it."""

        diagnostic = AttemptDiagnostic(
            self._acknowledged, rejection.error, reporting=self.reporting,
            diagnostic_secrets=self._secrets,
        )
        self._input_diagnostics += (diagnostic,)

    def _require_interpretation_window(self):
        if monotonic() >= self._conversation.deadline:
            raise InterpretationFailed(
                "selecting an input representation",
                "the interpretation deadline elapsed without a usable decision"
            )

    async def execute(self, prepared, *, report_condition):
        if (prepared is not self._prepared) or (prepared is None) or self._retired:
            raise RuntimeError("Cannot execute SECS analysis: this session owns no matching unconsumed prepared input")

        self._prepared = None

        try:
            response = await self._call(
                SecsContribution.execute_prepared,
                deadline=self._deadline,
                require_execution=report_condition.require_execution,
                phase="running",
            )
        except UploadWorkspaceExpired as cause:
            return self._failure(
                FailureCode.WORK_DEADLINE_EXCEEDED,
                "The source work window ended before the scientific request was admitted.",
                cause,
            )
        except StartDeadlineExpired as cause:
            if not self.calls.last_call_start_deadline_expired:
                raise

            return self._failure(
                FailureCode.WORK_DEADLINE_EXCEEDED,
                "The scientific request deadline elapsed before the worker request was sent.",
                cause,
            )

        (outcome, analysis) = require_execution_report(response)
        self._choices[-1]["used"] = True

        if outcome is AnalysisOutcome.NO_STARTING_CANDIDATES:
            return self._failure(FailureCode.NO_STARTING_CANDIDATES, NO_STARTING_CANDIDATES_MESSAGE)

        report = {
            "schema_id": RESULT_SCHEMA_ID,
            "outcome": outcome.value,
            "input_choices": self._choices,
            "interpretation_rejections": self._conversation.rejections,
            "acquired_uploads": self.sources.evidence(),
            "analysis": analysis,
        }

        if self._mock_index:
            report["mock_index"] = {"description": "Eight starting molecules; this is not a full scientific search."}

        return AnalysisSuccess(
            result=EncodedPayload(codec=ResultCodec(RESULT_SCHEMA_ID), value=report),
            evidence=self._evidence()
        )

    async def _call(self, method, *, deadline, require_execution, phase, scientific_input=NoInput(), files=None):
        def require_source_execution():
            require_execution()
            self.sources.require_available(selection=files)

        try:
            return await self.calls.invoke(
                method=method,
                require_execution=require_source_execution,
                start_not_after=deadline,
                scientific_input=scientific_input,
            )
        except AdmissionRejected as cause:
            if cause.refusal.code is AdmissionCode.CLOSED:
                self.sources.require_available(selection=files)

            raise
        except RemoteScienceError as cause:
            if (cause is not self.calls.last_failure) or (self.calls.host.session.original_exit is None):
                raise

            raise ObservedWorkerCrash.from_session(
                self._acknowledged,
                phase=phase,
                owner=self,
                runner=self.calls.host.session,
                evidence=self._evidence(),
                cause=cause,
                reporting=self.reporting,
                diagnostic_secrets=self._secrets,
            ) from cause

    async def retire(self):
        if self._retired:
            return

        failures = FailureCollector(message="SECS Attempt retirement retained failures")

        with failures.capture():
            await self._retire_resources()
            self._retired = True

        with failures.capture():
            if (self.calls is not None) and (self.calls.unreported_failure is not None):
                raise self.calls.unreported_failure

        failures.raise_if_any()

    async def _retire_resources(self):
        failures = FailureCollector(message="SECS Attempt resource retirement failed")

        with failures.capture():
            if self._conversation is not None:
                await self._conversation.retire()

        with failures.capture():
            if self.sources is not None:
                await self.sources.retire()

        with failures.capture():
            if self.calls is not None:
                await self.calls.close(deadline=monotonic() + self.calls.host.reader_retirement_seconds)

        failures.raise_if_any()
