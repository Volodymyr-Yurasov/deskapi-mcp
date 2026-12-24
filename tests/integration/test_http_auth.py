"""(f) HTTP authentication and Host/Origin checks against the real server process."""

import asyncio
import time

import pytest

from .conftest import EXTERNAL_MCP_URL

pytestmark = pytest.mark.integration

ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


async def post_list(server, token=None, **headers):
    async with server.http(token) as h:
        return await h.post("/mcp", json=LIST, headers={**ACCEPT, **headers})


def assert_401(r):
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")
    assert r.json()["error"] == "invalid_token"


async def test_healthz_without_auth(http_server):
    async with http_server.http() as h:
        r = await h.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_no_bearer_is_401(http_server):
    assert_401(await post_list(http_server))


async def test_deskapi_token_as_bearer_is_401(http_server, dk):
    """No passthrough: a valid DeskAPI token is not an MCP token."""
    assert_401(await post_list(http_server, dk["manager"].token))


async def test_valid_token_works(http_server):
    r = await post_list(http_server, http_server.tokens["support"])
    assert r.status_code == 200
    assert "refund_order" in {t["name"] for t in r.json()["result"]["tools"]}


# A server started here sees registry changes on the very next request. Through a Docker
# Desktop bind mount (MCP_URL) the new file reaches the container about 0.1 s later.
PROPAGATION = 3.0 if EXTERNAL_MCP_URL else 0.0


async def status_after_change(server, token, want):
    deadline = time.monotonic() + PROPAGATION
    while True:
        r = await post_list(server, token)
        if r.status_code == want or time.monotonic() >= deadline:
            return r
        await asyncio.sleep(0.05)


async def test_revoked_token_is_401_on_the_next_request(http_server, dk):
    token_id, token = http_server.issue("revoke-me", dk["support"])
    assert (await status_after_change(http_server, token, 200)).status_code == 200
    http_server.revoke(token_id)
    assert_401(await status_after_change(http_server, token, 401))


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": "null"}, 403),
        ({"Host": "evil.example"}, 421),
        ({"Origin": "http://localhost:6274"}, 200),  # loopback origin (e.g. MCP Inspector)
    ],
)
async def test_host_and_origin_checks(http_server, headers, status):
    r = await post_list(http_server, http_server.tokens["manager"], **headers)
    assert r.status_code == status
