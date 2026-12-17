from unittest.mock import Mock, patch

import httpx
import pytest
from langchain_core.messages import ToolMessage

from apps.chat.agent.openapi_tool import openapi_spec_op_to_function_def
from apps.chat.agent.request_log import REDACTED
from apps.chat.tests.openapi_helpers import make_openapi_schema
from apps.service_providers.auth_service import (
    ApiKeyAuthService,
    BasicAuthService,
    BearerTokenAuthService,
    CommCareAuthService,
    anonymous_auth_service,
)
from apps.service_providers.models import AuthProviderType
from apps.utils.factories.service_provider_factories import AuthProviderFactory
from apps.utils.openapi import OpenAPISpec


def test_openapi_tool_query_params(httpx_mock):
    spec = make_openapi_schema(
        {
            "parameters": [
                {
                    "name": "location",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {
                    "name": "type",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string"},
                },
            ],
        },
    )
    httpx_mock.add_response(url="https://example.com/test?location=Cape+Town&type=forecast")
    _test_tool_call(spec, {"params": {"location": "Cape Town", "type": "forecast"}})


def test_openapi_tool_path_params(httpx_mock):
    spec = make_openapi_schema(
        {
            "parameters": [
                {
                    "name": "id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "integer"},
                },
            ],
        },
        path="/test/{id}",
    )
    httpx_mock.add_response(url="https://example.com/test/59")
    _test_tool_call(spec, {"path_params": {"id": "59"}})


def test_openapi_tool_body(httpx_mock):
    spec = make_openapi_schema(
        {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "age": {"type": "integer"},
                            },
                        },
                    },
                },
            },
        },
    )
    httpx_mock.add_response(url="https://example.com/test", json={"name": "John", "age": 30})
    _test_tool_call(spec, {"body_data": {"name": "John", "age": 30}})


def test_openapi_tool_headers(httpx_mock):
    spec = make_openapi_schema(
        {
            "parameters": [
                {
                    "name": "x-custom-name",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string"},
                },
            ],
        },
    )
    httpx_mock.add_response(url="https://example.com/test", match_headers={"x-custom-name": "bob"})
    _test_tool_call(spec, {"headers": {"x-custom-name": "bob"}})


def test_openapi_tool_sends_outbound_user_agent(httpx_mock, settings):
    settings.OUTBOUND_USER_AGENT = "TestAgent/1.0"
    httpx_mock.add_response(url="https://example.com/test")
    _test_tool_call(make_openapi_schema({"parameters": []}), {})
    assert httpx_mock.get_request().headers["User-Agent"] == "TestAgent/1.0"


def test_openapi_tool_response_content_disposition_inline(httpx_mock):
    spec = make_openapi_schema({"parameters": []})
    httpx_mock.add_response(
        url="https://example.com/test",
        content=b"content from API call",
        headers={"Content-Disposition": "inline"},
    )
    result = _test_tool_call(spec, {})
    assert result == ToolMessage(content="content from API call", name="test_get", tool_call_id="123")


@pytest.mark.parametrize("filename", ["", "; filename=example.txt"])
def test_openapi_tool_response_content_disposition_attachment(httpx_mock, filename):
    spec = make_openapi_schema({"parameters": []})
    httpx_mock.add_response(
        url="https://example.com/test",
        content=b"content from API call",
        headers={"Content-Disposition": f"attachment{filename}", "Content-Type": "text/plain"},
    )
    result = _test_tool_call(spec, {})
    assert isinstance(result, ToolMessage)
    assert result.content == f"attachment{filename}"
    assert result.artifact.content == b"content from API call"
    assert result.artifact.content_type == "text/plain"
    if filename:
        assert result.artifact.name == "example.txt"


@pytest.mark.django_db()
@patch("apps.service_providers.auth_service.oauth.validate_user_input_url")
def test_openapi_tool_oauth_client_credentials_auth(mock_validate, httpx_mock, team):
    """A custom action backed by an OAuth provider sends a fetched bearer token."""
    provider = AuthProviderFactory.create(
        team=team,
        type="oauth_client_credentials",
        config={
            "client_id": "cid",
            "client_secret": "csecret",
            "token_url": "https://auth.example.com/token",
            "scope": "read",
            "token_endpoint_auth_method": "client_secret_basic",
        },
    )
    httpx_mock.add_response(
        url="https://auth.example.com/token",
        json={"access_token": "tok-xyz", "token_type": "Bearer", "expires_in": 3600},
    )
    httpx_mock.add_response(url="https://example.com/test", json={"ok": True})

    spec = OpenAPISpec.from_spec_dict(make_openapi_schema({"parameters": []}))
    path = next(iter(spec.paths))
    function_def = openapi_spec_op_to_function_def(spec, path, "get")
    tool = function_def.build_tool(auth_service=provider.get_auth_service(), custom_action=Mock())
    tool.run({}, tool_call_id="123")

    api_request = httpx_mock.get_request(url="https://example.com/test")
    assert api_request.headers.get("authorization") == "Bearer tok-xyz"


@pytest.mark.django_db()
def test_a_stored_blocked_auth_header_fails_the_tool_call_not_the_turn(httpx_mock):
    auth_service = AuthProviderType.api_key.get_auth_service({"key": "Host", "value": "secret"})
    spec = OpenAPISpec.from_spec_dict(make_openapi_schema({"parameters": []}))
    function_def = openapi_spec_op_to_function_def(spec, next(iter(spec.paths)), "get")
    custom_action = Mock(auth_provider_id=None, pk=1, team_id=1)
    tool = function_def.build_tool(auth_service=auth_service, custom_action=custom_action)

    result = tool.run({}, tool_call_id="123")

    assert "cannot be used for authentication" in result.content
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    ("auth_service", "secrets"),
    [
        pytest.param(
            BasicAuthService(username="user", password="pass"),
            ["Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"],
            id="basic",
        ),
        pytest.param(BearerTokenAuthService(token="tok-123"), ["tok-123"], id="bearer"),
        pytest.param(ApiKeyAuthService(key="X-Client", value="key-456"), ["key-456"], id="api-key"),
        pytest.param(
            CommCareAuthService(username="user", api_key="ck-789"),
            ["ApiKey user:ck-789", "user:ck-789", "ck-789"],
            id="commcare",
        ),
    ],
)
def test_openapi_tool_redacts_echoed_auth_credentials_from_response(httpx_mock, auth_service, secrets):
    def echo_headers(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"headers": dict(request.headers)})

    httpx_mock.add_callback(echo_headers, url="https://example.com/test")
    spec = OpenAPISpec.from_spec_dict(make_openapi_schema({"parameters": []}))
    function_def = openapi_spec_op_to_function_def(spec, next(iter(spec.paths)), "get")
    tool = function_def.build_tool(auth_service=auth_service, custom_action=Mock())

    result = tool.run({}, tool_call_id="123")

    assert REDACTED in result.content
    for secret in secrets:
        assert secret not in result.content


def test_openapi_tool_redacts_echoed_auth_credentials_from_400_error(httpx_mock):
    httpx_mock.add_response(url="https://example.com/test", status_code=400, text="invalid token: tok-123")
    spec = OpenAPISpec.from_spec_dict(make_openapi_schema({"parameters": []}))
    function_def = openapi_spec_op_to_function_def(spec, next(iter(spec.paths)), "get")
    tool = function_def.build_tool(auth_service=BearerTokenAuthService(token="tok-123"), custom_action=Mock())

    with patch("apps.chat.agent.openapi_tool.custom_action_api_failure_notification"):
        result = tool.run({}, tool_call_id="123")

    assert "tok-123" not in result.content
    assert REDACTED in result.content


def _test_tool_call(spec_dict, call_args: dict, path=None):
    spec = OpenAPISpec.from_spec_dict(spec_dict)
    path = path or next(iter(spec.paths))
    function_def = openapi_spec_op_to_function_def(spec, path, "get")
    tool = function_def.build_tool(auth_service=anonymous_auth_service, custom_action=Mock())
    return tool.run(call_args, tool_call_id="123")
