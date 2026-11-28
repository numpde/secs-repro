"""Retain source-owned preparation failures without importing scientific readers."""

from dataclasses import dataclass

from nmr_diagnostics import DiagnosticSnapshot
from nmr_input.refs import SourceRef


@dataclass(frozen=True, slots=True)
class PreparationRejection:
    sources: tuple[SourceRef, ...]
    diagnostic: DiagnosticSnapshot


class InputPreparationRejected(Exception):
    """Stop preparation while retaining its original captured failure."""

    def __init__(self, diagnostic: DiagnosticSnapshot, *, sources=()):
        self.rejection = PreparationRejection(tuple(sources), diagnostic)
        super().__init__("The selected input could not be prepared; its diagnostic is retained")
