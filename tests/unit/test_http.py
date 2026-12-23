"""Streamable HTTP transport (C6), in process: the SDK client over httpx2's ASGITransport
against `http_app`, DeskAPI mocked with respx (httpx). Bearer auth, Origin/Host checks,
per-user identity, no token passthrough."""

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from deskapi_mcp.auth import RegistryTokenVerifier, TokenRegistry, add_token, revoke_token
from deskapi_mcp.config import Settings
from deskapi_mcp.limits import MeCache, RefundRateLimiter
from deskapi_mcp.roles import TOOL_ROLES
from deskapi_mcp.server import create_server, http_app

from .conftest import BASE_URL
from .test_refund_tool import CONFIRM, FakeRefunds

API = f"{BASE_URL}/api/v1"
ORIGIN = "http://127.0.0.1:8765"
MCP_URL = f"{ORIGIN}/mcp"
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

# One DeskAPI user per role; fake dk_ tokens in the real format.
USERS = {
    "analyst": {"id": 21, "dk": "dk_" + "A" * 43},
    "support": {"id": 22, "dk": "dk_" + "S" * 43},
    "manager": {"id": 23, "dk": "dk_" + "M" * 43},
}
BY_DK = {u["dk"]: role for role, u in USERS.items()}


class Env:
    def __init__(self, tmp_path):
        self.path = tmp_path / "mcp_tokens.json"
        self.tokens: dict[str, str] = {}
        self.ids: dict[str, str] = {}
        for role, user in USERS.items():
            entry, token = add_token(self.path, f"{role}-user", user["dk"])
            self.tokens[role], self.ids[role] = token, entry.id
        entry, self.revoked = add_token(self.path, "gone", USERS["manager"]["dk"])
        revoke_token(self.path, token_id=entry.id)
        self.settings = Settings(
            DESKAPI_URL=BASE_URL,
            MCP_TRANSPORT="http",
            MCP_ALLOWED_ORIGINS="https://app.example.com",
        )
        self.cache = MeCache()
        self.limiter = RefundRateLimiter(limit=1)
        self.server = create_server(
            self.settings,
            transport="http",
            token_verifier=RegistryTokenVerifier(TokenRegistry(self.path)),
            me_cache=self.cache,
            refund_limiter=self.limiter,
        )
        self.app = http_app(self.server, self.settings)

    def key(self, role):
        """The /me cache key: token id + fingerprint of the mapped DeskAPI token."""
        fp = hashlib.sha256(USERS[role]["dk"].encode()).hexdigest()[:16]
        return f"mcp:{self.ids[role]}:{fp}"

    def http(self, token=None, **headers):
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url=ORIGIN, headers=headers
        )

    @asynccontextmanager
    async def client(self, token, **kw):
        async with (
            self.http(token) as http,
            Client(streamable_http_client(MCP_URL, http_client=http), **kw) as c,
        ):
            yield c


@pytest.fixture
async def env(tmp_path):
    """The app's lifespan (session manager task group) runs in one background task, so it is
    entered and exited in the same task, as anyio requires."""
    e = Env(tmp_path)
    started, stop = asyncio.Event(), asyncio.Event()

    async def run():
        async with e.app.router.lifespan_context(e.app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 5)
    yield e
    stop.set()
    await task


@pytest.fixture
def deskapi(respx_mock):
    """DeskAPI mock that answers per bearer and records every Authorization it sees."""
    seen: list[str] = []

    def me(request):
        auth = request.headers["authorization"]
        seen.append(auth)
        role = BY_DK.get(auth.removeprefix("Bearer "))
        if role is None:
            return httpx.Response(401, json={"error": {"code": "unauthorized", "message": "m"}})
        uid = USERS[role]["id"]
        return httpx.Response(
            200, json={"id": uid, "role": role, "email": f"{role}@x.test", "full_name": role}
        )

    def orders(request):
        auth = request.headers["authorization"]
        seen.append(auth)
        role = BY_DK[auth.removeprefix("Bearer ")]
        row = {
            "id": USERS[role]["id"],
            "number": f"DA-0000{USERS[role]['id']}",
            "status": "paid",
            "total_cents": 100,
            "currency": "EUR",
            "created_at": "2026-12-01T10:00:00Z",
            "customer_name": role,
            "line_count": 1,
        }
        return httpx.Response(200, json={"items": [row], "next_cursor": None})

    respx_mock.get(f"{API}/me").mock(side_effect=me)
    respx_mock.get(f"{API}/orders").mock(side_effect=orders)
    respx_mock.seen = seen
    return respx_mock


def visible(role):
    return {n for n, r in TOOL_ROLES.items() if role in r}


# --- authentication --------------------------------------------------------------------------


def bad_headers(env):
    return {
        "missing": {},
        "empty bearer": {"Authorization": "Bearer "},
        "basic": {"Authorization": "Basic dXNlcjpwYXNz"},
        "malformed": {"Authorization": "Bearer mcp_short"},
        "unknown": {"Authorization": "Bearer mcp_" + "x" * 43},
        "revoked": {"Authorization": f"Bearer {env.revoked}"},
        "dk passthrough": {"Authorization": f"Bearer {USERS['manager']['dk']}"},
        "no scheme": {"Authorization": env.tokens["manager"]},
    }


async def test_bad_bearer_is_401_with_challenge_and_no_detail(env, deskapi):
    bodies = set()
    for label, headers in bad_headers(env).items():
        async with env.http(**headers) as h:
            r = await h.post("/mcp", json=LIST, headers=ACCEPT)
        assert r.status_code == 401, label
        assert r.headers["www-authenticate"].startswith("Bearer"), label
        body = r.json()
        assert body["error"] == "invalid_token", label
        bodies.add(json.dumps(body))
    assert len(bodies) == 1  # same body whatever failed
    assert deskapi.seen == []  # nothing reached DeskAPI


async def test_sdk_client_with_bad_token_fails(env, deskapi):
    with pytest.raises(Exception):  # noqa: B017 - the SDK raises its own HTTP error type
        async with env.client("mcp_" + "x" * 43) as c:
            await c.list_tools()


@pytest.mark.parametrize("role", list(USERS))
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_valid_token_lists_tools_for_mapped_role(env, deskapi, role, mode):
    async with env.client(env.tokens[role], mode=mode) as c:
        tools = {t.name for t in (await c.list_tools()).tools}
    assert tools == visible(role)
    assert set(deskapi.seen) == {f"Bearer {USERS[role]['dk']}"}


async def test_stateless_json_response(env, deskapi):
    async with env.http(env.tokens["support"]) as h:
        r = await h.post("/mcp", json=LIST, headers=ACCEPT)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in r.headers
    assert {t["name"] for t in r.json()["result"]["tools"]} == visible("support")


async def test_analyst_refund_refused_over_http(env, deskapi):
    refunds = deskapi.post(f"{API}/orders/11/refunds").respond(500)
    async with env.client(env.tokens["analyst"]) as c:
        r = await c.call_tool("refund_order", CONFIRM)
    assert r.is_error and "role 'analyst' may not use the tool 'refund_order'" in r.content[0].text
    assert not refunds.called


async def test_revocation_applies_to_the_next_request(env, deskapi):
    async with env.http(env.tokens["support"]) as h:
        assert (await h.post("/mcp", json=LIST, headers=ACCEPT)).status_code == 200
        revoke_token(env.path, token_id=env.ids["support"])
        assert (await h.post("/mcp", json=LIST, headers=ACCEPT)).status_code == 401


async def test_healthz_needs_no_auth_and_calls_nothing(env, deskapi):
    async with env.http() as h:
        r = await h.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert deskapi.seen == []


# --- Origin / Host ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 200),  # non-browser client: no Origin
        ({"Origin": "http://localhost:6274"}, 200),  # loopback default
        ({"Origin": "https://app.example.com"}, 200),  # MCP_ALLOWED_ORIGINS
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": "null"}, 403),
        ({"Origin": "http://127.0.0.1.evil.example"}, 403),
        ({"Host": "evil.example"}, 421),  # DNS rebinding
    ],
)
async def test_origin_and_host_checks(env, deskapi, headers, status):
    async with env.http(env.tokens["manager"]) as h:
        r = await h.post("/mcp", json=LIST, headers={**ACCEPT, **headers})
    assert r.status_code == status


@pytest.mark.parametrize(
    ("headers", "status"),
    [({"Origin": "https://evil.example"}, 403), ({"Host": "evil.example"}, 421)],
)
@pytest.mark.parametrize("token", ["none", "bad", "good"])
async def test_host_origin_checked_before_auth(env, deskapi, monkeypatch, headers, status, token):
    """A bad Origin is 403 (bad Host 421) whatever the bearer, and the registry is not even
    consulted."""
    looked = []
    monkeypatch.setattr(TokenRegistry, "lookup", lambda self, t: looked.append(1) or (None, "x"))
    bearer = {"none": None, "bad": "mcp_" + "x" * 43, "good": env.tokens["manager"]}[token]
    async with env.http(bearer) as h:
        r = await h.post("/mcp", json=LIST, headers={**ACCEPT, **headers})
    assert r.status_code == status and "www-authenticate" not in r.headers
    assert looked == [] and deskapi.seen == []


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 200),
        ({"Origin": "http://localhost:6274"}, 200),
        ({"Origin": "https://evil.example"}, 403),
        ({"Host": "evil.example"}, 421),
    ],
)
async def test_healthz_checks_host_and_origin(env, deskapi, headers, status):
    async with env.http() as h:
        r = await h.get("/healthz", headers=headers)
    assert r.status_code == status


async def test_subscriptions_listen_not_served(env, deskapi):
    """On 2026-07-28 the SDK would open a listen stream; with `subscriptions=False` the
    method is not registered and the request is -32601."""
    assert "subscriptions/listen" not in env.server._lowlevel_server._request_handlers
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "subscriptions/listen",
        "params": {"_meta": meta, "notifications": {}},
    }
    headers = {**ACCEPT, "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": body["method"]}
    async with env.http(env.tokens["manager"]) as h:
        r = await h.post("/mcp", json=body, headers=headers, timeout=5)
    assert r.json()["error"]["code"] == -32601


async def test_edited_registry_entry_never_reuses_the_cached_user(env, deskapi):
    """Re-pointing a token id at another DeskAPI token changes its /me cache key."""
    async with env.client(env.tokens["support"]) as c:
        assert "refund_order" in {t.name for t in (await c.list_tools()).tools}
    data = json.loads(env.path.read_text())
    entry = next(t for t in data["tokens"] if t["id"] == env.ids["support"])
    entry["deskapi_token"] = USERS["analyst"]["dk"]
    tmp = env.path.with_name("edit.tmp")
    tmp.write_text(json.dumps(data))
    tmp.chmod(0o600)
    tmp.replace(env.path)
    async with env.client(env.tokens["support"]) as c:
        tools = {t.name for t in (await c.list_tools()).tools}
    assert tools == visible("analyst")
    assert deskapi.seen[-1] == f"Bearer {USERS['analyst']['dk']}"


async def test_deskapi_cookies_are_never_sent_back(env, respx_mock):
    sent = []

    def me(request):
        sent.append(request.headers.get("cookie"))
        return httpx.Response(
            200,
            json={"id": 22, "role": "support", "email": "s@x.test", "full_name": "S"},
            headers={"Set-Cookie": "session=abc; Path=/"},
        )

    respx_mock.get(f"{API}/me").mock(side_effect=me)
    for role in ("support", "manager"):
        async with env.client(env.tokens[role]) as c:
            await c.call_tool("whoami", {})
    assert len(sent) >= 3 and sent == [None] * len(sent)


async def test_refusal_and_write_logs_name_the_caller(env, deskapi, caplog):
    deskapi.post(f"{API}/orders/11/receipt/resend").respond(202, json={"queued": True})
    with caplog.at_level(logging.INFO, logger="deskapi_mcp.access"):
        async with env.client(env.tokens["analyst"]) as c:
            await c.call_tool("resend_receipt", {"order_id": 11})
        async with env.client(env.tokens["support"]) as c:
            await c.call_tool("resend_receipt", {"order_id": 11})
    assert (
        f"Refused tool resend_receipt for role analyst (analyst-user [{env.key('analyst')}])"
        in (caplog.text)
    )
    assert (
        f"Write tool resend_receipt by support-user [{env.key('support')}], role support: ok"
        in (caplog.text)
    )
    for secret in [*env.tokens.values(), *(u["dk"] for u in USERS.values())]:
        assert secret not in caplog.text


async def test_non_loopback_bind_keeps_host_check(tmp_path):
    """The SDK would disable DNS-rebinding protection for 0.0.0.0; we keep it."""
    from deskapi_mcp.server import transport_security

    s = Settings(MCP_TRANSPORT="http", MCP_HOST="0.0.0.0", MCP_ALLOWED_HOSTS="deskapi-mcp:8765")
    sec = transport_security(s)
    assert sec.enable_dns_rebinding_protection and sec.validate_host and sec.validate_origin
    assert "deskapi-mcp:8765" in sec.allowed_hosts and "127.0.0.1:*" in sec.allowed_hosts
    assert not any(o == "*" or o.endswith("//*") for o in sec.allowed_origins)


# --- per-user identity (the key test) --------------------------------------------------------


async def test_concurrent_users_never_mix(env, deskapi, caplog):
    fakes = {}
    seen_refunds: list[tuple[str, str]] = []

    def refunds(request):
        auth = request.headers["authorization"]
        deskapi.seen.append(auth)
        role = BY_DK[auth.removeprefix("Bearer ")]
        seen_refunds.append((role, request.headers["idempotency-key"]))
        return fakes.setdefault(role, FakeRefunds())(request)

    deskapi.post(f"{API}/orders/11/refunds").mock(side_effect=refunds)

    async def session(role):
        async with env.client(env.tokens[role]) as c:
            tools = {t.name for t in (await c.list_tools()).tools}
            who = (await c.call_tool("whoami", {})).structured_content
            rows = (await c.call_tool("search_orders", {})).structured_content["items"]
            refund = await c.call_tool("refund_order", CONFIRM)
            again = await c.call_tool("refund_order", CONFIRM)
            return tools, who, rows, refund, again

    with caplog.at_level(logging.DEBUG):
        results = dict(
            zip(
                USERS,
                await asyncio.gather(*(session(role) for role in USERS)),
                strict=True,
            )
        )

    for role, (tools, who, rows, refund, again) in results.items():
        uid = USERS[role]["id"]
        assert tools == visible(role), role
        assert (who["id"], who["role"]) == (uid, role)
        assert [r["id"] for r in rows] == [uid]
        if role == "analyst":
            assert refund.is_error and "may not use the tool" in refund.content[0].text
        else:
            # Limit 1 per DeskAPI user: each has their own bucket, so each gets one refund
            # and only their own second confirm hits the limit.
            assert not refund.is_error, refund.content[0].text
            assert again.is_error and "Refund limit reached" in again.content[0].text
            assert env.limiter.used(uid) == 1

    # DeskAPI only ever saw the mapped dk_ tokens, never an mcp_ token.
    assert deskapi.seen
    assert all(a.startswith("Bearer dk_") for a in deskapi.seen)
    assert {a.removeprefix("Bearer ") for a in deskapi.seen} == {u["dk"] for u in USERS.values()}
    # Separate /me cache entries, one per MCP token, each holding its own user. The
    # analyst's was dropped by its refusal (re-read next time).
    cached = {k: v for k, (_, v) in env.cache._entries.items()}
    assert set(cached) == {env.key(r) for r in ("support", "manager")}
    for role in ("support", "manager"):
        user = cached[env.key(role)]
        assert (user.id, user.role) == (USERS[role]["id"], role)
    # The refunds' idempotency keys differ per DeskAPI user (user id is part of the key).
    assert len({key for _, key in seen_refunds}) == 2
    # No token value in the logs.
    for secret in [*env.tokens.values(), *(u["dk"] for u in USERS.values())]:
        assert secret not in caplog.text


async def test_two_tokens_for_one_deskapi_user_share_the_rate_limit(env, deskapi):
    """The limiter is keyed by the DeskAPI user id, not the MCP token."""
    _, second = add_token(env.path, "support-laptop", USERS["support"]["dk"])
    deskapi.post(f"{API}/orders/11/refunds").mock(side_effect=FakeRefunds())
    async with env.client(env.tokens["support"]) as c:
        assert not (await c.call_tool("refund_order", CONFIRM)).is_error
    async with env.client(second) as c:
        r = await c.call_tool("refund_order", CONFIRM)
    assert r.is_error and "Refund limit reached" in r.content[0].text


async def test_deskapi_401_for_mapped_token_is_clear(env, respx_mock):
    respx_mock.get(f"{API}/me").respond(
        401, json={"error": {"code": "unauthorized", "message": "m"}}
    )
    async with env.client(env.tokens["support"]) as c:
        with pytest.raises(MCPError) as exc:
            await c.list_tools()
    assert "Could not check your DeskAPI role" in str(exc.value)
    assert env.tokens["support"] not in str(exc.value)


async def test_http_identity_without_a_verified_bearer_fails_closed():
    """No transport-level user → the request is refused, never a fallback identity."""
    from types import SimpleNamespace

    from deskapi_mcp.access import http_identity, identity_middleware

    async def call_next(ctx):
        raise AssertionError("must not run")

    mw = identity_middleware(http_identity)
    for request in (None, SimpleNamespace(scope={}), SimpleNamespace(scope={"user": "x"})):
        ctx = SimpleNamespace(request=request, request_id=1)
        with pytest.raises(MCPError, match="Authentication required"):
            await mw(ctx, call_next)


def test_create_server_transport_and_verifier_go_together(settings, tmp_path):
    with pytest.raises(ValueError):
        create_server(settings, transport="http")
    with pytest.raises(ValueError):
        create_server(settings, token_verifier=object())  # type: ignore[arg-type]


async def test_gate_refuses_websocket_and_passes_lifespan(env):
    from deskapi_mcp.server import HostOriginGate, transport_security

    inner_calls = []

    async def inner(scope, receive, send):
        inner_calls.append(scope["type"])

    gate = HostOriginGate(inner, transport_security(env.settings))
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    ws = {"type": "websocket", "path": "/mcp", "headers": [(b"host", b"127.0.0.1:8765")]}
    await gate(ws, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}] and inner_calls == []
    await gate({"type": "lifespan"}, receive, send)
    assert inner_calls == ["lifespan"]
