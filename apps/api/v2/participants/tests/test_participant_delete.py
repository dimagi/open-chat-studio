import pytest

from apps.chat.models import Chat
from apps.cost_tracking.models import UsageRecord
from apps.experiments.models import ExperimentSession, Participant, ParticipantData
from apps.teams.backends import CHAT_VIEWER_GROUP, CHATBOT_ADMIN_GROUP, add_user_to_team
from apps.trace.models import Trace
from apps.utils.factories.cost_tracking import UsageRecordFactory
from apps.utils.factories.experiment import ExperimentSessionFactory, ParticipantFactory
from apps.utils.factories.team import TeamWithUsersFactory
from apps.utils.factories.traces import TraceFactory
from apps.utils.factories.user import UserFactory
from apps.utils.tests.clients import ApiTestClient


def url(participant) -> str:
    return f"/api/v2/participants/{participant.public_id}/"


@pytest.fixture()
def team(db):
    return TeamWithUsersFactory.create()


@pytest.fixture()
def participant(team):
    return ParticipantFactory.create(team=team)


@pytest.mark.django_db()
def test_delete_removes_participant_and_their_sessions(team, participant):
    session = ExperimentSessionFactory.create(team=team, participant=participant)
    ParticipantData.objects.create(team=team, participant=participant, experiment=session.experiment, data={})

    response = ApiTestClient(team.members.first(), team).delete(url(participant))

    assert response.status_code == 204, response.content
    assert not Participant.objects.filter(id=participant.id).exists()
    assert not ExperimentSession.objects.filter(id=session.id).exists()
    assert not ParticipantData.objects.filter(participant_id=participant.id).exists()
    assert not Chat.objects.filter(id=session.chat_id).exists()


@pytest.mark.django_db()
def test_delete_keeps_traces_and_usage_records(team, participant):
    session = ExperimentSessionFactory.create(team=team, participant=participant)
    trace = TraceFactory.create(
        team=team,
        experiment=session.experiment,
        session=session,
        participant=participant,
        participant_data={"name": "John"},
    )
    usage = UsageRecordFactory.create(
        team=team, experiment=session.experiment, session=session, participant=participant, trace=trace
    )

    response = ApiTestClient(team.members.first(), team).delete(url(participant))

    assert response.status_code == 204, response.content
    trace = Trace.objects.get(id=trace.id)
    assert (trace.participant_id, trace.session_id) == (None, None)
    assert trace.experiment_id == session.experiment_id
    assert trace.participant_data == {"name": "John"}
    usage = UsageRecord.objects.get(id=usage.id)
    assert (usage.participant_id, usage.session_id) == (None, None)
    assert (usage.experiment_id, usage.trace_id) == (session.experiment_id, trace.id)


@pytest.mark.django_db()
def test_participant_in_another_team_is_not_found(team):
    other = ParticipantFactory.create(team=TeamWithUsersFactory.create())

    response = ApiTestClient(team.members.first(), team).delete(url(other))

    assert response.status_code == 404
    assert Participant.objects.filter(id=other.id).exists()


@pytest.mark.django_db()
def test_get_is_not_allowed(team, participant):
    assert ApiTestClient(team.members.first(), team).get(url(participant)).status_code == 405


@pytest.mark.django_db()
def test_read_only_api_key_may_not_delete(team, participant):
    response = ApiTestClient(team.members.first(), team, read_only=True).delete(url(participant))

    assert response.status_code == 403
    assert Participant.objects.filter(id=participant.id).exists()


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("group", "expected_status"),
    [
        pytest.param(CHATBOT_ADMIN_GROUP, 204, id="chatbot-admin-may-delete"),
        pytest.param(CHAT_VIEWER_GROUP, 403, id="chat-viewer-may-not"),
    ],
)
def test_role_needs_delete_participant_permission(team_with_roles, group, expected_status):
    participant = ParticipantFactory.create(team=team_with_roles)
    user = UserFactory.create()
    add_user_to_team(team_with_roles, user, [group])

    response = ApiTestClient(user, team_with_roles).delete(url(participant))

    assert response.status_code == expected_status, response.content


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("scope", "expected_status"),
    [
        pytest.param("participants:read", 403, id="read-may-not-delete"),
        pytest.param("chatbots:write", 403, id="other-resource-may-not-delete"),
        pytest.param("participants:write", 204, id="write-may-delete"),
    ],
)
def test_oauth_scope(team, participant, scope, expected_status):
    client = ApiTestClient(team.members.first(), team, auth_method="oauth", scopes=[scope])

    assert client.delete(url(participant)).status_code == expected_status


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("all_data", "expected_status"),
    [
        pytest.param(False, 403, id="limited-application-may-not-delete"),
        pytest.param(True, 204, id="all-data-application-may-delete"),
    ],
)
def test_machine_token_needs_all_data(team, participant, all_data, expected_status):
    client = ApiTestClient(
        team.members.first(),
        team,
        auth_method="oauth_client_credentials",
        scopes=["participants:read", "participants:write"],
        all_data=all_data,
    )

    assert client.delete(url(participant)).status_code == expected_status
