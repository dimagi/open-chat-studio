import json
import logging
import unicodedata
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self

import tiktoken
from langchain_core.messages import BaseMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableLambda, RunnablePassthrough
from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError
from pydantic_core.core_schema import FieldValidationInfo

from apps.annotations.models import Tag, TagCategories
from apps.pipelines.exceptions import (
    NodeUserConfigRunError,
    PipelineNodeBuildError,
    PipelineNodeRunError,
)
from apps.pipelines.models import (
    PipelineChatHistoryModes,
    PipelineChatHistoryTypes,
)
from apps.pipelines.nodes.base import (
    ModelUse,
    OptionsSource,
    PipelineState,
    UiSchema,
    VisibleWhen,
    Widgets,
)
from apps.pipelines.nodes.history_middleware import (
    BaseNodeHistoryMiddleware,
    MaxHistoryLengthHistoryMiddleware,
    SummarizeHistoryMiddleware,
    TruncateTokensHistoryMiddleware,
)
from apps.pipelines.repository import (
    ORMRepository,
    RepositoryLookupError,
    get_llm_provider_type,
    get_prefetched_llm_provider_model,
)
from apps.service_providers.exceptions import ServiceProviderConfigError
from apps.service_providers.llm_service import LlmService
from apps.service_providers.llm_service.decision_backend import DecisionBackend
from apps.service_providers.llm_service.default_models import DECISION_ONLY_TYPES, LLM_MODEL_PARAMETERS
from apps.service_providers.llm_service.model_parameters import BasicParameters
from apps.service_providers.llm_service.retry import with_llm_retry
from apps.service_providers.llm_service.structured_output import NoStructuredOutputError, structured_output_runnable
from apps.service_providers.models import LlmProviderModel, LlmProviderTypes
from apps.utils.json import dict_to_json_schema
from apps.utils.schema_utils import VALID_PROPERTY_NAME_PATTERN, create_model_with_sanitized_names

if TYPE_CHECKING:
    from apps.pipelines.nodes.context import NodeContext

logger = logging.getLogger("ocs.pipelines.nodes")

OptionalInt = Annotated[int | None, BeforeValidator(lambda x: None if isinstance(x, str) and len(x) == 0 else x)]


def _get_llm_provider_model(model_id):
    """Resolve a model from the enclosing prefetch context, falling back to the repository."""
    if (model := get_prefetched_llm_provider_model(model_id)) is not None:
        return model
    return ORMRepository().get_llm_provider_model(model_id)


class OutputMessageTagMixin(BaseModel):
    tag: str = Field(
        default="",
        max_length=Tag._meta.get_field("name").max_length,
        title="Message Tag",
        description="The tag that the output message should be tagged with",
    )

    @field_validator("tag", mode="after")
    @classmethod
    def normalize_tag(cls, value: str) -> str:
        return unicodedata.normalize("NFC", value)

    def get_output_tags(self) -> list[tuple[str, None]]:
        tags: list[tuple[str, None]] = []
        if self.tag:
            tags.append((self.tag, None))
        return tags


DECISION_ONLY_MODEL_MESSAGE = "This model only makes decisions, so only the LLM Router and Decision nodes can use it"
NO_DECISION_BACKEND_MESSAGE = "The selected provider cannot answer decision questions"
DECISION_ONLY_PROVIDER_MESSAGE = "The selected provider only answers decision questions, so it needs a decision model"


def llm_provider_id_field(
    model_use: ModelUse = ModelUse.chat,
    title: str = "LLM Model",
    description: str = "The configured LLM service provider this node calls, e.g. the team's OpenAI account.",
) -> Any:
    return Field(
        ...,
        title=title,
        description=description,
        json_schema_extra=UiSchema(
            widget=Widgets.llm_provider_model,
            options_source=OptionsSource.llm_provider_id,
            model_use=model_use,
        ),
    )


class LLMResponseMixin(BaseModel):
    # Kept in step with the `model_use` of the node's `llm_provider_id_field`.
    model_use: ClassVar[ModelUse] = ModelUse.chat

    llm_provider_id: int = llm_provider_id_field()
    llm_provider_model_id: int = Field(
        ...,
        description=(
            "The model to call, e.g. gpt-4o. Must belong to the same provider type as `llm_provider_id` -- "
            "an OpenAI provider cannot run an Anthropic model."
        ),
        json_schema_extra=UiSchema(widget=Widgets.none, options_source=OptionsSource.llm_provider_model_id),
    )
    llm_model_parameters: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Generation settings passed to the model, such as `temperature`. Which keys are accepted "
            "depends on the model; leave empty to use its defaults."
        ),
        json_schema_extra=UiSchema(widget=Widgets.none),
    )

    @model_validator(mode="before")
    @classmethod
    def ensure_default_parameters(cls, data) -> Self:
        if llm_provider_model_id := data.get("llm_provider_model_id"):
            try:
                model = _get_llm_provider_model(llm_provider_model_id)
            except RepositoryLookupError:
                raise PipelineNodeBuildError(
                    f"LLM provider model with id {llm_provider_model_id} does not exist"
                ) from None
            params_cls = LLM_MODEL_PARAMETERS.get(model.name, BasicParameters)
            # Handle None explicitly by treating it as empty dict
            param_value = data.get("llm_model_parameters") or {}
            data["llm_model_parameters"] = params_cls.model_validate(param_value).model_dump()
        else:
            data["llm_model_parameters"] = {}
        return data

    @model_validator(mode="after")
    def validate_llm_model(self):
        try:
            model = _get_llm_provider_model(self.llm_provider_model_id)
        except RepositoryLookupError as e:
            raise PydanticCustomError(
                "invalid_model",
                str(e),
                {"field": "llm_provider_model_id"},
            ) from None

        self.check_model(model)

        # Validate model parameters
        if params_cls := LLM_MODEL_PARAMETERS.get(model.name):
            params_cls.model_validate(self.llm_model_parameters)

        return self

    def check_model(self, model: LlmProviderModel) -> None:
        """Raise when this node cannot call `model`."""
        if self.model_use == ModelUse.chat and not model.supports_chat:
            raise PydanticCustomError("invalid_model", DECISION_ONLY_MODEL_MESSAGE, {"field": "llm_provider_model_id"})
        try:
            provider_type = LlmProviderTypes[get_llm_provider_type(self.llm_provider_id)]
        except (RepositoryLookupError, KeyError):
            # A provider that cannot be loaded is reported when the node runs.
            return
        if model.supports_chat and provider_type.slug in DECISION_ONLY_TYPES:
            raise PydanticCustomError("invalid_provider", DECISION_ONLY_PROVIDER_MESSAGE, {"field": "llm_provider_id"})
        if not model.supports_chat and not provider_type.has_decision_backend:
            raise PydanticCustomError("invalid_provider", NO_DECISION_BACKEND_MESSAGE, {"field": "llm_provider_id"})

    def get_llm_service(self) -> LlmService:
        try:
            return self.repo.get_llm_service(self.llm_provider_id)
        except RepositoryLookupError:
            # Missing provider is a configuration problem the team can fix; surfaced as a build
            # error so the channel pipeline replies with a canned message without reporting to Sentry.
            raise PipelineNodeBuildError(f"LLM provider with id {self.llm_provider_id} does not exist") from None
        except ServiceProviderConfigError as e:
            # A configured provider that fails to initialise (e.g. credentials that won't decrypt) is an
            # operational failure that may be systemic -- raise a run error so it still reaches Sentry.
            raise PipelineNodeRunError("There was an issue configuring the LLM service provider") from e

    def get_decision_backend(self) -> DecisionBackend:
        """The backend that answers the node's decision model."""
        backend = self.get_llm_service().get_decision_backend()
        if backend is None:
            raise NodeUserConfigRunError(NO_DECISION_BACKEND_MESSAGE)
        return backend

    def get_chat_model(self):
        model_name = self.repo.get_llm_provider_model(self.llm_provider_model_id).name
        logger.debug(f"Calling {model_name} with parameters: {self.llm_model_parameters}")
        return self.get_llm_service().get_chat_model(model_name, **self.llm_model_parameters)


# Shared with the subclasses that re-declare `history_type` only to change its default.
HISTORY_TYPE_DESCRIPTION = (
    "Which past messages to put in the prompt. `none` sends only the current input; `node` "
    "remembers just this node's own turns; `named` shares one history between every node set "
    "to the same `history_name`; `global` uses the participant's whole conversation."
)


class HistoryMixin(LLMResponseMixin):
    history_type: PipelineChatHistoryTypes = Field(
        PipelineChatHistoryTypes.NONE,
        description=HISTORY_TYPE_DESCRIPTION,
        json_schema_extra=UiSchema(widget=Widgets.history, enum_labels=PipelineChatHistoryTypes.labels),
    )
    history_name: str | None = Field(
        None,
        description="The shared history to read and write. Only used when `history_type` is `named`.",
        json_schema_extra=UiSchema(
            widget=Widgets.none,
        ),
    )
    history_mode: PipelineChatHistoryModes = Field(
        default=PipelineChatHistoryModes.SUMMARIZE,
        description=(
            "How to shrink history that outgrows its limit: `summarize` replaces old messages with a "
            "summary, `truncate_tokens` drops them to fit `user_max_token_limit`, and "
            "`max_history_length` keeps only the most recent `max_history_length` messages."
        ),
        json_schema_extra=UiSchema(widget=Widgets.history_mode, enum_labels=PipelineChatHistoryModes.labels),
    )
    user_max_token_limit: int | None = Field(
        None,
        title="Token Limit",
        description="Maximum number of tokens before messages are summarized or truncated.",
        json_schema_extra=UiSchema(
            visible_when=VisibleWhen(
                field="history_mode",
                operator="in",
                value=["summarize", "truncate_tokens"],
            ),
        ),
    )
    max_history_length: int = Field(
        10,
        title="Max History Length",
        description="Chat history will only keep the most recent messages up to this limit.",
        json_schema_extra=UiSchema(
            visible_when=VisibleWhen(
                field="history_mode",
                value="max_history_length",
            ),
        ),
    )

    @field_validator("history_name")
    def validate_history_name(cls, value, info: FieldValidationInfo):
        if info.data.get("history_type") == PipelineChatHistoryTypes.NAMED and not value:
            raise PydanticCustomError("invalid_history_name", "A history name is required for named history")
        return value

    def _get_history_name(self):
        if self.history_type == PipelineChatHistoryTypes.NAMED:
            return self.history_name
        return self.node_id

    @property
    def history_is_disabled(self) -> bool:
        return self.history_type == PipelineChatHistoryTypes.NONE

    @property
    def use_session_history(self) -> bool:
        return self.history_type == PipelineChatHistoryTypes.GLOBAL

    def get_history_mode(self) -> PipelineChatHistoryModes:
        return self.history_mode or PipelineChatHistoryModes.SUMMARIZE

    def get_history(self, exclude_message_id: int | None = None, limit: int | None = None) -> list[BaseMessage]:
        """
        Returns the chat history messages for the node based on its history configuration, only the
        newest `limit` of them when given.

        Global - Returns the chat history of the session up to the summary marker.
        Node/Named - Returns the chat history for this node from the pipeline chat history.
        None/Else - Returns an empty list.
        """
        if self.history_is_disabled:
            return []

        if self.use_session_history:
            return self.repo.get_session_messages(
                self.get_history_mode(), exclude_message_id=exclude_message_id, limit=limit
            )
        else:
            history = self.repo.get_pipeline_chat_history(self.history_type, self._get_history_name())
            return history.get_langchain_messages_until_marker(self.get_history_mode(), limit=limit)

    def store_compression_checkpoint(self, compression_marker: str, checkpoint_message_id: int):
        """Persist the correct compression marker for this node's history mode.

        When `summary` is the literal `COMPRESSION_MARKER`, we record the node's current
        `history_mode` so future fetches know where to stop replaying messages. Otherwise, the
        provided `summary` captures the conversation state up to `checkpoint_message_id`.
        """
        history_type = "global" if self.use_session_history else "node"
        self.repo.save_compression_checkpoint(
            checkpoint_message_id=checkpoint_message_id,
            history_type=history_type,
            compression_marker=compression_marker,
            history_mode=self.get_history_mode(),
        )

    def build_history_middleware(self, system_message: BaseMessage) -> BaseNodeHistoryMiddleware | None:
        """Construct the history compression middleware configured for this node."""
        if self.history_is_disabled:
            return None

        history_mode = self.get_history_mode()

        compressor_kwargs = {
            "node": self,
        }
        if history_mode == PipelineChatHistoryModes.MAX_HISTORY_LENGTH:
            return MaxHistoryLengthHistoryMiddleware(max_history_length=self.max_history_length, **compressor_kwargs)

        specified_token_limit = (
            self.user_max_token_limit
            if self.user_max_token_limit is not None
            else self.repo.get_llm_provider_model(self.llm_provider_model_id).max_token_limit
        )

        # Reserve space for the system message so trigger/keep thresholds reflect usable context
        system_message_tokens = count_tokens_approximately([system_message])
        token_limit = max(specified_token_limit - system_message_tokens, 100)

        if history_mode == PipelineChatHistoryModes.SUMMARIZE:
            return SummarizeHistoryMiddleware(token_limit=token_limit, **compressor_kwargs)

        if history_mode == PipelineChatHistoryModes.TRUNCATE_TOKENS:
            return TruncateTokensHistoryMiddleware(token_limit=token_limit, **compressor_kwargs)
        return None

    def save_history(self, human_message: str, ai_message: str):
        if self.history_is_disabled:
            return None

        if self.use_session_history:
            # Global History is saved outside of the node
            return None

        history = self.repo.get_pipeline_chat_history(self.history_type, self._get_history_name())
        return self.repo.save_pipeline_chat_message(history, human_message, ai_message, self.node_id)


class RouteTagMixin(BaseModel):
    """Optionally tags a router's output message with the route it selected."""

    tag_output_message: bool = Field(
        default=False,
        description="Tag the output message with the selected route",
        json_schema_extra=UiSchema(widget=Widgets.toggle),
    )

    def get_output_tags(self, selected_route, is_default_keyword: bool) -> list[tuple[str, str]]:
        if self.tag_output_message:
            tag_name = f"{self.name}:{selected_route}"
            tag_category = TagCategories.ERROR if is_default_keyword else TagCategories.BOT_RESPONSE
            if is_default_keyword:
                tag_name += ":default"
            return [(tag_name, tag_category)]
        return []


class RouterMixin(BaseModel):
    keywords: list[str] = Field(
        default_factory=list,
        description=(
            "The routes this node can take, one per output. Uppercased and deduplicated on save. "
            "Entry `i` is served by output handle `output_i`, so adding, removing or reordering "
            "keywords rewires the node's outgoing edges."
        ),
        json_schema_extra=UiSchema(widget=Widgets.keywords),
    )
    default_keyword_index: int = Field(
        default=0,
        description=(
            "Position in `keywords` to fall back to when no route matches. Must be a valid index into `keywords`."
        ),
        json_schema_extra=UiSchema(widget=Widgets.none),
    )

    @field_validator("keywords")
    def ensure_keywords_are_uppercase(cls, value):
        if isinstance(value, list):
            return [entry.upper() for entry in value]
        return []

    @field_validator("keywords")
    def ensure_keywords_exist(cls, value, info: FieldValidationInfo):
        if not all(entry for entry in value):
            raise PydanticCustomError("invalid_keywords", "Keywords cannot be empty")
        if len(set(value)) != len(value):
            raise PydanticCustomError("invalid_keywords", "Keywords must be unique")
        return value

    def _create_router_schema(self):
        """Create a Pydantic model for structured router output"""
        route_field = (Literal[tuple(self.keywords)], Field(description="Selected routing destination"))
        return create_model_with_sanitized_names("RouterOutput", {"route": route_field})

    def get_output_map(self):
        """Returns a mapping of the form:
        {"output_1": "keyword 1", "output_2": "keyword_2", ...} where keywords are defined by the user
        """
        return {f"output_{output_num}": keyword for output_num, keyword in enumerate(self.keywords)}


class ExtractStructuredDataNodeMixin:
    def _prompt_chain(self, reference_data):
        template = (
            "Extract user data using the current user data and conversation history as reference. Use JSON output."
            "\nCurrent user data:"
            "\n{reference_data}"
            "\nConversation history:"
            "\n{input}"
            "The conversation history should carry more weight in the outcome. It can change the user's current data"
        )
        prompt = PromptTemplate.from_template(template=template)
        return (
            {"input": RunnablePassthrough()}
            | RunnablePassthrough.assign(reference_data=RunnableLambda(lambda x: reference_data))
            | prompt
        )

    def extraction_chain(self, tool_class, reference_data):
        structured_output = structured_output_runnable(super().get_chat_model(), tool_class)
        return self._prompt_chain(reference_data) | with_llm_retry(structured_output)

    def _process(self, state: PipelineState, context: "NodeContext") -> PipelineState:
        ToolClass = self.get_tool_class(json.loads(self.data_schema))
        reference_data = self.get_reference_data(context)
        prompt_token_count = self._get_prompt_token_count(reference_data, ToolClass.model_json_schema())
        message_chunks = self.chunk_messages(context.input, prompt_token_count=prompt_token_count)

        new_reference_data = reference_data
        extracted = False
        for message_chunk in message_chunks:
            chain = self.extraction_chain(tool_class=ToolClass, reference_data=new_reference_data)
            try:
                output = chain.invoke(message_chunk, config=self._config).model_dump()
            except NoStructuredOutputError as e:
                logger.warning(
                    "Node %s extracted nothing from a chunk (stop reason: %s)", self.name, e.reason or "none"
                )
                continue
            extracted = True
            # TOOO: tracing
            # self.logger.info(
            #     f"Chunk {idx}",
            #     input=f"\nReference data:\n{new_reference_data}\nChunk data:\n{message_chunk}\n\n",
            #     output=f"\nExtracted data:\n{output}",
            # )
            new_reference_data = self.update_reference_data(output, new_reference_data)

        if not extracted:
            return self.get_unextracted_output(context)
        return self.get_node_output(context, new_reference_data)

    def get_node_output(self, context: "NodeContext", output_data) -> PipelineState:
        raise NotImplementedError()

    def get_unextracted_output(self, context: "NodeContext") -> PipelineState:
        raise NotImplementedError()

    def get_reference_data(self, context: "NodeContext"):
        return ""

    def update_reference_data(self, new_data: dict, reference_data: dict) -> dict:
        return new_data

    def _get_tiktoken_encoding_name(self, model_name: str) -> str:
        """Return a tiktoken encoding name for the given model, falling back to 'gpt2'."""
        try:
            return tiktoken.encoding_for_model(model_name).name
        except KeyError:
            return "gpt2"

    def _get_prompt_token_count(self, reference_data: dict | str, json_schema: dict) -> int:
        llm_provider_model = self.repo.get_llm_provider_model(self.llm_provider_model_id)
        encoding_name = self._get_tiktoken_encoding_name(llm_provider_model.name)
        encoding = tiktoken.get_encoding(encoding_name)
        prompt_chain = self._prompt_chain(reference_data)
        # If we invoke the chain with an empty input, we get the prompt without the conversation history, which
        # is what we want.
        output = prompt_chain.invoke(input="")
        json_schema_tokens = len(encoding.encode(json.dumps(json_schema)))
        return len(encoding.encode(output.text)) + json_schema_tokens

    def chunk_messages(self, input: str, prompt_token_count: int) -> list[str]:
        """Chunk messages using a splitter that considers the token count.
        Strategy:
        - chunk_size (in tokens) = The LLM's token limit - prompt_token_count
        - chunk_overlap is chosen to be 20%

        Note:
        Since we don't know the token limit of the LLM, we assume it to be 8192.
        """
        llm_provider_model = self.repo.get_llm_provider_model(self.llm_provider_model_id)
        model_token_limit = llm_provider_model.max_token_limit
        overlap_percentage = 0.2
        chunk_size_tokens = model_token_limit - prompt_token_count
        overlap_tokens = int(chunk_size_tokens * overlap_percentage)
        # TODO: tracing
        # self.logger.debug(f"Chunksize in tokens: {chunk_size_tokens} with {overlap_tokens} tokens overlap")

        encoding_name = self._get_tiktoken_encoding_name(llm_provider_model.name)

        from langchain_text_splitters import (  # noqa: PLC0415 - TID253: heavy lib, slow startup
            RecursiveCharacterTextSplitter,
        )

        text_splitter = RecursiveCharacterTextSplitter.from_tiktoken_encoder(
            encoding_name=encoding_name,
            chunk_size=chunk_size_tokens,
            chunk_overlap=overlap_tokens,
        )

        return text_splitter.split_text(input)

    def get_tool_class(self, data: dict):
        return dict_to_json_schema(data)


def _collect_invalid_schema_keys(schema: dict) -> list[str]:
    """Recursively collect property keys that violate Anthropic's naming rules, mirroring ``dict_to_json_schema``."""
    invalid = []
    for key, val in schema.items():
        if not VALID_PROPERTY_NAME_PATTERN.match(key):
            invalid.append(key)
        if isinstance(val, list) and val and isinstance(val[0], dict):
            invalid.extend(_collect_invalid_schema_keys(val[0]))
    return invalid


class StructuredDataSchemaValidatorMixin:
    @field_validator("data_schema")
    def validate_data_schema(cls, value):
        try:
            parsed_value = json.loads(value)
        except json.JSONDecodeError as e:
            raise PydanticCustomError("invalid_schema", "Invalid schema") from e

        if not isinstance(parsed_value, dict) or len(parsed_value) == 0:
            raise PydanticCustomError("invalid_schema", "Invalid schema")

        invalid_keys = _collect_invalid_schema_keys(parsed_value)
        if invalid_keys:
            raise PydanticCustomError(
                "invalid_schema",
                "Schema property names can only contain letters, numbers, underscores, dots and hyphens, "
                "and must be between 1 and 64 characters long. Invalid names: {keys}",
                {"keys": ", ".join(repr(k) for k in invalid_keys)},
            )

        return value
