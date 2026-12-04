from __future__ import annotations

import base64
import json
import logging
import secrets
import uuid
from datetime import UTC, datetime
from functools import cached_property
from typing import Self, cast
from uuid import uuid4

import markdown
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, validate_email
from django.db import models, transaction
from django.db.models import (
    Case,
    Count,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    When,
    functions,
)
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from django_cryptography.fields import encrypt
from field_audit import audit_fields
from field_audit.models import AuditAction, AuditingManager

from apps.chat.exceptions import ModelRefusedTurnError, ProviderConfigurationError
from apps.chat.models import Chat, ChatMessage, ChatMessageType
from apps.chatbots.version_resolver import resolve_published_or_working
from apps.events.versioning import TriggerSyncMode, sync_triggers
from apps.experiments import model_audit_fields
from apps.experiments.exceptions import ChannelAlreadyUtilizedException
from apps.experiments.versioning import VersionDetails, VersionField, VersionsMixin, VersionsObjectManagerMixin, differs
from apps.generics.chips import Chip
from apps.generics.components import render_component
from apps.moderation.enforcement import is_participant_blocked
from apps.service_providers.tracing import TraceInfo, TracingService
from apps.service_providers.tracing.base import SpanNotificationConfig
from apps.teams.models import BaseTeamModel, Team
from apps.teams.utils import current_team, get_slug_for_team
from apps.trace.models import Trace, TraceStatus, participant_data_from_trace
from apps.utils.deletion import (
    get_related_experiment_versions_queryset,
    get_related_pipeline_nodes_queryset,
    has_related_pipeline_references,
)
from apps.utils.fields import SanitizedJSONField
from apps.utils.models import BaseModel, UpdatedAtOnPartialSaveMixin
from apps.utils.time import seconds_to_human
from apps.web.dynamic_filters.datastructures import ColumnFilterData, FilterParams
from apps.web.meta import absolute_url

log = logging.getLogger("ocs.experiments")


class VersionFieldDisplayFormatters:
    """A collection of formatters that are used for displaying version fields"""

    @staticmethod
    def format_tools(tools: set) -> str:
        return ", ".join([AgentTools(tool).label for tool in tools])

    @staticmethod
    def yes_no(value: bool) -> str:
        return "Yes" if value else "No"

    @staticmethod
    def format_array_field(arr: list) -> str:
        return ", ".join([entry for entry in arr])

    @staticmethod
    def format_trigger(triggers) -> str:
        if isinstance(triggers, VersionField):
            triggers = triggers.raw_value
        if not isinstance(triggers, list):
            triggers = [triggers]
        result_strings = []
        for field in triggers:
            if isinstance(field, VersionField):
                field = field.raw_value
            static_trigger = getattr(field, "raw_value", field)
            string = "If"
            if static_trigger.trigger_type == "TimeoutTrigger":
                seconds = seconds_to_human(static_trigger.delay)
                string = f"{string} no response for {seconds}"
            elif static_trigger.trigger_type == "ScheduledTrigger":
                scheduled = f"{static_trigger.trigger_date} {static_trigger.trigger_time} ({static_trigger.timezone})"
                string = f"{string} {scheduled}"
            else:
                string = f"{string} {static_trigger.get_type_display().lower()}"
            trigger_action = static_trigger.action.get_action_type_display().lower()
            result_strings.append(f"{string} then {trigger_action}")
        return "; ".join(result_strings) if result_strings else "No triggers found"

    @staticmethod
    def format_pipeline(pipeline) -> str:
        if not pipeline:
            return ""
        return render_component("ui.chip", chip=Chip(label=str(pipeline), url=pipeline.get_absolute_url()))

    @staticmethod
    def format_wiring(wiring: set[tuple[str, str, str, str]]) -> str:
        """A pipeline's wires as ``source.handle -> target.handle`` lines, one per wire.

        Sorted, because the wiring is a set and the comparison UI diffs these strings: an
        unstable order would show every wire as changed whenever any one of them did.
        """
        return "\n".join(sorted(f"{source}.{out} -> {target}.{into}" for source, out, target, into in wiring))

    @staticmethod
    def format_custom_action_operation(op) -> str:
        action = op.custom_action
        op_details = action.get_operations_by_id().get(op.operation_id)
        return f"{action.name}: {op_details}"


class PromptObjectManager(AuditingManager):
    pass


class ExperimentObjectManager(VersionsObjectManagerMixin, AuditingManager):
    def get_version_names(self, team, working_version=None) -> list[str]:
        qs = self.get_queryset().filter(team=team)
        if working_version:
            qs = qs.filter(working_version=working_version)
            nums = qs.order_by("-version_number").values_list("version_number", flat=True).distinct()
            return [f"v{working_version.version_number}"] + [f"v{n}" for n in nums]
        # team-wide distinct version numbers (stable, sorted)
        nums = qs.order_by("-version_number").values_list("version_number", flat=True).distinct()
        return [f"v{n}" for n in nums]


class SourceMaterialObjectManager(VersionsObjectManagerMixin, AuditingManager):
    pass


class ConsentFormObjectManager(VersionsObjectManagerMixin, AuditingManager):
    pass


class SyntheticVoiceObjectManager(AuditingManager):
    pass


class PromptBuilderHistory(BaseTeamModel):
    """
    History entries for the prompt builder
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    history = SanitizedJSONField()

    def __str__(self) -> str:
        return str(self.history)


@audit_fields(*model_audit_fields.SOURCE_MATERIAL_FIELDS, audit_special_queryset_writes=True)
class SourceMaterial(BaseTeamModel, VersionsMixin):
    """
    Some Source Material on a particular topic.
    """

    # Null when created by a client-credentials (machine) API token, which has no user.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True)
    topic = models.CharField(max_length=50)
    description = models.TextField(null=True, default="", verbose_name="A longer description of the source material.")  # noqa DJ001
    material = models.TextField()
    working_version = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="versions",
    )
    is_archived = models.BooleanField(default=False)
    objects = SourceMaterialObjectManager()

    class Meta:
        ordering = ["topic"]

    def __str__(self):
        return self.topic

    def get_absolute_url(self):
        return reverse("experiments:source_material_edit", args=[get_slug_for_team(self.team_id), self.id])

    def get_related_nodes_queryset(self) -> models.QuerySet:
        return get_related_pipeline_nodes_queryset(self, "source_material")

    def get_related_experiments_queryset(self) -> models.QuerySet:
        return get_related_experiment_versions_queryset(self, "source_material")

    @transaction.atomic()
    def archive(self) -> bool:
        """Mirrors Collection.archive()'s in-use guard."""
        if has_related_pipeline_references(self, "source_material"):
            return False
        super().archive()
        return True

    def _get_version_details(self) -> VersionDetails:
        return VersionDetails(
            instance=self,
            fields=[
                VersionField(name="topic", raw_value=self.topic),
                VersionField(name="description", raw_value=self.description),
                VersionField(name="material", raw_value=self.material),
            ],
        )


@audit_fields(*model_audit_fields.CONSENT_FORM_FIELDS, audit_special_queryset_writes=True)
class ConsentForm(BaseTeamModel, VersionsMixin):
    """
    Custom markdown consent form to be used by experiments.
    """

    objects = ConsentFormObjectManager()
    name = models.CharField(max_length=128)
    consent_text = models.TextField(help_text="Custom markdown text")
    capture_identifier = models.BooleanField(default=True)
    identifier_label = models.CharField(max_length=200, default="Email Address")
    identifier_type = models.CharField(choices=(("email", "Email"), ("text", "Text")), default="email", max_length=16)
    is_default = models.BooleanField(default=False, editable=False)
    confirmation_text = models.CharField(
        null=False,
        default="Respond with '1' if you agree",
        help_text=("Use this text to tell the user to respond with '1' in order to give their consent"),
    )
    working_version = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="versions",
    )
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["team_id", "is_default"],
                name="unique_default_consent_form_per_team",
                condition=Q(is_default=True),
            ),
        ]

    @classmethod
    def get_default(cls, team):
        return cls.objects.working_versions_queryset().get(team=team, is_default=True)

    def __str__(self):
        return self.name

    def get_rendered_content(self):
        return markdown.markdown(self.consent_text)

    def get_absolute_url(self):
        return reverse("experiments:consent_edit", args=[get_slug_for_team(self.team_id), self.id])

    @transaction.atomic()
    def archive(self) -> bool:
        """Archive the form and move its chatbots onto the team's default. The default itself is refused."""
        if self.is_default:
            return False
        super().archive()
        consent_form_id = ConsentForm.objects.filter(team_id=self.team_id, is_default=True).values("id")[:1]
        self.experiments.update(consent_form_id=Subquery(consent_form_id), audit_action=AuditAction.AUDIT)
        return True

    def create_new_version(self, save=True):  # ty: ignore[incompatible-method-override]
        new_version = super().create_new_version(save=False)
        new_version.is_default = False
        new_version.save()
        return new_version

    def get_fields_to_exclude(self):
        return [*super().get_fields_to_exclude(), "is_default"]

    def _get_version_details(self) -> VersionDetails:
        return VersionDetails(
            instance=self,
            fields=[
                VersionField(name="name", raw_value=self.name),
                VersionField(name="consent_text", raw_value=self.consent_text),
                VersionField(name="capture_identifier", raw_value=self.capture_identifier),
                VersionField(name="identifier_label", raw_value=self.identifier_label),
                VersionField(name="identifier_type", raw_value=self.identifier_type),
                VersionField(name="confirmation_text", raw_value=self.confirmation_text),
            ],
        )


@audit_fields(*model_audit_fields.SYNTHETIC_VOICE_FIELDS, audit_special_queryset_writes=True)
class SyntheticVoice(BaseModel):
    """
    A synthetic voice as per the service documentation. This is used when synthesizing responses for an experiment

    See AWS' docs for all available voices
    https://docs.aws.amazon.com/polly/latest/dg/voicelist.html
    """

    GENDERS = (
        ("male", "Male"),
        ("female", "Female"),
        ("male (child)", "Male (Child)"),
        ("female (child)", "Female (Child)"),
    )

    AWS = "AWS"
    Azure = "Azure"
    OpenAI = "OpenAI"
    OpenAIVoiceEngine = "OpenAIVoiceEngine"
    ElevenLabs = "ElevenLabs"
    Intron = "Intron"
    MiniMax = "MiniMax"

    SERVICES = (
        ("AWS", AWS),
        ("Azure", Azure),
        ("OpenAI", OpenAI),
        ("OpenAIVoiceEngine", OpenAIVoiceEngine),
        ("ElevenLabs", ElevenLabs),
        ("Intron", Intron),
        ("MiniMax", MiniMax),
    )
    TEAM_SCOPED_SERVICES = [OpenAIVoiceEngine, ElevenLabs, Intron, MiniMax]

    objects = SyntheticVoiceObjectManager()
    name = models.CharField(
        max_length=128, help_text="The name of the synthetic voice, as per the documentation of the service"
    )
    external_id = models.CharField(  # noqa: DJ001 - null needed for conditional UniqueConstraint
        max_length=128,
        null=True,
        blank=True,
        help_text="Provider-specific voice identifier when it differs from the display name",
    )
    neural = models.BooleanField(default=False, help_text="Indicates whether this voice is a neural voice")
    language = models.CharField(null=False, blank=False, max_length=64, help_text="The language this voice is for")
    language_code = models.CharField(
        null=False, blank=False, max_length=32, help_text="The language code this voice is for"
    )

    gender = models.CharField(
        null=False, blank=True, choices=GENDERS, max_length=14, help_text="The gender of this voice"
    )
    service = models.CharField(
        null=False, blank=False, choices=SERVICES, max_length=17, help_text="The service this voice is from"
    )
    voice_provider = models.ForeignKey(
        "service_providers.VoiceProvider", verbose_name=gettext("Team"), on_delete=models.CASCADE, null=True
    )
    file = models.ForeignKey("files.File", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "language_code", "language", "gender", "neural", "service", "voice_provider"],
                condition=Q(external_id__isnull=True),
                name="unique_voice_metadata_for_legacy_providers",
            ),
            models.UniqueConstraint(
                fields=["external_id", "service", "voice_provider"],
                condition=Q(external_id__isnull=False),
                name="unique_external_id_per_service_provider",
            ),
        ]

    def clean(self):
        super().clean()
        if self.service == self.ElevenLabs and not self.external_id:
            raise ValidationError({"external_id": "ElevenLabs voices require an external_id."})

    def get_gender(self):
        # This is a bit of a hack to display the gender on the admin screen. Directly calling gender doesn't work
        return self.gender

    def __str__(self):
        prefix = "*" if self.neural else ""
        display_str = f"{prefix}{self.name}"
        if self.gender:
            display_str = f"{self.gender}: {display_str}"
        if self.language:
            display_str = f"{self.language}, {display_str}"
        return display_str

    @staticmethod
    def get_for_team(team: Team, exclude_services=None) -> list[SyntheticVoice]:
        """Returns a queryset for this team comprising of all general synthetic voice records and those exclusive
        to this team. Any services specified by `exclude_services` will be excluded from the final result"""
        exclude_services = exclude_services or []
        general_services = ~Q(service__in=SyntheticVoice.TEAM_SCOPED_SERVICES) & Q(voice_provider__isnull=True)
        team_services = Q(voice_provider__team=team)
        return SyntheticVoice.objects.filter(general_services | team_services, ~Q(service__in=exclude_services))


class VoiceResponseBehaviours(models.TextChoices):
    ALWAYS = "always", gettext("Always")
    RECIPROCAL = "reciprocal", gettext("Reciprocal")
    NEVER = "never", gettext("Never")


class BuiltInTools(models.TextChoices):
    WEB_SEARCH = "web-search", gettext("Web Search")
    CODE_EXECUTION = "code-execution", gettext("Code Execution")

    @classmethod
    def get_provider_specific_tools(cls):
        return {
            "openai": [cls.WEB_SEARCH, cls.CODE_EXECUTION],
            "anthropic": [cls.WEB_SEARCH],
            # "google": [cls.WEB_SEARCH, cls.CODE_EXECUTION], commenting it for now until tools work for gemini
        }

    @classmethod
    def choices_for_provider(cls, provider_type: str):
        tools = cls.get_provider_specific_tools().get(provider_type.lower(), [])
        return [(tool, cls(tool).label) for tool in tools]

    @classmethod
    def get_tool_configs_by_provider(cls):
        return {
            "anthropic": {
                cls.WEB_SEARCH: [
                    {
                        "name": "allowed_domains",
                        "type": "expandable_text",
                        "label": "Allowed Domains",
                        "helpText": (
                            "Only search these domains (e.g. example.com or example.com/blog). "
                            "Separate entries with newlines."
                        ),
                    },
                    {
                        "name": "blocked_domains",
                        "type": "expandable_text",
                        "label": "Blocked Domains",
                        "helpText": "Exclude these domains from search. Separate entries with newlines.",
                    },
                ],
            }
        }


class AgentTools(models.TextChoices):
    RECURRING_REMINDER = "recurring-reminder", gettext("Recurring Reminder")
    ONE_OFF_REMINDER = "one-off-reminder", gettext("One-off Reminder")
    DELETE_REMINDER = "delete-reminder", gettext("Delete Reminder")
    MOVE_SCHEDULED_MESSAGE_DATE = "move-scheduled-message-date", gettext("Move Reminder Date")
    UPDATE_PARTICIPANT_DATA = "update-user-data", gettext("Update Participant Data")
    APPEND_TO_PARTICIPANT_DATA = "append-to-participant-data", gettext("Append to Participant Data")
    INCREMENT_COUNTER = "increment-counter", gettext("Increment Counter")
    ATTACH_MEDIA = "attach-media", gettext("Attach Media")
    END_SESSION = "end-session", gettext("End Session")
    SEARCH_INDEX = "file-search", gettext("File Search")
    SEARCH_INDEX_BY_ID = "file-search-by-index", gettext("File Search by index ID")
    SET_SESSION_STATE = "set-session-state", gettext("Set Session State")
    GET_SESSION_STATE = "get-session-state", gettext("Get Session State")
    APPEND_TO_SESSION_STATE = "append-to-session-state", gettext("Append to Session State")
    INCREMENT_SESSION_STATE_COUNTER = "increment-session-state-counter", gettext("Increment Session State Counter")
    CALCULATOR = "calculator", gettext("Calculator")
    ATTACH_CARD = "attach-card", gettext("Attach Card (CommCare Connect)")

    @classmethod
    def reminder_tools(cls) -> list[Self]:
        return cast(
            "list[Self]",
            [cls.RECURRING_REMINDER, cls.ONE_OFF_REMINDER, cls.DELETE_REMINDER, cls.MOVE_SCHEDULED_MESSAGE_DATE],
        )

    @staticmethod
    def user_tool_choices(include_end_session: bool = True) -> list[tuple]:
        """Returns the set of tools that a user should be able to attach to the bot"""
        excluded_tools = [AgentTools.ATTACH_MEDIA, AgentTools.SEARCH_INDEX, AgentTools.SEARCH_INDEX_BY_ID]
        if not include_end_session:
            excluded_tools.append(AgentTools.END_SESSION)
        return [(tool.value, tool.label) for tool in AgentTools if tool not in excluded_tools]


@audit_fields(*model_audit_fields.EXPERIMENT_FIELDS, audit_special_queryset_writes=True)
class Experiment(BaseTeamModel, VersionsMixin):
    """
    An experiment combines a chatbot prompt, a safety prompt, and source material.
    Each experiment can be run as a chatbot.
    """

    # 0 is a reserved version number, meaning the default version
    DEFAULT_VERSION_NUMBER = 0
    TREND_CACHE_KEY_TEMPLATE = "experiment_trend_data_{experiment_id}"

    # ``get_absolute_url`` deep-links a snapshot into the versions tab, so callers may
    # link straight to a version number.
    has_version_specific_url = True

    # Every concrete model field must appear in exactly one of the two sets below
    # (enforced by a guard test). Version creation clones the whole row, so a new
    # field is versioned content unless it is explicitly classified as identity/state.
    VERSIONED_CONTENT_FIELDS = frozenset(
        {
            "name",
            "description",
            "pipeline",
            "seed_message",
            "unavailable_message",
            "consent_form",
            "voice_provider",
            "synthetic_voice",
            "conversational_consent_enabled",
            "voice_response_behaviour",
            "echo_transcript",
            "trace_provider",
            "trace_sample_rate",
            "participant_allowlist",
            "file_uploads_enabled",
        }
    )
    """The versioned snapshot: fields cloned into a version on publish, and the
    surface a revert copies from a version back onto the working row."""

    VERSION_IDENTITY_FIELDS = frozenset(
        {
            "id",
            "team",
            "owner",
            "public_id",
            "created_at",
            "updated_at",
            "working_version",
            "version_number",
            "is_default_version",
            "is_archived",
            "version_description",
            "create_version_task_id",
            "cloned_from",
        }
    )
    """Row identity, version bookkeeping, and lifecycle/admin state: fixed up after
    cloning (or owned by a single row) and never copied between rows in a family."""

    # Null for a chatbot created by a client-credentials (machine) token, which has no user.
    # ``CASCADE`` is retained deliberately: nullable permits an ownerless row, it does not change
    # what happens when an owner *is* deleted.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True)
    name = models.CharField(max_length=128)
    description = models.TextField(null=True, default="", verbose_name="A longer description of the experiment.")  # noqa DJ001
    pipeline = models.ForeignKey(
        "pipelines.Pipeline",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Pipeline",
    )

    seed_message = models.TextField(
        blank=True,
        default="",
        help_text="If set, send this message to the bot when the session starts, "
        "and prompt the user with the initial response.",
    )
    unavailable_message = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="Sent after the default error reply when the chatbot cannot respond, "
        "for example when its LLM provider is unavailable.",
    )
    public_id = models.UUIDField(default=uuid.uuid4, unique=True)
    consent_form = models.ForeignKey(
        ConsentForm,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="experiments",
        help_text="Consent form content to show to users before participation in experiments.",
    )
    voice_provider = models.ForeignKey(
        "service_providers.VoiceProvider",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Voice Provider",
    )
    synthetic_voice = models.ForeignKey(
        SyntheticVoice, null=True, blank=True, related_name="experiments", on_delete=models.SET_NULL
    )
    conversational_consent_enabled = models.BooleanField(
        default=False,
        help_text=(
            "If enabled, the consent form will be sent at the start of a conversation for external channels. Note: "
            "This requires the experiment to have a seed message."
        ),
    )
    voice_response_behaviour = models.CharField(
        max_length=10,
        choices=VoiceResponseBehaviours.choices,
        default=VoiceResponseBehaviours.RECIPROCAL,
        help_text="This tells the bot when to reply with voice messages",
    )
    echo_transcript = models.BooleanField(
        default=True,
        help_text=("Whether or not the bot should tell the user what it heard when the user sends voice messages"),
    )
    trace_provider = models.ForeignKey(
        "service_providers.TraceProvider", on_delete=models.SET_NULL, null=True, blank=True
    )
    trace_sample_rate = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text="Overrides the trace provider's sample rate for this chatbot. Leave blank to use the "
        "provider's own setting.",
    )
    participant_allowlist = ArrayField(models.CharField(max_length=128), default=list, blank=True)

    # Versioning fields
    working_version = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="versions",
    )
    version_number = models.PositiveIntegerField(default=1)
    is_default_version = models.BooleanField(default=False)
    is_archived = models.BooleanField(default=False)
    version_description = models.TextField(
        blank=True,
        default="",
    )
    create_version_task_id = models.CharField(max_length=128, blank=True)
    # Set on a working chatbot made with "Copy"; versions and other chatbots leave it empty.
    cloned_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="copies",
    )
    file_uploads_enabled = models.BooleanField(
        default=False,
        help_text="Enables file attachments in the web chat interface.",
    )
    objects = ExperimentObjectManager()

    class Meta:
        ordering = ["name"]
        permissions = [
            ("invite_participants", "Invite experiment participants"),
            ("download_chats", "Download experiment chats"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["is_default_version", "working_version"],
                condition=Q(is_default_version=True),
                name="unique_default_version_per_experiment",
            ),
            models.UniqueConstraint(
                fields=["version_number", "working_version"],
                condition=Q(working_version__isnull=False),
                name="unique_version_number_per_experiment",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "is_archived", "working_version"]),
        ]

    def __str__(self):
        if self.working_version_id is None:
            return self.name
        return f"{self.name} ({self.version_display})"

    def save(self, *args, **kwargs):
        if self.working_version_id is None and self.is_default_version is True:
            raise ValueError("A working experiment cannot be a default version")
        return super().save(*args, **kwargs)

    def get_absolute_url(self):
        if self.is_a_version:
            url = reverse(
                "chatbots:single_chatbot_home", args=[get_slug_for_team(self.team_id), self.working_version_id]
            )
            return f"{url}?version_id={self.version_number}#versions"
        return reverse("chatbots:single_chatbot_home", args=[get_slug_for_team(self.team_id), self.id])

    def get_version(self, version: int) -> Experiment:
        """
        Returns the version of this experiment family matching `version`. If `version` is 0, the default version is
        returned.
        """
        working_version = self.get_working_version()
        if version == self.DEFAULT_VERSION_NUMBER:
            return resolve_published_or_working(working_version)
        elif working_version.version_number == version:
            return working_version
        return working_version.versions.get(version_number=version)

    @property
    def event_triggers(self):
        return [*self.timeout_triggers.all(), *self.static_triggers.all(), *self.scheduled_triggers.all()]

    @property
    def version_display(self) -> str:
        if self.is_working_version:
            return ""
        return f"v{self.version_number}"

    @property
    def trends_cache_key(self) -> str:
        return self.TREND_CACHE_KEY_TEMPLATE.format(experiment_id=self.id)

    def as_chip(self) -> Chip:
        label = self.name
        if self.is_archived:
            label = f"{label} (archived)"
        return Chip(label=label, url=self.get_absolute_url())

    def as_experiment_chip(self) -> Chip:
        """Returns a link to the (legacy) experiment home page"""
        return self.as_chip()

    def as_chatbot_chip(self) -> Chip:
        """Returns a link to the chatbot home page"""
        label = self.name
        if self.is_archived:
            label = f"{label} (archived)"
        url = reverse("chatbots:single_chatbot_home", args=[get_slug_for_team(self.team_id), self.id])
        return Chip(label=label, url=url)

    def get_trend_data(self) -> tuple[list, list]:
        """
        Get the error/success trends across all versions in this experiment's version family.
        Returns two lists: successes and errors, each containing the count of successful and error traces
        for each hour in the last 24 hours.
        """
        to_date = timezone.now()
        from_date = to_date - timezone.timedelta(hours=24)

        # Get error counts for each hour bucket
        error_trend = {}
        success_trend = {}

        trace_counts = (
            Trace.objects.filter(
                Q(experiment__working_version_id=self.id) | Q(experiment_id=self.id),
                timestamp__gte=from_date,
                timestamp__lte=to_date,
            )
            .annotate(hour_bucket=functions.TruncHour("timestamp", tzinfo=UTC))
            .values("hour_bucket")
            .annotate(
                error_count=Count(Case(When(status=TraceStatus.ERROR, then=1))),
                success_count=Count(Case(When(status=TraceStatus.SUCCESS, then=1))),
            )
        )

        for trace in trace_counts:
            error_trend[trace["hour_bucket"]] = trace["error_count"]
            success_trend[trace["hour_bucket"]] = trace["success_count"]

        # Create ordered list with zero-filled gaps
        hour_buckets = []
        current = from_date.replace(minute=0, second=0, microsecond=0)
        end = to_date.replace(minute=0, second=0, microsecond=0)

        while current <= end:
            hour_buckets.append(current)
            current += timezone.timedelta(hours=1)

        successes = [success_trend.get(bucket, 0) for bucket in hour_buckets]
        errors = [error_trend.get(bucket, 0) for bucket in hour_buckets]
        return successes, errors

    @classmethod
    def get_bulk_trend_data(cls, experiment_ids: list[int]) -> dict[int, tuple[list, list]]:
        """
        Get error/success trends for multiple experiments in a single DB query.

        Returns a dict mapping each experiment ID to (successes, errors) lists,
        each containing the hourly counts for the last 24 hours.
        """
        if not experiment_ids:
            return {}

        to_date = timezone.now()
        from_date = to_date - timezone.timedelta(hours=24)

        # Build ordered hour buckets for the 24-hour window (shared across all experiments)
        hour_buckets = []
        current = from_date.replace(minute=0, second=0, microsecond=0)
        end = to_date.replace(minute=0, second=0, microsecond=0)
        while current <= end:
            hour_buckets.append(current)
            current += timezone.timedelta(hours=1)

        # Single query: annotate each trace with its root experiment ID, then group
        trace_counts = (
            Trace.objects.filter(
                Q(experiment__working_version_id__in=experiment_ids) | Q(experiment_id__in=experiment_ids),
                timestamp__gte=from_date,
                timestamp__lte=to_date,
            )
            .annotate(
                root_experiment_id=Case(
                    When(experiment__working_version_id__isnull=False, then=F("experiment__working_version_id")),
                    default=F("experiment_id"),
                ),
                hour_bucket=functions.TruncHour("timestamp", tzinfo=UTC),
            )
            .values("root_experiment_id", "hour_bucket")
            .annotate(
                error_count=Count(Case(When(status=TraceStatus.ERROR, then=1))),
                success_count=Count(Case(When(status=TraceStatus.SUCCESS, then=1))),
            )
        )

        # Organize results per experiment
        per_experiment: dict[int, dict] = {}
        for row in trace_counts:
            eid = row["root_experiment_id"]
            if eid not in per_experiment:
                per_experiment[eid] = {"error": {}, "success": {}}
            per_experiment[eid]["error"][row["hour_bucket"]] = row["error_count"]
            per_experiment[eid]["success"][row["hour_bucket"]] = row["success_count"]

        result = {}
        for eid in experiment_ids:
            exp_data = per_experiment.get(eid, {})
            error_trend = exp_data.get("error", {})
            success_trend = exp_data.get("success", {})
            result[eid] = (
                [success_trend.get(bucket, 0) for bucket in hour_buckets],
                [error_trend.get(bucket, 0) for bucket in hour_buckets],
            )
        return result

    def traces_url(self) -> str:
        """
        Returns a URL to the traces page, filtered to show only traces for this experiment.
        """
        experiment_filter = ColumnFilterData(column="experiment", operator="any of", value=json.dumps([self.id]))

        versions_to_include = [f"v{n}" for n in range(1, self.version_number + 1)]
        versions_filter = ColumnFilterData(column="versions", operator="any of", value=json.dumps(versions_to_include))

        filter_params = FilterParams(column_filters=[experiment_filter, versions_filter])
        return (
            reverse("trace:home", kwargs={"team_slug": get_slug_for_team(self.team_id)})
            + "?"
            + filter_params.to_query()
        )

    @property
    def trace_service(self):
        if self.trace_provider:
            return self.trace_provider.get_service(sample_rate=self.trace_sample_rate)
        return None

    def get_api_url(self):
        if self.is_working_version:
            return absolute_url(reverse("api:openai-chat-completions", args=[self.public_id]))
        else:
            working_version = self.working_version
            return absolute_url(
                reverse("api:openai-chat-completions-versioned", args=[working_version.public_id, self.version_number])
            )

    @property
    def api_url(self):
        return self.get_api_url()

    # `create_version_task_id` doubles as a lock guarding all long-running version
    # operations (publish, revert): non-empty means an operation is in flight.

    @property
    def version_operation_in_progress(self) -> bool:
        return bool(self.create_version_task_id)

    def acquire_version_operation_lock(self, task_id: str) -> bool:
        """Atomically claim the version-operation lock for `task_id`.

        Returns False when another version operation is already in flight.
        """
        acquired = (
            Experiment.objects.get_all()
            .filter(id=self.id, create_version_task_id="")
            .update(create_version_task_id=task_id, audit_action=AuditAction.AUDIT)
            == 1
        )
        if acquired:
            self.create_version_task_id = task_id
        return acquired

    @classmethod
    def release_version_operation_lock(cls, experiment_id: int):
        cls.objects.get_all().filter(id=experiment_id).update(create_version_task_id="", audit_action=AuditAction.AUDIT)

    @transaction.atomic()
    def create_new_version(  # ty: ignore[incompatible-method-override]
        self,
        version_description: str | None = None,
        make_default: bool = False,
        is_copy: bool = False,
        name: str | None = None,
    ):
        """
        Creates a copy of an experiment as a new version of the original experiment.
        """
        if make_default and is_copy:
            raise ValueError("Cannot make a copy of an experiment the default version")

        version_number = self.version_number
        if not is_copy:
            self.version_number = version_number + 1
            self.save(update_fields=["version_number"])

        # Fetch a new instance so the previous instance reference isn't simply being updated. I am not 100% sure
        # why simply chaing the pk, id and _state.adding wasn't enough.
        new_version = super().create_new_version(save=False, is_copy=is_copy)
        new_version.version_description = version_description or ""
        new_version.public_id = uuid4()
        new_version.version_number = version_number

        if not is_copy and (new_version.version_number == 1 or make_default):
            new_version.is_default_version = True

        if make_default:
            self.versions.filter(is_default_version=True).update(
                is_default_version=False, audit_action=AuditAction.AUDIT
            )
        if is_copy:
            new_version.name = name if name is not None else new_version.name + "_copy"
            new_version.version_number = 1
        new_version.cloned_from_id = self.get_working_version_id() if is_copy else None
        new_version.save()

        if not is_copy:
            # nothing to do for copy - just reference the same object in the new copy
            self._copy_attr_to_new_version("consent_form", new_version)
            new_version.save(update_fields=["consent_form"])

        # Version the pipeline before the triggers so a trigger referencing this experiment's own
        # pipeline pins to the version just created here rather than spawning a redundant one.
        self._copy_pipeline_to_new_version(new_version, is_copy)
        sync_triggers(self, new_version, mode=TriggerSyncMode.COPY if is_copy else TriggerSyncMode.PUBLISH)

        return new_version

    @transaction.atomic()
    def revert_to_version(self, version: Experiment) -> None:
        """Revert this working experiment to the content of ``version``.

        Versioned content fields are copied from the version onto the working row and the working
        pipeline is reset to the version's pipeline (see ``Pipeline.revert_to_version``). The
        operation is non-destructive: no version rows are modified and ``is_default_version`` is
        left untouched.
        """
        if not self.is_working_version:
            raise ValueError("Can only revert the working version of an experiment")
        if version.get_working_version_id() != self.id:
            raise ValueError("Can only revert to a version of this experiment")

        # `pipeline` and `consent_form` are versioned content but need special handling: the working
        # pipeline is reset in place rather than re-pointed, and the consent form is remapped to its
        # working version rather than the version's frozen copy.
        for field in self.VERSIONED_CONTENT_FIELDS - {"pipeline", "consent_form"}:
            setattr(self, field, getattr(version, field))

        self.consent_form = version.consent_form.get_working_version() if version.consent_form else None
        self.save()

        self._revert_pipeline_to_version(version)
        sync_triggers(version, self, mode=TriggerSyncMode.REVERT)

    @transaction.atomic()
    def overwrite_from_source(self) -> None:
        """Replace this copy's content with the current working content of the chatbot it was copied from.

        Takes everything a fresh copy would take, but keeps this chatbot's name, channels, sessions
        and versions. Only the working version changes, so the published version stays live until
        the next publish and remains available to revert to.
        """
        source = self._overwrite_source()
        for field in self.VERSIONED_CONTENT_FIELDS - {"name", "pipeline"}:
            setattr(self, field, getattr(source, field))
        self.save()

        if self.pipeline:
            self.pipeline.replace_with_copy_of(source.pipeline)
        else:
            source._copy_pipeline_to_new_version(self, is_copy=True)
        sync_triggers(source, self, mode=TriggerSyncMode.COPY)

    def _overwrite_source(self) -> Experiment:
        """The chatbot this copy can be overwritten from, or ValueError saying why it can't."""
        source = self.cloned_from
        if not self.is_working_version or source is None:
            raise ValueError("Can only overwrite a working copy of another chatbot")
        if source.is_archived:
            raise ValueError("Cannot overwrite a copy from an archived chatbot")
        if source.pipeline is None:
            raise ValueError(f"{source.name} has no pipeline to copy")
        return source

    def _revert_pipeline_to_version(self, version: Experiment) -> None:
        """Reset the working pipeline in place to ``version``'s pipeline (see ``Pipeline.revert_to_version``)."""
        if not version.pipeline:
            return
        if not self.pipeline:
            raise ValueError("Cannot revert pipeline: working experiment has no pipeline")
        self.pipeline.revert_to_version(version.pipeline)

    def get_fields_to_exclude(self):
        return [*super().get_fields_to_exclude(), "is_default_version", "public_id", "version_description"]

    @transaction.atomic()
    def archive(self) -> bool:
        """Archive the experiment, its triggers and its pipeline; a working version takes its versions with it.

        The pipeline is archived last, once this experiment no longer counts as live, so its own
        reference check (``Pipeline.archive``) only sees other chatbots and static triggers. When
        one of those still uses the pipeline it stays live and the experiment is archived anyway.
        """
        super().archive()
        self.static_triggers.update(is_archived=True)
        self.scheduled_triggers.update(is_archived=True)

        if self.is_working_version:
            self.delete_experiment_channels()
            self.versions.update(is_archived=True, audit_action=AuditAction.AUDIT)
            self.scheduled_messages.all().delete()
        if self.pipeline:
            self.pipeline.archive()
        return True

    @transaction.atomic()
    def unarchive(self):
        """Reverse of archive(): the experiment, its triggers and pipeline, and for the working version its versions."""
        super().unarchive()
        # The related manager excludes archived rows; get_all() reaches them.
        self.static_triggers.get_all().update(is_archived=False)
        self.scheduled_triggers.get_all().update(is_archived=False)
        if self.is_working_version:
            for version in self.versions.get_all().filter(is_archived=True):
                version.unarchive()
        if self.pipeline:
            self.pipeline.unarchive()

    def delete_experiment_channels(self):
        from apps.channels.models import (  # noqa: PLC0415 - circular: channels.models imports experiments.models
            ExperimentChannel,
        )

        for channel in ExperimentChannel.objects.filter(experiment_id=self.id):
            channel.soft_delete()

    def restore_experiment_channels(self) -> list:
        """Undo delete_experiment_channels() where the identifier is still free; returns the ones skipped."""
        from apps.channels.models import (  # noqa: PLC0415 - circular: channels.models imports experiments.models
            ExperimentChannel,
        )

        skipped = []
        deleted_channels = ExperimentChannel.objects.get_unfiltered_queryset().filter(
            experiment_id=self.id, deleted=True
        )
        for channel in deleted_channels:
            identifier_key = channel.platform_enum.channel_identifier_key
            if not identifier_key:
                skipped.append(channel)
                continue
            try:
                ExperimentChannel.check_usage_by_another_experiment(
                    channel.platform_enum, channel.extra_data.get(identifier_key), self
                )
            except ChannelAlreadyUtilizedException:
                skipped.append(channel)
                continue
            channel.restore()
        return skipped

    def _copy_pipeline_to_new_version(self, new_version, is_copy: bool = False):
        if not self.pipeline:
            return
        new_pipeline = self.pipeline.create_new_version(is_copy=is_copy)
        if is_copy:
            new_pipeline.name = new_version.name
            new_pipeline.save(update_fields=["name"])
        new_version.pipeline = new_pipeline
        new_version.save(update_fields=["pipeline"])

    def _copy_attr_to_new_version(self, attr_name, new_version: Experiment):
        """Copies the attribute `attr_name` to the new version by creating a new version of the related record and
        linking that to `new_version`

        If the related field's version matches the current value, link it to the new experiment version; otherwise,
        create a new version of it.
        Q: Why?
        A: When a new experiment version is created, the a new version is also created for the related field. If no
        new changes was made to this new version by the time we want to create another version of the experiment, it
        would make sense to add the already versioned related field to the versioned experiment instead of creating yet
        another version of it.
        """
        attr_instance = getattr(self, attr_name)
        if not attr_instance:
            return

        latest_attr_version = attr_instance.latest_version

        if latest_attr_version and not differs(
            attr_instance, latest_attr_version, exclude_model_fields=latest_attr_version.get_fields_to_exclude()
        ):
            setattr(new_version, attr_name, latest_attr_version)
        else:
            setattr(new_version, attr_name, attr_instance.create_new_version())

    @property
    def latest_version(self):
        return (
            self.versions.select_related(
                "consent_form",
                "synthetic_voice",
                "voice_provider",
                "trace_provider",
                "pipeline",
            )
            .prefetch_related("static_triggers", "timeout_triggers", "scheduled_triggers")
            .order_by("-created_at")
            .first()
        )

    def _get_version_details(self) -> VersionDetails:
        """
        Returns a `Version` instance representing the experiment version.
        """
        fields = [
            VersionField(group_name="General", name="name", raw_value=self.name),
            VersionField(group_name="General", name="description", raw_value=self.description),
            VersionField(group_name="General", name="seed_message", raw_value=self.seed_message),
            VersionField(group_name="General", name="unavailable_message", raw_value=self.unavailable_message),
            # Consent
            VersionField(group_name="Consent", name="consent_form", raw_value=self.consent_form),
            VersionField(
                group_name="Consent",
                name="conversational_consent_enabled",
                raw_value=self.conversational_consent_enabled,
                to_display=VersionFieldDisplayFormatters.yes_no,
            ),
            # Voice
            VersionField(group_name="Voice", name="voice_provider", raw_value=self.voice_provider),
            VersionField(group_name="Voice", name="synthetic_voice", raw_value=self.synthetic_voice),
            VersionField(
                group_name="Voice",
                name="voice_response_behaviour",
                raw_value=VoiceResponseBehaviours(self.voice_response_behaviour).label,
            ),
            VersionField(
                group_name="Voice",
                name="echo_transcript",
                raw_value=self.echo_transcript,
                to_display=VersionFieldDisplayFormatters.yes_no,
            ),
            VersionField(group_name="Tracing", name="tracing_provider", raw_value=self.trace_provider),
            VersionField(group_name="Tracing", name="trace_sample_rate", raw_value=self.trace_sample_rate),
            # Triggers
            VersionField(
                group_name="Triggers",
                name="static_triggers",
                queryset=self.static_triggers.all(),
                to_display=VersionFieldDisplayFormatters.format_trigger,
            ),
            VersionField(
                group_name="Triggers",
                name="timeout_triggers",
                queryset=self.timeout_triggers.all(),
                to_display=VersionFieldDisplayFormatters.format_trigger,
            ),
            VersionField(
                group_name="Triggers",
                name="scheduled_triggers",
                queryset=self.scheduled_triggers.all(),
                to_display=VersionFieldDisplayFormatters.format_trigger,
            ),
        ]
        if self.pipeline_id:
            fields.append(
                VersionField(
                    group_name="Pipeline",
                    name="pipeline",
                    raw_value=self.pipeline,
                    to_display=VersionFieldDisplayFormatters.format_pipeline,
                ),
            )
        return VersionDetails(
            instance=self,
            fields=fields,
        )


class Participant(BaseTeamModel):
    name = models.CharField(max_length=320, blank=True)
    identifier = models.CharField(max_length=320, blank=True)  # max email length
    public_id = models.UUIDField(default=uuid.uuid4, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True)
    platform = models.CharField(max_length=32)
    remote_id = models.CharField(max_length=255, blank=True, default="")
    strikes = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text="Flagged messages counted towards automatic blocking since the participant was last unblocked.",
    )

    class Meta:
        ordering = ["platform", "identifier"]
        unique_together = [("team", "platform", "identifier")]
        indexes = [
            models.Index(fields=["team", "-created_at"], name="participant_team_created_idx"),
            # Supports the global (cross-team) date-range scans in the admin dashboard.
            models.Index(fields=["created_at"], name="participant_created_at_idx"),
            # The export API pages every resource by (updated_at, id).
            models.Index(fields=["updated_at", "id"], name="participant_updated_at_id_idx"),
            models.Index(fields=["remote_id"], name="participant_remote_id_idx"),
            # Trigram indexes on UPPER(identifier) and UPPER(name), which serve the participant
            # filter's `icontains`, are created in migration 0158 with raw SQL: Django renders an
            # OpClass over an expression as invalid SQL unless django.contrib.postgres is installed.
        ]

    @classmethod
    def create_anonymous(cls, team: Team, platform: str, remote_id: str = "") -> Participant:
        public_id = str(uuid.uuid4())
        return cls.objects.create(
            team=team,
            platform=platform,
            identifier=f"anon:{public_id}",
            public_id=public_id,
            name="Anonymous",
            remote_id=remote_id,
        )

    @property
    def is_anonymous(self):
        return self.identifier == f"anon:{self.public_id}"

    @property
    def email(self):
        validate_email(self.identifier)
        return self.identifier

    @property
    def global_data(self):
        if self.name:
            return {"name": self.name}
        return {}

    def update_name_from_data(self, data: dict):
        """
        Updates participant name field from a data dictionary.
        """
        if "name" in data and data["name"] is not None:
            self.name = data["name"]
            self.save(update_fields=["name"])

    def __str__(self):
        if self.is_anonymous:
            suffix = str(self.public_id)[:6]
            return f"Anonymous [{suffix}]"
        name = self.name or (self.user.get_full_name() if self.user else "")
        if name and name != self.identifier:
            return f"{name} ({self.identifier})"
        return self.identifier

    def get_platform_display(self):
        from apps.channels.models import (  # noqa: PLC0415 - circular: channels.models imports experiments.models
            ChannelPlatform,
        )

        try:
            return ChannelPlatform(self.platform).label
        except ValueError:
            return self.platform

    def get_latest_session(self, experiment: Experiment) -> ExperimentSession:
        return self.experimentsession_set.filter(experiment=experiment).order_by("-created_at").first()

    def last_seen(self) -> datetime | None:
        """Gets the "last seen" date for this participant based on their last message"""
        latest_session = (
            self.experimentsession_set.annotate(message_count=Count("chat__messages"))
            .exclude(message_count=0)
            .order_by("-created_at")
            .values("id")[:1]
        )
        return (
            ChatMessage.objects.filter(chat__experiment_session=models.Subquery(latest_session), message_type="human")
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )

    def is_recently_active(self, days: int = 30) -> bool:
        """Whether this participant has sent a message within the last `days` days."""
        last_seen = self.last_seen()
        return bool(last_seen and last_seen >= timezone.now() - timezone.timedelta(days=days))

    def get_absolute_url(self):
        return reverse("participants:single-participant-home", args=[get_slug_for_team(self.team_id), self.id])

    def get_link_to_experiment_data(self, experiment: Experiment) -> str:
        url = reverse(
            "participants:single-participant-home-with-experiment",
            args=[get_slug_for_team(self.team_id), self.id, experiment.id],
        )
        return f"{url}#{experiment.id}"

    def get_experiments_for_display(self) -> list[Experiment]:
        """Used by templates to show participant stats per experiment.

        Adds `joined_on` and `last_message` per `Experiment`, from `ExperimentSession.last_activity_at`
        (raw field, not the coalesced `last_activity_expression()`, so a session with no message stays
        `None`). Two grouped queries instead of one query joined across every chatbot session, which
        fanned a per-row subquery out to every session, not just this participant's.
        """
        experiments = list(self.get_experiments_queryset(include_archived=True))
        if not experiments:
            return experiments

        experiment_ids = [e.id for e in experiments]
        session_stats_by_experiment = {
            experiment_id: (joined_on, last_message)
            for experiment_id, joined_on, last_message in (
                self.experimentsession_set.filter(experiment_id__in=experiment_ids)
                .values("experiment_id")
                .annotate(joined_on=Min("created_at"), last_message=Max("last_activity_at"))
                .values_list("experiment_id", "joined_on", "last_message")
            )
        }
        for experiment in experiments:
            experiment.joined_on, experiment.last_message = session_stats_by_experiment.get(experiment.id, (None, None))
        return experiments

    def get_experiments_queryset(self, include_archived=False):
        """Get the experiments that the participant has interacted with"""
        session_experiment_ids = self.experimentsession_set.values_list("experiment_id", flat=True)
        data_experiment_ids = self.data_set.values_list("experiment_id", flat=True)
        experiment_ids = set(session_experiment_ids) | set(data_experiment_ids)
        query = Experiment.objects.get_all() if include_archived else Experiment.objects.all()
        return query.filter(id__in=experiment_ids)

    def get_data_for_experiment(self, experiment_id) -> dict:
        try:
            return self.data_set.get(experiment_id=experiment_id).data or {}
        except ParticipantData.DoesNotExist:
            return {}

    def get_schedules_for_experiments(
        self,
        experiment_id=None,
        as_dict=False,
        as_timezone: str | None = None,
        include_inactive=False,
        experiments: list[Experiment] | None = None,
    ):
        """Scheduled messages for this participant, optionally narrowed to one experiment.

        Parameters:
        experiment_id: Scope to one chatbot. Omit to aggregate across every chatbot this
            participant has used, in which case each dict also carries `experiment` (the
            source `Experiment` instance) so callers can render a chatbot column without a
            second lookup.
        as_dict: If True, the data will be returned as an array of dictionaries, otherwise an an array of strings
        timezone: The timezone to use for the dates. Defaults to the active timezone.
        experiments: Already-loaded result of `get_experiments_for_display()`, so a caller that
            called it themselves doesn't pay for that query twice. Ignored when `experiment_id`
            is set. Falls back to calling it here if not passed.
        """
        from apps.events.models import (  # noqa: PLC0415 - circular: events.models imports experiments.models
            ScheduledMessage,
        )

        if experiment_id is not None:
            experiment_ids = [experiment_id]
            experiments_by_id = None
        else:
            if experiments is None:
                experiments = self.get_experiments_for_display()
            experiments_by_id = {e.id: e for e in experiments}
            if not experiments_by_id:
                return []
            experiment_ids = list(experiments_by_id.keys())

        messages = (
            ScheduledMessage.objects.filter(
                experiment_id__in=experiment_ids,
                participant=self,
                team=self.team,
            )
            .select_related("action")
            .prefetch_related("attempts")
            .order_by("created_at", "id")
        )
        if not include_inactive:
            messages = messages.filter(is_complete=False, cancelled_at=None)

        scheduled_messages = []
        for message in messages:
            if not as_dict:
                scheduled_messages.append(message.as_string(as_timezone=as_timezone))
                continue
            schedule = message.as_dict(as_timezone=as_timezone)
            if experiments_by_id is not None:
                schedule["experiment"] = experiments_by_id[message.experiment_id]
            scheduled_messages.append(schedule)
        return scheduled_messages

    def get_message_trend(self, days: int = 30) -> list[int]:
        """Daily trace count for this participant across every chatbot, zero-filled for gaps.

        Mirrors the bucket-and-zero-fill approach in `Experiment.get_bulk_trend_data`, scoped to
        this participant (`Trace.participant`) instead of an experiment, and bucketed by day over
        a longer window instead of by hour over 24h.
        """
        to_date = timezone.now()
        from_date = to_date - timezone.timedelta(days=days - 1)

        trace_counts = (
            Trace.objects.filter(participant=self, timestamp__gte=from_date, timestamp__lte=to_date)
            .annotate(day_bucket=functions.TruncDate("timestamp"))
            .values("day_bucket")
            .annotate(count=Count("id"))
        )
        counts_by_day = {row["day_bucket"]: row["count"] for row in trace_counts}

        day_buckets = []
        current = from_date.date()
        end = to_date.date()
        while current <= end:
            day_buckets.append(current)
            current += timezone.timedelta(days=1)

        return [counts_by_day.get(day, 0) for day in day_buckets]

    @transaction.atomic()
    def update_memory(self, data: dict, experiment: Experiment):
        """
        Updates this participant's data records by merging `data` with the existing data. By default, data for all
        experiments that this participant participated in will be updated.

        Paramters
        data:
            A dictionary containing the new data
        experiment:
            Create a new record for this experiment if one does not exist
        """
        # Update all existing records
        participant_data = ParticipantData.objects.filter(participant=self).select_for_update()
        experiments = set()
        with transaction.atomic():
            for record in participant_data:
                experiments.add(record.experiment_id)
                record.data = record.data | data
            ParticipantData.objects.bulk_update(participant_data, fields=["data"])

        if experiment.id not in experiments:
            ParticipantData.objects.create(team=self.team, experiment=experiment, data=data, participant=self)

    def as_chip(self) -> Chip:
        return Chip(label=self.identifier, url=self.get_absolute_url())


class ParticipantDataObjectManager(models.Manager):
    def for_experiment(self, experiment: Experiment):
        experiment_id = experiment.id
        if experiment.is_a_version:
            experiment_id = experiment.working_version_id
        return super().get_queryset().filter(experiment_id=experiment_id, team=experiment.team)

    def for_connect_channel(self, channel_id: str, participant_identifier: str | None = None):
        """Resolve the ParticipantData row that owns a CommCare Connect channel ID.

        Exactly one row should hold a given channel_id; duplicates break key exchange and message
        routing (see issue #3620). If duplicates exist anyway, return the oldest row — the one
        whose encryption key the device originally fetched — and log an error.
        Returns ``None`` when no row matches.
        """
        queryset = self.get_queryset().filter(system_metadata__commcare_connect_channel_id=channel_id)
        if participant_identifier is not None:
            queryset = queryset.filter(participant__identifier=participant_identifier)
        rows = list(queryset.defer("data").order_by("id")[:2])
        if len(rows) > 1:
            log.error(
                "Multiple ParticipantData rows hold CommCare Connect channel_id %s; using the oldest (pk=%s)",
                channel_id,
                rows[0].pk,
            )
        return rows[0] if rows else None


def validate_json_dict(value):
    """Participant data must be a dict"""
    if not isinstance(value, dict):
        raise ValidationError("JSON object must be a dictionary")


class ParticipantData(BaseTeamModel):
    objects = ParticipantDataObjectManager()
    participant = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="data_set")
    data = encrypt(SanitizedJSONField(default=dict, validators=[validate_json_dict]))
    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE)
    system_metadata = SanitizedJSONField(default=dict)
    encryption_key = encrypt(
        models.CharField(max_length=255, blank=True, help_text="The base64 encoded encryption key")
    )

    def get_encryption_key_bytes(self):
        return base64.b64decode(self.encryption_key)

    def generate_encryption_key(self):
        key = base64.b64encode(secrets.token_bytes(32)).decode("utf-8")
        self.encryption_key = key
        self.save(update_fields=["encryption_key"])

    def has_consented(self) -> bool:
        return self.system_metadata.get("consent", False)

    def update_consent(self, consent: bool):
        self.system_metadata["consent"] = consent
        self.save(update_fields=["system_metadata"])

    def has_consented_to(self, form_version_id: int) -> bool:
        """Whether the participant accepted this frozen consent form.

        Consent recorded without a form id (CommCare Connect, the legacy consent page) does not
        cover any form: the participant has not seen this text.
        """
        return self.has_consented() and self.system_metadata.get("consent_form_version_id") == form_version_id

    def record_consent(self, form_version_id: int) -> None:
        """Record that the participant accepted a frozen consent form (D7 in the public channel design)."""
        self.system_metadata = {
            **self.system_metadata,
            "consent": True,
            "consent_at": timezone.now().isoformat(),
            "consent_form_version_id": form_version_id,
        }
        self.save(update_fields=["system_metadata"])

    class Meta:
        indexes = [
            models.Index(fields=["experiment"]),
            # The export API pages every resource by (updated_at, id).
            models.Index(fields=["updated_at", "id"], name="partdata_updated_at_id_idx"),
        ]
        # A bot cannot have a link to multiple data entries for the same Participant
        # Multiple bots can have a link to the same ParticipantData record
        # A participant can have many participant data records
        unique_together = ("participant", "experiment")


class SessionStatus(models.TextChoices):
    SETUP = "setup", gettext("Setting Up")
    PENDING = "pending", gettext("Awaiting participant")
    ACTIVE = "active", gettext("Active")
    PENDING_REVIEW = "pending-review", gettext("Awaiting final review.")
    COMPLETE = "complete", gettext("Complete")
    # CANCELLED = "cancelled", gettext("Cancelled")  # not used anywhere yet
    UNKNOWN = "unknown", gettext("Unknown")


def last_activity_expression():
    """Order-by expression matching :attr:`ExperimentSession.last_activity`.

    Returned fresh on each call rather than shared as a module constant so callers can
    safely attach their own ``.desc()``/``.asc()`` wrappers.
    """
    return functions.Coalesce("last_activity_at", "created_at")


class ExperimentSessionQuerySet(models.QuerySet):
    def annotate_with_message_count(self):
        message_count_subquery = Subquery(
            ChatMessage.objects.filter(chat_id=OuterRef("chat_id"))
            .values("chat")
            .annotate(count=Count("id"))
            .values("count")[:1]
        )
        return self.annotate(message_count=message_count_subquery)


class ExperimentSessionObjectManager(models.Manager):
    def get_queryset(self):
        return ExperimentSessionQuerySet(self.model, using=self._db)

    def get_table_queryset(self, team, experiment_id=None):
        queryset = self.get_queryset().filter(team=team)
        if experiment_id:
            queryset = queryset.filter(experiment__id=experiment_id)

        queryset = queryset.select_related("experiment", "participant__user", "chat", "experiment_channel")
        # Order by the same expression the "Last activity" column renders, so a session whose
        # `last_activity_at` is null doesn't sort to the bottom while displaying a recent
        # `created_at`. Backed by `expsession_team_lastact_c_idx`.
        return queryset.annotate_with_message_count().order_by(last_activity_expression().desc())


class ExperimentSession(UpdatedAtOnPartialSaveMixin, BaseTeamModel):
    """
    An individual session, e.g. an instance of a chat with an experiment
    """

    objects = ExperimentSessionObjectManager()
    external_id = models.CharField(max_length=255, default=uuid.uuid4, unique=True)
    session_token_required = models.BooleanField(
        default=True,
        help_text="Require a signed session token (or authenticated user) for chat API access to this session.",
    )
    participant = models.ForeignKey(Participant, on_delete=models.CASCADE)
    status = models.CharField(max_length=20, choices=SessionStatus.choices, default=SessionStatus.SETUP)
    consent_date = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True, help_text="When the experiment (chat) ended.")
    reviewed_at = models.DateTimeField(null=True, blank=True, help_text="When the final review was submitted.")

    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name="sessions")
    chat = models.OneToOneField(Chat, related_name="experiment_session", on_delete=models.CASCADE)
    seed_task_id = models.CharField(
        max_length=40, blank=True, default="", help_text="System ID of the seed message task, if present."
    )
    experiment_channel = models.ForeignKey(
        "bot_channels.experimentchannel",
        on_delete=models.SET_NULL,
        related_name="experiment_sessions",
        null=True,
        blank=True,
    )
    state = SanitizedJSONField(default=dict)
    platform = models.CharField(max_length=128, blank=True, null=True)  # noqa: DJ001
    experiment_versions = ArrayField(
        models.PositiveIntegerField(),
        null=True,
        blank=True,
        help_text="Array of unique experiment version numbers seen by this session",
    )
    last_activity_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp of the last user interaction")
    first_activity_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp of the first user interaction")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["team", "-last_activity_at"], name="expsession_team_lastact_idx"),
            models.Index(fields=["team", "first_activity_at"], name="expsession_team_firstact_idx"),
            # Supports the global (cross-team) date-range scans in the admin dashboard.
            models.Index(fields=["created_at"], name="expsession_created_at_idx"),
            # Supports the sessions-table default ordering, which sorts by `last_activity`
            # (coalesced) rather than the raw column — the index above can't serve that.
            models.Index(
                "team",
                functions.Coalesce("last_activity_at", "created_at").desc(),
                name="expsession_team_lastact_c_idx",
            ),
            # The export API pages every resource by (updated_at, id).
            models.Index(fields=["updated_at", "id"], name="expsession_updated_at_id_idx"),
        ]

    def __str__(self):
        return f"ExperimentSession(id={self.external_id})"

    @property
    def last_activity(self) -> datetime:
        """The timestamp shown as the session's "last activity".

        `last_activity_at` is only written when the participant sends a message, so sessions
        created without one — bot-initiated sessions via `trigger_bot_api`, or rows predating
        the field — have it null. Creating a session is itself activity, so fall back to
        `created_at` rather than rendering an empty cell. `last_activity_expression()` is the
        DB-side equivalent used for ordering, and `LastActivityFilter` filters on the same
        fallback; keep all three in sync.
        """
        return self.last_activity_at or self.created_at

    def save(self, *args, **kwargs):
        if not hasattr(self, "chat"):
            self.chat = Chat.objects.create(team=self.team, name=self.experiment.name)
        if not self.external_id:
            self.external_id = str(uuid.uuid4())

        super().save(*args, **kwargs)

    def has_display_messages(self) -> bool:
        return bool(self.get_messages_for_display())

    def get_messages_for_display(self):
        if self.seed_task_id:
            return self.chat.messages.all()[1:]
        else:
            return self.chat.messages.all()

    def get_participant_chip(self, include_link: bool = True) -> Chip:
        if self.participant:
            url = ""
            if include_link:
                url = self.participant.get_link_to_experiment_data(experiment=self.experiment)
            return Chip(label=str(self.participant), url=url)
        else:
            return Chip(label="Anonymous", url="")

    def get_invite_url(self) -> str:
        return absolute_url(
            reverse(
                "experiments:start_session_from_invite",
                args=[get_slug_for_team(self.team_id), self.experiment.public_id, self.external_id],
            )
        )

    def user_already_engaged(self) -> bool:
        return ChatMessage.objects.filter(chat=self.chat, message_type=ChatMessageType.HUMAN).exists()

    def get_platform_name(self) -> str:
        if not self.experiment_channel:
            return self.participant.get_platform_display()
        return self.experiment_channel.get_platform_display()

    def is_stale(self) -> bool:
        """A Channel Session is considered stale if the experiment that the channel points to differs from the
        one that the experiment session points to. This will happen when the user repurposes the channel to point
        to another experiment."""
        from apps.channels.models import (  # noqa: PLC0415 - circular: channels.models imports experiments.models
            ChannelPlatform,
        )

        if self.experiment_channel.platform in ChannelPlatform.team_global_platforms():
            return False
        return self.experiment_channel.experiment != self.experiment

    @property
    def is_complete(self):
        return self.status == SessionStatus.COMPLETE

    def update_status(self, new_status: SessionStatus, commit: bool = True):
        if self.status == new_status:
            return

        self.status = new_status
        if commit:
            self.save()

    def get_absolute_url(self):
        return reverse(
            "chatbots:chatbot_session_view",
            args=[get_slug_for_team(self.team_id), self.experiment.public_id, self.external_id],
        )

    def end(self, commit: bool = True, trigger_type=None):
        """
        Ends this experiment session

        Args:
            commit: Whether to save the model after setting the ended_at value
            trigger_type: The type of conversation end event to trigger. Leaving this as None will not trigger events.
                Events are not triggered if the session had already ended.
        Raises:
            ValueError: If trigger_type is specified but commit is not.
        """
        from apps.events.models import (  # noqa: PLC0415 - circular: events.models imports experiments.models
            StaticTriggerType,
        )
        from apps.events.tasks import (  # noqa: PLC0415 - circular: events.tasks imports experiments.models
            enqueue_static_triggers,
        )

        if trigger_type and not commit:
            raise ValueError("Commit must be True when trigger_type is specified")

        if trigger_type is not None and trigger_type not in StaticTriggerType.end_conversation_types():
            raise ValueError("Only a conversation end trigger type can be used when ending an experiment session.")

        if trigger_type == StaticTriggerType.CONVERSATION_END:
            raise ValueError(
                "Cannot trigger the generic CONVERSATION_END trigger type. Please specify a more specific type."
            )

        # End triggers can end the session themselves, so re-firing them on an ended session would loop.
        already_ended = self.ended_at is not None
        self.update_status(SessionStatus.PENDING_REVIEW)

        self.ended_at = timezone.now()
        if commit:
            self.save()
        if commit and trigger_type and not already_ended:
            enqueue_static_triggers.delay(self.id, trigger_type)

    @property
    def channel_is_disabled(self) -> bool:
        """Whether an admin has switched off the channel this session runs on.

        The FK is nullable, so "no channel" reads as not disabled -- there is nothing to
        deliver on either way, and the send path fails on its own terms.
        """
        return self.experiment_channel is not None and self.experiment_channel.is_disabled

    def ad_hoc_bot_message(
        self,
        instruction_prompt: str | None,
        trace_info: TraceInfo,
        fail_silently=True,
        use_experiment: Experiment | None = None,
        message_text: str | None = None,
    ):
        """Sends a bot message to this session and returns the trace data.

        When ``message_text`` is provided, that text is delivered to the participant verbatim,
        bypassing the LLM. Otherwise the bot message is crafted using ``instruction_prompt`` and
        this session's history.

        Parameters:
            instruction_prompt: The instruction prompt for the LLM (ignored when ``message_text`` is set)
            trace_info: Metadata for adding to the trace
            fail_silently: Exceptions will not be suppresed if this is True
            use_experiment: The experiment whose data to use. This is useful for multi-bot setups where we want a
            specific child bot to handle the check-in. Defaults to the published version, or the working version
            if none is published.
            message_text: A message to deliver to the participant directly, bypassing the LLM.
        """
        if (instruction_prompt is None) == (message_text is None):
            raise ValueError("Exactly one of instruction_prompt or message_text must be provided")

        if self.channel_is_disabled:
            # A disabled channel blocks bot-initiated traffic too -- scheduled messages, event
            # actions, API triggers. Checked here rather than at the send, so a disabled channel
            # costs no LLM call and leaves no undelivered AI message in the chat history.
            # Deliberately not an error: the admin asked for this, so retrying it or logging a
            # failed attempt against the schedule would both be wrong.
            log.info(
                "Not sending bot message to session %s: channel %s is disabled",
                self.id,
                self.experiment_channel_id,
            )
            return {}

        if is_participant_blocked(team=self.team, participant_id=self.participant_id):
            log.info("Not sending bot message to session %s: participant is blocked", self.id)
            return {}

        trace_service = None
        try:
            with transaction.atomic(), current_team(self.team):
                experiment = use_experiment or self.experiment_version
                trace_service = TracingService.create_for_experiment(experiment)
                with trace_service.trace_or_span(
                    name=f"{experiment.name} - {trace_info.name}",
                    session=self,
                    inputs={"input": message_text if message_text is not None else instruction_prompt},
                    metadata=trace_info.metadata,
                    notification_config=SpanNotificationConfig(permissions=["experiments.change_experiment"]),
                ) as span:
                    bot_message = self._resolve_ad_hoc_message(
                        instruction_prompt, message_text, experiment, trace_info, use_experiment, trace_service
                    )
                    self.try_send_message(message=bot_message)
                    span.set_outputs({"response": bot_message})
                    return trace_service.get_trace_metadata()
        except Exception as e:
            if isinstance(e, ProviderConfigurationError):
                log.warning("Could not send message to experiment session %s. Reason: %s", self.id, e)
            else:
                log.exception(f"Could not send message to experiment session {self.id}. Reason: {e}")
            if not fail_silently:
                # ModelRefusedTurnError exposes trace_metadata as a read-only property.
                if trace_service and not isinstance(e, ModelRefusedTurnError):
                    setattr(e, "trace_metadata", trace_service.get_trace_metadata())  # noqa: B010
                raise e

    def _resolve_ad_hoc_message(
        self,
        instruction_prompt: str | None,
        message_text: str | None,
        experiment: Experiment,
        trace_info: TraceInfo,
        use_experiment: Experiment | None,
        trace_service: TracingService,
    ) -> str:
        """The text to deliver, recorded in history either way.

        ``message_text`` goes out verbatim; otherwise the LLM writes it from
        ``instruction_prompt``. Exactly one of the two is set (the caller has already checked).
        """
        if message_text is not None:
            return self._save_direct_bot_message(message_text, experiment, trace_service)
        return self._bot_prompt_for_user(
            instruction_prompt, trace_info, use_experiment=use_experiment, trace_service=trace_service
        )

    def _save_direct_bot_message(self, message: str, experiment: Experiment, trace_service: TracingService) -> str:
        """Records a direct (non-LLM) bot message in the chat history and returns it.

        The message is delivered to the participant verbatim, so it is stored as an AI message
        flagged with ``direct_to_user`` metadata and linked to the trace.
        """
        from apps.service_providers.llm_service.history_managers import (  # noqa: PLC0415 - circular: history_managers imports experiments.models
            ExperimentHistoryManager,
        )

        history_manager = ExperimentHistoryManager(session=self, experiment=experiment, trace_service=trace_service)
        ai_message = history_manager.save_message_to_history(
            message, type_=ChatMessageType.AI, message_metadata={"direct_to_user": True}
        )
        trace_service.set_output_message_id(ai_message.id)
        return message

    def _bot_prompt_for_user(
        self,
        instruction_prompt: str,
        trace_info: TraceInfo,
        trace_service: TracingService,
        use_experiment: Experiment | None = None,
    ) -> str:
        """Sends the `instruction_prompt` along with the chat history to the LLM to formulate an appropriate prompt
        message. The response from the bot will be saved to the chat history.
        """
        from apps.chat.bots import EventBot  # noqa: PLC0415 - circular: chat.bots imports experiments.models
        from apps.service_providers.llm_service.history_managers import (  # noqa: PLC0415 - circular: history_managers imports experiments.models
            ExperimentHistoryManager,
        )

        experiment = use_experiment or self.experiment_version
        history_manager = ExperimentHistoryManager(session=self, experiment=experiment, trace_service=trace_service)
        bot = EventBot(self, experiment, trace_info, history_manager)
        return bot.get_user_message(instruction_prompt)

    def try_send_message(self, message: str):
        """Tries to send a message to this user session as the bot. Note that `message` will be send to the user
        directly. This is not an instruction to the bot.
        """
        from apps.channels import registry  # noqa: PLC0415 - circular import

        channel = registry.from_experiment_session(self)
        channel.send_message_to_user(message)

    @cached_property
    def participant_data_from_experiment(self) -> dict:
        try:
            return ParticipantData.objects.for_experiment(self.experiment).get(participant=self.participant).data
        except ParticipantData.DoesNotExist:
            return {}

    @cached_property
    def latest_trace(self):
        return self.traces.order_by("-timestamp", "-id").first()

    @cached_property
    def latest_participant_data(self) -> dict:
        """Returns the participant data as it exists after the most recent trace in this session.

        If a trace with a diff exists, the diff is applied to the trace's snapshot
        to reconstruct the final state. Falls back to the experiment-level
        participant data when no traces exist.
        """
        trace = self.latest_trace
        if trace is None:
            return self.participant_data_from_experiment
        return participant_data_from_trace(trace)

    @cached_property
    def experiment_version(self) -> Experiment:
        """The Chatbot Version this session executes against.

        A session bound to a version snapshot uses that snapshot. Otherwise this is the Published Version if one
        exists, else the Working Version.
        """
        if not self.experiment.is_working_version:
            return self.experiment
        return resolve_published_or_working(self.experiment)

    @cached_property
    def working_experiment(self) -> Experiment:
        """The Working Version (family head) of this session's Chatbot."""
        return self.experiment.get_working_version()

    def get_experiment_version_number(self) -> int:
        """
        Returns the version that is being chatted to. If it's the default version, return 0 which is the default
        experiment's version number
        """
        return self.chat.metadata.get(Chat.MetadataKeys.EXPERIMENT_VERSION, Experiment.DEFAULT_VERSION_NUMBER)

    def requires_participant_data(self) -> bool:
        """Determines if participant data is required for this session"""
        if self.experiment.pipeline:
            prompts = self.experiment.pipeline.get_node_param_values(param_name="prompt")
            return bool([prompt for prompt in prompts if "{participant_data}" in prompt])
        return False

    def as_experiment_chip(self) -> Chip:
        """Returns a link to the (legacy) experiment session page"""
        return Chip(label=self.external_id, url=self.get_absolute_url())

    def as_chatbot_chip(self) -> Chip:
        """Returns a link to the chatbot session page"""
        url = reverse(
            "chatbots:chatbot_session_view",
            args=[get_slug_for_team(self.team_id), self.experiment.public_id, self.external_id],
        )
        return Chip(label=self.external_id, url=url)
