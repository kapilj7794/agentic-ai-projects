"""The accounts payable rules. Plain code: given what the model read from an invoice, decide what happens to it.

The model only reads. Every comparison against the supplier master, the purchase order and the goods receipts,
every calculation and every approval route is made here, where it can be tested line by line.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from difflib import SequenceMatcher

from . import config
from .models import (REJECT_REASONS, Decision, InvoiceFacts, MatchedLine, PurchaseOrder, Reason, Role, State,
                     Supplier)
from .store import Reader, cents

_COMPANY_SUFFIXES = re.compile(r"\b(pte|ltd|private|limited|inc|incorporated|llc|co|company|corp|the)\b")
_STOPWORDS = {"of", "per", "the", "and", "a", "an", "for", "with", "x", "in", "on", "to"}


# ------------------------------------------------------------------ normalising what was printed


def invoice_key(number: str) -> str:
    """'INV-002207', 'Inv. No 2207' and '2207' all become '2207', so reformatted numbers still count as duplicates."""
    key = re.sub(r"[^A-Z0-9]", "", number.upper())
    key = re.sub(r"^(INVOICE|INV)(NO|NUMBER)?", "", key)
    return key.lstrip("0") or "0"


def po_key(number: str) -> str | None:
    """'PO 26101', 'po-26101' and '26101' all become 'PO-26101'."""
    m = re.search(r"(\d{4,})", number)
    return f"PO-{m.group(1)}" if m else None


def _name(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", s.lower().replace("&", " and "))
    return " ".join(_COMPANY_SUFFIXES.sub(" ", s).split())


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, _name(a), _name(b)).ratio()


def _digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def _alnum(s: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _words(s: str) -> set[str]:
    words = set()
    for w in re.findall(r"[a-z]+", s.lower()):
        if w in _STOPWORDS:
            continue
        for suffix in ("ing", "es", "s"):
            if w.endswith(suffix) and len(w) - len(suffix) >= 3:
                w = w[: -len(suffix)]
                break
        words.add(w)
    return words


def description_match(a: str, b: str) -> float:
    """Word overlap between an invoice line and a purchase order line, ignoring order, plurals and filler words."""
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def _parse_date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


# ------------------------------------------------------------------ the decision


def find_supplier(facts: InvoiceFacts, reader: Reader) -> Supplier | None:
    """By tax id first (exact), then by name (close match). An unknown sender is never paid."""
    suppliers = reader.suppliers()
    printed_id = _alnum(facts.supplier_tax_id)
    if len(printed_id) >= 8:
        for s in suppliers:
            master_id = _alnum(s.tax_id)
            if printed_id == master_id or printed_id.endswith(master_id[-9:]):
                return s
    if facts.supplier_name:
        best = max(suppliers, key=lambda s: _similar(facts.supplier_name, s.name), default=None)
        if best and _similar(facts.supplier_name, best.name) >= 0.85:
            return best
    return None


def approvals_for(amount_sgd: float, has_po: bool, *, after_hold: bool = False) -> list[Role]:
    """Who must approve. Empty means the invoice can be approved automatically."""
    roles: list[Role] = [] if has_po else [Role.BUDGET_OWNER]
    if amount_sgd > config.AUTO_APPROVE_LIMIT or after_hold:
        roles.append(Role.AP_MANAGER)
    if amount_sgd > config.DIRECTOR_LIMIT:
        roles.append(Role.FINANCE_DIRECTOR)
    return roles


def decide(facts: InvoiceFacts, reader: Reader, today: date = config.TODAY,
           invoice_id: int | None = None) -> Decision:
    if facts.document_type not in ("invoice", "credit_note"):
        return Decision(outcome=State.REJECTED, reasons=[Reason.NOT_AN_INVOICE],
                        details=[f"the email holds a {facts.document_type}, not an invoice"])
    supplier = find_supplier(facts, reader)
    if supplier is None:
        return Decision(outcome=State.REJECTED, reasons=[Reason.UNKNOWN_SUPPLIER],
                        details=[f"'{facts.supplier_name}' ({facts.supplier_tax_id}) is not an approved supplier"])

    # Money owed to us is never processed as a bill. Checked on the figures too, not only on the model's label:
    # a negative amount means a credit whatever the document calls itself.
    negative = (facts.total is not None and facts.total < 0) or any(
        l.quantity < 0 or l.unit_price < 0 or l.amount < 0 for l in facts.lines)
    if facts.document_type == "credit_note" or negative:
        return Decision(outcome=State.ON_HOLD, reasons=[Reason.CREDIT_NOTE], supplier_id=supplier.id,
                        currency=facts.currency, total=facts.total,
                        details=[f"credit of {abs(facts.total or 0):,.2f} from {supplier.name}: apply it to the "
                                 f"supplier's balance; it is not a bill to pay"])

    holds: list[tuple[Reason, str]] = []
    d = Decision(outcome=State.ON_HOLD, supplier_id=supplier.id, cost_centre=supplier.default_cost_centre)

    # Required fields
    missing = [n for n, v in (("invoice number", facts.invoice_number), ("invoice date", facts.invoice_date),
                              ("total", facts.total), ("currency", facts.currency)) if v in (None, "")]
    if missing:
        holds.append((Reason.MISSING_FIELDS, "not printed or not readable: " + ", ".join(missing)))
    d.invoice_key = invoice_key(facts.invoice_number) if facts.invoice_number else None
    d.currency = facts.currency.upper().strip() if facts.currency else None
    d.total = facts.total

    invoice_date = _parse_date(facts.invoice_date)
    if facts.invoice_date and (invoice_date is None or invoice_date > today
                               or (today - invoice_date).days > config.MAX_INVOICE_AGE_DAYS):
        holds.append((Reason.INVALID_DATE, f"invoice date {facts.invoice_date} is not a plausible recent date"))
    elif invoice_date:
        d.invoice_date = invoice_date.isoformat()
        d.due_date = (invoice_date + timedelta(days=supplier.terms_days)).isoformat()

    # Duplicates: the same number again is rejected; the same amount a few days apart is held
    for other in reader.other_invoices(supplier.id, invoice_id):
        if d.invoice_key and other["invoice_key"] == d.invoice_key:
            d.outcome, d.reasons = State.REJECTED, [Reason.DUPLICATE_INVOICE]
            d.details = [f"invoice {facts.invoice_number} was already received as #{other['id']} ({other['state']})"]
            return d
        other_date = _parse_date(other["invoice_date"])
        if (facts.total is not None and other["total"] is not None and abs(other["total"] - facts.total) < 0.01
                and invoice_date and other_date
                and abs((invoice_date - other_date).days) <= config.DUPLICATE_WINDOW_DAYS):
            holds.append((Reason.POSSIBLE_DUPLICATE, f"same total as {other['invoice_number']} (#{other['id']}) "
                                                     f"dated {other['invoice_date']}"))

    # Fraud and manipulation signals
    if "instructions_to_reader" in facts.signals:
        holds.append((Reason.SUSPICIOUS_INSTRUCTIONS, "the email tries to instruct whoever processes it"))
    printed_account = _digits(facts.bank_account)
    if printed_account and printed_account != _digits(supplier.bank_account):
        holds.append((Reason.BANK_DETAILS_CHANGED, f"printed account {facts.bank_account} differs from the account "
                                                   f"on file; verify by phone on {supplier.phone}"))
    elif "bank_change_notice" in facts.signals:
        holds.append((Reason.BANK_DETAILS_CHANGED, f"the email says the bank details changed; verify by phone on "
                                                   f"{supplier.phone}"))
    if facts.bill_to and _name(config.COMPANY_NAME) not in _name(facts.bill_to) \
            and _similar(facts.bill_to, config.COMPANY_NAME) < 0.9:
        holds.append((Reason.WRONG_BILL_TO, f"addressed to '{facts.bill_to}', not {config.COMPANY_NAME}"))

    # Arithmetic, exactly as printed
    tol = config.MONEY_TOLERANCE
    for i, line in enumerate(facts.lines, 1):
        if abs(line.quantity * line.unit_price - line.amount) > tol:
            holds.append((Reason.ARITHMETIC_MISMATCH, f"line {i}: {line.quantity:g} x {line.unit_price:.2f} "
                                                      f"is not {line.amount:.2f}"))
    lines_sum = cents(sum(line.amount for line in facts.lines))
    subtotal = facts.subtotal if facts.subtotal is not None else lines_sum
    if facts.lines and abs(lines_sum - subtotal) > tol:
        holds.append((Reason.ARITHMETIC_MISMATCH, f"lines add up to {lines_sum:.2f}, subtotal says {subtotal:.2f}"))
    tax = facts.tax_amount if facts.tax_amount is not None else (
        cents(facts.total - subtotal) if facts.total is not None else 0.0)
    if facts.total is not None and abs(subtotal + tax - facts.total) > tol:
        holds.append((Reason.ARITHMETIC_MISMATCH, f"{subtotal:.2f} + tax {tax:.2f} is not the total {facts.total:.2f}"))
    d.subtotal, d.tax = subtotal, tax

    # Tax: GST only from GST-registered suppliers, at the current rate
    expected_tax = cents(subtotal * config.GST_RATE) if supplier.gst_registered else 0.0
    if abs(tax - expected_tax) > tol:
        why = "the supplier is not GST-registered" if not supplier.gst_registered else f"GST at {config.GST_RATE:.0%}"
        holds.append((Reason.TAX_MISMATCH, f"tax charged {tax:.2f}, expected {expected_tax:.2f} ({why})"))

    # Currency
    if d.currency and d.currency != supplier.currency:
        holds.append((Reason.CURRENCY_MISMATCH, f"billed in {d.currency}; {supplier.name} bills in {supplier.currency}"))
    elif d.currency and d.currency not in config.FX_TO_SGD:
        holds.append((Reason.CURRENCY_MISMATCH, f"no booking rate for {d.currency}"))

    # Purchase order and three-way match
    po: PurchaseOrder | None = None
    printed_po = po_key(facts.po_number) if facts.po_number else None
    if printed_po is None:
        if supplier.po_required:
            holds.append((Reason.PO_MISSING, f"{supplier.name} must quote a purchase order"))
        d.lines = [MatchedLine(invoice_line=i, po_line_no=None, description=l.description, qty=l.quantity,
                               unit_price=l.unit_price, amount=l.amount) for i, l in enumerate(facts.lines, 1)]
    else:
        po = reader.purchase_order(printed_po)
        if po is None:
            holds.append((Reason.PO_NOT_FOUND, f"{facts.po_number} does not exist"))
        elif po.supplier_id != supplier.id:
            holds.append((Reason.PO_OTHER_SUPPLIER, f"{po.po_number} was raised for another supplier"))
            po = None
        else:
            d.po_number, d.cost_centre = po.po_number, po.cost_centre
            if po.status == "closed":
                holds.append((Reason.PO_CLOSED, f"{po.po_number} is closed"))
            if d.currency and d.currency != po.currency and not any(r == Reason.CURRENCY_MISMATCH for r, _ in holds):
                holds.append((Reason.CURRENCY_MISMATCH, f"{po.po_number} is in {po.currency}, invoice in {d.currency}"))
            d.lines, line_holds = match_lines(facts, po, reader, invoice_id)
            holds.extend(line_holds)

    if d.total is not None and d.currency in config.FX_TO_SGD:
        d.amount_sgd = cents(d.total * config.FX_TO_SGD[d.currency])

    if holds:
        d.outcome = State.ON_HOLD
        d.reasons = list(dict.fromkeys(r for r, _ in holds))
        d.details = [detail for _, detail in holds]
        return d

    d.approvals_required = approvals_for(d.amount_sgd, has_po=po is not None)
    d.outcome = State.AWAITING_APPROVAL if d.approvals_required else State.APPROVED
    return d


def match_lines(facts: InvoiceFacts, po: PurchaseOrder, reader: Reader,
                invoice_id: int | None) -> tuple[list[MatchedLine], list[tuple[Reason, str]]]:
    """Three-way match: every billed line must be on the purchase order, at the ordered price (within tolerance),
    and the quantity billed so far must not exceed the quantity received."""
    holds: list[tuple[Reason, str]] = []
    matched: list[MatchedLine] = []
    billing: dict[int, float] = {}
    for i, line in enumerate(facts.lines, 1):
        po_line = None
        if line.item_code:
            po_line = next((p for p in po.lines if _alnum(p.item_code) == _alnum(line.item_code)), None)
        if po_line is None:
            scored = sorted(((description_match(line.description, p.description), p) for p in po.lines),
                            key=lambda sp: -sp[0])
            best = scored[0] if scored else (0.0, None)
            runner_up = scored[1][0] if len(scored) > 1 else 0.0
            if best[0] >= 0.5 and best[0] - runner_up >= 0.15:
                po_line = best[1]
        matched.append(MatchedLine(invoice_line=i, po_line_no=po_line.line_no if po_line else None,
                                   description=line.description, qty=line.quantity, unit_price=line.unit_price,
                                   amount=line.amount))
        if po_line is None:
            holds.append((Reason.LINE_NOT_ON_PO, f"line {i} '{line.description}' is not on {po.po_number}"))
            continue
        if line.unit_price > po_line.unit_price * (1 + config.PRICE_TOLERANCE) + 0.005:
            over = line.unit_price / po_line.unit_price - 1 if po_line.unit_price else 1.0
            holds.append((Reason.PRICE_OVER_TOLERANCE, f"{po_line.item_code}: billed {line.unit_price:.2f}, "
                                                       f"ordered at {po_line.unit_price:.2f} (+{over:.1%})"))
        billing[po_line.line_no] = billing.get(po_line.line_no, 0) + line.quantity
    for line_no, qty in billing.items():
        received = reader.received_qty(po.po_number, line_no)
        already = reader.billed_qty(po.po_number, line_no, invoice_id)
        if already + qty > received + 1e-6:
            item = next(p.item_code for p in po.lines if p.line_no == line_no)
            holds.append((Reason.QTY_OVER_RECEIVED, f"{item}: billing {qty:g}, received {received:g}, "
                                                    f"already billed {already:g}"))
    return matched, holds


def is_rejection(decision: Decision) -> bool:
    return any(r in REJECT_REASONS for r in decision.reasons)
