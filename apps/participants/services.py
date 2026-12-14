from django.db import transaction
from django.db.models import Q
from field_audit.auditors import audit_dispatcher
from field_audit.field_audit import request as audit_request
from field_audit.global_context import is_audit_enabled
from field_audit.models import AuditEvent

from apps.experiments.models import Participant
from apps.trace.models import CustomActionRequest, Trace

PARTICIPANT_AUDIT_CLASS_PATH = f"{Participant.__module__}.{Participant.__qualname__}"


@transaction.atomic
def delete_participant(participant: Participant) -> None:
    """Delete a participant and clear their personal data from the traces that outlive them."""
    traces = Trace.objects.filter(
        Q(participant=participant) | Q(session__participant=participant), team_id=participant.team_id
    )
    CustomActionRequest.objects.filter(trace__in=traces).update(request_body="", response_body="", error="")
    traces.update(participant_data={}, participant_data_diff=[], session_state={}, error="")
    _audit_deletion(participant)
    participant.delete()


def _audit_deletion(participant: Participant) -> None:
    # Participant is not an audited model, so the event is written here. The delta holds no personal data.
    if not is_audit_enabled():
        return
    AuditEvent.objects.create(
        object_class_path=PARTICIPANT_AUDIT_CLASS_PATH,
        object_pk=participant.pk,
        change_context=audit_dispatcher.dispatch(audit_request.get()) or {},
        is_delete=True,
        delta={"public_id": {"old": str(participant.public_id)}, "platform": {"old": participant.platform}},
    )
