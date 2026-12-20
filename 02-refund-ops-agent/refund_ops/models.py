"""Data shapes shared by the workflow: store records, the agent's output, decisions and ticket states."""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- store records


class Customer(BaseModel):
    id: str
    name: str
    email: str

    @property
    def first_name(self) -> str:
        return self.name.split()[0]


class Line(BaseModel):
    sku: str
    name: str
    qty: int
    unit_price: float
    refunded: float = 0.0

    @property
    def total(self) -> float:
        return round(self.qty * self.unit_price, 2)

    @property
    def refundable(self) -> float:
        return round(self.total - self.refunded, 2)


class Shipment(BaseModel):
    carrier: str
    tracking_number: str
    status: Literal["in_transit", "delivered"]
    shipped_at: date
    delivered_at: date | None


class Order(BaseModel):
    id: str
    customer_id: str
    placed_at: date
    status: Literal["unfulfilled", "fulfilled", "cancelled"]
    lines: list[Line]
    shipment: Shipment | None

    @property
    def total(self) -> float:
        return round(sum(line.total for line in self.lines), 2)


# ---------------------------------------------------------------- what the agent extracts

Intent = Literal["refund_request", "where_is_my_order", "cancel_order", "other"]
Issue = Literal["damaged", "defective", "wrong_item", "not_received", "changed_mind", "none"]
Signal = Literal["legal_threat", "chargeback_threat", "suspicious_instructions"]


class TicketFacts(BaseModel):
    """The triage agent's only output. Fixed value sets wherever possible, so code can act on it."""

    intent: Intent
    issue: Issue = Field(description="What went wrong, for refund requests; 'none' otherwise")
    order_id: str | None = Field(description="Order id confirmed with a tool, or null if it could not be pinned down")
    skus: list[str] = Field(description="SKUs the request is about; empty if it is about the whole order")
    escalation_signals: list[Signal]
    missing_info: str | None = Field(
        description="If the order could not be identified, one short question for the customer; otherwise null"
    )
    summary: str = Field(description="One sentence describing the case for a human reviewer")


class Extraction(BaseModel):
    facts: TicketFacts
    llm_requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


# ---------------------------------------------------------------- decisions


class Action(StrEnum):
    REFUND = "refund"
    CANCEL_ORDER = "cancel_order"
    SHARE_TRACKING = "share_tracking"
    RETURN_LABEL = "return_label"
    DECLINE = "decline"
    ASK_FOR_INFO = "ask_for_info"
    ESCALATE = "escalate"


class RefundLine(BaseModel):
    sku: str
    name: str
    amount: float


class Decision(BaseModel):
    """What the policy decided, and why. Money only ever moves on a decision like this."""

    action: Action
    reason: str
    order_id: str | None = None
    lines: list[RefundLine] = []
    needs_approval: bool = False
    approval_reason: str | None = None
    options: list[str] = []  # order ids to offer the customer when we have to ask which one they mean

    @property
    def amount(self) -> float:
        return round(sum(line.amount for line in self.lines), 2)


# ---------------------------------------------------------------- ticket lifecycle


class State(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    AWAITING_APPROVAL = "awaiting_approval"
    RESOLVED = "resolved"
    NEEDS_INFO = "needs_info"
    ESCALATED = "escalated"


# Every allowed move. Anything else is a bug and is refused.
TRANSITIONS: dict[State, set[State]] = {
    State.RECEIVED: {State.PROCESSING, State.ESCALATED},
    State.PROCESSING: {State.RESOLVED, State.AWAITING_APPROVAL, State.NEEDS_INFO, State.ESCALATED, State.RECEIVED},
    State.AWAITING_APPROVAL: {State.RESOLVED},
    State.RESOLVED: set(),
    State.NEEDS_INFO: set(),
    State.ESCALATED: set(),
}

# States in which the worker has finished with a ticket (a person may still act on it).
SETTLED_STATES = {State.RESOLVED, State.NEEDS_INFO, State.ESCALATED, State.AWAITING_APPROVAL}


class Ticket(BaseModel):
    id: int
    event_id: str
    from_email: str
    subject: str
    body: str
    state: State
    attempts: int
    facts: TicketFacts | None
    decision: Decision | None
    reply: str | None
    error: str | None
    latency_ms: int | None
    llm_requests: int
    input_tokens: int
    output_tokens: int
    reviewed_by: str | None
    received_at: str
    updated_at: str
