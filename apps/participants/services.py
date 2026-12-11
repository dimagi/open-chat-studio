from django.db import transaction
from django.db.models import Q

from apps.experiments.models import Participant
from apps.trace.models import CustomActionRequest, Trace


@transaction.atomic
def delete_participant(participant: Participant) -> None:
    """Delete a participant and clear their personal data from the traces that outlive them."""
    traces = Trace.objects.filter(
        Q(participant=participant) | Q(session__participant=participant), team_id=participant.team_id
    )
    CustomActionRequest.objects.filter(trace__in=traces).update(request_body="", response_body="", error="")
    traces.update(participant_data={}, participant_data_diff=[], session_state={}, error="")
    participant.delete()
