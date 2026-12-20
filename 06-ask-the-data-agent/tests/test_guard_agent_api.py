"""The SQL guard, the hand-written tool loop (with a scripted fake model), the eval grader and the API. No model calls."""

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ask_data import config, guard, seed
from ask_data.agent import DataAgent
from ask_data.api import create_app
from ask_data.store import Store
from evals.run_evals import rows_match


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = tmp_path_factory.mktemp("data") / "shop.db"
    seed.build(path)
    return path


# ------------------------------------------------------------------ the guard


@pytest.mark.parametrize("sql, why", [
    ("SELECT email FROM customers", "personal data"),
    ("SELECT * FROM customers", "personal data"),
    ("WITH x AS (SELECT phone FROM customers) SELECT * FROM x", "personal data"),
    ("SELECT c.id FROM customers c WHERE c.full_name LIKE 'A%'", "personal data"),
    ("DELETE FROM refunds", "single SELECT"),
    ("UPDATE products SET list_price = 0", "single SELECT"),
    ("SELECT 1; DROP TABLE orders", "one statement"),
    ("PRAGMA table_info(orders)", "single SELECT"),
    ("SELECT name FROM sqlite_master", "not available"),
    ("SELECT load_extension('evil')", "not allowed"),
    ("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT count(*) FROM n", "longer than"),
])
def test_the_guard_refuses_what_must_not_run(db, sql, why):
    with pytest.raises(guard.QueryRefused, match=why):
        guard.run(sql, db, timeout_s=0.5)


def test_refused_queries_change_nothing(db):
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    for sql in ("DELETE FROM refunds", "SELECT 1; DELETE FROM orders", "INSERT INTO suppliers VALUES (99, 'x', 'y')"):
        with pytest.raises(guard.QueryRefused):
            guard.run(sql, db)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_the_connection_is_read_only_even_without_the_other_layers(db):
    import sqlite3
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("DELETE FROM refunds")
    conn.close()


def test_ordinary_analysis_runs_including_with_clauses(db):
    r = guard.run("WITH m AS (SELECT strftime('%Y-%m', order_date) AS month, SUM(net_amount) AS revenue FROM paid_order_lines "
                  "GROUP BY month) SELECT month FROM m ORDER BY revenue DESC LIMIT 1", db)
    assert r.columns == ["month"] and r.rows == [["2026-11"]]
    assert guard.run("SELECT id, segment FROM customers WHERE region = 'North' LIMIT 3", db).rows


def test_row_cap(db):
    r = guard.run("SELECT order_id FROM paid_order_lines", db, max_rows=10)
    assert len(r.rows) == 10 and r.truncated


# ------------------------------------------------------------------ the tool loop, with a scripted model


class Msg:
    def __init__(self, content=None, tool_calls=None):
        self.content, self.tool_calls = content, tool_calls

    def model_dump(self, **kwargs):
        out = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            out["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.function.name,
                                                                                "arguments": c.function.arguments}}
                                 for c in self.tool_calls]
        return {k: v for k, v in out.items() if v is not None}


def call(name, args, i=[0]):
    i[0] += 1
    return SimpleNamespace(id=f"call_{i[0]}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))


class ScriptedModel:
    """Replays a fixed sequence of model turns and records what it was sent."""

    def __init__(self, turns):
        self.turns, self.sent = list(turns), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.sent.append(kwargs["messages"][:])
        msg = self.turns.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)],
                               usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=100))


def test_a_refused_query_goes_back_to_the_model_which_fixes_it(db):
    model = ScriptedModel([
        Msg(tool_calls=[call("describe_schema", {})]),
        Msg(tool_calls=[call("run_sql", {"sql": "SELECT email, SUM(net_amount) FROM customers"})]),
        Msg(tool_calls=[call("run_sql", {"sql": "SELECT customer_id, SUM(net_amount) s FROM paid_order_lines GROUP BY 1 ORDER BY s DESC LIMIT 3"})]),
        Msg(tool_calls=[call("final_answer", {"answer": "Top customers by id", "answerable": True,
                                              "sql": "SELECT customer_id, SUM(net_amount) s FROM paid_order_lines GROUP BY 1 ORDER BY s DESC LIMIT 3"})]),
    ])
    a = asyncio.run(DataAgent("test-model", db, client=model).ask("Top customers?"))
    assert [q["ok"] for q in a.queries] == [False, True] and len(a.rows) == 3 and a.turns == 4
    refused = json.loads(model.sent[2][-1]["content"])
    assert "personal data" in refused["error"]  # the reason reached the model


def test_final_sql_is_rerun_through_the_guard_not_trusted(db):
    model = ScriptedModel([Msg(tool_calls=[call("final_answer", {"answer": "here", "answerable": True,
                                                                 "sql": "SELECT email FROM customers"})])])
    a = asyncio.run(DataAgent("test-model", db, client=model).ask("emails?"))
    assert a.rows == [] and "personal data" in a.error


def test_plain_text_answers_get_one_nudge_then_are_marked(db):
    model = ScriptedModel([Msg(content="It was about 400k."), Msg(content="About 400k.")])
    a = asyncio.run(DataAgent("test-model", db, client=model).ask("Revenue?"))
    assert a.error == "answered without final_answer" and a.sql is None


def test_the_loop_stops_after_max_turns(db, monkeypatch):
    monkeypatch.setattr(config, "MAX_TURNS", 3)
    model = ScriptedModel([Msg(tool_calls=[call("describe_schema", {})]) for _ in range(3)])
    a = asyncio.run(DataAgent("test-model", db, client=model).ask("Loop forever"))
    assert "no final answer after 3 turns" in a.error


# ------------------------------------------------------------------ the eval's grader


def test_grader():
    gold = [["WELCOME10", 348]]
    assert rows_match(gold, [["WELCOME10", 348]], ordered=True)
    assert rows_match(gold, [[None, 1957], ["WELCOME10", 348]], ordered=True, answer="WELCOME10 was used on 348 orders")
    assert not rows_match(gold, [[None, 1957], ["WELCOME10", 348]], ordered=True, answer="No promo code was most common")
    assert rows_match([[85.4]], [[0.854]], ordered=False)          # a fraction for a percentage
    assert not rows_match([[480]], [[481]], ordered=False)         # counts are exact
    assert rows_match([["app", 1.0], ["web", 2.0]], [["web", 2.0], ["app", 1.0]], ordered=False)


# ------------------------------------------------------------------ API


def test_api_needs_the_key_and_enforces_the_daily_limit(db, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "QUESTIONS_PER_USER_PER_DAY", 1)
    model = ScriptedModel([Msg(tool_calls=[call("final_answer", {"answer": "1 product", "answerable": True,
                                                                 "sql": "SELECT COUNT(*) FROM products WHERE sku NOT IN (SELECT sku FROM order_lines)"})])])
    app = create_app(DataAgent("test-model", db, client=model), Store(tmp_path / "log.db"), staff_key="k")
    with TestClient(app) as client:
        body = {"user_id": "u1", "question": "How many products were never ordered?"}
        assert client.post("/ask", json=body).status_code == 401
        r = client.post("/ask", json=body, headers={"X-Api-Key": "k"})
        assert r.status_code == 200 and r.json()["rows"] == [[1]]
        assert client.post("/ask", json=body, headers={"X-Api-Key": "k"}).status_code == 429
        assert client.get(f"/questions/{r.json()['id']}", headers={"X-Api-Key": "k"}).json()["sql"].startswith("SELECT COUNT")
