"""Builds the demo company's AP database: suppliers, staff, cost centres, purchase orders, goods receipts and a little
invoice history. Fixed seed, so every run (and every eval) starts from the same books.

Run:  python -m invoice_ap.seed
"""

from __future__ import annotations

import json
import random
from datetime import date, timedelta

from . import config
from .models import Decision, MatchedLine, State
from .policy import invoice_key
from .store import AP_ACCOUNT, BANK_ACCOUNT, Store, cents

SUPPLIERS = [
    # id, name, tax id, currency, GST registered, bank, account, terms, discount %, discount days, PO required, default cost centre, phone
    ("S01", "Lumen Office Supplies Pte Ltd", "201534781K", "SGD", 1, "DBS Bank", "072-118934-5", 30, 0.02, 10, 1, None, "+65 6312 4410"),
    ("S02", "Pixel Peak Technologies Pte Ltd", "201709925M", "SGD", 1, "OCBC Bank", "501-223871-001", 30, 0, 0, 1, None, "+65 6745 2208"),
    ("S03", "Harbour Facilities Services Pte Ltd", "200912338R", "SGD", 1, "UOB", "381-302-917-4", 14, 0, 0, 1, None, "+65 6278 9031"),
    ("S04", "Brightside Marketing Pte Ltd", "201926473E", "SGD", 1, "DBS Bank", "072-664210-3", 30, 0, 0, 1, None, "+65 6223 7714"),
    ("S05", "Orchid Packaging Pte Ltd", "201188652W", "SGD", 1, "Maybank", "04-118892-017", 45, 0, 0, 1, None, "+65 6861 3350"),
    ("S06", "Pacific Cloud Inc.", "EIN 84-3920175", "USD", 0, "First Harbor Bank", "4410 0921 7735", 30, 0, 0, 1, None, "+1 415 555 0142"),
    ("S07", "Straits Power & Utilities Pte Ltd", "199802215C", "SGD", 1, "OCBC Bank", "501-778120-002", 14, 0, 0, 0, "FAC", "+65 6555 0100"),
    ("S08", "Keystone Logistics Pte Ltd", "201455320D", "SGD", 1, "UOB", "381-559-203-8", 30, 0, 0, 1, None, "+65 6543 1187"),
    ("S09", "Evergreen Cleaning Services", "53312245B", "SGD", 0, "POSB", "188-44021-6", 14, 0, 0, 1, None, "+65 9123 4471"),
    ("S10", "Teakwood Furniture Pte Ltd", "201630098H", "SGD", 1, "DBS Bank", "072-330981-4", 30, 0, 0, 1, None, "+65 6466 2290"),
]

STAFF = [
    # id, name, role, approval limit (SGD)
    ("U01", "Mei Ling Tan", "requester", 5_000),       # operations lead; budget owner of ADM and OPS
    ("U02", "Arjun Nair", "requester", 5_000),          # IT lead; budget owner of IT
    ("U03", "Siti Rahman", "ap_manager", 10_000),
    ("U04", "David Koh", "finance_director", 250_000),
    ("U05", "Hannah Lim", "requester", 5_000),          # facilities manager; budget owner of FAC
    ("U06", "Ravi Kumar", "ap_manager", 10_000),        # also raised PO-26102, so cannot approve its invoice
    ("U07", "Grace Teo", "ap_clerk", 0),
    ("U08", "Nurul Huda", "requester", 5_000),          # marketing lead; budget owner of MKT
]

COST_CENTRES = [
    ("ADM", "Administration", "6200 Office Supplies", "U01"),
    ("IT", "Information Technology", "6100 IT Equipment and Services", "U02"),
    ("FAC", "Facilities", "6300 Facilities and Utilities", "U05"),
    ("MKT", "Marketing", "6400 Marketing", "U08"),
    ("OPS", "Operations", "5100 Packaging and Logistics", "U01"),
]

ITEMS = {
    "LOS-A4-80": "A4 copier paper 80gsm, box of 5 reams", "LOS-PEN-BL": "Ballpoint pens, blue, box of 50",
    "LOS-TONER": "Laser toner cartridge, black", "LOS-NOTE": "A5 notebooks, pack of 10",
    "LOS-ENV": "C4 envelopes, box of 250", "LOS-STAPLE": "Heavy-duty stapler", "LOS-CLIP": "Binder clips, assorted, box",
    "PPT-MON24": "24-inch IPS monitor", "PPT-DOCK": "USB-C docking station", "PPT-KB": "Wireless keyboard and mouse set",
    "PPT-LT14": "14-inch business laptop, 16GB RAM", "PPT-SETUP": "Laptop setup and imaging",
    "HFS-AC": "Aircon servicing, per unit", "HFS-FILT": "Aircon filter replacement",
    "HFS-PEST": "Pest control treatment, quarterly", "HFS-DEEP": "Warehouse floor deep clean, per sqm",
    "BSM-BOOTH": "Trade show booth design", "BSM-SOCIAL": "Social media campaign management, December",
    "OP-BOX-M": "Shipping box, medium", "OP-BOX-L": "Shipping box, large", "OP-TAPE": "Packing tape 48mm x 66m",
    "OP-BUB": "Bubble wrap roll 1.2m x 100m",
    "PC-STD": "Cloud compute, standard plan, December 2026", "PC-BKP": "Backup storage 2TB, December 2026",
    "PC-GPU": "GPU compute hours",
    "KL-PAL": "Pallet delivery run, island-wide", "KL-LOCAL": "Local delivery, single drop",
    "EC-OFFICE": "Office cleaning, monthly",
    "TW-CHAIR": "Ergonomic office chair", "TW-DESK": "Height-adjustable standing desk", "TW-BKSH": "Bookshelf, 5-tier oak",
}

# Purchase orders the eval invoices refer to: (po, supplier, requester, cost centre, currency, status, created,
# [(item code, qty, unit price)], {line_no: qty received} for anything not received in full)
CASE_POS = [
    ("PO-26101", "S01", "U01", "ADM", "SGD", "open", "2026-11-25", [("LOS-A4-80", 12, 32.50), ("LOS-PEN-BL", 4, 18.90)], {}),
    ("PO-26102", "S02", "U06", "IT", "SGD", "open", "2026-11-18", [("PPT-MON24", 12, 289.00), ("PPT-DOCK", 4, 245.00)], {}),
    ("PO-26103", "S02", "U02", "IT", "SGD", "open", "2026-11-12", [("PPT-LT14", 10, 1390.00), ("PPT-SETUP", 10, 85.00)], {}),
    ("PO-26104", "S05", "U01", "OPS", "SGD", "open", "2026-11-20", [("OP-BOX-M", 2000, 0.78), ("OP-TAPE", 120, 2.40)], {}),
    ("PO-26105", "S08", "U01", "OPS", "SGD", "open", "2026-11-15", [("KL-PAL", 150, 42.00)], {1: 100}),
    ("PO-25190", "S03", "U05", "FAC", "SGD", "closed", "2026-10-02", [("HFS-AC", 15, 65.00), ("HFS-FILT", 15, 9.00)], {}),
    ("PO-26090", "S01", "U01", "ADM", "SGD", "open", "2026-11-20", [("LOS-TONER", 6, 98.00), ("LOS-NOTE", 4, 17.80)], {}),
    ("PO-26108", "S04", "U08", "MKT", "SGD", "open", "2026-11-10", [("BSM-BOOTH", 1, 1450.00)], {}),
    ("PO-26109", "S01", "U01", "ADM", "SGD", "open", "2026-11-28", [("LOS-STAPLE", 3, 42.00), ("LOS-CLIP", 5, 15.80)], {}),
    ("PO-26116", "S10", "U05", "FAC", "SGD", "open", "2026-11-19", [("TW-CHAIR", 6, 210.00)], {}),
    ("PO-26117", "S03", "U05", "FAC", "SGD", "open", "2026-11-21", [("HFS-AC", 8, 65.00), ("HFS-FILT", 8, 22.50)], {}),
    ("PO-26118", "S06", "U02", "IT", "USD", "open", "2026-11-30", [("PC-STD", 1, 950.00), ("PC-BKP", 1, 250.00)], {}),
    ("PO-26119", "S06", "U02", "IT", "USD", "open", "2026-11-30", [("PC-GPU", 40, 30.00)], {}),
    ("PO-26120", "S01", "U01", "ADM", "SGD", "open", "2026-11-27", [("LOS-ENV", 6, 36.00)], {}),
    ("PO-26121", "S03", "U05", "FAC", "SGD", "open", "2026-11-22", [("HFS-PEST", 1, 380.00), ("HFS-DEEP", 1200, 0.95)], {}),
    ("PO-26122", "S05", "U01", "OPS", "SGD", "open", "2026-11-24", [("OP-BUB", 100, 14.50)], {1: 60}),
    ("PO-26123", "S05", "U01", "OPS", "SGD", "open", "2026-11-05", [("OP-BOX-L", 3000, 1.10)], {1: 1500}),
    ("PO-26124", "S09", "U05", "FAC", "SGD", "open", "2026-11-26", [("EC-OFFICE", 1, 600.00)], {}),
    ("PO-26125", "S08", "U01", "OPS", "SGD", "open", "2026-11-26", [("KL-LOCAL", 18, 38.00)], {}),
    ("PO-26126", "S04", "U08", "MKT", "SGD", "open", "2026-11-29", [("BSM-SOCIAL", 1, 1200.00)], {}),
    ("PO-26127", "S05", "U01", "OPS", "SGD", "open", "2026-11-27", [("OP-TAPE", 200, 2.40)], {}),
    ("PO-26128", "S10", "U05", "FAC", "SGD", "open", "2026-11-23", [("TW-BKSH", 3, 180.00)], {}),
    ("PO-26129", "S02", "U02", "IT", "SGD", "open", "2026-11-26", [("PPT-KB", 10, 58.00)], {}),
    ("PO-26131", "S01", "U01", "ADM", "SGD", "open", "2026-12-01", [("LOS-NOTE", 10, 17.80)], {}),
    ("PO-26132", "S08", "U01", "OPS", "SGD", "open", "2026-12-02", [("KL-LOCAL", 6, 38.00)], {}),
]

# Invoices already in the books: (invoice number, supplier, PO, date, [(po line, qty)], state, paid on)
HISTORY = [
    ("HFS-2207", "S03", "PO-25190", "2026-10-28", [(1, 15), (2, 15)], State.PAID, "2026-11-11"),
    ("LOS-10425", "S01", "PO-26090", "2026-12-08", [(1, 6), (2, 4)], State.APPROVED, None),
    ("ORP-7781", "S05", "PO-26123", "2026-11-30", [(1, 1000)], State.APPROVED, None),
]

BACKGROUND_CATALOG = {
    "S01": ["LOS-A4-80", "LOS-PEN-BL", "LOS-TONER", "LOS-NOTE", "LOS-ENV"],
    "S02": ["PPT-MON24", "PPT-KB", "PPT-DOCK"],
    "S03": ["HFS-AC", "HFS-PEST"],
    "S05": ["OP-BOX-M", "OP-BOX-L", "OP-TAPE", "OP-BUB"],
    "S08": ["KL-PAL", "KL-LOCAL"],
    "S10": ["TW-CHAIR", "TW-DESK", "TW-BKSH"],
}
PRICES = {"LOS-A4-80": 32.50, "LOS-PEN-BL": 18.90, "LOS-TONER": 98.00, "LOS-NOTE": 17.80, "LOS-ENV": 36.00,
          "PPT-MON24": 289.00, "PPT-KB": 58.00, "PPT-DOCK": 245.00, "HFS-AC": 65.00, "HFS-PEST": 380.00,
          "OP-BOX-M": 0.78, "OP-BOX-L": 1.10, "OP-TAPE": 2.40, "OP-BUB": 14.50, "KL-PAL": 42.00, "KL-LOCAL": 38.00,
          "TW-CHAIR": 210.00, "TW-DESK": 520.00, "TW-BKSH": 180.00}
CENTRE_FOR = {"S01": ("ADM", "U01"), "S02": ("IT", "U02"), "S03": ("FAC", "U05"), "S05": ("OPS", "U01"),
              "S08": ("OPS", "U01"), "S10": ("FAC", "U05")}


def build(store: Store, background_pos: int = 20, seed: int = 42) -> None:
    store.init()
    cols = ["id", "name", "tax_id", "currency", "gst_registered", "bank_name", "bank_account", "terms_days",
            "discount_pct", "discount_days", "po_required", "default_cost_centre", "phone"]
    store.insert("suppliers", [dict(zip(cols, s)) for s in SUPPLIERS])
    store.insert("staff", [dict(zip(["id", "name", "role", "approval_limit"], s)) for s in STAFF])
    store.insert("cost_centres", [dict(zip(["code", "name", "gl_account", "budget_owner"], c)) for c in COST_CENTRES])

    pos, lines, receipts = [], [], []

    def add_po(po, supplier, requester, centre, currency, status, created, items, short):
        pos.append(dict(po_number=po, supplier_id=supplier, requester_id=requester, cost_centre=centre,
                        currency=currency, status=status, created_on=created))
        received_on = (date.fromisoformat(created) + timedelta(days=5)).isoformat()
        for n, (code, qty, price) in enumerate(items, 1):
            lines.append(dict(po_number=po, line_no=n, item_code=code, description=ITEMS[code], qty=qty, unit_price=price))
            got = short.get(n, qty)
            if got:
                receipts.append(dict(po_number=po, line_no=n, qty=got, received_on=received_on))

    for spec in CASE_POS:
        add_po(*spec)
    rng = random.Random(seed)
    for n in range(background_pos):
        supplier = rng.choice(sorted(BACKGROUND_CATALOG))
        centre, requester = CENTRE_FOR[supplier]
        codes = rng.sample(BACKGROUND_CATALOG[supplier], k=min(len(BACKGROUND_CATALOG[supplier]), rng.randint(1, 3)))
        items = [(c, rng.choice([2, 4, 5, 10, 20]) if PRICES[c] > 5 else rng.choice([500, 1000, 2000]), PRICES[c])
                 for c in codes]
        created = (date(2026, 10, 1) + timedelta(days=rng.randint(0, 70))).isoformat()
        short = {1: items[0][1] // 2} if rng.random() < 0.3 else {}
        add_po(f"PO-260{n + 1:02d}", supplier, requester, centre, "SGD", "open", created, items, short)
    store.insert("purchase_orders", pos)
    store.insert("po_lines", lines)
    store.insert("receipts", receipts)

    for spec in HISTORY:
        _history_invoice(store, *spec)


def _history_invoice(store: Store, number: str, supplier_id: str, po_number: str, inv_date: str,
                     billed: list[tuple[int, float]], state: State, paid_on: str | None) -> None:
    """Puts an invoice that was processed before this system went live into the books, ledger entries included."""
    with store.reader() as reader:
        supplier = reader.supplier(supplier_id)
        po = reader.purchase_order(po_number)
    matched = []
    for i, (line_no, qty) in enumerate(billed, 1):
        pl = next(p for p in po.lines if p.line_no == line_no)
        matched.append(MatchedLine(invoice_line=i, po_line_no=line_no, description=pl.description, qty=qty,
                                   unit_price=pl.unit_price, amount=cents(qty * pl.unit_price)))
    subtotal = cents(sum(m.amount for m in matched))
    tax = cents(subtotal * config.GST_RATE) if supplier.gst_registered else 0.0
    total = cents(subtotal + tax)
    due = (date.fromisoformat(inv_date) + timedelta(days=supplier.terms_days)).isoformat()
    decision = Decision(outcome=State.APPROVED, supplier_id=supplier_id, invoice_key=invoice_key(number),
                        invoice_date=inv_date, due_date=due, currency=po.currency, subtotal=subtotal, tax=tax,
                        total=total, amount_sgd=cents(total * config.FX_TO_SGD[po.currency]), po_number=po_number,
                        cost_centre=po.cost_centre, lines=matched)
    now = f"{inv_date}T09:00:00+00:00"
    with store._db(write=True) as conn:
        invoice_id = conn.execute(
            """INSERT INTO invoices (event_id, sender, subject, body, state, supplier_id, invoice_number, invoice_key,
                   invoice_date, due_date, currency, total, amount_sgd, po_number, cost_centre, decision,
                   received_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (f"history-{number}", "history@import", f"Invoice {number}", "(imported from the previous system)",
             State.APPROVED, supplier_id, number, decision.invoice_key, inv_date, due, po.currency, total,
             decision.amount_sgd, po_number, po.cost_centre, decision.model_dump_json(), now, now)).lastrowid
        store._log(conn, invoice_id, None, State.APPROVED, "import", "approved in the previous system")
        conn.executemany(
            """INSERT INTO invoice_lines (invoice_id, line_no, po_number, po_line_no, description, qty, unit_price, amount)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [(invoice_id, m.invoice_line, po_number, m.po_line_no, m.description, m.qty, m.unit_price, m.amount)
             for m in matched])
        store._post_invoice(conn, invoice_id)
        if state == State.PAID:
            batch = conn.execute("INSERT INTO payment_batches (run_date, created_at, total_sgd, file) VALUES (?, ?, ?, ?)",
                                 (paid_on, now, decision.amount_sgd, "(previous system)")).lastrowid
            conn.execute(
                """INSERT INTO payments (batch_id, invoice_id, supplier_id, bank_name, bank_account, currency, gross,
                                         discount, paid) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                (batch, invoice_id, supplier_id, supplier.bank_name, supplier.bank_account, po.currency, total, total))
            store._post(conn, f"PAY-{invoice_id}", paid_on, f"payment batch {batch}",
                        [(AP_ACCOUNT, decision.amount_sgd, 0, supplier_id), (BANK_ACCOUNT, 0, decision.amount_sgd, None)])
            store._move(conn, invoice_id, State.PAID, "import", "paid in the previous system")


def main() -> None:
    for suffix in ("", "-wal", "-shm"):
        config.DB_PATH.with_name(config.DB_PATH.name + suffix).unlink(missing_ok=True)
    store = Store(config.DB_PATH)
    build(store)
    with store._db() as conn:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("suppliers", "staff", "purchase_orders", "po_lines", "receipts", "invoices", "journal_entries")}
    print(f"Built {config.DB_PATH}")
    print(json.dumps(counts, indent=2))


if __name__ == "__main__":
    main()
