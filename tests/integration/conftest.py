"""Integration fixtures: a real DeskAPI, the real server (stdio and HTTP subprocesses), the
official SDK client.

Configuration (environment):
    DESKAPI_URL          DeskAPI as seen from this machine (default http://127.0.0.1:8010)
    DESKAPI_TOKENS_FILE  DeskAPI's dev tokens, {"users": [{role, token, email}]}
                         (default ../deskapi/.local/tokens.json next to this repo)
    MCP_URL              optional: test an already running HTTP server (e.g. the Docker
                         container, http://127.0.0.1:8765/mcp) instead of starting one
    MCP_TOKENS_FILE      with MCP_URL: the host path of that server's registry (the file the
                         container mounts). Tests add their own tokens there and revoke them
                         afterwards.

Every module sets `pytestmark = pytest.mark.integration`, which the default run excludes
(`addopts = -m 'not integration'`); `make test-integration` selects them. They are skipped,
with the reason, when DeskAPI is unreachable or the tokens file is missing (they fail
instead with MCP_IT_REQUIRED=1, which `make test-integration` sets). Token values are only
ever held in memory: no assertion message, id or log line here contains one.

Data: every test creates its own orders through DeskAPI's REST API (customer e-mail
`mcp-integration+<random>@example.test`) and pays them; seeded orders are never touched.
These orders, their refunds and audit rows stay in the dev database.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client import stdio
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from deskapi_mcp.auth import add_token, revoke_token

REPO = Path(__file__).resolve().parents[2]
DESKAPI_URL = os.environ.get("DESKAPI_URL", "http://127.0.0.1:8010").rstrip("/")
TOKENS_FILE = Path(
    os.environ.get("DESKAPI_TOKENS_FILE", REPO.parent / "deskapi" / ".local" / "tokens.json")
)
EXTERNAL_MCP_URL = os.environ.get("MCP_URL", "").rstrip("/")
ROLES = ("analyst", "support", "manager")
LOCAL_LIMIT = "2"  # MCP_REFUND_RATE_LIMIT for the HTTP server these tests start
TRANSPORTS = ("stdio", "http")
API = f"{DESKAPI_URL}/api/v1"


def _unavailable() -> str | None:
    if not TOKENS_FILE.is_file():
        return f"DeskAPI tokens file not found ({TOKENS_FILE.name}; set DESKAPI_TOKENS_FILE)"
    try:
        r = httpx.get(f"{DESKAPI_URL}/health", timeout=3)
    except httpx.HTTPError as exc:
        return f"DeskAPI unreachable at {DESKAPI_URL} ({type(exc).__name__}); run `make up`"
    if r.status_code != 200:
        return f"DeskAPI at {DESKAPI_URL} is not healthy (HTTP {r.status_code})"
    if EXTERNAL_MCP_URL and not os.environ.get("MCP_TOKENS_FILE"):
        return "MCP_URL is set but MCP_TOKENS_FILE (that server's registry) is not"
    return None


@pytest.fixture(scope="session", autouse=True)
def _deskapi_available() -> None:
    """Checked only when an integration test actually runs (the default unit run deselects
    them by marker and never touches the network). `make test-integration` sets
    MCP_IT_REQUIRED=1: then a missing DeskAPI is a failure, not a skip."""
    reason = _unavailable()
    if reason:
        if os.environ.get("MCP_IT_REQUIRED") == "1":
            pytest.fail(f"{reason} (MCP_IT_REQUIRED=1)", pytrace=False)
        pytest.skip(reason)


# --- DeskAPI users and REST helper ----------------------------------------------------------


@dataclass(frozen=True)
class User:
    role: str
    email: str
    token: str = ""  # never printed: excluded from repr below

    def __repr__(self) -> str:
        return f"User(role={self.role!r}, email={self.email!r})"


def _load_users() -> dict[str, list[User]]:
    data = json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
    users: dict[str, list[User]] = {r: [] for r in ROLES}
    for u in data["users"]:
        if u.get("role") in users:
            users[u["role"]].append(User(u["role"], u["email"], u["token"]))
    missing = [r for r, us in users.items() if not us]
    if missing:
        pytest.skip(f"tokens file has no user for roles {missing}")
    return users


@pytest.fixture(scope="session")
def users() -> dict[str, list[User]]:
    return _load_users()


@pytest.fixture(scope="session")
def dk(users) -> dict[str, User]:
    """The first DeskAPI user of each role."""
    return {r: us[0] for r, us in users.items()}


class Rest:
    """Direct DeskAPI REST calls (test setup and checks), as a given role."""

    def __init__(self, dk: dict[str, User]):
        self._dk = dk
        self._ids: dict[str, int] = {}

    def _user(self, who: str | User) -> User:
        return who if isinstance(who, User) else self._dk[who]

    def request(self, who: str | User, method: str, path: str, **kw: Any) -> httpx.Response:
        """`who` is a role (its first user) or a specific `User`."""
        headers = {
            "Authorization": f"Bearer {self._user(who).token}",
            **kw.pop("headers", {}),
        }
        return httpx.request(method, f"{API}{path}", headers=headers, timeout=15, **kw)

    def ok(self, who: str | User, method: str, path: str, **kw: Any) -> Any:
        r = self.request(who, method, path, **kw)
        role = self._user(who).role
        assert r.status_code < 300, f"{method} {path} as {role}: HTTP {r.status_code} {r.text}"
        return r.json() if r.content else None

    def user_id(self, who: str | User) -> int:
        email = self._user(who).email
        if email not in self._ids:
            self._ids[email] = self.ok(who, "GET", "/me")["id"]
        return self._ids[email]

    def order(self, order_id: int) -> dict[str, Any]:
        return self.ok("support", "GET", f"/orders/{order_id}")

    def audit(self, order_id: int) -> list[dict[str, Any]]:
        body = self.ok(
            "analyst",
            "GET",
            "/audit-log",
            params={"entity_type": "order", "entity_id": order_id, "limit": 100},
        )
        return body["items"]


@pytest.fixture(scope="session")
def rest(dk) -> Rest:
    return Rest(dk)


@pytest.fixture(scope="session")
def cheap_product(rest) -> dict[str, Any]:
    """The cheapest product with stock (qty 1 stays far below support's 200 EUR limit)."""
    products, cursor = [], None
    while True:
        params = {"limit": 100, **({"cursor": cursor} if cursor else {})}
        body = rest.ok("support", "GET", "/products", params=params)
        products += body["items"]
        cursor = body.get("next_cursor")
        if not cursor:
            break
    usable = [p for p in products if p.get("available", 0) > 5]
    if not usable:
        pytest.skip("no product with stock in DeskAPI")
    return min(usable, key=lambda p: p["unit_price_cents"])


def new_email() -> str:
    return f"mcp-integration+{secrets.token_hex(6)}@example.test"


@pytest.fixture
def make_order(rest, cheap_product):
    """Create (and by default pay) a fresh order as support. Returns DeskAPI's order body."""

    def make(*, pay: bool = True, quantity: int = 1, **fields: Any) -> dict[str, Any]:
        body = {
            "customer_email": new_email(),
            "customer_name": "MCP Integration",
            "items": [{"product_id": cheap_product["id"], "quantity": quantity}],
            **fields,
        }
        order = rest.ok("support", "POST", "/orders", json=body)
        if pay:
            rest.ok("support", "POST", f"/orders/{order['id']}/pay", json={})
            order = rest.order(order["id"])
        return order

    return make


# --- MCP clients ----------------------------------------------------------------------------


def _server_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DESKAPI_", "MCP_"))}
    env.pop("VIRTUAL_ENV", None)
    env.update(DESKAPI_URL=DESKAPI_URL, **extra)
    return env


@asynccontextmanager
async def stdio_client(user: User, log_path: Path) -> AsyncIterator[Client]:
    """The server's stderr (its whole log, INFO and up) goes to `log_path`, which the
    caller scans for token values afterwards."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "deskapi_mcp", "--log-level", "INFO"],
        env=_server_env(DESKAPI_TOKEN=user.token),
        cwd=str(REPO),
    )
    with log_path.open("a", encoding="utf-8") as errlog:
        async with Client(stdio.stdio_client(params, errlog=errlog)) as client:
            yield client


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HttpServer:
    """A Streamable HTTP server and its registry: one `mcp_` token per role."""

    def __init__(self, url: str, registry: Path):
        self.url = url  # .../mcp
        self.base = url.removesuffix("/mcp")
        self.registry = registry
        self.tokens: dict[str, str] = {}
        self.ids: dict[str, str] = {}
        self._issued: list[str] = []

    def issue(self, label: str, user: User) -> tuple[str, str]:
        """Add a token to the registry (unique name); revoked again at session end."""
        name = f"it-{label}-{secrets.token_hex(4)}"
        entry, token = add_token(self.registry, name, user.token)
        self._issued.append(entry.id)
        return entry.id, token

    def revoke(self, token_id: str) -> None:
        revoke_token(self.registry, token_id=token_id)
        self._issued.remove(token_id)

    def revoke_all(self) -> None:
        for token_id in list(self._issued):
            with contextlib.suppress(Exception):
                self.revoke(token_id)

    def http(self, token: str | None = None, **headers: str) -> httpx2.AsyncClient:
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return httpx2.AsyncClient(base_url=self.base, headers=headers, timeout=30)

    @asynccontextmanager
    async def client(self, token: str) -> AsyncIterator[Client]:
        async with (
            self.http(token) as http,
            Client(streamable_http_client(self.url, http_client=http)) as client,
        ):
            yield client


def _wait_healthy(base: str, proc: subprocess.Popen | None, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"deskapi-mcp exited with code {proc.returncode}")
        with contextlib.suppress(httpx.HTTPError):
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                return
        time.sleep(0.2)
    raise RuntimeError("deskapi-mcp did not become healthy")


def _wait_token_accepted(server: HttpServer, timeout: float = 5) -> None:
    """A registry written on the host reaches a container's bind mount a moment later."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {"Accept": "application/json, text/event-stream"}
    deadline = time.monotonic() + timeout
    for role, token in server.tokens.items():
        while True:
            r = httpx.post(
                server.url,
                json=body,
                headers={**headers, "Authorization": f"Bearer {token}"},
                timeout=10,
            )
            if r.status_code == 200:
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f"the {role} token was not accepted (HTTP {r.status_code})")
            time.sleep(0.1)


@pytest.fixture(scope="session")
def http_server(dk, tmp_path_factory) -> Iterator[HttpServer]:
    proc: subprocess.Popen | None = None
    log: Any = None
    work: Path | None = None
    if EXTERNAL_MCP_URL:
        server = HttpServer(EXTERNAL_MCP_URL, Path(os.environ["MCP_TOKENS_FILE"]))
    else:
        work = tmp_path_factory.mktemp("mcp-http")
        work.chmod(0o700)
        server = HttpServer(f"http://127.0.0.1:{_free_port()}/mcp", work / "mcp_tokens.json")
    try:
        # Everything that can fail or hang is inside the try: the finally always stops the
        # subprocess and revokes (local: deletes) what was issued.
        for role in ROLES:
            server.ids[role], server.tokens[role] = server.issue(role, dk[role])
        if EXTERNAL_MCP_URL:
            _wait_healthy(server.base, None)
            _wait_token_accepted(server)
        else:
            assert work is not None
            log = (work / "server.log").open("wb")
            port = server.base.rsplit(":", 1)[1]
            proc = subprocess.Popen(
                [sys.executable, "-m", "deskapi_mcp", "--transport", "http", "--port", port],
                # Tight on purpose: no DeskAPI user makes more than 2 real refunds through
                # this server per run, but together they make 3, so a limiter that stopped
                # counting per user fails the suite instead of passing.
                env=_server_env(
                    MCP_TOKENS_FILE=str(server.registry), MCP_REFUND_RATE_LIMIT=LOCAL_LIMIT
                ),
                cwd=str(REPO),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            _wait_healthy(server.base, proc)
        yield server
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)
        if log is not None:
            log.close()
        server.revoke_all()
        if work is not None:
            # The local registry held DeskAPI tokens: remove it, and the log once scanned.
            try:
                server_log = work / "server.log"
                if server_log.exists():
                    _assert_log_has_no_secrets(server_log, dk, server.tokens)
            finally:
                for leftover in work.iterdir():
                    leftover.unlink()


def _assert_log_has_no_secrets(
    path: Path, dk: dict[str, User], mcp_tokens: dict[str, str] | None = None
) -> None:
    text = path.read_text(encoding="utf-8", errors="replace")
    leaked = [u.role for u in dk.values() if u.token in text]
    leaked += [r for r, t in (mcp_tokens or {}).items() if t in text]
    assert not leaked, f"server log contains a token value (roles {leaked})"


@pytest.fixture
def mcp(dk, users, http_server, tmp_path):
    """`async with mcp(transport, role) as client`: an SDK client acting as that role. The
    stdio servers' logs are scanned for token values after the test."""
    logs: list[Path] = []

    def open_client(transport: str, role: str):
        if transport == "stdio":
            logs.append(tmp_path / f"stdio-{len(logs)}.log")
            return stdio_client(dk[role], logs[-1])
        return http_server.client(http_server.tokens[role])

    yield open_client
    every_user = {f"{u.role}-{u.email}": u for us in users.values() for u in us}
    for path in logs:
        if path.exists():
            _assert_log_has_no_secrets(path, every_user)
            path.unlink()


# --- result helpers -------------------------------------------------------------------------


def data(result) -> dict[str, Any]:
    """The structured content of a successful tool result."""
    assert not result.is_error, f"tool error: {result.content[0].text}"
    return result.structured_content


def error_text(result) -> str:
    assert result.is_error, f"expected an error, got {result.structured_content}"
    return result.content[0].text


REFUND_LIMIT_TEXT = "Refund limit reached"


def refund_limited(result) -> bool:
    return bool(result.is_error and REFUND_LIMIT_TEXT in result.content[0].text)


def skip_if_refund_limited(result, transport: str) -> None:
    """The server's per-user refund limit (MCP_REFUND_RATE_LIMIT, default 5 per 10 minutes)
    lives in memory. Only an external, long-running HTTP server (MCP_URL, e.g. the
    container) can carry it over from earlier runs, so only there, and only without
    MCP_IT_REQUIRED, is hitting it skipped. A stdio server is a fresh process per test and
    the HTTP server these tests start is fresh too: hitting the limit there is a bug (for
    instance a limiter that no longer counts per user) and fails."""
    if not refund_limited(result):
        return
    message = (
        "the server's refund rate limit was reached (MCP_REFUND_RATE_LIMIT, default 5 real "
        "refunds per DeskAPI user per 10 minutes, kept while the server runs)"
    )
    external = transport == "http" and bool(EXTERNAL_MCP_URL)
    if external and os.environ.get("MCP_IT_REQUIRED") != "1":
        pytest.skip(
            f"{message}. Wait, restart the server, or raise it "
            "(e.g. MCP_REFUND_RATE_LIMIT=50 make docker-up)."
        )
    if external:
        where = "the external HTTP server (MCP_URL)"
    elif transport == "stdio":
        where = "a fresh stdio server process"
    else:
        where = "the HTTP server started by these tests"
    pytest.fail(f"{message} on {where}: {result.content[0].text}", pytrace=False)
