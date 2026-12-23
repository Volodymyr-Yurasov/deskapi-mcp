import logging
import re

import httpx
import pytest
import respx
from pydantic import SecretStr

from deskapi_mcp.cli import configure_logging
from deskapi_mcp.client import DeskAPIClient, DeskAPIError, DeskAPIUnavailableError
from deskapi_mcp.errors import describe_error

from .conftest import BASE_URL, FAKE_TOKEN

REQUEST_ID_RE = re.compile(r"mcp-[0-9a-f]{32}")
ERROR_BODY = {
    "error": {
        "code": "refund_limit_exceeded",
        "message": "Support may refund at most 200.00 EUR.",
        "hint": "Ask a manager.",
        "details": {"limit_cents": 20000},
    }
}


@pytest.fixture
async def client(settings):
    async with DeskAPIClient(settings) as c:
        yield c


@respx.mock
async def test_headers_on_get(client):
    route = respx.get(f"{BASE_URL}/api/v1/me").respond(200, json={"id": 1})
    assert await client.get("/api/v1/me") == {"id": 1}
    req = route.calls.last.request
    assert req.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    assert req.headers["x-deskapi-client"] == "mcp"
    assert REQUEST_ID_RE.fullmatch(req.headers["x-request-id"])
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,128}", req.headers["x-request-id"])


@respx.mock
async def test_request_id_unique_per_request(client):
    route = respx.get(f"{BASE_URL}/x").respond(200, json={})
    await client.get("/x")
    await client.get("/x")
    ids = {c.request.headers["x-request-id"] for c in route.calls}
    assert len(ids) == 2


@respx.mock
async def test_params_json_and_extra_headers(client):
    route = respx.post(f"{BASE_URL}/api/v1/orders/1/refunds").respond(201, json={"ok": True})
    out = await client.post(
        "/api/v1/orders/1/refunds",
        params={"dry_run": "true"},
        json={"reason": "r"},
        headers={"Idempotency-Key": "k1"},
    )
    assert out == {"ok": True}
    req = route.calls.last.request
    assert req.url.params["dry_run"] == "true"
    assert req.headers["idempotency-key"] == "k1"
    assert b"reason" in req.content


@respx.mock
async def test_caller_cannot_override_auth_headers(client):
    route = respx.get(f"{BASE_URL}/x").respond(200, json={})
    await client.get("/x", headers={"Authorization": "Bearer evil", "X-DeskAPI-Client": "api"})
    req = route.calls.last.request
    assert req.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    assert req.headers["x-deskapi-client"] == "mcp"


@respx.mock
async def test_error_json_parsed(client):
    respx.get(f"{BASE_URL}/x").respond(
        403, json=ERROR_BODY, headers={"X-Request-ID": "rid-1", "Retry-After": "30"}
    )
    with pytest.raises(DeskAPIError) as exc:
        await client.get("/x")
    e = exc.value
    assert e.status == 403
    assert e.code == "refund_limit_exceeded"
    assert e.message == "Support may refund at most 200.00 EUR."
    assert e.hint == "Ask a manager."
    assert e.details == {"limit_cents": 20000}
    assert e.request_id == "rid-1"
    assert e.retry_after == 30


@respx.mock
async def test_error_without_retry_after_or_hint(client):
    body = {"error": {"code": "not_found", "message": "No such order.", "hint": None}}
    respx.get(f"{BASE_URL}/x").respond(404, json=body)
    with pytest.raises(DeskAPIError) as exc:
        await client.get("/x")
    assert exc.value.retry_after is None
    assert exc.value.hint is None
    assert exc.value.details is None
    assert exc.value.request_id is not None  # falls back to the id we sent


@respx.mock
async def test_non_json_4xx_is_deskapi_error(client):
    respx.get(f"{BASE_URL}/x").respond(404, text="<html>nope</html>")
    with pytest.raises(DeskAPIError) as exc:
        await client.get("/x")
    assert exc.value.status == 404
    assert exc.value.code == "unexpected_response"
    assert "<html>" not in str(exc.value)


@respx.mock
async def test_5xx_non_json_is_unavailable(client):
    respx.get(f"{BASE_URL}/x").respond(502, text="<html>Bad gateway</html>")
    with pytest.raises(DeskAPIUnavailableError) as exc:
        await client.get("/x")
    assert "Bad gateway" not in str(exc.value)
    assert "502" in str(exc.value)


@respx.mock
async def test_5xx_with_error_json_is_deskapi_error(client):
    body = {"error": {"code": "internal_error", "message": "Something broke.", "hint": None}}
    respx.get(f"{BASE_URL}/x").respond(500, json=body)
    with pytest.raises(DeskAPIError) as exc:
        await client.get("/x")
    assert exc.value.status == 500


@respx.mock
async def test_2xx_non_json_is_unavailable(client):
    respx.get(f"{BASE_URL}/x").respond(200, text="hello")
    with pytest.raises(DeskAPIUnavailableError):
        await client.get("/x")


@respx.mock
async def test_timeout_is_unavailable(client):
    respx.get(f"{BASE_URL}/x").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(DeskAPIUnavailableError, match="did not respond in time"):
        await client.get("/x")


@respx.mock
async def test_connect_error_is_unavailable(client):
    respx.get(f"{BASE_URL}/x").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(DeskAPIUnavailableError, match="unreachable"):
        await client.get("/x")


@respx.mock
async def test_unexpected_transport_error_is_unavailable(client):
    respx.get(f"{BASE_URL}/x").mock(side_effect=httpx.DecodingError("garbage"))
    with pytest.raises(DeskAPIUnavailableError):
        await client.get("/x")


@respx.mock
@pytest.mark.parametrize(
    "side_effect",
    [httpx.ConnectError(f"boom {FAKE_TOKEN}"), httpx.ReadTimeout(FAKE_TOKEN)],
)
async def test_token_never_in_exception_text(client, side_effect):
    respx.get(f"{BASE_URL}/x").mock(side_effect=side_effect)
    with pytest.raises(DeskAPIUnavailableError) as exc:
        await client.get("/x")
    assert FAKE_TOKEN not in str(exc.value)
    assert FAKE_TOKEN not in repr(exc.value)
    assert exc.value.__cause__ is None


@respx.mock
async def test_deskapi_error_repr_has_no_token(client):
    respx.get(f"{BASE_URL}/x").respond(
        401, json={"error": {"code": "unauthorized", "message": "m"}}
    )
    with pytest.raises(DeskAPIError) as exc:
        await client.get("/x")
    assert FAKE_TOKEN not in repr(exc.value) + str(exc.value)


@respx.mock
async def test_redirect_not_followed(client):
    respx.get(f"{BASE_URL}/x").respond(302, headers={"Location": "http://evil.test/steal"})
    target = respx.get("http://evil.test/steal").respond(200, json={})
    with pytest.raises(DeskAPIError) as exc:
        await client.get("/x")
    assert exc.value.code == "unexpected_response"
    assert not target.called


@respx.mock
@pytest.mark.parametrize(
    "headers",
    [
        {"x-request-id": "mine"},
        {"X-REQUEST-ID": "mine", "AUTHORIZATION": "Bearer evil"},
        {"authorization": "Bearer evil", "x-deskapi-client": "api"},
    ],
)
async def test_reserved_headers_case_insensitive(client, headers):
    route = respx.get(f"{BASE_URL}/x").respond(200, json={})
    await client.get("/x", headers=headers)
    req = route.calls.last.request
    assert REQUEST_ID_RE.fullmatch(req.headers["x-request-id"])
    assert req.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    assert req.headers["x-deskapi-client"] == "mcp"
    assert "evil" not in str(req.headers.multi_items())


@respx.mock
@pytest.mark.parametrize("wrap", [lambda t: t, lambda t: SecretStr(t)])
async def test_per_call_token_overrides_default(client, wrap):
    route = respx.get(f"{BASE_URL}/x").respond(200, json={})
    other = "dk_" + "Z" * 43
    await client.get("/x", token=wrap(other))
    assert route.calls.last.request.headers["authorization"] == f"Bearer {other}"
    await client.get("/x")
    assert route.calls.last.request.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    post = respx.post(f"{BASE_URL}/x").respond(200, json={})
    await client.post("/x", token=wrap(other))
    assert post.calls.last.request.headers["authorization"] == f"Bearer {other}"


@respx.mock
async def test_non_string_hint_and_message_are_coerced(client):
    body = {"error": {"code": "weird", "message": {"a": 1}, "hint": {"b": 2}, "details": None}}
    respx.get(f"{BASE_URL}/x").respond(400, json=body)
    with pytest.raises(DeskAPIError) as exc:
        await client.get("/x")
    assert exc.value.hint is None
    assert isinstance(exc.value.message, str) and exc.value.message
    assert isinstance(describe_error(exc.value), str)


@respx.mock
@pytest.mark.parametrize("status", [204, 200])
async def test_empty_success_body_returns_none(client, status):
    respx.get(f"{BASE_URL}/x").respond(status)
    assert await client.get("/x") is None


@respx.mock
async def test_logs_never_contain_query_or_token(client, caplog):
    configure_logging("DEBUG")
    caplog.set_level(logging.DEBUG)
    respx.get(f"{BASE_URL}/api/v1/orders").respond(200, json={})
    await client.get("/api/v1/orders", params={"email": "jane.doe@example.com"})
    respx.get(f"{BASE_URL}/api/v1/orders").respond(500, text="x")
    with pytest.raises(DeskAPIUnavailableError):
        await client.get("/api/v1/orders", params={"email": "jane.doe@example.com"})
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "jane.doe" not in logged
    assert FAKE_TOKEN not in logged


@respx.mock
@pytest.mark.parametrize("bad", ["", "dk_" + "a" * 43 + "\r\nX-Evil: 1", "nope", " " + FAKE_TOKEN])
async def test_bad_per_call_token_rejected_locally(client, bad):
    route = respx.get(f"{BASE_URL}/x").respond(200, json={})
    with pytest.raises(ValueError, match="invalid format") as exc:
        await client.get("/x", token=bad)
    assert bad not in str(exc.value) or bad == ""
    assert not route.called


@respx.mock
@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("x"), httpx.ConnectTimeout("x"), httpx.PoolTimeout("x")]
)
async def test_not_sent_errors_are_unreachable(client, exc):
    respx.get(f"{BASE_URL}/x").mock(side_effect=exc)
    with pytest.raises(DeskAPIUnavailableError) as info:
        await client.get("/x")
    assert info.value.reason == "unreachable"


@respx.mock
@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (httpx.ReadTimeout("x"), "timeout"),
        (httpx.WriteTimeout("x"), "timeout"),
        (httpx.ReadError("x"), "interrupted"),
        (httpx.WriteError("x"), "interrupted"),
        (httpx.RemoteProtocolError("x"), "interrupted"),
        (httpx.DecodingError("x"), "interrupted"),
    ],
)
async def test_errors_after_sending_may_have_applied(client, exc, reason):
    respx.get(f"{BASE_URL}/x").mock(side_effect=exc)
    with pytest.raises(DeskAPIUnavailableError) as info:
        await client.get("/x")
    assert info.value.reason == reason
