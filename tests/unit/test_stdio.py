"""Starts the real server as a subprocess; DeskAPI is deliberately unreachable."""

import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from .conftest import FAKE_TOKEN


def _params(env_extra: dict[str, str]) -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable, args=["-m", "deskapi_mcp"], env=env_extra)


async def test_stdio_lists_whoami_and_reports_unreachable():
    params = _params({"DESKAPI_URL": "http://127.0.0.1:1", "DESKAPI_TOKEN": FAKE_TOKEN})
    async with Client(params) as c:
        tools = (await c.list_tools()).tools
        assert "whoami" in [t.name for t in tools]
        r = await c.call_tool("whoami", {})
    assert r.is_error
    text = r.content[0].text
    assert "unreachable" in text
    assert FAKE_TOKEN not in text


@pytest.mark.parametrize("token", ["", "${DESKAPI_TOKEN}"])
async def test_stdio_bad_token_fails_at_startup(token):
    params = _params({"DESKAPI_TOKEN": token})
    with pytest.raises(Exception):  # noqa: B017 - process exits before the handshake
        async with Client(params) as c:
            await c.list_tools()
