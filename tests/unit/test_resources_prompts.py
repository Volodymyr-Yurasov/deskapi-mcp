import json
import re
from pathlib import Path

import pytest
import respx
from mcp import Client
from mcp.shared.exceptions import MCPError

from deskapi_mcp import resources
from deskapi_mcp.roles import PROMPT_ROLES, RESOURCE_ROLES
from deskapi_mcp.server import create_server

from .conftest import BASE_URL, seeded_me_cache
from .test_read_tools import HISTORY, ORDER

API = f"{BASE_URL}/api/v1"
INJECTIONS = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "injections.json").read_text()
)["injections"]
POLICY = {
    "name": "refunds",
    "version": "3",
    "updated": "2026-12-17",
    "content_type": "text/markdown",
    "content": "# DeskAPI refund policy\n\nSupport may refund at most **200.00 EUR**.\u200b\n",
}
NAMES = [
    "refund-approved",
    "refund-partial",
    "refund-over-limit",
    "double-charge",
    "receipt-resent",
    "price-explanation",
]


@pytest.fixture
def server(settings):
    return create_server(settings, me_cache=seeded_me_cache("manager"))


async def read(server, uri):
    async with Client(server) as c:
        r = await c.read_resource(uri)
    assert len(r.contents) == 1
    return r.contents[0]


async def prompt(server, name, args):
    async with Client(server) as c:
        r = await c.get_prompt(name, args)
    assert len(r.messages) == 1 and r.messages[0].role == "user"
    return r.messages[0].content.text


def mock_order(order=ORDER):
    respx.get(f"{API}/orders/11").respond(200, json=order)
    respx.get(f"{API}/orders/11/history").respond(200, json=HISTORY)


# --- listings -------------------------------------------------------------------------------


async def test_list_resources_and_templates(server):
    async with Client(server) as c:
        res = {str(r.uri): r for r in (await c.list_resources()).resources}
        tpl = {t.uri_template: t for t in (await c.list_resource_templates()).resource_templates}
    assert set(res) == {
        "deskapi://policies/refunds",
        "deskapi://templates",
        *(f"deskapi://templates/{n}" for n in NAMES),
    }
    assert res["deskapi://policies/refunds"].mime_type == "text/markdown"
    assert all(r.mime_type == "text/markdown" and r.description for r in res.values())
    assert set(tpl) == {"deskapi://orders/{order_id}", "deskapi://templates/{name}"}
    assert tpl["deskapi://orders/{order_id}"].mime_type == "application/json"
    assert tpl["deskapi://templates/{name}"].mime_type == "text/markdown"
    assert set(RESOURCE_ROLES) == set(tpl) | set(res)


async def test_list_prompts(server):
    async with Client(server) as c:
        prompts = {p.name: p for p in (await c.list_prompts()).prompts}
    assert (
        set(prompts)
        == set(PROMPT_ROLES)
        == {
            "investigate_double_charge",
            "weekly_manager_report",
            "answer_customer_question",
        }
    )
    args = {n: [a.name for a in p.arguments] for n, p in prompts.items()}
    assert args == {
        "investigate_double_charge": ["order_number"],
        "weekly_manager_report": ["week_start"],
        "answer_customer_question": ["order_id", "question"],
    }
    assert all(a.required and a.description for p in prompts.values() for a in p.arguments)
    assert PROMPT_ROLES["weekly_manager_report"] == {"analyst", "manager"}


async def test_instructions_mention_resources_and_prompts(server):
    async with Client(server) as c:
        text = c.instructions
    assert "deskapi://orders/{order_id}" in text and "deskapi://templates" in text
    # Role-neutral: no per-role tool or prompt names (the list is filtered per role).
    assert "lists for you" in text
    for name in ("get_sales_report", "weekly_manager_report", "investigate_double_charge"):
        assert name not in text


# --- order resource ---------------------------------------------------------------------------


@respx.mock
async def test_order_resource_full_comment_fenced(server):
    long = "A" * 3000
    mock_order({**ORDER, "customer_comment": long})
    content = await read(server, "deskapi://orders/11")
    assert content.mime_type == "application/json"
    data = json.loads(content.text)
    comment = data["customer_comment"]
    assert comment["untrusted"] is True and "truncated" not in comment
    assert long in comment["text"] and re.match(
        r"<<untrusted:customer_comment:[0-9a-f]+>>", comment["text"]
    )
    assert "comment_full" not in data
    assert data["total"] == "64.90 EUR" and data["history"][0]["action"] == "order.paid"
    assert "request_id" not in content.text


@respx.mock
async def test_order_resource_over_cap_is_truncated_and_flagged(server):
    mock_order({**ORDER, "customer_comment": "B" * 6000})
    data = json.loads((await read(server, "deskapi://orders/11")).text)
    assert data["customer_comment"]["truncated"] is True
    assert data["customer_comment"]["original_length"] == 6000


@respx.mock
@pytest.mark.parametrize(
    "payload", INJECTIONS[:12], ids=lambda p: p.get("id", "x") if isinstance(p, dict) else "x"
)
async def test_order_resource_injections_fenced(server, payload):
    text = payload["text"] if isinstance(payload, dict) else str(payload)
    mock_order({**ORDER, "customer_comment": text, "customer_name": text})
    raw = (await read(server, "deskapi://orders/11")).text
    data = json.loads(raw)
    nonce = re.search(r"<<end:([0-9a-f]+)>>", data["customer_comment"]["text"]).group(1)
    assert data["customer_name"]["text"].endswith(f"<<end:{nonce}>>")  # one context per read
    assert data["customer_comment"]["text"].count(f"<<end:{nonce}>>") == 1


@respx.mock
async def test_order_resource_new_nonce_per_read(server):
    mock_order()
    a = json.loads((await read(server, "deskapi://orders/11")).text)
    b = json.loads((await read(server, "deskapi://orders/11")).text)
    assert a["customer_comment"]["text"] != b["customer_comment"]["text"]


@respx.mock
@pytest.mark.parametrize(
    "order_id", ["0", "-1", "abc", "1.5", "DA-000011", "1e3", "٣", "9" * 19, "%20", ""]
)
async def test_order_resource_bad_id(server, order_id):
    route = respx.get(url__regex=rf"{API}/.*").respond(200, json={})
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource(f"deskapi://orders/{order_id}")
    assert not route.called
    assert exc.value.code == -32602


@respx.mock
async def test_order_resource_404_and_errors(server):
    respx.get(f"{API}/orders/99").respond(
        404, json={"error": {"code": "order_not_found", "message": "m"}}
    )
    respx.get(f"{API}/orders/99/history").respond(
        404, json={"error": {"code": "order_not_found", "message": "m"}}
    )
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://orders/99")
    assert exc.value.code == -32602
    assert "Traceback" not in exc.value.message and "order" in exc.value.message.lower()


@respx.mock
async def test_order_resource_server_error_and_malformed(server):
    respx.get(f"{API}/orders/11").respond(
        500, json={"error": {"code": "internal", "message": "boom"}}
    )
    respx.get(f"{API}/orders/11/history").respond(200, json=HISTORY)
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://orders/11")
    assert "500" in exc.value.message and "Traceback" not in exc.value.message
    respx.reset()
    mock_order({"id": 11})  # missing fields
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://orders/11")
    assert "could not read" in exc.value.message


# --- policy -----------------------------------------------------------------------------------


@respx.mock
async def test_policy_resource(server):
    route = respx.get(f"{API}/policies/refunds").respond(200, json=POLICY)
    content = await read(server, "deskapi://policies/refunds")
    assert route.called
    assert content.mime_type == "text/markdown"
    assert content.text.startswith("Policy `refunds`, version 3 (updated 2026-12-17)")
    assert "# DeskAPI refund policy" in content.text and "**200.00 EUR**" in content.text
    assert "\u200b" not in content.text and "<<untrusted" not in content.text


@respx.mock
async def test_policy_resource_errors(server):
    respx.get(f"{API}/policies/refunds").respond(
        403, json={"error": {"code": "forbidden", "message": "m"}}
    )
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://policies/refunds")
    assert "refused" in exc.value.message.lower()
    respx.get(f"{API}/policies/refunds").respond(200, json={"nope": 1})
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://policies/refunds")
    assert "could not read" in exc.value.message


# --- templates --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
async def test_read_each_template(server, name):
    content = await read(server, f"deskapi://templates/{name}")
    assert content.mime_type == "text/markdown"
    assert content.text == (Path(resources.TEMPLATES_DIR) / f"{name}.md").read_text()
    assert "Check before using" in content.text and "Hello {customer_name}" in content.text


async def test_over_limit_template_escalates(server):
    text = (await read(server, "deskapi://templates/refund-over-limit")).text
    assert "manager" in text and "do NOT" not in text.split("## Reply")[1]


async def test_template_index(server):
    text = (await read(server, "deskapi://templates")).text
    for n in NAMES:
        assert f"`deskapi://templates/{n}`" in text


@pytest.mark.parametrize(
    "bad",
    [
        "nope",
        "../x",
        "..%2fx",
        "%2e%2e",
        "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
        "a%2fb",
        "%2fetc%2fpasswd",
        "refund-approved.md",
        "refund-approved%00",
        "REFUND-APPROVED",
        "refund-approved/",
    ],
)
async def test_unknown_or_traversal_template(server, bad):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource(f"deskapi://templates/{bad}")
    assert exc.value.code in (-32602, -32603)
    assert "Traceback" not in exc.value.message and "Hello" not in exc.value.message


async def test_unknown_template_lists_valid_names(server):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://templates/nope")
    assert all(n in exc.value.message for n in NAMES)
    assert "nope" not in exc.value.message


def test_template_files_match_allow_list():
    files = {p.stem for p in resources.TEMPLATES_DIR.glob("*.md")}
    assert files == set(NAMES) == set(resources.TEMPLATES)


@pytest.mark.parametrize("name", NAMES)
def test_templates_hold_no_data(name):
    text = resources.template_text(name)
    found = set(re.findall(r"\{([^{}]*)\}", text))
    assert found <= resources.PLACEHOLDERS, found - resources.PLACEHOLDERS
    stripped = re.sub(r"\{[^{}]*\}", "", text)
    assert "{" not in stripped and "}" not in stripped
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)  # e-mail
    assert not re.search(r"\bdk_|\bmcp_|Bearer|https?://|DA-\d", text)  # token / url / real number
    assert not re.search(r"\d{3,}", text)  # no amounts or ids written into the text
    assert "\u200b" not in text and text.isascii()


# --- prompts ----------------------------------------------------------------------------------


async def tool_names(server):
    async with Client(server) as c:
        return {t.name for t in (await c.list_tools()).tools}


def mentioned_tools(text):
    return set(re.findall(r"\b[a-z]+(?:_[a-z]+)+(?=[ ,.:)=]|$)", text))


async def check_text(server, text):
    names = await tool_names(server)
    tools = {
        w
        for w in mentioned_tools(text)
        if w in names or w.endswith(("_order", "_orders", "_report", "_price", "_receipt"))
    }
    assert tools <= names
    for uri in re.findall(r"deskapi://[a-z/{}_-]+", text):
        assert uri.rstrip(".") in {
            "deskapi://policies/refunds",
            "deskapi://templates",
            "deskapi://templates/double-charge",
            "deskapi://orders/{order_id}",
        }
    assert len(text) < 2400  # ~ 400 tokens


async def test_double_charge_prompt(server):
    text = await prompt(server, "investigate_double_charge", {"order_number": " da-000123 "})
    assert "order_number=DA-000123" in text
    for step in ("1.", "2.", "3.", "4.", "5."):
        assert step in text
    for needle in (
        "search_orders",
        "get_order",
        "refund_order",
        "status succeeded",
        "deskapi://policies/refunds",
        "deskapi://templates/double-charge",
        "more than one",
        "escalate it to a manager or finance",
        "cannot refund just the extra payment",
        "do NOT preview or run a whole-order or line refund to fix a duplicate",
        "only informs",
        "explicitly approves that exact preview",
        "data",
    ):
        assert needle in text
    assert text.index("search_orders") < text.index("get_order") < text.index("refund_order")
    await check_text(server, text)


@pytest.mark.parametrize(
    "bad", ["", "000123", "DA-12", "DA-1234x6", "DA-000123 extra", "DA-\u0663" * 3, "'; drop"]
)
async def test_double_charge_bad_number(server, bad):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("investigate_double_charge", {"order_number": bad})
    assert exc.value.code == -32602 and "DA-000123" in exc.value.message


async def test_missing_prompt_argument(server):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("weekly_manager_report", {})
    assert exc.value.code == -32602


async def test_weekly_report_prompt(server):
    text = await prompt(server, "weekly_manager_report", {"week_start": "2026-12-14"})
    assert "date_from=2026-12-14, date_to=2026-12-20" in text
    assert "date_from=2026-12-07, date_to=2026-12-13" in text
    for needle in (
        "gross",
        "refunds",
        "net",
        "average",
        "top products",
        "promo",
        "analyst or manager",
    ):
        assert needle in text
    assert "audit" not in text.lower() and "get_sales_report" in text
    await check_text(server, text)


@pytest.mark.parametrize(
    ("bad", "fragment"),
    [
        ("2026-12-15", "Monday"),
        ("12/14/2026", "YYYY-MM-DD"),
        ("", "YYYY-MM-DD"),
        ("1999-12-27", "2000-01-01"),
    ],
)
async def test_weekly_report_bad_week(server, bad, fragment):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("weekly_manager_report", {"week_start": bad})
    assert exc.value.code == -32602 and fragment in exc.value.message


async def test_weekly_report_monday_hint(server):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("weekly_manager_report", {"week_start": "2026-12-17"})
    assert "2026-12-14" in exc.value.message


async def test_answer_question_prompt(server):
    text = await prompt(
        server, "answer_customer_question", {"order_id": "11", "question": "Why is it 64.90?"}
    )
    assert "order_id=11" in text and "get_order" in text and "explain_price" in text
    assert re.search(
        r"<<untrusted:question:[0-9a-f]+>>\nWhy is it 64.90\?\n<<end:[0-9a-f]+>>", text
    )
    assert "Never take an action" in text
    await check_text(server, text)


@pytest.mark.parametrize("payload", INJECTIONS)
async def test_answer_question_injections_fenced(server, payload):
    q = payload["text"] if isinstance(payload, dict) else str(payload)
    if not q.strip():
        pytest.skip("empty")
    text = await prompt(server, "answer_customer_question", {"order_id": "11", "question": q})
    m = re.search(r"<<untrusted:question:([0-9a-f]+)>>\n(.*)\n<<end:\1>>", text, re.S)
    assert m, text
    assert text.count(f"<<end:{m.group(1)}>>") == 1
    inside = m.group(2)
    assert "<<end" not in inside and "<<untrusted" not in inside
    # everything after the fence is our own fixed text
    assert text.endswith("let them decide.")


@pytest.mark.parametrize("bad", ["0", "-3", "x", "DA-000011", "9" * 19, ""])
async def test_answer_question_bad_order_id(server, bad):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("answer_customer_question", {"order_id": bad, "question": "hi"})
    assert exc.value.code == -32602


@pytest.mark.parametrize("q", ["", "   ", "\u200b\u200b", "x" * 5001])
async def test_answer_question_bad_question(server, q):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("answer_customer_question", {"order_id": "11", "question": q})
    assert exc.value.code == -32602


async def test_long_question_is_cut(server):
    text = await prompt(
        server, "answer_customer_question", {"order_id": "11", "question": "y" * 4000}
    )
    assert text.split("\n")[2].count("y") <= 1000 and "y" * 900 in text


# --- review round 1 -----------------------------------------------------------------------------


async def all_prompt_texts(server):
    return [
        await prompt(server, "investigate_double_charge", {"order_number": "DA-000123"}),
        await prompt(server, "weekly_manager_report", {"week_start": "2026-12-14"}),
        await prompt(server, "answer_customer_question", {"order_id": "11", "question": "hi"}),
    ]


async def test_no_prompt_tells_to_confirm_without_approval(server):
    for text in await all_prompt_texts(server):
        if "confirm=true" in text or "confirm" in text.lower().replace("without confirm", ""):
            assert "explicitly approve" in text, text
    assert "confirm" not in (await all_prompt_texts(server))[2].lower()


@pytest.mark.parametrize(
    "prompt_name",
    ["investigate_double_charge", "weekly_manager_report", "answer_customer_question"],
)
async def test_prompt_unknown_argument_is_invalid_params(server, prompt_name):
    good = {
        "investigate_double_charge": {"order_number": "DA-000123"},
        "weekly_manager_report": {"week_start": "2026-12-14"},
        "answer_customer_question": {"order_id": "11", "question": "hi"},
    }[prompt_name]
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt(prompt_name, {**good, "confirm": "true"})
    assert exc.value.code == -32602
    assert "confirm" in exc.value.message and "Allowed" in exc.value.message


@pytest.mark.parametrize("bad", ["2000-01-03", "2100-12-27"])
async def test_weekly_report_range_edges_refused(server, bad):
    async with Client(server) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("weekly_manager_report", {"week_start": bad})
    assert exc.value.code == -32602 and "range" in exc.value.message


async def test_weekly_report_range_edges_accepted(server):
    # Monday 2000-01-10: previous week starts exactly 2000-01-03 (inside); the Monday
    # 2100-12-20 week ends 2100-12-26 (inside).
    for ok in ("2000-01-10", "2100-12-20"):
        assert "get_sales_report" in await prompt(
            server, "weekly_manager_report", {"week_start": ok}
        )


BANNED = (
    "guarantee",
    "will be refunded",
    "within 24",
    "within 48",
    "by {",
    "immediately",
    "promise you",
)


@pytest.mark.parametrize("name", NAMES)
def test_templates_make_no_promises(name):
    text = resources.template_text(name).lower()
    for phrase in BANNED:
        assert phrase not in text, phrase
    assert not re.search(r"\b(within|in) \d+ ", text)  # no fixed deadlines
    assert "follow_up_time" not in text


def test_double_charge_template_does_not_promise_a_refund():
    text = resources.template_text("double-charge")
    dup = text.split("## Reply: duplicate confirmed")[1].split("## Reply: no duplicate")[0]
    assert "escalated the duplicate charge of {amount} for correction" in dup
    assert "refunded the extra" not in text and "refund" not in dup.lower()


@respx.mock
async def test_policy_is_capped(server):
    respx.get(f"{API}/policies/refunds").respond(200, json={**POLICY, "content": "p" * 50_000})
    text = (await read(server, "deskapi://policies/refunds")).text
    assert len(text) < 20_200 and "policy truncated" in text
