"""Approvals, holds, the ledger and payment runs, through the store and workflow. No model involved."""

import asyncio
import csv
import sqlite3
from datetime import date

import pytest
from conftest import FakeExtractor, line, make_facts, priced

from invoice_ap import workflow
from invoice_ap.models import State
from invoice_ap.store import ActionRefused, InvalidTransition, UnbalancedEntry


def process(store, facts, event="evt-1"):
    invoice_id = workflow.receive(store, event, "accounts@supplier.example", "Invoice", "(body)")
    asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(facts)))
    return invoice_id


def pixel_peak(po="PO-26102", lines=None):
    lines = lines or [line("PPT-MON24", "monitor", 12, 289.0), line("PPT-DOCK", "dock", 4, 245.0)]
    return priced(lines, supplier_name="Pixel Peak Technologies", supplier_tax_id="201709925M", po_number=po,
                  invoice_number=f"PP-{po}", bank_account=None)


def trial_balance_is_zero(store):
    return abs(sum(r["balance"] for r in store.trial_balance())) < 0.005


# ------------------------------------------------------------------ approvals


def test_whoever_raised_the_po_cannot_approve_its_invoice(store):
    invoice_id = process(store, pixel_peak())  # PO-26102 was raised by Ravi (U06), an AP manager
    with pytest.raises(ActionRefused, match="raised PO-26102"):
        store.approve(invoice_id, "U06")
    assert store.approve(invoice_id, "U03") == State.APPROVED  # Siti, another AP manager


def test_staff_without_the_needed_role_cannot_approve(store):
    invoice_id = process(store, pixel_peak())
    for staff in ("U07", "U02", "U04"):  # AP clerk, requester, finance director (not needed under 10,000)
        with pytest.raises(ActionRefused):
            store.approve(invoice_id, staff)
    assert store.get_invoice(invoice_id).state == State.AWAITING_APPROVAL


def test_large_invoice_needs_two_different_people_in_either_order(store):
    lines = [line("PPT-LT14", "laptop", 10, 1390.0), line("PPT-SETUP", "setup", 10, 85.0)]
    first = process(store, pixel_peak("PO-26103", lines))
    assert store.approve(first, "U03") == State.AWAITING_APPROVAL  # AP manager, above their own limit as first of two
    with pytest.raises(ActionRefused, match="already approved"):
        store.approve(first, "U03")
    assert store.approve(first, "U04") == State.APPROVED
    assert [a["role"] for a in store.approvals(first)] == ["ap_manager", "finance_director"]


def test_director_may_approve_first(store):
    lines = [line("PPT-LT14", "laptop", 10, 1390.0), line("PPT-SETUP", "setup", 10, 85.0)]
    invoice_id = process(store, pixel_peak("PO-26103", lines))
    assert store.approve(invoice_id, "U04") == State.AWAITING_APPROVAL
    assert store.approve(invoice_id, "U06") == State.APPROVED


def test_approval_limit_is_enforced(store):
    # A 6,000 utility bill needs the facilities budget owner (limit 5,000) and an AP manager
    facts = priced([line(None, "Electricity, Nov 2026", 20000, 0.2752)], supplier_name="Straits Power & Utilities",
                   supplier_tax_id="199802215C", po_number=None, bank_account=None)
    invoice_id = process(store, facts)
    assert store.get_invoice(invoice_id).approvals_required == ["budget_owner", "ap_manager"]
    with pytest.raises(ActionRefused, match="over Hannah Lim's approval limit"):
        store.approve(invoice_id, "U05")


def test_approving_an_invoice_that_is_not_waiting_is_refused(store):
    invoice_id = process(store, make_facts())  # approved automatically
    with pytest.raises(InvalidTransition):
        store.approve(invoice_id, "U03")


def test_rejection_needs_a_note(store):
    invoice_id = process(store, pixel_peak())
    with pytest.raises(ActionRefused):
        store.reject(invoice_id, "U03", " ")
    store.reject(invoice_id, "U03", "duplicate of a paper invoice")
    assert store.get_invoice(invoice_id).state == State.REJECTED


# ------------------------------------------------------------------ holds


def test_released_hold_needs_an_ap_manager_however_small(store):
    invoice_id = process(store, make_facts(bank_account="OCBC 712-889034-001"))  # 507.50, held
    with pytest.raises(ActionRefused, match="note"):
        workflow.release(store, invoice_id, "U07", "ok")
    with pytest.raises(ActionRefused):
        workflow.release(store, invoice_id, "U02", "called the supplier, account confirmed")  # a requester
    assert workflow.release(store, invoice_id, "U07", "called +65 6312 4410: the new account is a mistake") == ["ap_manager"]
    assert store.get_invoice(invoice_id).state == State.AWAITING_APPROVAL
    assert store.approve(invoice_id, "U03") == State.APPROVED


def test_held_invoices_do_not_count_against_the_po_until_released(store):
    held = process(store, make_facts(bank_account="999-999999-9"), event="evt-a")
    again = process(store, make_facts(invoice_number="LOS-10499", bank_account=None), event="evt-b")
    # the second copy is only a possible duplicate, not over-billed: the held one does not use up the receipt
    assert store.get_invoice(held).state == State.ON_HOLD
    assert store.get_invoice(again).decision["reasons"] == ["possible_duplicate"]


# ------------------------------------------------------------------ ledger and payments


def test_approval_posts_a_balanced_journal(store):
    invoice_id = process(store, make_facts())
    entries = store.journal(f"INV-{invoice_id}")
    assert {(e["account"], e["debit"], e["credit"]) for e in entries} == {
        ("6200 Office Supplies", 465.60, 0), ("1300 GST Input Tax", 41.90, 0), ("2000 Accounts Payable", 0, 507.50)}
    assert trial_balance_is_zero(store)


def test_unbalanced_entry_is_refused_and_nothing_is_written(store):
    before = store.trial_balance()
    with pytest.raises(UnbalancedEntry):
        with store._db(write=True) as conn:
            store._post(conn, "BAD-1", "2026-12-15", "test", [("1000 Bank", 100, 0, None), ("2000 Accounts Payable", 0, 99, None)])
    assert store.trial_balance() == before and store.journal("BAD-1") == []


def test_payment_run_pays_what_is_due_or_discounted_to_the_master_account(store, tmp_path):
    clean = process(store, make_facts())                      # LOS-10488, 2% discount until 19 Dec
    batch = store.run_payments(date(2026, 12, 15))
    paid = {p["reference"]: p for p in batch["payments"]}
    assert set(paid) == {"LOS-10488", "LOS-10425"}            # ORP-7781 is not due until January: not paid
    assert paid["LOS-10488"]["discount"] == "10.15" and paid["LOS-10488"]["amount"] == "497.35"
    assert all(p["account"] == "072-118934-5" for p in paid.values())
    assert store.get_invoice(clean).state == State.PAID
    with open(batch["file"], newline="", encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 2
    assert trial_balance_is_zero(store)
    assert store.run_payments(date(2026, 12, 15)) is None    # nothing left to pay: no invoice is paid twice


def test_released_bank_change_still_pays_the_account_on_file(store):
    invoice_id = process(store, make_facts(bank_account="OCBC 712-889034-001"))
    workflow.release(store, invoice_id, "U07", "verified by phone: keep paying the DBS account")
    store.approve(invoice_id, "U03")
    store.run_payments(date(2026, 12, 15))
    assert store.payments_for(invoice_id)[0]["bank_account"] == "072-118934-5"


def test_database_refuses_a_second_approved_invoice_with_the_same_number(store):
    first = process(store, make_facts(), event="evt-a")
    with pytest.raises(sqlite3.IntegrityError):
        with store._db(write=True) as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id = ?", (first,)).fetchone()
            conn.execute("""INSERT INTO invoices (event_id, sender, subject, body, state, supplier_id, invoice_key,
                            received_at, updated_at) VALUES ('evt-x', 's', 's', 'b', 'approved', ?, ?, 'now', 'now')""",
                         (row["supplier_id"], row["invoice_key"]))
