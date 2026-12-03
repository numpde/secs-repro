"""Bind scientific inspection sources to SDK-owned transport and model views."""

from nmr_input.inspection import InspectionIssue, Inventory
from nmr_diagnostics import DiagnosticError
from provider_core.model_feedback import UploadDiagnostic, UploadFeedback
from provider_core.payload import JsonDataclassCodec

from secs_inference.provider.input_rejection import PreparationRejection


INVENTORY_CODEC = JsonDataclassCodec.for_type(Inventory)


def _feedback_owner(*, job_ref, uploads, secrets, reporting):
    return UploadFeedback(
        job_ref=job_ref,
        uploads=uploads,
        maximum_bytes=256 * 1024,
        secrets=secrets,
        reporting=reporting
    )


def inspection_feedback(inventory, *, source, job_ref, uploads, secrets, reporting):
    sources = tuple(
        component.upload_ref
        for representation in inventory.representations
        for component in representation.sources
    )

    sources += tuple(issue.source.upload_ref for issue in inventory.issues)

    if any((upload_ref != source.upload_ref) for upload_ref in sources):
        raise DiagnosticError("Cannot admit inspection feedback: a representation or issue names an Upload outside the requested inspection")

    diagnostics = tuple(UploadDiagnostic(issue.source.upload_ref, issue.diagnostic) for issue in inventory.issues)

    return _feedback_owner(job_ref=job_ref, uploads=uploads, secrets=secrets, reporting=reporting).encode(
        codec=INVENTORY_CODEC,
        value=inventory,
        sources=sources,
        diagnostics=diagnostics,
    )


def inspection_rejection(issue, *, source, job_ref, uploads, secrets, reporting):
    if issue.source != source:
        raise ValueError("Cannot admit the rejected inspection: its source differs from the source requested for this worker call")

    return _feedback_owner(job_ref=job_ref, uploads=uploads, secrets=secrets, reporting=reporting).reject(
        upload_ref=source.upload_ref,
        diagnostic=issue.diagnostic,
    )


def preparation_rejection(rejection: PreparationRejection, *, job_ref, uploads, secrets, reporting):
    owner = _feedback_owner(job_ref=job_ref, uploads=uploads, secrets=secrets, reporting=reporting)

    if not rejection.sources:
        from provider_core.conversation import ToolRejected

        return ToolRejected(rejection.diagnostic)

    upload_refs = {source.upload_ref for source in rejection.sources}

    if len(upload_refs) != 1:
        raise ValueError("Cannot admit the preparation rejection: its selected representation spans multiple Uploads")

    return owner.reject(
        upload_ref=next(iter(upload_refs)),
        diagnostic=rejection.diagnostic,
    )
