import base64
import hashlib
import hmac
import logging
from functools import wraps

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import SAFE_METHODS, BasePermission, DjangoModelPermissions, IsAuthenticated
from rest_framework_api_key.permissions import KeyParser

from apps.api.admission import ChatCredentialKind, ChatEntryPoint, chat_entry_point_for_request, get_chat_admission
from apps.api.authentication import channel_origin_allowed, embed_key_authorizes_channel
from apps.api.exceptions import ChatAdmissionError
from apps.api.session_tokens import parse_session_token, session_token_expired
from apps.channels.models import WidgetAuthLevel
from apps.experiments.services import get_experiment_session_cached
from apps.oauth.permissions import is_client_credentials_request
from apps.teams.helpers import get_team_membership_for_request, set_request_attrs
from apps.teams.utils import set_current_team
from apps.utils.rate_limit import check as check_rate_limit
from apps.utils.rate_limit import client_ip

from .models import UserAPIKey

logger = logging.getLogger("ocs.api")


def _count_failed_credential_attempt(request):
    """Count a rejected key presentation against the credentials scope.

    The exemption flag is not consulted: resolving it reads `request.user`,
    which re-enters authentication from inside an authentication class, and a
    rejected key has no team for a team-scoped exemption to apply to.
    """
    result = check_rate_limit("credentials", "ip", client_ip(request))
    request._request.rate_limit_result = result
    if not result.allowed:
        raise exceptions.Throttled(wait=result.retry_after)


class BaseKeyAuthentication(BaseAuthentication):
    def get_key(self, request):
        raise NotImplementedError

    def authenticate(self, request):
        key = self.get_key(request)
        if not key:
            return None

        try:
            token = UserAPIKey.objects.get_from_key(key)
        except UserAPIKey.DoesNotExist:
            token = None
        # get_from_key checks the hash and the revoked flag, not expiry_date.
        if token is None or token.has_expired:
            _count_failed_credential_attempt(request)
            raise exceptions.AuthenticationFailed(_("Invalid token.")) from None

        if not token.user.is_active:
            _count_failed_credential_attempt(request)
            raise exceptions.AuthenticationFailed(_("User inactive or deleted."))
        user = token.user
        request.user = user
        set_request_attrs(request, team=token.team)
        membership = get_team_membership_for_request(request)
        if not membership:
            _count_failed_credential_attempt(request)
            raise exceptions.AuthenticationFailed()
        set_request_attrs(request, team_membership=membership)

        # this is unset by the request_finished signal
        set_current_team(token.team)
        return user, token


class ApiKeyAuthentication(BaseKeyAuthentication):
    def get_key(self, request):
        return KeyParser().get_from_header(request, settings.API_KEY_CUSTOM_HEADER)


class BearerTokenAuthentication(BaseKeyAuthentication):
    keyword = "Bearer"

    def get_key(self, request):
        return ConfigurableKeyParser(keyword=self.keyword).get_from_authorization(request)


class WidgetDomainPermission(BasePermission):
    def has_permission(self, request, view):
        """Allow non-embed credentials and enforce the embed channel's origin policy."""
        try:
            admission = get_chat_admission(request, entry_point=chat_entry_point_for_request(request))
        except ChatAdmissionError:
            return False

        if admission.credential_kind != ChatCredentialKind.EMBED_KEY:
            # ChatOAuthAuthentication applies the origin rule itself, where a blank domain list means server-only.
            return True

        return channel_origin_allowed(request, admission.channel)


class SessionAccessPermission(BasePermission):
    """Object-capability check for chat session endpoints.

    Token-required sessions demand a valid X-Session-Token (or an
    authenticated user with rights to the session). Legacy sessions
    (session_token_required=False) keep the historical behavior.
    """

    def has_permission(self, request, view):
        """Allow a participant or validated credential to access the requested session."""
        session = get_experiment_session_cached(view.kwargs.get("session_id"))
        if not session:
            return False

        if not session.session_token_required:
            return self._has_legacy_access(request, session)

        if self._user_is_session_participant(request.user, session):
            get_chat_admission(request, entry_point=ChatEntryPoint.CONTINUE_SESSION, session=session)
            return True

        return self._token_grants_access(request, session)

    def _token_grants_access(self, request, session) -> bool:
        """Validate the session token and record the resulting session-bound admission."""
        token = request.headers.get("X-Session-Token")
        if not token:
            raise exceptions.PermissionDenied(
                detail={"error": "Session token required", "code": "session_token_required"}
            )
        payload = parse_session_token(token, session.external_id)
        if payload is None:
            raise exceptions.PermissionDenied(
                detail={"error": "Invalid session token", "code": "session_token_invalid"}
            )
        if session_token_expired(session, payload):
            raise exceptions.PermissionDenied(detail={"error": "Session has expired", "code": "session_expired"})
        get_chat_admission(
            request,
            entry_point=ChatEntryPoint.CONTINUE_SESSION,
            session=session,
            session_token_validated=True,
        )
        return True

    def _has_legacy_access(self, request, session) -> bool:
        """Apply the legacy channel policy while preserving embed-key channel binding."""
        # Embedded widget channels carry a durable auth policy. The level gates every
        # branch below so a valid embed key can never stand in for a stronger level.
        channel = session.experiment_channel
        level = channel.widget_auth_level if channel is not None else None

        try:
            admission = get_chat_admission(request, entry_point=ChatEntryPoint.CONTINUE_SESSION, session=session)
        except ChatAdmissionError:
            return False

        if admission.credential_kind == ChatCredentialKind.EMBED_KEY:
            # The embed key must authenticate *this* session's channel. Auth only proves
            # some channel's key was valid, and WidgetDomainPermission checked that
            # channel's own allowed_domains — so a valid key for a different channel (of
            # the same experiment) must not grant cross-channel access to this session.
            if admission.channel != channel:
                return False
            # A valid embed key + domain check satisfies EMBED_KEY and NONE channels. It
            # never satisfies a SESSION_TOKEN channel — that always requires the token,
            # even if the session was (mis)configured with session_token_required=False.
            return level != WidgetAuthLevel.SESSION_TOKEN

        # ADR-0053: a Django session cookie preempts EmbeddedWidgetAuthentication, so a
        # same-origin widget's embed key never reaches `request.auth`. Honour a key that
        # rode along with another authenticator, under the same channel and origin checks
        # as the branch above — otherwise the site help widget could start a session on an
        # EMBED_KEY channel and then be denied every follow-up request.
        if embed_key_authorizes_channel(request, channel):
            get_chat_admission(
                request,
                entry_point=ChatEntryPoint.CONTINUE_SESSION,
                session=session,
                validated_embed_key_channel=channel,
            )
            return level != WidgetAuthLevel.SESSION_TOKEN

        # No embed key. At EMBED_KEY and above a valid embed key is mandatory, so the
        # keyless fallback is only reachable for NONE-level widget channels (and non-widget
        # sessions, where level is None).
        return level is None or level == WidgetAuthLevel.NONE

    def _user_is_session_participant(self, user, session) -> bool:
        return user.is_authenticated and session.participant and session.participant.user_id == user.id


class IsAuthenticatedOrMachineToken(IsAuthenticated):
    """IsAuthenticated that also admits client-credentials (machine) OAuth tokens.

    Machine tokens have no user, so IsAuthenticated would reject them. For those, authorization is
    delegated to the OAuth scope classes (which are always paired with this on protected views).
    """

    def has_permission(self, request, view):
        """Allow authenticated users or machine credentials admitted by OAuth scopes."""
        if is_client_credentials_request(request):
            return True
        return super().has_permission(request, view)


class TeamNotPendingDeletion(BasePermission):
    """Refuses requests for a team that is scheduled for deletion."""

    message = gettext_lazy("This team is scheduled for deletion.")

    def has_permission(self, request, view):
        team = getattr(request, "team", None)
        return not (team and team.is_pending_deletion)


class ReadOnlyAPIKeyPermission(BasePermission):
    """
    Allows only safe methods (GET, HEAD, OPTIONS) for read-only API keys.
    """

    def has_permission(self, request, view):
        """Allow safe API-key requests and machine credentials, rejecting write access for read-only keys."""
        if not hasattr(request, "auth") or request.auth is None:
            return False

        if is_client_credentials_request(request):
            # Machine token: no user and not an API key; authorization is delegated to the OAuth
            # scope classes.
            return True

        if not request.user or not request.user.is_authenticated:
            return False

        api_key = request.auth
        # The bearer token can also be an oauth Access Token, which doesn't have read_only attribute
        if isinstance(api_key, UserAPIKey) and getattr(api_key, "read_only", True):
            return request.method in SAFE_METHODS

        return True


class RequiresTeamPermission(BasePermission):
    """Gate on a fixed ``required_permissions`` list, resolved against the credential's team.

    For views where ``DjangoModelPermissionsWithView`` would ask the wrong question, because it
    derives the permission from the HTTP verb and the view's queryset. Two cases: the verb does not
    match the operation -- removing a node from a chatbot's pipeline is a change to the chatbot, so
    the stock map's ``delete_experiment`` would refuse a role that may edit a chatbot but not delete
    one -- or the queryset is not the thing being authorized, as on a sub-resource route whose
    queryset exists only to satisfy ``GenericAPIView``. Declaring the permissions outright is then
    the only way to say what the endpoint actually needs.

    ``has_perms`` resolves against the credential's team because the auth layer calls
    ``set_current_team``. Client-credentials (machine) tokens have no user and so no
    membership-derived permissions; their authorization rests on the OAuth scope and the token's
    pinned team.
    """

    # Annotation only, deliberately with no default: ``has_perms([])`` is ``all([])``, so an empty or
    # absent list would turn this gate into an open door.
    required_permissions: list[str]

    def __init_subclass__(cls, **kwargs) -> None:
        """Reject permission subclasses that fail to declare a non-empty permission set."""
        # At import rather than at request time: a subclass that forgot this would otherwise be an
        # open door that only shows itself when someone calls the endpoint it guards.
        super().__init_subclass__(**kwargs)
        if not getattr(cls, "required_permissions", None):
            raise ImproperlyConfigured(
                f"{cls.__name__} must declare a non-empty `required_permissions`; an empty one "
                "grants access to everyone."
            )

    def has_permission(self, request, view) -> bool:
        """Require the declared team permissions unless OAuth scopes authorize a machine token."""
        if is_client_credentials_request(request):
            return True
        return bool(request.user and request.user.has_perms(self.required_permissions))


# The non-scope half of REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"] (config/settings.py). Setting
# ``permission_classes`` on a view replaces the defaults wholesale, which silently drops the
# read-only API-key gate (ADR-0021), so views that need extra permission classes must build on this
# list rather than start from an empty one. The OAuth scope class is deliberately excluded: each view
# pairs its own (TokenHasOAuthScope or TokenHasOAuthResourceScope) with its ``required_scopes``.
BASE_PERMISSION_CLASSES = [IsAuthenticatedOrMachineToken, ReadOnlyAPIKeyPermission, TeamNotPendingDeletion]


class ConfigurableKeyParser(KeyParser):
    def __init__(self, keyword: str):
        self.keyword = keyword


class DjangoModelPermissionsWithView(DjangoModelPermissions):
    perms_map = {
        "GET": ["%(app_label)s.view_%(model_name)s"],
        "OPTIONS": [],
        "HEAD": [],
        "POST": ["%(app_label)s.add_%(model_name)s"],
        "PUT": ["%(app_label)s.change_%(model_name)s"],
        "PATCH": ["%(app_label)s.change_%(model_name)s"],
        "DELETE": ["%(app_label)s.delete_%(model_name)s"],
    }

    def has_permission(self, request, view):
        """Allow machine credentials or the model permission derived from the current request."""
        if is_client_credentials_request(request):
            # Machine token: no user, so no membership-derived model permissions. Authorization is
            # delegated to the OAuth scope classes.
            return True
        return super().has_permission(request, view)


PARTICIPANT_READ_PERMISSIONS = ["experiments.view_participant", "experiments.view_participantdata"]
PARTICIPANT_WRITE_PERMISSIONS = [
    "experiments.add_participant",
    "experiments.change_participant",
    "experiments.add_participantdata",
    "experiments.change_participantdata",
]


class ParticipantModelPermissions(BasePermission):
    """Model permission gate for the participants endpoint.

    ``DjangoModelPermissions`` derives its permissions from a single queryset, but this endpoint
    reads and writes both ``Participant`` and ``ParticipantData``, so the required permissions are
    listed explicitly. They mirror the UI views that do the same work: the participant export view
    for reads and ``apps.participants.views.IMPORT_PERMISSIONS`` (the import view performs the same
    upsert) for writes. Writing a participant's schedules is part of that upsert and is covered by
    ``experiments.change_participant``, which is what the UI requires to cancel a participant
    schedule or to trigger a bot message to a participant.
    """

    perms_map = {
        "GET": PARTICIPANT_READ_PERMISSIONS,
        "HEAD": PARTICIPANT_READ_PERMISSIONS,
        # OPTIONS returns endpoint metadata only, matching DjangoModelPermissions.perms_map
        "OPTIONS": [],
        "POST": PARTICIPANT_WRITE_PERMISSIONS,
    }

    def get_required_permissions(self, method):
        if method not in self.perms_map:
            raise exceptions.MethodNotAllowed(method)
        return self.perms_map[method]

    def has_permission(self, request, view):
        """Require the participant permissions for the request method or an admitted machine token."""
        if is_client_credentials_request(request):
            # Machine token: no user, so no membership-derived model permissions. Authorization is
            # delegated to the OAuth scope classes.
            return True

        if not request.user or not request.user.is_authenticated:
            return False

        return request.user.has_perms(self.get_required_permissions(request.method))


class CanTriggerBotMessage(BasePermission):
    """Sending a message to a participant as the bot is the API twin of the ``participants:trigger_bot``
    UI view, which requires ``experiments.change_participant``. Gate the API on the same permission so a
    role that cannot message a participant from the UI cannot do it through the API either.

    ``has_perm`` resolves against the team the credential is scoped to (the auth layer calls
    ``set_current_team``), and applies to every auth type — including API keys, which the OAuth scope
    check alone does not gate.

    Client-credentials (machine) tokens have no user, so authorization is delegated to the OAuth scope
    (chatbots:interact), enforced by TokenHasOAuthScope.
    """

    def has_permission(self, request, view):
        """Require participant-change permission unless OAuth scopes authorize a machine token."""
        if is_client_credentials_request(request):
            return True
        return bool(request.user and request.user.has_perm("experiments.change_participant"))


def verify_hmac(view_func):
    """Match the HMAC signature in the request to the calculated HMAC using the request payload."""

    # Based on https://github.com/dimagi/commcare-hq/blob/master/corehq/util/hmac_request.py
    @wraps(view_func)
    def _inner(request, *args, **kwargs):
        expected_digest = convert_to_bytestring_if_unicode(request.headers.get("X-Mac-Digest"))
        # Only the fact that a key is configured may be bound here, never the key itself: the views
        # this wraps are unauthenticated, so any caller can drive the rejection logging below, and
        # Sentry attaches this frame's locals to the events it builds (`attach_stacktrace=True`).
        has_secret_key = bool(settings.COMMCARE_CONNECT_SERVER_SECRET)

        if not (expected_digest and has_secret_key):
            # Warning, not exception/error: there is no live exception here, and an unauthenticated
            # caller can trigger this at request rate, which at ERROR would become Sentry events.
            logger.warning(
                "Request rejected reason=%s request=%s",
                "hmac:missing_key" if not has_secret_key else "hmac:missing_header",
                request.path,
            )
            return HttpResponse(_("Missing HMAC signature or shared key"), status=401)

        data_digest = _get_connect_secret_digest(request.body)

        if not hmac.compare_digest(data_digest, expected_digest):
            logger.warning("Calculated HMAC does not match expected HMAC")
            return HttpResponse(_("Invalid payload"), status=401)
        return view_func(request, *args, **kwargs)

    return _inner


def _get_connect_secret_digest(data_bytes: bytes) -> bytes:
    """HMAC ``data_bytes`` with the CommCare Connect shared secret.

    The secret is read and consumed within this frame so that it does not outlive the digest
    computation. Callers must not hold it themselves: this frame is gone by the time they log a
    rejection, so the raw secret cannot end up in a stack-frame dump.
    """
    return get_hmac_digest(
        key=convert_to_bytestring_if_unicode(settings.COMMCARE_CONNECT_SERVER_SECRET), data_bytes=data_bytes
    )


def get_hmac_digest(key: bytes, data_bytes: bytes) -> bytes:
    digest = hmac.new(key, data_bytes, hashlib.sha256).digest()
    return base64.b64encode(digest)


def convert_to_bytestring_if_unicode(shared_key):
    return shared_key.encode("utf-8") if isinstance(shared_key, str) else shared_key
