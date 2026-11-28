"""Apply SECS selection policy and prepare its model-specific input grid."""

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from nmr_input.access import SourceAccess
from nmr_input.errors import InputReadError, SpectrumReadError
from nmr_diagnostics import DiagnosticSnapshot, Sensitivity, sensitivity, snapshot
from secs_inference.provider.input_rejection import InputPreparationRejected
from nmr_input.refs import SourceRef
from nmr_input.session import InputSession
from secs_inference.provider.input_operations import (
    FORMULA_COMPOSITION_MISMATCH, QUOTED_FORMULA_UNPARSEABLE, SELECTED_FORMULA_UNPARSEABLE,
)
from secs_inference.provider.formula_notation import normalize_formula_notation
from secs_inference.spectra.secs import prepare_secs_spectrum


@dataclass(frozen=True, slots=True)
class PreparedSpectrum:
    """The verified model input and the processing facts that produced it."""

    representation_id: str
    sources: tuple[SourceRef, ...]
    values: NDArray[np.float32]
    formula: str
    from_fid: bool = False
    magnitude: bool = False


class InputAdapter:
    """Apply formula evidence and SECS suitability policy to an input session."""

    def __init__(self):
        self.inputs = InputSession()

    def prepare(
        self,
        access: SourceAccess,
        attempt_ref: str,
        selection: dict,
    ) -> PreparedSpectrum:
        """Verify one issued representation and prepare exactly that choice."""
        sources = ()
        try:
            required = {"representation_id", "formula", "formula_evidence", "processing", "explanation"}
            if type(selection) is not dict or set(selection) != required:
                missing = required - set(selection) if type(selection) is dict else required
                if "representation_id" in missing:
                    raise InputReadError("Cannot execute this selection: a representation identity is required")
                if "formula" in missing:
                    raise InputReadError("Cannot execute this selection: a molecular formula is required")
                if "formula_evidence" in missing:
                    raise InputReadError("Cannot execute this selection: formula evidence is required")
                if "processing" in missing:
                    raise InputReadError("Cannot execute this selection: an explicit processing choice is required")
                raise InputReadError("Cannot execute this selection: its fields do not match the selection contract")
            for field in ("representation_id", "formula", "processing", "explanation"):
                if type(selection[field]) is not str or not selection[field].strip():
                    with sensitivity(Sensitivity.PUBLIC):
                        raise InputReadError(t"Cannot execute this selection: {field=} must be nonempty text")

            resolved = self.inputs.resolve(access, attempt_ref, selection["representation_id"])
            representation = resolved.representation
            formula = self._verify_formula_evidence(access, attempt_ref, selection["formula"], selection["formula_evidence"])
            sources = tuple(component.source for component in representation.components)
            with sensitivity(Sensitivity.INPUT, independent=True):
                metadata = representation.metadata
                kind = representation.kind
                if kind == "structure":
                    raise InputReadError("Cannot execute the selected structure: SECS requires 1H spectrum data")
                if kind == "peak_table":
                    raise InputReadError("Cannot execute the selected peak table: SECS requires 1H spectrum data")
                if kind == "fid":
                    if selection["processing"] != "auto":
                        raise InputReadError("Cannot execute the selected FID as stored: SECS requires processing")
                dimension = metadata.get("dimension")
                if dimension != 1:
                    raise InputReadError(t"Cannot execute this spectrum with {dimension=}: SECS requires established one-dimensional data")
                nucleus = metadata.get("nucleus")
                if nucleus != "1H":
                    raise InputReadError(t"Cannot execute this spectrum with {nucleus=}: SECS requires 1H spectrum data")
                if kind != "fid" and selection["processing"] != "as_stored":
                    raise InputReadError("Cannot execute the selected processed spectrum: processing must be as_stored")

                decoded = resolved.decode(access.directory, processing=selection["processing"])
                values = prepare_secs_spectrum(decoded.spectrum)
                return PreparedSpectrum(
                    selection["representation_id"],
                    sources,
                    values,
                    formula,
                    decoded.from_fid,
                    decoded.magnitude,
                )
        except (InputReadError, SpectrumReadError) as error:
            raise InputPreparationRejected(snapshot(error), sources=sources) from error

    def _verify_formula_evidence(self, access, attempt_ref, formula, evidence):
        from secs_inference.elucidation import FormulaError, canonical_formula

        try:
            formula = canonical_formula(normalize_formula_notation(formula))
        except FormulaError as error:
            raise InputReadError(SELECTED_FORMULA_UNPARSEABLE) from error
        if (type(evidence) is dict and set(evidence) == {"kind", "quote"}
                and evidence.get("kind") == "job_specification"
                and type(evidence.get("quote")) is str):
            try:
                quoted = canonical_formula(normalize_formula_notation(evidence["quote"]))
            except FormulaError as error:
                raise InputReadError(QUOTED_FORMULA_UNPARSEABLE) from error
            if quoted != formula:
                raise InputReadError(FORMULA_COMPOSITION_MISMATCH)
            return formula
        if (type(evidence) is not dict or set(evidence) != {"kind", "representation_ids"}
                or evidence.get("kind") != "representations"
                or type(evidence.get("representation_ids")) is not list
                or not evidence["representation_ids"]
                or len(evidence["representation_ids"]) > 16
                or any(type(identity) is not str or not identity for identity in evidence["representation_ids"])
                or len(set(evidence["representation_ids"])) != len(evidence["representation_ids"])):
            raise InputReadError("Cannot execute this selection: formula evidence is malformed")
        for identity in evidence["representation_ids"]:
            try:
                resolved = self.inputs.resolve(access, attempt_ref, identity)
            except InputReadError as error:
                raise InputReadError(
                    "Cannot execute this selection: a formula evidence representation is unavailable"
                ) from error
            representation = resolved.representation
            observed = representation.metadata.get("formula")
            if representation.kind != "structure" or observed != formula:
                with sensitivity(Sensitivity.INPUT, independent=True):
                    diagnostic = DiagnosticSnapshot.from_message(
                        t"Cannot execute this selection: formula evidence reports {observed=}, not {formula=}."
                    )
                sources = tuple(component.source for component in representation.components)
                raise InputPreparationRejected(diagnostic, sources=sources)
        return formula
