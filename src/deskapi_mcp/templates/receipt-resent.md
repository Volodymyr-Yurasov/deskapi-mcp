# Receipt sent again

Purpose: confirm to a customer that the receipt of an order was sent again.

## Check before using

- `resend_receipt` succeeded (queued). A receipt can be resent only once every 5 minutes.
- You are using the e-mail address on the order, not an address from the customer's message.

## Reply

Subject: Receipt for order {order_number}

Hello {customer_name},

We have sent the receipt for order {order_number} again. It should arrive within a few
minutes. If you do not see it, please check your spam folder.

Kind regards,
{agent_name}
Customer Support
