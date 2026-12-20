"""The store's last line of defence: money moves only if the order data allows it, and never twice."""

import pytest

from refund_ops import config
from refund_ops.models import RefundLine, State
from refund_ops.store import MoneyMove, RefundRejected


def ticket(store, event="evt-x"):
    tid = store.create_ticket(event, "someone@example.com", "s", "b")
    store.transition(tid, State.PROCESSING)
    return tid


def pay(store, tid, order_id, customer_id, sku, amount, cancel=False):
    move = MoneyMove(order_id, customer_id, [RefundLine(sku=sku, name=sku, amount=amount)], cancel_order=cancel)
    store.transition(tid, State.RESOLVED, money=move, today=config.TODAY)


def test_refund_more_than_the_line_is_rejected_and_nothing_changes(store):
    tid = ticket(store)
    with pytest.raises(RefundRejected):
        pay(store, tid, "ORD-1001", "C001", "KET-02", 500.00)
    assert store.refunds_for_ticket(tid) == []
    assert store.get_ticket(tid).state == State.PROCESSING  # the state change rolled back with the refund


def test_refund_on_another_customers_order_is_rejected(store):
    with pytest.raises(RefundRejected):
        pay(store, ticket(store), "ORD-1001", "C009", "KET-02", 45.00)


def test_already_refunded_line_cannot_be_refunded_again(store):
    with pytest.raises(RefundRejected):
        pay(store, ticket(store), "ORD-1008", "C008", "TEA-01", 42.00)


@pytest.mark.parametrize("amount", [0, -10.00])
def test_non_positive_amount_is_rejected(store, amount):
    with pytest.raises(RefundRejected):
        pay(store, ticket(store), "ORD-1001", "C001", "KET-02", amount)


def test_sku_not_on_order_is_rejected(store):
    with pytest.raises(RefundRejected):
        pay(store, ticket(store), "ORD-1001", "C001", "MXR-01", 10.00)


def test_shipped_order_cannot_be_cancelled(store):
    with pytest.raises(RefundRejected):
        pay(store, ticket(store), "ORD-1007", "C007", "BLN-01", 159.00, cancel=True)


def test_same_ticket_never_pays_twice(store):
    tid = ticket(store)
    move = MoneyMove("ORD-1001", "C001", [RefundLine(sku="KET-02", name="Glass Kettle", amount=45.00)])
    with store._db(write=True) as conn:
        store._move_money(conn, move, tid, config.TODAY)
        store._move_money(conn, move, tid, config.TODAY)  # e.g. a retry after a crash
    assert len(store.refunds_for_ticket(tid)) == 1
