from typing import Any, Literal

from django.core.exceptions import ValidationError
from pydantic import BaseModel, Field

from apps.utils.openapi import HTTP_METHODS, OpenAPISpec
from apps.utils.schema_utils import resolve_references


def get_standalone_schema_for_action_operation(action_operation):
    action = action_operation.custom_action
    ops_by_id = action.get_operations_by_id()
    operation = ops_by_id.get(action_operation.operation_id)
    if not operation:
        raise ValidationError("Custom action operation is no longer available")

    return get_standalone_spec(action.server_url, action.api_schema, operation.path, operation.method)


def get_standalone_spec(server_url: str, openapi_spec: dict, path: str, method: str):
    """Returns a standalone OpenAPI spec for a single operation."""
    openapi_spec = trim_spec(openapi_spec)
    info = openapi_spec["info"]
    info["title"] += f" - {method} {path}"
    info["description"] = f"Standalone OpenAPI spec for {method} {path}"
    path_item = openapi_spec.pop("paths")[path]
    standalone_path_item = {method: path_item[method]}
    if "parameters" in path_item:
        standalone_path_item["parameters"] = path_item["parameters"]
    openapi_spec["paths"] = {path: standalone_path_item}
    openapi_spec["servers"] = [{"url": server_url}]
    return openapi_spec


def trim_spec(openapi_spec: dict) -> dict:
    """Removes unnecessary keys from the OpenAPI spec.
    Refs are resolved one level deep; `components` is kept so that nested refs still resolve.
    """
    openapi_spec = resolve_references(openapi_spec)
    trimmed = {key: value for key, value in openapi_spec.items() if key in TOP_LEVEL_KEYS}
    trimmed["paths"] = {path: _trim_path_item(path_item) for path, path_item in openapi_spec["paths"].items()}
    return trimmed


# `components` is kept because `resolve_references` only substitutes one level deep: a `$ref`
# nested inside a resolved target (e.g. an enum used via `allOf`) still points into it.
TOP_LEVEL_KEYS = ("openapi", "info", "paths", "components")
OPERATION_KEYS = ("parameters", "requestBody", "tags", "summary", "description", "operationId")


def _trim_path_item(path_item: dict) -> dict:
    """Keep only the operations of a path item, plus the `parameters` list shared by all of them."""
    trimmed = {
        method: _trim_operation(operation)
        for method, operation in path_item.items()
        if method in HTTP_METHODS and isinstance(operation, dict)
    }
    if "parameters" in path_item:
        trimmed["parameters"] = path_item["parameters"]
    return trimmed


def _trim_operation(operation: dict) -> dict:
    return {key: value for key, value in operation.items() if key in OPERATION_KEYS}


class ParameterDetail(BaseModel):
    """Represents a single parameter in an API operation."""

    name: str
    description: str | None = None
    required: bool = False
    schema_type: str = Field(default="string")
    default: Any = None
    # "body" is a synthetic value used internally for request body parameters;
    # it does not correspond to an OpenAPI 3.x "in" value.
    param_in: Literal["path", "query", "body", "header", "cookie"] = "query"

    def get_default_value(self) -> Any:
        """Return the default value for this parameter, with type-appropriate fallbacks."""
        if self.default is not None:
            return self.default
        return {
            "boolean": False,
            "integer": 0,
            "number": 0.0,
            "array": [],
            "object": {},
        }.get(self.schema_type, "")


class APIOperationDetails(BaseModel):
    operation_id: str
    description: str | None = None
    path: str
    method: str
    parameters: list[ParameterDetail] = []

    @property
    def path_parameters(self) -> list["ParameterDetail"]:
        return [p for p in self.parameters if p.param_in == "path"]

    @property
    def query_parameters(self) -> list["ParameterDetail"]:
        return [p for p in self.parameters if p.param_in == "query"]

    @property
    def body_parameters(self) -> list["ParameterDetail"]:
        return [p for p in self.parameters if p.param_in == "body"]

    def __str__(self):
        return f"{self.method.upper()}: {self.description or self.operation_id}"


PARAMETER_LOCATIONS = ("path", "query", "header", "cookie")


def get_operations_from_spec_dict(spec_dict: dict) -> list[APIOperationDetails]:
    return get_operations_from_spec(OpenAPISpec.from_spec_dict(spec_dict))


def get_operations_from_spec(spec: OpenAPISpec) -> list[APIOperationDetails]:
    spec_dict = spec.document
    operations = []
    for path in spec.paths or {}:
        path_item = _follow_ref(spec_dict.get("paths", {}).get(path), spec_dict)
        for method in spec.get_methods_for_path(path):
            operation = spec.get_operation(path, method)
            raw_operation = _follow_ref(path_item.get(method), spec_dict)
            operations.append(
                APIOperationDetails(
                    operation_id=spec.get_cleaned_operation_id(operation, path, method),
                    description=spec.get_operation_description(path, operation),
                    path=path,
                    method=method,
                    parameters=_extract_parameters(raw_operation, spec_dict, path_item.get("parameters")),
                )
            )
    return operations


def _resolve_schema_type(prop_schema: dict) -> str:
    """Resolve the type from a property schema, handling anyOf/oneOf patterns.

    Pydantic v2 generates schemas like ``{"anyOf": [{"type": "boolean"}]}``
    instead of ``{"type": "boolean"}``.  This helper unwraps that pattern,
    filtering out ``"null"`` variants (used for Optional fields), and falls
    back to ``"string"`` when the type cannot be determined.
    """
    if "type" in prop_schema:
        return _single_type(prop_schema["type"])
    for key in ("anyOf", "oneOf"):
        variants = prop_schema.get(key, [])
        non_null = [item for item in variants if item.get("type") != "null"]
        if len(non_null) == 1 and "type" in non_null[0]:
            return _single_type(non_null[0]["type"])
    return "string"


def _single_type(schema_type) -> str:
    """The one non-null type named by `schema_type`, which OpenAPI 3.1 allows to be a list, else ``"string"``."""
    if isinstance(schema_type, str):
        return schema_type
    if isinstance(schema_type, list):
        non_null = [item for item in schema_type if item != "null"]
        if len(non_null) == 1 and isinstance(non_null[0], str):
            return non_null[0]
    return "string"


def _follow_ref(node: dict, spec_dict: dict) -> dict:
    """The end of `node`'s `$ref` chain, `node` if the chain is cyclic, or `{}` if `node` is not a dict."""
    if not isinstance(node, dict):
        return {}
    seen = set()
    current = node
    while "$ref" in current:
        ref = current["$ref"]
        if isinstance(ref, str) and ref in seen:
            return node
        seen.add(ref)
        target = _resolve_pointer(spec_dict, ref)
        current = {**target, **{key: value for key, value in current.items() if key != "$ref"}}
    return current


def _resolve_pointer(spec_dict: dict, ref) -> dict:
    """The dict that the internal reference `ref` points at, raising ValueError when there is none."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        raise ValueError(f"External references are not supported: {ref}")
    target = _lookup_pointer(spec_dict, ref[2:].split("/"))
    if target is None:
        raise ValueError(f"Unresolvable reference: {ref}")
    return target


def _lookup_pointer(spec_dict: dict, keys: list[str]) -> dict | None:
    """The dict that `keys` lead to from the root of `spec_dict`, or None when there is none."""
    target = spec_dict
    for key in keys:
        if not isinstance(target, dict) or key not in target:
            return None
        target = target[key]
    return target if isinstance(target, dict) else None


def _as_list(value) -> list:
    """`value` if it is a list, else an empty list."""
    return value if isinstance(value, list) else []


def _extract_parameters(
    raw_operation: dict, spec_dict: dict, path_parameters: list | None = None
) -> list[ParameterDetail]:
    """Read the parameters and JSON request body properties of an operation, following its references.

    `path_parameters` are the parameters declared on the path item, which apply to every operation on
    the path unless the operation declares a parameter with the same name and location.
    """
    operation_params = [_follow_ref(p, spec_dict) for p in _as_list(raw_operation.get("parameters"))]
    overridden = {(p.get("name"), p.get("in")) for p in operation_params}
    inherited_params = [
        param
        for param in (_follow_ref(p, spec_dict) for p in _as_list(path_parameters))
        if (param.get("name"), param.get("in")) not in overridden
    ]
    parameters = [
        _parameter_detail(param, spec_dict)
        for param in inherited_params + operation_params
        if _is_valid_parameter(param)
    ]
    return parameters + _extract_body_parameters(raw_operation, spec_dict)


def _is_valid_parameter(param: dict) -> bool:
    return bool(param.get("name")) and param.get("in") in PARAMETER_LOCATIONS


def _parameter_detail(param: dict, spec_dict: dict) -> ParameterDetail:
    schema = _follow_ref(param.get("schema", {}), spec_dict)
    return ParameterDetail(
        name=param["name"],
        description=param.get("description"),
        required=param.get("required", False),
        schema_type=_resolve_schema_type(schema),
        default=schema.get("default"),
        param_in=param["in"],
    )


def _extract_body_parameters(raw_operation: dict, spec_dict: dict) -> list[ParameterDetail]:
    """Read the JSON request body properties of an operation as parameters, following its references."""
    request_body = _follow_ref(raw_operation.get("requestBody", {}), spec_dict)
    body_schema = request_body.get("content", {}).get("application/json", {}).get("schema")
    if body_schema is None:
        return []
    body_schema = _follow_ref(body_schema, spec_dict)

    parameters = []
    properties = body_schema.get("properties")
    if body_schema.get("type") == "object" and properties:
        required = set(body_schema.get("required", []))
        for name, prop in properties.items():
            prop = _follow_ref(prop, spec_dict)
            parameters.append(
                ParameterDetail(
                    name=name,
                    description=prop.get("description"),
                    required=name in required,
                    schema_type=_resolve_schema_type(prop),
                    default=prop.get("default"),
                    param_in="body",
                )
            )
    else:
        parameters.append(
            ParameterDetail(
                name="body",
                description=body_schema.get("description"),
                required=True,
                schema_type=_resolve_schema_type(body_schema),
                default=body_schema.get("default"),
                param_in="body",
            )
        )
    return parameters
