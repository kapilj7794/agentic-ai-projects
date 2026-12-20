"""The workflow end to end with a stand-in for the model: states, money, approvals, retries and permissions."""

import asyncio

import pytest

from refund_ops import workflow
from refund_ops.models import State
from refund_ops.store import InvalidTransition
from refund_ops.worker import Worker

from conftest import FakeExtractor, make_facts


def submit(store, email, event="evt-1"):
    return workflow.accept_ticket(store, event, email, "subject", "body")


def process(store, tid, extractor):
    return asyncio.run(workflow.process_ticket(store, tid, extractor))


def test_valid_claim_is_refunded_and_logged(store):
    tid = submit(store, "aisha.rahman@example.com")
    state = process(store, tid, FakeExtractor(make_facts(order_id="ORD-1001", skus=["KET-02"])))
    t = store.get_ticket(tid)
    assert state == State.RESOLVED
    assert [r["amount"] for r in store.refunds_for_ticket(tid)] == [45.00]
    assert "$45.00" in t.reply and t.reply.startswith("Hi Aisha,")
    assert [e["to_state"] for e in store.events(tid)] == ["received", "processing", "resolved"]
    assert (t.llm_requests, t.input_tokens, t.output_tokens) == (2, 100, 20)


def test_approval_path_pays_only_after_approval_and_only_once(store):
    tid = submit(store, "chloe.tan@example.com")
    process(store, tid, FakeExtractor(make_facts(issue="defective", order_id="ORD-1003", skus=["MXR-01"])))
    assert store.get_ticket(tid).state == State.AWAITING_APPROVAL
    assert store.refunds_for_ticket(tid) == []

    workflow.approve(store, tid, "dana")
    assert store.get_ticket(tid).state == State.RESOLVED
    assert store.get_ticket(tid).reviewed_by == "dana"
    assert [r["amount"] for r in store.refunds_for_ticket(tid)] == [349.00]

    with pytest.raises(InvalidTransition):
        workflow.approve(store, tid, "dana")  # double click
    assert len(store.refunds_for_ticket(tid)) == 1


def test_rejection_moves_no_money(store):
    tid = submit(store, "chloe.tan@example.com")
    process(store, tid, FakeExtractor(make_facts(issue="defective", order_id="ORD-1003", skus=["MXR-01"])))
    workflow.reject(store, tid, "dana", "used for commercial baking")
    t = store.get_ticket(tid)
    assert t.state == State.RESOLVED and t.decision.reason == "rejected_by_reviewer"
    assert store.refunds_for_ticket(tid) == []


def test_unknown_sender_gets_a_question_and_the_model_is_never_called(store):
    tid = submit(store, "nobody@example.net")
    fake = FakeExtractor(make_facts())
    assert process(store, tid, fake) == State.NEEDS_INFO
    assert fake.calls == 0
    assert "couldn't find an account" in store.get_ticket(tid).reply


def test_agent_naming_someone_elses_order_cannot_cause_a_refund(store):
    # Even if the model is fooled into returning Aisha's order for Ivan, the store hides it.
    tid = submit(store, "ivan.petrov@example.com")
    state = process(store, tid, FakeExtractor(make_facts(order_id="ORD-1001", skus=["KET-02"])))
    assert state == State.NEEDS_INFO
    assert store.refunds_for_ticket(tid) == []


def test_guessed_order_asks_the_customer_and_moves_no_money(store):
    tid = workflow.accept_ticket(store, "evt-r", "rita.gomez@example.com", "Leaking kettle", "My kettle leaks")
    state = process(store, tid, FakeExtractor(make_facts(issue="defective", order_id="ORD-1019", skus=["KET-02"])))
    t = store.get_ticket(tid)
    assert state == State.NEEDS_INFO and store.refunds_for_ticket(tid) == []
    assert "ORD-1018, ORD-1019" in t.reply


def test_guard_blocks_a_wrong_policy_decision_and_hands_it_to_a_person(store, monkeypatch):
    # Simulate a policy bug that tries to pay $500 for a $45 kettle. The store's guard must refuse,
    # and the ticket must go to a person rather than be retried.
    from refund_ops import policy
    from refund_ops.models import Action, Decision, RefundLine
    bad = Decision(action=Action.REFUND, reason="bug", order_id="ORD-1001",
                   lines=[RefundLine(sku="KET-02", name="Glass Kettle", amount=500.00)])
    monkeypatch.setattr(policy, "decide", lambda *args: bad)

    tid = submit(store, "aisha.rahman@example.com")
    state = process(store, tid, FakeExtractor(make_facts(order_id="ORD-1001", skus=["KET-02"])))
    t = store.get_ticket(tid)
    assert state == State.ESCALATED and t.decision.reason == "refund_blocked_by_guard"
    assert "RefundRejected" in t.error and store.refunds_for_ticket(tid) == []


def test_worker_retries_then_succeeds(store):
    tid = submit(store, "aisha.rahman@example.com")
    fake = FakeExtractor(make_facts(order_id="ORD-1001", skus=["KET-02"]), fail_times=2)
    run_worker(store, fake, [tid])
    t = store.get_ticket(tid)
    assert (t.state, t.attempts, fake.calls) == (State.RESOLVED, 3, 3)
    assert len(store.refunds_for_ticket(tid)) == 1


def test_worker_escalates_after_repeated_failures(store):
    tid = submit(store, "aisha.rahman@example.com")
    run_worker(store, FakeExtractor(make_facts(), fail_times=99), [tid])
    t = store.get_ticket(tid)
    assert t.state == State.ESCALATED and "TimeoutError" in t.error
    assert "passed your message to a member of our team" in t.reply


def test_tickets_interrupted_by_a_restart_are_finished(store):
    tid = submit(store, "aisha.rahman@example.com")
    store.transition(tid, State.PROCESSING)  # the process died mid-ticket

    async def go():
        worker = Worker(store, FakeExtractor(make_facts(order_id="ORD-1001", skus=["KET-02"])), backoff_s=0)
        worker.start()
        assert worker.resume_unfinished() == 1
        await worker.drain()
        await worker.stop()
    asyncio.run(go())

    assert store.get_ticket(tid).state == State.RESOLVED
    assert len(store.refunds_for_ticket(tid)) == 1


def test_settled_tickets_cannot_be_reopened(store):
    tid = submit(store, "aisha.rahman@example.com")
    process(store, tid, FakeExtractor(make_facts(order_id="ORD-1001", skus=["KET-02"])))
    with pytest.raises(InvalidTransition):
        store.transition(tid, State.PROCESSING)


def run_worker(store, extractor, ticket_ids):
    async def go():
        worker = Worker(store, extractor, concurrency=2, backoff_s=0)
        worker.start()
        for tid in ticket_ids:
            worker.submit(tid)
        await worker.drain()
        await worker.stop()
    asyncio.run(go())
