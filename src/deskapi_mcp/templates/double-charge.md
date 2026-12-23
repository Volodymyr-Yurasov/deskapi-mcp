# Double charge: reply to the customer

Purpose: answer a customer who says they were charged twice for one order.

## Check before using

- `get_order` shows how many payments succeeded and their amounts. Only say a duplicate exists if more than one payment has status `succeeded`, or the charged total is above the order total.
- If a duplicate exists, a refund was previewed and confirmed by the staff member (use `refund-approved` or `refund-partial` for the refund itself).
- If there is no duplicate, use the second variant and do not promise a refund.

## Reply: duplicate confirmed

Subject: The duplicate charge on order {order_number}

Hello {customer_name},

You were right: order {order_number} was charged more than once ({payment_summary}). We have
refunded the extra {amount}. It can take a few business days to appear on your statement.

We are sorry for the trouble.

Kind regards,
{agent_name}
Customer Support

## Reply: no duplicate found

Subject: Your charge for order {order_number}

Hello {customer_name},

We checked order {order_number} and found a single payment of {amount}. Some banks show a
temporary authorisation next to the final charge; it normally disappears within a few days. If
it is still there after that, please reply with a screenshot of your statement and we will look
again.

Kind regards,
{agent_name}
Customer Support
