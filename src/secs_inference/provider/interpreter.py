"""Let the interpreter own source selection, inspection and explained correction.

The shared conversation owns model turns and feedback. Scientific preparation
does not consume model turns; only an expected input rejection requests another.
"""

from pathlib import Path
from dataclasses import asdict
import json
from time import monotonic
from typing import LiteralString

from secs_inference.provider.input_operations import (
    FORMULA_QUOTE_NOT_IN_JOB,
    INPUT_OPERATIONS,
    InterpretationProblem,
    SelectedRepresentation,
    interpreter_tools,
)

from nmr_input.refs import SourceRef
from secs_inference.provider.analysis import ANALYSIS_KIND_REF
from provider_core.conversation import ToolFinished, ToolRejected, ToolReply

from provider_core.interpreter import (
    InterpretationFailed as ModelsExhausted,
    InterpretationInputRejected,
    ModelReportedInterpretationProblem,
    ModelWindowExpired,
)

from nmr_input.errors import InputArgumentsError, InputReadError
from nmr_diagnostics import DiagnosticError, Sensitivity, sensitivity
from nmr_input.operations import PROCESSING_MODES, decode_source
from secs_inference.provider.formula_notation import is_formula_space, normalize_formula_notation


class InterpretationFailed(DiagnosticError, RuntimeError):
    """The conversation produced no usable decision, rather than rejecting input."""

    def __init__(self, phase: LiteralString, reason: LiteralString):
        with sensitivity(Sensitivity.PUBLIC):
            super().__init__(t"Cannot interpret SECS input while {phase}: {reason}.")


class PreparationRejected(ToolRejected):
    """The selected scientific input was safely rejected during preparation."""


class InterpretationProblemReport(DiagnosticError):
    """Retain an unreviewed model report without granting its text a source origin."""

    def __init__(self, explanation):
        with sensitivity(Sensitivity.EXTERNAL, independent=True):
            super().__init__(t"The interpreter reported unusable input: {explanation=}")


class InterpretationSession:
    """Own scientific decisions while the SDK owns one conversation transcript."""

    def __init__(self, settings, specification_text: str, uploads, inspect, *, deadline: float, reporting):
        (self.inspect, self.specification_text, self.deadline) = (inspect, specification_text, deadline)
        self.rejections = []

        prompt_file = Path(__file__).with_name("prompts") / "interpreter.md"

        self._initial_messages = [
            {"role": "system", "content": prompt_file.read_text(encoding="utf-8")},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "analysis_kind_ref": ANALYSIS_KIND_REF,
                        "job_specification": specification_text,
                        "uploads": [
                            asdict(upload)
                            for upload in uploads
                        ],
                    },
                    ensure_ascii=False,
                ),
            },
        ]

        self.conversation = settings.new_interpreter(reporting=reporting)

    async def run(self, prepare):
        async def dispatch(name, arguments, *, not_after):
            try:
                action = _decode_action(name, arguments)

                if isinstance(action, SelectedRepresentation):
                    evidence = action.formula_evidence

                    if evidence.get("kind") == "job_specification":
                        quote = evidence["quote"]

                        if not _contains_formula_quote(self.specification_text, quote):
                            raise InputArgumentsError(FORMULA_QUOTE_NOT_IN_JOB)
            except InputArgumentsError as error:
                raise ToolRejected(error) from error

            if isinstance(action, SourceRef):
                try:
                    if monotonic() >= not_after:
                        raise ModelWindowExpired()

                    facts = await self.inspect(action, not_after)
                except InputReadError as error:
                    raise ToolRejected(error) from error

                return ToolReply(facts)

            if monotonic() >= self.deadline:
                raise InterpretationFailed(
                    "selecting an input representation",
                    "the interpretation deadline elapsed without a usable decision"
                )

            if isinstance(action, InterpretationProblem):
                report = InterpretationProblemReport(action.explanation)

                raise ModelReportedInterpretationProblem(
                    model_summary="The model could not establish an executable spectrum and formula."
                ) from report

            return ToolFinished(await prepare(action))

        try:
            result = await self.conversation.run(
                self._initial_messages,
                interpreter_tools(),
                dispatch,
                not_after=self.deadline
            )

            return result.value
        except (ModelsExhausted, InterpretationInputRejected) as error:
            raise InterpretationFailed(
                "selecting an input representation",
                "the interpreter models produced no usable selection"
            ) from error
        finally:
            self.rejections = [
                {"diagnostic_ref": failure.occurrence}
                for (_, _, failure) in self.conversation.correction_failures
            ]

    async def retire(self):
        await self.conversation.retire()


def _decode_action(name: str, arguments: dict):
    """Admit scientific tool arguments after the conversation owns JSON parsing."""
    operation = next((item for item in INPUT_OPERATIONS if item.name == name), None)

    if operation is None:
        raise InputArgumentsError("The requested tool is not available; choose one of the advertised tools")

    if set(arguments) != set(operation.parameters["required"]):
        operation_name = operation.name
        required_arguments = tuple(operation.parameters["required"])

        with sensitivity(Sensitivity.PUBLIC):
            raise InputArgumentsError(t"The {operation_name} operation requires exactly these arguments: {required_arguments}")

    for field in ("representation_id", "formula", "processing", "explanation"):
        if field in arguments:
            value = arguments[field]
            schema = operation.parameters["properties"][field]

            if type(value) is not str:
                with sensitivity(Sensitivity.PUBLIC):
                    raise InputArgumentsError(t"The {field} field must be text")

            if not (normalize_formula_notation(value) if field == "formula" else value).isprintable():
                with sensitivity(Sensitivity.PUBLIC):
                    raise InputArgumentsError(t"The {field} field contains control characters")

            maximum = schema.get("maxLength", 65536)

            if len(value) > maximum:
                with sensitivity(Sensitivity.PUBLIC):
                    raise InputArgumentsError(t"The {field} field exceeds its {maximum}-character limit")

            if (schema.get("minLength", 0) > 0) and not value.strip():
                with sensitivity(Sensitivity.PUBLIC):
                    raise InputArgumentsError(t"The {field} field must not be empty or whitespace-only")

            try:
                value.encode("utf-8")
            except UnicodeError as error:
                with sensitivity(Sensitivity.PUBLIC):
                    raise InputArgumentsError(t"The {field} field is not valid Unicode") from error

    if name == "report_interpretation_problem":
        return InterpretationProblem(arguments["explanation"])

    if name == "inspect_source":
        return decode_source(arguments["source"])

    if name == "select_representation":
        evidence = arguments["formula_evidence"]

        if type(evidence) is not dict:
            raise InputArgumentsError("The formula_evidence field must be an object")

        kind = evidence.get("kind")

        if kind == "job_specification":
            if set(evidence) != {"kind", "quote"}:
                raise InputArgumentsError("Job formula evidence requires exactly kind and quote")

            quote = evidence["quote"]

            if type(quote) is not str:
                raise InputArgumentsError("The formula_evidence quote must be text")

            if not (0 < len(quote) <= 512):
                raise InputArgumentsError("The formula_evidence quote must contain 1 to 512 characters")

            if not normalize_formula_notation(quote).isprintable():
                raise InputArgumentsError("The formula_evidence quote contains control characters or is empty after normalization")
        elif kind == "representations":
            if set(evidence) != {"kind", "representation_ids"}:
                raise InputArgumentsError("Representation formula evidence requires exactly kind and representation_ids")

            identities = evidence["representation_ids"]

            if type(identities) is not list:
                raise InputArgumentsError("The formula_evidence representation_ids must be a list")

            if not (1 <= len(identities) <= 16):
                raise InputArgumentsError("The formula_evidence representation_ids must contain 1 to 16 entries")

            if any(((type(identity) is not str) or not identity.strip()) for identity in identities):
                raise InputArgumentsError("Each formula_evidence representation identity must be nonempty text")

            if len(set(identities)) != len(identities):
                raise InputArgumentsError("The formula_evidence representation identities must be unique")
        else:
            raise InputArgumentsError("The formula_evidence kind must be job_specification or representations")

        if arguments["processing"] not in PROCESSING_MODES:
            raise InputArgumentsError("The processing field must be as_stored or auto")

        return SelectedRepresentation(**arguments)

    raise AssertionError("No input handler is bound to the advertised operation")


def _contains_formula_quote(specification: str, quote: str) -> bool:
    """Verify literal citation without matching inside a larger contiguous token.

    The interpreter owns choosing the intended formula from prose. Looking past
    spaces here would guess whether words such as "In" are prose or elements.
    """
    offset = 0

    while (index := specification.find(quote, offset)) >= 0:
        start = index
        end = index + len(quote)

        while (start < end) and is_formula_space(specification[start]):
            start += 1

        while (end > start) and is_formula_space(specification[end - 1]):
            end -= 1

        before = specification[start - 1] if start else None
        after = specification[end] if end < len(specification) else None

        if ((before is None) or not before.isalnum()) and ((after is None) or not after.isalnum()):
            return True

        offset = index + 1

    return False
