"""The version specs of the pipeline models.

A pipeline's snapshot carries its edges and its nodes; a node's snapshot carries its params, with
the records some params name pinned to versions, and the custom action operations the node owns.
"""

from typing import Any

from apps.experiments.versioning import (
    Archiving,
    Member,
    Operation,
    OwnedSet,
    ParamReference,
    Strategy,
    VersionSpec,
)
from apps.pipelines.flow import FlowWithoutNodes
from apps.pipelines.helper import duplicate_pipeline_with_new_ids
from apps.pipelines.resource_references import split_resource_params
from apps.utils.fields import as_int


class FlowIds(Member):
    """How `Pipeline.data`, the edges, travels: a copy gets fresh node ids written onto them and provides
    the mapping to the nodes; a revert takes the version's edges and advances the edit revision."""

    def publish(self, working, version, context: dict[str, Any]) -> None:
        self._provide(context, {})

    def copy(self, working, copy, context: dict[str, Any]) -> None:
        node_types = dict(working.node_set.values_list("flow_id", "type"))
        copy.data, mapping = duplicate_pipeline_with_new_ids(working.data, node_types)
        self._provide(context, mapping)

    def revert(self, working, version) -> None:
        working.data = FlowWithoutNodes(**(version.data or {"edges": []})).model_dump()
        working.edit_revision += 1


def carry_nodes(working, other, operation: Operation, context: dict[str, Any]) -> None:
    """Bridge for `Pipeline.node_set`: publish and copy traverse each node's spec under the new pipeline,
    a copy with the fresh flow id `FlowIds` provided; revert rebuilds the working nodes from the
    version's, with the records their params name mapped back to working ids."""
    if operation is Operation.REVERT:
        node_data = {}
        for version_node in other.node_set.prefetch_related("collection_indexes", "custom_action_operations"):
            flow_node = version_node.to_flow_node()
            for member in version_node.node_type.versioned_param_specs:
                member.map_back(version_node, flow_node.data.params)
            node_data[version_node.flow_id] = flow_node
        working.update_nodes_from_data(node_data)
        return
    spec = NodeVersionSpec()
    for node in working.node_set.all():
        if operation is Operation.PUBLISH:
            spec.publish(node, attach={"pipeline": other})
        else:
            spec.copy(node, attach={"pipeline": other}, new_flow_id=context["flow_ids"].get(node.flow_id))


class PipelineVersionSpec(VersionSpec):
    """How a pipeline travels: its edges through `FlowIds`, its nodes under the pipeline being made."""

    class Meta:
        model = "pipelines.Pipeline"
        identity_fields = frozenset(
            {
                "id",
                "team",
                "created_at",
                "updated_at",
                "working_version",
                "version_number",
                "is_archived",
                "edit_revision",
            }
        )

    data = FlowIds(provides="flow_ids")
    node_set = OwnedSet(via=carry_nodes, reads=("flow_ids",))

    def changed_since(self, working, latest) -> bool:
        """A pipeline's content is its nodes and the records they name, which its own row does not hold."""
        details = working.version_details
        details.compare(latest.version_details, early_abort=True)
        return details.fields_changed

    def on_revert(self, working, version) -> None:
        working.clear_node_caches()


class NodeVersionSpec(VersionSpec):
    """How a node travels: its params as they are, but for the records they name, under the pipeline
    being made; `Node.archive` and `Node.unarchive` read the same param references.

    The relation columns are the record of what a node references and `params` holds only a mirror of
    them, so the clone's params are overlaid with the ids the working node's relations hold before the
    members run, and `_settle_resources` moves the travelled ids back onto the relations after. A revert
    does the same from the version's relations, mapped back to working records."""

    class Meta:
        model = "pipelines.Node"
        identity_fields = frozenset(
            {"id", "created_at", "updated_at", "working_version", "is_archived", "archived_with_pipeline", "pipeline"}
        )

    source_material = ParamReference(
        "source_material_id",
        "experiments.SourceMaterial",
        Strategy.REUSE_UNCHANGED,
        archiving=Archiving.ARCHIVE,
        display_name="source_material",
    )
    # ADR-0031: collections, media and index alike, are live shared resources. Only a frozen per-bot
    # version (legacy data) is ever archived, never the live working collection.
    collection = ParamReference(
        "collection_id",
        "documents.Collection",
        Strategy.LIVE_REFERENCE,
        archiving=Archiving.ARCHIVE_VERSIONS_ONLY,
        display_name="media",
    )
    collection_indexes = ParamReference(
        "collection_index_ids",
        "documents.Collection",
        Strategy.LIVE_REFERENCE,
        archiving=Archiving.ARCHIVE_VERSIONS_ONLY,
        display_name="Collection Indexes",
        many=True,
    )
    # The rows the working node holds that its action still allows; a version holds its rows as they are.
    custom_action_operations = OwnedSet(children=lambda node, _accessor: node.get_custom_action_operations())

    def members_for(self, row) -> tuple[Member, ...]:
        """A node's param references are only the ones its type declares (a record a removed or changed type
        left on the node travels verbatim), and only a type that declares custom actions reads the operation
        table."""
        declared = row.node_type.versioned_param_specs
        operations = type(self).custom_action_operations
        return tuple(
            m
            for m in self.members
            if (not isinstance(m, ParamReference) or m in declared)
            and (m is not operations or row.node_type.declares("custom_actions"))
        )

    def on_clone(self, working, clone, *, new_flow_id: str | None = None, **options) -> None:
        clone.params = {**clone.params, **working.resource_params()}
        if new_flow_id:
            if not clone.node_type.is_server_managed and clone.name == clone.flow_id:
                clone.params["name"] = new_flow_id
            clone.flow_id = new_flow_id

    def on_publish(self, working, version, **options) -> None:
        self._settle_resources(working, version)

    def on_copy(self, working, copy, **options) -> None:
        self._settle_resources(working, copy)

    def on_revert(self, working, version) -> None:
        params = version.resource_params()
        for member in version.node_type.versioned_param_specs:
            member.map_back(version, params)
        working.params = {**working.params, **params}
        self._settle_resources(version, working)
        working.save()

    @staticmethod
    def _settle_resources(working, clone) -> None:
        """Move the resource ids the members left in the clone's params onto its relation columns, give it
        the working node's collection indexes, and write the mirror the previous release reads."""
        clone.params, resource_params = split_resource_params(clone.params, clone.resource_param_names())
        for field_name in clone.resource_fk_fields():
            setattr(clone, f"{field_name}_id", as_int(resource_params.get(f"{field_name}_id")))
        clone.collection_indexes.set(working.collection_indexes.all())
        clone._mirror_resource_params_for_legacy_runtime()
