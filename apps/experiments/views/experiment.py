import logging
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlparse

import jwt
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import CharField, Count, F, Prefetch, Q, QuerySet, Subquery, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseGone,
    HttpResponseRedirect,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.timesince import timesince
from django.utils.translation import gettext as _
from django.views.decorators.cache import cache_control, cache_page
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django_tables2 import SingleTableView

from apps.annotations.models import CustomTaggedItem, Tag, UserComment
from apps.channels.datamodels import Attachment
from apps.channels.exceptions import ChannelDisabledException
from apps.channels.models import ChannelPlatform, ExperimentChannel
from apps.channels.web_channel import WebChannel
from apps.chat.models import ChatAttachment, ChatMessage, ChatMessageType
from apps.chatbots.breadcrumbs import chatbot_crumbs
from apps.chatbots.version_resolver import resolve_published_or_working
from apps.events.models import (
    StaticTriggerType,
)
from apps.experiments.const import EMBED_FLOW_REMOVED_ON, EMBED_FLOW_SUCCESSOR_URL
from apps.experiments.decorators import (
    experiment_session_view,
    get_chat_session_access_cookie_data,
    set_session_access_cookie,
    verify_session_access_cookie,
)
from apps.experiments.email import send_chat_link_email
from apps.experiments.export import export_column_keys_for_user, export_columns_for_user
from apps.experiments.filters import ExperimentSessionFilter
from apps.experiments.forms import (
    ConsentForm,
    TranslateMessagesForm,
)
from apps.experiments.helpers import get_real_user_or_none
from apps.experiments.models import (
    Experiment,
    ExperimentSession,
    Participant,
    SessionStatus,
)
from apps.experiments.rate_limit_keys import public_chat_rate_limited
from apps.experiments.services import publish_version
from apps.experiments.sunsets import LEGACY_WEB_CHAT, legacy_web_chat_gone, live_public_channel
from apps.experiments.tables import (
    ExperimentVersionsTable,
)
from apps.experiments.task_utils import get_message_task_response
from apps.experiments.tasks import (
    async_export_chat,
    get_response_for_webchat_task,
)
from apps.experiments.translation import LANGUAGE_CHOICES, translate_messages_with_llm
from apps.files.content_type import read_sample
from apps.files.models import File, FilePurpose
from apps.service_providers.file_limits import blocked_file_reason
from apps.service_providers.llm_service.default_models import get_default_translation_models_by_provider
from apps.service_providers.models import LlmProvider, LlmProviderModel
from apps.service_providers.utils import get_models_by_team_grouped_by_provider
from apps.teams.decorators import login_and_team_required, team_required
from apps.teams.mixins import LoginAndTeamRequiredMixin
from apps.trace.models import Trace
from apps.utils.decorators import sunset
from apps.utils.sunset import sunset_view
from apps.web.dynamic_filters.datastructures import FilterParams
from apps.web.waf import WafRule, waf_allow

legacy_web_chat_sunset = sunset(LEGACY_WEB_CHAT.sunset_at, successor_url=LEGACY_WEB_CHAT.successor_url)


class ExperimentVersionsTableView(LoginAndTeamRequiredMixin, PermissionRequiredMixin, SingleTableView):  # ty: ignore[lost-keyword-for-regular-parameter]
    model = Experiment
    table_class = ExperimentVersionsTable
    template_name = "experiments/experiment_version_table.html"
    permission_required = "experiments.view_experiment"

    def get_queryset(self):
        experiment_row = Experiment.objects.get_all().filter(id=self.kwargs["experiment_id"])
        other_versions = Experiment.objects.get_all().filter(working_version=self.kwargs["experiment_id"]).all()
        # select_related avoids a per-row query when the version cell renders `api_url`
        return (experiment_row | other_versions).select_related("working_version").order_by("-version_number")


@waf_allow(WafRule.SizeRestrictions_BODY)
@legacy_web_chat_sunset
@public_chat_rate_limited
@experiment_session_view()
@verify_session_access_cookie
@require_POST
def experiment_session_message(request, team_slug: str, experiment_id: uuid.UUID, session_id: str, version_number: int):
    return _experiment_session_message(request, version_number)


def _blocked_upload_error(request) -> str | None:
    """Returns an error naming the first uploaded file with a blocked extension or content type."""
    for _key, uploaded_files in request.FILES.lists():
        for uploaded_file in uploaded_files:
            if reason := blocked_file_reason(
                filename=uploaded_file.name,
                claimed_type=uploaded_file.content_type,
                content=read_sample(uploaded_file),
            ):
                return f"File '{uploaded_file.name}' was rejected: {reason}"
    return None


def _process_uploaded_files(request, session):
    uploaded_files = request.FILES
    attachments = []
    created_files = []
    for resource_type in ["code_interpreter", "file_search", "ocs_attachments"]:
        if resource_type not in uploaded_files:
            continue

        tool_resource, _created = ChatAttachment.objects.get_or_create(
            chat_id=session.chat_id,
            tool_type=resource_type,
        )

        # Participant uploads within a conversation are message media, regardless of
        # which tool they feed.
        for uploaded_file in uploaded_files.getlist(resource_type):
            new_file = File.objects.create(
                name=uploaded_file.name, file=uploaded_file, team=request.team, purpose=FilePurpose.MESSAGE_MEDIA
            )
            attachments.append(Attachment.from_file(new_file, resource_type, session.id))
            created_files.append(new_file)

        tool_resource.files.add(*created_files)

    return attachments, created_files


def _experiment_session_message(request, version_number: int):
    working_experiment = request.experiment
    session = request.experiment_session

    if working_experiment.is_archived:
        raise PermissionDenied("Cannot chat with an archived experiment.")

    try:
        experiment_version = working_experiment.get_version(version_number)
    except Experiment.DoesNotExist:
        raise Http404() from None

    message_text = request.POST.get("message", "")
    if error := _blocked_upload_error(request):
        return HttpResponseBadRequest(error)
    attachments, created_files = _process_uploaded_files(request, session)

    if not message_text:
        if not attachments:
            return HttpResponseBadRequest("A message or attachment is required.")
        message_text = "Please look at the attachments and respond appropriately"

    result = get_response_for_webchat_task.delay(
        experiment_session_id=session.id,
        experiment_id=experiment_version.id,
        message_text=message_text,
        attachments=[att.model_dump() for att in attachments],
    )
    version_specific_vars = {
        "experiment_version_number": experiment_version.version_number,
    }
    return TemplateResponse(
        request,
        "experiments/chat/experiment_response_htmx.html",
        {
            "experiment": working_experiment,
            "session": session,
            "message_text": message_text,
            "task_id": result.task_id,
            "created_files": created_files,
            **version_specific_vars,
        },
    )


@legacy_web_chat_sunset
@experiment_session_view()
def get_message_response(request, team_slug: str, experiment_id: uuid.UUID, session_id: str, task_id: str):
    experiment = request.experiment
    session = request.experiment_session
    last_message = ChatMessage.objects.filter(chat=session.chat).order_by("-created_at").first()
    message_details = get_message_task_response(task_id)
    if not message_details:
        # don't render empty messages
        return HttpResponse()

    attachments = message_details.pop("attachments", [])
    return TemplateResponse(
        request,
        "experiments/chat/chat_message_response.html",
        {
            "experiment": experiment,
            "session": session,
            "task_id": task_id,
            "message_details": message_details,
            "last_message_datetime": last_message and last_message.created_at,
            "attachments": attachments,
        },
    )


@legacy_web_chat_sunset
@public_chat_rate_limited
@experiment_session_view()
@require_GET
@team_required
def poll_messages(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    user = get_real_user_or_none(request.user)
    if user and request.experiment_session.participant.user != user:
        return HttpResponseForbidden()

    return _poll_messages(request)


def _poll_messages(request):
    params = request.GET.dict()
    since_param = params.get("since")

    since = timezone.now()
    if since_param and since_param != "null":
        try:
            since = datetime.fromisoformat(since_param)
        except ValueError as e:
            logging.exception(f"Unexpected `since` parameter value. Error: {e}")

    messages = (
        ChatMessage.objects.filter(
            message_type=ChatMessageType.AI, chat=request.experiment_session.chat, created_at__gt=since
        )
        .order_by("created_at")
        .all()
    )

    if messages:
        return TemplateResponse(
            request,
            "experiments/chat/system_message.html",
            {
                "messages": [message.content for message in messages],
                "last_message_datetime": messages[0].created_at,
            },
        )
    return HttpResponse()


def _channel_disabled_page(request, disabled_message: str) -> TemplateResponse:
    """The maintenance page shown when the channel a participant is trying to reach is off."""
    return TemplateResponse(
        request,
        "experiments/channel_disabled.html",
        {"disabled_message": disabled_message},
        status=503,
    )


def _disabled_web_channel_response(request) -> TemplateResponse | None:
    """The maintenance page when an admin has switched off the team's web channel, else None.

    Looked up rather than fetched via ``get_team_web_channel``, which is a ``get_or_create``:
    this runs on every anonymous GET of the consent page, so creating here would both write on
    a read and race two first-time loads against ``unique_global_channel_per_team``. A channel
    that does not exist yet cannot be disabled, so its absence is not a refusal.
    """
    web_channel = ExperimentChannel.objects.filter(team=request.team, platform=ChannelPlatform.WEB).first()
    if not (web_channel and web_channel.is_disabled):
        return None
    return _channel_disabled_page(request, web_channel.disabled_reply)


def _resolve_consent_identifier(consent, form, user, team) -> tuple[str, bool]:
    """The participant identifier from a submitted consent form, and whether to verify it.

    When the form captures an identifier we take theirs and verify it. When it does not, the
    field was disabled, so we supply one -- the signed-in user's email, or a fresh anonymous
    identifier -- and there is nothing to verify.
    """
    if consent.capture_identifier:
        return form.cleaned_data.get("identifier", None), True
    if user:
        return user.email, False
    return Participant.create_anonymous(team, ChannelPlatform.WEB).identifier, False


@sunset_view(LEGACY_WEB_CHAT, gone=legacy_web_chat_gone)
@public_chat_rate_limited
@team_required
def start_session_public(request, team_slug: str, experiment_id: uuid.UUID):
    try:
        experiment = get_object_or_404(Experiment, public_id=experiment_id, team=request.team)
    except ValidationError:
        # old links dont have uuids
        raise Http404() from None

    if channel := live_public_channel(experiment):
        return HttpResponseRedirect(channel.public_url)

    experiment_version = resolve_published_or_working(experiment)

    # Checked before the consent form is rendered, so a participant never fills it in only to be
    # refused on submit. The channel is checked again inside start_experiment_session, which is
    # what the except below catches: an admin switching the channel off mid-request should get
    # the same maintenance page, not a 500 on a public URL.
    if disabled_response := _disabled_web_channel_response(request):
        return disabled_response
    try:
        return _run_public_consent_flow(request, team_slug, experiment, experiment_version)
    except ChannelDisabledException as e:
        return _channel_disabled_page(request, e.disabled_message)


def _run_public_consent_flow(request, team_slug: str, experiment, experiment_version):
    """Collect consent if the chatbot asks for it, then start the participant's session."""
    consent = experiment_version.consent_form
    user = get_real_user_or_none(request.user)
    if not consent:
        identifier = user.email if user else str(uuid.uuid4())
        session = WebChannel.start_new_session(
            working_experiment=experiment,
            participant_user=user,
            participant_identifier=identifier,
            timezone=request.session.get("detected_tz", None),
        )
        return _record_consent_and_redirect(team_slug, experiment, session)

    if request.method == "POST":
        form = ConsentForm(consent, request.POST, initial={"identifier": user.email if user else None})
        if form.is_valid():
            identifier, verify_user = _resolve_consent_identifier(consent, form, user, request.team)

            session = WebChannel.start_new_session(
                working_experiment=experiment,
                participant_user=user,
                participant_identifier=identifier,
                timezone=request.session.get("detected_tz", None),
            )
            if verify_user and consent.identifier_type == "email":
                return _verify_user_or_start_session(
                    identifier=identifier,
                    request=request,
                    experiment=experiment,
                    session=session,
                )
            else:
                return _record_consent_and_redirect(team_slug, experiment, session)
    else:
        form = ConsentForm(
            consent,
            initial={
                "experiment_id": experiment_version.id,
                "identifier": user.email if user else None,
            },
        )

    consent_notice = consent.get_rendered_content()
    version_specific_vars = {
        "experiment_name": experiment_version.name,
        "experiment_description": experiment_version.description,
    }
    return TemplateResponse(
        request,
        "experiments/start_experiment_session.html",
        {
            "active_tab": "experiments",
            "experiment": experiment,
            "breadcrumbs": [*chatbot_crumbs(team_slug, experiment), (_("Start Session"), None)],
            "consent_notice": mark_safe(consent_notice),
            "form": form,
            **version_specific_vars,
        },
    )


@xframe_options_exempt
@csrf_exempt
@team_required
def embed_flow_gone(request, *args, **kwargs):
    """410 stub for the legacy embedded chat flow, removed on 2026-08-03.

    Serves both the experiments and chatbots embed URLs. Kept for at least one release
    cycle before the URLs are deleted entirely.
    See https://github.com/dimagi/open-chat-studio/issues/3540

    The old views were `@xframe_options_exempt` + `@csrf_exempt`; the stub keeps both so
    legacy callers see the 410 rather than a blocked iframe or a CSRF 403. `@team_required`
    is kept for the team-auth guard in apps/teams/tests/test_view_auth_guard.py — the stub
    reads no data, but the views it replaces were team-scoped and it costs nothing.
    """
    return HttpResponseGone(
        f"The legacy embedded chat flow was removed on {EMBED_FLOW_REMOVED_ON.isoformat()}. "
        f"Use the Open Chat Studio chat widget instead: {EMBED_FLOW_SUCCESSOR_URL}"
    )


def _verify_user_or_start_session(identifier, request, experiment, session):
    """
    Verifies if the user is allowed to access the chat.

    Process:
    1. If the user is currently logged in, they are considered verified.
    2. If not logged in, check for a session cookie from a prior public chat:
        - The session cookie should contain a `participant_id` field.
        - Match the specified `identifier` to the one of the participant from the session cookie.
        - If the identifiers match, the user previously verified their email and can proceed.
    3. If there is no match or if the session has expired, the user has to verify their email address.
    """
    team_slug = session.team.slug
    if request.user.is_authenticated:
        return _record_consent_and_redirect(team_slug, experiment, session)

    if not session.requires_participant_data():
        return _record_consent_and_redirect(team_slug, experiment, session)

    if session_data := get_chat_session_access_cookie_data(request, fail_silently=True):
        if Participant.objects.filter(
            id=session_data["participant_id"], identifier=identifier, team_id=session.team_id
        ).exists():
            return _record_consent_and_redirect(team_slug, experiment, session)

    token_expiry: datetime = send_chat_link_email(session)
    return TemplateResponse(
        request=request, template="account/participant_email_verify.html", context={"token_expiry": token_expiry}
    )


@sunset_view(LEGACY_WEB_CHAT, gone=legacy_web_chat_gone)
@public_chat_rate_limited
@team_required
def verify_public_chat_token(request, team_slug: str, experiment_id: uuid.UUID, token: str):
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms="HS256")
        session = ExperimentSession.objects.select_related("experiment").get(external_id=claims["session"])
        return _record_consent_and_redirect(team_slug, session.experiment, session)
    except jwt.exceptions.ExpiredSignatureError:
        messages.warning(request=request, message="This link has expired")
        return redirect(reverse("experiments:start_session_public", args=(team_slug, experiment_id)))
    except Exception:
        messages.warning(request=request, message="This link could not be verified")
        return redirect(reverse("experiments:start_session_public", args=(team_slug, experiment_id)))


@require_POST
@permission_required("experiments.download_chats", raise_exception=True)
@login_and_team_required
def generate_chat_export(request, team_slug: str, experiment_id: str):
    timezone = request.session.get("detected_tz", None)
    experiment = get_object_or_404(Experiment, id=experiment_id, team=request.team)
    parsed_url = urlparse(request.htmx.current_url)
    # Empty only for a page loaded before column selection existed; the modal always sends required columns.
    columns = export_column_keys_for_user(request.user, request.POST.getlist("columns") or None)
    filter_params = ExperimentSessionFilter.restrict_params(
        FilterParams.from_query_params(QueryDict(parsed_url.query)), request.user
    )
    task_id = async_export_chat.delay(
        experiment_id=experiment_id, query_params=filter_params.to_query(), time_zone=timezone, columns=columns
    )
    return TemplateResponse(
        request,
        "experiments/components/exports.html",
        {"experiment": experiment, "task_id": task_id, "export_columns": export_columns_for_user(request.user)},
    )


def _record_consent_and_redirect(
    team_slug: str,
    experiment: Experiment,
    experiment_session: ExperimentSession,
):
    # record consent, update status
    experiment_session.consent_date = timezone.now()
    experiment_session.status = SessionStatus.ACTIVE
    experiment_session.save()
    response = HttpResponseRedirect(
        reverse(
            "chatbots:chatbot_chat",
            args=[team_slug, experiment_session.experiment.public_id, experiment_session.external_id],
        )
    )
    return set_session_access_cookie(response, experiment, experiment_session)


@sunset_view(LEGACY_WEB_CHAT, gone=legacy_web_chat_gone)
@public_chat_rate_limited
@experiment_session_view(allowed_states=[SessionStatus.SETUP, SessionStatus.PENDING])
def start_session_from_invite(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    published_version = resolve_published_or_working(request.experiment)
    consent = published_version.consent_form

    initial = {
        "participant_id": request.experiment_session.participant.id,
        "identifier": request.experiment_session.participant.identifier,
    }
    if not request.experiment_session.participant:
        raise Http404()

    if not consent:
        return _record_consent_and_redirect(team_slug, request.experiment, request.experiment_session)

    if request.method == "POST":
        form = ConsentForm(consent, request.POST, initial=initial)
        if form.is_valid():
            return _record_consent_and_redirect(team_slug, request.experiment, request.experiment_session)

    else:
        form = ConsentForm(consent, initial=initial)

    consent_notice = consent.get_rendered_content()
    version_specific_vars = {
        "experiment_name": published_version.name,
        "experiment_description": published_version.description,
    }
    return TemplateResponse(
        request,
        "experiments/start_experiment_session.html",
        {
            "active_tab": "experiments",
            "experiment": published_version,
            "breadcrumbs": [*chatbot_crumbs(team_slug, request.experiment), (_("Start Session"), None)],
            "consent_notice": mark_safe(consent_notice),
            "form": form,
            **version_specific_vars,
        },
    )


def _get_languages_for_chat(session):
    available_language_codes = session.chat.translated_languages
    available_languages = [
        choice for choice in LANGUAGE_CHOICES if choice[0] == "" or choice[0] in available_language_codes
    ]
    translatable_languages = [
        choice for choice in LANGUAGE_CHOICES if choice[0] != "" and choice[0] not in available_language_codes
    ]
    return available_languages, translatable_languages


def _attach_session_chat(messages, session):
    """Reuse the already-loaded session chat so per-message access to `message.chat`
    (e.g. in `get_attached_files`) doesn't trigger a query for each message.
    """
    for message in messages:
        if message.chat_id == session.chat_id:
            message.chat = session.chat


def _add_time_gap_info(messages, gap_threshold_hours=4):
    """
    Add time gap information to messages for display in the template.
    Returns a list of messages with time_gap and time_gap_text attributes added.
    """
    threshold = timedelta(hours=gap_threshold_hours)
    enhanced_messages = []

    for i, message in enumerate(messages):
        # Add gap info attributes
        message.time_gap_text = None

        if i > 0:
            prev_message = messages[i - 1]
            time_diff = message.created_at - prev_message.created_at

            if time_diff > threshold:
                message.time_gap_text = f"{timesince(prev_message.created_at, message.created_at)} later"

        enhanced_messages.append(message)

    return enhanced_messages


def _set_messages_view_push_url(response, request, team_slug, experiment, session_id):
    """The control panel's own filter controls (tag/language) hit `experiment_session_messages_view`
    via htmx, targeting `#messages-container`, not a full navigation. A plain hx-push-url there
    would point the address bar at this component view's own URL, not the session page, so a
    refresh would lose the surrounding page. Push the full session page's URL instead, with the
    same querystring: its own `#messages-container` re-fetches this view on load, so a refresh
    lands back on the same filtered/translated state.
    """
    if not request.htmx:
        return
    session_url = reverse("chatbots:chatbot_session_view", args=[team_slug, experiment.public_id, session_id])
    querystring = request.GET.urlencode()
    response["HX-Push-Url"] = f"{session_url}?{querystring}" if querystring else session_url


def _tag_filter_context_ids(chat, matched_ids: set[int]) -> set[int]:
    """The message immediately before and after each match, so a reviewer can see what was
    said around a tagged message rather than just the tagged message on its own.

    IDs aren't guaranteed contiguous per chat, so this walks the chat's own ordered id list
    rather than doing id +/- 1 arithmetic.
    """
    ordered_ids = list(ChatMessage.objects.filter(chat=chat).order_by("created_at", "id").values_list("id", flat=True))
    context_ids = set()
    for index, message_id in enumerate(ordered_ids):
        if message_id not in matched_ids:
            continue
        if index > 0:
            context_ids.add(ordered_ids[index - 1])
        if index < len(ordered_ids) - 1:
            context_ids.add(ordered_ids[index + 1])
    return context_ids - matched_ids


def _apply_tag_filter(messages_queryset, chat, selected_tags):
    """Narrow the queryset to matched messages plus one message of context on each side."""
    if not selected_tags:
        return messages_queryset, set(), set()
    matched_ids = set(messages_queryset.filter(tags__name__in=selected_tags).distinct().values_list("id", flat=True))
    context_ids = _tag_filter_context_ids(chat, matched_ids)
    return messages_queryset.filter(id__in=matched_ids | context_ids), matched_ids, context_ids


def _mark_tag_context(messages, selected_tags, matched_ids):
    if not selected_tags:
        return
    for message in messages:
        message.is_tag_context = message.id not in matched_ids


def _session_messages_queryset(chat) -> QuerySet:
    """A chat's messages in display order, with everything the message list template reads
    per message (tags, participant data diffs, comments) prefetched to avoid N+1 queries.
    """
    return (
        ChatMessage.objects.filter(chat=chat)
        .order_by("created_at", "id")
        .prefetch_related(
            Prefetch(
                "tagged_items",
                queryset=CustomTaggedItem.objects.select_related("tag", "user"),
                to_attr="prefetched_tagged_items",
            ),
            Prefetch(
                "output_message_trace",
                queryset=Trace.objects.exclude(
                    Q(participant_data_diff__isnull=True) | Q(participant_data_diff=[])
                ).only("id", "participant_data_diff", "output_message_id"),
                to_attr="prefetched_output_traces_with_diff",
            ),
            Prefetch("comments", queryset=UserComment.objects.select_related("user")),
        )
    )


def _build_session_messages_context(request, session, experiment) -> tuple[dict, QuerySet]:
    """Context for a session's message list, at either the full page or the scroll-fragment
    endpoint, plus the underlying (tag-filtered, language-annotated) queryset. The full page
    needs that queryset again for the missing-translations check, a real query the fragment
    endpoint skips, see `_build_full_page_message_context`.
    """
    page = int(request.GET.get("page", 1))
    selected_tags = list(filter(None, request.GET.getlist("tag_filter")))
    language = request.GET.get("language", "")
    show_original_translation = request.GET.get("show_original_translation") == "on" and language
    try:
        highlight_message_id = int(request.GET.get("message_id"))
    except (ValueError, TypeError):
        highlight_message_id = None

    default_message = "(message generated after last translation)"

    messages_queryset = _session_messages_queryset(session.chat)
    messages_queryset, matched_ids, context_ids = _apply_tag_filter(messages_queryset, session.chat, selected_tags)

    if language:
        messages_queryset = messages_queryset.annotate(
            translation=Coalesce(
                KeyTextTransform(language, "translations"),
                Value(default_message),
                output_field=CharField(),
            )
        )
    show_all = request.GET.get("show_all") == "on"
    page_size = 10
    if show_all:
        current_page_messages = list(messages_queryset)
        total_pages = 1
        page_start_index = 1
    else:
        paginator = Paginator(messages_queryset, per_page=page_size, orphans=page_size // 3)

        # on the first load, scroll to the page to focus on a specific message id
        if highlight_message_id and not request.GET.get("page"):
            messages_before = messages_queryset.filter(id__lt=highlight_message_id).count()
            page = (messages_before // page_size) + 1

        # Ensure page is valid
        page = min(page, paginator.num_pages) if paginator.num_pages > 0 else 1
        current_page = paginator.page(page)
        current_page_messages = list(current_page.object_list)
        total_pages = paginator.num_pages
        page_start_index = current_page.start_index()

    _attach_session_chat(current_page_messages, session)

    # Add time gap information to messages
    current_page_messages = _add_time_gap_info(current_page_messages)

    _mark_tag_context(current_page_messages, selected_tags, matched_ids)

    context = {
        "experiment_session": session,
        "experiment": experiment,
        "messages": current_page_messages,
        "page": page,
        "total_pages": total_pages,
        "total_messages": len(messages_queryset),
        "page_size": page_size,
        "prefetch_trigger_index": page_size // 2,
        "page_start_index": page_start_index,
        "selected_tags": selected_tags,
        "tag_match_count": len(matched_ids),
        "tag_context_count": len(context_ids),
        "language": language,
        "available_tags": [t.name for t in Tag.objects.filter(team=request.team, is_system_tag=False).all()],
        "has_missing_translations": False,
        "show_original_translation": show_original_translation,
        "default_message": default_message,
        "highlight_message_id": highlight_message_id,
        "show_moderation_markers": bool(request.team_membership),
    }

    return context, messages_queryset


def _build_full_page_message_context(request, session, messages_queryset, language: str) -> dict:
    """Everything the full session transcript page needs beyond the message list itself: the
    missing-translations check and the control panel's tag list, translation forms, and
    provider/model lookups. Both are real queries the scroll-fragment endpoint skips.
    """
    context = {}
    if language:
        context["has_missing_translations"] = messages_queryset.exclude(
            **{f"translations__{language}__isnull": False}
        ).exists()

    chat_message_content_type = ContentType.objects.get_for_model(ChatMessage)
    all_tags = (
        Tag.objects.filter(
            annotations_customtaggeditem_items__content_type=chat_message_content_type,
            annotations_customtaggeditem_items__object_id__in=Subquery(
                ChatMessage.objects.filter(chat=session.chat).values("id")
            ),
        )
        .annotate(count=Count("annotations_customtaggeditem_items"))
        .distinct()
        .order_by(F("category").asc(nulls_first=True), "name")
    )
    available_languages, translatable_languages = _get_languages_for_chat(session)
    context.update(
        {
            "all_tags": all_tags,
            "available_languages": available_languages,
            "translate_form_all": TranslateMessagesForm(
                team=request.team, translatable_languages=translatable_languages, is_translate_all_form=True
            ),
            "translate_form_remaining": TranslateMessagesForm(
                team=request.team, translatable_languages=translatable_languages, is_translate_all_form=False
            ),
            "default_translation_models_by_providers": get_default_translation_models_by_provider(),
            "llm_provider_models_dict": get_models_by_team_grouped_by_provider(request.team),
        }
    )
    return context


@experiment_session_view()
@verify_session_access_cookie
def experiment_session_messages_view(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    """Full session transcript page."""
    session = request.experiment_session
    experiment = request.experiment
    context, messages_queryset = _build_session_messages_context(request, session, experiment)
    context.update(_build_full_page_message_context(request, session, messages_queryset, context["language"]))
    response = TemplateResponse(request, "experiments/components/session_messages.html", context)
    _set_messages_view_push_url(response, request, team_slug, experiment, session_id)
    return response


@experiment_session_view()
@verify_session_access_cookie
def experiment_session_messages_fragment_view(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    """Scroll-triggered fetch of the next page of messages. Own endpoint rather than a flag on
    the full page view, since it renders a different template with a smaller context, and needs
    none of the control panel's tags/translation-form/provider queries the full page pays for.
    """
    session = request.experiment_session
    context, _messages_queryset = _build_session_messages_context(request, session, request.experiment)
    context["is_fragment"] = True
    return TemplateResponse(request, "experiments/components/session_messages_list.html", context)


@experiment_session_view()
@verify_session_access_cookie
def translate_messages_view(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    session = request.experiment_session
    provider_id = request.POST.get("llm_provider", "")
    model_id = request.POST.get("llm_provider_model", "")
    valid_languages = [choice[0] for choice in LANGUAGE_CHOICES if choice[0]]
    translate_all = request.POST.get("translate_all", "false") == "true"
    if translate_all:
        language = request.POST.get("target_language")
    else:
        language = request.POST.get("language")

    if not language or language not in valid_languages:
        messages.error(request, "No language selected for translation.")
        return redirect_to_messages_view(request, session)
    if not provider_id or not model_id:
        messages.error(request, "No LLM provider model selected.")
        return redirect_to_messages_view(request, session)
    try:
        try:
            llm_provider = LlmProvider.objects.text_generating().get(id=provider_id, team=request.team)
            llm_provider_model = (
                LlmProviderModel.objects.for_team(request.team).chat().get(id=model_id, type=llm_provider.type)
            )
        except (LlmProvider.DoesNotExist, LlmProviderModel.DoesNotExist):
            messages.error(request, "Selected provider or model not found.")
            return redirect_to_messages_view(request, session)

        messages_to_translate = ChatMessage.objects.filter(chat=session.chat).exclude(
            **{f"translations__{language}__isnull": False}
        )
        if not messages_to_translate.exists():
            messages.info(request, "All messages already have translations for this language.")
            return redirect_to_messages_view(request, session)
        translate_messages_with_llm(
            messages=list(messages_to_translate),
            target_language=language,
            llm_provider=llm_provider,
            llm_provider_model=llm_provider_model,
        )
    except Exception as e:
        logging.exception("Error translating messages")
        messages.error(request, f"Translation failed: {e!s}")
        return redirect_to_messages_view(request, session)

    return redirect_to_messages_view(request, session)


def redirect_to_messages_view(request, session):
    url = reverse(
        "experiments:experiment_session_messages_view",
        args=[request.team.slug, session.experiment.public_id, session.external_id],
    )
    params = {}
    search = request.POST.get("search", "").strip()
    show_original_translation = request.POST.get("show_original_translation", "")
    language = request.POST.get("language", "")
    params["language"] = language or request.POST.get("target_language", "")
    if search:
        params["search"] = search
    if show_original_translation:
        params["show_original_translation"] = show_original_translation

    if params:
        url += "?" + urlencode(params)

    return HttpResponseRedirect(url)


@legacy_web_chat_sunset
@public_chat_rate_limited
@experiment_session_view(allowed_states=[SessionStatus.ACTIVE, SessionStatus.SETUP])
@verify_session_access_cookie
@require_POST
def end_experiment(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    experiment_session = request.experiment_session
    experiment_session.update_status(SessionStatus.PENDING_REVIEW, commit=False)
    experiment_session.end(commit=True, trigger_type=StaticTriggerType.CONVERSATION_ENDED_BY_USER)
    return HttpResponseRedirect(reverse("experiments:experiment_review", args=[team_slug, experiment_id, session_id]))


@legacy_web_chat_sunset
@public_chat_rate_limited
@experiment_session_view(allowed_states=[SessionStatus.PENDING_REVIEW])
@verify_session_access_cookie
def experiment_review(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    form = None
    experiment_version = resolve_published_or_working(request.experiment)
    if request.method == "POST":
        # no validation needed
        request.experiment_session.status = SessionStatus.COMPLETE
        request.experiment_session.reviewed_at = timezone.now()
        request.experiment_session.save()
        return HttpResponseRedirect(
            reverse("experiments:experiment_complete", args=[team_slug, experiment_id, session_id])
        )

    version_specific_vars = {
        "experiment_name": experiment_version.name,
    }
    return TemplateResponse(
        request,
        "experiments/experiment_review.html",
        {
            "experiment": request.experiment,
            "experiment_session": request.experiment_session,
            "messages": ChatMessage.objects.filter(chat_id=request.experiment_session.chat_id).all(),
            "active_tab": "experiments",
            "breadcrumbs": [*chatbot_crumbs(team_slug, request.experiment), (_("Review"), None)],
            "form": form,
            "available_tags": [t.name for t in Tag.objects.filter(team=request.team, is_system_tag=False).all()],
            **version_specific_vars,
        },
    )


@legacy_web_chat_sunset
@public_chat_rate_limited
@experiment_session_view(allowed_states=[SessionStatus.COMPLETE])
@verify_session_access_cookie
def experiment_complete(request, team_slug: str, experiment_id: uuid.UUID, session_id: str):
    return TemplateResponse(
        request,
        "experiments/experiment_complete.html",
        {
            "experiment": request.experiment,
            "experiment_session": request.experiment_session,
            "active_tab": "experiments",
            "breadcrumbs": [*chatbot_crumbs(team_slug, request.experiment), (_("Complete"), None)],
        },
    )


@team_required
def download_file(request, team_slug: str, session_id: int, pk: int):
    resource = get_object_or_404(
        File, id=pk, team=request.team, chatattachment__chat__experiment_session__id=session_id
    )
    # An empty FileField (no underlying storage) raises ValueError when opened.
    # Treat this the same as a missing file on disk.
    if not resource.file:
        raise Http404()
    try:
        file = resource.file.open()
        return FileResponse(
            file, as_attachment=True, filename=resource.file.name, content_type=resource.content_type or None
        )
    except (FileNotFoundError, ValueError):
        raise Http404() from None


@team_required
def get_image_html(request, team_slug: str, session_id: int, pk: int):
    """Return HTML for displaying an image attachment."""
    resource = get_object_or_404(
        File, id=pk, team=request.team, chatattachment__chat__experiment_session__id=session_id
    )

    if not resource.is_image:
        raise Http404("File is not an image")

    # Avoid rendering an <img> that points to a File row without underlying
    # storage (would trigger ValueError on download).
    if not resource.file:
        raise Http404("File has no associated content")

    # Generate the image URL
    image_url = reverse("experiments:download_file", args=[team_slug, session_id, pk])

    # Return HTML for the image
    html = format_html(
        '<img src="{}" alt="{}" class="max-w-md max-h-64 rounded border shadow-sm mt-2">', image_url, resource.name
    )

    return HttpResponse(html)


@require_POST
@login_and_team_required
def set_default_experiment(request, team_slug: str, experiment_id: int, version_number: int):
    experiment = get_object_or_404(
        Experiment, working_version_id=experiment_id, version_number=version_number, team=request.team
    )
    publish_version(experiment)
    messages.success(request, f"{experiment.version_display} is now the published version")
    url = (
        reverse(
            "chatbots:single_chatbot_home",
            kwargs={"team_slug": request.team.slug, "experiment_id": experiment_id},
        )
        + "#versions"
    )
    return redirect(url)


@require_POST
@transaction.atomic
@login_and_team_required
def archive_experiment_version(request, team_slug: str, experiment_id: int, version_number: int):
    """
    Archives a single released version of an experiment, unless it's the default version
    """
    experiment = get_object_or_404(
        Experiment, working_version_id=experiment_id, version_number=version_number, team=request.team
    )
    url = (
        reverse(
            "chatbots:single_chatbot_home",
            kwargs={"team_slug": request.team.slug, "experiment_id": experiment_id},
        )
        + "#versions"
    )
    if experiment.is_default_version:
        messages.error(request, "The published version cannot be archived")
        return redirect(url)
    experiment.archive()
    messages.success(request, f"{experiment.version_display} archived")
    return redirect(url)


@require_POST
@transaction.atomic
@login_and_team_required
@permission_required("experiments.change_experiment", raise_exception=True)
def unarchive_experiment_version(request, team_slug: str, experiment_id: int, version_number: int):
    """
    Restores an archived version of an experiment.
    """
    # get_all(), since the default manager filters archived rows out.
    experiment = get_object_or_404(
        Experiment.objects.get_all().select_related("working_version"),
        working_version_id=experiment_id,
        version_number=version_number,
        team=request.team,
        is_archived=True,
    )
    # Restoring a version of an archived chatbot would leave a live version hanging off an
    # archived working version. Same rule as reverting (see `revert_chatbot_version`).
    if experiment.working_version.is_archived:
        raise PermissionDenied("Unable to unarchive a version of an archived chatbot.")
    experiment.unarchive()
    return redirect(
        reverse(
            "chatbots:single_chatbot_home",
            kwargs={"team_slug": request.team.slug, "experiment_id": experiment_id},
        )
        + "#versions"
    )


@require_POST
@transaction.atomic
@login_and_team_required
def update_version_description(request, team_slug: str, experiment_id: int, version_number: int):
    experiment = get_object_or_404(
        Experiment, working_version_id=experiment_id, version_number=version_number, team=request.team
    )
    experiment.version_description = request.POST.get("description", "").strip()
    experiment.save()

    return HttpResponse()


@login_and_team_required
def get_release_status_badge(request, team_slug: str, experiment_id: int):
    experiment = get_object_or_404(
        Experiment.objects.select_related(
            "consent_form",
            "synthetic_voice",
            "voice_provider",
            "trace_provider",
            "pipeline",
        ).prefetch_related("static_triggers", "timeout_triggers", "scheduled_triggers"),
        id=experiment_id,
        team=request.team,
    )
    context = {"has_changes": experiment.compare_with_latest(), "experiment": experiment}
    return render(request, "experiments/components/unreleased_badge.html", context)


@cache_control(max_age=settings.EXPERIMENT_TREND_CACHE_TIMEOUT, private=True)
@cache_page(settings.EXPERIMENT_TREND_CACHE_TIMEOUT)
@require_GET
@login_and_team_required
@permission_required("experiments.view_experiment")
def trends_data(request, team_slug: str, experiment_id: int):
    """
    Returns JSON data for the experiment's trend barchart chart.
    """
    experiment = get_object_or_404(Experiment.objects.filter(team=request.team), id=experiment_id)
    try:
        successes, errors = experiment.get_trend_data()
    except Exception:
        logging.exception(f"Error loading barchart data for experiment {experiment_id}")
        return JsonResponse({"error": "Failed to load barchart data", "datasets": []}, status=500)
    data = {"successes": successes, "errors": errors}
    return JsonResponse({"trends": data})


@require_GET
@login_and_team_required
@permission_required("experiments.view_experiment")
def get_experiment_version_names(request, team_slug: str, experiment_id: int):
    """
    Returns JSON data for the filters widget
    """
    experiment = get_object_or_404(Experiment.objects.filter(team=request.team), id=experiment_id)
    try:
        version_names = Experiment.objects.get_version_names(experiment.team, working_version=experiment)
    except Exception:
        logging.exception(f"Error loading version names for experiment {experiment_id}")
        return JsonResponse({"error": "Failed to load barchart data", "datasets": []}, status=500)
    return JsonResponse({"version_names": version_names})
