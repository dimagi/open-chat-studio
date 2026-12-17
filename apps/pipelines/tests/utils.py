from itertools import count
from typing import Any
from uuid import uuid4

import pytest
from langgraph.graph.state import CompiledStateGraph

from apps.pipelines.const import STANDARD_OUTPUT_NAME
from apps.pipelines.flow import Flow, FlowNode, FlowNodeData, split_flow_data
from apps.pipelines.graph import PipelineGraph
from apps.pipelines.models import Pipeline
from apps.pipelines.node_type import NodeType
from apps.pipelines.nodes import nodes
from apps.pipelines.nodes.nodes import ToolConfigModel
from apps.pipelines.repository import ORMRepository
from apps.utils.factories.pipelines import PipelineFactory

# ``Node.type`` is graph data, so it can name any module-level attribute of
# ``apps.pipelines.nodes.nodes`` — not just a node class. None of these are usable node types, so
# each must be reported like a removed type rather than crashing whatever the resolved object is
# then handed to.
NON_NODE_ATTRIBUTES = [
    pytest.param("logger", id="module-level-instance"),
    pytest.param("json", id="imported-module"),
    pytest.param("send_email_from_pipeline", id="module-level-function"),
    pytest.param("BaseModel", id="class-that-is-not-a-node"),
    pytest.param("END", id="string-constant"),
]


def _make_edges(nodes) -> list[dict]:
    if len(nodes) <= 1:
        return []

    return [
        {
            "id": f"{node['id']}->{nodes[i + 1]['id']}",
            "source": node["id"],
            "target": nodes[i + 1]["id"],
        }
        for i, node in enumerate(nodes[:-1])
    ]


def _edges_from_strings(edge_strings: list[str], nodes: list[dict]) -> list[dict]:
    """
    Convert a list of edge strings into a list of edge dictionaries.

    Each edge string should be in the format "source - target" or "source:handle_index - target".
    """
    nodes_by_name = {node["params"]["name"]: node for node in nodes}
    edges = []
    for edge in edge_strings:
        source, target = edge.split(" - ")
        source_handle_index = None
        if ":" in source:
            source, source_handle_index = source.split(":")
        if source not in nodes_by_name or target not in nodes_by_name:
            raise ValueError(f"Invalid edge: {edge}")
        source_node = nodes_by_name[source]
        target_node = nodes_by_name[target]
        edges.append(
            {
                "id": f"{source} -> {target}",
                "source": source_node["id"],
                "target": target_node["id"],
                "sourceHandle": f"output_{source_handle_index}"
                if source_handle_index is not None
                else STANDARD_OUTPUT_NAME,
            }
        )
    return edges


def create_runnable(pipeline: Pipeline, nodes: list[dict], edges: list[dict | str] | None = None) -> CompiledStateGraph:
    pipeline = create_pipeline_model(nodes, edges, pipeline)
    graph = PipelineGraph.build_from_pipeline(pipeline)
    return graph.build_runnable()


def create_pipeline_model(
    nodes: list[dict], edges: list[dict | str] | None = None, pipeline: Pipeline | None = None
) -> Pipeline:
    if not pipeline:
        pipeline = PipelineFactory.create()
    assert pipeline is not None
    if edges is None:
        edges = _make_edges(nodes)  # ty: ignore[invalid-assignment]
    if edges and isinstance(edges[0], str):
        edges = _edges_from_strings(edges, nodes)  # ty: ignore[invalid-assignment]
    flow_nodes = [{"id": node["id"], "data": node} for node in nodes]
    layout, node_data = split_flow_data(Flow(edges=edges, nodes=flow_nodes))
    pipeline.data = layout.model_dump()
    pipeline.save(update_fields=["data"])
    pipeline.update_nodes_from_data(node_data)
    pipeline.refresh_from_db()
    return pipeline


def content_flow_node(
    flow_id: str, node_type: str, label: str = "", params: dict | None = None, position: dict | None = None
) -> FlowNode:
    """A content-carrying ``FlowNode``, ready to pass to ``Pipeline.update_nodes_from_data``."""
    return FlowNode(
        id=flow_id,
        type=NodeType(node_type).react_flow_type,
        position=position or {},
        data=FlowNodeData(id=flow_id, type=node_type, label=label, params=params or {}),
    )


def start_node():
    return {"id": _node_id("start"), "type": nodes.StartNode.__name__, "params": {"name": "start"}}


def end_node():
    return {"id": _node_id("end"), "type": nodes.EndNode.__name__, "params": {"name": "end"}}


def email_node(name: str | None = None, body: str = ""):
    return _with_node_id_and_name(
        name,
        "send_email",
        {
            "label": "Send an email",
            "type": "SendEmail",
            "params": {
                "recipient_list": "test@example.com",
                "subject": "This is an interesting email",
                "body": body,
            },
        },
    )


def llm_response_with_prompt_node(
    provider_id: str,
    provider_model_id: str,
    source_material_id: str | None = None,
    prompt: str | None = None,
    history_type: str | None = None,
    history_name: str | None = None,
    tool_config: dict[str, ToolConfigModel] | None = None,
    name: str | None = None,
    **kwargs,
):
    if prompt is None:
        prompt = "You are a helpful assistant"

    params: dict[str, Any] = {
        "llm_provider_id": provider_id,
        "llm_provider_model_id": provider_model_id,
        "prompt": prompt,
    }
    if source_material_id is not None:
        params["source_material_id"] = source_material_id

    if history_type is not None:
        params["history_type"] = history_type

    if history_name is not None:
        params["history_name"] = history_name

    params["tool_config"] = tool_config or {}

    return _with_node_id_and_name(
        name,
        "llm",
        {
            "type": "LLMResponseWithPrompt",
            "params": params | kwargs,
        },
    )


def llm_response_node(provider_id: str, provider_model_id: str, name: str | None = None):
    return _with_node_id_and_name(
        name,
        "llm_response",
        {
            "type": nodes.LLMResponse.__name__,
            "params": {
                "llm_provider_id": provider_id,
                "llm_provider_model_id": provider_model_id,
            },
        },
    )


def render_template_node(template_string: str | None = None, name: str | None = None):
    if template_string is None:
        template_string = "<b>{{ input }}</b>"
    return _with_node_id_and_name(
        name,
        "render-template",
        {
            "type": nodes.RenderTemplate.__name__,
            "params": {
                "template_string": template_string,
            },
        },
    )


def passthrough_node(name: str | None = None):
    return _with_node_id_and_name(name, "passthrough", {"type": nodes.Passthrough.__name__, "params": {}})


def boolean_node(input_equals="hello", name: str | None = None):
    return _with_node_id_and_name(
        name,
        "boolean",
        {
            "type": nodes.BooleanNode.__name__,
            "params": {"input_equals": input_equals},
        },
    )


def router_node(provider_id: str, provider_model_id: str, keywords: list[str], name: str | None = None, **kwargs):
    return _with_node_id_and_name(
        name,
        "router",
        {
            "type": nodes.RouterNode.__name__,
            "params": {
                "prompt_mode": "custom",
                "prompt": "You are a router",
                "keywords": keywords,
                "llm_provider_id": provider_id,
                "llm_provider_model_id": provider_model_id,
                **kwargs,
            },
        },
    )


def state_key_router_node(
    route_key: str, keywords: list[str], data_source="temp_state", tag_output=False, name: str | None = None
):
    return _with_node_id_and_name(
        name,
        "static_router",
        {
            "type": nodes.StaticRouterNode.__name__,
            "params": {
                "data_source": data_source,
                "route_key": route_key,
                "keywords": keywords,
                "tag_output_message": tag_output,
            },
        },
    )


def decision_node(provider_ids: dict, decisions: list[dict], name: str | None = None):
    return _with_node_id_and_name(
        name,
        "decide",
        {"type": nodes.DecisionNode.__name__, "params": {**provider_ids, "decisions": decisions}},
    )


def build_decision_node(provider_ids: dict, decisions: list[dict], session=None, **params) -> nodes.DecisionNode:
    """A Decision Node to call directly, reading and writing through `session`."""
    node = nodes.DecisionNode(
        node_id="decide", django_node=None, name="decide", decisions=decisions, **provider_ids, **params
    )
    node._repo = ORMRepository(session=session)
    return node


def decision_routing_runnable(provider_ids: dict, decisions: list[dict], route_key: str, keywords: list[str]):
    """A Decision Node, then a Static Router on `route_key` in the temporary state.

    Each route renders "<Keyword>: <input>". The first keyword is the default route.
    """
    start = start_node()
    decide = decision_node(provider_ids, decisions)
    router = state_key_router_node(route_key, keywords, data_source=nodes.StaticRouterNode.DataSource.temp_state)
    routes = [render_template_node(f"{keyword.capitalize()}: {{{{ input }}}}") for keyword in keywords]
    end = end_node()
    edges = [
        {"id": "start -> decide", "source": start["id"], "target": decide["id"]},
        {"id": "decide -> router", "source": decide["id"], "target": router["id"]},
    ]
    for index, route in enumerate(routes):
        to_route = {"id": f"router -> {index}", "source": router["id"], "target": route["id"]}
        edges.append({**to_route, "sourceHandle": f"output_{index}"})
        edges.append({"id": f"{index} -> end", "source": route["id"], "target": end["id"]})
    return create_runnable(PipelineFactory.create(), [start, decide, router, *routes, end], edges)


def extract_participant_data_node(
    provider_id: str, provider_model_id: str, data_schema: str, key_name: str, name: str | None = None
):
    return _with_node_id_and_name(
        name,
        "extract_participant_data",
        {
            "type": nodes.ExtractParticipantData.__name__,
            "params": {
                "llm_provider_id": provider_id,
                "llm_provider_model_id": provider_model_id,
                "data_schema": data_schema,
                "key_name": key_name,
            },
        },
    )


def extract_structured_data_node(provider_id: str, provider_model_id: str, data_schema: str, name: str | None = None):
    return _with_node_id_and_name(
        name,
        "extract_structured_data",
        {
            "type": nodes.ExtractStructuredData.__name__,
            "params": {
                "llm_provider_id": provider_id,
                "llm_provider_model_id": provider_model_id,
                "data_schema": data_schema,
            },
        },
    )


def code_node(code: str | None = None, name: str | None = None):
    if code is None:
        code = "return f'Hello, {input}!'"
    return _with_node_id_and_name(
        name,
        "code",
        {
            "type": nodes.CodeNode.__name__,
            "params": {
                "code": code,
            },
        },
    )


def _with_node_id_and_name(name: str, default_name: str, params: dict):
    node_id = _node_id(name, default_name)
    params["id"] = node_id
    params["params"]["name"] = name or node_id
    return params


# One sequence for this process, so a default name never repeats.
_node_seq = count()


def _node_id(name: str, default_name: str | None = None):
    name = name or default_name or str(uuid4())
    return f"{name}-{next(_node_seq)}"
