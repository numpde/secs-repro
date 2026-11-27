"""Source identities shared by discovery and its consumers."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SourceRef:
    """An opaque source identifier and an optional exact ZIP member name."""

    upload_ref: str
    member: str | None = None


def source_document(source: SourceRef) -> dict:
    """Serialize the sole source identity shared by discovery and claims."""
    return {"upload_ref": source.upload_ref, "member": source.member}
