"""Rate limiting behaviour for the embedded widget chat endpoints."""

from types import SimpleNamespace

import pytest
from django.core.cache import cache as default_cache
from django.core.cache import caches
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient
from waffle import get_waffle_flag_model

from apps.api.session_tokens import issue_session_token
from apps.api.throttling import ChatAPIRateThrottle
from apps.api.views.chat import (
    chat_poll_response,
    chat_poll_task_response,
    chat_renew_session_token,
    chat_send_message,
    chat_start_session,
    chat_upload_file,
)
from apps.oauth.models import OAuth2AccessToken, OAuth2Application
from apps.utils.factories.experiment import ExperimentSessionFactory
from apps.utils.factories.team import TeamWithUsersFactory
from apps.utils.logging import ContextVarFilter
from apps.utils.rate_limit import RATE_LIMIT_EXEMPT_FLAG

TINY_LIMITS = {"chat_api": {"rate": "2/5m", "fail_open": True}}

CHAT_VIEWS = [
    pytest.param(chat_start_session, id="start-session"),
    pytest.param(chat_send_message, id="send-message"),
    pytest.param(chat_poll_response, id="poll-response"),
    pytest.param(chat_poll_task_response, id="poll-task-response"),
    pytest.param(chat_upload_file, id="upload-file"),
    pytest.param(chat_renew_session_token, id="renew-session-token"),
]


@pytest.fixture(autouse=True)
def _clear_rate_limit_cache():
    caches["rate_limit"].clear()
    default_cache.clear()


@pytest.fixture()
def api_client():
    return APIClient()


@pytest.fixture()
def widget_session(experiment):
    return ExperimentSessionFactory.create(experiment=experiment, session_token_required=False)


@pytest.fixture()
def other_widget_session(experiment):
    return ExperimentSessionFactory.create(experiment=experiment, session_token_required=False)


@pytest.mark.parametrize("view", CHAT_VIEWS)
def test_chat_endpoints_use_the_chat_api_throttle(view):
    """No chat endpoint is left drawing on the shared api allowance."""
    assert view.cls.throttle_classes == [ChatAPIRateThrottle]


@pytest.mark.django_db()
@override_settings(RATE_LIMITS=TINY_LIMITS, RATE_LIMIT_ENFORCE=True)
def test_one_busy_session_does_not_starve_another(api_client, widget_session, other_widget_session):
    """Per-session bucketing isolates conversations on the same chatbot."""
    busy = reverse("api:chat:poll-response", args=[widget_session.external_id])
    quiet = reverse("api:chat:poll-response", args=[other_widget_session.external_id])
    api_client.get(busy)
    api_client.get(busy)

    over_limit = api_client.get(busy)
    other_session = api_client.get(quiet)

    assert over_limit.status_code == 429
    assert other_session.status_code != 429


@pytest.mark.django_db()
@override_settings(RATE_LIMITS=TINY_LIMITS, RATE_LIMIT_ENFORCE=False)
def test_log_only_mode_keeps_serving_the_conversation(api_client, widget_session):
    """The shipped default never interrupts a live chat."""
    url = reverse("api:chat:poll-response", args=[widget_session.external_id])
    for _ in range(4):
        response = api_client.get(url)

    assert response.status_code != 429
    assert response["X-RateLimit-Limit"] == "2"


@pytest.mark.django_db()
def test_host_renewals_do_not_share_the_visitor_bucket():
    """The host's OAuth client is the principal on a renewal, not the session in the URL."""
    team = TeamWithUsersFactory.create()
    application = OAuth2Application.objects.create(
        name="machine-app",
        client_type=OAuth2Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=OAuth2Application.GRANT_CLIENT_CREDENTIALS,
        team=team,
    )
    request = SimpleNamespace(
        auth=OAuth2AccessToken(application=application, application_id=application.pk, team=team),
        team=None,
        path="/api/chat/session/token/",
        resolver_match=SimpleNamespace(url_name="renew-session-token"),
    )
    view = SimpleNamespace(kwargs={"session_id": "abc"})

    assert ChatAPIRateThrottle().identity(request, view) == ("oauth_client", str(application.pk))


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("session_token_required", "headers"),
    [
        pytest.param(False, lambda session: {}, id="anonymous-legacy-session"),
        pytest.param(True, lambda session: {"HTTP_X_SESSION_TOKEN": issue_session_token(session)}, id="session-token"),
    ],
)
@override_settings(RATE_LIMITS=TINY_LIMITS, RATE_LIMIT_ENFORCE=False)
def test_session_request_logs_carry_the_session_team(api_client, experiment, caplog, session_token_required, headers):
    """A visitor with no team of their own is attributed to the team that owns the session."""
    session = ExperimentSessionFactory.create(experiment=experiment, session_token_required=session_token_required)
    caplog.handler.addFilter(ContextVarFilter())
    url = reverse("api:chat:poll-response", args=[session.external_id])

    with caplog.at_level("INFO", logger="ocs.rate_limit"):
        response = api_client.get(url, **headers(session))

    assert response.status_code == 200
    near_limit = [r for r in caplog.records if r.message == "rate_limit.near_limit"]
    assert [(r.team_id, r.team) for r in near_limit] == [(experiment.team.pk, experiment.team.slug)]


@pytest.mark.django_db()
@override_settings(RATE_LIMITS=TINY_LIMITS, RATE_LIMIT_ENFORCE=True)
def test_exempt_team_session_is_never_blocked(api_client, widget_session):
    """The per-team exemption reaches anonymous chat traffic through the session's team."""
    flag, _ = get_waffle_flag_model().objects.update_or_create(name=RATE_LIMIT_EXEMPT_FLAG, defaults={"everyone": None})
    flag.teams.add(widget_session.team)
    url = reverse("api:chat:poll-response", args=[widget_session.external_id])

    for _ in range(3):
        response = api_client.get(url)

    assert response.status_code != 429
