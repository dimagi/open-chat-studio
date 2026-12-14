import inspect
import json
import re
from unittest import mock

import pydantic as pydantic_module
import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory
from pydantic import BaseModel

import apps.experiments.filters  # noqa: F401 — trigger filter registration
from apps.help.agents.code_generate import (
    CodeGenerateAgent,
    CodeGenerateInput,
    CodeGenerateOutput,
    _get_system_prompt,
)
from apps.help.agents.filter import FilterOutput
from apps.help.agents.progress_messages import (
    ProgressMessagesAgent,
    ProgressMessagesInput,
    ProgressMessagesOutput,
)
from apps.help.base import BaseHelpAgent
from apps.help.registry import AGENT_REGISTRY, register_agent
from apps.help.views import run_agent
from apps.pipelines.nodes.base import PipelineState
from apps.pipelines.nodes.context import NodeContext
from apps.pipelines.nodes.nodes import CodeNode
from apps.pipelines.repository import InMemoryPipelineRepository
from apps.utils.factories.team import TeamFactory
from apps.web.dynamic_filters.datastructures import ColumnFilterData


class TestAgentRegistry:
    def test_register_agent_adds_to_registry(self):
        # Use a throwaway class to avoid polluting the registry
        original_registry = AGENT_REGISTRY.copy()
        try:

            @register_agent
            class FakeAgent:
                name = "test_fake"

            assert AGENT_REGISTRY["test_fake"] is FakeAgent
        finally:
            AGENT_REGISTRY.clear()
            AGENT_REGISTRY.update(original_registry)

    def test_register_agent_returns_class_unchanged(self):
        original_registry = AGENT_REGISTRY.copy()
        try:

            @register_agent
            class AnotherFake:
                name = "test_another"

            assert AnotherFake.name == "test_another"
        finally:
            AGENT_REGISTRY.clear()
            AGENT_REGISTRY.update(original_registry)


class StubInput(BaseModel):
    prompt: str


class StubOutput(BaseModel):
    result: str


class StubAgent(BaseHelpAgent[StubInput, StubOutput]):
    name = "stub"
    mode = "low"

    @classmethod
    def get_system_prompt(cls, input):
        return "You are a stub."

    @classmethod
    def get_user_message(cls, input):
        return input.prompt


class StubInputWithTeam(BaseModel):
    prompt: str
    team_id: int


class StubAgentWithTeam(BaseHelpAgent[StubInputWithTeam, StubOutput]):
    name = "stub_with_team"
    mode = "low"

    @classmethod
    def get_system_prompt(cls, input):
        return "You are a stub."

    @classmethod
    def get_user_message(cls, input):
        return input.prompt


class TestBaseHelpAgent:
    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_run_invokes_agent_and_returns_parsed_output(self, mock_build, mock_get_tracer):
        mock_get_tracer.return_value = None
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": StubOutput(result="hello")}
        mock_build.return_value = mock_agent

        agent = StubAgent(input=StubInput(prompt="say hi"))
        result = agent.run()

        assert result == StubOutput(result="hello")
        mock_build.assert_called_once_with("low", "You are a stub.", response_format=StubOutput)
        mock_agent.invoke.assert_called_once_with({"messages": [{"role": "user", "content": "say hi"}]}, config={})


class TestBaseHelpAgentTracing:
    """Tracing is opt-in via OCS_LANGFUSE_PUBLIC_KEY/OCS_LANGFUSE_SECRET_KEY (apps/help/tracing.py).
    get_help_agent_tracer is mocked directly rather than via settings so these tests don't
    depend on env state."""

    def _mock_tracer(self):
        tracer = mock.Mock()
        trace_cm = tracer.trace.return_value
        trace_cm.__enter__ = mock.Mock(return_value=mock.Mock())
        trace_cm.__exit__ = mock.Mock(return_value=False)
        return tracer

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_run_passes_tracing_callback_into_invoke(self, mock_build, mock_get_tracer):
        tracer = self._mock_tracer()
        callback = mock.Mock()
        tracer.get_langchain_callback.return_value = callback
        mock_get_tracer.return_value = tracer

        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": StubOutput(result="hi")}
        mock_build.return_value = mock_agent

        agent = StubAgent(input=StubInput(prompt="hello"))
        agent.run()

        call_kwargs = mock_agent.invoke.call_args.kwargs
        assert call_kwargs["config"]["callbacks"] == [callback]
        tracer.trace.assert_called_once()
        trace_kwargs = tracer.trace.call_args.kwargs
        assert trace_kwargs["inputs"] == {"query": "hello"}
        assert trace_kwargs["session"] is None

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_trace_metadata_includes_team_id_when_input_has_one(self, mock_build, mock_get_tracer):
        tracer = self._mock_tracer()
        tracer.get_langchain_callback.return_value = mock.Mock()
        mock_get_tracer.return_value = tracer

        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": StubOutput(result="hi")}
        mock_build.return_value = mock_agent

        agent = StubAgentWithTeam(input=StubInputWithTeam(prompt="hi", team_id=7))
        agent.run()

        assert tracer.trace.call_args.kwargs["metadata"] == {"team_id": "7"}

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_trace_metadata_omitted_when_input_has_no_team_id(self, mock_build, mock_get_tracer):
        tracer = self._mock_tracer()
        tracer.get_langchain_callback.return_value = mock.Mock()
        mock_get_tracer.return_value = tracer

        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": StubOutput(result="hi")}
        mock_build.return_value = mock_agent

        agent = StubAgent(input=StubInput(prompt="hi"))
        agent.run()

        assert tracer.trace.call_args.kwargs["metadata"] is None

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_run_succeeds_when_tracer_setup_raises(self, mock_build, mock_get_tracer):
        """A Langfuse outage/misconfiguration must not break the underlying feature."""
        tracer = mock.Mock()
        tracer.trace.side_effect = RuntimeError("langfuse unreachable")
        mock_get_tracer.return_value = tracer

        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": StubOutput(result="hi")}
        mock_build.return_value = mock_agent

        agent = StubAgent(input=StubInput(prompt="hi"))
        result = agent.run()

        assert result == StubOutput(result="hi")
        mock_agent.invoke.assert_called_once_with({"messages": [{"role": "user", "content": "hi"}]}, config={})

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_run_succeeds_when_get_tracer_itself_raises(self, mock_build, mock_get_tracer):
        """An out-of-range OCS_LANGFUSE_SAMPLE_RATE makes get_help_agent_tracer() itself raise
        (see normalize_sample_rate); that must not break the underlying feature either."""
        mock_get_tracer.side_effect = ValueError("Sample rate must be between 0.0 and 1.0, got 5.0")

        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": StubOutput(result="hi")}
        mock_build.return_value = mock_agent

        agent = StubAgent(input=StubInput(prompt="hi"))
        result = agent.run()

        assert result == StubOutput(result="hi")
        mock_agent.invoke.assert_called_once_with({"messages": [{"role": "user", "content": "hi"}]}, config={})

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_real_invoke_failure_propagates_untraced(self, mock_build, mock_get_tracer):
        """A genuine bug in agent.invoke() (untraced path) must reach the caller as-is, not
        get caught by _trace()'s own resilience try/except and misreported as a tracing
        failure."""
        mock_get_tracer.return_value = None
        mock_agent = mock.Mock()
        mock_agent.invoke.side_effect = RuntimeError("boom from the actual LLM call")
        mock_build.return_value = mock_agent

        agent = StubAgent(input=StubInput(prompt="hi"))
        with pytest.raises(RuntimeError, match="boom from the actual LLM call"):
            agent.run()

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.base.build_system_agent")
    def test_real_invoke_failure_propagates_when_traced(self, mock_build, mock_get_tracer):
        """Same as above, but with a tracer configured: the traced yield point must not
        swallow a real caller exception either."""
        tracer = self._mock_tracer()
        tracer.get_langchain_callback.return_value = mock.Mock()
        mock_get_tracer.return_value = tracer

        mock_agent = mock.Mock()
        mock_agent.invoke.side_effect = RuntimeError("boom from the actual LLM call")
        mock_build.return_value = mock_agent

        agent = StubAgent(input=StubInput(prompt="hi"))
        with pytest.raises(RuntimeError, match="boom from the actual LLM call"):
            agent.run()


class TestCodeGenerateAgent:
    @mock.patch("apps.help.agents.code_generate.build_system_agent")
    def test_run_returns_valid_code(self, mock_build):
        valid_code = "def main(input: str, **kwargs) -> str:\n    return input"
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"messages": [mock.Mock(text=valid_code)]}
        mock_build.return_value = mock_agent

        with mock.patch("apps.pipelines.nodes.nodes.CodeNode"):
            agent = CodeGenerateAgent(input=CodeGenerateInput(query="write hello world"))
            result = agent.run()

        assert result == CodeGenerateOutput(code=valid_code)

    @mock.patch("apps.help.agents.code_generate.build_system_agent")
    def test_run_retries_on_validation_error(self, mock_build):
        bad_code = "not valid python"
        good_code = "def main(input: str, **kwargs) -> str:\n    return input"

        mock_agent = mock.Mock()
        mock_agent.invoke.side_effect = [
            {"messages": [mock.Mock(text=bad_code)]},
            {"messages": [mock.Mock(text=good_code)]},
        ]
        mock_build.return_value = mock_agent

        with mock.patch("apps.pipelines.nodes.nodes.CodeNode") as mock_code_node:
            mock_code_node.model_validate.side_effect = [
                pydantic_module.ValidationError.from_exception_data("CodeNode", []),
                None,
            ]
            agent = CodeGenerateAgent(input=CodeGenerateInput(query="fix this"))
            result = agent.run()

        assert result == CodeGenerateOutput(code=good_code)
        assert mock_agent.invoke.call_count == 2

    @mock.patch("apps.help.agents.code_generate.build_system_agent")
    def test_run_returns_last_code_after_max_retries(self, mock_build):
        bad_code = "still broken"
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"messages": [mock.Mock(text=bad_code)]}
        mock_build.return_value = mock_agent

        with mock.patch("apps.pipelines.nodes.nodes.CodeNode") as mock_code_node:
            mock_code_node.model_validate.side_effect = pydantic_module.ValidationError.from_exception_data(
                "CodeNode", []
            )
            agent = CodeGenerateAgent(input=CodeGenerateInput(query="fix this"))
            result = agent.run()

        assert result == CodeGenerateOutput(code=bad_code)
        # 1 initial + 3 retries = 4 total
        assert mock_agent.invoke.call_count == 4

    def test_input_validates_query_required(self):
        with pytest.raises(pydantic_module.ValidationError):
            CodeGenerateInput()

    def test_input_context_defaults_to_empty(self):
        inp = CodeGenerateInput(query="hello")
        assert inp.context == ""

    def test_input_team_id_defaults_to_none(self):
        inp = CodeGenerateInput(query="hello")
        assert inp.team_id is None
        assert CodeGenerateInput(query="hello", team_id=7).team_id == 7

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.agents.code_generate.build_system_agent")
    def test_run_passes_trace_config_into_every_retry(self, mock_build, mock_get_tracer):
        """The whole retry loop is one trace, not one per attempt."""
        tracer = mock.Mock()
        trace_cm = tracer.trace.return_value
        trace_cm.__enter__ = mock.Mock(return_value=mock.Mock())
        trace_cm.__exit__ = mock.Mock(return_value=False)
        callback = mock.Mock()
        tracer.get_langchain_callback.return_value = callback
        mock_get_tracer.return_value = tracer

        bad_code = "not valid python"
        good_code = "def main(input: str, **kwargs) -> str:\n    return input"
        mock_agent = mock.Mock()
        mock_agent.invoke.side_effect = [
            {"messages": [mock.Mock(text=bad_code)]},
            {"messages": [mock.Mock(text=good_code)]},
        ]
        mock_build.return_value = mock_agent

        with mock.patch("apps.pipelines.nodes.nodes.CodeNode") as mock_code_node:
            mock_code_node.model_validate.side_effect = [
                pydantic_module.ValidationError.from_exception_data("CodeNode", []),
                None,
            ]
            agent = CodeGenerateAgent(input=CodeGenerateInput(query="fix this"))
            agent.run()

        assert mock_agent.invoke.call_count == 2
        tracer.trace.assert_called_once()  # one trace covers both attempts
        for call in mock_agent.invoke.call_args_list:
            assert call.kwargs["config"]["callbacks"] == [callback]

    def test_build_system_prompt_includes_minimal_diff_instruction_when_current_code_present(self):
        agent = CodeGenerateAgent(input=CodeGenerateInput(query="fix this"))
        prompt = agent._build_system_prompt("def main(input: str, **kwargs) -> str:\n    return input", error=None)
        assert "Make the smallest possible edit" in prompt

    def test_build_system_prompt_omits_minimal_diff_instruction_when_no_current_code(self):
        agent = CodeGenerateAgent(input=CodeGenerateInput(query="write hello world"))
        prompt = agent._build_system_prompt("", error=None)
        assert "Make the smallest possible edit" not in prompt

    def test_build_system_prompt_allows_leading_comments(self):
        agent = CodeGenerateAgent(input=CodeGenerateInput(query="fix this"))
        prompt = agent._build_system_prompt("", error=None)
        assert "Comment lines" in prompt
        assert "nothing else before it" not in prompt

    def test_system_prompt_documents_every_sandbox_function(self):
        node = CodeNode(name="test", node_id="123", django_node=None, code="")
        node._repo = InMemoryPipelineRepository()
        mock_state = PipelineState(outputs={}, experiment_session=None)
        functions = node._get_custom_functions(
            state=mock_state, context=NodeContext(mock_state), output_state=mock_state, print_collectors=[]
        )
        # "_print_" is a RestrictedPython internal hook, not part of the documented API.
        # "http" is documented via its methods (http.get, http.post, ...), not the bare name.
        documented_names = {name for name in functions if not name.startswith("_") and name != "http"}

        prompt = _get_system_prompt()
        missing = sorted(name for name in documented_names if name not in prompt)
        assert not missing, f"Sandbox functions missing from the AI prompt: {missing}"

    def test_documented_signatures_match_real_parameter_names(self):
        node = CodeNode(name="test", node_id="123", django_node=None, code="")
        node._repo = InMemoryPipelineRepository()
        mock_state = PipelineState(outputs={}, experiment_session=None)
        functions = node._get_custom_functions(
            state=mock_state, context=NodeContext(mock_state), output_state=mock_state, print_collectors=[]
        )

        prompt = _get_system_prompt()
        # A prompt-only doc convention (e.g. "def name(args) -> ReturnType:") -- not real code,
        # so parsed with a regex rather than actually executed.
        documented_signatures = dict(re.findall(r"def (\w+)\(([^)]*)\)", prompt))

        def param_names(param_list: str) -> list[str]:
            return [p.split(":")[0].split("=")[0].strip().lstrip("*") for p in param_list.split(",") if p.strip()]

        mismatches = []
        for name, obj in functions.items():
            if name not in documented_signatures or not callable(obj):
                continue
            documented_params = param_names(documented_signatures[name])
            real_params = list(inspect.signature(obj).parameters)
            if documented_params != real_params:
                mismatches.append(f"{name}: documented {documented_params}, real {real_params}")

        assert not mismatches, "Documented parameter names don't match the real signature:\n" + "\n".join(mismatches)

    @pytest.mark.parametrize(
        "name",
        [
            "http.Error",
            "http.TimeoutError",
            "http.ConnectionError",
            "http.InvalidURL",
            "http.RequestLimitExceeded",
            "http.RequestTooLarge",
            "http.ResponseTooLarge",
            "http.AuthProviderError",
        ],
    )
    def test_system_prompt_documents_http_exception(self, name):
        assert name in _get_system_prompt()


class TestProgressMessagesAgent:
    def test_input_team_id_defaults_to_none(self):
        inp = ProgressMessagesInput(chatbot_name="TestBot")
        assert inp.team_id is None
        assert ProgressMessagesInput(chatbot_name="TestBot", team_id=7).team_id == 7

    @mock.patch("apps.help.base.build_system_agent")
    def test_run_returns_messages(self, mock_build):
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {
            "structured_response": ProgressMessagesOutput(messages=["Thinking...", "Almost there..."])
        }
        mock_build.return_value = mock_agent

        agent = ProgressMessagesAgent(
            input=ProgressMessagesInput(chatbot_name="TestBot", chatbot_description="A test bot")
        )
        result = agent.run()

        assert result == ProgressMessagesOutput(messages=["Thinking...", "Almost there..."])
        mock_build.assert_called_once()
        # Verify response_format was passed
        call_kwargs = mock_build.call_args
        assert call_kwargs.kwargs["response_format"] is ProgressMessagesOutput

    @mock.patch("apps.help.base.build_system_agent")
    def test_user_message_includes_name_and_description(self, mock_build):
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": ProgressMessagesOutput(messages=["Working..."])}
        mock_build.return_value = mock_agent

        agent = ProgressMessagesAgent(
            input=ProgressMessagesInput(chatbot_name="MyBot", chatbot_description="Helps with tasks")
        )
        agent.run()

        call_args = mock_agent.invoke.call_args[0][0]
        user_message = call_args["messages"][0]["content"]
        assert "MyBot" in user_message
        assert "Helps with tasks" in user_message

    @mock.patch("apps.help.base.build_system_agent")
    def test_user_message_excludes_empty_description(self, mock_build):
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": ProgressMessagesOutput(messages=["Working..."])}
        mock_build.return_value = mock_agent

        agent = ProgressMessagesAgent(input=ProgressMessagesInput(chatbot_name="MyBot"))
        agent.run()

        call_args = mock_agent.invoke.call_args[0][0]
        user_message = call_args["messages"][0]["content"]
        assert "Description:" not in user_message


class TestRunAgentView:
    """Test the run_agent view directly, bypassing auth decorators via __wrapped__."""

    def _make_request(self, agent_name, body):
        factory = RequestFactory()
        request = factory.post(
            f"/help/{agent_name}/",
            data=json.dumps(body),
            content_type="application/json",
        )
        # Bypass @require_POST (already POST) and @login_and_team_required
        # by calling the innermost function via __wrapped__
        request.team = mock.Mock(id=1)
        request.user = AnonymousUser()
        inner = run_agent.__wrapped__.__wrapped__
        return inner(request, team_slug="test-team", agent_name=agent_name)

    def test_unknown_agent_returns_404(self):
        response = self._make_request("nonexistent", {})
        assert response.status_code == 404

    def test_invalid_input_returns_400(self):
        # code_generate requires "query" field
        response = self._make_request("code_generate", {"bad": "data"})
        assert response.status_code == 400

    @mock.patch("apps.help.agents.code_generate.build_system_agent")
    def test_successful_agent_call(self, mock_build):
        valid_code = "def main(input: str, **kwargs) -> str:\n    return input"
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"messages": [mock.Mock(text=valid_code)]}
        mock_build.return_value = mock_agent

        with mock.patch("apps.pipelines.nodes.nodes.CodeNode"):
            response = self._make_request("code_generate", {"query": "write code"})

        assert response.status_code == 200
        data = json.loads(response.content)
        assert "response" in data
        assert data["response"]["code"] == valid_code

    @pytest.mark.django_db()
    @mock.patch("apps.help.agents.filter.Team")
    @mock.patch("apps.help.agents.filter.build_system_agent")
    def test_successful_filter_agent_call(self, mock_build, mock_team_cls):
        stub_output = FilterOutput(filters=[ColumnFilterData(column="state", operator="any of", value='["setup"]')])
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": stub_output}
        mock_build.return_value = mock_agent
        mock_team_cls.objects.get.return_value = TeamFactory.build(id=1)

        inner = run_agent.__wrapped__.__wrapped__
        request = RequestFactory().post(
            "/help/filter/",
            data=json.dumps({"query": "active sessions", "filter_slug": "session"}),
            content_type="application/json",
        )
        request.team = mock.Mock(id=1)
        request.user = AnonymousUser()

        response = inner(request, team_slug="test-team", agent_name="filter")

        assert response.status_code == 200
        data = json.loads(response.content)
        assert "response" in data
        assert "filters" in data["response"]
        assert data["response"]["filters"][0]["column"] == "state"

    @mock.patch("apps.help.agents.code_generate.build_system_agent")
    def test_agent_error_returns_500(self, mock_build):
        mock_build.side_effect = RuntimeError("boom")
        response = self._make_request("code_generate", {"query": "write code"})
        assert response.status_code == 500
        data = json.loads(response.content)
        assert "error" in data
