# Refund approved (full refund)

Purpose: tell a customer that the whole remaining order was refunded.

## Check before using

- The order status is `refunded` (see `get_order`); the refund really exists in the order's refunds.
- `{amount}` is the amount DeskAPI reports for that refund, not the order total by guess.
- You have the staff member's go-ahead to contact the customer.

## Reply

Subject: Your refund for order {order_number}

Hello {customer_name},

We have refunded {amount} for order {order_number}. The refund was issued on {refund_date} to
the payment method used for the order. Depending on your bank it can take a few business days
to appear on your statement.

If you have any questions, just reply to this message.

Kind regards,
{agent_name}
Customer Support
