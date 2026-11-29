"""Keep deployment constraints readable through the shared diagnostic boundary."""

from string.templatelib import Template
from typing import LiteralString

from nmr_diagnostics import DiagnosticError, Sensitivity, sensitivity


class ConfigurationError(DiagnosticError, ValueError):
    """Capture configuration labels for operators, without granting Job INPUT."""

    def __init__(self, message: Template | LiteralString):
        with sensitivity(Sensitivity.OPERATOR, independent=True):
            super().__init__(message)
