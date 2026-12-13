import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.custom_actions.models import CustomActionOperation
from apps.custom_actions.versioning import CustomActionOperationVersionSpec
from apps.experiments.checks import check_spec
from apps.experiments.versioning import VersionSpecError
from apps.pipelines.versioning import NodeVersionSpec
from apps.utils.factories.custom_actions import CustomActionFactory
from apps.utils.factories.pipelines import NodeFactory, PipelineFactory


@pytest.fixture()
def custom_action():
    return CustomActionFactory.create()


@pytest.mark.django_db()
def test_versioning_with_node(custom_action):
    """Test that the custom actions are also versioned when versioning the pipeline"""
    pipeline = PipelineFactory.create()
    node = NodeFactory.create(
        pipeline=pipeline, type="LLMResponseWithPrompt", params={"custom_actions": ["weather_get"]}
    )
    weather_get = CustomActionOperation.objects.create(
        custom_action=custom_action, node=node, operation_id="weather_get"
    )
    pipeline.create_new_version()

    assert node.versions.count() == 1
    assert weather_get.versions.count() == 1
    assert weather_get.versions.first().node == node.versions.first()


@pytest.mark.django_db()
def test_versioning_does_not_read_operations_for_node_types_without_custom_actions():
    """Only node types declaring ``custom_actions`` may read the operation table, one query per node."""
    pipeline = PipelineFactory.create()  # start + end nodes, neither declares custom_actions
    with CaptureQueriesContext(connection) as captured:
        pipeline.create_new_version()

    operation_queries = [
        query["sql"] for query in captured.captured_queries if CustomActionOperation._meta.db_table in query["sql"]
    ]
    assert operation_queries == []


@pytest.mark.django_db()
def test_versioning_copies_operations_that_params_no_longer_list(custom_action):
    """Rows the node holds are versioned even where ``params["custom_actions"]`` has drifted away from them."""
    pipeline = PipelineFactory.create()
    node = NodeFactory.create(pipeline=pipeline, type="LLMResponseWithPrompt", params={"custom_actions": []})
    weather_get = CustomActionOperation.objects.create(
        custom_action=custom_action, node=node, operation_id="weather_get"
    )
    pipeline.create_new_version()

    assert weather_get.versions.count() == 1
    assert weather_get.versions.first().node == node.versions.first()


def test_the_spec_is_clean():
    assert check_spec(CustomActionOperationVersionSpec) == []


@pytest.mark.django_db()
def test_a_version_freezes_the_schema_and_a_copy_resolves_it_live(custom_action):
    pipeline = PipelineFactory.create()
    node = NodeFactory.create(
        pipeline=pipeline, type="LLMResponseWithPrompt", params={"custom_actions": ["weather_get"]}
    )
    weather_get = CustomActionOperation.objects.create(
        custom_action=custom_action, node=node, operation_id="weather_get"
    )

    pipeline.create_new_version()
    copy = pipeline.create_new_version(is_copy=True)

    versioned = weather_get.versions.get()
    copied = CustomActionOperation.objects.get(node__pipeline=copy)
    assert versioned._operation_schema
    assert versioned.node.working_version_id == node.id
    assert (copied._operation_schema, copied.working_version_id, copied.node.pipeline_id) == ({}, None, copy.id)


@pytest.mark.django_db()
def test_an_operation_archives_like_any_versioned_row(custom_action):
    node = NodeFactory.create(type="LLMResponseWithPrompt", params={"custom_actions": ["weather_get"]})
    weather_get = CustomActionOperation.objects.create(
        custom_action=custom_action, node=node, operation_id="weather_get"
    )

    assert weather_get.archive()

    assert not CustomActionOperation.objects.filter(pk=weather_get.pk).exists()
    assert CustomActionOperation.objects.get_all().get(pk=weather_get.pk).is_archived


@pytest.mark.django_db()
def test_reverting_a_node_restores_the_operations_its_version_holds(custom_action):
    node = NodeFactory.create(type="LLMResponseWithPrompt", params={"custom_actions": ["weather_get"]})
    weather_get = CustomActionOperation.objects.create(
        custom_action=custom_action, node=node, operation_id="weather_get"
    )
    version = NodeVersionSpec().publish(node, attach={"pipeline": PipelineFactory.create()})
    node.update_from_params({"custom_actions": []})
    assert not node.custom_action_operations.exists()

    node.revert_to_version(version)
    node.refresh_from_db()

    restored = node.custom_action_operations.get()
    assert (restored.operation_id, restored.working_version_id) == ("weather_get", None)
    assert restored.id not in {weather_get.id, version.custom_action_operations.get().id}
    assert node.params["custom_actions"] == [restored.get_model_id(with_holder=False)]


@pytest.mark.django_db()
def test_an_operation_travels_only_under_a_node(custom_action):
    node = NodeFactory.create(type="LLMResponseWithPrompt", params={"custom_actions": ["weather_get"]})
    weather_get = CustomActionOperation.objects.create(
        custom_action=custom_action, node=node, operation_id="weather_get"
    )

    with pytest.raises(VersionSpecError, match="travels under its node"):
        weather_get.create_new_version()

    assert node.custom_action_operations.count() == 1
