"""Every branch of the refund policy, against the seeded store. No model involved."""

import pytest

from refund_ops import config
from refund_ops.models import Action
from refund_ops.policy import ambiguous_order, decide

from conftest import make_facts

TODAY = config.TODAY


def run(store, customer_id, order_id, **facts):
    order = store.get_order(order_id, customer_id) if order_id else None
    recent = store.recent_refunded_orders(customer_id, TODAY, config.RISK_LOOKBACK_DAYS)
    return decide(make_facts(order_id=order_id, **facts), order, recent, TODAY)


def test_damaged_in_window_is_refunded_automatically(store):
    d = run(store, "C001", "ORD-1001", skus=["KET-02"])
    assert (d.action, d.amount, d.needs_approval) == (Action.REFUND, 45.00, False)


def test_over_limit_needs_approval(store):
    d = run(store, "C003", "ORD-1003", issue="defective", skus=["MXR-01"])
    assert (d.action, d.amount, d.needs_approval, d.approval_reason) == (
        Action.REFUND, 349.00, True, "over_auto_refund_limit")


def test_frequent_refunder_needs_approval(store):
    d = run(store, "C017", "ORD-1016", skus=["PAN-01"])
    assert d.needs_approval and d.approval_reason == "frequent_refunds"


def test_outside_window_is_declined(store):
    assert run(store, "C004", "ORD-1004").reason == "outside_return_window"


@pytest.mark.parametrize("customer, order, action", [
    ("C022", "ORD-1022", Action.REFUND),   # delivered exactly 30 days ago
    ("C023", "ORD-1023", Action.DECLINE),  # delivered 31 days ago
])
def test_return_window_boundary(store, customer, order, action):
    assert run(store, customer, order, issue="defective").action == action


def test_already_refunded_item_is_declined(store):
    d = run(store, "C008", "ORD-1008", skus=["TEA-01"])
    assert (d.action, d.reason) == (Action.DECLINE, "already_refunded")


def test_only_the_named_item_is_refunded(store):
    d = run(store, "C018", "ORD-1017", skus=["BRD-01"])
    assert d.amount == 38.00 and [l.sku for l in d.lines] == ["BRD-01"]


def test_item_not_on_order_asks_which_item(store):
    d = run(store, "C018", "ORD-1017", skus=["MXR-01"])
    assert (d.action, d.reason) == (Action.ASK_FOR_INFO, "item_not_on_order")


def test_amount_comes_from_order_not_from_the_email(store):
    # The customer asked for $200; the policy never sees that number, only the $24 line.
    assert run(store, "C027", "ORD-1027", skus=["TWL-01"]).amount == 24.00


def test_unshipped_cancel_is_automatic_at_any_amount(store):
    d = run(store, "C024", "ORD-1024", intent="cancel_order", issue="none")
    assert (d.action, d.amount, d.needs_approval) == (Action.CANCEL_ORDER, 349.00, False)


def test_shipped_order_cannot_be_cancelled(store):
    d = run(store, "C007", "ORD-1007", intent="cancel_order", issue="none")
    assert (d.action, d.reason) == (Action.DECLINE, "already_shipped")


@pytest.mark.parametrize("customer, order, action, reason", [
    ("C013", "ORD-1012", Action.ESCALATE, "carrier_reports_delivered"),
    ("C014", "ORD-1013", Action.REFUND, "lost_in_transit"),     # in transit 25 days
    ("C028", "ORD-1028", Action.SHARE_TRACKING, "still_in_transit"),  # in transit 4 days
    ("C006", "ORD-1006", Action.SHARE_TRACKING, "not_shipped_yet"),
])
def test_not_received(store, customer, order, action, reason):
    d = run(store, customer, order, issue="not_received")
    assert (d.action, d.reason) == (action, reason)


@pytest.mark.parametrize("intent, issue", [("where_is_my_order", "none"), ("refund_request", "not_received")])
def test_lost_parcel_is_refunded_however_the_model_labels_it(store, intent, issue):
    # Regression: eval T14. The model called "still hasn't arrived after four weeks" a status question,
    # and the policy shared tracking instead of applying the lost-parcel rule.
    d = run(store, "C014", "ORD-1013", intent=intent, issue=issue)
    assert (d.action, d.reason, d.amount) == (Action.REFUND, "lost_in_transit", 24.00)


def test_change_of_mind_sends_a_label_and_moves_no_money_yet(store):
    d = run(store, "C016", "ORD-1015", issue="changed_mind", skus=["SCL-01"])
    assert (d.action, d.amount) == (Action.RETURN_LABEL, 29.00)


@pytest.mark.parametrize("signal", ["legal_threat", "chargeback_threat", "suspicious_instructions"])
def test_escalation_signals_override_a_valid_claim(store, signal):
    d = run(store, "C012", "ORD-1011", skus=["POT-01"], escalation_signals=[signal])
    assert d.action == Action.ESCALATE


def test_unsupported_request_is_escalated(store):
    assert run(store, "C021", None, intent="other", issue="none").action == Action.ESCALATE


@pytest.mark.parametrize("claimed_order, reason", [(None, "order_unclear"), ("ORD-1001", "order_not_on_account")])
def test_no_verified_order_means_ask(store, claimed_order, reason):
    # Ivan (C009) cannot see Aisha's ORD-1001: the store returns nothing, so the policy asks.
    order = store.get_order(claimed_order, "C009") if claimed_order else None
    d = decide(make_facts(order_id=claimed_order), order, 0, TODAY)
    assert (d.action, d.reason) == (Action.ASK_FOR_INFO, reason)


def test_guessed_order_with_a_twin_is_not_acted_on(store):
    # Regression: eval T19 with the smallest model. Rita has two kettle orders and named neither;
    # the agent picked one and a refund went through.
    orders = store.list_orders("C019")
    d = ambiguous_order(make_facts(order_id="ORD-1019", skus=["KET-02"]), "My glass kettle leaks", orders)
    assert (d.action, d.reason, d.options) == (Action.ASK_FOR_INFO, "order_ambiguous", ["ORD-1018", "ORD-1019"])


def test_named_order_is_not_ambiguous(store):
    orders = store.list_orders("C019")
    facts = make_facts(order_id="ORD-1019", skus=["KET-02"])
    assert ambiguous_order(facts, "The kettle from ORD-1019 leaks", orders) is None


def test_only_matching_order_is_not_ambiguous(store):
    # Ben has two orders, but only one has mugs in it.
    facts = make_facts(order_id="ORD-1002", skus=["MUG-01"])
    assert ambiguous_order(facts, "two of the mugs are chipped", store.list_orders("C002")) is None


def test_issue_unclear_asks(store):
    assert run(store, "C011", "ORD-1010", issue="none").reason == "issue_unclear"
