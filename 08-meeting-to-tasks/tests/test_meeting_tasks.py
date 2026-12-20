"""Owner and deadline rules, the API client under faults, and the sync's exactly-once behaviour. No model calls."""

import asyncio
from datetime import date

import httpx
import pytest

from meeting_tasks.core import ActionItem, MeetingNotes, Store, parse_due, resolve_owner
from meeting_tasks.lark_client import LarkError, LarkTasks, client_token
from meeting_tasks.lark_mock import Faults, create_mock

MEETING = date(2026, 12, 8)  # a Tuesday


@pytest.mark.parametrize("said, owner, problem", [
    ("Priya", "ou_103", None), ("Alex Wong", "ou_102", None), ("ML", "ou_107", None), ("Dan", "ou_106", None),
    ("Alex", None, "could be Alex Tan or Alex Wong"), ("Sam", None, "not in the team directory"), (None, None, "no owner")])
def test_owners_are_resolved_or_held_never_guessed(said, owner, problem):
    got, why = resolve_owner(said)
    assert got == owner and (problem is None or problem in why)


@pytest.mark.parametrize("said, due", [("by Friday", "2026-12-11"), ("next week", "2026-12-18"), ("tomorrow", "2026-12-09"),
                                       ("end of month", "2026-12-31"), ("by the 15th", "2026-12-15"), ("due thurs", "2026-12-10"),
                                       ("no deadline yet", None), (None, None)])
def test_deadlines_are_converted_by_code(said, due):
    assert parse_due(said, MEETING) == (due, None)


def test_unreadable_or_impossible_deadlines_are_held():
    assert "couldn't read" in parse_due("sometime soon", MEETING)[1]
    assert "before the meeting" in parse_due("2026-11-01", MEETING)[1]


def client_for(mock, **kw):
    return LarkTasks("http://mock", "cli_demo", "demo-secret", transport=httpx.ASGITransport(app=mock), base_delay_s=0.01, **kw)


def test_creates_happen_exactly_once_under_errors_rate_limits_and_expiring_tokens():
    mock = create_mock(faults=Faults(token_ttl_s=1, rate_per_s=20, error_rate=0.3))

    async def go():
        c = client_for(mock)
        for _ in range(2):  # the whole batch twice: a retry storm or a re-run must not duplicate anything
            await asyncio.gather(*[c.create_task(f"T{i}", "", None, "ou_1", client_token("m", str(i))) for i in range(25)])
        tasks = await c.list_tasks(page_size=10)
        await c.close()
        return tasks, c.stats

    tasks, stats = asyncio.run(go())
    assert len(tasks) == 25 and len({t["client_token"] for t in tasks}) == 25
    assert mock.state.stats["server_errors"] > 0 and stats["token_refreshes"] < 20  # refreshed when needed, not per call


def test_an_expired_token_is_refreshed_and_the_call_retried():
    mock = create_mock(faults=Faults(token_ttl_s=0.01))

    async def go():
        c = client_for(mock)
        await c._token_value()
        c._refresh_at = float("inf")  # pretend the client thinks its token is still good
        await asyncio.sleep(0.05)
        task = await c.create_task("T", "", None, "ou_1", "tok-1")
        await c.close()
        return task, c.stats

    task, stats = asyncio.run(go())
    assert task["summary"] == "T" and mock.state.stats["expired_tokens"] == 1 and stats["token_refreshes"] == 2


def notes(*items):
    return MeetingNotes(decisions=["a decision"], action_items=[ActionItem(task=t, owner_as_said=o, due_as_said=d) for t, o, d in items])


def test_held_items_are_not_synced_until_the_organiser_resolves_them(tmp_path):
    store = Store(tmp_path / "t.db")
    items = store.add_meeting("m1", "Ops", MEETING, notes(("Update the contract", "Alex", "by Friday"), ("Send forecast", "Priya", None)), {})
    assert [i["status"] for i in items] == ["needs_organiser", "ready"]
    mock = create_mock()

    async def go():
        c = client_for(mock)
        first = await store.sync(c)
        store.assign("m1", 1, "ou_101", None)
        second = await store.sync(c)
        third = await store.sync(c)
        await c.close()
        return first, second, third

    assert asyncio.run(go()) == ({"created": 1, "failed": 0}, {"created": 1, "failed": 0}, {"created": 0, "failed": 0})
    assert len(mock.state.tasks) == 2


def test_a_failed_sync_is_retried_next_time_without_duplicates(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_meeting("m1", "Ops", MEETING, notes(("Send forecast", "Priya", "by Friday")), {})
    always_down = create_mock(faults=Faults(error_rate=1.0))
    healthy = create_mock()

    async def go():
        down = client_for(always_down, max_attempts=2)
        r1 = await store.sync(down)
        await down.close()
        up = client_for(healthy)
        r2 = await store.sync(up)
        await up.close()
        return r1, r2

    assert asyncio.run(go()) == ({"created": 0, "failed": 1}, {"created": 1, "failed": 0})
    assert store.items("m1")[0]["status"] == "synced"


def test_the_same_meeting_twice_adds_nothing(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_meeting("m1", "Ops", MEETING, notes(("Send forecast", "Priya", None)), {})
    store.add_meeting("m1", "Ops", MEETING, notes(("Send forecast", "Priya", None), ("Other", "Priya", None)), {})
    assert len(store.items("m1")) == 1


def test_auth_failure_is_not_retried_forever():
    mock = create_mock()

    async def go():
        c = LarkTasks("http://mock", "cli_demo", "wrong-secret", transport=httpx.ASGITransport(app=mock))
        try:
            await c.create_task("T", "", None, "ou_1", "x")
        finally:
            await c.close()

    with pytest.raises(LarkError, match="auth failed"):
        asyncio.run(go())
