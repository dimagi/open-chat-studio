"""The trigger specs and the action each trigger owns, driven through the chatbot that owns the triggers."""

import pytest

from apps.events.models import EventActionType, StaticTriggerType
from apps.events.versioning import (
    EventActionVersionSpec,
    ScheduledTriggerVersionSpec,
    StaticTriggerVersionSpec,
    TimeoutTriggerVersionSpec,
    action_param_references,
)
from apps.experiments.checks import check_spec
from apps.experiments.versioning import VersionSpecError
from apps.utils.factories.events import (
    EventActionFactory,
    ScheduledTriggerFactory,
    StaticTriggerFactory,
    TimeoutTriggerFactory,
)
from apps.utils.factories.experiment import ExperimentFactory, SourceMaterialFactory
from apps.utils.factories.pipelines import NodeFactory, PipelineFactory
from apps.utils.tests.versioning_helpers import assert_family, assert_snapshot

SPECS = [StaticTriggerVersionSpec, TimeoutTriggerVersionSpec, ScheduledTriggerVersionSpec, EventActionVersionSpec]


@pytest.mark.parametrize("spec_cls", SPECS, ids=lambda spec_cls: spec_cls.__name__)
def test_the_spec_is_clean(spec_cls):
    assert check_spec(spec_cls) == []


def test_only_a_pipeline_start_action_names_a_record():
    assert [(m.key, m.model_label) for m in action_param_references("pipeline_start")] == [
        ("pipeline_id", "pipelines.Pipeline")
    ]
    assert action_param_references("log") == ()


@pytest.mark.django_db()
def test_an_unmirrored_reference_is_displayed_by_the_id_in_params():
    pipeline = PipelineFactory()
    action = EventActionFactory(action_type=EventActionType.PIPELINE_START, params={"pipeline_id": pipeline.id})
    member = EventActionVersionSpec.pipeline

    assert member.resolve_for_display(action, pipeline.id) == pipeline
    assert member.related_names_to_prefetch() == ([], [])


@pytest.mark.django_db()
@pytest.mark.parametrize(
    "factory",
    [StaticTriggerFactory, TimeoutTriggerFactory, ScheduledTriggerFactory],
    ids=["static", "timeout", "scheduled"],
)
def test_a_trigger_travels_only_under_a_chatbot(factory):
    trigger = factory()

    with pytest.raises(VersionSpecError, match="travels under its experiment"):
        trigger.create_new_version()

    assert not trigger.versions.exists()


def _pipeline_start_trigger(experiment, pipeline_id):
    return StaticTriggerFactory(
        experiment=experiment,
        type=StaticTriggerType.CONVERSATION_END,
        action=EventActionFactory(
            action_type=EventActionType.PIPELINE_START,
            params={"pipeline_id": pipeline_id, "input_type": "last_message"},
        ),
    )


@pytest.mark.django_db()
class TestPublish:
    def test_each_trigger_is_versioned_with_a_private_copy_of_its_action(self):
        experiment = ExperimentFactory()
        static = StaticTriggerFactory(
            experiment=experiment,
            type=StaticTriggerType.CONVERSATION_END,
            action=EventActionFactory(action_type=EventActionType.LOG, params={"key": "value"}),
        )
        timeout = TimeoutTriggerFactory(experiment=experiment, delay=60, total_num_triggers=3)
        scheduled = ScheduledTriggerFactory(experiment=experiment, fired_at="2024-01-01 00:00:00+00:00")

        version = experiment.create_new_version()

        pairs = [
            (static, version.static_triggers.get()),
            (timeout, version.timeout_triggers.get()),
            (scheduled, version.scheduled_triggers.get()),
        ]
        for working, versioned in pairs:
            assert_family(versioned, working)
            assert_snapshot(working, versioned, changed={"action"})
            assert versioned.experiment_id == version.id
            assert (versioned.action.action_type, versioned.action.params) == (
                working.action.action_type,
                working.action.params,
            )
        assert version.timeout_triggers.get().config_changed_at == timeout.config_changed_at
        assert version.scheduled_triggers.get().fired_at is None

    def test_an_action_nothing_pins_is_written_once(self):
        """`EventAction.save` recalculates schedules on an update, which params from before the schedule
        fields existed cannot survive."""
        experiment = ExperimentFactory()
        StaticTriggerFactory(
            experiment=experiment,
            type=StaticTriggerType.CONVERSATION_END,
            action=EventActionFactory(action_type=EventActionType.SCHEDULETRIGGER, params={"name": "legacy"}),
        )

        version = experiment.create_new_version()
        copy = experiment.create_new_version(is_copy=True)
        experiment.revert_to_version(version)

        for chatbot in (version, copy, experiment):
            assert chatbot.static_triggers.get().action.params == {"name": "legacy"}

    def test_a_pipeline_param_is_pinned_once_and_reused_while_the_pipeline_is_unchanged(self):
        experiment = ExperimentFactory()
        pipeline = PipelineFactory(team=experiment.team)
        trigger = _pipeline_start_trigger(experiment, pipeline.id)

        first = experiment.create_new_version()
        second = experiment.create_new_version()

        pinned = first.static_triggers.get().action.params["pipeline_id"]
        assert pinned == pipeline.versions.get().id
        assert second.static_triggers.get().action.params["pipeline_id"] == pinned
        trigger.action.refresh_from_db()
        assert trigger.action.params["pipeline_id"] == pipeline.id

    def test_a_pipeline_is_versioned_again_when_only_a_record_its_node_names_changed(self):
        experiment = ExperimentFactory()
        source_material = SourceMaterialFactory(team=experiment.team)
        pipeline = PipelineFactory(team=experiment.team)
        NodeFactory(
            pipeline=pipeline, type="LLMResponseWithPrompt", params={"source_material_id": str(source_material.id)}
        )
        _pipeline_start_trigger(experiment, pipeline.id)

        first = experiment.create_new_version()
        source_material.material = "rewritten"
        source_material.save()
        second = experiment.create_new_version()

        pinned = second.static_triggers.get().action.params["pipeline_id"]
        assert pinned != first.static_triggers.get().action.params["pipeline_id"]
        assert pinned == pipeline.latest_version.id
        assert pipeline.versions.count() == 2

    def test_a_trigger_starting_the_chatbots_own_pipeline_pins_to_the_version_just_made(self):
        experiment = ExperimentFactory()
        _pipeline_start_trigger(experiment, experiment.pipeline_id)

        version = experiment.create_new_version()

        assert version.static_triggers.get().action.params["pipeline_id"] == version.pipeline_id
        assert experiment.pipeline.versions.count() == 1


@pytest.mark.django_db()
class TestCopy:
    def test_triggers_are_copied_verbatim_without_a_family_link(self):
        experiment = ExperimentFactory()
        pipeline = PipelineFactory(team=experiment.team)
        _pipeline_start_trigger(experiment, pipeline.id)
        ScheduledTriggerFactory(experiment=experiment, timezone="Africa/Lagos", fired_at="2024-01-01 00:00:00+00:00")

        copy = experiment.create_new_version(is_copy=True)

        static = copy.static_triggers.get()
        assert (static.working_version_id, static.action.params["pipeline_id"]) == (None, pipeline.id)
        assert not pipeline.versions.exists()
        scheduled = copy.scheduled_triggers.get()
        assert (scheduled.working_version_id, scheduled.timezone, scheduled.fired_at) == (None, "Africa/Lagos", None)


@pytest.mark.django_db()
class TestRevert:
    def test_the_versions_triggers_come_back_as_working_triggers_and_the_rest_are_archived(self):
        experiment = ExperimentFactory()
        pipeline = PipelineFactory(team=experiment.team)
        kept = _pipeline_start_trigger(experiment, pipeline.id)
        version = experiment.create_new_version()
        added = StaticTriggerFactory(experiment=experiment, type=StaticTriggerType.CONVERSATION_START)
        TimeoutTriggerFactory(experiment=experiment)

        experiment.revert_to_version(version)

        restored = experiment.static_triggers.get()
        assert restored.pk not in {kept.pk, added.pk}
        assert (restored.working_version_id, restored.type) == (None, StaticTriggerType.CONVERSATION_END)
        assert restored.action.params["pipeline_id"] == pipeline.id
        assert not experiment.timeout_triggers.exists()
        kept.refresh_from_db()
        added.refresh_from_db()
        assert kept.is_archived
        assert added.is_archived

    def test_a_dangling_pipeline_reference_is_cleared(self):
        experiment = ExperimentFactory()
        _pipeline_start_trigger(experiment, 999999)
        version = experiment.create_new_version()

        experiment.revert_to_version(version)

        assert experiment.static_triggers.get().action.params["pipeline_id"] is None
