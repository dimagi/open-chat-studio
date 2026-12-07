"""DRF adapter for the shared rate limiting core (#2140 / #2349).

Counting, enforcement, and logging live in apps.utils.rate_limit; this module
resolves the request identity and translates the result into DRF semantics.
"""

from rest_framework.throttling import BaseThrottle

from apps.api.admission import ChatEntryPoint, chat_entry_point_for_request, get_chat_admission
from apps.api.exceptions import ChatAdmissionError
from apps.api.models import UserAPIKey
from apps.experiments.services import get_experiment_session_cached
from apps.oauth.models import OAuth2AccessToken
from apps.teams.helpers import set_request_attrs
from apps.teams.utils import set_current_team
from apps.utils.rate_limit import check, client_ip, is_exempt


class APIRateThrottle(BaseThrottle):
    scope = "api"
    _wait = None

    def allow_request(self, request, view):
        # Resolved before is_exempt: a subclass may attach the team to the request here,
        # and the per-team exemption flag reads it from there.
        team = self.team(request, view)
        if is_exempt(request):
            return True
        identity_type, identity = self.identity(request, view)
        result = check(self.scope, identity_type, identity, team_id=team.pk if team else None)
        # Auth attributes live on the DRF Request; the headers middleware reads
        # the underlying HttpRequest, so the result is attached there.
        request._request.rate_limit_result = result
        self._wait = result.retry_after
        return result.allowed

    def wait(self):
        return self._wait

    def team(self, request, view):
        """The team the request is counted and logged against, if it has one."""
        return getattr(request, "team", None) or None

    def identity(self, request, view) -> tuple[str, str]:
        # `team` may be a lazily-resolved proxy set by TeamsMiddleware on the underlying
        # HttpRequest (present on every request) rather than a plain Team instance set
        # by our auth classes; a truthiness check evaluates it safely instead of raising
        # when the proxy resolves to None.
        team = getattr(request, "team", None)
        if team:
            return "team", str(team.pk)
        auth = getattr(request, "auth", None)
        if isinstance(auth, UserAPIKey):
            return "api_key", str(auth.pk)
        if isinstance(auth, OAuth2AccessToken):
            return "oauth_client", str(auth.application_id)
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            return "user", str(user.pk)
        return "ip", client_ip(request)


class ChatAPIRateThrottle(APIRateThrottle):
    """Traffic to the /api/chat/* endpoints, bucketed per conversation.

    The embedded chat widget is the primary caller, but non-widget clients
    use these endpoints too. A per-session bucket keeps one visitor from
    consuming the allowance of every other visitor to the same chatbot.
    Session creation has no session to key on yet, so it buckets on the
    widget channel instead.
    """

    scope = "chat_api"

    def team(self, request, view):
        """Fall back to the team that owns the chatbot when the caller brings no team of their own.

        Widget visitors are anonymous, so neither the middleware nor their authenticator sets a
        team. Throttles run after permissions, which have already resolved the admission and
        loaded the session, so the team is read from those. It is recorded on the request and as
        the current team so the team exemption flag and log attribution see it.
        """
        if team := super().team(request, view):
            return team
        admission = getattr(request, "chat_admission", None)
        team = getattr(admission, "team", None) or getattr(getattr(admission, "channel", None), "team", None)
        if team is None:
            session = get_experiment_session_cached(getattr(view, "kwargs", {}).get("session_id"))
            team = session.team if session else None
        if team is not None:
            set_request_attrs(request, team=team)
            set_current_team(team)
        return team

    def identity(self, request, view) -> tuple[str, str]:
        """Return the session bucket when available, otherwise the central admission bucket."""
        entry_point = chat_entry_point_for_request(request)
        if entry_point != ChatEntryPoint.RENEW_SESSION_TOKEN:
            session_id = getattr(view, "kwargs", {}).get("session_id")
            if session_id is not None:
                return "session", str(session_id)

        try:
            admission = get_chat_admission(request, entry_point=entry_point)
        except ChatAdmissionError:
            return "ip", client_ip(request)
        return admission.throttle_bucket
