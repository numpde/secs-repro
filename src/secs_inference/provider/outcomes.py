"""Scientific outcome vocabulary and the retrieval-empty explanation."""

from enum import StrEnum, auto

from provider_core.contribution_errors import ErrorCode
from provider_core.analysis import AnalysisOutcomeUnresolved


class AnalysisOutcome(StrEnum):
    ANALYSED = "analysed"
    CANNOT_ANALYSE = "cannot_analyse"
    NO_STARTING_CANDIDATES = "no_starting_candidates"


NO_STARTING_CANDIDATES_MESSAGE = (
    "No elucidation was produced. Candidate retrieval returned no starting molecules under the configured search. "
    "Graph GA was not run. This does not establish that the formula is invalid "
    "or that no matching structure exists."
)


class FailureCode(ErrorCode):
    INTERPRETATION_FAILED = auto()
    WORK_DEADLINE_EXCEEDED = auto()
    NO_STARTING_CANDIDATES = auto()
    MOCK_RUNNER_FAILED = auto()


def require_execution_report(value: object) -> tuple[AnalysisOutcome, dict]:
    """Accept scientific outcome facts only when retrieval and search agree."""

    if (
        (type(value) is not dict) or
        (type(value.get("outcome")) is not str) or
        (value["outcome"] not in (AnalysisOutcome.ANALYSED, AnalysisOutcome.NO_STARTING_CANDIDATES))
    ):
        raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific work: the worker returned an unrecognized operation outcome")

    analysis = value.get("analysis")

    if (
        (type(analysis) is not dict) or
        (type(analysis.get("candidates")) is not list) or
        any(
            (type(analysis.get(field)) is not dict)
            for field in ("retrieval", "search", "preparation", "inference")
        )
    ):
        raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific work: the worker returned an incomplete analysis")

    outcome = AnalysisOutcome(value["outcome"])
    starting_candidates = analysis["retrieval"].get("starting_candidates")
    search = analysis["search"].get("outcome")

    if (
        (outcome is AnalysisOutcome.NO_STARTING_CANDIDATES) and
        (
            (search != AnalysisOutcome.NO_STARTING_CANDIDATES) or
            (analysis["candidates"]) or
            (type(starting_candidates) is not int) or
            (starting_candidates != 0)
        )
    ):
        raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific work: the worker returned inconsistent candidate evidence")

    if (
        (outcome is AnalysisOutcome.ANALYSED) and
        (
            (search != "optimized") or
            (not analysis["candidates"]) or
            (type(starting_candidates) is not int) or
            (starting_candidates <= 0)
        )
    ):
        raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific work: the worker returned inconsistent search evidence")

    if any(
        (
            (type(candidate) is not dict) or
            (type(candidate.get("smiles")) is not str) or
            (type(candidate.get("score")) is not str)
        )
        for candidate in analysis["candidates"]
    ):
        raise AnalysisOutcomeUnresolved("Cannot confirm SECS scientific work: the worker returned invalid candidate evidence")

    return (outcome, analysis)
