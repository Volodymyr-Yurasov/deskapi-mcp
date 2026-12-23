# Refund needs manager approval (over the support limit)

Purpose: tell a customer that their refund request was passed to a manager. Support staff
cannot refund more than the per-refund limit (see `deskapi://policies/refunds`); a manager must
do it.

## Check before using

- DeskAPI refused the refund with `refund_limit_exceeded`, or the previewed amount is over the limit.
- You did NOT split the refund into smaller ones to get around the limit.
- A manager has actually been asked (tell them the order number and the amount).
- Do not promise the outcome: the manager decides.

## Reply

Subject: Your refund request for order {order_number}

Hello {customer_name},

Thank you for your patience. Your refund request of {amount} for order {order_number} needs
approval from a manager, and we have passed it on. We will contact you again by {follow_up_time}
with the result.

Kind regards,
{agent_name}
Customer Support
