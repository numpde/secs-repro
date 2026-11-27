"""Reader-owned inability to decode a selected scientific representation."""


class SpectrumReadError(ValueError):
    """An expected reading rejection, not a claim that the chemistry is invalid."""


class InputReadError(ValueError):
    """The requested source cannot be read; its safe reason may guide correction."""


class InputArgumentsError(ValueError):
    """A scientific input operation has unusable arguments; its reason is safe to report."""
