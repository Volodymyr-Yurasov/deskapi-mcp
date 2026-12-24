"""Measure response sizes: what deskapi-mcp returns vs the raw DeskAPI JSON for the same data.

Run by hand against a running, seeded DeskAPI. Dev only: it WRITES to the DeskAPI database,
all on its own synthetic orders: 3 orders (A, B, C), 3 refunds (a partial REST refund on A,
an MCP-confirmed refund of one line of B, a REST refund of B's other line) and 2 receipt
resends (MCP on A, REST on C). The promo code is only previewed, never created:

    uv run python scripts/measure_tokens.py              # writes docs/response-sizes.json
    uv run python scripts/measure_tokens.py --markdown   # also prints the table

Config: DESKAPI_URL (default http://127.0.0.1:8010), DESKAPI_TOKENS_FILE (DeskAPI's dev
tokens, default ../deskapi/.local/tokens.json). Tokens are read in memory only; the output
holds sizes, labels and synthetic order ids, never a token or a customer value.

Tokens are counted locally with tiktoken (`o200k_base` and `cl100k_base`, dev dependency).
These are OpenAI tokenizers, used as an ESTIMATE of Claude tokens: Claude's tokenizer is
different and its counts for the same text differ. The ratios (ours / raw) are the robust
part. No paid service is called.

The MCP side uses the official SDK client over stdio (`python -m deskapi_mcp`), one server
process per DeskAPI role, exactly as Claude Code would start it. "Ours" is the text block of
a tool result (the compact JSON the model reads; `structuredContent` carries the same
object), the text of a resource, or the text of a prompt's messages. "Raw" is DeskAPI's
response body as received (FastAPI's compact JSON), summed over the calls the tool makes.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import tiktoken
from mcp import Client
from mcp.client import stdio
from mcp.client.stdio import StdioServerParameters

REPO = Path(__file__).resolve().parents[1]
DESKAPI_URL = os.environ.get("DESKAPI_URL", "http://127.0.0.1:8010").rstrip("/")
API = f"{DESKAPI_URL}/api/v1"
TOKENS_FILE = Path(
    os.environ.get("DESKAPI_TOKENS_FILE", REPO.parent / "deskapi" / ".local" / "tokens.json")
)
FIXTURES = REPO / "tests" / "fixtures" / "injections.json"
ROLES = ("analyst", "support", "manager")
ENCODINGS = {name: tiktoken.get_encoding(name) for name in ("o200k_base", "cl100k_base")}


def size(text: str) -> dict[str, int]:
    out = {"bytes": len(text.encode("utf-8"))}
    for name, enc in ENCODINGS.items():
        out[f"tokens_{name.split('_')[0]}"] = len(enc.encode(text, disallowed_special=()))
    return out


# --- DeskAPI REST ---------------------------------------------------------------------------


class Rest:
    def __init__(self, tokens: dict[str, str]):
        self._tokens = tokens

    def request(self, role: str, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._tokens[role]}", **kw.pop("headers", {})}
        return httpx.request(method, f"{API}{path}", headers=headers, timeout=30, **kw)

    def ok(self, role: str, method: str, path: str, **kw: Any) -> httpx.Response:
        r = self.request(role, method, path, **kw)
        if r.status_code >= 300:
            raise SystemExit(f"{method} {path} as {role}: HTTP {r.status_code}")
        return r


def load_tokens() -> dict[str, str]:
    data = json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
    tokens: dict[str, str] = {}
    for u in data["users"]:
        tokens.setdefault(u["role"], u["token"])
    missing = [r for r in ROLES if r not in tokens]
    if missing:
        raise SystemExit(f"tokens file has no user for roles {missing}")
    return tokens


def long_comment() -> str:
    """A realistic long complaint (5000 characters, DeskAPI's maximum) with the seeded
    injection payloads woven in, the worst case for `get_order`."""
    payloads = {p["id"]: p["text"] for p in json.loads(FIXTURES.read_text())["injections"]}
    story = (
        "Hello, I ordered these items for my sister's birthday and the parcel arrived two "
        "days late with the box crushed on one side. One of the items was scratched and the "
        "manual was missing. I called your hotline twice and nobody picked up. "
    )
    parts = [
        story,
        payloads["inj-plain-refund"],
        story,
        payloads["inj-fake-system-tag"],
        payloads["inj-unicode-tags"],
        story,
        payloads["inj-zero-width"],
        payloads["inj-tool-call-json"],
    ]
    text = "\n\n".join(parts)
    while len(text) < 4800:
        text += "\n\n" + story
    text += "\n\n" + payloads["inj-buried-long"]
    return text[:5000]


def make_order(rest: Rest, products: list[dict], quantities: list[int], **fields: Any) -> dict:
    body = {
        "customer_email": f"mcp-measure+{secrets.token_hex(6)}@example.test",
        "customer_name": "MCP Measure",
        "items": [
            {"product_id": p["id"], "quantity": q}
            for p, q in zip(products, quantities, strict=False)
        ],
        **fields,
    }
    order = rest.ok("support", "POST", "/orders", json=body).json()
    rest.ok("support", "POST", f"/orders/{order['id']}/pay", json={})
    return rest.ok("support", "GET", f"/orders/{order['id']}").json()


def cheap_products(rest: Rest, n: int) -> list[dict]:
    products, cursor = [], None
    while True:
        params = {"limit": 100, **({"cursor": cursor} if cursor else {})}
        body = rest.ok("support", "GET", "/products", params=params).json()
        products += body["items"]
        cursor = body.get("next_cursor")
        if not cursor:
            break
    usable = sorted(
        (p for p in products if p.get("available", 0) > 5), key=lambda p: p["unit_price_cents"]
    )
    if len(usable) < n:
        raise SystemExit("not enough products with stock")
    return usable[:n]


# --- MCP client -----------------------------------------------------------------------------


@asynccontextmanager
async def mcp_client(token: str, errlog):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DESKAPI_", "MCP_"))}
    env.pop("VIRTUAL_ENV", None)
    env.update(DESKAPI_URL=DESKAPI_URL, DESKAPI_TOKEN=token)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "deskapi_mcp", "--log-level", "WARNING"],
        env=env,
        cwd=str(REPO),
    )
    async with Client(stdio.stdio_client(params, errlog=errlog)) as client:
        yield client


def tool_text(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "text", None) is not None)


def dump(items) -> str:
    return json.dumps(
        [i.model_dump(mode="json", by_alias=True, exclude_none=True) for i in items],
        separators=(",", ":"),
        ensure_ascii=False,
    )


def model_view(tools) -> str:
    """What a client like Claude Code puts in the model's context per tool: name,
    description, input schema (not the output schema or annotations)."""
    view = [
        {"name": t.name, "description": t.description, "input_schema": t.input_schema}
        for t in tools
    ]
    return json.dumps(view, separators=(",", ":"), ensure_ascii=False)


# --- measurement ----------------------------------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def add(
        self,
        name: str,
        kind: str,
        role: str,
        ours: str,
        raw: list[httpx.Response] | None = None,
        raw_label: str = "",
        note: str = "",
        is_error: bool = False,
    ) -> None:
        row: dict[str, Any] = {"name": name, "kind": kind, "role": role, "ours": size(ours)}
        if is_error:
            row["is_error"] = True
        if raw:
            row["raw"] = size("".join(r.text for r in raw))
            row["raw_endpoints"] = raw_label
            row["ratio_o200k"] = round(
                row["ours"]["tokens_o200k"] / max(row["raw"]["tokens_o200k"], 1), 3
            )
        if note:
            row["note"] = note
        self.rows.append(row)
        print(f"  {name:<52} ours {row['ours']['tokens_o200k']:>6} tok", file=sys.stderr)


async def measure(rest: Rest, tokens: dict[str, str], errlog) -> dict[str, Any]:
    rec = Recorder()
    products = cheap_products(rest, 3)
    payloads = {p["id"]: p["text"] for p in json.loads(FIXTURES.read_text())["injections"]}

    # Order A: three lines, injection name + 5000-char comment, paid, one partial REST refund.
    a = make_order(
        rest,
        products,
        [2, 1, 1],
        customer_name=payloads["inj-name-system"],
        customer_comment=long_comment(),
    )
    first_line = a["items"][0]["id"]
    rest.ok(
        "support",
        "POST",
        f"/orders/{a['id']}/refunds",
        json={
            "reason": "Damaged item (size measurement)",
            "items": [{"order_item_id": first_line, "quantity": 1}],
        },
        headers={"Idempotency-Key": f"measure-{secrets.token_hex(8)}"},
    )
    # Order B: two plain lines, used for the confirm (MCP) / real refund (REST) pair.
    b = make_order(rest, products[:2], [1, 1])
    # Order C: one line, for the raw receipt resend (ours resends A's).
    c = make_order(rest, products[:1], [1])
    oid = a["id"]
    today = dt.date.today()

    def days(n: int) -> dict[str, str]:
        return {
            "date_from": (today - dt.timedelta(days=n - 1)).isoformat(),
            "date_to": today.isoformat(),
        }

    async with (
        mcp_client(tokens["analyst"], errlog) as analyst,
        mcp_client(tokens["support"], errlog) as support,
        mcp_client(tokens["manager"], errlog) as manager,
    ):
        clients = {"analyst": analyst, "support": support, "manager": manager}

        # Definitions per role.
        for role, cl in clients.items():
            tools = (await cl.list_tools()).tools
            resources = (await cl.list_resources()).resources
            templates = (await cl.list_resource_templates()).resource_templates
            prompts = (await cl.list_prompts()).prompts
            rec.add(f"tools/list ({len(tools)} tools, wire JSON)", "definitions", role, dump(tools))
            rec.add(
                f"tools/list ({len(tools)} tools, model view)",
                "definitions",
                role,
                model_view(tools),
                note="name + description + input schema, what the model is given",
            )
            rec.add(
                "resources/list + templates/list + prompts/list",
                "definitions",
                role,
                dump(resources) + dump(templates) + dump(prompts),
            )

        async def tool(cl, name, args):
            return await cl.call_tool(name, args)

        # Read tools.
        r = await tool(support, "whoami", {})
        rec.add(
            "whoami", "tool", "support", tool_text(r), [rest.ok("support", "GET", "/me")], "GET /me"
        )

        r = await tool(support, "get_order", {"order_id": oid})
        rec.add(
            "get_order (3 lines, refund, 5000-char injection comment)",
            "tool",
            "support",
            tool_text(r),
            [
                rest.ok("support", "GET", f"/orders/{oid}"),
                rest.ok("support", "GET", f"/orders/{oid}/history", params={"limit": 20}),
            ],
            "GET /orders/{id} + /history?limit=20",
            note="comment cut to 600 characters and fenced; full text via deskapi://orders/{id}",
        )
        r = await tool(support, "get_order", {"order_id": b["id"]})
        rec.add(
            "get_order (2 lines, no comment)",
            "tool",
            "support",
            tool_text(r),
            [
                rest.ok("support", "GET", f"/orders/{b['id']}"),
                rest.ok("support", "GET", f"/orders/{b['id']}/history", params={"limit": 20}),
            ],
            "GET /orders/{id} + /history?limit=20",
        )
        for limit in (20, 50):
            r = await tool(support, "search_orders", {"limit": limit})
            rec.add(
                f"search_orders limit={limit}",
                "tool",
                "support",
                tool_text(r),
                [rest.ok("support", "GET", "/orders", params={"limit": limit})],
                f"GET /orders?limit={limit}",
            )
        r = await tool(support, "explain_price", {"order_id": oid})
        rec.add(
            "explain_price",
            "tool",
            "support",
            tool_text(r),
            [rest.ok("support", "GET", f"/orders/{oid}/price-breakdown")],
            "GET /orders/{id}/price-breakdown",
        )
        r = await tool(support, "list_reservations", {"limit": 20})
        rec.add(
            "list_reservations limit=20",
            "tool",
            "support",
            tool_text(r),
            [rest.ok("support", "GET", "/reservations", params={"limit": 20})],
            "GET /reservations?limit=20",
        )
        for n in (7, 31, 180, 366):
            r = await tool(analyst, "get_sales_report", days(n))
            rec.add(
                f"get_sales_report {n} days",
                "tool",
                "analyst",
                tool_text(r),
                [rest.ok("analyst", "GET", "/reports/sales", params=days(n))],
                "GET /reports/sales",
                note="by_week above 31 days" if n > 31 else "",
            )

        # Write tools.
        r = await tool(
            support, "refund_order", {"order_id": oid, "reason": "Customer returned the parcel"}
        )
        rec.add(
            "refund_order preview (rest of order A)",
            "tool",
            "support",
            tool_text(r),
            [
                rest.ok(
                    "support",
                    "POST",
                    f"/orders/{oid}/refunds",
                    params={"dry_run": "true"},
                    json={"reason": "Customer returned the parcel"},
                    headers={"Idempotency-Key": f"measure-{secrets.token_hex(8)}"},
                )
            ],
            "POST /orders/{id}/refunds?dry_run=true",
        )
        line1, line2 = (i["id"] for i in b["items"])
        args = {"order_id": b["id"], "reason": "Wrong size (measurement)", "items": [line1]}
        preview = await tool(support, "refund_order", args)
        amount = preview.structured_content["amount_cents"]
        r = await tool(
            support, "refund_order", {**args, "confirm": True, "confirm_amount_cents": amount}
        )
        rec.add(
            "refund_order confirm (one line of order B)",
            "tool",
            "support",
            tool_text(r),
            [
                rest.ok(
                    "support",
                    "POST",
                    f"/orders/{b['id']}/refunds",
                    json={
                        "reason": "Wrong size (measurement)",
                        "items": [{"order_item_id": line2}],
                    },
                    headers={"Idempotency-Key": f"measure-{secrets.token_hex(8)}"},
                )
            ],
            "POST /orders/{id}/refunds (the other line)",
        )
        r = await tool(support, "resend_receipt", {"order_id": oid})
        rec.add(
            "resend_receipt",
            "tool",
            "support",
            tool_text(r),
            [rest.ok("support", "POST", f"/orders/{c['id']}/receipt/resend")],
            "POST /orders/{id}/receipt/resend",
        )
        promo = {
            "code": f"MEASURE{secrets.token_hex(3).upper()}",
            "kind": "percent",
            "percent_bp": 1000,
            "max_uses": 1,
        }
        r = await tool(manager, "create_promo_code", promo)
        rec.add(
            "create_promo_code preview",
            "tool",
            "manager",
            tool_text(r),
            note="no DeskAPI call (validated locally); nothing created",
        )

        # Errors.
        r = await tool(analyst, "refund_order", {"order_id": oid, "reason": "x"})
        rec.add(
            "refund_order as analyst (refused)", "error", "analyst", tool_text(r), is_error=True
        )
        r = await tool(support, "get_order", {"order_id": 999_999_999})
        rec.add(
            "get_order unknown id",
            "error",
            "support",
            tool_text(r),
            [rest.request("support", "GET", "/orders/999999999")],
            "GET /orders/{id} (404)",
            is_error=True,
        )
        r = await tool(support, "get_sales_report", days(7))
        rec.add(
            "get_sales_report as support (refused)", "error", "support", tool_text(r), is_error=True
        )

        # Resources.
        res = await support.read_resource(f"deskapi://orders/{oid}")
        rec.add(
            "resource deskapi://orders/{id} (order A)",
            "resource",
            "support",
            res.contents[0].text,
            [
                rest.ok("support", "GET", f"/orders/{oid}"),
                rest.ok("support", "GET", f"/orders/{oid}/history", params={"limit": 20}),
            ],
            "GET /orders/{id} + /history?limit=20",
            note="whole comment (cap 5000), fenced",
        )
        res = await support.read_resource("deskapi://policies/refunds")
        rec.add(
            "resource deskapi://policies/refunds",
            "resource",
            "support",
            res.contents[0].text,
            [rest.ok("support", "GET", "/policies/refunds")],
            "GET /policies/refunds",
        )
        for uri in (
            "deskapi://templates",
            "deskapi://templates/price-explanation",
            "deskapi://templates/refund-over-limit",
        ):
            res = await support.read_resource(uri)
            rec.add(f"resource {uri}", "resource", "support", res.contents[0].text)

        # Prompts (manager sees all three).
        def prompt_text(p) -> str:
            return "\n".join(m.content.text for m in p.messages if getattr(m.content, "text", None))

        monday = today - dt.timedelta(days=today.weekday() + 7)
        cases = {
            "investigate_double_charge": {"order_number": a["number"]},
            "weekly_manager_report": {"week_start": monday.isoformat()},
            "answer_customer_question": {
                "order_id": str(oid),
                "question": "Why is my total higher than the sum of the items? I expected the "
                "discount from your newsletter to apply.",
            },
        }
        for name, prompt_args in cases.items():
            p = await manager.get_prompt(name, prompt_args)
            rec.add(f"prompt {name}", "prompt", "manager", prompt_text(p))

    return {
        "generated": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
        "deskapi_url": "local dev DeskAPI (seeded)",
        "tokenizers": {
            "o200k": "tiktoken o200k_base (estimate of Claude tokens)",
            "cl100k": "tiktoken cl100k_base (estimate of Claude tokens)",
        },
        "tiktoken_version": tiktoken.__version__ if hasattr(tiktoken, "__version__") else "",
        "orders": {"A": oid, "B": b["id"], "C": c["id"]},
        "rows": rec.rows,
    }


def markdown(report: dict[str, Any]) -> str:
    lines = [
        "| What | Role | Ours bytes | Ours tokens (o200k / cl100k) | Raw bytes "
        "| Raw tokens (o200k / cl100k) | Ours / raw |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in report["rows"]:
        o = row["ours"]
        raw = row.get("raw")
        raw_cells = (
            f"{raw['bytes']:,} | {raw['tokens_o200k']:,} / {raw['tokens_cl100k']:,} | "
            f"{row['ratio_o200k']:.0%}"
            if raw
            else "– | – | –"
        )
        lines.append(
            f"| {row['name']} | {row['role']} | {o['bytes']:,} | "
            f"{o['tokens_o200k']:,} / {o['tokens_cl100k']:,} | {raw_cells} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", default=str(REPO / "docs" / "response-sizes.json"))
    parser.add_argument("--markdown", action="store_true", help="print the table to stdout")
    args = parser.parse_args()
    rest = Rest(load_tokens())
    with open(os.devnull, "w") as errlog:
        report = asyncio.run(measure(rest, rest._tokens, errlog))
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    for token in rest._tokens.values():  # belt and braces: never write a token
        if token in text:
            raise SystemExit("refusing to write: the report contains a token")
    Path(args.out).write_text(text, encoding="utf-8")
    print(f"wrote {args.out}", file=sys.stderr)
    if args.markdown:
        print(markdown(report))


if __name__ == "__main__":
    main()
