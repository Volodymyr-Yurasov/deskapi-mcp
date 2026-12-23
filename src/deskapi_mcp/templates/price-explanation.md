# Explaining the price of an order

Purpose: explain to a customer how the total of an order was calculated.

## Check before using

- Use the steps from `explain_price`; quote only amounts that appear there.
- `{price_lines}` lists each step (subtotal, discount, shipping, tax) with its amount, and they add up to `{order_total}`.
- Do not promise price changes or discounts; refer those to a manager.

## Reply

Subject: How the total of order {order_number} was calculated

Hello {customer_name},

Here is how the total of {order_total} for order {order_number} was calculated:

{price_lines}

If something does not look right, please reply and we will check it with you.

Kind regards,
{agent_name}
Customer Support
