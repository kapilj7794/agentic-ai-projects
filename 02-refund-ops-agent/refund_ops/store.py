"""SQLite store: the source of truth for customers, orders, refunds and tickets.

Every write that changes a ticket's state runs in one transaction together with any money it moves,
so a ticket can never end up "resolved" without its refund, or refunded without being resolved.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import TRANSITIONS, Customer, Decision, Line, Order, RefundLine, Shipment, State, Ticket, TicketFacts

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY, name TEXT NOT NULL, price REAL NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(id),
    placed_at TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_lines (
    order_id TEXT NOT NULL REFERENCES orders(id), sku TEXT NOT NULL REFERENCES products(sku),
    qty INTEGER NOT NULL, unit_price REAL NOT NULL, PRIMARY KEY (order_id, sku));
CREATE TABLE IF NOT EXISTS shipments (
    order_id TEXT PRIMARY KEY REFERENCES orders(id), carrier TEXT NOT NULL, tracking_number TEXT NOT NULL,
    status TEXT NOT NULL, shipped_at TEXT NOT NULL, delivered_at TEXT);
CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), sku TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount > 0), created_at TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE, ticket_id INTEGER);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, from_email TEXT NOT NULL,
    subject TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    facts TEXT, decision TEXT, reply TEXT, error TEXT, latency_ms INTEGER,
    llm_requests INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0, reviewed_by TEXT,
    received_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticket_events (
    id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id), at TEXT NOT NULL,
    from_state TEXT, to_state TEXT NOT NULL, note TEXT);
"""


class RefundRejected(Exception):
    """A refund failed a safety check. Nothing was written."""


class InvalidTransition(Exception):
    """A ticket was asked to make a state change the workflow does not allow."""


@dataclass
class MoneyMove:
    """Money a state change should move: refund these lines, optionally cancelling the order first."""

    order_id: str
    customer_id: str
    lines: list[RefundLine]
    cancel_order: bool = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")  # take the write lock up front: no lost updates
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

    # ------------------------------------------------------------ customers and orders

    def customer_by_email(self, email: str) -> Customer | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM customers WHERE lower(email) = lower(?)", (email.strip(),)
            ).fetchone()
        return Customer(**row) if row else None

    def list_orders(self, customer_id: str) -> list[Order]:
        with self._db() as conn:
            ids = conn.execute(
                "SELECT id FROM orders WHERE customer_id = ? ORDER BY placed_at DESC", (customer_id,)
            ).fetchall()
            return [self._load_order(conn, row["id"]) for row in ids]

    def get_order(self, order_id: str, customer_id: str) -> Order | None:
        """An order, but only if it belongs to this customer. Other customers' orders do not exist here."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT id FROM orders WHERE id = ? AND customer_id = ?", (order_id.strip().upper(), customer_id)
            ).fetchone()
            return self._load_order(conn, row["id"]) if row else None

    def _load_order(self, conn: sqlite3.Connection, order_id: str) -> Order:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        lines = conn.execute(
            """SELECT l.sku, p.name, l.qty, l.unit_price,
                      (SELECT COALESCE(SUM(r.amount), 0) FROM refunds r
                        WHERE r.order_id = l.order_id AND r.sku = l.sku) AS refunded
               FROM order_lines l JOIN products p ON p.sku = l.sku
               WHERE l.order_id = ? ORDER BY l.sku""",
            (order_id,),
        ).fetchall()
        ship = conn.execute("SELECT * FROM shipments WHERE order_id = ?", (order_id,)).fetchone()
        return Order(
            id=order["id"],
            customer_id=order["customer_id"],
            placed_at=date.fromisoformat(order["placed_at"]),
            status=order["status"],
            lines=[Line(**dict(line)) for line in lines],
            shipment=Shipment(**{k: ship[k] for k in ship.keys() if k != "order_id"}) if ship else None,
        )

    def recent_refunded_orders(self, customer_id: str, today: date, days: int) -> int:
        since = (today - timedelta(days=days)).isoformat()
        with self._db() as conn:
            return conn.execute(
                """SELECT COUNT(DISTINCT r.order_id) FROM refunds r JOIN orders o ON o.id = r.order_id
                   WHERE o.customer_id = ? AND r.created_at >= ?""",
                (customer_id, since),
            ).fetchone()[0]

    def refunds_for_ticket(self, ticket_id: int) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM refunds WHERE ticket_id = ? ORDER BY id", (ticket_id,)).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------ money: the guarded path

    def _move_money(self, conn: sqlite3.Connection, move: MoneyMove, ticket_id: int, today: date) -> None:
        """Refund (and optionally cancel) inside the caller's transaction, re-checking everything against the data.

        The policy has already decided; this is the last line of defence if the policy or the model is wrong.
        """
        owner = conn.execute("SELECT customer_id, status FROM orders WHERE id = ?", (move.order_id,)).fetchone()
        if owner is None or owner["customer_id"] != move.customer_id:
            raise RefundRejected(f"order {move.order_id} does not belong to customer {move.customer_id}")

        if move.cancel_order:
            shipped = conn.execute("SELECT 1 FROM shipments WHERE order_id = ?", (move.order_id,)).fetchone()
            if owner["status"] != "unfulfilled" or shipped:
                raise RefundRejected(f"order {move.order_id} has shipped or is already cancelled")
            conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (move.order_id,))

        for line in move.lines:
            key = f"ticket-{ticket_id}:{move.order_id}:{line.sku}"
            if conn.execute("SELECT 1 FROM refunds WHERE idempotency_key = ?", (key,)).fetchone():
                continue  # this ticket already paid this line: never pay twice
            if line.amount <= 0:
                raise RefundRejected(f"refund amount must be positive, got {line.amount}")
            row = conn.execute(
                """SELECT l.qty * l.unit_price AS total,
                          (SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE order_id = l.order_id AND sku = l.sku)
                          AS refunded
                   FROM order_lines l WHERE l.order_id = ? AND l.sku = ?""",
                (move.order_id, line.sku),
            ).fetchone()
            if row is None:
                raise RefundRejected(f"{line.sku} is not on order {move.order_id}")
            remaining = round(row["total"] - row["refunded"], 2)
            if line.amount > remaining + 0.005:
                raise RefundRejected(f"{line.sku}: refund {line.amount:.2f} exceeds the {remaining:.2f} still refundable")
            conn.execute(
                "INSERT INTO refunds (order_id, sku, amount, created_at, idempotency_key, ticket_id) VALUES (?,?,?,?,?,?)",
                (move.order_id, line.sku, round(line.amount, 2), today.isoformat(), key, ticket_id),
            )

    # ------------------------------------------------------------ tickets

    def create_ticket(self, event_id: str, from_email: str, subject: str, body: str) -> int | None:
        """Store a new ticket. Returns None if this event was already received (webhooks get redelivered)."""
        now = _now()
        try:
            with self._db(write=True) as conn:
                cur = conn.execute(
                    """INSERT INTO tickets (event_id, from_email, subject, body, state, received_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, from_email, subject, body, State.RECEIVED.value, now, now),
                )
                ticket_id = cur.lastrowid
                conn.execute(
                    "INSERT INTO ticket_events (ticket_id, at, from_state, to_state, note) VALUES (?, ?, NULL, ?, ?)",
                    (ticket_id, now, State.RECEIVED.value, f"event {event_id}"),
                )
                return ticket_id
        except sqlite3.IntegrityError:
            return None

    def transition(
        self,
        ticket_id: int,
        to_state: State,
        note: str = "",
        *,
        money: MoneyMove | None = None,
        today: date | None = None,
        **fields: Any,
    ) -> None:
        """Move a ticket to a new state, with any money it moves, in one transaction."""
        with self._db(write=True) as conn:
            row = conn.execute("SELECT state FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise KeyError(f"no ticket {ticket_id}")
            current = State(row["state"])
            if to_state not in TRANSITIONS[current]:
                raise InvalidTransition(f"ticket {ticket_id}: {current} -> {to_state} is not allowed")
            if money is not None:
                self._move_money(conn, money, ticket_id, today or date.today())
            values = {k: _to_column(v) for k, v in fields.items()}
            values.update(state=to_state.value, updated_at=_now())
            conn.execute(
                f"UPDATE tickets SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                [*values.values(), ticket_id],
            )
            conn.execute(
                "INSERT INTO ticket_events (ticket_id, at, from_state, to_state, note) VALUES (?, ?, ?, ?, ?)",
                (ticket_id, _now(), current.value, to_state.value, note),
            )

    def get_ticket(self, ticket_id: int) -> Ticket:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise KeyError(f"no ticket {ticket_id}")
        data = dict(row)
        data["facts"] = TicketFacts.model_validate_json(data["facts"]) if data["facts"] else None
        data["decision"] = Decision.model_validate_json(data["decision"]) if data["decision"] else None
        return Ticket(**data)

    def tickets(self, states: list[State] | None = None) -> list[Ticket]:
        with self._db() as conn:
            if states:
                marks = ", ".join("?" for _ in states)
                ids = conn.execute(f"SELECT id FROM tickets WHERE state IN ({marks}) ORDER BY id", [s.value for s in states])
            else:
                ids = conn.execute("SELECT id FROM tickets ORDER BY id")
            ids = [row["id"] for row in ids.fetchall()]
        return [self.get_ticket(i) for i in ids]

    def events(self, ticket_id: int) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT at, from_state, to_state, note FROM ticket_events WHERE ticket_id = ? ORDER BY id",
                (ticket_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------ monitoring

    def metrics(self) -> dict[str, Any]:
        with self._db() as conn:
            by_state = {row[0]: row[1] for row in conn.execute("SELECT state, COUNT(*) FROM tickets GROUP BY state")}
            work = conn.execute(
                """SELECT latency_ms, llm_requests, input_tokens, output_tokens, attempts, reviewed_by, state, error
                   FROM tickets WHERE latency_ms IS NOT NULL OR error IS NOT NULL"""
            ).fetchall()
            paid = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM refunds WHERE ticket_id IS NOT NULL"
            ).fetchone()
        latencies = sorted(row["latency_ms"] for row in work if row["latency_ms"] is not None)
        handled = len(work)
        human = sum(
            1 for row in work if row["state"] in (State.AWAITING_APPROVAL, State.ESCALATED) or row["reviewed_by"]
        )
        return {
            "tickets_by_state": by_state,
            "tickets_handled": handled,
            "automation_rate": round((handled - human) / handled, 3) if handled else None,
            "needs_a_person": human,
            "approval_queue": by_state.get(State.AWAITING_APPROVAL, 0),
            "retried_tickets": sum(1 for row in work if row["attempts"] > 1),
            "failed_tickets": sum(1 for row in work if row["error"] and row["state"] == State.ESCALATED),
            "latency_ms": {
                "avg": round(sum(latencies) / len(latencies)) if latencies else None,
                "p95": latencies[max(0, round(0.95 * len(latencies)) - 1)] if latencies else None,
            },
            "avg_tokens_per_ticket": round(sum(r["input_tokens"] + r["output_tokens"] for r in work) / handled)
            if handled
            else None,
            "avg_llm_calls_per_ticket": round(sum(r["llm_requests"] for r in work) / handled, 2) if handled else None,
            "refunds_issued": {"count": paid[0], "amount": round(paid[1], 2)},
        }


def _to_column(value: Any) -> Any:
    if hasattr(value, "model_dump_json"):
        return value.model_dump_json()
    if isinstance(value, State):
        return value.value
    return value
