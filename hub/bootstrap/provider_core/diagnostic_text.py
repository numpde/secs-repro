"""Scrub recognizable credentials at operator text and logging boundaries.

Messages otherwise remain intact. This does not identify every private value;
callers must not deliberately dump request headers, bodies or frame locals.
"""

import logging
import re
import builtins
import errno
import os
import copy
import heapq
import sys
from collections.abc import Iterable, Iterator, Mapping
from typing import LiteralString


# repo-check: allow-module-constant
from provider_core.policy_defaults import policy_default

DEFAULT_LOG_LEVEL = policy_default("logging", "level")


class OperatorNote(str):
    """Reviewed operator context, distinct from arbitrary native error text.

    The proxy's dependency-free bootstrap uses the same formatter. This marks
    code-owned context for that sink; it is not a sensitive-value container.
    """

    def __new__(cls, text: LiteralString):
        return str.__new__(cls, text)


# Redaction recognizes only this reviewed credential grammar.
# repo-check: allow-module-constant
_CREDENTIAL = re.compile(r"(?i)\b(?:Bearer|Basic)\s+[^\s\"'<>;,]+|\bsk-[A-Za-z0-9_.-]+")

# A truncated quoted value is private through the end of the input, even
# when the last character is the start of an escape.
# repo-check: allow-module-constant
_SECRET_FIELD = re.compile(
    r"(?i)(\b(?:api[_-]?key|password|token|secret|authorization)\b[\"']?\s*[:=]\s*)"
    r"""(?s:"(?:\\.|[^"\\])*(?:"|\\?\Z)|'(?:\\.|[^'\\])*(?:'|\\?\Z)|[^\s,;&<>]+)"""
)


def _occurrences(*, text: str, spelling: str) -> Iterator[tuple[int, int]]:
    """Include overlapping occurrences of the same spelling."""

    start = text.find(spelling)

    while start >= 0:
        yield (start, start + len(spelling))
        start = text.find(spelling, start + 1)


def _redact_matches(text: str, spellings: Iterable[str], *patterns: Iterable[tuple[int, int]]) -> str:
    """Merge matches on the original text so no replacement exposes another secret.

    Adapted from SECS 7356c354368f2355d3ab5cef00cf48c67cea9c2c,
    src/secs_inference/provider/chat.py::_diagnostic_text. Stream each sorted
    input to avoid retaining all overlapping matches in a large response.
    """
    literals = (_occurrences(text=text, spelling=spelling) for spelling in spellings if spelling)
    (parts, end) = ([], 0)

    for (start, stop) in heapq.merge(*patterns, *literals):
        if (not parts) or (start > end):
            parts.extend((text[end:start], "[redacted]"))

        end = max(end, stop)

    parts.append(text[end:])

    return "".join(parts)


def redact_credential_fields(text: str, *, spellings: Iterable[str] = ()) -> str:
    """Redact known spellings and recognizable credentials before clipping."""

    credentials = (match.span() for match in _CREDENTIAL.finditer(text))
    field_values = ((match.end(1), match.end()) for match in _SECRET_FIELD.finditer(text))

    return _redact_matches(text, spellings, credentials, field_values)


def without_echoes(text: str, echoes: tuple[str, ...]) -> str:
    """Remove request echoes before normalizing diagnostic text."""
    protected = _redact_matches(text, set(echoes))

    # silent-defaults: allow-contract -- Normalize nonprinting characters while preserving the readable redacted structure.
    return " ".join("".join((char if char.isprintable() else " ") for char in protected).split())


class CredentialRedactingFormatter(logging.Formatter):
    """Render owned operator context and native facts, then redact and bound.

    Native args, free-form notes and traceback source lines can contain request
    data. Keep their original objects on the LogRecord without emitting them.
    This fixed bootstrap policy is independent of DiagnosticSettings: ordinary
    exc_info has no operation-bound disclosure authority. Rich diagnostic text
    requires an explicit operation snapshot and the runtime operator projection.
    """

    def formatException(self, exc_info):
        if exc_info[1] is None:
            return "[exception unavailable]"

        lines = []
        seen = set()

        def emit(text, budget):
            (remaining, omitted) = budget
            text = redact_credential_fields(text)

            if (len(text) + 1) > remaining:
                if not omitted:
                    lines.append("[diagnostic details omitted]")

                return (remaining, True)

            lines.append(text)

            return (remaining - len(text) - 1, omitted)

        def append(error, budget, relation=""):
            if (id(error) in seen) or (len(seen) >= 32):
                return emit("[exception details omitted]", budget)

            seen.add(id(error))
            kind = type(error)

            # Unknown exception properties must not execute while reporting.
            args = BaseException.args.__get__(error, kind)

            summary = relation + kind.__name__

            if (kind in vars(builtins).values()) and isinstance(error, OSError):
                code = error.errno

                if (type(code) is int) and (code in errno.errorcode):
                    summary += f": [Errno {code}] {os.strerror(code)}"

            if (len(args) == 1) and (type(args[0]) is OperatorNote):
                owned = redact_credential_fields(args[0])
                summary += ": " + owned[:2048]

                if len(owned) > 2048:
                    summary += " [message text omitted]"
            elif (
                (args) and
                (
                    not ((kind in vars(builtins).values()) and isinstance(error, OSError) and (type(error.errno) is int))
                )
            ):
                summary += ": [unreviewed message withheld]"

            budget = emit(summary, budget)
            trace = BaseException.__traceback__.__get__(error, kind)

            for _ in range(8):
                if trace is None:
                    break

                code = trace.tb_frame.f_code
                filename = redact_credential_fields(code.co_filename)
                function = redact_credential_fields(code.co_name)

                budget = emit(f"  at {filename[:512]}:{trace.tb_lineno} in {function[:256]}", budget)

                if (len(filename) > 512) or (len(function) > 256):
                    budget = emit("[location text omitted]", budget)

                trace = trace.tb_next

            if trace is not None:
                budget = emit("[traceback locations omitted]", budget)

            state = BaseException.__dict__["__dict__"].__get__(error, kind)
            notes = state.get("__notes__", ())

            for note in notes[:8] if type(notes) in (tuple, list) else ():
                if type(note) is OperatorNote:
                    budget = emit(note, budget)

            cause = BaseException.__cause__.__get__(error, kind)
            context = BaseException.__context__.__get__(error, kind)

            if cause is not None:
                budget = append(cause, budget, "Cause: ")
            elif (not BaseException.__suppress_context__.__get__(error, kind)) and (context is not None):
                budget = append(context, budget, "Context: ")

            if isinstance(error, BaseExceptionGroup):
                for child in error.exceptions[:32]:
                    if len(seen) >= 32:
                        budget = emit("[exception details omitted]", budget)

                        break

                    budget = append(child, budget, "Member: ")

            return budget

        append(exc_info[1], (16384, False))

        return "\n".join(lines)

    def format(self, record):
        projected = copy.copy(record)
        projected.exc_text = None
        rendered = redact_credential_fields(super().format(projected))

        return rendered if len(rendered) <= 16384 else rendered[:16384] + ("\n"
            "[diagnostic details omitted]")


def require_logging_namespaces(namespaces):
    """Freeze dotted logger thresholds without loading runtime dependencies.

    Logger names may contain punctuation, including dependency-owned hyphens;
    dots delimit nonempty segments. Whitespace and nonprinting names cannot
    identify a configured namespace. The reserved root uses logging.level.
    """

    if isinstance(namespaces, Mapping):
        namespaces = namespaces.items()

    configured_namespaces = {}
    allowed_logging_levels = logging.getLevelNamesMapping()

    for (namespace, namespace_level) in namespaces:
        if not isinstance(namespace, str):
            raise TypeError("Cannot configure a logging namespace with a non-string name.")

        if (
            (namespace == "root") or
            any(
                (not segment)
                for segment in namespace.split(".")
            ) or
            any(
                (character.isspace() or not character.isprintable())
                for character in namespace
            )
        ):
            raise ValueError(
                f"Cannot configure logging threshold for {namespace=!r}; "
                f"use nonempty dotted names without whitespace; logging.level controls the reserved root logger."
            )

        if not isinstance(namespace_level, str):
            raise TypeError(f"Cannot configure logging threshold for {namespace=!r} with a non-string level.")

        if namespace_level not in allowed_logging_levels:
            raise ValueError(
                f"Cannot configure logging threshold for {namespace=!r} with {namespace_level=!r}; "
                f"choose one of {tuple(allowed_logging_levels)=}."
            )

        if namespace in configured_namespaces:
            raise ValueError(f"Cannot configure logging threshold for {namespace=!r} more than once.")

        configured_namespaces[namespace] = namespace_level

    return tuple(configured_namespaces.items())


def namespace_logging_threshold(
    name: str,
    default_threshold: int,
    namespace_thresholds: tuple[tuple[str, int], ...],
) -> int:
    """Select the longest dotted namespace without depending on input order."""
    threshold = default_threshold
    matched_length = -1

    for (namespace, namespace_threshold) in namespace_thresholds:
        if (len(namespace) > matched_length) and ((name == namespace) or name.startswith(namespace + ".")):
            threshold = namespace_threshold
            matched_length = len(namespace)

    return threshold


class _NamespaceLoggingHandler(logging.StreamHandler):
    """Own the process thresholds and restore only the logger levels we set."""

    def __init__(self):
        super().__init__(sys.stderr)
        self.namespace_thresholds = ()
        self.previous_levels = ()
        self.default_threshold = logging.NOTSET

    def configure_namespaces(self, namespaces):
        self.default_threshold = logging.getLogger().level

        thresholds = []
        previous_levels = []

        for (namespace, namespace_level) in namespaces:
            namespace_logger = logging.getLogger(namespace)
            previous_level = namespace_logger.level
            threshold = logging.getLevelNamesMapping()[namespace_level]

            # NOTSET normally inherits an ancestor's level. Here it explicitly
            # requests every enabled severity; the handler still owns the floor.
            namespace_logger.setLevel(max(1, threshold))

            thresholds.append((namespace, threshold))
            previous_levels.append((namespace_logger, previous_level, namespace_logger.level))

        self.namespace_thresholds = tuple(sorted(thresholds, key=lambda entry: len(entry[0]), reverse=True))
        self.previous_levels = tuple(previous_levels)

    def filter(self, record):
        threshold = namespace_logging_threshold(record.name, self.default_threshold, self.namespace_thresholds)

        return (record.levelno >= threshold) and super().filter(record)

    def close(self):
        for (namespace_logger, previous_level, configured_level) in self.previous_levels:
            if namespace_logger.level == configured_level:
                namespace_logger.setLevel(previous_level)

        self.previous_levels = ()

        super().close()


def configure_logging(level, *, namespaces=()):
    """Apply severity and credential scrubbing without loading the SDK runtime.

    The acquisition proxy uses this before provider-core and its dependencies
    are installed. Keep this logging boundary dependent on the standard library.
    All Attempts in a process share the root logger. Calling this again replaces
    its handlers and changes the log level for work that is already running.
    Set it up at process startup, rather than when each Attempt starts.
    A worker running one analysis at a time can reconfigure between analyses.

    Named thresholds apply to their dotted namespace and descendants; the
    longest match wins. Explicit dependency logger levels can still suppress
    records before they reach this handler, except for the named loggers we
    configure. Dependency handlers and propagation settings remain their own.
    The handler floor prevents a dependency's DEBUG level from bypassing this
    process policy. Replacing the handler removes its namespace overrides,
    while preserving logger-level changes made by another owner afterward.
    """
    configured_namespaces = require_logging_namespaces(namespaces)
    handler = _NamespaceLoggingHandler()

    # Let the standard handler validate the root level before replacing any
    # current process configuration. The handler's actual floor is per record.
    handler.setLevel(level)

    default_threshold = handler.level

    handler.setLevel(logging.NOTSET)
    handler.setFormatter(CredentialRedactingFormatter("%(asctime)s %(levelname)s %(name)s pid=%(process)d %(message)s"))
    logging.basicConfig(level=default_threshold, handlers=[handler], force=True)
    handler.configure_namespaces(configured_namespaces)
