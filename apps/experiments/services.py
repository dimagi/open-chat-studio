from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.db.models import DateTimeField, F, OuterRef, Q, Subquery
from django.utils import timezone
from field_audit.models import AuditAction

from apps.annotations.models import CustomTaggedItem
from apps.channels.exceptions import ChannelDisabledException
from apps.channels.models import ChannelPlatform, ExperimentChannel
from apps.chat.exceptions import VersionedExperimentSessionsNotAllowedException
from apps.chat.models import Chat, ChatMessage
from apps.events.models import StaticTriggerType
from apps.events.tasks import enqueue_static_triggers
from apps.usage_metrics.filters import activity_sessions

from .models import Experiment, ExperimentSession, Participant, SessionStatus

WIDGET_SESSION_CACHE_TTL = 300


def start_experiment_session(
    working_experiment: Experiment,
    experiment_channel: ExperimentChannel,
    participant: Participant,
    session_status: SessionStatus = SessionStatus.ACTIVE,
    timezone: str | None = None,
    session_external_id: str | None = None,
    metadata: dict | None = None,
) -> ExperimentSession:
    """Create a session for ``participant``, which wraps everything we know about the participant.

    ``participant`` need not be stored: callers that haven't resolved a record yet pass a plain
    wrapper (``Participant(identifier=...)`` or ``Participant(identifier=..., user=...)``) and it
    is looked up or created here. A stored participant (e.g. one the v2 pipeline already resolved)
    is used as-is.

    Raises ``ChannelDisabledException`` when the channel is switched off. Every participant-facing
    route that opens a session funnels through here -- widget and API session starts, the public
    web chat, the Slack listener, admin "new session" actions -- so guarding it here is what makes
    the admin toggle mean "no new conversations" rather than only "no bot replies". Callers decide
    how to report the refusal, and several check ``is_disabled`` themselves first so they can
    refuse before creating participant records.

    Internal routes that build a session row directly (``ExperimentSessionCreateSerializer`` for
    ``POST /api/sessions/``, eval runs, pipeline test runs) bypass this guard; their traffic is
    still stopped at the pipeline by ``ChannelDisabledStage``.
    """
    if working_experiment.is_a_version:
        raise VersionedExperimentSessionsNotAllowedException(
            message="A session cannot be linked to an experiment version. "
        )

    if experiment_channel.is_disabled:
        raise ChannelDisabledException(experiment_channel)

    team = working_experiment.team
    participant_identifier = participant.identifier
    participant_user = participant.user

    # Inline import to avoid circular import: channels.stages.core imports from experiments.services
    from apps.channels.stages.core import get_or_create_participant  # noqa: PLC0415

    normalized_identifier = experiment_channel.platform_enum.normalize_identifier(participant_identifier)

    with transaction.atomic():
        # An unstored wrapper is resolved to (or created as) a real record here; a stored
        # participant (e.g. one the v2 pipeline already resolved) is used directly.
        if participant.pk is None:
            participant = get_or_create_participant(
                team=team,
                normalized_identifier=normalized_identifier,
                platform=experiment_channel.platform,
                participant_user=participant_user,
                participant_id_filter=Q(identifier=normalized_identifier),
            )

        chat = Chat.objects.create(
            team=team,
            name=f"{participant_identifier} - {experiment_channel.name}",
            metadata=metadata or {},
        )

        session, _ = ExperimentSession.objects.get_or_create(
            external_id=session_external_id,
            defaults={
                "team": team,
                "experiment": working_experiment,
                "experiment_channel": experiment_channel,
                "status": session_status,
                "participant": participant,
                "chat": chat,
                "platform": experiment_channel.platform,
            },
        )

        # Record the participant's timezone
        if timezone:
            participant.update_memory(data={"timezone": timezone}, experiment=working_experiment)

    if experiment_channel.platform != ChannelPlatform.EVALUATIONS:
        if participant.experimentsession_set.filter(experiment=working_experiment).count() == 1:
            enqueue_static_triggers.delay(session.id, StaticTriggerType.PARTICIPANT_JOINED_EXPERIMENT)
        enqueue_static_triggers.delay(session.id, StaticTriggerType.CONVERSATION_START)
    return session


def publish_version(version: Experiment) -> None:
    """Make ``version`` the published version of its chatbot, unpublishing the version that held it.

    Locks the working chatbot so two concurrent publishes cannot each unpublish the other's version
    and leave the chatbot with none.
    """
    if version.is_default_version:
        return
    with transaction.atomic():
        Experiment.objects.select_for_update().filter(id=version.working_version_id).first()
        Experiment.objects.filter(working_version_id=version.working_version_id, is_default_version=True).update(
            is_default_version=False, audit_action=AuditAction.AUDIT
        )
        version.is_default_version = True
        version.save(update_fields=["is_default_version"])


def last_activity_subquery() -> Subquery:
    """Annotation for an ``Experiment`` queryset: the latest ``last_activity_at`` of its counted sessions (ADR-0051)."""
    return Subquery(
        activity_sessions(ExperimentSession.objects.filter(experiment_id=OuterRef("pk")))
        .order_by(F("last_activity_at").desc(nulls_last=True))
        .values("last_activity_at")[:1],
        output_field=DateTimeField(),
    )


def touch_tagged_objects(content_type_id: int, object_ids) -> None:
    """Move ``updated_at`` on the messages, or the chats' sessions, that a tag change applies to.

    Tags are rows of their own, and the v2 sync API pages messages and sessions by ``updated_at``.
    """
    if content_type_id == ContentType.objects.get_for_model(ChatMessage).id:
        ChatMessage.objects.filter(pk__in=object_ids).update(updated_at=timezone.now())
    elif content_type_id == ContentType.objects.get_for_model(Chat).id:
        ExperimentSession.objects.filter(chat_id__in=object_ids).update(updated_at=timezone.now())


def delete_tagged_items(content_type_id: int, tagged_items) -> None:
    """Delete ``tagged_items``, tag rows of one content type, and move ``updated_at`` on the rows they tagged."""
    # One transaction, so a failed touch also leaves the tag rows in place for a retry to remove.
    with transaction.atomic():
        object_ids = set(tagged_items.values_list("object_id", flat=True))
        if object_ids:
            tagged_items.delete()
            touch_tagged_objects(content_type_id, object_ids)


def remove_tags(tagged_object, *tags) -> None:
    """Remove ``tags`` from ``tagged_object`` through taggit, and move its ``updated_at``, in one transaction."""
    # taggit deletes the tag rows before it sends the m2m_changed signal that touches the row.
    with transaction.atomic():
        tagged_object.tags.remove(*tags)


def touch_rows_tagged_with(tag) -> None:
    """Move ``updated_at`` on every message and session that carries ``tag``, when it is renamed or deleted."""
    tagged = CustomTaggedItem.objects.filter(tag=tag)
    now = timezone.now()
    message_ids = tagged.filter(content_type=ContentType.objects.get_for_model(ChatMessage)).values("object_id")
    chat_ids = tagged.filter(content_type=ContentType.objects.get_for_model(Chat)).values("object_id")
    ChatMessage.objects.filter(pk__in=message_ids).update(updated_at=now)
    ExperimentSession.objects.filter(chat_id__in=chat_ids).update(updated_at=now)


def _get_experiment_session_cache_key(session_id: str) -> str:
    """Generate cache key for widget session."""
    return f"WIDGET_SESSION:{session_id}"


def delete_experiment_session_cached(session_id: str) -> None:
    """Invalidate widget session cache."""
    if session_id:
        cache.delete(_get_experiment_session_cache_key(session_id))


def get_experiment_session_cached(session_id: str) -> ExperimentSession | None:
    """
    Get widget session from cache or database.

    Returns cached session if available, otherwise fetches from database
    and caches the result.
    """
    if not session_id:
        return None

    cache_key = _get_experiment_session_cache_key(session_id)

    if session := cache.get(cache_key):
        return session

    try:
        session = ExperimentSession.objects.select_related(
            "experiment_channel", "experiment", "participant", "team"
        ).get(external_id=session_id, experiment__is_archived=False)
        cache.set(cache_key, session, WIDGET_SESSION_CACHE_TTL)
        return session
    except ExperimentSession.DoesNotExist:
        return None
