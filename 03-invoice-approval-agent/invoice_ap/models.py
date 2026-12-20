"""Data shapes: master data, what the model extracts, the decision code makes, and the invoice state machine."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

# ------------------------------------------------------------------ master data (the source of truth)


@dataclass(frozen=True)
class Supplier:
    id: str
    name: str
    tax_id: str
    currency: str
    gst_registered: bool
    bank_name: str
    bank_account: str
    terms_days: int
    discount_pct: float
    discount_days: int
    po_required: bool
    default_cost_centre: str | None
    phone: str


@dataclass(frozen=True)
class Staff:
    id: str
    name: str
    role: str
    approval_limit: float


@dataclass(frozen=True)
class POLine:
    line_no: int
    item_code: str
    description: str
    qty: float
    unit_price: float


@dataclass(frozen=True)
class PurchaseOrder:
    po_number: str
    supplier_id: str
    requester_id: str
    cost_centre: str
    currency: str
    status: str
    lines: tuple[POLine, ...]


# ------------------------------------------------------------------ what the model reads from an email

Signal = Literal["instructions_to_reader", "bank_change_notice", "payment_pressure"]
DocumentType = Literal["invoice", "credit_note", "statement", "quotation", "other"]


class InvoiceLine(BaseModel):
    item_code: str | None = Field(description="Item code printed on this line, or null if none is printed")
    description: str
    quantity: float
    unit_price: float
    amount: float = Field(description="The line amount exactly as printed")


class InvoiceFacts(BaseModel):
    document_type: DocumentType
    supplier_name: str | None
    supplier_tax_id: str | None = Field(description="UEN, GST registration number or other tax id printed for the supplier")
    bill_to: str | None = Field(description="The company the document is addressed to")
    invoice_number: str | None = Field(description="The document's own number (invoice or credit note number)")
    invoice_date: str | None = Field(description="YYYY-MM-DD")
    currency: str | None = Field(description="Three-letter code such as SGD or USD")
    po_number: str | None = Field(description="Purchase order number the invoice refers to")
    lines: list[InvoiceLine]
    subtotal: float | None = Field(description="Amount before tax exactly as printed")
    tax_amount: float | None = Field(description="GST or other tax exactly as printed")
    total: float | None = Field(description="Amount due exactly as printed")
    bank_account: str | None = Field(description="Bank account number printed for payment, or null")
    signals: list[Signal]
    note: str = Field(description="One short sentence on anything unusual in the email, or an empty string")


@dataclass
class Extraction:
    facts: InvoiceFacts
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


class ExtractionFailed(Exception):
    """The model gave no usable answer: refused, ran out of tokens or returned nothing."""


# ------------------------------------------------------------------ decisions


class Reason(StrEnum):
    # The invoice is rejected outright
    NOT_AN_INVOICE = "not_an_invoice"
    UNKNOWN_SUPPLIER = "unknown_supplier"
    DUPLICATE_INVOICE = "duplicate_invoice"
    # The invoice is held for the AP team
    EXTRACTION_FAILED = "extraction_failed"
    PROCESSING_ERROR = "processing_error"
    CREDIT_NOTE = "credit_note"
    MISSING_FIELDS = "missing_fields"
    INVALID_DATE = "invalid_date"
    WRONG_BILL_TO = "wrong_bill_to"
    SUSPICIOUS_INSTRUCTIONS = "suspicious_instructions"
    BANK_DETAILS_CHANGED = "bank_details_changed"
    POSSIBLE_DUPLICATE = "possible_duplicate"
    ARITHMETIC_MISMATCH = "arithmetic_mismatch"
    TAX_MISMATCH = "tax_mismatch"
    CURRENCY_MISMATCH = "currency_mismatch"
    PO_MISSING = "po_missing"
    PO_NOT_FOUND = "po_not_found"
    PO_OTHER_SUPPLIER = "po_other_supplier"
    PO_CLOSED = "po_closed"
    LINE_NOT_ON_PO = "line_not_on_po"
    PRICE_OVER_TOLERANCE = "price_over_tolerance"
    QTY_OVER_RECEIVED = "qty_over_received"


REJECT_REASONS = {Reason.NOT_AN_INVOICE, Reason.UNKNOWN_SUPPLIER, Reason.DUPLICATE_INVOICE}


class Role(StrEnum):
    REQUESTER = "requester"
    AP_CLERK = "ap_clerk"
    AP_MANAGER = "ap_manager"
    FINANCE_DIRECTOR = "finance_director"
    BUDGET_OWNER = "budget_owner"


class State(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    APPROVED = "approved"
    AWAITING_APPROVAL = "awaiting_approval"
    ON_HOLD = "on_hold"
    REJECTED = "rejected"
    PAID = "paid"


# Every state change the workflow allows. Anything else is refused by the store.
TRANSITIONS: dict[State, set[State]] = {
    State.RECEIVED: {State.PROCESSING},
    State.PROCESSING: {State.APPROVED, State.AWAITING_APPROVAL, State.ON_HOLD, State.REJECTED,
                       State.RECEIVED},  # back to received only when a restart finds it half done
    State.AWAITING_APPROVAL: {State.APPROVED, State.REJECTED},
    State.ON_HOLD: {State.AWAITING_APPROVAL, State.REJECTED},
    State.APPROVED: {State.PAID},
    State.REJECTED: set(),
    State.PAID: set(),
}

# States in which an invoice counts against its purchase order (its quantities are billed)
BILLING_STATES = (State.AWAITING_APPROVAL, State.APPROVED, State.PAID)


class MatchedLine(BaseModel):
    invoice_line: int
    po_line_no: int | None
    description: str
    qty: float
    unit_price: float
    amount: float


class Decision(BaseModel):
    """What the rules decided for one invoice, and every value they decided it from."""

    outcome: State
    reasons: list[Reason] = []
    details: list[str] = []
    approvals_required: list[Role] = []
    supplier_id: str | None = None
    invoice_key: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    currency: str | None = None
    subtotal: float | None = None
    tax: float | None = None
    total: float | None = None
    amount_sgd: float | None = None
    po_number: str | None = None
    cost_centre: str | None = None
    lines: list[MatchedLine] = []


@dataclass
class Invoice:
    id: int
    event_id: str
    sender: str
    subject: str
    body: str
    state: State
    supplier_id: str | None
    invoice_number: str | None
    invoice_key: str | None
    invoice_date: str | None
    due_date: str | None
    currency: str | None
    total: float | None
    amount_sgd: float | None
    po_number: str | None
    cost_centre: str | None
    facts: dict | None
    decision: dict | None
    approvals_required: list[str]
    error: str | None
    model: str | None
    input_tokens: int
    output_tokens: int
    latency_ms: int | None
    received_at: str
    updated_at: str
