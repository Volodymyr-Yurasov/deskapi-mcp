"""Which DeskAPI roles may use each tool (DeskAPI PLAN §3 matrix). Metadata only: the
per-role tool filter and the refusal of hidden tools come in C6; DeskAPI's own 403 is the
real guard."""

from typing import Final

ALL_ROLES: Final = frozenset({"analyst", "support", "manager"})

TOOL_ROLES: Final[dict[str, frozenset[str]]] = {
    "whoami": ALL_ROLES,
    "search_orders": ALL_ROLES,
    "get_order": ALL_ROLES,
    "explain_price": ALL_ROLES,
    "list_reservations": ALL_ROLES,
    "get_sales_report": frozenset({"analyst", "manager"}),
    "refund_order": frozenset({"support", "manager"}),
    "resend_receipt": frozenset({"support", "manager"}),
    "create_promo_code": frozenset({"manager"}),
}


def roles_for(tool: str) -> frozenset[str]:
    return TOOL_ROLES[tool]
