import pytest

from invoice_ap import seed
from invoice_ap.models import Extraction, InvoiceFacts, InvoiceLine
from invoice_ap.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "ap.db", payments_dir=tmp_path / "payments")
    seed.build(s, background_pos=3)
    return s


def line(code, desc, qty, price, amount=None):
    return InvoiceLine(item_code=code, description=desc, quantity=qty, unit_price=price,
                       amount=round(qty * price, 2) if amount is None else amount)


def make_facts(**overrides) -> InvoiceFacts:
    """A clean invoice from Lumen Office Supplies against PO-26101 (fully received). Override to break it."""
    base = dict(
        document_type="invoice", supplier_name="Lumen Office Supplies Pte Ltd", supplier_tax_id="201534781K",
        bill_to="Kestrel Home Retail Pte Ltd", invoice_number="LOS-10488", invoice_date="2026-12-09",
        currency="SGD", po_number="PO-26101",
        lines=[line("LOS-A4-80", "A4 copier paper 80gsm, box of 5 reams", 12, 32.50),
               line("LOS-PEN-BL", "Ballpoint pens, blue, box of 50", 4, 18.90)],
        subtotal=465.60, tax_amount=41.90, total=507.50, bank_account="072-118934-5", signals=[], note="")
    return InvoiceFacts(**{**base, **overrides})


def priced(lines, gst=0.09, **overrides) -> InvoiceFacts:
    """make_facts with the given lines and consistent subtotal, tax and total."""
    subtotal = round(sum(l.amount for l in lines), 2)
    tax = round(subtotal * gst, 2)
    return make_facts(lines=lines, subtotal=subtotal, tax_amount=tax, total=round(subtotal + tax, 2), **overrides)


class FakeExtractor:
    """Stands in for the model: returns fixed facts, or raises."""

    def __init__(self, facts: InvoiceFacts | None = None, error: Exception | None = None):
        self.facts = facts
        self.error = error
        self.calls = 0

    async def __call__(self, sender, subject, body) -> Extraction:
        self.calls += 1
        if self.error:
            raise self.error
        return Extraction(facts=self.facts, model="claude-haiku-5-5", input_tokens=900, output_tokens=300, latency_ms=1200)
