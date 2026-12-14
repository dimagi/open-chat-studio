from unittest import mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.channels.models import ExperimentChannel
from apps.chat.bots import PipelineTestBot
from apps.documents.models import CollectionFile
from apps.experiments.models import Experiment, ExperimentSession, Participant
from apps.pipelines.exceptions import has_errors
from apps.pipelines.flow import Flow, FlowNode, split_flow_data
from apps.pipelines.graph import PipelineGraph
from apps.pipelines.models import Node, Pipeline
from apps.pipelines.nodes.nodes import LLMResponseWithPrompt
from apps.pipelines.repository import ORMRepository
from apps.pipelines.tests.utils import (
    boolean_node,
    content_flow_node,
    create_pipeline_model,
    create_runnable,
    end_node,
    llm_response_with_prompt_node,
    render_template_node,
    start_node,
)
from apps.utils.factories.documents import CollectionFactory
from apps.utils.factories.experiment import SourceMaterialFactory
from apps.utils.factories.files import FileFactory
from apps.utils.factories.pipelines import NodeFactory, PipelineFactory
from apps.utils.factories.service_provider_factories import (
    EmbeddingProviderModelFactory,
    LlmProviderFactory,
    LlmProviderModelFactory,
)
from apps.utils.factories.team import TeamFactory
from apps.utils.factories.user import UserFactory
from apps.utils.tests.langchain import (
    FakeLlmEcho,
    build_fake_llm_service,
)


@pytest.mark.django_db()
class TestVersioningNodes:
    @pytest.mark.parametrize("is_index", [True, False])
    def test_version_llm_with_prompt_node_with_collection(self, is_index):
        node_type = LLMResponseWithPrompt.__name__
        collection = CollectionFactory.create(is_index=is_index)
        pipeline = PipelineFactory.create()
        if is_index:
            param_name = "collection_index_ids"
            param_value = [collection.id]
        else:
            param_name = "collection_id"
            param_value = str(collection.id)
        node = NodeFactory.create(type=node_type, pipeline=pipeline, params={param_name: param_value})

        pipeline.create_new_version()
        pipeline.create_new_version()

        if is_index:
            # ADR-0031: index collections are live shared resources. Publishing keeps the working
            # id verbatim and does NOT create a collection version.
            assert not collection.versions.exists()
            assert list(node.versions.first().collection_indexes.values_list("id", flat=True)) == [collection.id]
            assert list(node.versions.last().collection_indexes.values_list("id", flat=True)) == [collection.id]
        else:
            # ADR-0031: media collections are also live shared resources — not versioned per bot.
            assert not collection.versions.exists()
            assert node.versions.first().collection_id == collection.id
            assert node.versions.last().collection_id == collection.id

    def test_version_llm_with_prompt_node_with_source_material(self):
        node_type = LLMResponseWithPrompt.__name__
        source_material = SourceMaterialFactory.create()
        pipeline = PipelineFactory.create()
        NodeFactory.create(type=node_type, pipeline=pipeline, params={"source_material_id": str(source_material.id)})

        pipeline_version = pipeline.create_new_version()
        source_material_version = source_material.latest_version

        assert pipeline_version.node_set.count() == 3
        node_version = pipeline_version.node_set.filter(type=node_type).first()
        assert node_version.source_material_id == source_material_version.id

    def test_version_llm_with_prompt_node_with_multiple_dependencies(self):
        """
        Test that LLMResponseWithPrompt node properly handles versioning of multiple dependent resources.

        When a resource is versioned, it should create versions of only those dependencies that have changed.
        If a dependency has not changed, it should attach the latest version of that dependency to the new node version.
        """
        node_type = LLMResponseWithPrompt.__name__
        collection = CollectionFactory.create()
        collection_index = CollectionFactory.create(is_index=True)
        source_material = SourceMaterialFactory.create()

        # Create pipeline with node that has all three dependencies
        pipeline = PipelineFactory.create()
        NodeFactory.create(
            type=node_type,
            pipeline=pipeline,
            params={
                "collection_id": str(collection.id),
                "collection_index_ids": [str(collection_index.id)],
                "source_material_id": str(source_material.id),
            },
        )

        # First versioning - only source material versions; collections stay live (ADR-0031).
        pipeline_version = pipeline.create_new_version()
        source_material_version = source_material.latest_version

        node_version = pipeline_version.node_set.get(type=node_type)
        assert node_version.collection_id == collection.id
        assert list(node_version.collection_indexes.values_list("id", flat=True)) == [collection_index.id]
        assert node_version.source_material_id == source_material_version.id
        assert not collection.versions.exists()
        assert not collection_index.versions.exists()

        # Second versioning - reuse source-material version; collections still live.
        pipeline_version_2 = pipeline.create_new_version()

        node_version_2 = pipeline_version_2.node_set.get(type=node_type)
        assert node_version_2.collection_id == collection.id
        assert list(node_version_2.collection_indexes.values_list("id", flat=True)) == [collection_index.id]
        assert node_version_2.source_material_id == source_material_version.id

    def test_published_node_resolves_live_index(self):
        """A bot published after ADR-0031 references the live working index, not a frozen copy."""
        node_type = LLMResponseWithPrompt.__name__
        collection_index = CollectionFactory.create(is_index=True)
        pipeline = PipelineFactory.create()
        NodeFactory.create(type=node_type, pipeline=pipeline, params={"collection_index_ids": [collection_index.id]})
        pipeline_version = pipeline.create_new_version()

        node_version = pipeline_version.node_set.get(type=node_type)
        # End-to-end: publishing keeps the working id (precondition), and runtime lookup resolves it to the live
        # working index.
        published_ids = list(node_version.collection_indexes.values_list("id", flat=True))
        assert published_ids == [collection_index.id]

        resolved = ORMRepository().get_collections_for_search(published_ids)
        assert [c.id for c in resolved] == [collection_index.id]
        assert resolved[0].is_working_version

    def test_index_content_change_does_not_mark_node_dirty(self):
        """ADR-0031: index content drift must not flag a published bot as having unpublished changes."""
        node_type = LLMResponseWithPrompt.__name__
        collection_index = CollectionFactory.create(is_index=True)
        pipeline = PipelineFactory.create()
        node = NodeFactory.create(
            type=node_type, pipeline=pipeline, params={"collection_index_ids": [collection_index.id]}
        )
        pipeline.create_new_version()

        # Simulate a document-source sync adding a file to the working index.
        file = FileFactory.create(team=collection_index.team)
        CollectionFile.objects.create(file=file, collection=collection_index, document_source=None)

        node.refresh_from_db()
        assert not node.compare_with_latest()

    def test_media_content_change_does_not_mark_node_dirty(self):
        """ADR-0031: media collection content drift must not flag a published bot as dirty."""
        node_type = LLMResponseWithPrompt.__name__
        media_collection = CollectionFactory.create(is_index=False)
        pipeline = PipelineFactory.create()
        node = NodeFactory.create(type=node_type, pipeline=pipeline, params={"collection_id": str(media_collection.id)})
        pipeline.create_new_version()

        # Simulate a manual edit adding a file to the working media collection.
        file = FileFactory.create(team=media_collection.team)
        CollectionFile.objects.create(file=file, collection=media_collection, document_source=None)

        node.refresh_from_db()
        assert not node.compare_with_latest()


class TestPipeline:
    @pytest.mark.django_db()
    @pytest.mark.parametrize("participant_exists", [True, False])
    def test_simple_invoke(self, participant_exists, team_with_users):
        """Test that the mock data is not being persisted when doing a simple invoke"""
        team = team_with_users
        requesting_user = team_with_users.members.first()
        pipeline = PipelineFactory.create(team=team)
        temporary_instance_models = [
            ExperimentSession,
            Experiment,
            ExperimentChannel,
        ]

        if participant_exists:
            Participant.objects.create(user=requesting_user, team=team)
        else:
            temporary_instance_models.append(Participant)

        for model in temporary_instance_models:
            assert model.objects.filter(team=team).count() == 0

        bot = PipelineTestBot(pipeline=pipeline, user_id=requesting_user.id)
        bot.process_input("test")

        for model in temporary_instance_models:
            assert model.objects.filter(team=team).count() == 0

        if participant_exists:
            assert Participant.objects.filter(team=team, user=requesting_user).exists()

    @pytest.mark.django_db()
    @mock.patch("apps.service_providers.models.LlmProvider.get_llm_service")
    def test_simple_invoke_with_pipeline(self, get_llm_service):
        """Test simple invoke with a pipeline that has an LLM node"""
        provider = LlmProviderFactory.create()
        provider_model = LlmProviderModelFactory.create()
        source_material = SourceMaterialFactory.create()
        llm = FakeLlmEcho()
        service = build_fake_llm_service(None, llm)
        get_llm_service.return_value = service

        llm_node = llm_response_with_prompt_node(
            str(provider.id),
            str(provider_model.id),
            source_material_id=str(source_material.id),
            prompt="Help the user. User data: {participant_data}. Source material: {source_material}",
            history_type="global",
        )
        nodes = [start_node(), llm_node, end_node()]
        pipeline = PipelineFactory.create()
        create_runnable(pipeline, nodes)
        pipeline.save()

        user_input = "The User Input"
        user = UserFactory.create()
        bot = PipelineTestBot(pipeline=pipeline, user_id=user.id)
        bot.process_input(user_input)
        expected_call_messages = [
            [
                ("system", "Help the user. User data: {'name': 'Anonymous'}. Source material: material"),
                ("human", [{"text": user_input, "type": "text"}]),
            ],
        ]
        assert [
            [(message.type, message.content) for message in call] for call in llm.get_call_messages()
        ] == expected_call_messages

        assert ExperimentSession.objects.count() == 0


@pytest.mark.django_db()
class TestUpdateNodesFromData:
    def test_node_content_comes_from_the_mapping_not_from_data(self):
        """The node_data mapping is the sole source of membership and content; ``Pipeline.data``
        carries no node information (ADR-0049)."""
        pipeline = PipelineFactory.create()
        pipeline.data = {"edges": []}
        pipeline.update_nodes_from_data(
            {
                "start": content_flow_node("start", "StartNode", params={"name": "start"}),
                "template-1": content_flow_node(
                    "template-1",
                    "RenderTemplate",
                    label="Template",
                    params={"name": "template-1", "template_string": "{{ input }}"},
                ),
                "end": content_flow_node("end", "EndNode", params={"name": "end"}),
            }
        )

        node = Node.objects.get(pipeline=pipeline, flow_id="template-1")
        assert node.type == "RenderTemplate"
        assert node.label == "Template"
        assert node.params["template_string"] == "{{ input }}"

    @pytest.mark.parametrize(
        ("params", "expected_mode"),
        [
            pytest.param({}, "custom", id="missing-mode-saved-as-custom"),
            pytest.param({"prompt_mode": ""}, "custom", id="empty-mode-saved-as-custom"),
            pytest.param({"prompt_mode": "standard"}, "standard", id="standard-kept"),
        ],
    )
    def test_a_router_saved_without_a_mode_keeps_its_prompt(self, params, expected_mode):
        """A builder tab or export from before prompt modes existed sends a router with no mode."""
        pipeline = PipelineFactory.create()
        router_params = {"name": "router", "prompt": "Pick one.", "keywords": ["a"], **params}

        pipeline.update_nodes_from_data({"router": content_flow_node("router", "RouterNode", params=router_params)})

        node = Node.objects.get(pipeline=pipeline, flow_id="router")
        assert node.params == {**router_params, "prompt_mode": expected_mode}

    @pytest.mark.parametrize(
        "make_entry",
        [
            pytest.param(lambda flow_id: None, id="none"),
            pytest.param(lambda flow_id: FlowNode(id=flow_id), id="content-less-flow-node"),
        ],
    )
    def test_membership_only_entries_leave_rows_untouched(self, make_entry):
        """PATCH saves carry content only for changed nodes; the rest are membership-only
        (no content) and their rows keep their content."""
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])
        row = Node.objects.get(pipeline=pipeline, flow_id=template["id"])
        original_params = row.params

        pipeline.update_nodes_from_data({node["id"]: make_entry(node["id"]) for node in (start, template, end)})

        row.refresh_from_db()
        assert row.params == original_params
        assert Node.objects.filter(pipeline=pipeline).count() == 3

    @pytest.mark.parametrize(
        "make_entry",
        [
            pytest.param(lambda flow_id: None, id="none"),
            pytest.param(lambda flow_id: FlowNode(id=flow_id), id="content-less-flow-node"),
        ],
    )
    def test_unknown_node_without_mapping_entry_raises(self, make_entry):
        """A membership-only entry with no existing row is an error."""
        start, end = start_node(), end_node()
        pipeline = create_pipeline_model([start, end])

        with pytest.raises(ValueError, match="ghost"):
            pipeline.update_nodes_from_data({start["id"]: None, end["id"]: None, "ghost": make_entry("ghost")})

    def test_rejected_mapping_leaves_existing_rows_intact(self):
        """An incomplete mapping means "delete the rest", so a mapping that turns out to be
        invalid must not take the pipeline's nodes with it."""
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])

        with pytest.raises(ValueError, match="ghost"):
            pipeline.update_nodes_from_data({"ghost": None})

        assert set(pipeline.node_set.values_list("flow_id", flat=True)) == {
            start["id"],
            template["id"],
            end["id"],
        }

    def test_mapping_key_must_match_the_node_id(self):
        """The key is the flow_id the content is written under, so a mismatch would store
        this node's content on a different row."""
        start, end = start_node(), end_node()
        pipeline = create_pipeline_model([start, end])

        with pytest.raises(ValueError, match="does not match node id"):
            pipeline.update_nodes_from_data(
                {
                    start["id"]: None,
                    end["id"]: content_flow_node("somewhere-else", "EndNode", params={"name": "end"}),
                }
            )

    def test_re_adding_archived_node_flow_id_creates_fresh_working_node(self):
        """Removing a node that has versions archives it; revert re-introduces the same
        flow_id, which must yield a fresh editable working node without colliding with
        the archived row."""
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])
        pipeline.create_new_version()  # the template node now has a version

        original = Node.objects.get(pipeline=pipeline, flow_id=template["id"])
        node_version = original.versions.get()

        def set_nodes(node_dicts):
            data = {"edges": [], "nodes": [{"id": n["id"], "data": n} for n in node_dicts]}
            layout, node_data = split_flow_data(Flow(**data))
            pipeline.data = layout.model_dump()
            pipeline.update_nodes_from_data(node_data)

        # remove the template node; it has a version so it is archived rather than deleted
        set_nodes([start, end])
        original.refresh_from_db()
        assert original.is_archived

        # re-add the same flow_id
        set_nodes([start, template, end])

        re_added = Node.objects.get(pipeline=pipeline, flow_id=template["id"])
        assert re_added.id != original.id
        assert re_added.is_working_version
        assert not re_added.is_archived
        assert re_added.params["template_string"] == template["params"]["template_string"]

        # the archived node and its version history are untouched
        original.refresh_from_db()
        node_version.refresh_from_db()
        assert original.is_archived
        assert node_version.working_version_id == original.id
        assert Node.objects.get_all().filter(pipeline=pipeline, flow_id=template["id"]).count() == 2

        # the re-added node is editable in place; no duplicate row appears
        template["params"]["template_string"] = "updated: {{ input }}"
        set_nodes([start, template, end])
        re_added.refresh_from_db()
        assert re_added.params["template_string"] == "updated: {{ input }}"
        assert Node.objects.filter(pipeline=pipeline, flow_id=template["id"]).count() == 1

        # publishing again versions the re-added node, not the archived one
        pipeline.create_new_version()
        assert re_added.versions.count() == 1
        assert original.versions.count() == 1


@pytest.mark.django_db()
class TestLayoutOnlyData:
    def test_create_default_stores_layout_only_data(self):
        pipeline = Pipeline.create_default(TeamFactory())

        assert "nodes" not in pipeline.data
        names = {node.params["name"] for node in pipeline.node_set.all()}
        assert names == {"start", "end"}

    def test_copy_keeps_readable_flow_ids_and_layout_only_data(self):
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])

        copy = pipeline.create_new_version(is_copy=True)

        assert "nodes" not in copy.data
        copied_template = copy.node_set.get(type="RenderTemplate")
        assert copied_template.flow_id.startswith("RenderTemplate-")
        assert copied_template.flow_id != template["id"]
        assert copied_template.params["template_string"] == template["params"]["template_string"]
        # edges follow the remapped ids, which come from the copied rows
        copied_flow_ids = set(copy.node_set.values_list("flow_id", flat=True))
        for edge in copy.data["edges"]:
            assert edge["source"] in copied_flow_ids
            assert edge["target"] in copied_flow_ids

    def test_copy_takes_its_edges_from_the_stored_row(self):
        pipeline = create_pipeline_model([start_node(), render_template_node(), end_node()])
        stale = Pipeline.objects.get(pk=pipeline.pk)
        assert stale.data["edges"]
        Pipeline.objects.filter(pk=pipeline.pk).update(data={"edges": []})

        copy = stale.create_new_version(is_copy=True)

        assert copy.data["edges"] == []

    def test_copy_of_old_format_pipeline_is_layout_only(self):
        """Copying a not-yet-migrated pipeline (data still embeds blobs) must still yield
        layout-only data — a residual blob would keep the old ids, which no longer match
        the remapped rows, and nothing could heal it after the copy."""
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])
        # Simulate old-format stored data whose blob ids match the current rows.
        pipeline.data = {
            "edges": pipeline.data["edges"],
            "nodes": [{"id": node["id"], "type": "pipelineNode", "data": node} for node in (start, template, end)],
        }
        pipeline.save(update_fields=["data"])

        copy = pipeline.create_new_version(is_copy=True)

        assert "nodes" not in copy.data
        copied_flow_ids = set(copy.node_set.values_list("flow_id", flat=True))
        for edge in copy.data["edges"]:
            assert edge["source"] in copied_flow_ids
            assert edge["target"] in copied_flow_ids

    def test_flow_data_tolerates_empty_stored_data(self):
        """``edges`` is required on the flow model, so empty stored data must not break the
        read — the rows still describe the graph."""
        start, end = start_node(), end_node()
        pipeline = create_pipeline_model([start, end])
        pipeline.data = {}

        flow_data = pipeline.flow_data

        assert {node["id"] for node in flow_data["nodes"]} == {start["id"], end["id"]}
        assert flow_data["edges"] == []

    def test_flow_data_ignores_stale_embedded_blob(self):
        """Old-format stored data still embeds node content; flow_data must ignore it and
        rebuild from the rows (the authoritative source)."""
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])
        row = Node.objects.get(pipeline=pipeline, flow_id=template["id"])
        row.set_params({**row.params, "template_string": "row wins"})
        # Re-embed a stale blob under the layout, as a pre-migration row would carry.
        pipeline.data = {
            "edges": pipeline.data["edges"],
            "nodes": [
                {
                    "id": template["id"],
                    "data": {
                        "id": template["id"],
                        "type": "RenderTemplate",
                        "params": {"template_string": "STALE BLOB"},
                    },
                },
            ],
        }
        pipeline.save(update_fields=["data"])

        nodes_by_id = {node["id"]: node for node in pipeline.flow_data["nodes"]}
        assert nodes_by_id[template["id"]]["data"]["params"]["template_string"] == "row wins"

    def test_flow_data_rebuilds_nodes_from_rows(self):
        """flow_data reconstructs each node from its row: content, react-flow type derived
        from Node.type, and position from the row's columns (ADR-0049)."""
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])
        template_row = Node.objects.get(pipeline=pipeline, flow_id=template["id"])
        template_row.position_x = 42.5
        template_row.position_y = -7.0
        template_row.save(update_fields=["position_x", "position_y"])

        nodes_by_id = {node["id"]: node for node in pipeline.flow_data["nodes"]}

        assert nodes_by_id[start["id"]]["type"] == "startNode"
        assert nodes_by_id[end["id"]]["type"] == "endNode"
        template_node = nodes_by_id[template["id"]]
        assert template_node["type"] == "pipelineNode"
        assert template_node["position"] == {"x": 42.5, "y": -7.0}
        assert template_node["data"]["type"] == "RenderTemplate"
        assert template_node["data"]["params"]["template_string"] == template["params"]["template_string"]

    def test_data_without_positions_serves_node_content_from_rows(self):
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])
        row = Node.objects.get(pipeline=pipeline, flow_id=template["id"])
        row.set_params({**row.params, "template_string": "row wins: {{ input }}"})

        nodes_by_id = {node["id"]: node for node in pipeline.data_without_positions["nodes"]}

        template_node = nodes_by_id[template["id"]]
        assert template_node["data"]["params"]["template_string"] == "row wins: {{ input }}"
        assert "position" not in template_node


@pytest.mark.django_db()
class TestPipelineRevert:
    def test_revert_remaps_versioned_params_back_to_working_records(self):
        """Reverting rebuilds the working pipeline from a version's data, remapping params that
        reference versioned records (source material) back to their working ids."""
        team = TeamFactory.create()
        source_material = SourceMaterialFactory.create(team=team)
        other_material = SourceMaterialFactory.create(team=team)
        provider = LlmProviderFactory.create(team=team)
        provider_model = LlmProviderModelFactory.create(team=team)

        start, llm, end = (
            start_node(),
            llm_response_with_prompt_node(
                str(provider.id), str(provider_model.id), source_material_id=str(source_material.id)
            ),
            end_node(),
        )
        pipeline = create_pipeline_model([start, llm, end])
        pipeline.save(update_fields=["data"])
        version = pipeline.create_new_version()

        # On publish, the version's relation points at the versioned record.
        version_llm = version.node_set.get(type=LLMResponseWithPrompt.__name__)
        assert version_llm.source_material_id == source_material.latest_version.id

        # Edit the working pipeline so revert has something to undo.
        llm["params"]["source_material_id"] = str(other_material.id)
        create_pipeline_model([start, llm, end], pipeline=pipeline)

        pipeline.revert_to_version(version)

        working_llm = pipeline.node_set.get(type=LLMResponseWithPrompt.__name__)
        # The relation points at the working record, not the versioned one from the snapshot.
        assert working_llm.source_material_id == source_material.id

        # The version's nodes are untouched by the revert.
        version_llm.refresh_from_db()
        assert version_llm.params["source_material_id"] == source_material.latest_version.id
        assert version_llm.source_material_id == source_material.latest_version.id

    def test_revert_leaves_no_stale_node_caches(self):
        """Revert writes the node rows straight to the DB, behind the back of ``flow_data``'s
        cache, so it clears the caches itself — as the save paths do. Without that, the
        instance it hands back still reads as the pre-revert pipeline."""
        start, template, end = start_node(), render_template_node("published"), end_node()
        pipeline = create_pipeline_model([start, template, end])
        version = pipeline.create_new_version()

        template["params"]["template_string"] = "edited"
        create_pipeline_model([start, template, end], pipeline=pipeline)
        # Prime the cache with the edited graph, as any read before the revert would.
        assert pipeline.flow_data["nodes"]

        pipeline.revert_to_version(version)

        reverted = {node["id"]: node["data"]["params"] for node in pipeline.flow_data["nodes"]}
        assert reverted[template["id"]]["template_string"] == "published"

    def test_revert_from_version_with_old_format_data(self):
        """Version rows created before ADR-0046 (or skipped by the migration's drift guard)
        still embed node blobs in their data. Revert must work against them, taking
        content from the version's node rows and persisting layout-only data."""
        start, template, end = start_node(), render_template_node(), end_node()
        pipeline = create_pipeline_model([start, template, end])
        version = pipeline.create_new_version()

        # Simulate a pre-migration version row: old-format data with a stale blob.
        version.data = {
            "edges": [],
            "nodes": [
                {"id": n["id"], "data": {**n, "params": dict(n.get("params", {}), name="stale")}}
                for n in [start, template, end]
            ],
        }
        version.save(update_fields=["data"])

        pipeline.revert_to_version(version)

        assert "nodes" not in pipeline.data
        working_template = pipeline.node_set.get(type="RenderTemplate")
        version_template = version.node_set.get(type="RenderTemplate")
        # What the version's row holds, not the stale blob embedded in the version's ``data``.
        assert working_template.params == version_template.params


def assert_no_errors(report):
    assert not has_errors(report)


@pytest.mark.django_db()
class TestPipelineValidation:
    def test_validate_basic(self):
        start = start_node()
        router = boolean_node()
        template = render_template_node("T: {{ input }}")
        end = end_node()
        nodes = [start, router, template, end]

        edges = [
            {
                "id": "start -> router",
                "source": start["id"],
                "target": router["id"],
            },
            {
                "id": "router -> template",
                "source": router["id"],
                "target": template["id"],
                "sourceHandle": "output_1",
            },
            {
                "id": "template -> end",
                "source": template["id"],
                "target": end["id"],
            },
            {
                "id": "router -> end",
                "source": router["id"],
                "target": end["id"],
                "sourceHandle": "output_0",
            },
        ]
        flow_nodes = [{"id": node["id"], "data": node} for node in nodes]

        pipeline = PipelineFactory.create()
        layout, node_data = split_flow_data(Flow(edges=edges, nodes=flow_nodes))
        pipeline.data = layout.model_dump()
        pipeline.update_nodes_from_data(node_data)
        assert not has_errors(pipeline.validate())

    @pytest.mark.parametrize(
        "check",
        [
            pytest.param(lambda pipeline: assert_no_errors(pipeline.validate()), id="validate"),
            pytest.param(PipelineGraph.build_runnable_from_pipeline, id="build_runnable"),
        ],
    )
    def test_query_count_does_not_grow_with_llm_nodes(self, check):
        provider = LlmProviderFactory.create()
        provider_model = LlmProviderModelFactory.create(team=provider.team)

        def query_count(llm_node_count: int) -> int:
            llm_nodes = [
                llm_response_with_prompt_node(provider_id=str(provider.id), provider_model_id=str(provider_model.id))
                for _ in range(llm_node_count)
            ]
            pipeline = create_pipeline_model(
                nodes=[start_node(), *llm_nodes, end_node()], pipeline=PipelineFactory.create(team=provider.team)
            )
            pipeline.save()
            pipeline.clear_node_caches()
            with CaptureQueriesContext(connection) as captured:
                check(pipeline)
            return len(captured)

        assert query_count(llm_node_count=3) == query_count(llm_node_count=1)


class TestNodeDisplayName:
    """The auto-assigned name is the node's own flow id, which is an address rather than something a
    person chose, so it reads as no name at all.
    """

    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            pytest.param({"name": "Greeter"}, "Greeter", id="named"),
            pytest.param(
                {"name": "LLMResponseWithPrompt-a1b2c"}, "LLMResponseWithPrompt", id="named-after-its-flow-id"
            ),
            pytest.param({}, "LLMResponseWithPrompt", id="unnamed"),
        ],
    )
    def test_display_name(self, params, expected):
        node = Node(flow_id="LLMResponseWithPrompt-a1b2c", type="LLMResponseWithPrompt", params=params)
        assert node.display_name == expected


@pytest.mark.django_db()
class TestPipelineVersionDetailsQueries:
    """Regression test: comparing a pipeline with its latest version must not query per node (N+1)."""

    def _create_pipeline_with_llm_nodes(self, count):
        pipeline = PipelineFactory.create()
        # Share the providers across collections: EmbeddingProviderModel is unique per (team, name, type)
        llm_provider = LlmProviderFactory.create(team=pipeline.team)
        embedding_model = EmbeddingProviderModelFactory.create(team=pipeline.team)
        for _ in range(count):
            NodeFactory.create(
                type=LLMResponseWithPrompt.__name__,
                pipeline=pipeline,
                params={
                    "source_material_id": str(SourceMaterialFactory.create(team=pipeline.team).id),
                    "collection_index_ids": [
                        CollectionFactory.create(
                            team=pipeline.team,
                            is_index=True,
                            llm_provider=llm_provider,
                            embedding_provider_model=embedding_model,
                        ).id
                        for _ in range(2)
                    ],
                },
            )
        pipeline.create_new_version()
        return Pipeline.objects.get(id=pipeline.id)

    def _count_compare_queries(self, pipeline):
        with CaptureQueriesContext(connection) as ctx:
            pipeline.compare_with_latest()
        return len(ctx.captured_queries)

    def test_compare_with_latest_query_count_does_not_grow_with_nodes(self):
        one_node = self._count_compare_queries(self._create_pipeline_with_llm_nodes(1))
        many_nodes = self._count_compare_queries(self._create_pipeline_with_llm_nodes(4))
        assert many_nodes == one_node

    def test_version_details_resolve_referenced_records(self):
        pipeline = self._create_pipeline_with_llm_nodes(1)
        node = pipeline.node_set.get(type=LLMResponseWithPrompt.__name__)
        fields = {field.name: field.raw_value for field in node.version_details.fields}
        assert fields["source_material"] == node.source_material
        assert fields["Collection Indexes"] == sorted(node.collection_indexes.all(), key=lambda c: c.id)
