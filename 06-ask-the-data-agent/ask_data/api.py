"""HTTP API for staff: ask a question about the data, see past questions and the audit trail.

Run:  uvicorn ask_data.api:app --port 8000
"""

from __future__ import annotations

import hmac

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from . import config
from .agent import DataAgent
from .store import Store


class Ask(BaseModel):
    user_id: str = Field(min_length=1, max_length=50, description="The signed-in user, from single sign-on")
    question: str = Field(min_length=3, max_length=1000)


def create_app(agent: DataAgent | None = None, store: Store | None = None, staff_key: str = config.STAFF_API_KEY) -> FastAPI:
    agent = agent or DataAgent()
    store = store or Store()
    app = FastAPI(title="Ask-the-Data Agent")

    def staff_only(x_api_key: str = Header(default="")) -> None:
        if not staff_key or not hmac.compare_digest(x_api_key, staff_key):
            raise HTTPException(401, "staff API key required")

    @app.post("/ask", dependencies=[Depends(staff_only)])
    async def ask(q: Ask):
        if store.asked_today(q.user_id) >= config.QUESTIONS_PER_USER_PER_DAY:
            raise HTTPException(429, f"limit of {config.QUESTIONS_PER_USER_PER_DAY} questions a day reached")
        a = await agent.ask(q.question)
        qid = store.record(q.user_id, q.question, a)
        return {"id": qid, "answer": a.answer, "answerable": a.answerable, "sql": a.sql, "columns": a.columns,
                "rows": a.rows[:50], "row_count": len(a.rows), "queries_tried": a.queries, "error": a.error,
                "turns": a.turns, "latency_ms": a.latency_ms,
                "cost_usd": round(config.model_cost_usd(a.model, a.input_tokens, a.output_tokens), 6)}

    @app.get("/questions/{question_id}", dependencies=[Depends(staff_only)])
    def get_question(question_id: int):
        q = store.get(question_id)
        if q is None:
            raise HTTPException(404, "no such question")
        return q

    @app.get("/metrics", dependencies=[Depends(staff_only)])
    def metrics():
        return store.metrics()

    return app


app = create_app()
