"""GET /api/v2/messages/: incremental, team-scoped message sync (ADR-0072)."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.api.v2.sync.tests.utils import result_ids
from apps.chat.models import ChatMessage, ChatMessageType
from apps.teams.backends import add_user_to_team
from apps.utils.factories.annotations import TagFactory
from apps.utils.factories.experiment import ExperimentFactory, ExperimentSessionFactory
from apps.utils.factories.files import FileFactory
from apps.utils.factories.team import TeamWithUsersFactory
from apps.utils.factories.user import UserFactory
from apps.utils.tests.clients import ApiTestClient

URL = reverse("api:v2:message-list")
BASE = timezone.now() - timedelta(days=1)


def _session(team):
    return ExperimentSessionFactory.create(team=team, experiment=ExperimentFactory.create(team=team))


def _message(session, minutes=0, **kwargs):
    """A message last updated ``minutes`` after BASE, well outside the settle window."""
    kwargs.setdefault("message_type", ChatMessageType.HUMAN)
    message = ChatMessage.objects.create(chat=session.chat, content="hi", **kwargs)
    ChatMessage.objects.filter(pk=message.pk).update(updated_at=BASE + timedelta(minutes=minutes))
    return message


@pytest.mark.django_db()
def test_unauthenticated_is_refused():
    assert APIClient().get(URL).status_code == 401


@pytest.mark.django_db()
def test_returns_the_team_s_messages_with_internal_metadata_removed(team, client):
    session = _session(team)
    later = _message(session, minutes=2, message_type=ChatMessageType.AI)
    earlier = _message(session, minutes=1, metadata={"compression_marker": "x", "openai_run_id": "run_1"})
    _message(_session(TeamWithUsersFactory.create()))

    response = client.get(URL)

    assert result_ids(response) == [earlier.id, later.id]
    row = response.json()["results"][0]
    assert row == {
        "id": earlier.id,
        "session_id": str(session.external_id),
        "role": "user",
        "content": "hi",
        "metadata": {"compression_marker": "x"},
        "tags": [],
        "attachments": [],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    assert response.json()["results"][1]["role"] == "assistant"


@pytest.mark.django_db()
def test_cursor_resumes_and_is_kept_once_caught_up(team, client):
    session = _session(team)
    messages = [_message(session, minutes=i) for i in range(3)]

    first = client.get(URL, {"limit": 2}).json()
    second = client.get(URL, {"limit": 2, "cursor": first["cursor"]}).json()
    caught_up = client.get(URL, {"limit": 2, "cursor": second["cursor"]}).json()

    assert [row["id"] for row in first["results"] + second["results"]] == [m.id for m in messages]
    assert caught_up == {"cursor": second["cursor"], "has_more": False, "results": []}


@pytest.mark.django_db()
def test_paging_across_chats_returns_each_message_once_in_order(team, client):
    sessions = [_session(team) for _ in range(3)]
    for minutes in (0, 1, 1, 2):
        for session in sessions:
            _message(session, minutes=minutes)
    expected = list(
        ChatMessage.objects.filter(chat__experiment_session__team=team)
        .order_by("updated_at", "id")
        .values_list("id", flat=True)
    )

    seen, cursor = [], None
    while True:
        page = client.get(URL, {"limit": 5, **({"cursor": cursor} if cursor else {})}).json()
        seen += [row["id"] for row in page["results"]]
        cursor = page["cursor"]
        if not page["has_more"]:
            break

    assert seen == expected


@pytest.mark.django_db()
def test_messages_inside_the_settle_window_are_held_back(team, client):
    session = _session(team)
    settled = _message(session)
    ChatMessage.objects.create(chat=session.chat, content="just now", message_type=ChatMessageType.HUMAN)

    assert result_ids(client.get(URL)) == [settled.id]


@pytest.mark.django_db()
@pytest.mark.parametrize("param", ["chatbot", "session", "participant"])
def test_filters(team, client, param):
    wanted_session = _session(team)
    wanted = _message(wanted_session)
    _message(_session(team))
    value = {
        "chatbot": wanted_session.experiment.public_id,
        "session": wanted_session.external_id,
        "participant": wanted_session.participant.public_id,
    }[param]

    assert result_ids(client.get(URL, {param: str(value)})) == [wanted.id]


@pytest.mark.django_db()
def test_chatbot_filter_includes_messages_on_its_versions(team, client):
    chatbot = ExperimentFactory.create(team=team)
    on_working = _message(ExperimentSessionFactory.create(team=team, experiment=chatbot))
    on_version_session = ExperimentSessionFactory.create(team=team, experiment=chatbot.create_new_version())
    on_version = _message(on_version_session, minutes=1)
    _message(_session(team), minutes=2)

    assert result_ids(client.get(URL, {"chatbot": str(chatbot.public_id)})) == [on_working.id, on_version.id]


@pytest.mark.django_db()
@pytest.mark.parametrize("all_data", [pytest.param(False, id="listed-chatbots"), pytest.param(True, id="all-data")])
def test_machine_token_reads_only_the_chatbots_it_reaches(team, all_data):
    listed_session = _session(team)
    listed = _message(listed_session)
    unlisted = _message(_session(team))
    client = ApiTestClient(
        team.members.first(),
        team,
        auth_method="oauth_client_credentials",
        scopes=["sessions:read"],
        allowed_chatbots=[listed_session.experiment],
        all_data=all_data,
    )

    assert set(result_ids(client.get(URL))) == ({listed.id, unlisted.id} if all_data else {listed.id})


@pytest.mark.django_db()
@pytest.mark.parametrize("allowed", [pytest.param(True, id="allowed-chatbot"), pytest.param(False, id="other-chatbot")])
def test_machine_token_reads_messages_on_a_version_of_an_allowed_chatbot(team, allowed):
    chatbot = ExperimentFactory.create(team=team)
    session = ExperimentSessionFactory.create(team=team, experiment=chatbot.create_new_version(make_default=True))
    message = _message(session)
    client = ApiTestClient(
        team.members.first(),
        team,
        auth_method="oauth_client_credentials",
        scopes=["sessions:read"],
        allowed_chatbots=[chatbot if allowed else ExperimentFactory.create(team=team)],
    )

    assert result_ids(client.get(URL)) == ([message.id] if allowed else [])


@pytest.mark.django_db()
def test_machine_token_keeps_reading_an_allowed_chatbot_after_it_is_archived(team):
    chatbot = ExperimentFactory.create(team=team)
    first = _message(ExperimentSessionFactory.create(team=team, experiment=chatbot), minutes=1)
    version = chatbot.create_new_version(make_default=True)
    second = _message(ExperimentSessionFactory.create(team=team, experiment=version), minutes=2)
    client = ApiTestClient(
        team.members.first(),
        team,
        auth_method="oauth_client_credentials",
        scopes=["sessions:read"],
        allowed_chatbots=[chatbot],
    )
    cursor = client.get(URL, {"limit": 1}).json()["cursor"]

    chatbot.archive()

    assert result_ids(client.get(URL)) == [first.id, second.id]
    assert result_ids(client.get(URL, {"cursor": cursor})) == [second.id]


@pytest.mark.django_db()
def test_attachments_and_tags_load_in_the_same_queries_whatever_the_page_size(team, client):
    tag = TagFactory.create(team=team, name="refund")

    def queries_for(count):
        for _ in range(count):
            session = _session(team)
            file = FileFactory.create(team=team)
            session.chat.attach_files("ocs_attachments", [file])
            message = _message(session, metadata={"ocs_attachment_file_ids": [file.id]})
            message.add_tag(tag, team=team)
        ChatMessage.objects.filter(chat__team=team).update(updated_at=BASE)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(URL, {"limit": 100})
        rows = response.json()["results"]
        assert all(len(row["attachments"]) == 1 and row["tags"] == ["refund"] for row in rows)
        return len(queries)

    assert queries_for(2) == queries_for(6)


@pytest.mark.django_db()
def test_message_reads_need_the_message_permission(team):
    _message(_session(team))
    user = UserFactory.create()
    add_user_to_team(team, user)
    user.user_permissions.add(Permission.objects.get(codename="view_experimentsession"))
    client = ApiTestClient(user, team)

    assert client.get(reverse("api:v2:session-list")).status_code == 200
    assert client.get(URL).status_code == 403


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("same_team", "status"),
    [pytest.param(True, 200, id="issuing-team"), pytest.param(False, 400, id="other-team")],
)
def test_a_cursor_is_bound_to_the_team_that_issued_it(team, client, same_team, status):
    _message(_session(team), minutes=1)
    cursor = client.get(URL).json()["cursor"]
    other_team = TeamWithUsersFactory.create()
    _message(_session(other_team))
    reader = client if same_team else ApiTestClient(other_team.members.first(), other_team)

    assert reader.get(URL, {"cursor": cursor}).status_code == status
