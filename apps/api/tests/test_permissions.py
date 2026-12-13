from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.urls import get_resolver
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny
from rest_framework.request import Request, clone_request
from rest_framework.views import APIView

from apps.api.helpers import get_user_from_request
from apps.api.models import UserAPIKey
from apps.api.openai import ChatCompletionsView
from apps.api.permissions import (
    BASE_PERMISSION_CLASSES,
    ApiKeyAuthentication,
    BearerTokenAuthentication,
    ReadOnlyAPIKeyPermission,
    RequiresTeamPermission,
    TeamNotPendingDeletion,
)
from apps.api.v2.discovery.views import (
    ChatbotOptionsView,
    PipelineNodeOptionsView,
    PipelineNodesView,
    PipelineNodeView,
    PipelineOptionsView,
)
from apps.api.v2.resources.views import ConsentFormViewSet, SourceMaterialViewSet
from apps.api.v2.usage.views import UsageView
from apps.api.v2.views import ChatbotViewSet, MeView
from apps.api.views.channels import TriggerBotMessageView
from apps.api.views.experiments import ExperimentViewSet
from apps.api.views.files import FileContentView
from apps.api.views.participants import ParticipantView
from apps.api.views.sessions import ExperimentSessionViewSet
from apps.oauth.models import OAuth2AccessToken, OAuth2Application
from apps.oauth.permissions import OAuth2AccessTokenAuthentication, TokenHasOAuthScope, is_client_credentials_request
from apps.utils.factories.channels import ExperimentChannelFactory
from apps.utils.factories.team import TeamWithUsersFactory

# Every view that accepts API-key authentication, whether it takes the project defaults or sets its
# own ``permission_classes``.
API_KEY_VIEWS = [
    ChatbotOptionsView,
    ChatbotViewSet,
    ChatCompletionsView,
    ConsentFormViewSet,
    ExperimentSessionViewSet,
    ExperimentViewSet,
    FileContentView,
    MeView,
    ParticipantView,
    PipelineNodeOptionsView,
    PipelineNodesView,
    PipelineNodeView,
    PipelineOptionsView,
    SourceMaterialViewSet,
    TriggerBotMessageView,
    UsageView,
]


def _dotted_path(cls) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def test_base_permission_classes_match_project_defaults():
    """BASE_PERMISSION_CLASSES is the non-scope half of the project defaults; views that override
    ``permission_classes`` build on it, so it must not drift from settings."""
    scope_class = _dotted_path(TokenHasOAuthScope)
    defaults = [p for p in settings.REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"] if p != scope_class]
    assert [_dotted_path(cls) for cls in BASE_PERMISSION_CLASSES] == defaults


@pytest.mark.parametrize("view", API_KEY_VIEWS, ids=lambda view: view.__name__)
def test_api_key_views_keep_the_read_only_gate(view):
    """Overriding ``permission_classes`` replaces the project defaults, which is how the read-only
    API-key gate (ADR-0021) gets dropped. Every API-key view must still carry it."""
    assert ReadOnlyAPIKeyPermission in view.permission_classes


_TEAM_CREDENTIAL_AUTHENTICATORS = (ApiKeyAuthentication, BearerTokenAuthentication, OAuth2AccessTokenAuthentication)


def _team_credential_views():
    """Every routed DRF view that accepts an API key or OAuth token and requires some permission."""
    views = set()

    def walk(patterns):
        for pattern in patterns:
            if hasattr(pattern, "url_patterns"):
                walk(pattern.url_patterns)
                continue
            view = getattr(pattern.callback, "cls", None) or getattr(pattern.callback, "view_class", None)
            if view is None or not issubclass(view, APIView):
                continue
            if AllowAny in view.permission_classes:
                continue
            if any(issubclass(auth, _TEAM_CREDENTIAL_AUTHENTICATORS) for auth in view.authentication_classes):
                views.add(view)

    walk(get_resolver().url_patterns)
    return sorted(views, key=lambda view: view.__name__)


@pytest.mark.parametrize("view", _team_credential_views(), ids=lambda view: view.__name__)
def test_team_credential_views_refuse_teams_pending_deletion(view):
    """DRF replaces the default permission classes when a view sets its own, so every view that a team
    credential can reach must list ``TeamNotPendingDeletion`` itself or inherit it from the defaults."""
    assert TeamNotPendingDeletion in view.permission_classes


class _NeedsChange(RequiresTeamPermission):
    required_permissions = ["experiments.change_experiment"]


def _request(*, has_perms: bool):
    """A request from a human credential: `auth` is set but is not an OAuth token, so
    `is_client_credentials_request` is False and the permission check falls to `has_perms`."""
    request = Mock(user=Mock(has_perms=Mock(return_value=has_perms)))
    request.auth = Mock()
    return request


@pytest.mark.django_db()
def test_generic_permissions_do_not_treat_a_chat_channel_as_a_machine_token():
    """A ChatOAuthAuthentication channel is not an OAuth client credential on generic API views."""
    channel = ExperimentChannelFactory.create()
    request = Mock(auth=channel)

    assert is_client_credentials_request(request) is False


class TestRequiresTeamPermission:
    """The gate every façade write sits behind: a human credential is held to the team
    permissions its membership grants, a machine token to its OAuth scope."""

    @pytest.fixture()
    def machine_token(self, db):
        """A real client-credentials token. `is_client_credentials_request` walks auth -> application ->
        authorization_grant_type, so a stub would prove no more than that the branch exists."""
        team = TeamWithUsersFactory.create()
        application = OAuth2Application.objects.create(
            name="machine-app",
            team=team,
            client_type=OAuth2Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuth2Application.GRANT_CLIENT_CREDENTIALS,
        )
        return OAuth2AccessToken.objects.create(
            application=application,
            team=team,
            token="machine-token",
            scope="chatbots:write",
            expires=timezone.now() + timedelta(days=1),
        )

    @pytest.mark.parametrize("has_perms", [True, False], ids=["holder-allowed", "non-holder-denied"])
    def test_requires_team_permission_follows_the_users_permissions(self, has_perms):
        assert _NeedsChange().has_permission(_request(has_perms=has_perms), view=None) is has_perms

    def test_requires_team_permission_refuses_a_subclass_that_declares_nothing(self):
        """`has_perms([])` is `all([])`, so a forgotten declaration would silently admit everyone. It
        fires when the class is defined rather than when its endpoint is first called.
        """
        with pytest.raises(ImproperlyConfigured):

            class _DeclaresNothing(RequiresTeamPermission):
                pass

    @pytest.mark.django_db()
    def test_requires_team_permission_defers_machine_tokens_to_the_scope(self, machine_token):
        """A machine token authenticates as AnonymousUser, so there is no membership-derived
        permission to check; authorization rests on the OAuth scope and the token's pinned team."""
        request = Mock(user=AnonymousUser(), auth=machine_token)
        request.chat_session = None

        assert _NeedsChange().has_permission(request, view=None) is True


@pytest.mark.parametrize(
    ("authenticator", "header"),
    [
        pytest.param("api_key", settings.API_KEY_CUSTOM_HEADER, id="api-key"),
        pytest.param("oauth", "HTTP_AUTHORIZATION", id="oauth-token"),
    ],
)
@pytest.mark.django_db()
def test_the_authenticated_team_survives_a_clone_request(rf, authenticator, header):
    """DRF's OPTIONS metadata re-runs the permission checks against a `clone_request`, which wraps
    the same Django request but copies only `_user`/`_auth` off the DRF one. The authenticators
    therefore pin the team on the *Django* request: set on the DRF request alone it would be absent
    here, `request.team` would fall through to the middleware's lazy lookup -- None on an API path
    -- and `DjangoModelPermissions` calls `get_queryset()` with it, so the read would raise."""
    team = TeamWithUsersFactory.create()
    user = team.members.first()

    if authenticator == "api_key":
        _, key = UserAPIKey.objects.create_key(name="k", user=user, team=team)
        credential, authenticate = key, ApiKeyAuthentication().authenticate
    else:
        application = OAuth2Application.objects.create(
            name="auth-code-app",
            team=team,
            client_type=OAuth2Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuth2Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
        )
        token = OAuth2AccessToken.objects.create(
            user=user,
            application=application,
            team=team,
            token="clone-probe-token",
            scope="chatbots:read",
            expires=timezone.now() + timedelta(days=1),
        )
        credential, authenticate = f"Bearer {token.token}", OAuth2AccessTokenAuthentication().authenticate

    request = Request(rf.get("/api/v2/chatbots/", **{header: credential}))
    authenticate(request)

    clone = clone_request(request, "POST")

    assert clone.team == team
    assert clone.team_membership is not None


def _api_key(*, user, team, expiry):
    kwargs = {"name": "k", "user": user, "team": team}
    if expiry == "expired":
        kwargs["expiry_date"] = timezone.now() - timedelta(minutes=1)
    elif expiry == "future":
        kwargs["expiry_date"] = timezone.now() + timedelta(days=1)
    _, key = UserAPIKey.objects.create_key(**kwargs)
    return key


@pytest.mark.parametrize(
    ("authenticator", "header_for"),
    [
        pytest.param(
            ApiKeyAuthentication,
            lambda key: {settings.API_KEY_CUSTOM_HEADER: key},
            id="api-key",
        ),
        pytest.param(
            BearerTokenAuthentication,
            lambda key: {"HTTP_AUTHORIZATION": f"Bearer {key}"},
            id="bearer",
        ),
    ],
)
@pytest.mark.parametrize("expiry", ["expired", "future", "none"], ids=["expired", "future", "no-expiry"])
@pytest.mark.django_db()
def test_api_key_authentication_honors_expiry_date(rf, authenticator, header_for, expiry):
    """`UserAPIKey.expiry_date` says clients cannot use the key after it expires. `get_from_key` only
    checks the hash and the revoked flag, so the check has to happen in the authenticator."""
    team = TeamWithUsersFactory.create()
    user = team.members.first()
    key = _api_key(user=user, team=team, expiry=expiry)
    request = Request(rf.get("/api/v2/me/", **header_for(key)))

    if expiry == "expired":
        with pytest.raises(AuthenticationFailed):
            authenticator().authenticate(request)
        return

    authenticated_user, token = authenticator().authenticate(request)
    assert authenticated_user == user
    assert token.prefix == key.split(".", 1)[0]


@pytest.mark.django_db()
def test_an_expired_api_key_does_not_identify_an_anonymous_user(rf):
    """Anonymous requests derive the user from the API key. An expired key must not supply one."""
    team = TeamWithUsersFactory.create()
    user = team.members.first()
    key = _api_key(user=user, team=team, expiry="expired")
    request = rf.get("/api/v2/me/", **{settings.API_KEY_CUSTOM_HEADER: key})
    request.user = AnonymousUser()

    with pytest.raises(UserAPIKey.DoesNotExist):
        get_user_from_request(request)
