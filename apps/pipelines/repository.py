from __future__ import annotations

import functools
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NamedTuple

from apps.chat.conversation import COMPRESSION_MARKER
from apps.chat.models import ChatMessage, ChatMessageMetadataKeys
from apps.documents.models import Collection
from apps.experiments.models import ExperimentSession, SourceMaterial
from apps.files.models import File
from apps.pipelines.models import PipelineChatHistory, PipelineChatMessages
from apps.service_providers.models import LlmProvider, LlmProviderModel
from apps.utils.fields import as_int

if TYPE_CHECKING:
    from io import BytesIO

    from langchain_core.messages import BaseMessage

    from apps.service_providers.llm_service import LlmService


class RepositoryLookupError(Exception):
    """Raised when a repository lookup finds no matching record."""


# {id: LlmProviderModel} rows fetched by an enclosing `prefetch_llm_provider_models` block.
_llm_model_prefetch: ContextVar[dict[int, LlmProviderModel] | None] = ContextVar("_llm_model_prefetch", default=None)
# {id: type} of the providers looked up inside that block.
_llm_provider_types: ContextVar[dict[int, str] | None] = ContextVar("_llm_provider_types", default=None)


@contextmanager
def prefetch_llm_provider_models(ids: list[int | str]):
    """Fetch the given LlmProviderModel rows in one query and serve them to `get_prefetched_llm_provider_model`.

    Wrap pipeline validation or graph construction in this so each LLM node's validators don't query
    for their model one at a time. Nested blocks only fetch the ids the outer block lacks.
    """
    models = dict(_llm_model_prefetch.get() or {})
    if missing_ids := {model_id for model_id in map(as_int, ids) if model_id is not None} - models.keys():
        models.update(LlmProviderModel.objects.in_bulk(missing_ids))
    token = _llm_model_prefetch.set(models)
    types_token = _llm_provider_types.set(dict(_llm_provider_types.get() or {}))
    try:
        yield
    finally:
        _llm_provider_types.reset(types_token)
        _llm_model_prefetch.reset(token)


def get_prefetched_llm_provider_model(model_id: int | str) -> LlmProviderModel | None:
    """The LlmProviderModel fetched by an enclosing `prefetch_llm_provider_models` block, or None."""
    return (_llm_model_prefetch.get() or {}).get(as_int(model_id))


def get_llm_provider_type(provider_id: int | str) -> str:
    """The provider's type slug, queried once per provider inside a `prefetch_llm_provider_models` block.

    Raises RepositoryLookupError if the provider does not exist."""
    key = as_int(provider_id)
    known = _llm_provider_types.get()
    if known is not None and key in known:
        return known[key]
    provider_type = None if key is None else LlmProvider.objects.filter(id=key).values_list("type", flat=True).first()
    if key is None or provider_type is None:
        raise RepositoryLookupError(f"LLM provider with id {provider_id} not found")
    if known is not None:
        known[key] = provider_type
    return provider_type


class CollectionFileInfo(NamedTuple):
    id: int
    summary: str
    content_type: str


class CollectionIndexSummary(NamedTuple):
    id: int
    name: str
    summary: str


def instance_cache(method):
    """Cache method results per-instance, keyed by method name and arguments.

    Designed for ORMRepository where one instance lives for one pipeline
    execution.  List arguments are converted to tuples for hashability.
    """

    @functools.wraps(method)
    def wrapper(self, *args):
        cache_args = tuple(tuple(a) if isinstance(a, list) else a for a in args)
        key = (method.__name__, *cache_args)
        try:
            return self._cache[key]
        except KeyError:
            result = method(self, *args)
            self._cache[key] = result
            return result

    return wrapper


class ORMRepository:
    """Repository for all DB operations during pipeline execution, backed by Django ORM.

    Instantiated once per pipeline execution and shared across all nodes via
    LangGraph config.  ID-based lookups are cached per-instance (via
    ``@instance_cache``) so that multiple nodes querying the same provider or
    collection don't produce duplicate SELECTs.
    """

    def __init__(self, session: ExperimentSession | None = None):
        self.session = session
        self._cache: dict[tuple, Any] = {}

    @property
    def team(self):
        """Get the team for the current session."""
        return self.session.team if self.session else None

    @property
    def participant(self):
        """Get the participant for the current session."""
        return self.session.participant if self.session else None

    # --- Chat history ---

    def get_pipeline_chat_history(self, history_type: str, name: str) -> PipelineChatHistory:
        """Get or create node-specific chat history."""
        history, _ = self.session.pipeline_chat_history.get_or_create(type=history_type, name=name)
        return history

    def save_pipeline_chat_message(
        self, history: PipelineChatHistory, human_message: str, ai_message: str, node_id: str
    ) -> PipelineChatMessages:
        """Save a message pair to node-specific history."""
        return history.messages.create(
            human_message=human_message,
            ai_message=ai_message,
            node_id=node_id,
        )

    def get_session_messages(
        self, history_mode: str, exclude_message_id: int | None = None, limit: int | None = None
    ) -> list[BaseMessage]:
        """Get session-level chat history as LangChain messages, only the newest `limit` of them when given."""
        return self.session.chat.get_langchain_messages_until_marker(
            history_mode, exclude_message_id=exclude_message_id, limit=limit
        )

    def save_compression_checkpoint(
        self, checkpoint_message_id: int, history_type: str, compression_marker: str, history_mode: str
    ) -> None:
        """Update compression markers on history messages.

        For global history: updates either metadata (compression marker sentinel)
        or summary field (real summary text) on ChatMessage.
        For node history: updates fields on PipelineChatMessages.
        """

        if history_type == "global":
            message = ChatMessage.objects.get(id=checkpoint_message_id)
            if compression_marker == COMPRESSION_MARKER:
                message.metadata.update({ChatMessageMetadataKeys.COMPRESSION_MARKER: history_mode})
                message.save(update_fields=["metadata"])
            else:
                message.summary = compression_marker
                message.save(update_fields=["summary"])
        else:
            updates = {"compression_marker": history_mode}
            if compression_marker != COMPRESSION_MARKER:
                updates["summary"] = compression_marker
            PipelineChatMessages.objects.filter(id=checkpoint_message_id).update(**updates)

    # --- LLM providers & services ---

    @instance_cache
    def get_llm_provider(self, provider_id: int) -> LlmProvider:
        """Fetch an LLM provider by ID. Raises RepositoryLookupError if not found."""
        try:
            return LlmProvider.objects.get(id=provider_id)
        except LlmProvider.DoesNotExist:
            raise RepositoryLookupError(f"LLM provider with id {provider_id} not found") from None

    @instance_cache
    def get_llm_service(self, provider_id: int) -> LlmService:
        """Fetch an LLM provider by ID and return its configured LlmService.

        Wraps both the provider fetch and the service creation, ensuring
        all DB access is captured by the repository.
        Raises RepositoryLookupError if provider not found.
        """
        provider = self.get_llm_provider(provider_id)
        return provider.get_llm_service()

    @instance_cache
    def get_llm_provider_model(self, model_id: int) -> LlmProviderModel:
        """Fetch an LLM provider model by ID. Raises RepositoryLookupError if not found."""
        try:
            return LlmProviderModel.objects.get(id=model_id)
        except LlmProviderModel.DoesNotExist:
            raise RepositoryLookupError(f"LLM provider model with id {model_id} not found") from None

    # --- Source materials & collections ---

    @instance_cache
    def get_source_material(self, material_id: int) -> SourceMaterial:
        """Fetch source material by ID. Raises RepositoryLookupError if not found."""
        try:
            return SourceMaterial.objects.get(id=material_id)
        except SourceMaterial.DoesNotExist:
            raise RepositoryLookupError(f"SourceMaterial with id {material_id} not found") from None

    @instance_cache
    def get_collection(self, collection_id: int) -> Collection:
        """Fetch a collection by ID. Raises RepositoryLookupError if not found."""
        try:
            return Collection.objects.get(id=collection_id)
        except Collection.DoesNotExist:
            raise RepositoryLookupError(f"Collection with id {collection_id} not found") from None

    @instance_cache
    def get_collections_in_bulk(self, collection_ids: list[int]) -> dict[int, Collection]:
        """Fetch multiple collections by IDs. Returns {id: Collection} dict."""
        return Collection.objects.in_bulk(collection_ids)

    @instance_cache
    def get_collections_for_search(self, collection_ids: list[int]) -> list[Collection]:
        """Fetch indexed collections by IDs for search tools. Returns materialized list."""
        return list(Collection.objects.filter(id__in=collection_ids, is_index=True))

    @instance_cache
    def get_collection_index_summaries(self, collection_ids: list[int]) -> list[CollectionIndexSummary]:
        """Fetch collection index id/name/summary tuples for prompt context."""
        return [
            CollectionIndexSummary(id=row[0], name=row[1], summary=row[2])
            for row in Collection.objects.filter(id__in=collection_ids).values_list("id", "name", "summary")
        ]

    @instance_cache
    def get_collection_file_info(self, collection_id: int) -> list[CollectionFileInfo]:
        """Fetch file id, summary, and content_type for all files in a collection.

        Used by PromptTemplateContext.get_media_summaries().
        Raises RepositoryLookupError if collection not found.
        """
        collection = self.get_collection(collection_id)
        return [
            CollectionFileInfo(id=row[0], summary=row[1], content_type=row[2])
            for row in collection.files.values_list("id", "summary", "content_type")
        ]

    # --- Files ---

    def create_file(self, filename: str, file_obj: BytesIO, content_type: str | None, purpose: str) -> File:
        """Create a file record. Uses the team from the current session."""
        return File.create(
            filename=filename,
            file_obj=file_obj,
            team_id=self.team.id,
            content_type=content_type,
            purpose=purpose,
        )

    def attach_files_to_chat(self, attachment_type: str, files: list[File] | set[File]) -> None:
        """Attach files to a chat via the session. Covers both CodeNode and llm_node _process_files."""
        self.session.chat.attach_files(attachment_type=attachment_type, files=files)

    # --- Participant ---

    def get_participant_global_data(self) -> dict:
        """Get the current participant's global data."""
        return self.participant.global_data

    def get_participant_schedules(self, **kwargs) -> list:
        """Get scheduled messages for the current participant and experiment."""
        return self.participant.get_schedules_for_experiments(self.session.experiment_id, **kwargs)


class InMemoryPipelineRepository(ORMRepository):
    """Test implementation with no DB access.

    Pre-load data via constructor or direct attribute assignment.
    Uses factory_boy .build() instances for realistic model objects.
    Raises RepositoryLookupError for unconfigured lookups (same as ORMRepository).
    """

    def __init__(self, session=None):
        super().__init__(session)
        self.providers: dict[int, Any] = {}
        self.llm_services: dict[int, Any] = {}
        self.source_materials: dict[int, Any] = {}
        self.collections: dict[int, Any] = {}
        self.collection_files: dict[int, list[CollectionFileInfo]] = {}
        self.files_created: list[dict] = []
        self.history_messages: list[dict] = []
        self.chat_histories: dict[str, Any] = {}
        self.attached_files: list[dict] = []
        self.session_messages: list[BaseMessage] = []
        self.participant_schedules: list = []
        self.participant_global_data: dict = {}
        self.compression_checkpoints: list[dict] = []
        self.provider_models: dict[int, Any] = {}

    def get_llm_provider(self, provider_id):
        if provider_id not in self.providers:
            raise RepositoryLookupError(f"LLM provider with id {provider_id} not found")
        return self.providers[provider_id]

    def get_llm_service(self, provider_id):
        if provider_id not in self.llm_services:
            raise RepositoryLookupError(f"LLM service for provider {provider_id} not configured")
        return self.llm_services[provider_id]

    def get_llm_provider_model(self, model_id):
        if model_id not in self.provider_models:
            raise RepositoryLookupError(f"LLM provider model with id {model_id} not found")
        return self.provider_models[model_id]

    def get_source_material(self, material_id):
        if material_id not in self.source_materials:
            raise RepositoryLookupError(f"SourceMaterial with id {material_id} not found")
        return self.source_materials[material_id]

    def get_collection(self, collection_id):
        if collection_id not in self.collections:
            raise RepositoryLookupError(f"Collection with id {collection_id} not found")
        return self.collections[collection_id]

    def get_collections_in_bulk(self, collection_ids):
        return {cid: self.collections[cid] for cid in collection_ids if cid in self.collections}

    def get_collections_for_search(self, collection_ids):
        return [
            collection
            for cid in collection_ids
            if (collection := self.collections.get(cid)) and getattr(collection, "is_index", False)
        ]

    def get_collection_index_summaries(self, collection_ids):
        results = []
        for cid in collection_ids:
            if cid in self.collections:
                c = self.collections[cid]
                results.append(CollectionIndexSummary(id=c.id, name=c.name, summary=getattr(c, "summary", "")))
        return results

    def get_collection_file_info(self, collection_id):
        if collection_id not in self.collections:
            raise RepositoryLookupError(f"Collection with id {collection_id} not found")
        return list(self.collection_files.get(collection_id, []))

    def get_pipeline_chat_history(self, history_type, name):
        key = f"{history_type}:{name}"
        if key not in self.chat_histories:
            from apps.utils.factories.pipelines import (  # noqa: PLC0415 - lazy: test-only factory
                PipelineChatHistoryFactory,
            )

            self.chat_histories[key] = PipelineChatHistoryFactory.build(type=history_type, name=name)
        return self.chat_histories[key]

    def save_pipeline_chat_message(self, history, human_message, ai_message, node_id):
        record = {
            "history": history,
            "human_message": human_message,
            "ai_message": ai_message,
            "node_id": node_id,
        }
        self.history_messages.append(record)
        from apps.utils.factories.pipelines import (  # noqa: PLC0415 - lazy: test-only factory
            PipelineChatMessagesFactory,
        )

        return PipelineChatMessagesFactory.build(
            id=len(self.history_messages),
            human_message=human_message,
            ai_message=ai_message,
            node_id=node_id,
        )

    def get_session_messages(self, history_mode, exclude_message_id=None, limit=None):
        messages = list(self.session_messages)
        return messages if limit is None else messages[max(len(messages) - limit, 0) :]

    def save_compression_checkpoint(self, checkpoint_message_id, history_type, compression_marker, history_mode):
        self.compression_checkpoints.append(
            {
                "checkpoint_message_id": checkpoint_message_id,
                "history_type": history_type,
                "compression_marker": compression_marker,
                "history_mode": history_mode,
            }
        )

    def create_file(self, filename, file_obj, content_type, purpose):
        team = self.team
        record = {
            "filename": filename,
            "team_id": team.id if team else None,
            "content_type": content_type,
            "purpose": purpose,
        }
        self.files_created.append(record)
        from apps.utils.factories.files import FileFactory  # noqa: PLC0415 - lazy: test-only factory

        return FileFactory.build(id=len(self.files_created), name=filename, content_type=content_type or "")

    def attach_files_to_chat(self, attachment_type, files):
        self.attached_files.append({"session": self.session, "type": attachment_type, "files": files})

    def get_participant_global_data(self):
        return dict(self.participant_global_data)

    def get_participant_schedules(self, **kwargs):
        return list(self.participant_schedules)
