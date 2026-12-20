"""SQLite store for access requests: the request, what the agent planned, what the rules decided, approvals and history.

The identity system is separate (identity.py, behind the MCP server). This store only tracks the workflow.
"""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import TRANSITIONS, State

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, sender TEXT NOT NULL, text TEXT NOT NULL,
    state TEXT NOT NULL, requester_id TEXT, target_id TEXT, plan TEXT, decision TEXT, error TEXT, model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER, received_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
    request_id INTEGER NOT NULL REFERENCES requests(id), approver_id TEXT NOT NULL, decision TEXT NOT NULL,
    note TEXT, decided_at TEXT NOT NULL, PRIMARY KEY (request_id, approver_id));
CREATE TABLE IF NOT EXISTS request_events (
    id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES requests(id), at TEXT NOT NULL,
    from_state TEXT, to_state TEXT NOT NULL, actor TEXT NOT NULL, note TEXT);
"""


class InvalidTransition(Exception):
    """A request was asked to make a state change the workflow does not allow."""


class ActionRefused(Exception):
    """A person asked for something the rules do not let them do. Nothing was written."""


@dataclass
class Request:
    id: int
    event_id: str
    sender: str
    text: str
    state: State
    requester_id: str | None
    target_id: str | None
    plan: dict | None
    decision: dict | None
    error: str | None
    model: str | None
    input_tokens: int
    output_tokens: int
    tool_calls: int
    latency_ms: int | None
    received_at: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _request(row: sqlite3.Row) -> Request:
    return Request(row["id"], row["event_id"], row["sender"], row["text"], State(row["state"]), row["requester_id"],
                   row["target_id"], json.loads(row["plan"]) if row["plan"] else None,
                   json.loads(row["decision"]) if row["decision"] else None, row["error"], row["model"],
                   row["input_tokens"], row["output_tokens"], row["tool_calls"], row["latency_ms"], row["received_at"])


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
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

    def create(self, event_id: str, sender: str, text: str) -> int | None:
        now = _now()
        try:
            with self._db(write=True) as conn:
                rid = conn.execute("INSERT INTO requests (event_id, sender, text, state, received_at, updated_at) "
                                   "VALUES (?, ?, ?, ?, ?, ?)", (event_id, sender.strip().lower(), text, State.RECEIVED, now, now)).lastrowid
                self._log(conn, rid, None, State.RECEIVED, "system", "request received")
                return rid
        except sqlite3.IntegrityError:
            return None

    def get(self, request_id: int) -> Request | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
            return _request(row) if row else None

    def by_event(self, event_id: str) -> Request | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM requests WHERE event_id = ?", (event_id,)).fetchone()
            return _request(row) if row else None

    def requests(self, states: list[State] | None = None) -> list[Request]:
        with self._db() as conn:
            if states:
                rows = conn.execute(f"SELECT * FROM requests WHERE state IN ({', '.join('?' for _ in states)}) ORDER BY id", states)
            else:
                rows = conn.execute("SELECT * FROM requests ORDER BY id")
            return [_request(r) for r in rows]

    def events(self, request_id: int) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute("SELECT at, from_state, to_state, actor, note FROM request_events "
                                                  "WHERE request_id = ? ORDER BY id", (request_id,))]

    def approvals(self, request_id: int) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute("SELECT approver_id, decision, note, decided_at FROM approvals "
                                                  "WHERE request_id = ? ORDER BY decided_at", (request_id,))]

    def _log(self, conn, request_id: int, from_state, to_state, actor: str, note: str) -> None:
        conn.execute("INSERT INTO request_events (request_id, at, from_state, to_state, actor, note) VALUES (?, ?, ?, ?, ?, ?)",
                     (request_id, _now(), from_state, to_state, actor, note))

    def _move(self, conn, request_id: int, to_state: State, actor: str, note: str,
              expect_from: State | None = None, **fields: Any) -> None:
        row = conn.execute("SELECT state FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            raise KeyError(request_id)
        current = State(row["state"])
        if (expect_from is not None and current != expect_from) or to_state not in TRANSITIONS[current]:
            raise InvalidTransition(f"request {request_id} is {current}; cannot move to {to_state}")
        sets = "".join(f", {k} = ?" for k in fields)
        conn.execute(f"UPDATE requests SET state = ?, updated_at = ?{sets} WHERE id = ?", (to_state, _now(), *fields.values(), request_id))
        self._log(conn, request_id, current, to_state, actor, note)

    def transition(self, request_id: int, to_state: State, actor: str, note: str,
                   expect_from: State | None = None, **fields: Any) -> None:
        with self._db(write=True) as conn:
            self._move(conn, request_id, to_state, actor, note, expect_from, **fields)

    def requeue_unfinished(self) -> list[int]:
        with self._db(write=True) as conn:
            for row in conn.execute("SELECT id FROM requests WHERE state = ?", (State.PLANNING,)).fetchall():
                self._move(conn, row["id"], State.RECEIVED, "system", "requeued after restart")
            return [r["id"] for r in conn.execute("SELECT id FROM requests WHERE state = ? ORDER BY id", (State.RECEIVED,))]

    def record_approval(self, request_id: int, approver_id: str, decision: str, note: str) -> list[str]:
        """Record one approver's decision. Returns the approvers still pending."""
        with self._db(write=True) as conn:
            req = _request(conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone())
            if req.state != State.AWAITING_APPROVAL:
                raise InvalidTransition(f"request {request_id} is {req.state}, not awaiting approval")
            needed = [a["person_id"] for a in req.decision["approvers"]]
            if approver_id == req.target_id:
                raise ActionRefused("nobody approves their own access")
            if approver_id not in needed:
                raise ActionRefused(f"{approver_id} is not an approver for this request (needed: {', '.join(needed)})")
            try:
                conn.execute("INSERT INTO approvals (request_id, approver_id, decision, note, decided_at) VALUES (?, ?, ?, ?, ?)",
                             (request_id, approver_id, decision, note, _now()))
            except sqlite3.IntegrityError:
                raise ActionRefused(f"{approver_id} has already decided on this request") from None
            done = {r["approver_id"] for r in conn.execute("SELECT approver_id FROM approvals WHERE request_id = ? "
                                                           "AND decision = 'approve'", (request_id,))}
            self._log(conn, request_id, req.state, req.state, approver_id, f"{decision}. {note}".strip())
            return [a for a in needed if a not in done]

    def metrics(self) -> dict:
        from . import config
        with self._db() as conn:
            by_state = {r["state"]: r["n"] for r in conn.execute("SELECT state, COUNT(*) AS n FROM requests GROUP BY state")}
            planned = conn.execute("SELECT * FROM requests WHERE model IS NOT NULL").fetchall()
            reasons: dict[str, int] = {}
            for r in conn.execute("SELECT decision FROM requests WHERE decision IS NOT NULL"):
                for reason in json.loads(r["decision"]).get("reasons", []):
                    reasons[reason] = reasons.get(reason, 0) + 1
            lat = sorted(r["latency_ms"] for r in planned if r["latency_ms"] is not None)
            auto = conn.execute("SELECT COUNT(*) FROM request_events WHERE to_state = ? AND actor = 'system'",
                                (State.PROVISIONED,)).fetchone()[0]
            return {
                "requests": sum(by_state.values()), "by_state": by_state,
                "provisioned_without_a_person": auto,
                "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
                "latency_ms": {"avg": round(sum(lat) / len(lat)) if lat else None,
                               "p95": lat[math.ceil(0.95 * len(lat)) - 1] if lat else None},
                "tool_calls_per_request": round(sum(r["tool_calls"] for r in planned) / len(planned), 2) if planned else None,
                "tokens": {"input": sum(r["input_tokens"] for r in planned), "output": sum(r["output_tokens"] for r in planned)},
                "model_cost_usd": round(sum(config.model_cost_usd(r["model"], r["input_tokens"], r["output_tokens"])
                                            for r in planned), 4),
            }
