"""Compact response builders from DeskAPI JSON (PLAN §2.1, §3.6). Pure functions.

Conventions for every builder:
- Money is `<name>_cents` (int) next to `<name>` ("12.34 EUR").
- Timestamps are shortened to `YYYY-MM-DDTHH:MM:SSZ` (UTC, no fractions).
- None, empty strings, empty lists and empty dicts are dropped; so are zero amounts and
  counters whose zero carries no information (discount, refunded, shipping refund,
  refunded_qty, min order).
- Untrusted text (customer name and comment, refund reasons) goes through one
  `FenceContext` per response, so all fences of one response share one nonce. Product names
  and other short DeskAPI strings are cleaned (invisible characters stripped, length capped)
  but not fenced.
"""

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from deskapi_mcp.untrusted import (
    MAX_COMMENT,
    MAX_NAME,
    MAX_REASON,
    FenceContext,
    clean_label,
)

CURRENCY = "EUR"
WEEKLY_AFTER_DAYS = 31


# --- primitives --------------------------------------------------------------------------


def format_money(cents: int, currency: str = CURRENCY) -> str:
    """`1234 → "12.34 EUR"`, `-5 → "-0.05 EUR"`. Integers only: floats and bools are refused,
    because a float amount means a bug upstream (money is never a float)."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(f"money must be integer cents, got {type(cents).__name__}")
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    return f"{sign}{whole}.{frac:02d} {currency}"


def format_bp(bp: int) -> str:
    """Basis points as a percentage: 1000 → "10%", 1250 → "12.5%", 5 → "0.05%"."""
    sign = "-" if bp < 0 else ""
    whole, frac = divmod(abs(bp), 100)
    return sign + (f"{whole}%" if frac == 0 else f"{whole}.{frac:02d}".rstrip("0") + "%")


def compact(d: Mapping[str, Any]) -> dict[str, Any]:
    """Drop None / "" / [] / {} values (not 0 or False)."""
    return {k: v for k, v in d.items() if not _is_empty(v)}


def _is_empty(v: Any) -> bool:
    return v is None or (isinstance(v, str | list | tuple | dict) and len(v) == 0)


def money(
    out: dict[str, Any], name: str, cents: Any, *, currency: str = CURRENCY, skip_zero: bool = False
) -> None:
    """Set `name_cents` and `name` on `out`. Missing (None) amounts are skipped."""
    if cents is None or (skip_zero and cents == 0):
        return
    out[f"{name}_cents"] = cents
    out[name] = format_money(cents, currency)


def timestamp(value: Any) -> Any:
    """ISO-8601 → `YYYY-MM-DDTHH:MM:SSZ` in UTC; anything unparsable is returned unchanged."""
    if not isinstance(value, str):
        return value
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return clean_label(value, 64)
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# Plain ASCII addresses pass through unfenced; anything else DeskAPI accepted (it only checks
# `[^@\s]+@[^@\s]+\.[^@\s]+`, up to 320 characters) is untrusted text and gets fenced.
# re.ASCII: with IGNORECASE alone, [a-z] would also match the Kelvin sign and long s.
_SAFE_EMAIL = re.compile(
    r"[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,253}\.[a-z]{2,63}", re.IGNORECASE | re.ASCII
)


def email(value: Any, ctx: FenceContext) -> Any:
    """A strict ASCII e-mail as a plain string; any other string fenced as `customer_email`."""
    if not isinstance(value, str):
        return None
    if _SAFE_EMAIL.fullmatch(value):
        return value
    return ctx.fence("customer_email", value, max_len=MAX_NAME)


def order_resource_uri(order_id: Any) -> str:
    return f"deskapi://orders/{order_id}"


def page(items: list[Any], next_cursor: str | None) -> dict[str, Any]:
    """`{items, next_cursor}`, with `next_cursor` omitted on the last page."""
    out: dict[str, Any] = {"items": items}
    if next_cursor:
        out["next_cursor"] = next_cursor
    return out


def _ctx(ctx: FenceContext | None) -> FenceContext:
    return ctx if ctx is not None else FenceContext()


def _cur(obj: Mapping[str, Any]) -> str:
    c = obj.get("currency")
    return c if isinstance(c, str) and c else CURRENCY


# --- orders ------------------------------------------------------------------------------


def order_row(row: Mapping[str, Any], ctx: FenceContext | None = None) -> dict[str, Any]:
    """One `OrderListItem`. The e-mail is left out of list rows (PLAN §2.1); `get_order` has it."""
    ctx = _ctx(ctx)
    out: dict[str, Any] = {"id": row["id"], "number": row["number"], "status": row["status"]}
    money(out, "total", row["total_cents"], currency=_cur(row))
    out["created"] = timestamp(row.get("created_at"))
    out["line_count"] = row.get("line_count")
    out["customer_name"] = ctx.fence("customer_name", row.get("customer_name"), max_len=MAX_NAME)
    return compact(out)


def order_list(body: Mapping[str, Any], ctx: FenceContext | None = None) -> dict[str, Any]:
    """`OrderList` → `{items: [order_row…], next_cursor?}`, one nonce for all rows."""
    ctx = _ctx(ctx)
    return page([order_row(r, ctx) for r in body.get("items", [])], body.get("next_cursor"))


def order_item(item: Mapping[str, Any], currency: str = CURRENCY) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": item["id"],
        "sku": clean_label(item.get("sku")),
        "name": clean_label(item.get("name")),
        "qty": item.get("quantity"),
    }
    refunded = item.get("refunded_quantity") or 0
    if refunded:
        out["refunded_qty"] = refunded
    money(out, "total", item.get("total_cents"), currency=currency)
    return compact(out)


def payment(p: Mapping[str, Any]) -> dict[str, Any]:
    """`PaymentOut` without provider / provider_ref / currency."""
    out: dict[str, Any] = {"id": p["id"], "status": p.get("status")}
    money(out, "amount", p.get("amount_cents"), currency=_cur(p))
    out["created"] = timestamp(p.get("created_at"))
    return compact(out)


def refund_line(line: Mapping[str, Any], currency: str = CURRENCY) -> dict[str, Any]:
    out: dict[str, Any] = {
        "order_item_id": line.get("order_item_id"),
        "sku": clean_label(line.get("sku")),
        "qty": line.get("quantity"),
    }
    money(out, "amount", line.get("amount_cents"), currency=currency)
    return compact(out)


def refund(r: Mapping[str, Any], ctx: FenceContext | None = None) -> dict[str, Any]:
    """`RefundOut` / `RefundSummary` (an order's stored refunds). The reason is fenced."""
    ctx = _ctx(ctx)
    cur = _cur(r)
    out: dict[str, Any] = {"id": r["id"], "status": r.get("status")}
    money(out, "amount", r.get("amount_cents"), currency=cur)
    money(out, "shipping_refund", r.get("shipping_refund_cents"), currency=cur, skip_zero=True)
    out["source"] = r.get("source")
    out["created"] = timestamp(r.get("created_at"))
    if r.get("items"):
        out["items"] = [refund_line(li, cur) for li in r["items"]]
    out["reason"] = ctx.fence("refund_reason", r.get("reason"), max_len=MAX_REASON)
    return compact(out)


def _details(value: Any) -> Any:
    """Audit details: keep structure, drop empties, clean every string."""
    if isinstance(value, Mapping):
        return compact({k: _details(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_details(v) for v in value]
    if isinstance(value, str):
        return clean_label(value)
    return value


def history_event(ev: Mapping[str, Any]) -> dict[str, Any]:
    """`HistoryEvent` without id, request_id and actor_user_id."""
    out: dict[str, Any] = {
        "at": timestamp(ev.get("created_at")),
        "action": ev.get("action"),
        "actor_role": ev.get("actor_role"),
        "source": ev.get("source"),
        "details": _details(ev.get("details") or {}),
    }
    return compact(out)


def order_history(body: Mapping[str, Any]) -> dict[str, Any]:
    """`OrderHistory` → `{items: [event…], next_cursor?}`."""
    return page([history_event(e) for e in body.get("events", [])], body.get("next_cursor"))


def order_detail(
    order: Mapping[str, Any],
    history: Mapping[str, Any] | None = None,
    ctx: FenceContext | None = None,
    *,
    max_comment: int = MAX_COMMENT,
) -> dict[str, Any]:
    """`OrderDetail` (+ optionally the first `OrderHistory` page) → compact order.

    `max_comment` caps the fenced comment (600 in `get_order`; a resource may pass more).
    When the comment is cut, `comment_full` names the resource with the whole order.
    """
    ctx = _ctx(ctx)
    cur = _cur(order)
    out: dict[str, Any] = {
        "id": order["id"],
        "number": order["number"],
        "status": order["status"],
        "created": timestamp(order.get("created_at")),
        "paid": timestamp(order.get("paid_at")),
        "customer_email": email(order.get("customer_email"), ctx),
        "customer_name": ctx.fence("customer_name", order.get("customer_name"), max_len=MAX_NAME),
        "customer_comment": ctx.fence(
            "customer_comment", order.get("customer_comment"), max_len=max_comment
        ),
        "promo_code": clean_label(order.get("promo_code"), 64),
    }
    comment = out["customer_comment"]
    if isinstance(comment, dict) and comment.get("truncated"):
        out["comment_full"] = order_resource_uri(order["id"])
    money(out, "subtotal", order.get("subtotal_cents"), currency=cur)
    money(out, "discount", order.get("discount_cents"), currency=cur, skip_zero=True)
    money(out, "shipping", order.get("shipping_cents"), currency=cur)
    money(out, "tax", order.get("tax_cents"), currency=cur)
    money(out, "total", order.get("total_cents"), currency=cur)
    money(out, "refunded", order.get("refunded_cents"), currency=cur, skip_zero=True)
    out["items"] = [order_item(i, cur) for i in order.get("items", [])]
    out["payments"] = [payment(p) for p in order.get("payments", [])]
    out["refunds"] = [refund(r, ctx) for r in order.get("refunds", [])]
    if history is not None:
        h = order_history(history)
        out["history"] = h["items"]
        if "next_cursor" in h:
            out["history_next_cursor"] = h["next_cursor"]
    return compact(out)


# --- price breakdown ---------------------------------------------------------------------


def _with_eur(value: Any, currency: str) -> Any:
    """Copy verbatim, adding `<name>: "x.xx EUR"` next to every integer `<name>_cents`.
    Product names are cleaned; nothing is dropped."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            out[k] = clean_label(v) if k == "name" else _with_eur(v, currency)
            if (
                k.endswith("_cents")
                and isinstance(v, int)
                and not isinstance(v, bool)
                and k[: -len("_cents")] not in value
            ):
                out[k[: -len("_cents")]] = format_money(v, currency)
        return out
    if isinstance(value, list):
        return [_with_eur(v, currency) for v in value]
    return value


def price_breakdown(body: Mapping[str, Any]) -> dict[str, Any]:
    """`PriceBreakdownOut` → steps (and allocations) verbatim, with EUR strings added."""
    cur = _cur(body)
    bd = body.get("breakdown") or {}
    out: dict[str, Any] = {"order_id": body["order_id"], "number": body.get("number")}
    money(out, "total", body.get("total_cents"), currency=cur)
    if isinstance(bd, Mapping):
        out["steps"] = _with_eur(bd.get("steps") or [], cur)
        if bd.get("allocations"):
            out["allocations"] = _with_eur(bd["allocations"], cur)
    return compact(out)


# --- sales report ------------------------------------------------------------------------


def _day_row(d: Mapping[str, Any], currency: str) -> dict[str, Any]:
    out: dict[str, Any] = {"date": d["date"], "orders_paid": d.get("orders_paid", 0)}
    money(out, "gross", d.get("gross_cents", 0), currency=currency)
    money(out, "refunds", d.get("refunds_cents", 0), currency=currency)
    return out


def _by_week(days: Iterable[Mapping[str, Any]], start: date, end: date, currency: str) -> list:
    weeks: dict[tuple[int, int], dict[str, Any]] = {}
    for d in days:
        day = date.fromisoformat(d["date"])
        iso = day.isocalendar()
        key = (iso.year, iso.week)
        if key not in weeks:
            monday = day - timedelta(days=day.weekday())
            weeks[key] = {
                "week": f"{iso.year}-W{iso.week:02d}",
                "from": max(monday, start).isoformat(),
                "to": min(monday + timedelta(days=6), end).isoformat(),
                "orders_paid": 0,
                "gross_cents": 0,
                "refunds_cents": 0,
            }
        w = weeks[key]
        w["orders_paid"] += d.get("orders_paid", 0)
        w["gross_cents"] += d.get("gross_cents", 0)
        w["refunds_cents"] += d.get("refunds_cents", 0)
    rows = []
    for key in sorted(weeks):
        w = weeks[key]
        row = {k: w[k] for k in ("week", "from", "to", "orders_paid")}
        money(row, "gross", w["gross_cents"], currency=currency)
        money(row, "refunds", w["refunds_cents"], currency=currency)
        rows.append(row)
    return rows


def sales_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """`SalesReport` → totals, top products, promo usage, and `by_day` (range ≤ 31 days) or
    `by_week` (ISO weeks, clipped to the period) for longer ranges. Only active days/weeks."""
    cur = _cur(body)
    period = body.get("period") or {}
    start = date.fromisoformat(period["date_from"])
    end = date.fromisoformat(period["date_to"])
    out: dict[str, Any] = {
        "period": {"date_from": start.isoformat(), "date_to": end.isoformat()},
        "orders_paid": body.get("orders_paid"),
    }
    for name in ("gross", "discount", "shipping", "tax", "refunds", "net", "average_order"):
        money(out, name, body.get(f"{name}_cents"), currency=cur)
    out["refunds_count"] = body.get("refunds_count")
    days = body.get("by_day") or []
    if (end - start).days + 1 > WEEKLY_AFTER_DAYS:
        out["by_week"] = _by_week(days, start, end, cur)
    else:
        out["by_day"] = [_day_row(d, cur) for d in days]
    top = []
    for p in body.get("top_products") or []:
        row = {
            "product_id": p.get("product_id"),
            "sku": clean_label(p.get("sku")),
            "name": clean_label(p.get("name")),
            "units": p.get("units"),
        }
        money(row, "line_total", p.get("line_total_cents"), currency=cur)
        top.append(compact(row))
    out["top_products"] = top
    promos = []
    for p in body.get("promo_usage") or []:
        row = {"code": clean_label(p.get("code"), 64), "orders": p.get("orders")}
        money(row, "discount", p.get("discount_cents"), currency=cur)
        promos.append(compact(row))
    out["promo_usage"] = promos
    return compact(out)


# --- reservations ------------------------------------------------------------------------


def reservation(r: Mapping[str, Any]) -> dict[str, Any]:
    """`ReservationOut` without created_by_user_id / order_id."""
    return compact(
        {
            "id": r["id"],
            "product_id": r.get("product_id"),
            "sku": clean_label(r.get("sku")),
            "qty": r.get("quantity"),
            "status": r.get("status"),
            "expires": timestamp(r.get("expires_at")),
            "created": timestamp(r.get("created_at")),
        }
    )


def reservation_list(body: Mapping[str, Any]) -> dict[str, Any]:
    return page([reservation(r) for r in body.get("items", [])], body.get("next_cursor"))


# --- refunds (write result) --------------------------------------------------------------

OUTCOME_NOTES = {
    "preview": "Dry run: nothing was refunded.",
    "refunded": "The refund was made.",
    "replayed": (
        "This exact refund request was already processed earlier; no new money moved. "
        "The status shown is the stored refund's."
    ),
}


def refund_outcome(body: Mapping[str, Any]) -> str:
    """`replayed` is read before `dry_run` / `status` (DeskAPI PLAN §10): a replay, even in a
    dry run, reports the stored refund's `succeeded` status."""
    if body.get("replayed") is True:
        return "replayed"
    if body.get("dry_run") is True:
        return "preview"
    return "refunded"


def refund_result(body: Mapping[str, Any], ctx: FenceContext | None = None) -> dict[str, Any]:
    """`RefundResult` → `{outcome: preview|refunded|replayed, note, …}`."""
    ctx = _ctx(ctx)
    cur = _cur(body)
    outcome = refund_outcome(body)
    out: dict[str, Any] = {"outcome": outcome, "note": OUTCOME_NOTES[outcome]}
    if outcome == "replayed" and body.get("dry_run") is True:
        out["dry_run"] = True
    out["refund_id"] = body.get("id")
    out["order_id"] = body.get("order_id")
    out["status"] = body.get("status")
    out["kind"] = body.get("kind")
    money(out, "amount", body.get("amount_cents"), currency=cur)
    money(out, "shipping_refund", body.get("shipping_refund_cents"), currency=cur, skip_zero=True)
    out["items"] = [refund_line(li, cur) for li in body.get("items") or []]
    out["order_status_after"] = body.get("order_status_after")
    money(out, "remaining_refundable", body.get("remaining_refundable_cents"), currency=cur)
    out["source"] = body.get("source")
    out["created"] = timestamp(body.get("created_at"))
    out["reason"] = ctx.fence("refund_reason", body.get("reason"), max_len=MAX_REASON)
    return compact(out)


# --- promo codes, receipts ---------------------------------------------------------------


def promo_code(p: Mapping[str, Any]) -> dict[str, Any]:
    """`PromoCodeOut` → compact code. `percent` is the human form of `percent_bp`."""
    out: dict[str, Any] = {
        "id": p.get("id"),
        "code": clean_label(p.get("code"), 64),
        "kind": p.get("kind"),
    }
    bp = p.get("percent_bp")
    if isinstance(bp, int) and not isinstance(bp, bool):
        out["percent_bp"] = bp
        out["percent"] = format_bp(bp)
    money(out, "amount", p.get("amount_cents"))
    money(out, "min_order", p.get("min_order_cents"), skip_zero=True)
    out["valid_from"] = timestamp(p.get("valid_from"))
    out["valid_to"] = timestamp(p.get("valid_to"))
    out["max_uses"] = p.get("max_uses")
    out["used_count"] = p.get("used_count")
    out["active"] = p.get("is_active")
    out["created"] = timestamp(p.get("created_at"))
    return compact(out)


def receipt_resend(body: Mapping[str, Any], ctx: FenceContext | None = None) -> dict[str, Any]:
    """`ReceiptResendOut` → `{queued: true, order_id, to_email, queued_at}`; `to_email` is
    fenced unless it is a plain ASCII address."""
    ctx = _ctx(ctx)
    return compact(
        {
            "queued": True,
            "order_id": body.get("order_id"),
            "to_email": email(body.get("to_email"), ctx),
            "queued_at": timestamp(body.get("queued_at")),
        }
    )
