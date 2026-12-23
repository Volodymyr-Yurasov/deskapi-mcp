# Refund approved (partial refund)

Purpose: tell a customer that part of an order (some lines or units) was refunded.

## Check before using

- The order status is `partially_refunded`; the refund exists in the order's refunds.
- `{amount}` and `{item_list}` match the lines of that refund in `get_order`.
- Shipping is only refunded with the last remaining item: do not promise it earlier.
- `{remaining_amount}` is what is still paid and not refunded.

## Reply

Subject: Your partial refund for order {order_number}

Hello {customer_name},

We have refunded {amount} for order {order_number}, covering: {item_list}. The refund was
issued on {refund_date} to the payment method used for the order and can take a few business
days to appear on your statement.

The remaining items on the order are not affected.

Kind regards,
{agent_name}
Customer Support
