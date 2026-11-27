"""Shared scientific discovery and selection fields for consumer tool contracts."""

from dataclasses import dataclass

from nmr_input.errors import InputArgumentsError
from nmr_input.refs import SourceRef


@dataclass(frozen=True, slots=True)
class InputOperation:
    name: str
    description: str
    parameters: dict


TEXT = {"type": "string", "minLength": 1}
SOURCE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"upload_ref": TEXT, "member": {"type": ["string", "null"]}},
    "required": ["upload_ref", "member"],
}
PROCESSING_MODES = ("as_stored", "auto")
SELECTION_PROPERTIES = {
    "representation_id": TEXT,
    "processing": {"type": "string", "enum": list(PROCESSING_MODES)},
}

INSPECT_SOURCE = InputOperation(
    "inspect_source",
    "Discover every recognized representation in a source or exact ZIP-member scope. "
    "The result preserves source identities, relationships, scientific metadata and partial-discovery issues.",
    {"type": "object", "additionalProperties": False,
     "properties": {"source": SOURCE_SCHEMA}, "required": ["source"]},
)

def decode_source(source: object) -> SourceRef:
    """Admit an exact source identity that the worker can receive as UTF-8."""
    if type(source) is not dict or set(source) != {"upload_ref", "member"}:
        raise InputArgumentsError("Source does not identify an Upload or ZIP member")
    if type(source["upload_ref"]) is not str or type(source["member"]) not in {str, type(None)}:
        raise InputArgumentsError("Source references must be text")
    try:
        for value in source.values():
            if value is not None:
                value.encode("utf-8")
    except UnicodeError as error:
        raise InputArgumentsError("Source references are not valid Unicode") from error
    return SourceRef(**source)
