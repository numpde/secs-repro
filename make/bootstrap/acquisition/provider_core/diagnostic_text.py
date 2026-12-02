"""Scrub recognizable credentials at operator text and logging boundaries.

Messages otherwise remain intact. This does not identify every private value;
callers must not deliberately dump request headers, bodies or frame locals.
"""

from provider_core.container_guard import require_container

require_container()

import logging
import re
import builtins
import errno
import os
import traceback
import copy
from typing import LiteralString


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

# Match entire quoted secrets, including escaped quotes, so their suffixes
# cannot escape redaction. Preserve the existing diagnostic field grammar.
# repo-check: allow-module-constant
_SECRET_FIELD = re.compile(
    r"(?i)(\b(?:api[_-]?key|password|token|secret|authorization)\b[\"']?\s*[:=]\s*)"
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&<>]+)"""
)


def redact_credential_fields(text):
    """Redact recognizable credentials; other private request data may remain."""

    return _SECRET_FIELD.sub(r"\1[redacted]", _CREDENTIAL.sub("[redacted]", text))


def without_echoes(text: str, echoes: tuple[str, ...]) -> str:
    """Remove complete overlapping spellings before normalizing diagnostic text.

    SECS7356c354368f2355d3ab5cef00cf48c67cea9c2c,
    src/secs_inference/provider/chat.py::_diagnostic_text merges original
    matches so replacing one spelling cannot expose a larger overlapping echo.
    """

    spans = []

    for echo in echoes:
        start = text.find(echo)

        while start >= 0:
            spans.append((start, start + len(echo)))
            start = text.find(echo, start + 1)

    (parts, end) = ([], 0)

    for (start, stop) in sorted(spans):
        if start >= end:
            parts.extend((text[end:start], "[redacted]"))

        end = max(end, stop)

    parts.append(text[end:])

    # silent-defaults: allow-contract -- Normalize nonprinting characters while preserving the readable redacted structure.
    return " ".join("".join((char if char.isprintable() else " ") for char in "".join(parts)).split())


class CredentialRedactingFormatter(logging.Formatter):
    """Render owned operator context and native facts, then redact and bound.

    Native args, free-form notes and traceback source lines can contain request
    data. Keep their original objects on the LogRecord without emitting them.
    """

    def formatException(self, exc_info):
        if exc_info[1] is None:
            return "[exception unavailable]"
        lines = []
        seen = set()
        remaining = 16384
        omitted = False

        def emit(text):
            nonlocal remaining, omitted
            text = redact_credential_fields(text)
            if len(text) + 1 > remaining:
                if not omitted:
                    lines.append("[diagnostic details omitted]")
                    omitted = True
                return
            lines.append(text)
            remaining -= len(text) + 1

        def append(error, relation=""):
            if (id(error) in seen) or (len(seen) >= 32):
                emit("[exception details omitted]")
                return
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
            elif args and not ((kind in vars(builtins).values()) and isinstance(error, OSError) and type(error.errno) is int):
                summary += ": [unreviewed message withheld]"
            emit(summary)
            trace = BaseException.__traceback__.__get__(error, kind)
            for _ in range(8):
                if trace is None:
                    break
                code = trace.tb_frame.f_code
                filename = redact_credential_fields(code.co_filename)
                function = redact_credential_fields(code.co_name)
                emit(f"  at {filename[:512]}:{trace.tb_lineno} in {function[:256]}")
                if len(filename) > 512 or len(function) > 256:
                    emit("[location text omitted]")
                trace = trace.tb_next
            if trace is not None:
                emit("[traceback locations omitted]")
            state = BaseException.__dict__["__dict__"].__get__(error, kind)
            notes = state.get("__notes__", ())
            for note in notes[:8] if type(notes) in (tuple, list) else ():
                if type(note) is OperatorNote:
                    emit(note)
            cause = BaseException.__cause__.__get__(error, kind)
            context = BaseException.__context__.__get__(error, kind)
            if cause is not None:
                append(cause, "Cause: ")
            elif (not BaseException.__suppress_context__.__get__(error, kind)) and (context is not None):
                append(context, "Context: ")
            if isinstance(error, BaseExceptionGroup):
                for child in error.exceptions[:32]:
                    if len(seen) >= 32:
                        emit("[exception details omitted]")
                        break
                    append(child, "Member: ")

        append(exc_info[1])
        return "\n".join(lines)

    def format(self, record):
        projected = copy.copy(record)
        projected.exc_text = None
        rendered = redact_credential_fields(super().format(projected))
        return rendered if len(rendered) <= 16384 else rendered[:16384] + "\n[diagnostic details omitted]"
