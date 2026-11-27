"""Bind discovered choices to source bytes within one inspection context."""

from base64 import urlsafe_b64encode
from copy import deepcopy
from dataclasses import dataclass
import hmac
import json
from pathlib import Path
import secrets

from nmr_input.access import ReadSource, ScopeLimitError, SourceAccess
from nmr_input.errors import InputReadError
from nmr_input.formats import (
    DiscoveredRepresentation, decode_representation, discover_representations,
    read_declared_companions,
)
from nmr_input.refs import SourceRef, source_document
from nmr_input.source import DecodedSpectrum


_TOKEN_PREFIX = "nmr-input-v1."
_MAX_INVENTORY_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class ResolvedRepresentation:
    """A discovered choice and the current bytes verified against its sources."""

    representation: DiscoveredRepresentation
    reads: tuple[ReadSource, ...]

    def decode(self, directory: Path, *, processing: str) -> DecodedSpectrum:
        return decode_representation(directory, self.representation, self.reads, processing=processing)


class InputSession:
    """Own discovery identities and reject selections from changed sources."""

    def __init__(self, *, token_key: bytes | None = None):
        self._token_key = token_key if token_key is not None else secrets.token_bytes(32)
        self._context_ref: str | None = None
        self._claims: dict[str, DiscoveredRepresentation] = {}

    def discover(self, access: SourceAccess, context_ref: str, scope: SourceRef) -> dict:
        """Return every recognized representation in the requested source scope."""
        if context_ref != self._context_ref:
            self._context_ref = context_ref
            self._claims.clear()
        with access.scope_reader(scope) as reader:
            read_sources: list[ReadSource] = []
            issues = []
            complete = True
            for entry in reader.entries:
                try:
                    read_sources.append(reader.read(entry.source))
                except InputReadError as error:
                    complete = False
                    issues.append({"source": source_document(entry.source), "reason": str(error)})

            if scope.member is not None and read_sources:
                try:
                    read_sources.extend(read_declared_companions(reader, read_sources[0]))
                except ScopeLimitError as error:
                    complete = False
                    issues.append({"source": source_document(error.source), "reason": str(error)})

        discovered, format_issues = discover_representations(access, read_sources)
        if format_issues:
            complete = False
            issues.extend(format_issues)

        identities = {item.key: self._register(context_ref, item) for item in discovered}
        representations = []
        for item in discovered:
            representations.append({
                "id": identities[item.key],
                "kind": item.kind,
                "sources": [source_document(component.source) for component in item.components],
                "metadata": deepcopy(item.metadata),
                "related_ids": [identities[key] for key in item.related_keys if key in identities],
            })
        result = {"representations": representations, "complete": complete, "issues": issues}
        if len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > _MAX_INVENTORY_BYTES:
            raise InputReadError(
                "Cannot inspect this source: its discovered representation inventory exceeds the "
                f"{_MAX_INVENTORY_BYTES}-byte result limit; inspect an exact member to narrow the scope"
            )
        return result

    def _register(self, context_ref: str, item: DiscoveredRepresentation) -> str:
        document = {
            "context_ref": context_ref,
            "locator": item.locator,
            "kind": item.kind,
            "components": [{"role": component.role, "source": source_document(component.source),
                            "digest": component.digest} for component in item.components],
            "metadata": item.metadata,
        }
        payload = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        identity = _TOKEN_PREFIX + urlsafe_b64encode(
            hmac.digest(self._token_key, payload, "sha256")
        ).decode("ascii").rstrip("=")
        self._claims[identity] = item
        return identity

    def resolve(self, access: SourceAccess, context_ref: str, identity: str) -> ResolvedRepresentation:
        """Resolve only a choice issued here, rechecking every contributing source."""
        if context_ref != self._context_ref or identity not in self._claims:
            raise InputReadError("Cannot execute this selection: the representation identity was not issued for this inspection context")
        representation = self._claims[identity]
        current = []
        for component in representation.components:
            try:
                read = access.read(component.source)
            except InputReadError as error:
                raise InputReadError(
                    "Cannot execute this selection: the representation is unavailable in the current inspection context"
                ) from error
            if read.digest != component.digest:
                raise InputReadError("Cannot execute this selection: the representation source bytes changed after inspection")
            current.append(read)
        return ResolvedRepresentation(representation, tuple(current))
