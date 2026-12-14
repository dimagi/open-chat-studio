from __future__ import annotations

import functools
import json
import logging
from pathlib import Path
from typing import ClassVar, Literal

from langchain_core.tools import tool
from pydantic import BaseModel

from apps.help.agent import build_system_agent
from apps.help.base import BaseHelpAgent
from apps.help.registry import register_agent
from apps.teams.models import Team
from apps.users.models import CustomUser
from apps.web.dynamic_filters.base import (
    ChoiceColumnFilter,
    MultiColumnFilter,
    get_filter_registry,
    get_filter_schema,
)
from apps.web.dynamic_filters.datastructures import ColumnFilterData

logger = logging.getLogger(__name__)


@functools.cache
def _get_system_prompt():
    return (Path(__file__).parent.parent / "filter_system_prompt.md").read_text()


def _get_filter_class(filter_slug: str) -> type[MultiColumnFilter]:
    registry = get_filter_registry()
    filter_class = registry.get(filter_slug)
    if filter_class is None:
        raise ValueError(f"Unknown filter slug: {filter_slug!r}. Available: {sorted(registry.keys())}")
    return filter_class


def _get_team(team_id: int) -> Team:
    try:
        return Team.objects.get(id=team_id)
    except Team.DoesNotExist as e:
        raise ValueError(f"Team with id {team_id} not found") from e


def _get_user(user_id: int | None) -> CustomUser | None:
    return CustomUser.objects.filter(id=user_id).first() if user_id is not None else None


def make_get_options_tool(filter_class, team, user=None):
    """Return a LangChain tool that fetches options for a choice filter parameter.

    The tool is closed over filter_class and team so it can call prepare(team)
    on the appropriate ColumnFilter instance without needing extra arguments.
    """
    _options_cache: dict[str, list[dict]] = {}  # param -> normalized options (cached per agent run)

    @tool
    def get_filter_options(param: str, search: str = "") -> dict:
        """Get available options for a choice or exclusive_choice filter parameter.

        Call this tool before using a choice/exclusive_choice filter to look up
        valid option values. Use the returned option IDs (not labels) as filter values.

        Args:
            param: The filter query_param name (e.g. 'experiment', 'tags', 'channels').
            search: Optional case-insensitive substring to filter options by label.

        Returns:
            Dict with 'options' (list of {id, label}), 'returned' (count returned),
            'total' (total matching before limit is applied).
            On error, returns {'error': '<message>'}.
        """
        filter_component = next(
            (f for f in filter_class.available_filters(team, user) if f.query_param == param),
            None,
        )
        if filter_component is None:
            return {"error": f"No filter with param {param!r} found"}
        if not isinstance(filter_component, ChoiceColumnFilter):
            return {"error": f"Filter {param!r} does not have options (type: {filter_component.type})"}

        if param not in _options_cache:
            try:
                instance = filter_component.prepare(team)

                normalized = []
                for opt in instance.options:
                    if isinstance(opt, str):
                        normalized.append({"id": opt, "label": opt})
                    elif isinstance(opt, dict) and "label" in opt:
                        normalized.append({"id": opt.get("id", opt["label"]), "label": str(opt["label"])})

                _options_cache[param] = normalized
            except Exception as exc:
                logger.exception(
                    "Failed to resolve options for filter param %r (filter_class=%s)",
                    param,
                    filter_class.__name__,
                )
                return {"error": f"Failed to resolve options for {param!r}: {exc}"}

        normalized = _options_cache[param]

        search_matched = True
        if search:
            needle = search.lower()
            normalized = [opt for opt in normalized if needle in opt["label"].lower()]
            if not normalized:
                # search found nothing — fall back to full list so the agent can still pick
                search_matched = False
                normalized = _options_cache[param]

        limit = 50
        total = len(normalized)
        limited = normalized[:limit]
        result = {"options": limited, "returned": len(limited), "total": total}
        if not search_matched:
            result["search_matched"] = False
        return result

    return get_filter_options


class FilterInput(BaseModel):
    query: str
    filter_slug: str
    team_id: int
    user_id: int | None = None


class FilterOutput(BaseModel):
    filters: list[ColumnFilterData]


@register_agent
class FilterAgent(BaseHelpAgent[FilterInput, FilterOutput]):
    name: ClassVar[str] = "filter"
    mode: ClassVar[Literal["high", "low"]] = "low"

    @classmethod
    def get_system_prompt(cls, input: FilterInput) -> str:
        return cls._build_system_prompt(
            filter_class=_get_filter_class(input.filter_slug),
            team=_get_team(input.team_id),
            user=_get_user(input.user_id),
        )

    @classmethod
    def _build_system_prompt(cls, *, filter_class: type[MultiColumnFilter], team: Team, user=None) -> str:
        schema = get_filter_schema(filter_class, team=team, user=user)
        template = _get_system_prompt()
        return template.format(schema=json.dumps(schema, indent=2), date_range_column=filter_class.date_range_column)

    @classmethod
    def get_user_message(cls, input: FilterInput) -> str:
        return input.query

    def run(self) -> FilterOutput:
        filter_class = _get_filter_class(self.input.filter_slug)
        team = _get_team(self.input.team_id)
        user = _get_user(self.input.user_id)
        options_tool = make_get_options_tool(filter_class, team, user)
        with self._trace({"query": self.get_user_message(self.input)}) as trace_config:
            agent = build_system_agent(
                self.mode,
                self._build_system_prompt(filter_class=filter_class, team=team, user=user),
                tools=[options_tool],
                response_format=self._get_output_type(),
            )
            response = agent.invoke(
                {"messages": [{"role": "user", "content": self.get_user_message(self.input)}]},
                config=trace_config,
            )
        output = self.parse_response(response)
        return FilterOutput(
            filters=_drop_unsupported_operators(output.filters, filter_class=filter_class, team=team, user=user)
        )


def _drop_unsupported_operators(
    filters: list[ColumnFilterData], *, filter_class: type[MultiColumnFilter], team: Team, user=None
) -> list[ColumnFilterData]:
    """Drop filters whose operator the column does not offer. The model can ignore the operators in its prompt."""
    columns = filter_class.available_filters(team, user)
    operators_by_column = {f.query_param: {op.value for op in f.operators} for f in columns}
    kept = []
    for item in filters:
        allowed = operators_by_column.get(item.column)
        if allowed is not None and item.operator not in allowed:
            logger.warning("Filter agent returned unsupported operator %r for %r", item.operator, item.column)
            continue
        kept.append(item)
    return kept
