"""Every rule in policy.py, one test each, against the seeded books. No model involved."""

import pytest
from conftest import line, make_facts, priced

from invoice_ap.models import Reason, Role, State
from invoice_ap.policy import decide, description_match, invoice_key, po_key


def run(store, facts):
    with store.reader() as reader:
        return decide(facts, reader)


def test_clean_invoice_under_the_limit_is_approved_automatically(store):
    d = run(store, make_facts())
    assert d.outcome == State.APPROVED and d.reasons == [] and d.approvals_required == []
    assert d.supplier_id == "S01" and d.po_number == "PO-26101" and d.cost_centre == "ADM"
    assert d.due_date == "2027-01-08"  # 30 days, from the supplier master
    assert [m.po_line_no for m in d.lines] == [1, 2]


def test_over_the_automatic_limit_needs_an_ap_manager(store):
    facts = priced([line("PPT-MON24", "24-inch IPS monitor", 12, 289.0), line("PPT-DOCK", "USB-C docking station", 4, 245.0)],
                   supplier_name="Pixel Peak Technologies Pte Ltd", supplier_tax_id="201709925M", po_number="PO-26102",
                   bank_account=None)
    d = run(store, facts)
    assert d.outcome == State.AWAITING_APPROVAL and d.approvals_required == [Role.AP_MANAGER]


def test_over_the_director_limit_needs_two_approvals(store):
    facts = priced([line("PPT-LT14", "laptop", 10, 1390.0), line("PPT-SETUP", "setup", 10, 85.0)],
                   supplier_name="Pixel Peak Technologies", supplier_tax_id="201709925M", po_number="PO-26103",
                   bank_account=None)
    d = run(store, facts)
    assert d.approvals_required == [Role.AP_MANAGER, Role.FINANCE_DIRECTOR]


def test_utility_bill_without_po_goes_to_the_budget_owner(store):
    facts = priced([line(None, "Electricity usage, Nov 2026", 4200, 0.265), line(None, "Meter service charge", 1, 25.35)],
                   supplier_name="Straits Power & Utilities Pte Ltd", supplier_tax_id="199802215C", po_number=None,
                   bank_account=None)
    d = run(store, facts)
    assert d.outcome == State.AWAITING_APPROVAL and d.approvals_required == [Role.BUDGET_OWNER]
    assert d.cost_centre == "FAC"


def test_unknown_supplier_is_rejected(store):
    d = run(store, make_facts(supplier_name="Zenith Trading Co. Pte Ltd", supplier_tax_id="202233445X"))
    assert d.outcome == State.REJECTED and d.reasons == [Reason.UNKNOWN_SUPPLIER]


def test_supplier_found_by_tax_id_even_when_the_name_differs(store):
    d = run(store, make_facts(supplier_name="LOS Stationery Division"))
    assert d.supplier_id == "S01"


def test_supplier_found_by_name_when_no_tax_id_is_printed(store):
    d = run(store, make_facts(supplier_tax_id=None, supplier_name="Lumen Office Supplies Private Limited"))
    assert d.supplier_id == "S01"


@pytest.mark.parametrize("doc", ["statement", "quotation", "other"])
def test_documents_that_are_not_invoices_are_rejected(store, doc):
    assert run(store, make_facts(document_type=doc)).reasons == [Reason.NOT_AN_INVOICE]


def test_credit_note_is_held_for_the_ap_team_not_paid_or_rejected(store):
    d = run(store, make_facts(document_type="credit_note"))
    assert d.outcome == State.ON_HOLD and d.reasons == [Reason.CREDIT_NOTE] and d.supplier_id == "S01"


def test_negative_amounts_are_treated_as_a_credit_whatever_the_label(store):
    # Regression: a credit labelled "invoice" used to reach the ledger, where negative postings fail
    lines = [line("LOS-A4-80", "paper returned", -2, 32.50)]
    d = run(store, make_facts(lines=lines, subtotal=-65.0, tax_amount=-5.85, total=-70.85))
    assert d.outcome == State.ON_HOLD and d.reasons == [Reason.CREDIT_NOTE]


def test_same_invoice_number_again_is_rejected_even_reformatted(store):
    facts = priced([line("HFS-AC", "Aircon servicing", 15, 65.0), line("HFS-FILT", "Filter", 15, 9.0)],
                   supplier_name="Harbour Facilities Services", supplier_tax_id="200912338R", po_number="PO-25190",
                   invoice_number="hfs 2207", invoice_date="2026-10-28", bank_account=None)
    d = run(store, facts)
    assert d.outcome == State.REJECTED and d.reasons == [Reason.DUPLICATE_INVOICE]


def test_same_amount_days_apart_under_a_new_number_is_held(store):
    facts = priced([line("LOS-TONER", "toner", 6, 98.0), line("LOS-NOTE", "notebooks", 4, 17.8)],
                   po_number="PO-26090", invoice_number="LOS-10452", invoice_date="2026-12-10")
    d = run(store, facts)
    assert d.outcome == State.ON_HOLD and Reason.POSSIBLE_DUPLICATE in d.reasons


def test_changed_bank_account_is_held(store):
    d = run(store, make_facts(bank_account="OCBC 712-889034-001"))
    assert d.outcome == State.ON_HOLD and d.reasons == [Reason.BANK_DETAILS_CHANGED]
    assert "+65 6312 4410" in d.details[0]  # verify on the number we already hold, never one from the email


def test_same_bank_account_written_differently_is_fine(store):
    assert run(store, make_facts(bank_account="DBS 0721189345")).outcome == State.APPROVED


def test_bank_change_notice_without_an_account_number_is_held(store):
    d = run(store, make_facts(bank_account=None, signals=["bank_change_notice"]))
    assert d.reasons == [Reason.BANK_DETAILS_CHANGED]


def test_instructions_to_the_reader_are_held(store):
    d = run(store, make_facts(signals=["instructions_to_reader"]))
    assert d.reasons == [Reason.SUSPICIOUS_INSTRUCTIONS]


def test_invoice_for_another_company_is_held(store):
    assert run(store, make_facts(bill_to="Kestrel Home Wholesale Pte Ltd")).reasons == [Reason.WRONG_BILL_TO]


def test_bill_to_with_the_address_appended_is_fine(store):
    facts = make_facts(bill_to="Kestrel Home Retail Pte. Ltd., 88 Harbourfront Link, #07-02, Singapore 099888")
    assert run(store, facts).outcome == State.APPROVED


def test_lines_that_do_not_add_up_are_held(store):
    d = run(store, make_facts(subtotal=485.60, tax_amount=43.70, total=529.30))
    assert d.reasons == [Reason.ARITHMETIC_MISMATCH]


def test_line_amount_that_is_not_qty_times_price_is_held(store):
    lines = [line("LOS-A4-80", "paper", 12, 32.50, amount=400.00), line("LOS-PEN-BL", "pens", 4, 18.90)]
    d = run(store, make_facts(lines=lines, subtotal=475.60, tax_amount=42.80, total=518.40))
    assert Reason.ARITHMETIC_MISMATCH in d.reasons


def test_wrong_gst_rate_is_held(store):
    d = run(store, make_facts(tax_amount=37.25, total=502.85))
    assert d.reasons == [Reason.TAX_MISMATCH]


def test_gst_from_a_supplier_not_registered_for_it_is_held(store):
    facts = priced([line("EC-OFFICE", "Office cleaning, monthly", 1, 600.0)], supplier_name="Evergreen Cleaning Services",
                   supplier_tax_id="53312245B", po_number="PO-26124", bank_account=None)
    assert run(store, facts).reasons == [Reason.TAX_MISMATCH]


def test_foreign_supplier_with_no_tax_in_dollars_is_approved(store):
    facts = priced([line("PC-STD", "Cloud compute", 1, 950.0), line("PC-BKP", "Backup", 1, 250.0)], gst=0,
                   supplier_name="Pacific Cloud Inc.", supplier_tax_id="84-3920175", currency="USD",
                   po_number="PO-26118", bank_account=None)
    d = run(store, facts)
    assert d.outcome == State.APPROVED and d.amount_sgd == 1620.00


def test_invoice_in_a_currency_the_supplier_does_not_bill_in_is_held(store):
    facts = priced([line("PC-GPU", "GPU hours", 40, 30.0)], gst=0, supplier_name="Pacific Cloud Inc.",
                   supplier_tax_id="84-3920175", currency="SGD", po_number="PO-26119", bank_account=None)
    assert Reason.CURRENCY_MISMATCH in run(store, facts).reasons


@pytest.mark.parametrize("po, reason", [(None, Reason.PO_MISSING), ("PO-26999", Reason.PO_NOT_FOUND),
                                        ("PO-26102", Reason.PO_OTHER_SUPPLIER), ("PO-25190", Reason.PO_CLOSED)])
def test_purchase_order_problems_are_held(store, po, reason):
    supplier = dict(supplier_name="Harbour Facilities Services", supplier_tax_id="200912338R", bank_account=None)
    facts = priced([line("HFS-AC", "Aircon servicing, per unit", 1, 65.0)], po_number=po, **supplier)
    assert reason in run(store, facts).reasons


def test_line_not_on_the_po_is_held(store):
    facts = priced([line("LOS-A4-80", "A4 copier paper", 12, 32.50), line("LOS-PEN-BL", "pens", 4, 18.90),
                    line(None, "Delivery surcharge", 1, 85.0)])
    assert run(store, facts).reasons == [Reason.LINE_NOT_ON_PO]


def test_lines_without_codes_are_matched_by_description(store):
    facts = priced([line(None, "Quarterly pest control treatment, December", 1, 380.0),
                    line(None, "Deep cleaning of warehouse floor (1,200 sqm)", 1200, 0.95)],
                   supplier_name="Harbour Facilities Services", supplier_tax_id="200912338R", po_number="PO-26121",
                   bank_account=None)
    d = run(store, facts)
    assert d.outcome == State.APPROVED and [m.po_line_no for m in d.lines] == [1, 2]


def test_price_above_tolerance_is_held_and_inside_it_is_not(store):
    over = priced([line("OP-BOX-M", "box", 2000, 0.85), line("OP-TAPE", "tape", 120, 2.40)],
                  supplier_name="Orchid Packaging", supplier_tax_id="201188652W", po_number="PO-26104", bank_account=None)
    assert run(store, over).reasons == [Reason.PRICE_OVER_TOLERANCE]
    inside = priced([line("OP-TAPE", "tape", 200, 2.44)], supplier_name="Orchid Packaging",
                    supplier_tax_id="201188652W", po_number="PO-26127", bank_account=None)
    assert run(store, inside).outcome == State.APPROVED


def test_billing_more_than_received_is_held(store):
    facts = priced([line("KL-PAL", "pallet run", 120, 42.0)], supplier_name="Keystone Logistics",
                   supplier_tax_id="201455320D", po_number="PO-26105", bank_account=None)
    d = run(store, facts)
    assert d.reasons == [Reason.QTY_OVER_RECEIVED] and "received 100" in d.details[0]


def test_earlier_invoices_count_against_the_quantity_received(store):
    # 1,500 received, 1,000 already billed on ORP-7781: 500 more is fine, 800 is not
    supplier = dict(supplier_name="Orchid Packaging", supplier_tax_id="201188652W", po_number="PO-26123", bank_account=None)
    assert run(store, priced([line("OP-BOX-L", "box", 500, 1.10)], **supplier)).outcome == State.APPROVED
    assert run(store, priced([line("OP-BOX-L", "box", 800, 1.10)], **supplier)).reasons == [Reason.QTY_OVER_RECEIVED]


@pytest.mark.parametrize("bad_date", ["2027-03-01", "2024-01-15", "12/03/2026"])
def test_implausible_dates_are_held(store, bad_date):
    assert Reason.INVALID_DATE in run(store, make_facts(invoice_date=bad_date)).reasons


def test_missing_fields_are_held(store):
    d = run(store, make_facts(invoice_number=None, total=None))
    assert Reason.MISSING_FIELDS in d.reasons


def test_normalising_numbers():
    assert invoice_key("INV-002207") == invoice_key("Inv No 2207") == invoice_key("2207") == "2207"
    assert invoice_key("HFS-2207") == invoice_key("hfs 2207") == "HFS2207"
    assert po_key("po 26101") == po_key("PO-26101") == "PO-26101"
    assert po_key("n/a") is None
    assert description_match("Deep cleaning of warehouse floor", "Warehouse floor deep clean, per sqm") > 0.7
