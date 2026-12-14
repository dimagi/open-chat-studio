import pytest

from apps.events.models import EventActionType, StaticTriggerType
from apps.experiments.models import Experiment
from apps.pipelines.models import Node
from apps.pipelines.nodes.nodes import LLMResponseWithPrompt
from apps.pipelines.tests.utils import (
    create_pipeline_model,
    end_node,
    llm_response_with_prompt_node,
    start_node,
)
from apps.utils.factories.events import EventActionFactory, StaticTriggerFactory, TimeoutTriggerFactory
from apps.utils.factories.experiment import ExperimentFactory, SourceMaterialFactory
from apps.utils.factories.pipelines import PipelineFactory
from apps.utils.factories.service_provider_factories import LlmProviderFactory, LlmProviderModelFactory


def _build_experiment_with_pipeline():
    experiment = ExperimentFactory.create(name="Original", seed_message="hello")
    team = experiment.team
    source_material = SourceMaterialFactory.create(team=team)
    provider = LlmProviderFactory.create(team=team)
    provider_model = LlmProviderModelFactory.create(team=team)

    nodes = [
        start_node(),
        llm_response_with_prompt_node(
            str(provider.id), str(provider_model.id), source_material_id=str(source_material.id)
        ),
        end_node(),
    ]
    create_pipeline_model(nodes, pipeline=experiment.pipeline)
    # Persist the flow so the published version's node positions/edges are available to flow_data.
    experiment.pipeline.save(update_fields=["data"])
    return experiment, nodes, source_material


@pytest.mark.django_db()
def test_revert_round_trip_shows_no_changes():
    """Publish v1 → modify → revert to v1 → comparing the working version against v1 shows no changes."""
    experiment, nodes, _source_material = _build_experiment_with_pipeline()
    _, llm, _ = nodes

    version = experiment.create_new_version(make_default=True)

    # Modify the working experiment's fields and pipeline.
    experiment.name = "Modified"
    experiment.seed_message = "changed"
    experiment.save()
    other_material = SourceMaterialFactory.create(team=experiment.team)
    llm["params"]["source_material_id"] = str(other_material.id)
    create_pipeline_model(nodes, pipeline=experiment.pipeline)

    experiment.revert_to_version(version)

    working = Experiment.objects.get(id=experiment.id)
    working.version_details.compare(version.version_details)
    assert working.version_details.fields_changed is False


@pytest.mark.django_db()
def test_revert_restores_fields_and_remaps_pipeline_to_working_records():
    experiment, nodes, source_material = _build_experiment_with_pipeline()
    _, llm, _ = nodes

    version = experiment.create_new_version(make_default=True)

    experiment.name = "Modified"
    experiment.save()
    other_material = SourceMaterialFactory.create(team=experiment.team)
    llm["params"]["source_material_id"] = str(other_material.id)
    create_pipeline_model(nodes, pipeline=experiment.pipeline)

    experiment.revert_to_version(version)
    experiment.refresh_from_db()

    assert experiment.name == "Original"

    # The node relation references the working source material, not the versioned snapshot.
    llm_node = Node.objects.get(pipeline=experiment.pipeline, type=LLMResponseWithPrompt.__name__)
    assert llm_node.source_material_id == source_material.id
    assert llm_node.params["source_material_id"] == source_material.id


@pytest.mark.django_db()
def test_revert_rebuilds_a_working_pipeline_that_is_not_the_family_of_the_versions_pipeline():
    """A working chatbot can hold a pipeline other than the working record of its versions' pipelines."""
    experiment, _nodes, source_material = _build_experiment_with_pipeline()
    version = experiment.create_new_version(make_default=True)
    replacement = PipelineFactory.create(team=experiment.team)
    experiment.pipeline = replacement
    experiment.save()

    experiment.revert_to_version(version)
    experiment.refresh_from_db()

    assert version.pipeline.working_version_id != replacement.id
    assert experiment.pipeline_id == replacement.id
    llm_node = Node.objects.get(pipeline=replacement, type=LLMResponseWithPrompt.__name__)
    assert llm_node.source_material_id == source_material.id
    assert replacement.node_set.count() == version.pipeline.node_set.count()


@pytest.mark.django_db()
def test_revert_is_non_destructive():
    """Version history and the default version must be untouched by a revert."""
    experiment, _nodes, _ = _build_experiment_with_pipeline()
    version = experiment.create_new_version(make_default=True)

    version_pipeline_id = version.pipeline_id
    experiment.name = "Modified"
    experiment.save()

    experiment.revert_to_version(version)

    version.refresh_from_db()
    assert experiment.versions.count() == 1
    assert version.is_default_version is True
    assert version.pipeline_id == version_pipeline_id


@pytest.mark.django_db()
def test_revert_restores_triggers():
    """Working triggers mirror the target version's after revert; extras are archived."""
    experiment, *_ = _build_experiment_with_pipeline()
    kept = StaticTriggerFactory(
        experiment=experiment,
        type=StaticTriggerType.CONVERSATION_END,
        action=EventActionFactory(action_type=EventActionType.LOG, params={"key": "value"}),
    )
    TimeoutTriggerFactory(experiment=experiment, delay=60, total_num_triggers=2)

    version = experiment.create_new_version(make_default=True)

    # Diverge the working experiment: add a trigger absent from the version.
    added = StaticTriggerFactory(experiment=experiment, type=StaticTriggerType.CONVERSATION_START)

    experiment.revert_to_version(version)
    experiment.refresh_from_db()

    static_types = sorted(t.type for t in experiment.static_triggers.all())
    assert static_types == [kept.type]
    assert experiment.timeout_triggers.count() == 1
    # The trigger that was only on the working experiment is gone (archived).
    added.refresh_from_db()
    assert added.is_archived
    # Restored triggers are working triggers, not versions.
    assert all(t.working_version_id is None for t in experiment.static_triggers.all())


@pytest.mark.django_db()
def test_revert_rejects_non_family_version():
    experiment = ExperimentFactory.create()
    other = ExperimentFactory.create(team=experiment.team)
    other_version = other.create_new_version()

    with pytest.raises(ValueError, match="version of this experiment"):
        experiment.revert_to_version(other_version)
