"""Audit log of every question: who asked, what SQL was tried and refused, what was answered, and what it cost."""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from . import config
from .agent import Answer

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, question TEXT NOT NULL, answer TEXT, sql TEXT, answerable INTEGER,
    columns TEXT, rows TEXT, queries TEXT, refused INTEGER NOT NULL DEFAULT 0, error TEXT, model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, turns INTEGER, latency_ms INTEGER,
    asked_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_user_day ON questions (user_id, asked_at);
"""


class Store:
    def __init__(self, path: Path | str = config.LOG_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def asked_today(self, user_id: str) -> int:
        today = datetime.now(timezone.utc).date().isoformat()
        with self._db() as conn:
            return conn.execute("SELECT COUNT(*) FROM questions WHERE user_id = ? AND substr(asked_at, 1, 10) = ?",
                                (user_id, today)).fetchone()[0]

    def record(self, user_id: str, question: str, a: Answer) -> int:
        with self._db() as conn:
            return conn.execute(
                """INSERT INTO questions (user_id, question, answer, sql, answerable, columns, rows, queries, refused, error,
                       model, input_tokens, output_tokens, turns, latency_ms, asked_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id, question, a.answer, a.sql, int(a.answerable), json.dumps(a.columns), json.dumps(a.rows[:50], default=str),
                 json.dumps(a.queries), sum(not q["ok"] for q in a.queries), a.error, a.model, a.input_tokens,
                 a.output_tokens, a.turns, a.latency_ms, datetime.now(timezone.utc).isoformat(timespec="seconds"))).lastrowid

    def get(self, question_id: int) -> dict | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        for key in ("columns", "rows", "queries"):
            out[key] = json.loads(out[key]) if out[key] else []
        return out

    def metrics(self) -> dict:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM questions").fetchall()
        lat = sorted(r["latency_ms"] for r in rows if r["latency_ms"] is not None)
        queries = [q for r in rows for q in json.loads(r["queries"] or "[]")]
        return {
            "questions": len(rows),
            "users": len({r["user_id"] for r in rows}),
            "answered": sum(1 for r in rows if r["answerable"] and not r["error"]),
            "not_answerable": sum(1 for r in rows if not r["answerable"]),
            "failed": sum(1 for r in rows if r["error"]),
            "queries_run": len(queries),
            "queries_refused": sum(not q["ok"] for q in queries),
            "refusal_reasons": _count(q["error"].split(":")[0] for q in queries if not q["ok"]),
            "latency_ms": {"avg": round(sum(lat) / len(lat)) if lat else None,
                           "p95": lat[math.ceil(0.95 * len(lat)) - 1] if lat else None},
            "model_cost_usd": round(sum(config.model_cost_usd(r["model"], r["input_tokens"], r["output_tokens"]) for r in rows), 5),
        }


def _count(items) -> dict:
    out: dict[str, int] = {}
    for i in items:
        out[i] = out.get(i, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))
