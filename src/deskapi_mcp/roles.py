"""Which DeskAPI roles may use each tool, resource and prompt (DeskAPI PLAN §3 matrix).
`access.RoleFilter` hides and refuses by these maps; a name missing here is hidden from
everyone and refused. DeskAPI's own 403 is the real guard."""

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


# Resources and prompts (C5), filtered like TOOL_ROLES.
RESOURCE_ROLES: Final[dict[str, frozenset[str]]] = {
    "deskapi://orders/{order_id}": ALL_ROLES,
    "deskapi://policies/refunds": ALL_ROLES,
    "deskapi://templates": ALL_ROLES,
    "deskapi://templates/{name}": ALL_ROLES,
    **{
        f"deskapi://templates/{n}": ALL_ROLES
        for n in (
            "refund-approved",
            "refund-partial",
            "refund-over-limit",
            "double-charge",
            "receipt-resent",
            "price-explanation",
        )
    },
}

PROMPT_ROLES: Final[dict[str, frozenset[str]]] = {
    "investigate_double_charge": frozenset({"support", "manager"}),  # may end in refund_order
    "weekly_manager_report": frozenset({"analyst", "manager"}),  # needs get_sales_report
    "answer_customer_question": ALL_ROLES,
}
