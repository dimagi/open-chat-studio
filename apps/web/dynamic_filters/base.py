from __future__ import annotations

import json
import logging
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from django.db.models import Q, QuerySet
from pydantic import BaseModel, Field, computed_field

from apps.teams.utils import flag_is_active_for_team

from .datastructures import FilterParams

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .datastructures import ColumnFilterData

logger = logging.getLogger("ocs.filters")


class Operators(StrEnum):
    """Enum for filter operators used in dynamic filters."""

    EQUALS = "equals"
    CONTAINS = "contains"
    DOES_NOT_CONTAIN = "does not contain"
    STARTS_WITH = "starts with"
    ENDS_WITH = "ends with"
    ON = "on"
    BEFORE = "before"
    AFTER = "after"
    ANY_OF = "any of"
    ALL_OF = "all of"
    EXCLUDES = "excludes"
    RANGE = "range"


TYPE_STRING = "string"
TYPE_TIMESTAMP = "timestamp"
TYPE_CHOICE = "choice"
TYPE_EXCLUSIVE_CHOICE = "exclusive_choice"

TYPE_ANNOTATION = Literal[TYPE_STRING, TYPE_TIMESTAMP, TYPE_CHOICE, TYPE_EXCLUSIVE_CHOICE]

FIELD_TYPE_FILTERS = {
    TYPE_STRING: [
        Operators.EQUALS,
        Operators.CONTAINS,
        Operators.DOES_NOT_CONTAIN,
        Operators.STARTS_WITH,
        Operators.ENDS_WITH,
        Operators.ANY_OF,
    ],
    TYPE_TIMESTAMP: [Operators.ON, Operators.BEFORE, Operators.AFTER, Operators.RANGE],
    TYPE_CHOICE: [Operators.ANY_OF, Operators.ALL_OF, Operators.EXCLUDES],
    TYPE_EXCLUSIVE_CHOICE: [Operators.ANY_OF, Operators.EXCLUDES],
}

DATE_RANGE_OPTIONS = [
    {"label": "Last 1 Hour", "value": "1h"},
    {"label": "Last 1 Day", "value": "1d"},
    {"label": "Last 7 Days", "value": "7d"},
    {"label": "Last 14 Days", "value": "14d"},
    {"label": "Last 30 Days", "value": "30d"},
    {"label": "Last 3 Months", "value": "90d"},
    {"label": "Last Year", "value": "365d"},
]


class MultiColumnFilter:
    """
    A container for a list of ColumnFilter instances that can be applied to a queryset.

    This class is used to combine multiple filters into a single filter that can be applied to a queryset.
    It iterates through a list of `ColumnFilter`s and applies them to a queryset based on the
    filter parameters from the request.

    Attributes:
        filters: A list of `ColumnFilter` instances.
        date_range_column: The query_param of the default timestamp filter used for date range queries.
    """

    slug: ClassVar[str] = ""
    filters: ClassVar[Sequence[ColumnFilter]]
    date_range_column: ClassVar[str] = ""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if col := cls.__dict__.get("date_range_column", ""):
            query_params = {f.query_param for f in cls.__dict__.get("filters", [])}
            if query_params and col not in query_params:
                raise ValueError(
                    f"{cls.__name__}.date_range_column={col!r} does not match "
                    f"any filter query_param. Available: {sorted(query_params)}"
                )

    @classmethod
    def available_filters(cls, team, user=None) -> list[ColumnFilter]:
        """The filters `user` may use in `team`: see `ColumnFilter.is_available_for`."""
        return [f for f in cls.filters if f.is_available_for(team, user)]

    @classmethod
    def columns(cls, team, **kwargs) -> dict[str, dict]:
        instances = [f.prepare(team, **kwargs) for f in cls.available_filters(team, kwargs.get("user"))]
        return {filter_component.query_param: filter_component.model_dump() for filter_component in instances}

    @classmethod
    def restrict_params(cls, filter_params: FilterParams, user) -> FilterParams:
        """Drop the filters in `filter_params` that use a filter `user` lacks the permission for."""
        forbidden = {f.query_param for f in cls.filters if not f.is_permitted_for(user)}
        if not forbidden:
            return filter_params
        return FilterParams(column_filters=[f for f in filter_params.filters if f.column not in forbidden])

    def prepare_queryset(self, queryset):
        """Hook for subclasses to modify the queryset before applying filters."""
        return queryset

    def apply(self, queryset: QuerySet, filter_params: FilterParams, timezone=None, user=None) -> QuerySet:
        """Applies the filters to the given queryset based on the `self.filter_params`.

        Every filter is applied, including one whose `required_flag` is off, so saved filters
        keep working after a flag is turned off. When `user` is given, filters they lack the
        `required_permission` for are ignored; see `restrict_params`. Callers handling a
        request pass the user. Code that applies stored filters (background tasks) passes
        none, so params must be restricted before they are stored or handed to a task.

        Contract: every `ColumnFilter` in `self.filters` must produce a queryset with at
        most one row per outer-model row. There is no trailing ``.distinct()`` to dedupe
        — filters that traverse a one-to-many relation (`chat__messages__*`,
        `chat__messages__tags__*`, etc.) must use ``Exists`` subqueries rather than JOINs,
        otherwise the page query and ``COUNT(*)`` will return duplicate rows.

        See ``MessageTimestampFilter`` for the EXISTS pattern applied to a column
        traversal, and ``ChatMessageTagsFilter`` for the chat-or-message tag check.
        """
        queryset = self.prepare_queryset(queryset)
        if user is not None:
            filter_params = self.restrict_params(filter_params, user)

        for filter_component in self.filters:
            queryset = filter_component.apply(queryset, filter_params, timezone)

        return queryset


class ColumnFilter(BaseModel):
    """
    Abstract base class for a single column filter.

    Each `ColumnFilter` implementation is responsible for applying a specific filter to a queryset.
    It bridges the gap between URL query parameters and ORM filters. When a request contains an
    `f_<query_param>` value parameter (paired with an `op_<query_param>` operator parameter) whose
    `<query_param>` matches this filter's `query_param`, this filter processes the associated
    operator and value to generate the appropriate database query.

    Attributes:
        query_param: The name of the query parameter used in the URL to identify this filter.
        required_flag: A feature flag that must be active for the team before the filter is offered.
        required_permission: A permission the user must have before the filter is offered.
    """

    query_param: str
    label: str
    type: TYPE_ANNOTATION
    column: str | None = None
    description: str = ""
    required_flag: str | None = Field(default=None, exclude=True)
    required_permission: str | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def operators(self) -> list[Operators]:
        return FIELD_TYPE_FILTERS[self.type]

    def is_available_for(self, team, user=None) -> bool:
        """True when `team` has the filter's feature flag active and `user` has its permission.

        A filter with a `required_permission` is never available without a user.
        """
        if self.required_flag is not None and not flag_is_active_for_team(team, self.required_flag):
            return False
        return self.is_permitted_for(user)

    def is_permitted_for(self, user) -> bool:
        """True when the filter needs no permission, or `user` has it."""
        return self.required_permission is None or (user is not None and user.has_perm(self.required_permission))

    def prepare(self, team, **kwargs) -> ColumnFilter:
        """Return this filter, or a copy with options set -- `filters` lists on
        MultiColumnFilter subclasses are shared, so a subclass must not mutate `self` here."""
        return self

    def values_list(self, json_value: str) -> list[str]:
        try:
            return json.loads(json_value)
        except json.JSONDecodeError:
            logger.exception("Failed to decode JSON for filter value: %s: %s", self.query_param, json_value)
        return []

    def parse_query_value(self, query_value) -> any:
        """Parses the query value from the URL into a format suitable for filtering."""
        return query_value

    def apply(self, queryset: QuerySet, filter_params: FilterParams, timezone=None) -> QuerySet:
        """Apply every filter targeting this column, combining them with AND.

        A column may appear more than once — the UI expresses a date range as
        ``after X`` plus ``before Y`` on the same column — so each one narrows the
        queryset further.
        """
        for column_filter in filter_params.get_all(self.query_param):
            if column_filter:
                queryset = self._apply_one(queryset, column_filter, timezone)
        return queryset

    def _apply_one(self, queryset: QuerySet, column_filter: ColumnFilterData, timezone=None) -> QuerySet:
        operator = column_filter.operator.replace(" ", "_").lower()
        if method := getattr(self, f"apply_{operator}", None):
            parsed_value = self.parse_query_value(column_filter.value)
            if parsed_value not in (None, "", []):
                return method(queryset, parsed_value, timezone)
        return queryset


class ChoiceColumnFilter(ColumnFilter):
    type: str = TYPE_EXCLUSIVE_CHOICE
    options: list[str | dict[str, Any]] = Field(default_factory=list)

    def parse_query_value(self, query_value) -> any:
        return self.values_list(query_value)

    def apply_any_of(self, queryset, value, timezone=None) -> QuerySet:
        return queryset.filter(**{f"{self.column}__in": value})

    def apply_all_of(self, queryset, value, timezone=None) -> QuerySet:
        for val in value:
            queryset = queryset.filter(**{f"{self.column}": val})
        return queryset

    def apply_excludes(self, queryset, value, timezone=None) -> QuerySet:
        return queryset.exclude(**{f"{self.column}__in": value})


class StringColumnFilter(ColumnFilter):
    type: str = TYPE_STRING
    columns: list[str] = Field(default_factory=list)
    # 'any of' needs a list of values to pick from, which the UI only fetches for some columns
    allow_any_of: bool = False

    @computed_field
    @property
    def operators(self) -> list[Operators]:
        operators = FIELD_TYPE_FILTERS[self.type]
        if self.allow_any_of:
            return operators
        return [op for op in operators if op != Operators.ANY_OF]

    def _apply_with_lookup(self, queryset, lookup, value):
        """Apply filter with optional OR logic across multiple columns.
        queryset: The queryset to filter
        lookup: The Django lookup to use (e.g., 'icontains', 'istartswith'), or None for exact match
        value: The value to filter by
        """

        # Build Q object for OR logic
        q = Q()

        for col in self.columns:
            filter_key = f"{col}__{lookup}" if lookup else col
            q |= Q(**{filter_key: value})

        return queryset.filter(q)

    def apply_equals(self, queryset, value, timezone=None) -> QuerySet:
        return self._apply_with_lookup(queryset, None, value)

    def apply_contains(self, queryset, value, timezone=None) -> QuerySet:
        return self._apply_with_lookup(queryset, "icontains", value)

    def apply_does_not_contain(self, queryset, value, timezone=None) -> QuerySet:
        # For exclusion: exclude if it matches ANY column
        q = Q()
        for col in self.columns:
            q |= Q(**{f"{col}__icontains": value})

        return queryset.exclude(q)

    def apply_starts_with(self, queryset, value, timezone=None) -> QuerySet:
        return self._apply_with_lookup(queryset, "istartswith", value)

    def apply_ends_with(self, queryset, value, timezone=None) -> QuerySet:
        return self._apply_with_lookup(queryset, "iendswith", value)

    def apply_any_of(self, queryset, value, timezone=None) -> QuerySet:
        if values := self.values_list(value):
            # OR logic across multiple columns
            q = Q()
            for col in self.columns:
                q |= Q(**{f"{col}__in": values})
            return queryset.filter(q)

        return queryset


def _schema_option(option: str | dict[str, Any]) -> str | dict[str, Any]:
    """A static option as the filter agent sees it: a plain value, or its id with its label."""
    if isinstance(option, str):
        return option
    if "id" not in option:
        return str(option.get("label", option))
    return {"id": option["id"], "label": str(option.get("label", option["id"]))}


def get_filter_schema(filter_class: type[MultiColumnFilter], team=None, user=None) -> dict[str, dict]:
    """Extract static schema from a MultiColumnFilter for use in AI prompts.

    Returns a dict keyed by query_param with label, type, description, and operators.
    For choice filters with pre-populated (static) options the options list is included, each option
    as a plain value or an `{"id", "label"}` dict, so agents can use values directly without a tool call.
    Dynamic filters (whose options come from prepare()) have no options entry, signalling that
    get_filter_options must be called to discover valid IDs.
    Does not call prepare(). When `team` is given, filters `user` may not use in it are left out.
    """
    filters = filter_class.filters if team is None else filter_class.available_filters(team, user)
    schema = {}
    for f in filters:
        entry: dict[str, Any] = {
            "label": f.label,
            "type": f.type,
            "description": f.description,
            "operators": [op.value for op in f.operators],
        }
        if isinstance(f, ChoiceColumnFilter) and f.options:
            entry["options"] = [_schema_option(opt) for opt in f.options]
        schema[f.query_param] = entry
    return schema


def get_filter_registry() -> dict[str, type[MultiColumnFilter]]:
    """Build registry of slug -> MultiColumnFilter class from direct subclasses.

    Imports known filter modules to ensure subclasses are registered
    regardless of import order.
    """
    import apps.experiments.filters  # noqa: F401, PLC0415 - registration: load filter subclasses regardless of import order
    import apps.human_annotations.filters  # noqa: F401, PLC0415 - registration: load filter subclasses regardless of import order
    import apps.ocs_notifications.filters  # noqa: F401, PLC0415 - registration: load filter subclasses regardless of import order
    import apps.participants.filters  # noqa: F401, PLC0415 - registration: load filter subclasses regardless of import order
    import apps.trace.filters  # noqa: F401, PLC0415 - registration: load filter subclasses regardless of import order

    return {cls.slug: cls for cls in MultiColumnFilter.__subclasses__() if getattr(cls, "slug", "")}
