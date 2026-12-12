import hashlib
import json
from datetime import timedelta
from functools import cached_property

from django.contrib.contenttypes.models import ContentType
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.annotations.models import CustomTaggedItem
from apps.annotations.prefetch import attach_chat_tagged_items
from apps.api.keyset import decode_cursor, encode_cursor, keyset_page
from apps.api.permissions import BASE_PERMISSION_CLASSES
from apps.api.v2.sync.permissions import CanViewMessages, CanViewSessions
from apps.api.v2.sync.queries import message_page_ids
from apps.api.v2.sync.serializers import (
    MessagePageSerializer,
    MessageQuerySerializer,
    MessageSerializer,
    SessionDetailSerializer,
    SessionPageSerializer,
    SessionQuerySerializer,
    SessionSerializer,
)
from apps.chat.models import Chat, ChatMessage
from apps.experiments.models import ExperimentSession
from apps.oauth.permissions import TokenHasOAuthResourceScope, token_reaches_all_data

# `updated_at` is stamped when a row is saved, not when its transaction commits. Holding back the newest
# rows keeps a slow commit from landing behind a cursor a consumer has already passed.
SYNC_SETTLE_WINDOW = timedelta(seconds=60)


class SyncView(APIView):
    permission_classes = [*BASE_PERMISSION_CLASSES, CanViewSessions, TokenHasOAuthResourceScope]
    required_scopes = ["sessions"]

    def page(self, queryset, params, serializer_class) -> Response:
        scope = self.selection(params)
        settled_before = timezone.now() - SYNC_SETTLE_WINDOW
        rows, has_more = self.rows_after(queryset, params.get("cursor"), scope, settled_before, params["limit"])
        cursor = encode_cursor(rows[-1], scope) if rows else params.get("cursor")
        results = serializer_class(self.prepare(rows), many=True, context={"request": self.request}).data
        return Response({"cursor": cursor, "has_more": has_more, "results": results})

    def rows_after(self, queryset, cursor, scope, settled_before, limit) -> tuple[list, bool]:
        return keyset_page(queryset.filter(updated_at__lte=settled_before), cursor, limit, scope)

    def prepare(self, rows: list) -> list:
        return rows

    def selection(self, params) -> str:
        """Identifies the rows a cursor walks: the team, the filters and which chatbots the caller reaches."""
        filters = {
            key: sorted(value) if isinstance(value, list) else value
            for key, value in params.items()
            if key not in ("cursor", "limit")
        }
        reach = None
        if not token_reaches_all_data(self.request.auth):
            reach = self.allowed_chatbot_ids
        selection = json.dumps([self.request.team.pk, filters, reach], sort_keys=True, default=str)
        return hashlib.sha256(selection.encode()).hexdigest()[:16]

    def reachable_sessions(self):
        sessions = ExperimentSession.objects.filter(team=self.request.team)
        if not token_reaches_all_data(self.request.auth):
            # The allowlist holds working versions, and a session may be bound to one of their versions.
            allowed = self.allowed_chatbot_ids
            sessions = sessions.filter(Q(experiment_id__in=allowed) | Q(experiment__working_version_id__in=allowed))
        return sessions

    @cached_property
    def allowed_chatbot_ids(self) -> list[int]:
        """The token's allowlist, archived chatbots included: archiving one keeps its sessions readable."""
        return sorted(self.request.auth.application.allowed_chatbots.get_all().values_list("id", flat=True))


class SessionListView(SyncView):
    @extend_schema(
        operation_id="session_list",
        summary="List sessions changed since a cursor",
        description=(
            "Sessions in the order they last changed. Store `cursor` from each response and send it on the "
            "next pull to receive only sessions created or changed since. Rows changed in the last minute "
            "are returned on a later pull."
        ),
        tags=["Sessions"],
        parameters=[SessionQuerySerializer],
        responses=SessionPageSerializer,
    )
    def get(self, request):
        query = SessionQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data

        sessions = _filter_sessions(self.reachable_sessions(), params)
        sessions = sessions.select_related("experiment__working_version", "participant", "chat")
        if "platform" in params:
            sessions = sessions.filter(platform=params["platform"])
        if params.get("tags"):
            sessions = sessions.filter(_chat_has_tag(params["tags"], request.team))
        return self.page(sessions, params, SessionSerializer)

    def prepare(self, rows: list) -> list:
        return attach_chat_tagged_items(rows)


class MessageListView(SyncView):
    permission_classes = [*BASE_PERMISSION_CLASSES, CanViewMessages, TokenHasOAuthResourceScope]

    @extend_schema(
        operation_id="message_list",
        summary="List messages changed since a cursor",
        description=(
            "Messages across the team's sessions, in the order they last changed. Store `cursor` from each "
            "response and send it on the next pull to receive only messages created or changed since. Rows "
            "changed in the last minute are returned on a later pull."
        ),
        tags=["Sessions"],
        parameters=[MessageQuerySerializer],
        responses=MessagePageSerializer,
    )
    def get(self, request):
        query = MessageQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data

        sessions = _filter_sessions(self.reachable_sessions(), params)
        if "session" in params:
            sessions = sessions.filter(external_id=params["session"])
        return self.page(sessions, params, MessageSerializer)

    def rows_after(self, queryset, cursor, scope, settled_before, limit) -> tuple[list, bool]:
        """``queryset`` holds the sessions whose messages are paged."""
        after = decode_cursor(cursor, scope) if cursor else None
        ids, has_more = message_page_ids(queryset, after, settled_before, limit)
        messages = ChatMessage.objects.filter(id__in=ids).select_related("chat__experiment_session")
        return sorted(messages.prefetch_related("tags"), key=lambda m: (m.updated_at, m.id)), has_more

    def prepare(self, rows: list) -> list:
        ChatMessage.prefetch_attached_files(rows)
        return rows


class SessionDetailView(SyncView):
    permission_classes = [*BASE_PERMISSION_CLASSES, CanViewMessages, TokenHasOAuthResourceScope]

    @extend_schema(
        operation_id="session_retrieve",
        summary="Retrieve a session with its messages",
        description="One session and all of its messages, oldest first.",
        tags=["Sessions"],
        responses=SessionDetailSerializer,
    )
    def get(self, request, id):
        messages = ChatMessage.objects.order_by("created_at", "id").prefetch_related("tags")
        session = get_object_or_404(
            self.reachable_sessions()
            .select_related("experiment__working_version", "participant", "chat")
            .prefetch_related(Prefetch("chat__messages", queryset=messages, to_attr="synced_messages")),
            external_id=id,
        )
        attach_chat_tagged_items([session])
        ChatMessage.prefetch_attached_files(session.chat.synced_messages)
        return Response(SessionDetailSerializer(session, context={"request": request}).data)


def _filter_sessions(sessions, params):
    if "chatbot" in params:
        # A session on a published version points at that version, which has its own public ID.
        chatbot = params["chatbot"]
        sessions = sessions.filter(Q(experiment__public_id=chatbot) | Q(experiment__working_version__public_id=chatbot))
    if "participant" in params:
        sessions = sessions.filter(participant__public_id=params["participant"])
    return sessions


def _chat_has_tag(names: list[str], team) -> Exists:
    return Exists(
        CustomTaggedItem.objects.filter(
            content_type=ContentType.objects.get_for_model(Chat),
            object_id=OuterRef("chat_id"),
            tag__name__in=names,
            tag__team=team,
        )
    )
