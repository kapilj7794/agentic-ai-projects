"""HTTP API: ask a policy question; see the log and metrics.

Run:  uvicorn policy_desk.api:app --port 8000
"""

from __future__ import annotations

import hmac
import json
import math
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from . import config
from .answer import PolicyDesk
from .index import Index


class Ask(BaseModel):
    user_id: str = Field(min_length=1, max_length=50)
    question: str = Field(min_length=3, max_length=1000)


class Log:
    """Every question, the passages found, the answer, the citations and why anything was held back."""

    def __init__(self, path=config.LOG_DB):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS questions (id INTEGER PRIMARY KEY, user_id TEXT, question TEXT, "
                         "status TEXT, result TEXT, asked_at TEXT)")

    def add(self, user_id: str, question: str, result) -> int:
        with sqlite3.connect(self.path) as conn:
            return conn.execute("INSERT INTO questions (user_id, question, status, result, asked_at) VALUES (?, ?, ?, ?, ?)",
                                (user_id, question, result.status, json.dumps(asdict(result)),
                                 datetime.now(timezone.utc).isoformat(timespec="seconds"))).lastrowid

    def metrics(self) -> dict:
        with sqlite3.connect(self.path) as conn:
            rows = [json.loads(r[0]) for r in conn.execute("SELECT result FROM questions")]
        lat = sorted(r["latency_ms"] for r in rows)
        status: dict[str, int] = {}
        for r in rows:
            status[r["status"]] = status.get(r["status"], 0) + 1
        return {"questions": len(rows), "by_status": status,
                "held_back_reasons": [p for r in rows if r["status"] == "unsupported" for p in r["problems"]][-20:],
                "latency_ms": {"avg": round(sum(lat) / len(lat)) if lat else None,
                               "p95": lat[math.ceil(0.95 * len(lat)) - 1] if lat else None},
                "model_cost_usd": round(sum(config.model_cost_usd(r["model"], r["input_tokens"], r["output_tokens"])
                                            for r in rows if r["model"]), 5)}


def create_app(desk: PolicyDesk | None = None, log: Log | None = None, staff_key: str = config.STAFF_API_KEY) -> FastAPI:
    app = FastAPI(title="Policy Answer Desk")
    state = {"desk": desk, "log": log or Log()}

    def staff_only(x_api_key: str = Header(default="")) -> None:
        if not staff_key or not hmac.compare_digest(x_api_key, staff_key):
            raise HTTPException(401, "staff API key required")

    @app.post("/ask", dependencies=[Depends(staff_only)])
    async def ask(q: Ask):
        state["desk"] = state["desk"] or PolicyDesk(Index())
        r = await state["desk"].ask(q.question)
        qid = state["log"].add(q.user_id, q.question, r)
        return {"id": qid, "status": r.status, "answer": r.answer, "as_of": r.as_of, "citations": r.citations,
                "held_back_because": r.problems if r.status != "answered" else [], "latency_ms": r.latency_ms}

    @app.get("/metrics", dependencies=[Depends(staff_only)])
    def metrics():
        return state["log"].metrics()

    return app


app = create_app()
