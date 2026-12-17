"""The pipeline and node specs are clean under the checks, and the node's param references map both ways."""

import pytest

from apps.experiments.checks import check_spec
from apps.experiments.versioning import ParamReference, Strategy, VersionsMixin
from apps.pipelines.models import Node
from apps.pipelines.node_type import node_types_declaring
from apps.pipelines.versioning import NodeVersionSpec, PipelineVersionSpec
from apps.utils.factories.documents import CollectionFactory
from apps.utils.factories.experiment import SourceMaterialFactory
from apps.utils.factories.pipelines import NodeFactory, PipelineFactory

PARAM_REFERENCES = [pytest.param(member, id=member.key) for member in NodeVersionSpec.param_references()]
BY_KEY = {member.key: member for member in NodeVersionSpec.param_references()}

# Members whose model has a get_related_nodes_queryset guard.
GUARD_FACTORIES = {"documents.Collection": CollectionFactory, "experiments.SourceMaterial": SourceMaterialFactory}
GUARD_REFERENCES = [
    pytest.param(member, id=f"{member.model_label}.{member.key}")
    for member in NodeVersionSpec.param_references()
    if hasattr(member.model, "get_related_nodes_queryset")
]

assert PARAM_REFERENCES, "the node spec must declare its param references"
assert GUARD_REFERENCES, "expected at least one guard-participating reference"


@pytest.mark.parametrize("spec_cls", [PipelineVersionSpec, NodeVersionSpec], ids=["pipeline", "node"])
def test_the_spec_is_clean(spec_cls):
    assert check_spec(spec_cls) == []


@pytest.mark.parametrize("member", PARAM_REFERENCES)
def test_each_param_reference_names_a_param_some_node_type_declares(member):
    """Guards against drift between the spec and the node classes: a reference nobody declares does nothing."""
    assert node_types_declaring(member.key), f"no node type declares {member.key!r}"
    assert issubclass(member.model, VersionsMixin)


@pytest.mark.django_db()
def test_map_back_reads_the_versioned_record_off_the_mirror_column():
    source_material = SourceMaterialFactory.create()
    version = source_material.create_new_version()
    node = NodeFactory.create(type="LLMResponseWithPrompt", params={"source_material_id": str(version.id)})
    node.update_from_params()
    assert node.source_material_id == version.id

    params = {"source_material_id": str(version.id)}
    BY_KEY["source_material_id"].map_back(node, params)

    assert params["source_material_id"] == str(source_material.id)


@pytest.mark.django_db()
def test_map_back_leaves_a_live_reference_verbatim():
    collection = CollectionFactory.create()
    member = BY_KEY["collection_id"]
    assert member.strategy is Strategy.LIVE_REFERENCE

    params = {"collection_id": str(collection.id)}
    member.map_back(None, params)

    assert params["collection_id"] == str(collection.id)


@pytest.mark.django_db()
@pytest.mark.parametrize("member", GUARD_REFERENCES)
def test_in_use_guard_param_key_matches_the_spec(member):
    """The guard's hardcoded param key has to match the spec's."""
    instance = GUARD_FACTORIES[member.model_label].create()
    value = [str(instance.id)] if member.many else str(instance.id)
    NodeFactory.create(pipeline=PipelineFactory.create(team=instance.team), params={member.key: value})

    assert instance.get_related_nodes_queryset().exists()


@pytest.mark.django_db()
def test_display_looks_up_an_id_the_nodes_column_does_not_hold():
    held, other = SourceMaterialFactory.create(), SourceMaterialFactory.create()
    node = NodeFactory.create(type="LLMResponseWithPrompt", params={"source_material_id": str(held.id)})
    member = BY_KEY["source_material_id"]

    assert member.resolve_for_display(node, str(held.id)) == held
    assert member.resolve_for_display(node, str(other.id)) == other
    assert member.resolve_for_display(node, None) is None


@pytest.mark.django_db()
def test_display_looks_up_ids_the_nodes_index_relation_does_not_hold():
    collection = CollectionFactory.create()
    node = NodeFactory.create(type="LLMResponseWithPrompt")

    assert BY_KEY["collection_index_ids"].resolve_for_display(node, [str(collection.id)]) == [collection]


@pytest.mark.django_db()
def test_version_details_leave_a_param_the_type_does_not_declare_as_it_is():
    source_material = SourceMaterialFactory.create()
    node = NodeFactory.create(type="RenderTemplate", params={"source_material_id": str(source_material.id)})

    fields = {field.name: field.raw_value for field in node.version_details.fields}

    assert "source_material" not in fields
    assert fields["source_material_id"] == str(source_material.id)


def _node_with_a_published_version():
    """A node naming a source material and an index, its version, and both records."""
    source_material, collection = SourceMaterialFactory.create(), CollectionFactory.create()
    node = NodeFactory.create(
        type="LLMResponseWithPrompt",
        params={"source_material_id": str(source_material.id), "collection_index_ids": [str(collection.id)]},
    )
    version = NodeVersionSpec().publish(node, attach={"pipeline": PipelineFactory.create()})
    return node, version, source_material, collection


@pytest.mark.django_db()
def test_reverting_a_node_moves_its_relations_back_to_the_working_records():
    node, version, source_material, collection = _node_with_a_published_version()
    assert version.source_material_id == source_material.versions.get().id
    node.update_from_params({"source_material_id": str(SourceMaterialFactory.create().id), "collection_index_ids": []})

    node.revert_to_version(version)

    node.refresh_from_db()
    assert node.source_material_id == source_material.id
    assert list(node.collection_indexes.all()) == [collection]


@pytest.mark.django_db()
def test_restoring_a_node_gives_it_the_working_records():
    node, version, source_material, collection = _node_with_a_published_version()

    restored = NodeVersionSpec().restore(version, attach={"pipeline": node.pipeline})

    restored.refresh_from_db()
    assert (restored.working_version_id, restored.pipeline_id) == (None, node.pipeline_id)
    assert restored.source_material_id == source_material.id
    assert list(restored.collection_indexes.all()) == [collection]


@pytest.mark.django_db()
def test_a_param_a_node_type_does_not_declare_travels_verbatim():
    """A removed or changed type can leave a versioned record on a node; it is neither pinned nor archived."""
    source_material = SourceMaterialFactory.create()
    node = NodeFactory.create(type="RenderTemplate", params={"source_material_id": str(source_material.id)})
    llm_node = NodeFactory.create(type="LLMResponseWithPrompt", pipeline=node.pipeline)

    version = NodeVersionSpec().publish(node, attach={"pipeline": node.pipeline})

    assert version.source_material_id == source_material.id
    assert "source_material_id" not in version.params
    assert not source_material.versions.exists()
    spec = NodeVersionSpec()
    assert [m.key for m in spec.members_for(node) if isinstance(m, ParamReference)] == []
    assert "source_material_id" in {m.key for m in spec.members_for(llm_node) if isinstance(m, ParamReference)}


def test_only_a_type_that_declares_custom_actions_carries_the_operation_rows():
    def member_names(node_type):
        return [member.name for member in NodeVersionSpec().members_for(Node(type=node_type))]

    assert "custom_action_operations" in member_names("LLMResponseWithPrompt")
    assert "custom_action_operations" not in member_names("RenderTemplate")
