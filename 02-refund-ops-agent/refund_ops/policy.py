"""The refund policy, in plain code.

The model reads the email; this module decides. Amounts always come from the order data, never from what the
customer asked for, and anything risky goes to a person. Every branch is covered by tests/test_policy.py.
"""

from __future__ import annotations

from datetime import date

from . import config
from .models import Action, Decision, Line, Order, RefundLine, TicketFacts


def decide(facts: TicketFacts, order: Order | None, recent_refunded_orders: int, today: date) -> Decision:
    order_id = order.id if order else None

    # 1. Some things always go to a person, whatever else the email says.
    if facts.escalation_signals:
        signals = ",".join(sorted(set(facts.escalation_signals)))
        return Decision(action=Action.ESCALATE, reason=f"signals:{signals}", order_id=order_id)
    if facts.intent == "other":
        return Decision(action=Action.ESCALATE, reason="request_not_handled_automatically", order_id=order_id)

    # 2. No order we can verify on this customer's account: ask, never guess.
    if order is None:
        reason = "order_not_on_account" if facts.order_id else "order_unclear"
        return Decision(action=Action.ASK_FOR_INFO, reason=reason)
    if order.status == "cancelled":
        return Decision(action=Action.DECLINE, reason="order_already_cancelled", order_id=order_id)

    if facts.intent == "where_is_my_order":
        # A parcel stuck in transit is lost, whatever the customer called it. The first eval run showed the
        # model reasonably labelling "it still hasn't arrived" as a status question, which skipped this rule.
        if _is_lost(order, today):
            return _lost_parcel_refund(order, recent_refunded_orders)
        return Decision(action=Action.SHARE_TRACKING, reason="tracking_requested", order_id=order_id)
    if facts.intent == "cancel_order":
        return _cancel(order)
    return _refund(facts, order, recent_refunded_orders, today)


def ambiguous_order(facts: TicketFacts, email_text: str, orders: list[Order]) -> Decision | None:
    """Ask, rather than act, when the agent picked an order the customer never named and another order fits too.

    The prompt already says "never guess between orders"; the eval showed the smallest model guessing anyway
    (case T19) and a refund going through. A rule that matters is enforced here, in code.
    """
    if not facts.order_id or facts.order_id.strip().upper() in email_text.upper():
        return None
    chosen = next((o for o in orders if o.id == facts.order_id.strip().upper()), None)
    if chosen is None:
        return None  # not on this account: decide() handles that
    skus = {s.strip().upper() for s in facts.skus} or {line.sku for line in chosen.lines}
    matches = [o.id for o in orders if o.status != "cancelled" and skus & {line.sku for line in o.lines}]
    if len(matches) > 1:
        return Decision(action=Action.ASK_FOR_INFO, reason="order_ambiguous", options=sorted(matches))
    return None


def _cancel(order: Order) -> Decision:
    if order.shipment is not None:
        return Decision(action=Action.DECLINE, reason="already_shipped", order_id=order.id)
    # Nothing has left the warehouse, so an unshipped cancellation is refunded automatically at any amount.
    return Decision(
        action=Action.CANCEL_ORDER,
        reason="cancelled_before_shipping",
        order_id=order.id,
        lines=_refund_lines(order.lines),
    )


def _refund(facts: TicketFacts, order: Order, recent_refunded_orders: int, today: date) -> Decision:
    shipment = order.shipment

    if facts.issue == "not_received":
        if shipment is None:
            return Decision(action=Action.SHARE_TRACKING, reason="not_shipped_yet", order_id=order.id)
        if shipment.status == "delivered":
            # The carrier says it arrived. Could be a neighbour, could be fraud: a person checks.
            return Decision(action=Action.ESCALATE, reason="carrier_reports_delivered", order_id=order.id)
        if not _is_lost(order, today):
            return Decision(action=Action.SHARE_TRACKING, reason="still_in_transit", order_id=order.id)
        return _lost_parcel_refund(order, recent_refunded_orders)

    if shipment is None or shipment.delivered_at is None:
        return Decision(action=Action.SHARE_TRACKING, reason="not_delivered_yet", order_id=order.id)
    if facts.issue == "none":
        return Decision(action=Action.ASK_FOR_INFO, reason="issue_unclear", order_id=order.id)

    days_since_delivery = (today - shipment.delivered_at).days
    if days_since_delivery > config.RETURN_WINDOW_DAYS:
        return Decision(action=Action.DECLINE, reason="outside_return_window", order_id=order.id)

    chosen, unknown = _select(order, facts.skus)
    if unknown:
        return Decision(action=Action.ASK_FOR_INFO, reason="item_not_on_order", order_id=order.id)
    lines = _refund_lines(chosen)
    if not lines:
        return Decision(action=Action.DECLINE, reason="already_refunded", order_id=order.id)

    if facts.issue == "changed_mind":
        # Refunded once the item comes back, so no money moves now.
        return Decision(action=Action.RETURN_LABEL, reason="change_of_mind_return", order_id=order.id, lines=lines)

    return _approval_check(
        Decision(action=Action.REFUND, reason=facts.issue, order_id=order.id, lines=lines),
        recent_refunded_orders,
    )


def _is_lost(order: Order, today: date) -> bool:
    s = order.shipment
    return s is not None and s.status == "in_transit" and (today - s.shipped_at).days > config.LOST_AFTER_DAYS


def _lost_parcel_refund(order: Order, recent_refunded_orders: int) -> Decision:
    lines = _refund_lines(order.lines)
    if not lines:
        return Decision(action=Action.DECLINE, reason="already_refunded", order_id=order.id)
    return _approval_check(
        Decision(action=Action.REFUND, reason="lost_in_transit", order_id=order.id, lines=lines),
        recent_refunded_orders,
    )


def _approval_check(decision: Decision, recent_refunded_orders: int) -> Decision:
    if decision.amount > config.AUTO_REFUND_LIMIT:
        return decision.model_copy(update={"needs_approval": True, "approval_reason": "over_auto_refund_limit"})
    if recent_refunded_orders >= config.RISK_REFUND_COUNT:
        return decision.model_copy(update={"needs_approval": True, "approval_reason": "frequent_refunds"})
    return decision


def _select(order: Order, skus: list[str]) -> tuple[list[Line], list[str]]:
    """The order lines the customer means. No SKUs named means the whole order."""
    if not skus:
        return order.lines, []
    wanted = {s.strip().upper() for s in skus}
    chosen = [line for line in order.lines if line.sku in wanted]
    unknown = sorted(wanted - {line.sku for line in order.lines})
    return chosen, unknown


def _refund_lines(lines: list[Line]) -> list[RefundLine]:
    """What can still be refunded on these lines: price paid minus anything already refunded."""
    return [RefundLine(sku=l.sku, name=l.name, amount=l.refundable) for l in lines if l.refundable > 0]
