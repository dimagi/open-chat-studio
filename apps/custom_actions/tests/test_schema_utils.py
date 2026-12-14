"""Tests for schema_utils module, including operation extraction and parameter parsing."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from apps.chat.agent.openapi_tool import openapi_spec_op_to_function_def
from apps.custom_actions.schema_utils import (
    APIOperationDetails,
    ParameterDetail,
    _resolve_schema_type,
    get_operations_from_spec,
    get_operations_from_spec_dict,
    get_standalone_spec,
    trim_spec,
)
from apps.utils.openapi import OpenAPISpec
from apps.utils.schema_utils import sanitize_property_name


def load_test_data(filename: str) -> dict:
    """Load test data from the data directory."""
    data_path = Path(__file__).parent / "data" / filename
    with open(data_path) as f:
        return json.load(f)


class TestGetOperationsFromSpecDict:
    """Test extraction of operations from OpenAPI spec with varying endpoint types and parameters."""

    def _get_operation_by_id(self, operations: list[APIOperationDetails], op_id: str) -> APIOperationDetails | None:
        """Helper to find operation by ID."""
        return next((op for op in operations if op.operation_id == op_id), None)

    def _get_parameter(self, operation: APIOperationDetails, param_name: str) -> ParameterDetail | None:
        """Helper to find parameter by name within an operation."""
        return next((p for p in operation.parameters if p.name == param_name), None)

    def _assert_parameter(
        self,
        operation: APIOperationDetails,
        param_name: str,
        schema_type: str,
        required: bool = False,
        default: Any = None,
        param_in: str | None = None,
    ):
        """Helper to assert parameter exists with expected properties."""
        param = self._get_parameter(operation, param_name)
        assert param is not None, f"Parameter '{param_name}' not found in operation"
        assert param.schema_type == schema_type, f"Expected type {schema_type}, got {param.schema_type}"
        assert param.required == required, f"Expected required={required}, got {param.required}"
        if default is not None:
            assert param.default == default, f"Expected default={default}, got {param.default}"
        if param_in is not None:
            assert param.param_in == param_in, f"Expected param_in={param_in}, got {param.param_in}"

    def test_extract_operations_with_varying_types(self):
        """
        Test that all endpoints with varying HTTP methods, query params, path params,
        and request body types are correctly extracted.
        """
        spec = load_test_data("users_api_spec.json")
        operations = get_operations_from_spec_dict(spec)

        # Verify correct number of operations
        assert len(operations) == 5

        # Verify operation structure
        for op in operations:
            assert isinstance(op, APIOperationDetails)
            assert op.operation_id
            assert op.description
            assert op.path
            assert op.method
            assert isinstance(op.parameters, list)
            for param in op.parameters:
                assert isinstance(param, ParameterDetail)
                assert param.name
                assert param.schema_type

        # Verify all operation_ids and HTTP methods are correct
        operation_ids = {op.operation_id for op in operations}
        assert operation_ids == {"listUsers", "createUser", "getUser", "updateUser", "deleteUser"}
        assert {op.method for op in operations} == {"get", "post", "put", "delete"}

        # Test GET /users - listUsers
        self._test_list_users(operations)

        # Test POST /users - createUser
        self._test_create_user(operations)

        # Test GET /users/{user_id} - getUser
        self._test_get_user(operations)

        # Test PUT /users/{user_id} - updateUser
        self._test_update_user(operations)

        # Test DELETE /users/{user_id} - deleteUser
        self._test_delete_user(operations)

        # Verify all required DataType enum values are covered
        self._verify_all_data_types_covered(operations)

    def _verify_all_data_types_covered(self, operations: list[APIOperationDetails]):
        """Verify that the test spec includes all DataType enum values."""
        # Collect all parameter types from all operations
        all_param_types = set()
        for op in operations:
            for param in op.parameters:
                all_param_types.add(param.schema_type)

        # Verify all required DataType enum values are covered
        # DataType enum values: null, string, number, integer, boolean, array, object
        required_types = {"string", "number", "integer", "boolean", "array", "object"}
        assert required_types.issubset(all_param_types), (
            f"Missing data types. Found: {all_param_types}, Expected to include: {required_types}"
        )

    def _test_list_users(self, operations: list[APIOperationDetails]):
        """Test GET /users operation."""
        list_users = self._get_operation_by_id(operations, "listUsers")
        assert list_users is not None
        assert list_users.method == "get"
        assert list_users.path == "/users"

        # Verify parameters
        param_names = {p.name for p in list_users.parameters}
        assert param_names == {"limit", "offset", "active", "name"}

        self._assert_parameter(
            operation=list_users,
            param_name="limit",
            schema_type="integer",
            required=False,
            default=10,
            param_in="query",
        )
        self._assert_parameter(
            operation=list_users, param_name="offset", schema_type="integer", required=False, param_in="query"
        )
        self._assert_parameter(
            operation=list_users, param_name="active", schema_type="boolean", required=False, param_in="query"
        )
        self._assert_parameter(
            operation=list_users, param_name="name", schema_type="string", required=False, param_in="query"
        )

    def _test_create_user(self, operations: list[APIOperationDetails]):
        """Test POST /users operation."""
        create_user = self._get_operation_by_id(operations, "createUser")
        assert create_user is not None
        assert create_user.method == "post"
        assert create_user.path == "/users"

        # Verify both query and request body parameters
        param_names = {p.name for p in create_user.parameters}
        assert param_names == {"score", "username", "email", "age", "is_admin", "tags", "rating", "metadata", "notes"}

        # Query parameter with number type
        self._assert_parameter(
            operation=create_user, param_name="score", schema_type="number", required=False, param_in="query"
        )

        # Request body parameters with various types
        self._assert_parameter(
            operation=create_user, param_name="username", schema_type="string", required=True, param_in="body"
        )
        self._assert_parameter(
            operation=create_user, param_name="email", schema_type="string", required=True, param_in="body"
        )
        self._assert_parameter(
            operation=create_user, param_name="age", schema_type="integer", required=False, param_in="body"
        )
        self._assert_parameter(
            operation=create_user, param_name="is_admin", schema_type="boolean", required=False, param_in="body"
        )
        self._assert_parameter(
            operation=create_user, param_name="tags", schema_type="array", required=False, param_in="body"
        )
        self._assert_parameter(
            operation=create_user, param_name="rating", schema_type="number", required=False, param_in="body"
        )
        self._assert_parameter(
            operation=create_user, param_name="metadata", schema_type="object", required=False, param_in="body"
        )
        self._assert_parameter(
            operation=create_user, param_name="notes", schema_type="string", required=False, param_in="body"
        )

    def _test_get_user(self, operations: list[APIOperationDetails]):
        """Test GET /users/{user_id} operation."""
        get_user = self._get_operation_by_id(operations, "getUser")
        assert get_user is not None
        assert get_user.method == "get"
        assert get_user.path == "/users/{user_id}"

        # Verify parameters including path param
        param_names = {p.name for p in get_user.parameters}
        assert param_names == {"user_id", "include_profile"}

        self._assert_parameter(
            operation=get_user, param_name="user_id", schema_type="string", required=True, param_in="path"
        )
        self._assert_parameter(
            operation=get_user, param_name="include_profile", schema_type="boolean", required=False, param_in="query"
        )

    def _test_update_user(self, operations: list[APIOperationDetails]):
        """Test PUT /users/{user_id} operation."""
        update_user = self._get_operation_by_id(operations, "updateUser")
        assert update_user is not None
        assert update_user.method == "put"
        assert update_user.path == "/users/{user_id}"

        # Verify both path and request body parameters
        param_names = {p.name for p in update_user.parameters}
        assert param_names == {"user_id", "email", "age", "profile_updated"}

        self._assert_parameter(
            operation=update_user, param_name="user_id", schema_type="string", required=True, param_in="path"
        )
        self._assert_parameter(
            operation=update_user, param_name="email", schema_type="string", required=False, param_in="body"
        )
        self._assert_parameter(
            operation=update_user, param_name="age", schema_type="integer", required=False, param_in="body"
        )
        self._assert_parameter(
            operation=update_user, param_name="profile_updated", schema_type="boolean", required=False, param_in="body"
        )

    def test_enum_query_parameter_does_not_raise(self):
        """Test that query parameters with enum values are handled correctly (type resolves to string)."""
        spec = {
            "openapi": "3.1.0",
            "info": {"title": "Test", "version": "1.0.0"},
            "servers": [{"url": "https://api.example.com"}],
            "paths": {
                "/items/{category}": {
                    "get": {
                        "summary": "Get items",
                        "operationId": "getItems",
                        "description": "Get items by category",
                        "parameters": [
                            {
                                "name": "category",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            },
                            {
                                "name": "sort",
                                "in": "query",
                                "required": False,
                                "schema": {"type": "string", "enum": ["asc", "desc"], "default": "asc"},
                            },
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        }
        operations = get_operations_from_spec_dict(spec)
        assert len(operations) == 1
        op = operations[0]
        sort_param = self._get_parameter(op, "sort")
        assert sort_param is not None
        assert sort_param.schema_type == "string"

    def test_query_parameters_property(self):
        """Test that query_parameters returns only params with param_in == 'query'."""
        spec = load_test_data("users_api_spec.json")
        operations = get_operations_from_spec_dict(spec)

        # createUser has both query and body params
        create_user = self._get_operation_by_id(operations, "createUser")
        assert create_user is not None
        query_params = create_user.query_parameters
        assert all(p.param_in == "query" for p in query_params)
        assert {p.name for p in query_params} == {"score"}

    def test_body_parameters_property(self):
        """Test that body_parameters returns only params with param_in == 'body'."""
        spec = load_test_data("users_api_spec.json")
        operations = get_operations_from_spec_dict(spec)

        create_user = self._get_operation_by_id(operations, "createUser")
        assert create_user is not None
        body_params = create_user.body_parameters
        assert all(p.param_in == "body" for p in body_params)
        assert {p.name for p in body_params} == {
            "username",
            "email",
            "age",
            "is_admin",
            "tags",
            "rating",
            "metadata",
            "notes",
        }

    def test_path_parameters_property(self):
        """Test that path_parameters returns only params with param_in == 'path'."""
        spec = load_test_data("users_api_spec.json")
        operations = get_operations_from_spec_dict(spec)

        get_user = self._get_operation_by_id(operations, "getUser")
        assert get_user is not None
        path_params = get_user.path_parameters
        assert all(p.param_in == "path" for p in path_params)
        assert {p.name for p in path_params} == {"user_id"}

    def test_empty_query_and_body_parameters(self):
        """Test that operations with no query/body params return empty lists."""
        spec = load_test_data("users_api_spec.json")
        operations = get_operations_from_spec_dict(spec)

        # deleteUser has only a path parameter
        delete_user = self._get_operation_by_id(operations, "deleteUser")
        assert delete_user is not None
        assert delete_user.query_parameters == []
        assert delete_user.body_parameters == []
        assert len(delete_user.path_parameters) == 1

    def test_fastapi_sql_spec_with_refs_and_empty_response_schema(self):
        """Test parsing a FastAPI-generated spec with $ref schemas and empty response schemas."""
        spec = load_test_data("fastapi_sql_spec.json")
        operations = get_operations_from_spec_dict(spec)

        assert len(operations) == 2

        # Verify operation IDs
        operation_ids = {op.operation_id for op in operations}
        assert operation_ids == {
            "execute_sql_query_execute_sql_query_post",
            "fetch_column_names_and_types_fetch_column_names_and_types_post",
        }

        # Test execute_sql_query operation
        exec_op = self._get_operation_by_id(operations, "execute_sql_query_execute_sql_query_post")
        assert exec_op is not None
        assert exec_op.method == "post"
        assert exec_op.path == "/execute_sql_query"

        exec_param_names = {p.name for p in exec_op.parameters}
        assert exec_param_names == {"query", "force_csv", "force_json"}

        self._assert_parameter(exec_op, "query", schema_type="string", required=True, param_in="body")
        self._assert_parameter(exec_op, "force_csv", schema_type="boolean", required=False, param_in="body")
        self._assert_parameter(exec_op, "force_json", schema_type="boolean", required=False, param_in="body")

        # Test fetch_column_names_and_types operation
        fetch_op = self._get_operation_by_id(
            operations, "fetch_column_names_and_types_fetch_column_names_and_types_post"
        )
        assert fetch_op is not None
        assert fetch_op.method == "post"
        assert fetch_op.path == "/fetch_column_names_and_types"

        fetch_param_names = {p.name for p in fetch_op.parameters}
        assert fetch_param_names == {"tables"}

        self._assert_parameter(fetch_op, "tables", schema_type="array", required=True, param_in="body")

    def _test_delete_user(self, operations: list[APIOperationDetails]):
        """Test DELETE /users/{user_id} operation."""
        delete_user = self._get_operation_by_id(operations, "deleteUser")
        assert delete_user is not None
        assert delete_user.method == "delete"
        assert delete_user.path == "/users/{user_id}"

        # Verify only path parameter
        param_names = {p.name for p in delete_user.parameters}
        assert param_names == {"user_id"}

        self._assert_parameter(
            operation=delete_user, param_name="user_id", schema_type="string", required=True, param_in="path"
        )


class TestResolveSchemaType:
    """Test _resolve_schema_type helper for anyOf/oneOf unwrapping."""

    def test_direct_type(self):
        assert _resolve_schema_type({"type": "boolean"}) == "boolean"

    def test_anyof_single(self):
        assert _resolve_schema_type({"anyOf": [{"type": "boolean"}]}) == "boolean"

    def test_anyof_optional(self):
        """Pydantic v2 Optional[bool] pattern: anyOf with a null variant."""
        assert _resolve_schema_type({"anyOf": [{"type": "boolean"}, {"type": "null"}]}) == "boolean"

    def test_anyof_multi_non_null_defaults_to_string(self):
        """Union of multiple non-null types cannot be reduced to one; fall back to string."""
        assert _resolve_schema_type({"anyOf": [{"type": "string"}, {"type": "integer"}]}) == "string"

    def test_oneof_single(self):
        assert _resolve_schema_type({"oneOf": [{"type": "integer"}]}) == "integer"

    def test_empty_schema_defaults_to_string(self):
        assert _resolve_schema_type({}) == "string"

    def test_variant_without_type_key_defaults_to_string(self):
        """A resolved $ref that is a complex object without a top-level type key."""
        assert _resolve_schema_type({"anyOf": [{"properties": {"foo": {}}}]}) == "string"

    @pytest.mark.parametrize(
        ("schema", "expected"),
        [
            pytest.param({"type": ["string", "null"]}, "string", id="nullable-list"),
            pytest.param({"type": ["null", "integer"]}, "integer", id="nullable-list-null-first"),
            pytest.param({"type": ["integer"]}, "integer", id="single-item-list"),
            pytest.param({"type": ["string", "integer"]}, "string", id="multi-type-list"),
            pytest.param({"type": []}, "string", id="empty-list"),
            pytest.param({"anyOf": [{"type": ["boolean", "null"]}]}, "boolean", id="anyof-variant-list"),
            pytest.param({"oneOf": [{"type": ["number", "string"]}]}, "string", id="oneof-variant-multi-type-list"),
        ],
    )
    def test_openapi_31_list_type(self, schema, expected):
        assert _resolve_schema_type(schema) == expected


def _one_operation_spec(parameters=None, body=None, components=None):
    operation = {"operationId": "op", "parameters": [] if parameters is None else parameters}
    if body:
        operation["requestBody"] = {"content": {"application/json": {"schema": body}}}
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "https://x.com"}],
        "paths": {"/p/{id}": {"post": operation}},
    }
    if components:
        spec["components"] = components
    return spec


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        pytest.param(
            _one_operation_spec(
                [{"name": "tags", "in": "query", "schema": {"type": "array", "items": {"type": "string"}}}]
            ),
            [("tags", "query", "array", False, None)],
            id="array-query",
        ),
        pytest.param(
            _one_operation_spec([{"name": "c", "in": "query", "schema": {"type": "string", "enum": ["a", "b"]}}]),
            [("c", "query", "string", False, None)],
            id="enum-query",
        ),
        pytest.param(
            _one_operation_spec([{"name": "o", "in": "query", "schema": {"type": "object"}}]),
            [("o", "query", "object", False, None)],
            id="object-query",
        ),
        pytest.param(
            _one_operation_spec([{"name": "k", "in": "cookie", "required": True, "schema": {"type": "string"}}]),
            [("k", "cookie", "string", True, None)],
            id="required-cookie",
        ),
        pytest.param(
            _one_operation_spec([{"name": "X-A", "in": "header", "schema": {"type": "integer", "default": 3}}]),
            [("X-A", "header", "integer", False, 3)],
            id="header-with-default",
        ),
        pytest.param(
            _one_operation_spec(
                body={
                    "type": "object",
                    "required": ["a"],
                    "properties": {
                        "a": {"type": "array", "items": {"type": "integer"}},
                        "n": {"type": "object", "properties": {"z": {"type": "string"}}},
                        "o": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                    },
                }
            ),
            [
                ("a", "body", "array", True, None),
                ("n", "body", "object", False, None),
                ("o", "body", "boolean", False, None),
            ],
            id="object-body",
        ),
        pytest.param(
            _one_operation_spec(body={"type": "array", "items": {"type": "string"}}),
            [("body", "body", "array", True, None)],
            id="non-object-body",
        ),
        pytest.param(
            _one_operation_spec(
                body={"$ref": "#/components/schemas/Location"},
                components={
                    "schemas": {
                        "Location": {
                            "type": "object",
                            "properties": {"coordinates": {"$ref": "#/components/schemas/Coordinates"}},
                        },
                        "Coordinates": {"type": "object", "properties": {"lat": {"type": "number"}}},
                    }
                },
            ),
            [("coordinates", "body", "object", False, None)],
            id="nested-ref-body-property",
        ),
        pytest.param(
            _one_operation_spec(
                [{"$ref": "#/components/parameters/P1"}],
                components={
                    "parameters": {
                        "P1": {"$ref": "#/components/parameters/P2"},
                        "P2": {"name": "q", "in": "query", "required": True, "schema": {"type": "integer"}},
                    }
                },
            ),
            [("q", "query", "integer", True, None)],
            id="ref-to-ref-parameter",
        ),
        pytest.param(
            _one_operation_spec(
                [{"$ref": "#/components/parameters/P1"}],
                body={"type": "object", "properties": {"loop": {"$ref": "#/components/schemas/A"}}},
                components={
                    "parameters": {
                        "P1": {"$ref": "#/components/parameters/P2"},
                        "P2": {"$ref": "#/components/parameters/P1"},
                    },
                    "schemas": {
                        "A": {"$ref": "#/components/schemas/B"},
                        "B": {"$ref": "#/components/schemas/A"},
                    },
                },
            ),
            [("loop", "body", "string", False, None)],
            id="cyclic-refs",
        ),
        pytest.param(
            _one_operation_spec(
                [{"name": "q", "in": "query", "schema": {"type": ["string", "null"]}}],
                body={"type": "object", "properties": {"n": {"type": ["integer", "null"]}}},
            ),
            [("q", "query", "string", False, None), ("n", "body", "integer", False, None)],
            id="openapi-31-nullable-list-types",
        ),
        pytest.param(
            _one_operation_spec([{"name": "p", "in": "query", "schema": "string"}]),
            [("p", "query", "string", False, None)],
            id="string-parameter-schema",
        ),
        pytest.param(
            _one_operation_spec([{"name": "p", "in": "query", "schema": None}]),
            [("p", "query", "string", False, None)],
            id="null-parameter-schema",
        ),
        pytest.param(_one_operation_spec(["p"]), [], id="string-parameter"),
        pytest.param(
            _one_operation_spec([{"name": "p", "in": "query", "schema": {"anyOf": ["integer"]}}]),
            [("p", "query", "string", False, None)],
            id="string-any-of-member",
        ),
        pytest.param(
            _one_operation_spec([{"name": "p", "in": "query", "schema": {"anyOf": {"type": "integer"}}}]),
            [("p", "query", "string", False, None)],
            id="any-of-not-a-list",
        ),
        pytest.param(
            _one_operation_spec(body={"type": "object", "properties": {"a": "string"}}),
            [("body", "body", "object", True, None)],
            id="invalid-body-property-is-dropped",
        ),
        pytest.param(
            _one_operation_spec(body={"type": "object", "properties": ["a"]}),
            [("body", "body", "object", True, None)],
            id="body-properties-not-a-mapping",
        ),
        pytest.param(
            _one_operation_spec(
                [
                    {"name": "p", "in": "query", "description": 5, "schema": {"type": "string"}},
                    {"name": "q", "in": "query", "required": "maybe", "schema": {"type": "string"}},
                ]
            ),
            [("p", "query", "string", False, None), ("q", "query", "string", False, None)],
            id="invalid-parameter-fields-are-dropped",
        ),
        pytest.param(_one_operation_spec(5), [], id="parameters-not-a-list"),
        pytest.param(
            _one_operation_spec(body={"type": "object", "required": 5, "properties": {"a": {"type": "string"}}}),
            [("a", "body", "string", False, None)],
            id="body-required-not-a-list",
        ),
    ],
)
def test_parameter_extraction(spec, expected):
    [operation] = get_operations_from_spec_dict(spec)
    assert [(p.name, p.param_in, p.schema_type, p.required, p.default) for p in operation.parameters] == expected


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        pytest.param(
            _one_operation_spec([{"$ref": "#/components/parameters/Missing"}]),
            "Unresolvable reference: #/components/parameters/Missing",
            id="parameter",
        ),
        pytest.param(
            _one_operation_spec([{"name": "q", "in": "query", "schema": {"$ref": "#/components/schemas/Missing"}}]),
            "Unresolvable reference: #/components/schemas/Missing",
            id="parameter-schema",
        ),
        pytest.param(
            _one_operation_spec(body={"$ref": "#/components/schemas/Missing"}),
            "Unresolvable reference: #/components/schemas/Missing",
            id="body-schema",
        ),
        pytest.param(
            _one_operation_spec(body={"type": "object", "properties": {"a": {"$ref": "#/components/schemas/Missing"}}}),
            "Unresolvable reference: #/components/schemas/Missing",
            id="body-property",
        ),
        pytest.param(
            _one_operation_spec([{"$ref": "other.yaml#/components/parameters/P"}]),
            "External references are not supported: other.yaml#/components/parameters/P",
            id="external",
        ),
    ],
)
def test_unresolvable_reference_raises(spec, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        get_operations_from_spec_dict(spec)


def test_operation_id_and_description_fallbacks():
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "paths": {"/a-b/c.d": {"get": {"summary": "S"}}},
    }
    [operation] = get_operations_from_spec_dict(spec)
    assert (operation.operation_id, operation.description) == ("a_b_c_d_get", "S")


def test_function_def_names_are_sanitized_operation_ids():
    spec_dict = _one_operation_spec()
    spec_dict["paths"]["/other"] = {"get": {"operationId": "get-other.v2"}, "delete": {}}
    spec_dict["paths"]["/space"] = {"get": {"operationId": "Get Something Cool"}}
    spec = OpenAPISpec.from_spec_dict(spec_dict)
    operations = get_operations_from_spec(spec)
    for operation in operations:
        function_def = openapi_spec_op_to_function_def(spec, operation.path, operation.method)
        assert function_def.name == sanitize_property_name(operation.operation_id)

    space_operation = next(op for op in operations if op.path == "/space")
    assert space_operation.operation_id == "Get Something Cool"


def _path_level_parameters_spec():
    case_id = {"in": "path", "name": "case_id", "required": True, "schema": {"type": "string"}}
    return {
        "openapi": "3.0.3",
        "info": {"title": "Cases", "version": "1.0.0"},
        "paths": {
            "/case/{case_id}/": {
                "parameters": [case_id],
                "get": {"operationId": "get_case", "responses": {"200": {"description": "The case."}}},
                "put": {
                    "operationId": "update_case",
                    "parameters": [{**case_id, "description": "Overridden"}],
                    "requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": {}}}}},
                },
            }
        },
    }


def test_trim_spec_keeps_path_level_parameters():
    trimmed = trim_spec(_path_level_parameters_spec())
    path_item = trimmed["paths"]["/case/{case_id}/"]
    assert path_item["parameters"][0]["name"] == "case_id"
    assert path_item["get"] == {"operationId": "get_case"}


def test_trim_spec_drops_non_operation_path_fields():
    spec = _path_level_parameters_spec()
    spec["paths"]["/case/{case_id}/"]["summary"] = "Cases"
    spec["paths"]["/case/{case_id}/"]["servers"] = [{"url": "https://other.com"}]
    path_item = trim_spec(spec)["paths"]["/case/{case_id}/"]
    assert set(path_item) == {"parameters", "get", "put"}


def test_get_standalone_spec_includes_path_level_parameters():
    standalone = get_standalone_spec("https://example.com", _path_level_parameters_spec(), "/case/{case_id}/", "get")
    assert standalone["paths"] == {
        "/case/{case_id}/": {
            "get": {"operationId": "get_case"},
            "parameters": [{"in": "path", "name": "case_id", "required": True, "schema": {"type": "string"}}],
        }
    }
    spec = OpenAPISpec.from_spec_dict(standalone)
    function_def = openapi_spec_op_to_function_def(spec, "/case/{case_id}/", "get")
    assert "case_id" in json.dumps(function_def.args_schema.model_json_schema())


def test_get_operations_inherits_path_level_parameters():
    operations = {op.operation_id: op for op in get_operations_from_spec_dict(_path_level_parameters_spec())}
    assert [(p.name, p.param_in, p.required) for p in operations["get_case"].path_parameters] == [
        ("case_id", "path", True)
    ]
    put_params = operations["update_case"].path_parameters
    assert [(p.name, p.description) for p in put_params] == [("case_id", "Overridden")]


def _nested_ref_spec():
    return {
        "openapi": "3.0.3",
        "info": {"title": "TERA", "version": "1.0.0"},
        "paths": {
            "/api/ocs/translate/": {
                "post": {
                    "operationId": "translate",
                    "requestBody": {
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/TranslateRequest"}}}
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "TranslateRequest": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "provider": {
                            "allOf": [{"$ref": "#/components/schemas/ProviderEnum"}],
                            "description": "Optional provider",
                        },
                    },
                    "required": ["to"],
                },
                "ProviderEnum": {"type": "string", "enum": ["gemini", "anthropic", "deepl"]},
            }
        },
    }


def test_get_standalone_spec_resolves_nested_component_refs():
    standalone = get_standalone_spec("https://example.com", _nested_ref_spec(), "/api/ocs/translate/", "post")
    assert "ProviderEnum" in standalone["components"]["schemas"]
    spec = OpenAPISpec.from_spec_dict(standalone)
    function_def = openapi_spec_op_to_function_def(spec, "/api/ocs/translate/", "post")
    schema_json = json.dumps(function_def.args_schema.model_json_schema())
    assert "deepl" in schema_json


def test_get_standalone_spec_with_self_referencing_schema():
    spec_dict = _nested_ref_spec()
    spec_dict["components"]["schemas"]["TranslateRequest"]["properties"]["child"] = {
        "$ref": "#/components/schemas/TranslateRequest"
    }
    standalone = get_standalone_spec("https://example.com", spec_dict, "/api/ocs/translate/", "post")
    assert "TranslateRequest" in standalone["components"]["schemas"]
