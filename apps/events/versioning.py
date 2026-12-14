"""The version specs of the trigger models and of the event action a trigger owns.

Imported from `EventsConfig.ready`. Must not import `apps.events.models` at module level: the models
import the framework this builds on, and the specs name their models by label.
"""

from apps.experiments.versioning import Member, ParamReference, Reference, Strategy, VersionSpec

# The params of each action type that name a database record, by `EventActionType` value.
ACTION_PARAM_KEYS: dict[str, tuple[str, ...]] = {"pipeline_start": ("pipeline_id",)}

TRIGGER_IDENTITY = frozenset({"id", "created_at", "updated_at", "working_version", "is_archived", "experiment"})


class EventActionVersionSpec(VersionSpec):
    """How an action travels: privately, under the trigger that owns it, with the records its params name
    pinned to versions. `EventAction` has no family columns and no mirror column, so the id in `params`
    is the only record of a reference, and which params carry one depends on the action's type."""

    class Meta:
        model = "events.EventAction"
        identity_fields = frozenset({"id", "created_at", "updated_at"})

    pipeline = ParamReference(
        "pipeline_id", "pipelines.Pipeline", Strategy.REUSE_UNCHANGED, mirrored=False, id_type=int
    )

    def members_for(self, row) -> tuple[Member, ...]:
        declared = action_param_references(row.action_type)
        return tuple(m for m in self.members if not isinstance(m, ParamReference) or m in declared)


def action_param_references(action_type: str) -> tuple[ParamReference, ...]:
    """The params of an action of `action_type` that name database records; the export sync translates
    the same params."""
    keys = ACTION_PARAM_KEYS.get(action_type, ())
    return tuple(member for member in EventActionVersionSpec.param_references() if member.key in keys)


class StaticTriggerVersionSpec(VersionSpec):
    """A static trigger travels whole under the chatbot being made, with its own copy of its action."""

    class Meta:
        model = "events.StaticTrigger"
        identity_fields = TRIGGER_IDENTITY
        owner_field = "experiment"

    action = Reference(Strategy.PRIVATE_CLONE)


class TimeoutTriggerVersionSpec(VersionSpec):
    """A timeout trigger travels whole, `config_changed_at` included: the version records when the config
    it carries last changed."""

    class Meta:
        model = "events.TimeoutTrigger"
        identity_fields = TRIGGER_IDENTITY
        owner_field = "experiment"

    action = Reference(Strategy.PRIVATE_CLONE)


class ScheduledTriggerVersionSpec(VersionSpec):
    """A scheduled trigger travels whole but for `fired_at`, lifecycle state: a version or a copy starts unfired."""

    class Meta:
        model = "events.ScheduledTrigger"
        identity_fields = TRIGGER_IDENTITY | {"fired_at"}
        regenerated_fields = {"fired_at": lambda: None}
        owner_field = "experiment"

    action = Reference(Strategy.PRIVATE_CLONE)
