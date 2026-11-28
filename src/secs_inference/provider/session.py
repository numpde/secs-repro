"""Bind one admitted Attempt to scientific preparation, search and source lifetime."""

from dataclasses import asdict
import json
from time import monotonic

from provider_core.analysis import AnalysisFailure, AnalysisOutcomeUnresolved, AnalysisSuccess, ObservedWorkerCrash, PreparedAnalysis
from provider_core.diagnostics import describe_core_failure, failure_evidence
from provider_core.execution import ConditionRecoveryExpired, ObservationGapExpired
from provider_core.interpreter import ModelWindowExpired
from provider_core.attempt_record import ProtectedEvidence
from provider_core.payload import EncodedPayload

from secs_inference.provider.input_operations import SelectedRepresentation
from secs_inference.provider.interpreter import InterpretationFailed, InterpretationProblemReport, InterpretationSession, PreparationRejected
from secs_inference.provider.outcomes import AnalysisOutcome, FailureCode, NO_STARTING_CANDIDATES_MESSAGE
from nmr_input.errors import InputReadError
from secs_inference.provider.worker import NativeWorkerExited, WorkerDeadlineBeforeDispatch
from secs_inference.provider.worker_protocol import ScientificWorkerFailed, WorkerError, scientific_worker_failure
from secs_inference.provider.sources import SourceDeadlineBeforeDispatch
from secs_inference.provider.result_codec import ResultCodec


RESULT_SCHEMA_ID = "secs.elucidation.result.v1"


def _document(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def _diagnostic_details(error, text, diagnostic_window):
    if type(error) is InterpretationProblemReport:
        return {"explanation": str(error)}
    return describe_core_failure(error, text, diagnostic_window)


class SecsSession:
    """Borrow the resident worker; release sources only after this work settles.

    The controller owns START, phase observation, entry and terminal handoff.
    This session owns the scientific choice and its single-use prepared handle.
    Healthy completed searches leave the resident worker available for reuse.
    """

    def __init__(self, *, worker, sources, interpreter_settings, work_seconds, interpretation_seconds,
                 startup_seconds, mock_index=False):
        self.worker, self.sources, self.interpreter_settings = worker, sources, interpreter_settings
        self.work_seconds, self.interpretation_seconds = work_seconds, interpretation_seconds
        self.startup_seconds = startup_seconds
        self._secrets, self._diagnostic = interpreter_settings.diagnostic_secrets, None
        self._mock_index = mock_index
        self._acknowledged = self._conversation = self._prepared = None
        self._handle = self._deadline = None
        self._choices = []
        self._quiescent = True
        self._retired = False

    def _evidence(self):
        reports = [] if self._conversation is None else [
            failure_evidence(error, secrets=self._secrets, describe_owner=_diagnostic_details)
            for _, error in self._conversation.conversation.failures
            if isinstance(error.__cause__, InterpretationProblemReport)
        ]
        return ProtectedEvidence("secs.analysis.evidence.v1", _document({
            "input_choices": self._choices,
            "interpretation_rejections": [] if self._conversation is None else self._conversation.rejections,
            "interpretation_reports": reports,
            "acquired_uploads": self.sources.evidence(),
            "failure": self._diagnostic,
        }))

    def _failure(self, code, message, cause=None):
        if cause is not None:
            self._diagnostic = failure_evidence(cause, secrets=self._secrets, describe_owner=_diagnostic_details)
        if self._mock_index:
            prefix = "MOCK INDEX: the starting index contains eight demonstration molecules, not the full candidate set. "
            available = 1024 - len(prefix)
            if len(message) > available:
                message = message[:available - 3] + "..."
            message = prefix + message
        return AnalysisFailure(code=code, message=message, evidence=self._evidence())

    def _worker_crash(self, failure, phase):
        self._diagnostic = failure_evidence(failure, secrets=self._secrets)
        return ObservedWorkerCrash.from_session(
            self._acknowledged, phase=phase, owner=self, runner=failure.runner,
            evidence=self._evidence(), cause=failure,
        )

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if self._acknowledged is not None or self._retired:
            raise RuntimeError("Cannot prepare SECS input: this session was already used or retired")
        self._acknowledged = acknowledged
        try:
            return await self._prepare(instructions, report_condition.require_execution)
        except NativeWorkerExited as cause:
            raise self._worker_crash(cause, "preparing") from cause
        except WorkerError as cause:
            if isinstance(cause, ScientificWorkerFailed):
                raise
            raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific preparation outcome") from cause
        except WorkerDeadlineBeforeDispatch as cause:
            return self._failure(FailureCode.WORK_DEADLINE_EXCEEDED, "The scientific request deadline elapsed before the worker request was sent.", cause)
        except (ConditionRecoveryExpired, ObservationGapExpired):
            raise

    async def _prepare(self, instructions, require_execution):
        self._quiescent = False
        require_execution()
        try:
            await self.worker.check_ready(deadline=monotonic() + self.startup_seconds,
                                          require_execution=require_execution)
        except (ConditionRecoveryExpired, ObservationGapExpired):
            raise
        except TimeoutError as cause:
            raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific worker readiness") from cause
        self._quiescent = True
        require_execution()
        self._deadline = monotonic() + self.work_seconds
        await self.sources.open(deadline=self._deadline, retire_readers=self._retire_readers)
        interpretation_deadline = min(self._deadline, monotonic() + self.interpretation_seconds)
        self._conversation = InterpretationSession(
            self.interpreter_settings, instructions.specification_text, self.sources.members,
            lambda source, deadline: self._inspect(source, deadline, require_execution),
            deadline=interpretation_deadline,
        )
        return await self._prepare_choice(require_execution)

    async def _inspect(self, source, deadline, require_execution):
        try:
            await self.sources.acquire(source.upload_ref, deadline=deadline)
        except SourceDeadlineBeforeDispatch as cause:
            raise ModelWindowExpired() from cause
        try:
            response = await self._request({"operation": "inspect", "source": asdict(source)},
                                           deadline, require_execution=require_execution)
        except WorkerDeadlineBeforeDispatch as cause:
            raise ModelWindowExpired() from cause
        from provider_core.conversation import ToolRejected
        from provider_core.model_feedback import ModelFeedbackBudgetExceeded
        from secs_inference.provider.input_observation import INVENTORY_CODEC, REJECTION_CODEC, inspection_feedback, inspection_rejection

        if response["outcome"] == "input_rejected":
            issue = REJECTION_CODEC.decode(response["rejection"].encode("utf-8"))
            raise inspection_rejection(issue, source=source, job_ref=self.sources.job_ref,
                                       uploads=self.sources.membership, secrets=self._secrets)
        inventory = INVENTORY_CODEC.decode(response["facts"].encode("utf-8"))
        try:
            return inspection_feedback(inventory, job_ref=self.sources.job_ref,
                                       uploads=self.sources.membership, secrets=self._secrets)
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
                if monotonic() >= self._conversation.deadline:
                    raise InterpretationFailed("selecting an input representation", "the interpretation deadline elapsed without a usable decision")
                raise rejection from change
            response = await self._request({"operation": "prepare", "selection": choice}, self._deadline,
                                           require_execution=require_execution)
            if response["outcome"] == "input_rejected":
                from secs_inference.provider.input_observation import PREPARATION_CODEC, preparation_rejection
                from nmr_input.refs import source_document

                rejected = PREPARATION_CODEC.decode(response["rejection"].encode("utf-8"))
                rejection = preparation_rejection(rejected, job_ref=self.sources.job_ref,
                                                  uploads=self.sources.membership, secrets=self._secrets)
                choice["reading_error"] = {"diagnostic_ref": rejected.diagnostic.occurrence,
                                           "sources": [source_document(source) for source in rejected.sources]}
                if monotonic() >= self._conversation.deadline:
                    raise InterpretationFailed("selecting an input representation", "the interpretation deadline elapsed without a usable decision")
                raise rejection
            self._handle = response["prepared_handle"]
            self._quiescent = False
            self._prepared = PreparedAnalysis(ProtectedEvidence("secs.prepared.input.v1", _document({
                "execution_attempt_ref": self._acknowledged.admission.execution_attempt_ref,
                "selection": choice, "acquired_uploads": self.sources.evidence(),
            })))
            return self._prepared

        return await self._conversation.run(prepare)

    async def execute(self, prepared, *, report_condition):
        if prepared is not self._prepared or prepared is None or self._retired:
            raise RuntimeError("Cannot execute SECS analysis: this session owns no matching unconsumed prepared input")
        self._prepared = None
        handle, self._handle = self._handle, None
        try:
            response = await self._request({"operation": "execute", "prepared_handle": handle}, self._deadline,
                                           require_execution=report_condition.require_execution)
        except NativeWorkerExited as cause:
            raise self._worker_crash(cause, "running") from cause
        except WorkerError as cause:
            if isinstance(cause, ScientificWorkerFailed):
                raise
            raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific execution outcome") from cause
        except WorkerDeadlineBeforeDispatch as cause:
            return self._failure(FailureCode.WORK_DEADLINE_EXCEEDED, "The scientific request deadline elapsed before the worker request was sent.", cause)
        self._choices[-1]["used"] = True
        if response["outcome"] == AnalysisOutcome.NO_STARTING_CANDIDATES:
            return self._failure(FailureCode.NO_STARTING_CANDIDATES, NO_STARTING_CANDIDATES_MESSAGE)
        report = {"schema_id": RESULT_SCHEMA_ID, "outcome": response["outcome"],
                  "input_choices": self._choices,
                  "interpretation_rejections": self._conversation.rejections,
                  "acquired_uploads": self.sources.evidence(), "analysis": response["analysis"]}
        if self._mock_index:
            report["mock_index"] = {"description": "Eight starting molecules; this is not a full scientific search."}
        return AnalysisSuccess(result=EncodedPayload(codec=ResultCodec(RESULT_SCHEMA_ID), value=report), evidence=self._evidence())

    async def _request(self, request, deadline, *, require_execution=None):
        command = request | {"attempt_ref": self._acknowledged.admission.execution_attempt_ref}
        if request["operation"] != "execute":
            command |= self.sources.worker_inputs()
        was_quiescent = self._quiescent
        self._quiescent = False
        try:
            response = await self.worker.request(command, deadline=deadline, require_execution=require_execution)
        except WorkerDeadlineBeforeDispatch:
            self._quiescent = was_quiescent
            raise
        except (ConditionRecoveryExpired, ObservationGapExpired):
            raise
        except TimeoutError as cause:
            raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific worker request outcome") from cause
        if response.get("outcome") == "failed":
            raise scientific_worker_failure(response)
        expected = {"inspect": {"inspected", "input_rejected"},
                    "prepare": {"prepared", "input_rejected"},
                    "execute": {AnalysisOutcome.ANALYSED, AnalysisOutcome.NO_STARTING_CANDIDATES}}
        if type(response.get("outcome")) is not str or response["outcome"] not in expected[request["operation"]]:
            raise WorkerError("Cannot confirm SECS scientific work: the worker returned an unrecognized operation outcome")
        if request["operation"] == "execute":
            analysis = response.get("analysis")
            if (type(analysis) is not dict or type(analysis.get("candidates")) is not list
                    or any(type(analysis.get(field)) is not dict
                           for field in ("retrieval", "search", "preparation", "inference"))):
                raise WorkerError("Cannot confirm SECS scientific work: the worker returned an incomplete analysis")
            search = analysis["search"].get("outcome")
            if (response["outcome"] == AnalysisOutcome.NO_STARTING_CANDIDATES
                    and (search != AnalysisOutcome.NO_STARTING_CANDIDATES or analysis["candidates"]
                         or type(analysis["retrieval"].get("starting_candidates")) is not int
                         or analysis["retrieval"]["starting_candidates"] != 0)):
                raise WorkerError("Cannot confirm SECS scientific work: the worker returned inconsistent candidate evidence")
            if (response["outcome"] == AnalysisOutcome.ANALYSED
                    and (search != "optimized" or not analysis["candidates"]
                         or type(analysis["retrieval"].get("starting_candidates")) is not int
                         or analysis["retrieval"]["starting_candidates"] <= 0)):
                raise WorkerError("Cannot confirm SECS scientific work: the worker returned inconsistent search evidence")
            if any(type(candidate) is not dict or type(candidate.get("smiles")) is not str
                   or type(candidate.get("score")) is not str for candidate in analysis["candidates"]):
                raise WorkerError("Cannot confirm SECS scientific work: the worker returned invalid candidate evidence")
        if response["outcome"] == "prepared":
            if type(response.get("prepared_handle")) is not int or response["prepared_handle"] <= 0:
                raise WorkerError("Cannot confirm SECS input preparation: the worker returned no valid prepared handle")
        else:
            self._quiescent = True
        return response

    async def _retire_readers(self):
        if not self._quiescent:
            try:
                await self.worker.stop()
            finally:
                if self.worker.stopped:
                    self._quiescent = True

    async def retire(self):
        if self._retired:
            return
        failures = []
        cleanup_failed = False
        try:
            await self._retire_readers()
        except (Exception, BaseExceptionGroup) as cause:
            cleanup_failed = not self._quiescent
            failures.append(cause)
        try:
            if self._conversation is not None:
                await self._conversation.retire()
        except (Exception, BaseExceptionGroup) as cause:
            cleanup_failed = True
            failures.append(cause)
        try:
            await self.sources.retire()
        except (Exception, BaseExceptionGroup) as cause:
            cleanup_failed = True
            failures.append(cause)
        self._retired = not cleanup_failed
        if failures:
            raise BaseExceptionGroup("SECS Attempt retirement retained failures", failures)
