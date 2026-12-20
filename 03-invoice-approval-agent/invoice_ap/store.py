"""SQLite store: suppliers, purchase orders, receipts, invoices, approvals, payments and the general ledger.

Rules that protect money are enforced here, inside one transaction with the write they protect:
  - an invoice's checks and its outcome are decided under the write lock, so two copies of the same invoice
    arriving together cannot both pass the duplicate check;
  - an approval runs the segregation-of-duties, role and limit checks before it is recorded;
  - every journal entry must balance, and an invoice can be in only one payment.
"""

from __future__ import annotations

import math
import csv
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from . import config
from .models import (BILLING_STATES, TRANSITIONS, Decision, Extraction, Invoice, POLine, PurchaseOrder, Reason, Role,
                     Staff, State, Supplier)

SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, tax_id TEXT NOT NULL UNIQUE, currency TEXT NOT NULL,
    gst_registered INTEGER NOT NULL, bank_name TEXT NOT NULL, bank_account TEXT NOT NULL,
    terms_days INTEGER NOT NULL, discount_pct REAL NOT NULL DEFAULT 0, discount_days INTEGER NOT NULL DEFAULT 0,
    po_required INTEGER NOT NULL DEFAULT 1, default_cost_centre TEXT, phone TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS staff (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, approval_limit REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cost_centres (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, gl_account TEXT NOT NULL,
    budget_owner TEXT NOT NULL REFERENCES staff(id));
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_number TEXT PRIMARY KEY, supplier_id TEXT NOT NULL REFERENCES suppliers(id),
    requester_id TEXT NOT NULL REFERENCES staff(id), cost_centre TEXT NOT NULL REFERENCES cost_centres(code),
    currency TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('open', 'closed')), created_on TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS po_lines (
    po_number TEXT NOT NULL REFERENCES purchase_orders(po_number), line_no INTEGER NOT NULL,
    item_code TEXT NOT NULL, description TEXT NOT NULL, qty REAL NOT NULL CHECK (qty > 0),
    unit_price REAL NOT NULL CHECK (unit_price >= 0), PRIMARY KEY (po_number, line_no));
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY, po_number TEXT NOT NULL, line_no INTEGER NOT NULL, qty REAL NOT NULL CHECK (qty > 0),
    received_on TEXT NOT NULL, FOREIGN KEY (po_number, line_no) REFERENCES po_lines(po_number, line_no));
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, sender TEXT NOT NULL, subject TEXT NOT NULL,
    body TEXT NOT NULL, state TEXT NOT NULL, supplier_id TEXT REFERENCES suppliers(id),
    invoice_number TEXT, invoice_key TEXT, invoice_date TEXT, due_date TEXT, currency TEXT,
    total REAL, amount_sgd REAL, po_number TEXT, cost_centre TEXT,
    facts TEXT, decision TEXT, approvals_required TEXT NOT NULL DEFAULT '[]', auto_approved INTEGER NOT NULL DEFAULT 0,
    error TEXT, model TEXT, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER, received_at TEXT NOT NULL, updated_at TEXT NOT NULL);
-- Backstop for the duplicate check: the database itself refuses a second approved invoice with the same number.
CREATE UNIQUE INDEX IF NOT EXISTS one_live_invoice_per_number
    ON invoices (supplier_id, invoice_key) WHERE state IN ('approved', 'paid');
CREATE TABLE IF NOT EXISTS invoice_lines (
    invoice_id INTEGER NOT NULL REFERENCES invoices(id), line_no INTEGER NOT NULL, po_number TEXT,
    po_line_no INTEGER, description TEXT NOT NULL, qty REAL NOT NULL, unit_price REAL NOT NULL, amount REAL NOT NULL,
    PRIMARY KEY (invoice_id, line_no));
CREATE TABLE IF NOT EXISTS approvals (
    invoice_id INTEGER NOT NULL REFERENCES invoices(id), role TEXT NOT NULL,
    approver_id TEXT NOT NULL REFERENCES staff(id), decided_at TEXT NOT NULL, note TEXT,
    PRIMARY KEY (invoice_id, role), UNIQUE (invoice_id, approver_id));
CREATE TABLE IF NOT EXISTS invoice_events (
    id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id), at TEXT NOT NULL,
    from_state TEXT, to_state TEXT NOT NULL, actor TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE, posted_on TEXT NOT NULL, memo TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal_lines (
    id INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL REFERENCES journal_entries(id), account TEXT NOT NULL,
    debit REAL NOT NULL DEFAULT 0 CHECK (debit >= 0), credit REAL NOT NULL DEFAULT 0 CHECK (credit >= 0),
    supplier_id TEXT, CHECK (debit = 0 OR credit = 0));
CREATE TABLE IF NOT EXISTS payment_batches (
    id INTEGER PRIMARY KEY, run_date TEXT NOT NULL, created_at TEXT NOT NULL, total_sgd REAL NOT NULL DEFAULT 0,
    file TEXT);
CREATE TABLE IF NOT EXISTS payments (
    batch_id INTEGER NOT NULL REFERENCES payment_batches(id), invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoices(id),
    supplier_id TEXT NOT NULL, bank_name TEXT NOT NULL, bank_account TEXT NOT NULL, currency TEXT NOT NULL,
    gross REAL NOT NULL, discount REAL NOT NULL, paid REAL NOT NULL CHECK (paid > 0));
"""

AP_ACCOUNT = "2000 Accounts Payable"
GST_ACCOUNT = "1300 GST Input Tax"
BANK_ACCOUNT = "1000 Bank"
DISCOUNT_ACCOUNT = "4900 Purchase Discounts"


class InvalidTransition(Exception):
    """An invoice was asked to make a state change the workflow does not allow."""


class ActionRefused(Exception):
    """A person asked for something the rules do not let them do. Nothing was written."""


class UnbalancedEntry(Exception):
    """A journal entry whose debits and credits differ. Nothing was written."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cents(x: float) -> float:
    return round(x + 0.0, 2)


class Reader:
    """Read-only queries the rules use. Bound to one connection, so they can run inside a write transaction."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def supplier(self, supplier_id: str) -> Supplier | None:
        row = self.conn.execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
        return _supplier(row) if row else None

    def suppliers(self) -> list[Supplier]:
        return [_supplier(r) for r in self.conn.execute("SELECT * FROM suppliers ORDER BY id")]

    def staff(self, staff_id: str) -> Staff | None:
        row = self.conn.execute("SELECT * FROM staff WHERE id = ?", (staff_id,)).fetchone()
        return Staff(row["id"], row["name"], row["role"], row["approval_limit"]) if row else None

    def cost_centre(self, code: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM cost_centres WHERE code = ?", (code,)).fetchone()

    def purchase_order(self, po_number: str) -> PurchaseOrder | None:
        row = self.conn.execute("SELECT * FROM purchase_orders WHERE po_number = ?", (po_number,)).fetchone()
        if not row:
            return None
        lines = tuple(
            POLine(r["line_no"], r["item_code"], r["description"], r["qty"], r["unit_price"])
            for r in self.conn.execute("SELECT * FROM po_lines WHERE po_number = ? ORDER BY line_no", (po_number,)))
        return PurchaseOrder(row["po_number"], row["supplier_id"], row["requester_id"], row["cost_centre"],
                             row["currency"], row["status"], lines)

    def received_qty(self, po_number: str, line_no: int) -> float:
        return self.conn.execute("SELECT COALESCE(SUM(qty), 0) FROM receipts WHERE po_number = ? AND line_no = ?",
                                 (po_number, line_no)).fetchone()[0]

    def billed_qty(self, po_number: str, line_no: int, exclude_invoice: int | None = None) -> float:
        """Quantity already billed on other invoices that are approved, paid or waiting for approval."""
        marks = ", ".join("?" for _ in BILLING_STATES)
        return self.conn.execute(
            f"""SELECT COALESCE(SUM(l.qty), 0) FROM invoice_lines l JOIN invoices i ON i.id = l.invoice_id
                WHERE l.po_number = ? AND l.po_line_no = ? AND i.state IN ({marks}) AND i.id != ?""",
            (po_number, line_no, *BILLING_STATES, exclude_invoice or -1)).fetchone()[0]

    def other_invoices(self, supplier_id: str, exclude_invoice: int | None = None) -> list[sqlite3.Row]:
        """The supplier's other invoices that are still live (anything not rejected), for duplicate checks."""
        return self.conn.execute(
            """SELECT id, invoice_number, invoice_key, invoice_date, total, state FROM invoices
               WHERE supplier_id = ? AND id != ? AND state != 'rejected' AND invoice_key IS NOT NULL""",
            (supplier_id, exclude_invoice or -1)).fetchall()


def _supplier(row: sqlite3.Row) -> Supplier:
    return Supplier(row["id"], row["name"], row["tax_id"], row["currency"], bool(row["gst_registered"]),
                    row["bank_name"], row["bank_account"], row["terms_days"], row["discount_pct"],
                    row["discount_days"], bool(row["po_required"]), row["default_cost_centre"], row["phone"])


def _invoice(row: sqlite3.Row) -> Invoice:
    return Invoice(
        id=row["id"], event_id=row["event_id"], sender=row["sender"], subject=row["subject"], body=row["body"],
        state=State(row["state"]), supplier_id=row["supplier_id"], invoice_number=row["invoice_number"],
        invoice_key=row["invoice_key"], invoice_date=row["invoice_date"], due_date=row["due_date"],
        currency=row["currency"], total=row["total"], amount_sgd=row["amount_sgd"], po_number=row["po_number"],
        cost_centre=row["cost_centre"], facts=json.loads(row["facts"]) if row["facts"] else None,
        decision=json.loads(row["decision"]) if row["decision"] else None,
        approvals_required=json.loads(row["approvals_required"]), error=row["error"], model=row["model"],
        input_tokens=row["input_tokens"], output_tokens=row["output_tokens"], latency_ms=row["latency_ms"],
        received_at=row["received_at"], updated_at=row["updated_at"])


class Store:
    def __init__(self, path: Path | str, payments_dir: Path | str | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.payments_dir = Path(payments_dir) if payments_dir else config.PAYMENTS_DIR

    @contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")  # take the write lock before reading, so checks and writes are atomic
            yield conn
            if write:
                conn.execute("COMMIT")
        except BaseException:
            if write and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def init(self) -> None:
        with self._db() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        """Bulk insert, used by the seed script."""
        if not rows:
            return
        cols = list(rows[0])
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        with self._db(write=True) as conn:
            conn.executemany(sql, [[row[c] for c in cols] for row in rows])

    @contextmanager
    def reader(self) -> Iterator[Reader]:
        with self._db() as conn:
            yield Reader(conn)

    # ------------------------------------------------------------ invoices

    def create_invoice(self, event_id: str, sender: str, subject: str, body: str) -> int | None:
        """Store a newly received invoice email. Returns None if this event was already received."""
        now = _now()
        try:
            with self._db(write=True) as conn:
                cur = conn.execute(
                    """INSERT INTO invoices (event_id, sender, subject, body, state, received_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""", (event_id, sender, subject, body, State.RECEIVED, now, now))
                self._log(conn, cur.lastrowid, None, State.RECEIVED, "system", "email received")
                return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def get_invoice(self, invoice_id: int) -> Invoice | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
            return _invoice(row) if row else None

    def invoice_by_event(self, event_id: str) -> Invoice | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE event_id = ?", (event_id,)).fetchone()
            return _invoice(row) if row else None

    def invoices(self, states: list[State] | None = None) -> list[Invoice]:
        with self._db() as conn:
            if states:
                marks = ", ".join("?" for _ in states)
                rows = conn.execute(f"SELECT * FROM invoices WHERE state IN ({marks}) ORDER BY id", states)
            else:
                rows = conn.execute("SELECT * FROM invoices ORDER BY id")
            return [_invoice(r) for r in rows]

    def events(self, invoice_id: int) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT at, from_state, to_state, actor, note FROM invoice_events WHERE invoice_id = ? ORDER BY id",
                (invoice_id,))]

    def approvals(self, invoice_id: int) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT role, approver_id, decided_at, note FROM approvals WHERE invoice_id = ? ORDER BY decided_at",
                (invoice_id,))]

    def invoice_lines(self, invoice_id: int) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY line_no", (invoice_id,))]

    def _log(self, conn, invoice_id: int, from_state: str | None, to_state: str, actor: str, note: str) -> None:
        conn.execute("INSERT INTO invoice_events (invoice_id, at, from_state, to_state, actor, note) VALUES (?, ?, ?, ?, ?, ?)",
                     (invoice_id, _now(), from_state, to_state, actor, note))

    def _move(self, conn, invoice_id: int, to_state: State, actor: str, note: str,
              expect_from: State | None = None, **fields: Any) -> State:
        row = conn.execute("SELECT state FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if row is None:
            raise KeyError(f"invoice {invoice_id} not found")
        current = State(row["state"])
        if expect_from is not None and current != expect_from:
            raise InvalidTransition(f"invoice {invoice_id} is {current}, expected {expect_from}")
        if to_state not in TRANSITIONS[current]:
            raise InvalidTransition(f"invoice {invoice_id} cannot go from {current} to {to_state}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE invoices SET state = ?, updated_at = ?{', ' + sets if sets else ''} WHERE id = ?",
                     (to_state, _now(), *fields.values(), invoice_id))
        self._log(conn, invoice_id, current, to_state, actor, note)
        return current

    def transition(self, invoice_id: int, to_state: State, actor: str, note: str,
                   expect_from: State | None = None, **fields: Any) -> None:
        with self._db(write=True) as conn:
            self._move(conn, invoice_id, to_state, actor, note, expect_from, **fields)

    def requeue_unfinished(self) -> list[int]:
        """After a restart: put half-processed invoices back in the queue and return everything waiting there."""
        with self._db(write=True) as conn:
            for row in conn.execute("SELECT id FROM invoices WHERE state = ?", (State.PROCESSING,)).fetchall():
                self._move(conn, row["id"], State.RECEIVED, "system", "requeued after restart")
            return [r["id"] for r in conn.execute("SELECT id FROM invoices WHERE state = ? ORDER BY id", (State.RECEIVED,))]

    def decide_and_apply(self, invoice_id: int, extraction: Extraction | None,
                         decide: Callable[[Reader], Decision], error: str | None = None) -> Decision:
        """Run the rules and record their outcome in one transaction, under the write lock.

        Two copies of the same invoice processed at the same moment are serialised here, so the second one sees
        the first when it checks for duplicates.
        """
        with self._db(write=True) as conn:
            decision = decide(Reader(conn))
            facts = extraction.facts if extraction else None
            fields: dict[str, Any] = dict(
                supplier_id=decision.supplier_id, invoice_number=facts.invoice_number if facts else None,
                invoice_key=decision.invoice_key, invoice_date=decision.invoice_date, due_date=decision.due_date,
                currency=decision.currency, total=decision.total, amount_sgd=decision.amount_sgd,
                po_number=decision.po_number, cost_centre=decision.cost_centre,
                facts=facts.model_dump_json() if facts else None, decision=decision.model_dump_json(),
                approvals_required=json.dumps([str(r) for r in decision.approvals_required]),
                auto_approved=int(decision.outcome == State.APPROVED), error=error)
            if extraction:
                fields.update(model=extraction.model, input_tokens=extraction.input_tokens,
                              output_tokens=extraction.output_tokens, latency_ms=extraction.latency_ms)
            conn.execute("DELETE FROM invoice_lines WHERE invoice_id = ?", (invoice_id,))
            conn.executemany(
                """INSERT INTO invoice_lines (invoice_id, line_no, po_number, po_line_no, description, qty, unit_price, amount)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [(invoice_id, m.invoice_line, decision.po_number, m.po_line_no, m.description, m.qty, m.unit_price,
                  m.amount) for m in decision.lines])
            note = ", ".join(decision.reasons) if decision.reasons else (
                "matched; approval needed from " + ", ".join(decision.approvals_required)
                if decision.approvals_required else "matched and approved automatically")
            self._move(conn, invoice_id, decision.outcome, "system", note, expect_from=State.PROCESSING, **fields)
            if decision.outcome == State.APPROVED:
                self._post_invoice(conn, invoice_id)
            return decision

    # ------------------------------------------------------------ people acting on invoices

    def approve(self, invoice_id: int, staff_id: str, note: str = "") -> State:
        """Record one approval. When every required role has approved, the invoice is approved and posted."""
        with self._db(write=True) as conn:
            reader = Reader(conn)
            inv = _invoice(conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone())
            if inv.state != State.AWAITING_APPROVAL:
                raise InvalidTransition(f"invoice {invoice_id} is {inv.state}, not awaiting approval")
            staff = reader.staff(staff_id)
            if staff is None:
                raise ActionRefused(f"unknown staff member {staff_id}")
            done = {r["role"]: r["approver_id"] for r in
                    conn.execute("SELECT role, approver_id FROM approvals WHERE invoice_id = ?", (invoice_id,))}
            if staff_id in done.values():
                raise ActionRefused(f"{staff.name} has already approved this invoice; the next approval must come from someone else")
            if inv.po_number:
                po = reader.purchase_order(inv.po_number)
                if po and po.requester_id == staff_id:
                    raise ActionRefused(f"{staff.name} raised {po.po_number} and cannot approve its invoice")
            pending = [Role(r) for r in inv.approvals_required if r not in done]
            role = next((r for r in pending if self._can_act_as(reader, staff, r, inv)), None)
            if role is None:
                raise ActionRefused(f"{staff.name} ({staff.role}) cannot give any approval this invoice still needs: "
                                    f"{', '.join(pending) or 'none'}")
            # An AP manager may pass an invoice above their own limit only when a finance director must approve it too.
            director_also = role == Role.AP_MANAGER and Role.FINANCE_DIRECTOR in inv.approvals_required
            if (inv.amount_sgd or 0) > staff.approval_limit and not director_also:
                raise ActionRefused(f"SGD {inv.amount_sgd:,.2f} is over {staff.name}'s approval limit of SGD {staff.approval_limit:,.2f}")
            conn.execute("INSERT INTO approvals (invoice_id, role, approver_id, decided_at, note) VALUES (?, ?, ?, ?, ?)",
                         (invoice_id, role, staff_id, _now(), note))
            if len(pending) > 1:
                self._log(conn, invoice_id, inv.state, inv.state, staff_id, f"approved as {role}; still needs "
                          + ", ".join(r for r in pending if r != role))
                return State.AWAITING_APPROVAL
            try:
                self._move(conn, invoice_id, State.APPROVED, staff_id, f"approved as {role}. {note}".strip())
            except sqlite3.IntegrityError:
                raise ActionRefused("another invoice with this number from this supplier is already approved") from None
            self._post_invoice(conn, invoice_id)
            return State.APPROVED

    @staticmethod
    def _can_act_as(reader: Reader, staff: Staff, role: Role, inv: Invoice) -> bool:
        if role == Role.BUDGET_OWNER:
            centre = reader.cost_centre(inv.cost_centre) if inv.cost_centre else None
            return centre is not None and centre["budget_owner"] == staff.id
        return staff.role == role

    def reject(self, invoice_id: int, staff_id: str, note: str) -> None:
        with self._db(write=True) as conn:
            staff = Reader(conn).staff(staff_id)
            if staff is None or staff.role == Role.REQUESTER:
                raise ActionRefused(f"{staff_id} cannot reject invoices")
            if not note.strip():
                raise ActionRefused("a rejection needs a note for the supplier and the audit trail")
            self._move(conn, invoice_id, State.REJECTED, staff_id, note)

    def release(self, invoice_id: int, staff_id: str, note: str, approvals_required: list[Role]) -> None:
        """An AP clerk or manager has resolved a hold. The invoice goes for approval; it never pays straight away."""
        with self._db(write=True) as conn:
            staff = Reader(conn).staff(staff_id)
            if staff is None or staff.role not in (Role.AP_CLERK, Role.AP_MANAGER):
                raise ActionRefused(f"{staff_id} cannot release held invoices")
            if len(note.strip()) < 10:
                raise ActionRefused("releasing a hold needs a note saying how it was resolved")
            inv = _invoice(conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone())
            if None in (inv.supplier_id, inv.amount_sgd, inv.invoice_key, inv.currency, inv.cost_centre):
                raise ActionRefused("the invoice is missing its supplier, number, amount, currency or cost centre; "
                                    "enter them before releasing")
            self._move(conn, invoice_id, State.AWAITING_APPROVAL, staff_id, f"hold released: {note}",
                       expect_from=State.ON_HOLD,
                       approvals_required=json.dumps([str(r) for r in approvals_required]))

    # ------------------------------------------------------------ ledger

    def _post(self, conn, ref: str, posted_on: str, memo: str, lines: list[tuple[str, float, float, str | None]]) -> None:
        debit = cents(sum(d for _, d, _, _ in lines))
        credit = cents(sum(c for _, _, c, _ in lines))
        if abs(debit - credit) > 0.001:
            raise UnbalancedEntry(f"{ref}: debits {debit} != credits {credit}")
        entry = conn.execute("INSERT INTO journal_entries (ref, posted_on, memo) VALUES (?, ?, ?)",
                             (ref, posted_on, memo)).lastrowid
        conn.executemany("INSERT INTO journal_lines (entry_id, account, debit, credit, supplier_id) VALUES (?, ?, ?, ?, ?)",
                         [(entry, acct, cents(d), cents(c), sup) for acct, d, c, sup in lines if d or c])

    def _post_invoice(self, conn, invoice_id: int) -> None:
        """Approved invoice: expense and GST on the debit side, the amount owed to the supplier on the credit side."""
        inv = _invoice(conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone())
        decision = Decision.model_validate(inv.decision)
        rate = config.FX_TO_SGD[inv.currency]
        gross = cents(inv.total * rate)
        gst = cents((decision.tax or 0) * rate)
        gl = conn.execute("SELECT gl_account FROM cost_centres WHERE code = ?", (inv.cost_centre,)).fetchone()[0]
        self._post(conn, f"INV-{invoice_id}", config.TODAY.isoformat(),
                   f"{inv.supplier_id} invoice {inv.invoice_number}",
                   [(gl, gross - gst, 0, None), (GST_ACCOUNT, gst, 0, None), (AP_ACCOUNT, 0, gross, inv.supplier_id)])

    def trial_balance(self) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT account, ROUND(SUM(debit), 2) AS debit, ROUND(SUM(credit), 2) AS credit,
                          ROUND(SUM(debit) - SUM(credit), 2) AS balance
                   FROM journal_lines GROUP BY account ORDER BY account""")]

    def journal(self, ref: str) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT l.account, l.debit, l.credit, l.supplier_id FROM journal_lines l
                   JOIN journal_entries e ON e.id = l.entry_id WHERE e.ref = ? ORDER BY l.id""", (ref,))]

    # ------------------------------------------------------------ payments

    def run_payments(self, run_date: date, horizon_days: int = config.PAYMENT_HORIZON_DAYS) -> dict | None:
        """Pay approved invoices that fall due soon, or whose early-payment discount would otherwise be lost.

        Money always goes to the bank account in the supplier master, never to one printed on an invoice.
        The bank file is written before the transaction commits, so a failed write leaves nothing marked as paid.
        """
        with self._db(write=True) as conn:
            rows = conn.execute(
                """SELECT i.*, s.name AS s_name, s.bank_name AS s_bank, s.bank_account AS s_account,
                          s.discount_pct AS s_disc, s.discount_days AS s_disc_days
                   FROM invoices i JOIN suppliers s ON s.id = i.supplier_id
                   WHERE i.state = ? ORDER BY i.due_date, i.id""", (State.APPROVED,)).fetchall()
            chosen = []
            for r in rows:
                due = date.fromisoformat(r["due_date"])
                discount_until = date.fromisoformat(r["invoice_date"]) + timedelta(days=r["s_disc_days"])
                take_discount = r["s_disc"] > 0 and run_date <= discount_until
                if due <= run_date + timedelta(days=horizon_days) or take_discount:
                    chosen.append((r, cents(r["total"] * r["s_disc"]) if take_discount else 0.0))
            if not chosen:
                return None
            batch_id = conn.execute("INSERT INTO payment_batches (run_date, created_at) VALUES (?, ?)",
                                    (run_date.isoformat(), _now())).lastrowid
            file_rows, total_sgd = [], 0.0
            for r, discount in chosen:
                rate = config.FX_TO_SGD[r["currency"]]
                paid = cents(r["total"] - discount)
                conn.execute(
                    """INSERT INTO payments (batch_id, invoice_id, supplier_id, bank_name, bank_account, currency,
                                             gross, discount, paid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (batch_id, r["id"], r["supplier_id"], r["s_bank"], r["s_account"], r["currency"], r["total"],
                     discount, paid))
                gross_sgd, discount_sgd = cents(r["total"] * rate), cents(discount * rate)
                self._post(conn, f"PAY-{r['id']}", run_date.isoformat(), f"payment batch {batch_id}",
                           [(AP_ACCOUNT, gross_sgd, 0, r["supplier_id"]), (BANK_ACCOUNT, 0, gross_sgd - discount_sgd, None),
                            (DISCOUNT_ACCOUNT, 0, discount_sgd, None)])
                self._move(conn, r["id"], State.PAID, "system", f"paid in batch {batch_id}")
                total_sgd += gross_sgd - discount_sgd
                file_rows.append({"invoice_id": r["id"], "supplier": r["s_name"], "bank": r["s_bank"],
                                  "account": r["s_account"], "currency": r["currency"], "amount": f"{paid:.2f}",
                                  "discount": f"{discount:.2f}", "reference": r["invoice_number"]})
            self.payments_dir.mkdir(parents=True, exist_ok=True)
            path = self.payments_dir / f"batch-{batch_id:04d}.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=list(file_rows[0]))
                writer.writeheader()
                writer.writerows(file_rows)
            conn.execute("UPDATE payment_batches SET total_sgd = ?, file = ? WHERE id = ?",
                         (cents(total_sgd), str(path), batch_id))
            return {"batch_id": batch_id, "run_date": run_date.isoformat(), "invoices": len(file_rows),
                    "total_sgd": cents(total_sgd), "file": str(path), "payments": file_rows}

    def payments_for(self, invoice_id: int) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM payments WHERE invoice_id = ?", (invoice_id,))]

    # ------------------------------------------------------------ monitoring

    def metrics(self) -> dict:
        with self._db() as conn:
            by_state = {r["state"]: r["n"] for r in conn.execute("SELECT state, COUNT(*) AS n FROM invoices GROUP BY state")}
            decided = conn.execute("SELECT * FROM invoices WHERE decision IS NOT NULL AND model IS NOT NULL").fetchall()
            reasons: dict[str, int] = {}
            held_sgd = 0.0
            for r in decided:
                d = json.loads(r["decision"])
                for reason in d.get("reasons", []):
                    reasons[reason] = reasons.get(reason, 0) + 1
                if d["outcome"] in (State.ON_HOLD, State.REJECTED) and r["amount_sgd"]:
                    held_sgd += r["amount_sgd"]
            latencies = sorted(r["latency_ms"] for r in decided if r["latency_ms"] is not None)
            cost = sum(config.model_cost_usd(r["model"], r["input_tokens"], r["output_tokens"]) for r in decided)
            balance = conn.execute("SELECT ROUND(SUM(debit) - SUM(credit), 2) FROM journal_lines").fetchone()[0] or 0
            paid = conn.execute("SELECT COALESCE(SUM(total_sgd), 0) FROM payment_batches").fetchone()[0]
            auto = sum(r["auto_approved"] for r in decided)
            return {
                "invoices": sum(by_state.values()),
                "by_state": by_state,
                "processed_by_model": len(decided),
                "straight_through_rate": round(auto / len(decided), 3) if decided else None,
                "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
                "stopped_for_review_sgd": cents(held_sgd),
                "latency_ms": {"avg": round(sum(latencies) / len(latencies)) if latencies else None,
                               "p95": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None},
                "tokens": {"input": sum(r["input_tokens"] for r in decided),
                           "output": sum(r["output_tokens"] for r in decided)},
                "model_cost_usd": round(cost, 4),
                "paid_sgd": cents(paid),
                "ledger_balanced": abs(balance) < 0.005,
            }
