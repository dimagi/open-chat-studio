from unittest.mock import patch

import pytest
from field_audit import enable_audit
from field_audit.models import AuditEvent

from apps.cost_tracking.models import UsageRecord
from apps.experiments.models import Participant
from apps.participants.services import PARTICIPANT_AUDIT_CLASS_PATH, delete_participant
from apps.trace.models import CustomActionRequest, Trace, TraceStatus
from apps.utils.factories.cost_tracking import UsageRecordFactory
from apps.utils.factories.experiment import ExperimentSessionFactory, ParticipantFactory
from apps.utils.factories.team import TeamFactory
from apps.utils.factories.traces import CustomActionRequestFactory, TraceFactory

PERSONAL_TRACE_FIELDS = {
    "participant_data": {"name": "Ana", "phone": "+27 82 000 0000"},
    "participant_data_diff": [["change", "name", ["A", "Ana"]]],
    "session_state": {"last_answer": "my address is 1 Main St"},
    "error": "ValueError: could not parse '1 Main St'",
}


def _trace_with_personal_data(session):
    trace = TraceFactory.create(
        team=session.team,
        experiment=session.experiment,
        session=session,
        participant=session.participant,
        status=TraceStatus.ERROR,
        **PERSONAL_TRACE_FIELDS,
    )
    CustomActionRequestFactory.create(
        trace=trace,
        request_body='{"phone": "+27 82 000 0000"}',
        response_body='{"address": "1 Main St"}',
        error="400: unknown phone +27 82 000 0000",
    )
    return trace


@pytest.fixture()
def team(db):
    return TeamFactory.create()


@pytest.fixture()
def participant(team):
    return ParticipantFactory.create(team=team)


@pytest.fixture()
def session(team, participant):
    return ExperimentSessionFactory.create(team=team, participant=participant, experiment__team=team)


@pytest.mark.django_db()
def test_clears_personal_data_on_the_participants_traces(session, participant):
    trace = _trace_with_personal_data(session)

    delete_participant(participant)

    trace.refresh_from_db()
    assert trace.participant_id is None
    assert trace.session_id is None
    assert trace.participant_data == {}
    assert trace.participant_data_diff == []
    assert trace.session_state == {}
    assert trace.error == ""
    assert trace.status == TraceStatus.ERROR
    assert trace.duration == 1000


@pytest.mark.django_db()
def test_clears_custom_action_request_bodies(session, participant):
    trace = _trace_with_personal_data(session)

    delete_participant(participant)

    request = CustomActionRequest.objects.get(trace=trace)
    assert request.request_body == ""
    assert request.response_body == ""
    assert request.error == ""
    assert request.status_code == 200


@pytest.mark.django_db()
def test_clears_traces_linked_only_through_a_session(session, participant):
    trace = _trace_with_personal_data(session)
    Trace.objects.filter(id=trace.id).update(participant=None)

    delete_participant(participant)

    trace.refresh_from_db()
    assert trace.participant_data == {}
    assert trace.session_state == {}


@pytest.mark.django_db()
def test_leaves_other_participants_traces_alone(team, session, participant):
    other_session = ExperimentSessionFactory.create(team=team, experiment=session.experiment)
    other_trace = _trace_with_personal_data(other_session)

    delete_participant(participant)

    other_trace.refresh_from_db()
    assert other_trace.participant_data == PERSONAL_TRACE_FIELDS["participant_data"]
    assert other_trace.session_state == PERSONAL_TRACE_FIELDS["session_state"]
    assert other_trace.error == PERSONAL_TRACE_FIELDS["error"]
    assert CustomActionRequest.objects.get(trace=other_trace).request_body != ""


@pytest.mark.django_db()
def test_keeps_usage_records(team, session, participant):
    trace = _trace_with_personal_data(session)
    record = UsageRecordFactory.create(team=team, participant=participant, session=session, trace=trace)

    delete_participant(participant)

    record = UsageRecord.objects.get(id=record.id)
    assert record.participant_id is None
    assert record.trace_id == trace.id


@pytest.mark.django_db()
def test_does_not_clear_traces_when_the_delete_fails(session, participant):
    trace = _trace_with_personal_data(session)

    with patch.object(Participant, "delete", side_effect=RuntimeError), pytest.raises(RuntimeError):
        delete_participant(participant)

    trace.refresh_from_db()
    assert trace.participant_data == PERSONAL_TRACE_FIELDS["participant_data"]
    assert CustomActionRequest.objects.get(trace=trace).request_body != ""


@pytest.mark.django_db()
def test_delete_is_audited_without_personal_data(participant):
    participant_id = participant.id

    with enable_audit():
        delete_participant(participant)

    event = AuditEvent.objects.get(object_class_path=PARTICIPANT_AUDIT_CLASS_PATH, object_pk=participant_id)
    assert event.is_delete
    assert event.delta == {
        "public_id": {"old": str(participant.public_id)},
        "platform": {"old": participant.platform},
    }


@pytest.mark.django_db()
def test_delete_is_not_audited_when_auditing_is_off(participant):
    delete_participant(participant)

    assert not AuditEvent.objects.filter(object_class_path=PARTICIPANT_AUDIT_CLASS_PATH).exists()
