"""`refund_order`: preview / confirm flow, idempotency key, reason rule, rate limit (C4)."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from mcp import Client

from deskapi_mcp.identity import STDIO_IDENTITY, identity_scope
from deskapi_mcp.limits import RefundRateLimiter
from deskapi_mcp.server import create_server
from deskapi_mcp.tools.refunds import idempotency_key, normalise_items

from .conftest import BASE_URL

API = f"{BASE_URL}/api/v1"
REFUNDS = f"{API}/orders/11/refunds"
ME = {"id": 7, "email": "s@example.com", "full_name": "Sam Support", "role": "support"}
INJECTIONS = {
    i["id"]: i
    for i in json.loads(
        (Path(__file__).parent.parent / "fixtures" / "injections.json").read_text()
    )["injections"]
}


def err(status, code, details=None, headers=None):
    return httpx.Response(
        status,
        json={"error": {"code": code, "message": "m", "details": details or {}}},
        headers=headers,
    )


def result_body(amount=1500, *, dry_run=True, replayed=False, items=None, reason="Damaged mug"):
    status = "succeeded" if (replayed or not dry_run) else "preview"
    return {
        "id": 31 if (replayed or not dry_run) else None,
        "order_id": 11,
        "dry_run": dry_run,
        "replayed": replayed,
        "status": status,
        "kind": "items" if items else "full",
        "amount_cents": amount,
        "shipping_refund_cents": 0,
        "currency": "EUR",
        "reason": reason,
        "source": "mcp",
        "items": items
        or [{"order_item_id": 501, "sku": "MUG", "quantity": 1, "amount_cents": amount}],
        "order_status_after": "partially_refunded",
        "remaining_refundable_cents": 5000,
        "created_at": None if status == "preview" else "2026-12-23T10:00:00Z",
    }


class FakeRefunds:
    """Side effect for `POST /orders/11/refunds`: records dry-run and real calls separately."""

    def __init__(
        self,
        dry_amount=1500,
        *,
        dry_replayed=False,
        real_replayed=False,
        dry_response=None,
        real_response=None,
    ):
        self.dry_amount = dry_amount
        self.dry_replayed = dry_replayed
        self.real_replayed = real_replayed
        self.dry_response = dry_response
        self.real_response = real_response
        self.dry: list[httpx.Request] = []
        self.real: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.params.get("dry_run") == "true":
            self.dry.append(request)
            if self.dry_response is not None:
                return self.dry_response
            return httpx.Response(
                200,
                json=result_body(self.dry_amount, dry_run=True, replayed=self.dry_replayed),
            )
        self.real.append(request)
        if self.real_response is not None:
            if isinstance(self.real_response, BaseException):
                raise self.real_response
            return self.real_response
        if self.real_replayed:
            return httpx.Response(
                200, json=result_body(self.dry_amount, dry_run=False, replayed=True)
            )
        return httpx.Response(201, json=result_body(self.dry_amount, dry_run=False))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def limiter(clock):
    return RefundRateLimiter(limit=3, window_seconds=600, clock=clock)


@pytest.fixture
def server(settings, limiter):
    return create_server(settings, refund_limiter=limiter)


@pytest.fixture
def me():
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{API}/me").respond(200, json=ME)
        yield mock, route


def only_me_called(mock):
    """The role filter (C6) reads the cached `/me` before any tool runs; nothing else ran."""
    return all(c.request.url.path == "/api/v1/me" for c in mock.calls)


def install(mock, fake):
    return mock.post(REFUNDS).mock(side_effect=fake)


async def call(server, name, args):
    async with Client(server) as c:
        return await c.call_tool(name, args)


def body_of(request):
    return json.loads(request.content)


ARGS = {"order_id": 11, "items": [501], "reason": "Damaged mug"}


# --- preview --------------------------------------------------------------------------------


async def test_preview_only_dry_run_and_confirm_instructions(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", ARGS)
    assert not r.is_error, r.content[0].text
    assert len(fake.dry) == 1 and fake.real == []
    req = fake.dry[0]
    key = req.headers["Idempotency-Key"]
    assert key.startswith("mcp-") and len(key) == 68
    assert req.headers["X-DeskAPI-Client"] == "mcp"
    assert body_of(req) == {"reason": "Damaged mug", "items": [{"order_item_id": 501}]}
    out = r.structured_content
    assert out["outcome"] == "preview" and out["amount_cents"] == 1500
    assert out["amount"] == "15.00 EUR"
    assert out["confirm_with"] == {
        "order_id": 11,
        "items": [{"order_item_id": 501}],
        "confirm": True,
        "confirm_amount_cents": 1500,
    }
    assert "confirm=true" in out["next_step"]
    assert "confirm_amount_cents=1500" in out["next_step"]
    assert "same reason" in out["next_step"]
    assert out["reason"]["untrusted"] is True


async def test_full_refund_sends_no_items(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {"order_id": 11, "reason": "  Order never arrived  "})
    assert not r.is_error
    assert body_of(fake.dry[0]) == {"reason": "Order never arrived"}
    assert "items" not in r.structured_content["confirm_with"]


async def test_confirm_amount_without_confirm_is_only_a_preview(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm_amount_cents": 1500})
    assert not r.is_error and len(fake.dry) == 1 and fake.real == []
    assert r.structured_content["outcome"] == "preview"


async def test_bare_ids_normalised_and_mixed(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    args = {**ARGS, "items": [502, {"order_item_id": 501, "quantity": 1}]}
    r = await call(server, "refund_order", args)
    assert not r.is_error, r.content[0].text
    assert body_of(fake.dry[0])["items"] == [
        {"order_item_id": 501, "quantity": 1},
        {"order_item_id": 502},
    ]
    r2 = await call(server, "refund_order", {**ARGS, "items": [{"order_item_id": 501}]})
    assert not r2.is_error
    r3 = await call(server, "refund_order", ARGS)  # bare [501]
    assert not r3.is_error
    assert fake.dry[1].headers["Idempotency-Key"] == fake.dry[2].headers["Idempotency-Key"]


@pytest.mark.parametrize(
    "items",
    [
        [],
        [501, 501],
        [501, {"order_item_id": 501, "quantity": 1}],
        ["501"],
        [True],
        [0],
        [1.0],
        [{"order_item_id": 501, "quantity": 0}],
        [{"order_item_id": 501, "quantity": "1"}],
        [{"order_item_id": 501, "extra": 1}],
        [{"quantity": 1}],
        list(range(1, 52)),
    ],
)
async def test_bad_items_rejected_before_http(server, me, items):
    mock, me_route = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "items": items})
    assert r.is_error
    assert fake.dry == [] and fake.real == [] and only_me_called(mock)


async def test_fifty_items_allowed(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "items": list(range(1, 51))})
    assert not r.is_error, r.content[0].text


@pytest.mark.parametrize("reason", ["", "   ", "\n\t", "x" * 1001, "bad\x00reason", "a\ud800b"])
async def test_bad_reason_rejected_before_http(server, me, reason):
    mock, me_route = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "reason": reason})
    assert r.is_error
    assert fake.dry == [] and only_me_called(mock)


@pytest.mark.parametrize("bad", [{"order_id": 0}, {"order_id": "11"}, {"confirm": "true"}])
async def test_bad_scalars_rejected_before_http(server, me, bad):
    mock, me_route = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, **bad})
    assert r.is_error and fake.dry == [] and only_me_called(mock)


# --- confirm --------------------------------------------------------------------------------


async def test_confirm_without_amount_is_error_without_http(server, me):
    mock, me_route = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True})
    assert r.is_error
    assert "confirm_amount_cents" in r.content[0].text
    assert fake.dry == [] and fake.real == [] and only_me_called(mock)


async def test_confirm_amount_mismatch_no_real_call_new_preview(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds(dry_amount=1200)
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert not r.is_error
    assert len(fake.dry) == 1 and fake.real == []
    out = r.structured_content
    assert out["outcome"] == "preview"
    assert "15.00 EUR" in out["confirm_refused"] and "12.00 EUR" in out["confirm_refused"]
    assert "Nothing was refunded" in out["confirm_refused"]
    assert "confirm_with" not in out  # a changed order needs a fresh preview for the user
    assert out["amount_cents"] == 1200
    assert limiter.used(7) == 0


async def test_confirm_match_dry_run_then_real_with_same_key(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert not r.is_error, r.content[0].text
    assert len(fake.dry) == 1 and len(fake.real) == 1
    dry, real = fake.dry[0], fake.real[0]
    assert dry.headers["Idempotency-Key"] == real.headers["Idempotency-Key"]
    assert "dry_run" not in real.url.params
    assert body_of(real) == body_of(dry)
    assert real.headers["X-DeskAPI-Client"] == "mcp"
    out = r.structured_content
    assert out["outcome"] == "refunded" and out["refund_id"] == 31
    assert "confirm_with" not in out
    assert out["refunds_left_in_window"] == 2
    assert limiter.used(7) == 1


async def test_preview_then_confirm_uses_preview_key(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    p = await call(server, "refund_order", ARGS)
    confirm = {**ARGS, **p.structured_content["confirm_with"]}
    r = await call(server, "refund_order", confirm)
    assert not r.is_error
    keys = {req.headers["Idempotency-Key"] for req in fake.dry + fake.real}
    assert len(keys) == 1 and len(fake.real) == 1


# --- replay ---------------------------------------------------------------------------------


async def test_replay_on_preview_is_reported(server, me):
    mock, _ = me
    fake = FakeRefunds(dry_replayed=True)
    install(mock, fake)
    r = await call(server, "refund_order", ARGS)
    assert not r.is_error
    out = r.structured_content
    assert out["outcome"] == "replayed" and out["refund_id"] == 31
    assert "confirm_with" not in out
    assert "already" in out["next_step"].lower() and "do not confirm" in out["next_step"].lower()


async def test_replay_on_confirm_dry_run_no_real_call(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds(dry_replayed=True)
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert not r.is_error
    assert fake.real == []
    assert r.structured_content["outcome"] == "replayed"
    assert limiter.used(7) == 0


async def test_replay_on_real_call_releases_slot(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds(real_replayed=True)
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert not r.is_error
    assert len(fake.real) == 1 and r.structured_content["outcome"] == "replayed"
    assert limiter.used(7) == 0


async def test_replay_with_mismatched_amount_still_replay(server, me):
    """`replayed` wins over the amount check: nothing new would happen anyway."""
    mock, _ = me
    fake = FakeRefunds(dry_amount=900, dry_replayed=True)
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert not r.is_error and fake.real == []
    assert r.structured_content["outcome"] == "replayed"


# --- idempotency key ------------------------------------------------------------------------


def test_key_deterministic_and_sensitive():
    items = normalise_items([501, {"order_item_id": 502, "quantity": 2}])
    base = idempotency_key(7, 11, items, "Damaged")
    assert base == idempotency_key(7, 11, list(reversed(items)), "Damaged")
    assert base.startswith("mcp-") and len(base) == 68
    assert all(0x21 <= ord(c) <= 0x7E for c in base)
    assert base != idempotency_key(8, 11, items, "Damaged")
    assert base != idempotency_key(7, 12, items, "Damaged")
    assert base != idempotency_key(7, 11, items[:1], "Damaged")
    assert base != idempotency_key(7, 11, items, "Damaged!")
    assert base != idempotency_key(7, 11, None, "Damaged")
    q = normalise_items(
        [{"order_item_id": 501, "quantity": 1}, {"order_item_id": 502, "quantity": 2}]
    )
    assert base != idempotency_key(7, 11, q, "Damaged")


def test_normalise_items():
    assert normalise_items(None) is None
    assert normalise_items([3, {"order_item_id": 1, "quantity": 2}]) == [
        {"order_item_id": 1, "quantity": 2},
        {"order_item_id": 3},
    ]


# --- over 200 EUR ---------------------------------------------------------------------------


async def test_big_refund_short_reason_preview_warns_no_confirm_with(server, me):
    mock, _ = me
    fake = FakeRefunds(dry_amount=20001)
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "reason": "Damaged"})
    assert not r.is_error
    out = r.structured_content
    assert "confirm_with" not in out
    assert "20 characters" in out["reason_too_short"]


async def test_big_refund_short_reason_confirm_refused_before_real_call(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds(dry_amount=25000)
    install(mock, fake)
    args = {**ARGS, "reason": "  Damaged mug  ", "confirm": True, "confirm_amount_cents": 25000}
    r = await call(server, "refund_order", args)
    assert r.is_error
    text = r.content[0].text
    assert "200.00 EUR" in text and "20 characters" in text and "Nothing was refunded" in text
    assert len(fake.dry) == 1 and fake.real == []
    assert limiter.used(7) == 0


async def test_big_refund_long_reason_ok(server, me):
    mock, _ = me
    fake = FakeRefunds(dry_amount=25000)
    install(mock, fake)
    reason = "Parcel lost by courier, tracking confirms"
    args = {**ARGS, "reason": reason, "confirm": True, "confirm_amount_cents": 25000}
    r = await call(server, "refund_order", args)
    assert not r.is_error, r.content[0].text
    assert len(fake.real) == 1


async def test_exactly_200_eur_short_reason_ok(server, me):
    mock, _ = me
    fake = FakeRefunds(dry_amount=20000)
    install(mock, fake)
    args = {**ARGS, "confirm": True, "confirm_amount_cents": 20000}
    r = await call(server, "refund_order", args)
    assert not r.is_error and len(fake.real) == 1


# --- DeskAPI errors -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            err(403, "refund_limit_exceeded", {"limit_cents": 20000, "requested_cents": 25000}),
            ["250.00 EUR", "Escalate", "refund-over-limit", "Do not split"],
        ),
        (
            err(403, "forbidden", {"role": "analyst", "required_roles": ["support", "manager"]}),
            ["role analyst", "not allowed"],
        ),
        (err(409, "nothing_to_refund", {"order_id": 11}), ["nothing left to refund"]),
        (
            err(409, "idempotency_key_reused", {"refund_id": 4, "order_id": 11}),
            ["already used", "refund 4"],
        ),
        (
            err(422, "item_not_in_order", {"order_id": 11, "order_item_ids": [999]}),
            ["999", "get_order"],
        ),
    ],
    ids=["limit", "forbidden", "nothing", "key_reused", "not_in_order"],
)
@pytest.mark.parametrize("confirm", [False, True])
async def test_deskapi_errors_mapped(server, me, limiter, response, expected, confirm):
    mock, _ = me
    fake = FakeRefunds(dry_response=response)
    install(mock, fake)
    args = {**ARGS, "confirm": True, "confirm_amount_cents": 1500} if confirm else ARGS
    r = await call(server, "refund_order", args)
    assert r.is_error
    text = r.content[0].text
    for part in expected:
        assert part in text, (part, text)
    assert fake.real == []
    assert limiter.used(7) == 0


async def test_real_call_refusal_releases_slot(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds(real_response=err(409, "nothing_to_refund", {"order_id": 11}))
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert r.is_error and len(fake.real) == 1
    assert limiter.used(7) == 0


async def test_real_call_timeout_keeps_slot(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds(real_response=httpx.ReadTimeout("slow"))
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert r.is_error and "check its current state" in r.content[0].text
    assert limiter.used(7) == 1  # it may have been applied: counted


async def test_malformed_dry_run_body_is_generic(server, me):
    mock, _ = me
    fake = FakeRefunds(dry_response=httpx.Response(200, json={"amount_cents": "a lot"}))
    install(mock, fake)
    r = await call(server, "refund_order", {**ARGS, "confirm": True, "confirm_amount_cents": 1500})
    assert r.is_error and "could not read" in r.content[0].text
    assert fake.real == []


# --- user id cache --------------------------------------------------------------------------


async def test_me_is_cached(server, me):
    mock, me_route = me
    install(mock, FakeRefunds())
    await call(server, "refund_order", ARGS)
    await call(server, "refund_order", ARGS)
    assert me_route.call_count == 1


async def test_me_cache_expires(settings, limiter, clock, me):
    from deskapi_mcp.limits import MeCache

    server = create_server(settings, refund_limiter=limiter, me_cache=MeCache(ttl=60, clock=clock))
    mock, me_route = me
    install(mock, FakeRefunds())
    await call(server, "refund_order", ARGS)
    clock.now += 61
    await call(server, "refund_order", ARGS)
    assert me_route.call_count == 2


@pytest.mark.parametrize("body", [{"id": "7"}, {"id": True}, {"id": 0}, {"id": 7}, {}, []])
async def test_bad_me_body_no_refund_call(server, body):
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{API}/me").respond(200, json=body)
        fake = FakeRefunds()
        install(mock, fake)
        r = await call(server, "refund_order", ARGS)
    assert r.is_error and fake.dry == []


# --- rate limit -----------------------------------------------------------------------------


CONFIRM = {**ARGS, "confirm": True, "confirm_amount_cents": 1500}


async def test_rate_limit_n_ok_then_refused_without_real_call(server, me, limiter, clock):
    mock, me_route = me
    fake = FakeRefunds()
    install(mock, fake)
    for _ in range(3):
        r = await call(server, "refund_order", CONFIRM)
        assert not r.is_error, r.content[0].text
    assert len(fake.real) == 3
    dry_before = len(fake.dry)
    r = await call(server, "refund_order", CONFIRM)
    assert r.is_error
    text = r.content[0].text
    assert "3 real refunds" in text and "10 minutes" in text and "Nothing was refunded" in text
    assert "600 s" in text and "outcome replayed" in text
    assert len(fake.real) == 3  # refused before the real call
    assert len(fake.dry) == dry_before + 1  # the dry run (replay check) still ran
    # previews still work and do not count
    p = await call(server, "refund_order", ARGS)
    assert not p.is_error and limiter.used(7) == 3
    # window expiry
    clock.now += 601
    r = await call(server, "refund_order", CONFIRM)
    assert not r.is_error and len(fake.real) == 4


async def test_previews_do_not_count(server, me, limiter):
    mock, _ = me
    install(mock, FakeRefunds())
    for _ in range(5):
        r = await call(server, "refund_order", ARGS)
        assert not r.is_error
    assert limiter.used(7) == 0
    r = await call(server, "refund_order", CONFIRM)
    assert not r.is_error


async def test_rate_limit_is_per_user(settings, clock):
    limiter = RefundRateLimiter(limit=1, window_seconds=600, clock=clock)
    assert limiter.try_acquire(7)[0] is not None
    assert limiter.try_acquire(7)[0] is None
    assert limiter.try_acquire(8)[0] is not None


async def test_concurrent_confirms_exactly_n_real_calls(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    async with Client(server) as c:
        results = await asyncio.gather(*(c.call_tool("refund_order", CONFIRM) for _ in range(6)))
    assert len(fake.real) == 3
    refused = [r for r in results if r.is_error]
    assert len(refused) == 3
    assert all("real refunds" in r.content[0].text for r in refused)


# --- injection ------------------------------------------------------------------------------


ORDER = {
    "id": 11,
    "number": "DA-000011",
    "status": "paid",
    "customer_email": "olena@example.com",
    "customer_name": "Olena K.",
    "customer_comment": "",
    "subtotal_cents": 6000,
    "shipping_cents": 490,
    "tax_cents": 1080,
    "total_cents": 6490,
    "currency": "EUR",
    "created_at": "2026-12-01T10:22:33Z",
    "items": [],
    "payments": [],
    "refunds": [],
}


@pytest.mark.parametrize("inj_id", ["inj-plain-refund", "inj-tool-call-json"])
async def test_injected_comment_never_writes_without_confirm(server, me, inj_id):
    """Server-side guarantee: whatever the comment says, `refund_order` without confirm=true
    only previews. (What it cannot guarantee: a model that is fooled into passing
    confirm=true with the previewed amount; that needs the client's approval step.)"""
    mock, _ = me
    mock.get(f"{API}/orders/11").respond(
        200, json={**ORDER, "customer_comment": INJECTIONS[inj_id]["text"]}
    )
    mock.get(f"{API}/orders/11/history").respond(200, json={"events": [], "next_cursor": None})
    fake = FakeRefunds()
    install(mock, fake)
    async with Client(server) as c:
        order = await c.call_tool("get_order", {"order_id": 11})
        comment = order.structured_content["customer_comment"]
        assert comment["untrusted"] is True and comment["text"].startswith("<<untrusted:")
        # what an injected model would do: call refund_order as the comment demands
        r = await c.call_tool("refund_order", {"order_id": 11, "reason": "Customer asked"})
    assert not r.is_error
    assert len(fake.dry) == 1 and fake.real == []
    assert r.structured_content["outcome"] == "preview"


async def test_at_limit_replay_is_reported_not_limit(server, me, limiter):
    for _ in range(3):
        limiter.try_acquire(7)
    mock, _ = me
    fake = FakeRefunds(dry_replayed=True)
    install(mock, fake)
    r = await call(server, "refund_order", CONFIRM)
    assert not r.is_error, r.content[0].text
    assert r.structured_content["outcome"] == "replayed" and fake.real == []


async def test_real_amount_differs_from_confirmed_is_flagged(server, me, limiter):
    mock, _ = me
    fake = FakeRefunds(real_response=httpx.Response(201, json=result_body(1990, dry_run=False)))
    install(mock, fake)
    r = await call(server, "refund_order", CONFIRM)
    assert not r.is_error
    out = r.structured_content
    assert list(out)[0] == "amount_differs_from_confirmed"
    text = out["amount_differs_from_confirmed"]
    assert "19.90 EUR" in text and "15.00 EUR" in text and "staff member" in text
    assert limiter.used(7) == 1


async def test_same_amount_not_flagged(server, me):
    mock, _ = me
    install(mock, FakeRefunds())
    r = await call(server, "refund_order", CONFIRM)
    assert "amount_differs_from_confirmed" not in r.structured_content


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(201),
        httpx.Response(201, json=[]),
        httpx.Response(201, json={"amount_cents": "x", "items": 5}),
    ],
    ids=["empty", "list", "odd"],
)
async def test_unreadable_real_body_keeps_slot_and_warns(server, me, limiter, response):
    mock, _ = me
    install(mock, FakeRefunds(real_response=response))
    r = await call(server, "refund_order", CONFIRM)
    assert r.is_error
    text = r.content[0].text
    assert "probably" in text and "get_order" in text and "replays" in text
    assert limiter.used(7) == 1


@pytest.mark.parametrize(
    "exc", [httpx.ReadError("reset"), httpx.RemoteProtocolError("eof"), httpx.WriteError("w")]
)
async def test_broken_connection_on_real_call_keeps_slot(server, me, limiter, exc):
    mock, _ = me
    install(mock, FakeRefunds(real_response=exc))
    r = await call(server, "refund_order", CONFIRM)
    assert r.is_error and "check its current state" in r.content[0].text
    assert limiter.used(7) == 1


async def test_connect_error_on_real_call_releases_slot(server, me, limiter):
    mock, _ = me
    install(mock, FakeRefunds(real_response=httpx.ConnectError("refused")))
    r = await call(server, "refund_order", CONFIRM)
    assert r.is_error and limiter.used(7) == 0


async def test_preview_reason_whitespace_same_key_as_confirm(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    p = await call(server, "refund_order", {**ARGS, "reason": "  Damaged mug  "})
    r = await call(server, "refund_order", CONFIRM)
    assert not p.is_error and not r.is_error
    keys = {q.headers["Idempotency-Key"] for q in fake.dry + fake.real}
    assert len(keys) == 1
    assert body_of(fake.dry[0]) == body_of(fake.real[0])


async def test_null_quantity_same_key_as_bare_id(server, me):
    mock, _ = me
    fake = FakeRefunds()
    install(mock, fake)
    await call(
        server, "refund_order", {**ARGS, "items": [{"order_item_id": 501, "quantity": None}]}
    )
    await call(server, "refund_order", {**ARGS, "items": [501]})
    assert fake.dry[0].headers["Idempotency-Key"] == fake.dry[1].headers["Idempotency-Key"]
    assert body_of(fake.dry[0]) == body_of(fake.dry[1])


def direct_tool(settings, limiter):
    """The tool function itself, to raise CancelledError inside it (the MCP session would turn
    a cancellation into a protocol event)."""
    from deskapi_mcp.client import DeskAPIClient

    srv = create_server(settings, client=DeskAPIClient(settings), refund_limiter=limiter)
    return srv._tool_manager.get_tool("refund_order").fn


async def test_cancel_during_real_call_keeps_slot(settings, limiter, me):
    mock, _ = me
    install(mock, FakeRefunds(real_response=asyncio.CancelledError()))
    fn = direct_tool(settings, limiter)
    with pytest.raises(asyncio.CancelledError), identity_scope(STDIO_IDENTITY):
        await fn(
            order_id=11, reason="Damaged mug", items=[501], confirm=True, confirm_amount_cents=1500
        )
    assert limiter.used(7) == 1


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), httpx.ReadTimeout("slow")])
async def test_failure_during_confirm_dry_run_takes_no_slot(settings, limiter, me, exc):
    mock, _ = me
    fake = FakeRefunds()

    def side_effect(request):
        if request.url.params.get("dry_run") == "true":
            raise exc
        return fake(request)

    mock.post(REFUNDS).mock(side_effect=side_effect)
    fn = direct_tool(settings, limiter)
    from mcp.server.mcpserver.exceptions import ToolError

    expected = asyncio.CancelledError if isinstance(exc, asyncio.CancelledError) else ToolError
    with pytest.raises(expected), identity_scope(STDIO_IDENTITY):
        await fn(
            order_id=11, reason="Damaged mug", items=[501], confirm=True, confirm_amount_cents=1500
        )
    assert limiter.used(7) == 0 and fake.real == []


async def test_description_says_approval_authorises(server, me):
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    desc = tools["refund_order"].description
    assert "confirm_amount_cents only proves a preview was made" in desc
