"""Customer replies, from templates.

Anything that commits the store to money or a policy outcome is fixed text filled in from the decision and the
order data, so a reply can never promise more than the policy granted. The only model-written text that reaches
a customer is the clarifying question in an ask-for-info reply.
"""

from __future__ import annotations

from . import config
from .models import Action, Customer, Decision, Order, TicketFacts

SIGN_OFF = "\n\nBest regards,\nCustomer Care"
ESCALATED = "Thanks for getting in touch. We've passed your message to a member of our team, who will reply within one business day."


def render(decision: Decision, customer: Customer | None, order: Order | None, facts: TicketFacts | None) -> str:
    greeting = f"Hi {customer.first_name}," if customer else "Hi,"
    return f"{greeting}\n\n{_body(decision, order, facts)}{SIGN_OFF}"


def _items(decision: Decision) -> str:
    names = [line.name for line in decision.lines]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _tracking(order: Order) -> str:
    s = order.shipment
    if s is None:
        return f"Order {order.id} hasn't shipped yet. We'll email you tracking details as soon as it does."
    if s.status == "delivered":
        return f"Order {order.id} was delivered on {s.delivered_at:%d %b %Y} by {s.carrier} (tracking {s.tracking_number})."
    return (f"Order {order.id} shipped on {s.shipped_at:%d %b %Y} and is on its way with {s.carrier}. "
            f"Your tracking number is {s.tracking_number}.")


def _body(d: Decision, order: Order | None, facts: TicketFacts | None) -> str:
    amount = f"${d.amount:.2f}"
    match d.action:
        case Action.REFUND if d.needs_approval:
            return (f"Thanks for letting us know about the {_items(d)} from order {d.order_id}. Your refund request "
                    "is with our team for a quick review, and we'll confirm the outcome within one business day.")
        case Action.REFUND if d.reason == "lost_in_transit":
            return (f"We're sorry your parcel never arrived. Tracking for order {d.order_id} hasn't moved in over "
                    f"{config.LOST_AFTER_DAYS} days, so we've refunded {amount} to your original payment method. "
                    "It usually appears within 5-7 business days.")
        case Action.REFUND:
            return (f"We're sorry about the {_items(d)}. We've refunded {amount} for order {d.order_id} to your "
                    "original payment method. It usually appears within 5-7 business days, and there's no need to "
                    "send anything back.")
        case Action.CANCEL_ORDER:
            return (f"Done: order {d.order_id} is cancelled and {amount} has been refunded to your original "
                    "payment method.")
        case Action.SHARE_TRACKING:
            text = _tracking(order) if order else "We couldn't find tracking details for that order."
            if d.reason == "still_in_transit":
                text += (f" Parcels can take a little while; if it hasn't arrived within {config.LOST_AFTER_DAYS} "
                         "days of shipping, reply to this email and we'll sort it out.")
            return text
        case Action.RETURN_LABEL:
            return (f"No problem. You can return the {_items(d)} from order {d.order_id}. We've emailed you a "
                    f"prepaid return label, and we'll refund {amount} as soon as the parcel reaches us.")
        case Action.DECLINE:
            return _decline(d, order)
        case Action.ASK_FOR_INFO:
            return _ask(d, facts)
        case _:
            return ESCALATED


def _decline(d: Decision, order: Order | None) -> str:
    match d.reason:
        case "outside_return_window" if order and order.shipment and order.shipment.delivered_at:
            return (f"Order {d.order_id} was delivered on {order.shipment.delivered_at:%d %b %Y}, which is outside "
                    f"our {config.RETURN_WINDOW_DAYS}-day return window, so we're unable to offer a refund. If the "
                    "item is faulty, the manufacturer's warranty may still cover it.")
        case "already_refunded":
            return (f"Our records show the item you mentioned on order {d.order_id} has already been refunded, so "
                    "there's nothing further to refund. If the refund hasn't reached you yet, please allow 5-7 "
                    "business days from the date it was issued.")
        case "already_shipped":
            return (f"Order {d.order_id} has already shipped, so it can no longer be cancelled. Once it arrives, "
                    f"you can return it within {config.RETURN_WINDOW_DAYS} days for a refund.")
        case "order_already_cancelled":
            return f"Order {d.order_id} has already been cancelled and refunded."
        case "rejected_by_reviewer":
            return (f"Our team has reviewed your request for order {d.order_id} and unfortunately we can't offer a "
                    "refund in this case. Reply to this email if you'd like to discuss it further.")
        case _:
            return f"We're unable to help with this request for order {d.order_id}."


def _ask(d: Decision, facts: TicketFacts | None) -> str:
    match d.reason:
        case "unknown_sender":
            return ("We couldn't find an account linked to this email address. Please reply from the email address "
                    "you used when placing your order, so we can look it up securely.")
        case "order_ambiguous":
            return (f"We can see more than one order on your account that this could be about "
                    f"({', '.join(d.options)}). Could you reply with the order number you mean?")
        case "item_not_on_order":
            return f"Could you tell us which item from order {d.order_id} your message is about?"
        case "issue_unclear":
            return f"Could you tell us a little more about what went wrong with order {d.order_id}?"
        case _:
            if facts and facts.missing_info:
                return facts.missing_info
            return "Could you reply with your order number (it starts with ORD-) so we can look into this?"
