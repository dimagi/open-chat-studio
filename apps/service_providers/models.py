import dataclasses
import logging
from collections.abc import Callable
from datetime import datetime
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Literal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, models, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import classproperty
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_cryptography.fields import encrypt
from elevenlabs.client import ElevenLabs as ElevenLabsClient
from field_audit import audit_fields
from field_audit.models import AuditingManager, AuditingQuerySet
from pydantic import ValidationError

from apps.channels.models import ChannelPlatform
from apps.experiments.models import SyntheticVoice
from apps.service_providers import auth_service, const, model_audit_fields
from apps.service_providers.auth_service.oauth import OAuthTokenManager, authorization_code_config_changed
from apps.service_providers.intron import build_intron_synthetic_voices
from apps.service_providers.minimax import build_minimax_synthetic_voices
from apps.service_providers.moderation_service import ModerationService, OpenAIModerationService
from apps.teams.models import BaseTeamModel, Team
from apps.utils.deletion import get_related_objects, has_related_objects

from ..teams.utils import get_slug_for_team
from .exceptions import (
    ConnectionTestNotSupportedError,
    NoTestableModelError,
    ServiceProviderConfigError,
    VoiceSyncError,
    elevenlabs_auth_errors_as_voice_sync_error,
)
from .whatsapp import WhatsAppProviderMixin

if TYPE_CHECKING:
    from apps.service_providers import llm_service, messaging_service, speech_service, tracing
    from apps.service_providers.forms import ProviderTypeConfigForm

log = logging.getLogger("ocs.service_providers")


class MessagingProviderObjectManager(AuditingManager):
    pass


class VoiceProviderObjectManager(AuditingManager):
    pass


class LlmProviderQuerySet(AuditingQuerySet):
    def text_generating(self) -> "LlmProviderQuerySet":
        """The providers that can write text, leaving out those whose models only make decisions."""
        from apps.service_providers.llm_service.default_models import DECISION_ONLY_TYPES  # noqa: PLC0415 - circular

        return self.exclude(type__in=DECISION_ONLY_TYPES)


class LlmProviderObjectManagerObjectManager(AuditingManager.from_queryset(LlmProviderQuerySet)):
    pass


class ProviderMixin:
    def add_files(self, *args, **kwargs): ...


@dataclasses.dataclass
class LlmProviderType:
    slug: str
    label: str
    additional_config: dict = dataclasses.field(default_factory=dict)

    def __str__(self):
        return self.slug

    @property
    def max_vector_stores(self) -> int | None:
        """Returns the maximum number of vector stores supported per request, or None if unlimited."""
        return self.additional_config.get("max_vector_stores")


class LlmProviderTypes(LlmProviderType, Enum):
    openai = (
        "openai",
        _("OpenAI"),
        {"supports_transcription": True, "max_vector_stores": 2},
    )
    azure = "azure", _("Azure OpenAI")
    anthropic = "anthropic", _("Anthropic")
    groq = "groq", _("Groq"), {"openai_api_base": "https://api.groq.com/openai/v1/"}
    perplexity = "perplexity", _("Perplexity"), {"openai_api_base": "https://api.perplexity.ai/"}
    openrouter = "openrouter", _("OpenRouter"), {"openai_api_base": "https://openrouter.ai/api/v1"}
    deepseek = "deepseek", _("DeepSeek"), {"deepseek_api_base": "https://api.deepseek.com/v1/"}
    minimax = "minimax", _("MiniMax"), {"openai_api_base": "https://api.minimax.io/v1"}
    litellm = "litellm", _("LiteLLM")
    google = "google", _("Google Gemini")
    google_vertex_ai = "google_vertex_ai", _("Google Vertex AI")
    voyage = "voyage", _("Voyage AI")
    jev = "jev", _("TypeSafe Jev")

    def __str__(self):
        return str(self.value)

    @classproperty
    def choices(cls):
        empty = [(None, cls.__empty__)] if hasattr(cls, "__empty__") else []
        return empty + [(member.value.slug, member.label) for member in cls]

    @property
    def supports_transcription(self):
        return self.additional_config.get("supports_transcription", False)

    @property
    def max_vector_stores(self) -> int | None:
        """Returns the maximum number of vector stores supported per request, or None if unlimited."""
        return self.additional_config.get("max_vector_stores")

    @property
    def supports_connection_test(self) -> bool:
        """Whether this type has a chat endpoint a credential check could reach.

        Voyage AI is embeddings-only and Jev only classifies, so neither has a chat request
        to send, nothing the user could do to make it testable, and no verification state
        worth keeping for it. Lives on the type rather than the row because the create page
        has a type and no row yet.
        """
        return self not in (LlmProviderTypes.voyage, LlmProviderTypes.jev)

    @property
    def has_decision_backend(self) -> bool:
        """Whether this type's `LlmService.get_decision_backend` returns a backend for decision models."""
        return self in (LlmProviderTypes.jev, LlmProviderTypes.google, LlmProviderTypes.openai)

    @property
    def form_cls(self) -> type["ProviderTypeConfigForm"]:
        from apps.service_providers import forms  # noqa: PLC0415 - circular: forms imports models

        match self:
            case LlmProviderTypes.openai:
                return forms.OpenAIConfigForm
            case LlmProviderTypes.azure:
                return forms.AzureOpenAIConfigForm
            case LlmProviderTypes.anthropic:
                return forms.AnthropicConfigForm
            case (
                LlmProviderTypes.groq
                | LlmProviderTypes.perplexity
                | LlmProviderTypes.minimax
                | LlmProviderTypes.openrouter
            ):
                return forms.OpenAIGenericConfigForm
            case LlmProviderTypes.litellm:
                return forms.LiteLLMConfigForm
            case LlmProviderTypes.deepseek:
                return forms.DeepSeekConfigForm
            case LlmProviderTypes.google:
                return forms.GoogleGeminiConfigForm
            case LlmProviderTypes.google_vertex_ai:
                return forms.GoogleVertexAIConfigForm
            case LlmProviderTypes.voyage:
                return forms.VoyageAIConfigForm
            case LlmProviderTypes.jev:
                return forms.JevConfigForm
        raise Exception(f"No config form configured for {self}")

    def get_llm_service(self, config: dict) -> "llm_service.LlmService":
        from . import llm_service  # noqa: PLC0415 - lazy: avoids loading heavy langchain deps at startup

        config = {**config, **self.additional_config}
        try:
            service = self._build_llm_service(llm_service, config)
        except ValidationError as e:
            raise ServiceProviderConfigError(self.slug, str(e)) from e
        if service is None:
            raise ServiceProviderConfigError(self.slug, "No chat model configured")
        # Pydantic v2 silently drops leading-underscore kwargs at init time, so
        # `_type` must be assigned post-construction. The chat-model metadata
        # tag in `LlmService._tag_chat_model` depends on this being the OCS
        # provider slug, not the class default of "unknown".
        service._type = self.slug
        return service

    def _build_llm_service(self, llm_service, config: dict) -> "llm_service.LlmService | None":
        match self:
            case LlmProviderTypes.openai:
                return llm_service.OpenAILlmService(**config)
            case LlmProviderTypes.azure:
                return llm_service.AzureLlmService(**config)
            case LlmProviderTypes.anthropic:
                return llm_service.AnthropicLlmService(**config)
            case LlmProviderTypes.groq | LlmProviderTypes.perplexity | LlmProviderTypes.minimax:
                return llm_service.OpenAIGenericService(**config)
            case LlmProviderTypes.openrouter:
                return llm_service.OpenRouterLlmService(**config)
            case LlmProviderTypes.litellm:
                return llm_service.OpenAIGenericService(**config)
            case LlmProviderTypes.deepseek:
                return llm_service.DeepSeekLlmService(**config)
            case LlmProviderTypes.google:
                return llm_service.GoogleLlmService(**config)
            case LlmProviderTypes.google_vertex_ai:
                return llm_service.GoogleVertexAILlmService(**config)
            case LlmProviderTypes.voyage:
                return llm_service.VoyageAILlmService(**config)
            case LlmProviderTypes.jev:
                return llm_service.JevLlmService(**config)
        return None


CONNECTION_TEST_TIMEOUT_SECONDS = 10
# A provider is free to return a response of any size, and this is rendered on the page.
CONNECTION_ERROR_DETAIL_LIMIT = 2000


class LlmProviderExtraDataKeys(StrEnum):
    VERIFIED_CREDENTIALS = "verified_credentials"
    VERIFICATION_ERROR = "verification_error"
    CREDENTIALS_CHECKED_AT = "credentials_checked_at"


def _error_detail(exc: Exception, limit: int = CONNECTION_ERROR_DETAIL_LIMIT) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= limit else text[:limit] + "…"


@audit_fields(*model_audit_fields.LLM_PROVIDER_FIELDS, audit_special_queryset_writes=True)
class LlmProvider(BaseTeamModel, ProviderMixin):
    objects = LlmProviderObjectManagerObjectManager()
    team = models.ForeignKey("teams.Team", on_delete=models.CASCADE)
    type = models.CharField(max_length=255, choices=LlmProviderTypes.choices)
    name = models.CharField(max_length=255)
    config = encrypt(models.JSONField(default=dict))
    extra_data = models.JSONField(default=dict, blank=True, null=True)

    class Meta:
        ordering = ("type", "name")

    def __str__(self):
        return f"{self.type_enum.label}: {self.name}"

    @property
    def type_enum(self):
        return LlmProviderTypes[str(self.type)]

    @property
    def supports_connection_test(self) -> bool:
        return self.type_enum.supports_connection_test

    @property
    def credentials_verified(self) -> bool:
        """Whether the credentials currently saved here have passed a check.

        A missing key and a stored False both mean no - never checked, and checked-and-rejected
        both need the next save to check again.
        """
        return (self.extra_data or {}).get(LlmProviderExtraDataKeys.VERIFIED_CREDENTIALS) is True

    @property
    def verification_error(self) -> str:
        """What the provider said when the last check of these credentials failed, if anything.

        Kept beside the flag rather than flashed through the session: it explains the
        credentials that are still saved here, so it has to be there when the user comes
        back to the page rather than only on the redirect after the save.
        """
        return (self.extra_data or {}).get(LlmProviderExtraDataKeys.VERIFICATION_ERROR, "")

    @property
    def credentials_checked_at(self) -> datetime | None:
        """When the stored verification result was produced, or None for results stored before
        this was recorded."""
        checked_at = (self.extra_data or {}).get(LlmProviderExtraDataKeys.CREDENTIALS_CHECKED_AT)
        return datetime.fromisoformat(checked_at) if checked_at else None

    @property
    def verification_state(self) -> Literal["verified", "failed", "no_model", "unchecked"]:
        """Where the saved credentials stand after the last check."""
        if self.credentials_verified:
            return "verified"
        if self.verification_error:
            return "failed"
        if self.credentials_checked_at:
            # A check that ran without reaching the provider: there was no model to send it to.
            return "no_model"
        return "unchecked"

    def get_llm_service(self) -> "llm_service.LlmService":
        config = {k: v for k, v in self.config.items() if v}
        return self.type_enum.get_llm_service(config)

    def get_remote_index_manager(self, index_id: str):
        return self.get_llm_service().get_remote_index_manager(index_id)

    def get_local_index_manager(self, embedding_model_name: str, contextualizer=None):
        """
        Returns a LocalIndexManager for the given embedding model.
        """
        return self.get_llm_service().get_local_index_manager(embedding_model_name, contextualizer=contextualizer)

    def create_remote_index(self, name: str, file_ids: list | None = None) -> str:
        """
        Creates a remote index with the given name and returns its ID.
        If file_ids are provided, they will be linked to the index.
        """
        return self.get_llm_service().create_remote_index(name, file_ids)

    def test_connection(self) -> None:
        """Send one minimal chat request to verify the provider's credentials work.

        Raises `ConnectionTestNotSupportedError` for provider types, like Voyage AI, that
        don't support chat completions at all; `NoTestableModelError` if the team has no
        model configured to test with; `ServiceProviderConfigError` if the saved config is
        invalid for a type that does support the test. Callers classify and report all three.
        """
        from langchain_core.messages import HumanMessage  # noqa: PLC0415 - heavy lib, slow startup

        if not self.supports_connection_test:
            raise ConnectionTestNotSupportedError(self.type)

        model = self.get_default_chat_model()
        if model is None:
            raise NoTestableModelError(self.type)

        chat_model = self.get_llm_service().get_chat_model(model.name, timeout=CONNECTION_TEST_TIMEOUT_SECONDS)
        chat_model.invoke([HumanMessage(content="Hello")])

    def get_default_chat_model(self) -> "LlmProviderModel | None":
        """The model to send a chat request to when nothing more specific is configured, or None
        if the team has no model for this provider's type."""
        # Local import: default_models imports LlmProviderModel/LlmProviderTypes from this
        # module, so importing it at module level here would be circular.
        from apps.service_providers.llm_service.default_models import get_default_model  # noqa: PLC0415

        # Prefer the provider type's registered default model (get_default_model, the same
        # recommendation get_first_llm_provider_model uses to pre-select one) since it's the
        # model most likely to actually work; fall back to any other model the team has
        # configured for this type if they don't have that one. A deprecated model is tried
        # last, since providers withdraw them. Otherwise a team-configured model wins over a
        # global one, same priority as pricing-rule resolution elsewhere in this app.
        team_models = (
            LlmProviderModel.objects.for_team(self.team)
            .filter(type=self.type)
            .order_by("deprecated", models.F("team_id").desc(nulls_last=True))
        )
        default_model = get_default_model(self.type)
        model = team_models.filter(name=default_model.name).first() if default_model else None
        return model or team_models.first()

    def run_connection_test_hook(self) -> tuple[list[str], str]:
        """Verify the saved credentials, record the outcome, and report what happened.

        The caller runs this after the save's own transaction has already committed. No
        transaction wraps this call: `test_connection()` makes a synchronous external LLM
        request that can take several seconds, and holding a DB connection open for that
        long (or letting it get repeated on a transaction retry/rollback) is exactly what
        running this after commit, with no transaction of its own, avoids.

        Returns (warnings, detail): short messages for Django's messages framework, and the
        provider's own error text, which is too long for a flash message and belongs on the
        page instead. Both empty on success.

        A provider type that doesn't support this test at all (Voyage AI) stays silent -
        there's nothing actionable to tell the user, and no world in which they can make it
        testable. A missing model, on the other hand, produces its own warning: on a fresh
        provider (or one whose models were all removed), credentials genuinely haven't been
        verified yet, and "add a model, then save" is a real next step.

        Everything else hands back the provider's own error rather than a category, because
        the provider says why far more precisely than we can infer from a status code.
        """
        warnings: list[str] = []
        detail = ""
        verified = False
        try:
            self.test_connection()
        except ConnectionTestNotSupportedError:
            # No state to keep: an empty bag is what "this question does not apply" looks like.
            return warnings, detail
        except NoTestableModelError:
            warnings.append(
                "Provider saved, but there are no models configured to verify against yet. "
                "Add one on the Models tab, then save again."
            )
        except Exception as exc:
            log.exception("Could not verify credentials for LLM provider %s", self.pk)
            warnings.append("Provider saved, but the credentials could not be verified.")
            detail = _error_detail(exc)
        else:
            verified = True
        self._record_connection_test(verified, detail)
        return warnings, detail

    def _record_connection_test(self, verified: bool, detail: str) -> None:
        """Store the outcome so the next save knows whether it still has something to check,
        and the page can say why the last check failed.

        Merged into extra_data rather than assigned over it: the field is a general bag, and
        the next thing stored beside these keys must not disappear on a retest. The stored
        response describes the most recent check only, so a check that produced none - a pass,
        or one that never reached the provider - clears it rather than leaving a stale reason.

        The row is re-read under a lock rather than merged into the copy this instance was
        loaded from: the check ahead of it makes a synchronous external request that can take
        seconds, which is long enough for another save to have written here in the meantime.
        """
        with transaction.atomic():
            provider = LlmProvider.objects.select_for_update().get(pk=self.pk)
            extra_data = {
                **(provider.extra_data or {}),
                LlmProviderExtraDataKeys.VERIFIED_CREDENTIALS: verified,
                LlmProviderExtraDataKeys.CREDENTIALS_CHECKED_AT: timezone.now().isoformat(),
            }
            if detail:
                extra_data[LlmProviderExtraDataKeys.VERIFICATION_ERROR] = detail
            else:
                extra_data.pop(LlmProviderExtraDataKeys.VERIFICATION_ERROR, None)
            provider.extra_data = extra_data
            provider.save(update_fields=["extra_data"])
        self.extra_data = extra_data


class LlmProviderModelQuerySet(models.QuerySet):
    def chat(self) -> "LlmProviderModelQuerySet":
        """The models that write text, leaving out those that only make decisions."""
        from apps.service_providers.llm_service.default_models import chat_models_q  # noqa: PLC0415 - circular

        return self.filter(chat_models_q())


class LlmProviderModelManager(models.Manager.from_queryset(LlmProviderModelQuerySet)):
    def get_or_create_for_team(self, team, name, type, max_token_limit=8192):
        try:
            return self.for_team(team).get(name=name, type=type, max_token_limit=max_token_limit), False
        except LlmProviderModel.DoesNotExist:
            return self.create(
                team=team,
                name=name,
                type=type,
                max_token_limit=max_token_limit,
            ), True

    def for_team(self, team: int | Team):
        if isinstance(team, Team):
            team = team.id
        return super().get_queryset().filter(models.Q(team_id=team) | models.Q(team__isnull=True))


class LlmProviderModel(BaseTeamModel):
    team = models.ForeignKey(
        Team,
        verbose_name=gettext("Team"),
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )  # Optional FK relationship to team. If this is
    # null, then it is a "global" model that is managed in Django admin.

    type = models.CharField(max_length=255, choices=LlmProviderTypes.choices)

    name = models.CharField(
        max_length=128, help_text="The name of the model. e.g. 'gpt-4o-mini' or 'claude-3-5-sonnet-20240620'"
    )
    max_token_limit = models.PositiveIntegerField(
        default=8192,
        help_text="When the message history for a session exceeds this limit (in tokens), it will be compressed. "
        "If 0, compression will be disabled which may result in errors or high LLM costs.",
    )
    deprecated = models.BooleanField(default=False)

    @property
    def display_name(self):
        return f"{self.name} (Deprecated)" if self.deprecated else self.name

    @property
    def supports_chat(self) -> bool:
        return self._uses()[0]

    @property
    def supports_decisions(self) -> bool:
        return self._uses()[1]

    def _uses(self) -> tuple[bool, bool]:
        from apps.service_providers.llm_service.default_models import model_uses  # noqa: PLC0415 - circular

        return model_uses(self.type, self.name)

    objects = LlmProviderModelManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("team", "name", "type", "max_token_limit"), name="unique_team_name_type_max_token_limit"
            ),
        ]

    def __str__(self):
        label = f"{LlmProviderTypes[self.type].label}: {self.display_name}"
        if self.is_custom():
            label = f"{label} (custom for {self.team.name})"
        return label

    def is_custom(self):
        return self.team is not None

    def has_related_objects(self):
        return has_related_objects(self)

    def delete(self, *args, **kwargs):
        related_objects = get_related_objects(self)

        if related_objects:
            related_object_strings = [
                f"{obj._meta.verbose_name}: {getattr(obj, 'name', obj)}" for obj in related_objects
            ]
            raise DjangoValidationError(
                f"Cannot delete LLM Provider Model {self.name} "
                f"as it is in use by the following objects: {', '.join(related_object_strings)}"
            )
        return super().delete(*args, **kwargs)


class VoiceProviderType(models.TextChoices):
    aws = "aws", _("AWS Polly")
    azure = "azure", _("Azure Text to Speech")
    openai = "openai", _("OpenAI Text to Speech")
    openai_voice_engine = "openaivoiceengine", _("OpenAI Voice Engine Text to Speech")
    elevenlabs = "elevenlabs", _("ElevenLabs")
    intron = "intron", _("Intron")
    minimax = "minimax", _("MiniMax")
    gemini = "gemini", _("Google Gemini Transcription")

    @property
    def form_cls(self) -> type["ProviderTypeConfigForm"]:
        from apps.service_providers import forms  # noqa: PLC0415 - circular: forms imports models

        match self:
            case VoiceProviderType.aws:
                return forms.AWSVoiceConfigForm
            case VoiceProviderType.azure:
                return forms.AzureVoiceConfigForm
            case VoiceProviderType.openai:
                return forms.OpenAIConfigForm
            case VoiceProviderType.openai_voice_engine:
                return forms.OpenAIVoiceEngineConfigForm
            case VoiceProviderType.elevenlabs:
                return forms.ElevenLabsVoiceConfigForm
            case VoiceProviderType.intron:
                return forms.IntronVoiceConfigForm
            case VoiceProviderType.minimax:
                return forms.MinimaxVoiceConfigForm
            case VoiceProviderType.gemini:
                return forms.GeminiVoiceConfigForm
        raise Exception(f"No config form configured for {self}")

    def get_speech_service(self, config: dict) -> "speech_service.SpeechService":
        from . import speech_service  # noqa: PLC0415 - lazy: avoids loading optional speech provider deps at startup

        try:
            match self:
                case VoiceProviderType.aws:
                    return speech_service.AWSSpeechService(**config)
                case VoiceProviderType.azure:
                    return speech_service.AzureSpeechService(**config)
                case VoiceProviderType.openai:
                    return speech_service.OpenAISpeechService(**config)
                case VoiceProviderType.openai_voice_engine:
                    return speech_service.OpenAIVoiceEngineSpeechService(**config)
                case VoiceProviderType.elevenlabs:
                    return speech_service.ElevenLabsSpeechService(**config)
                case VoiceProviderType.intron:
                    return speech_service.IntronSpeechService(**config)
                case VoiceProviderType.minimax:
                    return speech_service.MinimaxSpeechService(**config)
                case VoiceProviderType.gemini:
                    return speech_service.GeminiSpeechService(**config)
        except ValidationError as e:
            raise ServiceProviderConfigError(self, str(e)) from e
        raise ServiceProviderConfigError(self, "No voice service configured")


_ELEVENLABS_KNOWN_GENDERS = {"male", "female"}


def _map_elevenlabs_gender(labels: dict) -> str:
    """Map ElevenLabs voice label gender to SyntheticVoice GENDERS choice or empty string."""
    gender = (labels.get("gender", "") if labels else "").lower()
    return gender if gender in _ELEVENLABS_KNOWN_GENDERS else ""


@audit_fields(*model_audit_fields.VOICE_PROVIDER_FIELDS, audit_special_queryset_writes=True)
class VoiceProvider(BaseTeamModel, ProviderMixin):
    objects = VoiceProviderObjectManager()
    type = models.CharField(max_length=255, choices=VoiceProviderType.choices)
    name = models.CharField(max_length=255)
    config = encrypt(models.JSONField(default=dict))

    class Meta:
        ordering = ("type", "name")

    def __str__(self):
        return f"{self.type_enum.label}: {self.name}"

    @property
    def type_enum(self):
        return VoiceProviderType(self.type)

    def get_speech_service(self) -> "speech_service.SpeechService":
        config = {k: v for k, v in self.config.items() if v}
        return self.type_enum.get_speech_service(config)

    def _get_elevenlabs_client(self):
        return ElevenLabsClient(api_key=self.config["elevenlabs_api_key"])

    def _create_voice_from_file(self, file, service, external_id=None):
        """Create a SyntheticVoice record from an uploaded file."""
        try:
            SyntheticVoice.objects.create(
                name=file.name,
                external_id=external_id,
                neural=True,
                language="Unknown",
                language_code="Unknown",
                gender="",
                service=service,
                voice_provider=self,
                file=file,
            )
        except IntegrityError:
            message = (
                f"A voice named '{file.name}' already exists for this provider. Please rename the file and try again."
            )
            raise DjangoValidationError(message) from None

    @transaction.atomic()
    def add_files(self, files):
        if self.type == VoiceProviderType.openai_voice_engine:
            for file in files:
                self._create_voice_from_file(file, service=SyntheticVoice.OpenAIVoiceEngine)

    def remove_file(self, file_id: int):
        synthetic_voice = self.syntheticvoice_set.get(file_id=file_id)
        synthetic_voice.file.delete()
        synthetic_voice.delete()

    def get_files(self):
        """Return the files found on the synthetic voices that points to this instance"""
        # Since the File model uses a generic FK, we cannot simply do a .values_list on a VoiceProvider query,
        # since VoiceProvider does not have a reverse relation to `File` like SyntheticVoice has
        return [sv.file for sv in self.syntheticvoice_set.filter(file__isnull=False).all()]

    def remove_file_url(self):
        return reverse(
            "service_providers:delete_file",
            kwargs={
                "team_slug": get_slug_for_team(self.team_id),
                "provider_type": const.VOICE,
                "pk": self.id,
                "file_id": "000",
            },
        )

    def add_file_url(self):
        return reverse(
            "service_providers:add_file",
            kwargs={
                "team_slug": get_slug_for_team(self.team_id),
                "provider_type": const.VOICE,
                "pk": self.id,
            },
        )

    def run_post_save_hook(self) -> list[str]:
        """Run type-specific side effects after the provider is saved.

        Returns a list of user-facing warning messages that the caller should surface
        (e.g. via Django's messages framework). Failures are logged here.
        """
        warnings: list[str] = []
        if self.type == VoiceProviderType.elevenlabs.value:
            try:
                with transaction.atomic(savepoint=True):
                    self.sync_voices()
            except VoiceSyncError as e:
                log.warning("Failed to sync voices for ElevenLabs provider %s: %s", self.pk, e)
                warnings.append(f"Provider saved, but voice sync failed: {e}")
            except Exception:
                log.exception("Failed to sync voices for ElevenLabs provider %s", self.pk)
                warnings.append("Provider saved, but voice sync failed. You can retry via the sync button.")
        elif self.type == VoiceProviderType.intron.value:
            self._seed_builtin_voices(build_intron_synthetic_voices, warnings)
        elif self.type == VoiceProviderType.minimax.value:
            self._seed_builtin_voices(build_minimax_synthetic_voices, warnings)
        return warnings

    def _seed_builtin_voices(self, builder: Callable[["VoiceProvider"], None], warnings: list[str]) -> None:
        """Seed a provider's built-in synthetic voices, collecting any failure as a warning.

        The seeding runs inside a nested savepoint so that an ``IntegrityError`` from the
        seeding loop rolls back only its own rows without poisoning the outer transaction —
        the provider itself still commits.
        """
        try:
            with transaction.atomic(savepoint=True):
                builder(self)
        except Exception:
            log.exception("Failed to seed voices for %s provider %s", self.type, self.pk)
            warnings.append("Provider saved, but voice seeding failed. Please contact an administrator.")

    @transaction.atomic()
    def sync_voices(self):
        """Fetch voices from ElevenLabs API and sync SyntheticVoice records for this provider."""
        if self.type != VoiceProviderType.elevenlabs:
            return

        client = self._get_elevenlabs_client()

        all_voices = []
        with elevenlabs_auth_errors_as_voice_sync_error():
            response = client.voices.search(page_size=100)
            all_voices.extend(response.voices)
            while response.has_more:
                response = client.voices.search(page_size=100, next_page_token=response.next_page_token)
                all_voices.extend(response.voices)

        api_voice_ids = set()

        for voice in all_voices:
            labels = voice.labels if isinstance(voice.labels, dict) else {}
            gender = _map_elevenlabs_gender(labels)
            language = labels.get("language", "") or "Unknown"

            api_voice_ids.add(voice.voice_id)

            defaults = {
                "name": voice.name,
                "neural": True,
                "language": language,
                "language_code": language,
                "gender": gender,
            }
            self.syntheticvoice_set.update_or_create(
                external_id=voice.voice_id,
                service=SyntheticVoice.ElevenLabs,
                defaults=defaults,
            )

        # Remove voices no longer in API (only if not referenced by experiments)
        stale_voices = (
            self.syntheticvoice_set.filter(service=SyntheticVoice.ElevenLabs)
            .exclude(external_id__in=api_voice_ids)
            .annotate(experiment_count=models.Count("experiments"))
            .filter(experiment_count=0)
        )
        for voice in stale_voices:
            voice.delete()

    @transaction.atomic()
    def delete(self):  # ty: ignore[incompatible-method-override]
        # Clean up local files for providers that have them
        if self.type == VoiceProviderType.openai_voice_engine:
            for f in self.get_files():
                f.delete()
        return super().delete()


class MessagingProviderType(models.TextChoices):
    twilio = "twilio", _("Twilio")
    turnio = "turnio", _("Turn.io")
    sureadhere = "sureadhere", _("SureAdhere")
    slack = "slack", _("Slack")
    meta_cloud_api = "meta_cloud_api", _("Meta Cloud API (WhatsApp)")

    @property
    def form_cls(self) -> type["ProviderTypeConfigForm"]:
        from apps.service_providers import forms  # noqa: PLC0415 - circular: forms imports models

        match self:
            case MessagingProviderType.twilio:
                return forms.TwilioMessagingConfigForm
            case MessagingProviderType.turnio:
                return forms.TurnIOMessagingConfigForm
            case MessagingProviderType.sureadhere:
                return forms.SureAdhereMessagingConfigForm
            case MessagingProviderType.slack:
                return forms.SlackMessagingConfigForm
            case MessagingProviderType.meta_cloud_api:
                return forms.MetaCloudAPIMessagingConfigForm
        raise Exception(f"No config form configured for {self}")

    def get_messaging_service(self, config: dict) -> "messaging_service.MessagingService":
        from . import messaging_service  # noqa: PLC0415 - lazy: optional messaging provider deps

        match self:
            case MessagingProviderType.twilio:
                return messaging_service.TwilioService(**config)
            case MessagingProviderType.turnio:
                return messaging_service.TurnIOService(**config)
            case MessagingProviderType.sureadhere:
                return messaging_service.SureAdhereService(**config)
            case MessagingProviderType.slack:
                return messaging_service.SlackService(**config)
            case MessagingProviderType.meta_cloud_api:
                return messaging_service.MetaCloudAPIService(**config)
        raise Exception(f"No messaging service configured for {self}")

    @staticmethod
    def platform_supported_provider_types(platform: ChannelPlatform) -> list["MessagingProviderType"]:
        """Finds all provider types supporting the platform specified by `platform`"""
        from . import messaging_service  # noqa: PLC0415 - lazy: optional messaging provider deps

        return [
            MessagingProviderType(service._type)
            for service in messaging_service.MessagingService.__subclasses__()
            if platform in service.supported_platforms
        ]


@audit_fields(*model_audit_fields.MESSAGING_PROVIDER_FIELDS, audit_special_queryset_writes=True)
class MessagingProvider(BaseTeamModel, ProviderMixin, WhatsAppProviderMixin):
    objects = MessagingProviderObjectManager()
    type = models.CharField(max_length=255, choices=MessagingProviderType.choices)
    name = models.CharField(max_length=255)
    config = encrypt(models.JSONField(default=dict))
    extra_data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("type", "name")

    def __str__(self):
        return f"{self.type_enum.label}: {self.name}"

    @property
    def type_enum(self):
        return MessagingProviderType(self.type)

    def get_messaging_service(self) -> "messaging_service.MessagingService":
        return self.type_enum.get_messaging_service(self.config)

    def get_absolute_url(self) -> str:
        return reverse(
            "service_providers:edit",
            kwargs={
                "team_slug": get_slug_for_team(self.team_id),
                "provider_type": const.MESSAGING,
                "pk": self.id,
            },
        )

    def resolve_number(self, number: str) -> dict | None:
        """Confirm `number` belongs to this provider and return the channel config it implies.

        Returns None when the provider does not have the number. The dict is merged into the
        channel's ``extra_data``, so it carries whatever that platform needs to address the
        number -- for Meta Cloud API that is the ``phone_number_id`` sends are addressed to.

        Resolving lives here rather than on the service because the Meta numbers are cached on
        the provider row, and the service is built from config alone.
        """
        if self.type_enum == MessagingProviderType.meta_cloud_api:
            return self.resolve_whatsapp_number(number)
        return {"number": number} if self.get_messaging_service().resolve_number(number) else None

    def _update_extra_data(self, key: str, value) -> None:
        """Set one key in ``extra_data`` without disturbing the others.

        ``extra_data`` also holds the webhook verify token hash, which the config form writes,
        so the row is re-read under a lock and only ``key`` is replaced.
        """
        with transaction.atomic():
            provider = MessagingProvider.objects.select_for_update().get(pk=self.pk)
            extra_data = provider.extra_data or {}
            extra_data[key] = value
            provider.extra_data = extra_data
            provider.save(update_fields=["extra_data"])
        self.extra_data = extra_data

    def run_post_create_hook(self) -> None:
        """Type-specific work to run once, after the provider is first created."""
        if self.type == MessagingProviderType.meta_cloud_api.value:
            self.queue_whatsapp_provider_sync()


class AuthProviderType(models.TextChoices):
    basic = "basic", _("Basic")
    api_key = "api_key", _("API Key")
    bearer = "bearer", _("Bearer Auth")
    commcare = "commcare", _("CommCare")
    oauth_client_credentials = "oauth_client_credentials", _("OAuth (Client Credentials)")
    oauth_authorization_code = "oauth_authorization_code", _("OAuth (Authorization Code)")

    @property
    def form_cls(self) -> type["ProviderTypeConfigForm"]:
        from apps.service_providers import forms  # noqa: PLC0415 - circular: forms imports models

        match self:
            case AuthProviderType.basic:
                return forms.BasicAuthConfigForm
            case AuthProviderType.api_key:
                return forms.ApiKeyAuthConfigForm
            case AuthProviderType.bearer:
                return forms.BearerAuthConfigForm
            case AuthProviderType.commcare:
                return forms.CommCareAuthConfigForm
            case AuthProviderType.oauth_client_credentials:
                return forms.OAuthClientCredentialsConfigForm
            case AuthProviderType.oauth_authorization_code:
                return forms.OAuthAuthorizationCodeConfigForm
        raise Exception(f"No config form configured for {self}")

    def get_auth_service(self, config: dict) -> auth_service.AuthService:
        try:
            match self:
                case AuthProviderType.basic:
                    return auth_service.BasicAuthService(**config)
                case AuthProviderType.api_key:
                    return auth_service.ApiKeyAuthService(**config)
                case AuthProviderType.bearer:
                    return auth_service.BearerTokenAuthService(**config)
                case AuthProviderType.commcare:
                    return auth_service.CommCareAuthService(**config)
        except ValidationError as e:
            raise ServiceProviderConfigError(self, str(e)) from e
        raise Exception(f"No auth service configured for {self}")


class AuthProviderManager(AuditingManager):
    pass


@audit_fields("team", "type", "name", "config", audit_special_queryset_writes=True)
class AuthProvider(BaseTeamModel):
    objects = AuthProviderManager()
    type = models.CharField(max_length=255, choices=AuthProviderType.choices)
    name = models.CharField(max_length=255)
    config = encrypt(models.JSONField(default=dict))
    _auth_data = encrypt(models.JSONField(default=dict))
    extra_data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("type", "name")

    def __str__(self):
        return f"{self.type_enum.label}: {self.name}"

    @property
    def type_enum(self):
        return AuthProviderType(self.type)

    @property
    def credentials_verified(self) -> bool:
        return (
            self.type_enum == AuthProviderType.oauth_authorization_code
            and (self.extra_data or {}).get("verified_credentials") is True
            and bool(self._auth_data.get("access_token"))
            and not self._auth_data.get("reconnect_required")
            and not authorization_code_config_changed(self)
        )

    @property
    def verification_error(self) -> str:
        if self.type_enum == AuthProviderType.oauth_authorization_code:
            if authorization_code_config_changed(self):
                return "OAuth configuration changed; connect the provider again."
            if self._auth_data.get("reconnect_required"):
                return "The OAuth connection needs to be renewed; connect the provider again."
        return (self.extra_data or {}).get("verification_error", "")

    @property
    def credentials_checked_at(self) -> datetime | None:
        checked_at = (self.extra_data or {}).get("credentials_checked_at")
        return datetime.fromisoformat(checked_at) if checked_at else None

    @property
    def verification_state(self) -> Literal["verified", "failed", "no_model", "unchecked"]:
        if self.credentials_verified:
            return "verified"
        if self.verification_error:
            return "failed"
        if self.credentials_checked_at:
            return "no_model"
        return "unchecked"

    def get_auth_service(self) -> auth_service.AuthService:
        if self.type_enum in (AuthProviderType.oauth_client_credentials, AuthProviderType.oauth_authorization_code):
            token = OAuthTokenManager(self).get_valid_access_token()
            return auth_service.BearerTokenAuthService(token=token)
        return self.type_enum.get_auth_service(self.config)


class TraceProviderType(models.TextChoices):
    langfuse = "langfuse", _("Langfuse")

    @property
    def form_cls(self) -> type["ProviderTypeConfigForm"]:
        from apps.service_providers import forms  # noqa: PLC0415 - circular: forms imports models

        match self:
            case TraceProviderType.langfuse:
                return forms.LangfuseTraceProviderForm
        raise Exception(f"No config form configured for {self}")

    def get_service(self, config: dict) -> "tracing.Tracer":
        from . import tracing  # noqa: PLC0415 - lazy: avoids loading langfuse at startup (heavy dep)

        match self:
            case TraceProviderType.langfuse:
                return tracing.LangFuseTracer(self, config)
        raise Exception(f"No tracing service configured for {self}")


@audit_fields("team", "type", "name", "config", audit_special_queryset_writes=True)
class TraceProvider(BaseTeamModel):
    objects = AuditingManager()
    type = models.CharField(max_length=255, choices=TraceProviderType.choices)
    name = models.CharField(max_length=255)
    config = encrypt(models.JSONField(default=dict))
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Provider-side details fetched from the tracing service (e.g. Langfuse project and organization). "
        "Populated on save; unencrypted so usage can be aggregated by project/organization.",
    )

    class Meta:
        ordering = ("type", "name")

    def __str__(self):
        return f"{self.type_enum.label}: {self.name}"

    @property
    def type_enum(self):
        return TraceProviderType(self.type)

    @property
    def project_url(self) -> str | None:
        """Link to this provider's project in the tracing service's own UI.

        None until `metadata` has been populated (on save, or by the
        `backfill_langfuse_metadata` command).
        """
        project_id = (self.metadata or {}).get("project_id")
        if self.type_enum != TraceProviderType.langfuse or not project_id:
            return None
        host = (self.config.get("host") or "").rstrip("/")
        return f"{host}/project/{project_id}" if host else None

    def get_service(self, sample_rate: float | None = None) -> "tracing.Tracer | None":
        """Build this provider's tracer.

        ``sample_rate``, when given, overrides the provider's own configured sample rate (a
        chatbot's per-experiment setting takes precedence over the team-wide default). See
        ``tracing.langfuse.normalize_sample_rate`` for what an effective rate of ``0.0`` or
        blank does; an effective rate of ``0.0`` returns ``None`` instead of a tracer.
        """
        from .tracing.langfuse import normalize_sample_rate  # noqa: PLC0415 - lazy: avoids loading langfuse at startup

        config = self.config
        if sample_rate is not None:
            config = {**config, "sample_rate": sample_rate}
        effective_rate = normalize_sample_rate(config.get("sample_rate"))
        if effective_rate is None:
            return None
        config = {**config, "sample_rate": effective_rate}
        return self.type_enum.get_service(config)


class ModerationProviderType(models.TextChoices):
    openai = "openai", _("OpenAI")

    @property
    def form_cls(self) -> type["ProviderTypeConfigForm"]:
        from apps.service_providers import forms  # noqa: PLC0415 - circular: forms imports models

        match self:
            case ModerationProviderType.openai:
                return forms.OpenAIModerationConfigForm
        raise Exception(f"No config form configured for {self}")

    def get_moderation_service(self, config: dict, **service_kwargs) -> ModerationService:
        """Build the service from ``config``, ignoring empty values. ``service_kwargs`` are passed through as given."""
        config = {key: value for key, value in config.items() if value}
        try:
            match self:
                case ModerationProviderType.openai:
                    return OpenAIModerationService(**config, **service_kwargs)
        except ValidationError as e:
            raise ServiceProviderConfigError(provider_type=self, message=str(e)) from e
        raise ServiceProviderConfigError(provider_type=self, message="No moderation service configured")


@audit_fields(*model_audit_fields.MODERATION_PROVIDER_FIELDS, audit_special_queryset_writes=True)
class ModerationProvider(BaseTeamModel, ProviderMixin):
    objects = AuditingManager()
    type = models.CharField(max_length=255, choices=ModerationProviderType.choices)
    name = models.CharField(max_length=255)
    config = encrypt(models.JSONField(default=dict))

    class Meta:
        ordering = ("type", "name")
        indexes = [models.Index(fields=["updated_at", "id"], name="modprovider_updated_at_id_idx")]

    def __str__(self):
        return f"{self.type_enum.label}: {self.name}"

    @property
    def type_enum(self):
        return ModerationProviderType(self.type)

    def get_moderation_service(self, **service_kwargs) -> ModerationService:
        return self.type_enum.get_moderation_service(self.config, **service_kwargs)


class EmbeddingProviderModelManager(models.Manager):
    def for_team(self, team):
        return super().get_queryset().filter(models.Q(team=team) | models.Q(team__isnull=True))


class EmbeddingProviderModel(BaseTeamModel):
    type = models.CharField(max_length=255, choices=LlmProviderTypes.choices)
    name = models.CharField(max_length=128, help_text="The name of the model. e.g. 'text-embedding-3-small'")
    team = models.ForeignKey(
        Team,
        verbose_name=gettext("Team"),
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )

    objects = EmbeddingProviderModelManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("team", "name", "type"), name="unique_team_name_type"),
        ]

    @property
    def type_enum(self):
        return LlmProviderTypes[str(self.type)]

    def __str__(self):
        return f"{self.name}"
