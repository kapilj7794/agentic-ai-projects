"""The ticket workflow: an explicit state machine with one AI step in it.

    received -> processing -> resolved            (refund paid, order cancelled, tracking shared, declined...)
                           -> awaiting_approval   -> resolved   (a person approves or rejects)
                           -> needs_info          (we asked the customer a question)
                           -> escalated           (a person takes over)
    processing -> received  when an attempt fails and will be retried

The only model call is the extractor. Everything after it is code: the policy decides, the store moves money
inside the same transaction that records the new state, and replies come from templates.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Awaitable, Callable

from . import config, policy, replies
from .models import Action, Customer, Decision, Extraction, State, Ticket
from .store import InvalidTransition, MoneyMove, RefundRejected, Store

Extractor = Callable[[Ticket, Customer], Awaitable[Extraction]]


def accept_ticket(store: Store, event_id: str, from_email: str, subject: str, body: str) -> int | None:
    """Intake for the webhook and the evals. Returns None for an event we have already received."""
    return store.create_ticket(event_id, from_email, subject, body)


async def process_ticket(store: Store, ticket_id: int, extractor: Extractor, today: date = config.TODAY) -> State:
    ticket = store.get_ticket(ticket_id)
    store.transition(ticket_id, State.PROCESSING, f"attempt {ticket.attempts + 1}", attempts=ticket.attempts + 1)
    started = time.perf_counter()

    customer = store.customer_by_email(ticket.from_email)
    if customer is None:
        # Unknown sender: no account data may be shown or changed, and no model call is needed.
        extraction, order = None, None
        decision = Decision(action=Action.ASK_FOR_INFO, reason="unknown_sender")
    else:
        extraction = await extractor(ticket, customer)
        facts = extraction.facts
        # Re-check the agent's order id against the sender's account. Its word is not enough.
        order = store.get_order(facts.order_id, customer.id) if facts.order_id else None
        recent = store.recent_refunded_orders(customer.id, today, config.RISK_LOOKBACK_DAYS)
        decision = policy.ambiguous_order(
            facts, f"{ticket.subject}\n{ticket.body}", store.list_orders(customer.id)
        ) or policy.decide(facts, order, recent, today)
        if decision.reason == "order_ambiguous":
            order = None

    facts = extraction.facts if extraction else None
    usage = dict(
        llm_requests=extraction.llm_requests if extraction else 0,
        input_tokens=extraction.input_tokens if extraction else 0,
        output_tokens=extraction.output_tokens if extraction else 0,
    )
    to_state, money = _outcome(decision, customer)
    try:
        store.transition(
            ticket_id,
            to_state,
            decision.reason + (f" (approval: {decision.approval_reason})" if decision.needs_approval else ""),
            money=money,
            today=today,
            facts=facts,
            decision=decision,
            reply=replies.render(decision, customer, order, facts),
            error=None,
            latency_ms=round((time.perf_counter() - started) * 1000),
            **usage,
        )
    except RefundRejected as exc:
        # The store's guard refused the money move, so the policy and the data disagree. Retrying would fail
        # the same way: hand it to a person with the reason, and move no money.
        blocked = Decision(action=Action.ESCALATE, reason="refund_blocked_by_guard", order_id=decision.order_id)
        store.transition(
            ticket_id,
            State.ESCALATED,
            f"refund blocked: {exc}",
            facts=facts,
            decision=blocked,
            reply=replies.render(blocked, customer, order, facts),
            error=f"RefundRejected: {exc}",
            latency_ms=round((time.perf_counter() - started) * 1000),
            **usage,
        )
        return State.ESCALATED
    return to_state


def _outcome(decision: Decision, customer: Customer | None) -> tuple[State, MoneyMove | None]:
    if decision.action == Action.ASK_FOR_INFO:
        return State.NEEDS_INFO, None
    if decision.action == Action.ESCALATE:
        return State.ESCALATED, None
    if decision.needs_approval:
        return State.AWAITING_APPROVAL, None
    if decision.action in (Action.REFUND, Action.CANCEL_ORDER):
        move = MoneyMove(
            order_id=decision.order_id,
            customer_id=customer.id,
            lines=decision.lines,
            cancel_order=decision.action == Action.CANCEL_ORDER,
        )
        return State.RESOLVED, move
    return State.RESOLVED, None


def record_failure(store: Store, ticket_id: int, error: str, final: bool) -> None:
    """A processing attempt failed. Put the ticket back for a retry, or hand it to a person for good."""
    ticket = store.get_ticket(ticket_id)
    if ticket.state == State.PROCESSING:
        store.transition(ticket_id, State.RECEIVED, f"attempt {ticket.attempts} failed: {error}", error=error)
    if final:
        decision = Decision(action=Action.ESCALATE, reason="processing_failed")
        customer = store.customer_by_email(ticket.from_email)
        store.transition(
            ticket_id,
            State.ESCALATED,
            f"gave up after {ticket.attempts} attempts",
            decision=decision,
            reply=replies.render(decision, customer, None, None),
            error=error,
        )


# ---------------------------------------------------------------- human review


def approve(store: Store, ticket_id: int, reviewer: str, today: date = config.TODAY) -> State:
    ticket = _awaiting(store, ticket_id)
    customer = store.customer_by_email(ticket.from_email)
    decision = ticket.decision.model_copy(update={"needs_approval": False})
    order = store.get_order(decision.order_id, customer.id)
    store.transition(
        ticket_id,
        State.RESOLVED,
        f"approved by {reviewer}",
        money=MoneyMove(order_id=decision.order_id, customer_id=customer.id, lines=decision.lines),
        today=today,
        decision=decision,
        reply=replies.render(decision, customer, order, ticket.facts),
        reviewed_by=reviewer,
    )
    return State.RESOLVED


def reject(store: Store, ticket_id: int, reviewer: str, note: str = "") -> State:
    ticket = _awaiting(store, ticket_id)
    customer = store.customer_by_email(ticket.from_email)
    decision = Decision(action=Action.DECLINE, reason="rejected_by_reviewer", order_id=ticket.decision.order_id)
    store.transition(
        ticket_id,
        State.RESOLVED,
        f"rejected by {reviewer}" + (f": {note}" if note else ""),
        decision=decision,
        reply=replies.render(decision, customer, None, ticket.facts),
        reviewed_by=reviewer,
    )
    return State.RESOLVED


def _awaiting(store: Store, ticket_id: int) -> Ticket:
    ticket = store.get_ticket(ticket_id)
    if ticket.state != State.AWAITING_APPROVAL:
        raise InvalidTransition(f"ticket {ticket_id} is {ticket.state}, not awaiting approval")
    return ticket
