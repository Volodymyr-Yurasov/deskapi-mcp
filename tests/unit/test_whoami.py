import httpx
import pytest
import respx
from mcp import Client

from deskapi_mcp.client import DeskAPIClient
from deskapi_mcp.server import create_server

from .conftest import BASE_URL, FAKE_TOKEN, seeded_me_cache

ME = {"id": 7, "email": "sam@example.com", "full_name": "Sam Support", "role": "support"}


@pytest.fixture
def server(settings):
    return create_server(settings, me_cache=seeded_me_cache("manager"))


async def test_lists_whoami_with_annotations(server):
    async with Client(server) as c:
        tools = (await c.list_tools()).tools
    a = next(t for t in tools if t.name == "whoami").annotations
    assert a.read_only_hint is True
    assert a.idempotent_hint is True
    assert a.open_world_hint is True


async def test_server_identity(server):
    async with Client(server) as c:
        assert c.server_info.name == "deskapi"
        assert c.instructions


@respx.mock
async def test_whoami_success(server):
    route = respx.get(f"{BASE_URL}/api/v1/me").respond(200, json={**ME, "extra": "dropped"})
    async with Client(server) as c:
        r = await c.call_tool("whoami", {})
    assert not r.is_error
    assert r.structured_content == ME
    text = r.content[0].text
    assert "support" in text and "sam@example.com" in text and "dropped" not in text
    assert route.calls.last.request.headers["x-deskapi-client"] == "mcp"


@respx.mock
async def test_whoami_401_is_tool_error_with_hint(server):
    respx.get(f"{BASE_URL}/api/v1/me").respond(
        401,
        json={
            "error": {
                "code": "unauthorized",
                "message": "Invalid token.",
                "hint": "Use a valid token.",
            }
        },
    )
    async with Client(server) as c:
        r = await c.call_tool("whoami", {})
    assert r.is_error
    text = r.content[0].text
    # The 401 text is ours (a server configuration problem), not DeskAPI's message.
    assert "MCP server's own API token" in text and "operator" in text
    assert "Invalid token." not in text
    assert FAKE_TOKEN not in text


@respx.mock
async def test_whoami_network_error_is_tool_error(server):
    respx.get(f"{BASE_URL}/api/v1/me").mock(side_effect=httpx.ConnectError(FAKE_TOKEN))
    async with Client(server) as c:
        r = await c.call_tool("whoami", {})
    assert r.is_error
    text = r.content[0].text
    assert "unreachable" in text
    assert FAKE_TOKEN not in text and "Traceback" not in text


@respx.mock
@pytest.mark.parametrize("payload", [[1, 2], "text", None])
async def test_whoami_non_object_response(server, payload):
    respx.get(f"{BASE_URL}/api/v1/me").respond(200, json=payload)
    async with Client(server) as c:
        r = await c.call_tool("whoami", {})
    assert r.is_error
    assert "unexpected response" in r.content[0].text


@respx.mock
async def test_lifespan_closes_owned_client_only(settings, monkeypatch):
    closed = []
    real = DeskAPIClient.aclose

    async def spy(self):
        closed.append(self)
        await real(self)

    monkeypatch.setattr(DeskAPIClient, "aclose", spy)

    async with Client(create_server(settings)):
        pass
    assert len(closed) == 1

    closed.clear()
    injected = DeskAPIClient(settings)
    async with Client(create_server(settings, client=injected)):
        pass
    assert closed == []
    await injected.aclose()
