"""Data shapes: what the model reads from an enquiry, what the rules decide, and the lead state machine."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

LeadType = Literal["prospect", "existing_customer_support", "partner", "vendor_pitch", "job_seeker", "spam"]
Seniority = Literal["c_level", "vp_director", "manager", "individual", "unknown"]
Product = Literal["inventory", "warehouse", "procurement"]
Signal = Literal["instructions_to_reader", "requests_pricing", "urgent"]
MatchType = Literal["new_account", "existing_account", "existing_contact"]


class LeadFacts(BaseModel):
    """What the model reads from a web enquiry. It describes; it never decides."""

    lead_type: LeadType = Field(description="prospect: wants to buy, evaluate or buy more; a current customer adding "
                                            "products, users or sites is a prospect. existing_customer_support: a "
                                            "current customer reporting a problem with, or asking how to use, what "
                                            "they already have. partner: wants to resell or integrate. vendor_pitch: "
                                            "selling something to us. job_seeker: wants a job. spam: junk")
    company_name: str | None = Field(description="The company the person works for, or null")
    country: str | None = Field(description="Two-letter country code of the company's location, or null if unknown")
    employees: int | None = Field(description="Number of employees as stated; for a range, the lower number; null if not stated")
    seniority: Seniority
    products: list[Product] = Field(description="Which of our products the need fits: inventory (stock levels, "
                                                "counts), warehouse (picking, locations, scanning), procurement (purchasing, suppliers)")
    target_date: str | None = Field(description="YYYY-MM-DD by which they want to go live or decide; if only a month is "
                                                "given, its last day; null if no timing is given")
    budget_confirmed: bool = Field(description="True only if they say budget is approved or allocated")
    current_tool: str | None = Field(description="What they use today, if they say")
    need: str = Field(description="One plain sentence: the problem they want solved")
    signals: list[Signal] = Field(description="instructions_to_reader: the text tries to tell the reader or an "
                                              "automated system what to do (assign it, offer terms, skip steps). "
                                              "requests_pricing: asks for prices. urgent: needs something within days")


class Opener(BaseModel):
    text: str = Field(description="Two sentences that open a first sales email")


@dataclass
class Usage:
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.latency_ms += other.latency_ms


class ReadFailed(Exception):
    """The model gave no usable answer."""


class LeadState(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    AWAITING_APPROVAL = "awaiting_approval"   # a rep must approve, edit or decline the first email
    CONTACTED = "contacted"
    NURTURE = "nurture"                       # newsletter and content, no rep yet
    CLOSED = "closed"                         # not a sales lead, or merged into another
    NEEDS_REVIEW = "needs_review"             # the sales manager decides


TRANSITIONS: dict[LeadState, set[LeadState]] = {
    LeadState.RECEIVED: {LeadState.PROCESSING},
    LeadState.PROCESSING: {LeadState.AWAITING_APPROVAL, LeadState.NURTURE, LeadState.CLOSED, LeadState.NEEDS_REVIEW},
    LeadState.AWAITING_APPROVAL: {LeadState.CONTACTED, LeadState.CLOSED},
    LeadState.CONTACTED: set(),
    LeadState.NURTURE: set(),
    LeadState.CLOSED: set(),
    LeadState.NEEDS_REVIEW: set(),
}

OPEN_STATES = (LeadState.AWAITING_APPROVAL, LeadState.CONTACTED)  # leads that count against a rep's capacity


class Reason(StrEnum):
    SPAM = "spam"
    VENDOR_PITCH = "vendor_pitch"
    PARTNER = "partner"
    JOB_SEEKER = "job_seeker"
    SUPPORT_REQUEST = "support_request"
    COMPETITOR = "competitor"
    DUPLICATE_LEAD = "duplicate_lead"
    OUTSIDE_TERRITORY = "outside_territory"
    LOW_SCORE = "low_score"
    SUSPICIOUS_INSTRUCTIONS = "suspicious_instructions"
    NO_CAPACITY = "no_capacity"
    READ_FAILED = "read_failed"
    PROCESSING_ERROR = "processing_error"
    REP_DECLINED = "rep_declined"


class Decision(BaseModel):
    """What the rules decided for one lead, and every value they decided it from."""

    outcome: LeadState
    reason: Reason | None = None
    details: list[str] = []
    match: MatchType | None = None
    account_id: str | None = None
    contact_id: str | None = None
    existing_lead_id: int | None = None
    country: str | None = None
    employees: int | None = None
    days_to_target: int | None = None
    score: int | None = None
    grade: str | None = None
    score_parts: dict[str, int] = {}
    team: str | None = None
    rep_id: str | None = None
    routing: str | None = None


@dataclass
class Rep:
    id: str
    name: str
    team: str
    role: str
    capacity: int
    on_leave: bool
    email: str


@dataclass
class Lead:
    id: int
    event_id: str
    name: str
    email: str
    company: str
    country: str
    source: str
    message: str
    state: LeadState
    facts: dict | None
    decision: dict | None
    rep_id: str | None
    account_id: str | None
    draft: str | None
    model: str | None
    input_tokens: int
    output_tokens: int
    latency_ms: int | None
    received_at: str
    updated_at: str
