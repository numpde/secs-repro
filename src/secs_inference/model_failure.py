"""Owned facts about the model call, independent of inference dependencies."""

from nmr_diagnostics import DiagnosticError, Sensitivity, sensitivity


class ModelExecutionFailed(DiagnosticError, RuntimeError):
    """The named model forward or device completion raised."""

    def __init__(self, modality, stage):
        if modality not in ("h_nmr", "smiles") or stage not in ("forward", "completion"):
            raise ValueError("Model execution failure requires a known modality and stage")
        self.modality, self.stage = modality, stage
        with sensitivity(Sensitivity.OPERATOR, independent=True):
            super().__init__(t"The model did not return a result with {modality=} and {stage=}")
