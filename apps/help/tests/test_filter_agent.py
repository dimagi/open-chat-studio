from unittest import mock

import pytest
from pydantic import ValidationError

import apps.experiments.filters  # noqa: F401 — ensure filter subclasses are registered
from apps.help.agents.filter import FilterAgent, FilterInput, FilterOutput, make_get_options_tool
from apps.teams.utils import current_team
from apps.utils.factories.team import MembershipFactory, TeamFactory
from apps.web.dynamic_filters.base import ChoiceColumnFilter, MultiColumnFilter
from apps.web.dynamic_filters.column_filters import ParticipantFilter
from apps.web.dynamic_filters.datastructures import ColumnFilterData


@pytest.mark.django_db()
class TestFilterAgentPrompt:
    def test_system_prompt_contains_schema(self, team):
        input_data = FilterInput(query="test", filter_slug="session", team_id=team.id)
        prompt = FilterAgent.get_system_prompt(input_data)
        # Should contain column names from ExperimentSessionFilter
        assert "participant" in prompt
        assert "tags" in prompt
        assert "channels" in prompt
        assert "state" in prompt

    def test_system_prompt_gives_option_labels(self, team):
        input_data = FilterInput(query="test", filter_slug="participant", team_id=team.id)
        prompt = FilterAgent.get_system_prompt(input_data)
        assert '"label": "Blocked"' in prompt

    def test_system_prompt_contains_operators(self, team):
        input_data = FilterInput(query="test", filter_slug="session", team_id=team.id)
        prompt = FilterAgent.get_system_prompt(input_data)
        assert "contains" in prompt
        assert "any of" in prompt

    def test_system_prompt_for_message_slug(self, team):
        input_data = FilterInput(query="test", filter_slug="message", team_id=team.id)
        prompt = FilterAgent.get_system_prompt(input_data)
        # ChatMessageFilter columns
        assert "tags" in prompt
        assert "last_message" in prompt
        assert "versions" in prompt
        # Should NOT have session-only columns
        assert '"participant"' not in prompt

    @pytest.mark.parametrize(
        ("can_view_queues", "expected"),
        [pytest.param(True, True, id="can-view-queues"), pytest.param(False, False, id="cannot-view-queues")],
    )
    def test_system_prompt_lists_the_annotation_queue_filter_only_for_users_who_can_view_queues(
        self, team_with_users, can_view_queues, expected
    ):
        if can_view_queues:
            user = team_with_users.members.first()
        else:
            user = MembershipFactory.create(team=team_with_users, groups=[]).user
        input_data = FilterInput(query="test", filter_slug="session", team_id=team_with_users.id, user_id=user.id)

        with current_team(team_with_users):
            prompt = FilterAgent.get_system_prompt(input_data)

        assert ('"annotation_queue"' in prompt) is expected

    def test_system_prompt_leaves_out_the_annotation_queue_filter_without_a_user(self, team):
        input_data = FilterInput(query="test", filter_slug="session", team_id=team.id)

        assert '"annotation_queue"' not in FilterAgent.get_system_prompt(input_data)

    def test_unknown_team_raises(self):
        input_data = FilterInput(query="test", filter_slug="session", team_id=0)
        with pytest.raises(ValueError, match="Team with id 0 not found"):
            FilterAgent.get_system_prompt(input_data)

    def test_unknown_slug_raises(self):
        input_data = FilterInput(query="test", filter_slug="nonexistent", team_id=1)
        with pytest.raises(ValueError, match="Unknown filter slug"):
            FilterAgent.get_system_prompt(input_data)

    def test_filter_input_requires_team_id(self):
        with pytest.raises(ValidationError):
            FilterInput(query="test", filter_slug="session")  # missing team_id


class TestMakeGetOptionsTool:
    """Tests for make_get_options_tool() — no DB required."""

    def _make_filter_class(self, filters):
        """Build a minimal MultiColumnFilter subclass with given filter list."""

        class FakeFilter(MultiColumnFilter):
            slug = "fake"
            date_range_column = ""

        FakeFilter.filters = filters
        return FakeFilter

    def _make_choice_filter(self, param, options):
        """Build a ChoiceColumnFilter that returns fixed options from prepare()."""
        f = ChoiceColumnFilter(query_param=param, label=param.title(), column=param)
        f.options = options
        return f

    def test_returns_options_for_choice_filter(self):
        choice_filter = self._make_choice_filter(
            "experiment",
            [{"id": 1, "label": "Alpha"}, {"id": 2, "label": "Beta"}],
        )
        filter_class = self._make_filter_class([choice_filter])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "experiment"})

        assert result["total"] == 2
        assert result["returned"] == 2
        assert result["options"] == [{"id": 1, "label": "Alpha"}, {"id": 2, "label": "Beta"}]

    def test_normalizes_string_options(self):
        """String options (e.g. tags, channels) become {id, label} dicts."""
        choice_filter = self._make_choice_filter("tags", ["urgent", "billing"])
        filter_class = self._make_filter_class([choice_filter])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "tags"})

        assert result["options"] == [
            {"id": "urgent", "label": "urgent"},
            {"id": "billing", "label": "billing"},
        ]

    def test_search_filters_by_label_case_insensitive(self):
        choice_filter = self._make_choice_filter(
            "experiment",
            [{"id": 1, "label": "Alpha Bot"}, {"id": 2, "label": "Beta Bot"}, {"id": 3, "label": "Gamma"}],
        )
        filter_class = self._make_filter_class([choice_filter])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "experiment", "search": "bot"})

        assert result["total"] == 2
        assert result["returned"] == 2
        assert all("Bot" in opt["label"] for opt in result["options"])
        assert "search_matched" not in result  # field absent when search succeeds

    def test_search_no_match_returns_all_options_with_flag(self):
        choice_filter = self._make_choice_filter(
            "experiment",
            [{"id": 1, "label": "Alpha Bot"}, {"id": 2, "label": "Beta Bot"}],
        )
        filter_class = self._make_filter_class([choice_filter])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "experiment", "search": "zzz_no_match"})

        assert result["search_matched"] is False
        assert result["total"] == 2  # all options returned as fallback
        assert len(result["options"]) == 2

    def test_limit_caps_results_but_total_reflects_full_count(self):
        options = [{"id": i, "label": f"Bot {i}"} for i in range(53)]
        choice_filter = self._make_choice_filter("experiment", options)
        filter_class = self._make_filter_class([choice_filter])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "experiment"})

        assert result["total"] == 53
        assert result["returned"] == 50
        assert len(result["options"]) == 50

    def test_error_for_unknown_param(self):
        filter_class = self._make_filter_class([])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "nonexistent"})

        assert "error" in result
        assert "nonexistent" in result["error"]

    def test_error_for_non_choice_filter(self):
        string_filter = ParticipantFilter()
        filter_class = self._make_filter_class([string_filter])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "participant"})

        assert "error" in result

    def test_error_for_a_filter_whose_flag_is_off(self):
        gated = ChoiceColumnFilter(query_param="gated", label="Gated", required_flag="flag_test_gated_filter")
        filter_class = self._make_filter_class([gated])

        tool_fn = make_get_options_tool(filter_class, mock.Mock())
        with mock.patch("apps.web.dynamic_filters.base.flag_is_active_for_team", return_value=False):
            result = tool_fn.invoke({"param": "gated"})

        assert "error" in result

    def test_prepare_is_called_with_team_and_its_return_value_is_used(self):
        """prepare(team) must be called, and the filter it *returns* (not the original instance)
        must supply the options -- prepare() no longer mutates in place. See #4363."""
        choice_filter = mock.Mock(spec=ChoiceColumnFilter)
        choice_filter.query_param = "experiment"
        prepared = mock.Mock(spec=ChoiceColumnFilter)
        prepared.options = [{"id": 99, "label": "Mocked"}]
        choice_filter.prepare.return_value = prepared

        filter_class = self._make_filter_class([choice_filter])
        team = mock.Mock()

        tool_fn = make_get_options_tool(filter_class, team)
        result = tool_fn.invoke({"param": "experiment"})

        choice_filter.prepare.assert_called_once_with(team)
        choice_filter.model_copy.assert_not_called()
        assert result["options"] == [{"id": 99, "label": "Mocked"}]


@pytest.mark.django_db()
class TestFilterAgentRun:
    @mock.patch("apps.help.agents.filter.Team")
    @mock.patch("apps.help.agents.filter.build_system_agent")
    def test_run_passes_options_tool_to_agent(self, mock_build, mock_team_cls):
        """FilterAgent.run() should build one tool and pass it to build_system_agent."""
        stub_output = FilterOutput(filters=[])
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": stub_output}
        mock_build.return_value = mock_agent
        mock_team_cls.objects.get.return_value = TeamFactory.build(id=1)

        agent = FilterAgent(input=FilterInput(query="active sessions", filter_slug="session", team_id=1))
        result = agent.run()

        assert result == stub_output
        call_kwargs = mock_build.call_args.kwargs
        assert "tools" in call_kwargs
        assert len(call_kwargs["tools"]) == 1
        assert call_kwargs["tools"][0].name == "get_filter_options"

    @mock.patch("apps.help.agents.filter.Team")
    @mock.patch("apps.help.agents.filter.build_system_agent")
    def test_run_fetches_team_by_team_id(self, mock_build, mock_team_cls):
        """FilterAgent.run() must look up the team from team_id."""
        stub_output = FilterOutput(filters=[])
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": stub_output}
        mock_build.return_value = mock_agent
        mock_team_cls.objects.get.return_value = TeamFactory.build(id=42)

        agent = FilterAgent(input=FilterInput(query="test", filter_slug="session", team_id=42))
        agent.run()

        mock_team_cls.objects.get.assert_called_once_with(id=42)

    @mock.patch("apps.help.base.get_help_agent_tracer")
    @mock.patch("apps.help.agents.filter.Team")
    @mock.patch("apps.help.agents.filter.build_system_agent")
    def test_run_passes_trace_config_and_team_id_metadata(self, mock_build, mock_team_cls, mock_get_tracer):
        tracer = mock.Mock()
        trace_cm = tracer.trace.return_value
        trace_cm.__enter__ = mock.Mock(return_value=mock.Mock())
        trace_cm.__exit__ = mock.Mock(return_value=False)
        callback = mock.Mock()
        tracer.get_langchain_callback.return_value = callback
        mock_get_tracer.return_value = tracer

        stub_output = FilterOutput(filters=[])
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {"structured_response": stub_output}
        mock_build.return_value = mock_agent
        mock_team_cls.objects.get.return_value = TeamFactory.build(id=42)

        agent = FilterAgent(input=FilterInput(query="active sessions", filter_slug="session", team_id=42))
        agent.run()

        call_kwargs = mock_agent.invoke.call_args.kwargs
        assert call_kwargs["config"]["callbacks"] == [callback]
        assert tracer.trace.call_args.kwargs["metadata"] == {"team_id": "42"}

    @mock.patch("apps.help.agents.filter.Team")
    @mock.patch("apps.help.agents.filter.build_system_agent")
    def test_run_drops_filters_with_an_operator_the_column_does_not_offer(self, mock_build, mock_team_cls):
        """Session ID offers no 'any of' (there is no list to pick from), so a generated 'any of' on it is dropped."""
        mock_agent = mock.Mock()
        mock_agent.invoke.return_value = {
            "structured_response": FilterOutput(
                filters=[
                    ColumnFilterData(column="session_id", operator="any of", value='["a", "b"]'),
                    ColumnFilterData(column="session_id", operator="equals", value="a"),
                    ColumnFilterData(column="participant", operator="any of", value='["x@test.com"]'),
                ]
            )
        }
        mock_build.return_value = mock_agent
        mock_team_cls.objects.get.return_value = TeamFactory.build(id=1)

        agent = FilterAgent(input=FilterInput(query="sessions a or b", filter_slug="session", team_id=1))
        result = agent.run()

        assert [(f.column, f.operator) for f in result.filters] == [
            ("session_id", "equals"),
            ("participant", "any of"),
        ]
