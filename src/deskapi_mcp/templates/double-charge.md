# Double charge: reply to the customer

Purpose: answer a customer who says they were charged twice for one order.

## Check before using

- `get_order` shows how many payments have status `succeeded` and their amounts. Only say a duplicate exists if more than one payment succeeded, or the charged total is above the order total.
- DeskAPI refunds whole orders or order lines, never just an extra payment: do not promise a refund of the duplicate.
- The duplicate has been escalated to a manager or finance, and the staff member agrees to this reply.
- If there is no duplicate, use the second variant.

## Reply: duplicate confirmed

Subject: The duplicate charge on order {order_number}

Hello {customer_name},

You were right: order {order_number} was charged more than once ({payment_summary}). We have
escalated the duplicate charge of {amount} for correction and will contact you again once it
has been dealt with.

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
