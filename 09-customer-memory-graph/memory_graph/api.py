"""HTTP API. The chat platform posts finished conversations and the support assistant reads memory back (service key);
reviewers settle holds and the data protection officer handles erasure (staff key).

Run:  uvicorn memory_graph.api:create_app --factory --port 8010
"""

from __future__ import annotations

import hmac
import logging
from datetime import datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from . import config, governance
from .models import Conversation
from .store import ConsentRequired, NotFound, Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class Decision(BaseModel):
    reviewer: str = Field(min_length=1, max_length=50)


def create_app(store: Store | None = None, reader=None, *, service_key: str = config.SERVICE_API_KEY,
               staff_key: str = config.STAFF_API_KEY, clock=lambda: config.NOW) -> FastAPI:
    store = store or Store(config.DB_PATH)
    app = FastAPI(title="Customer Memory Graph")

    def key_check(expected: str):
        def check(x_api_key: str = Header(default="")) -> None:
            if not expected or not hmac.compare_digest(x_api_key, expected):
                raise HTTPException(401, "a valid X-API-Key is required")
        return check

    service = Depends(key_check(service_key))
    staff = Depends(key_check(staff_key))

    def get_reader():
        nonlocal reader
        if reader is None:
            from .extract import ClaudeReader  # imported here so tests never need the model client
            reader = ClaudeReader()
        return reader

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.post("/conversations", dependencies=[service])
    async def ingest(conv: Conversation) -> dict:
        try:
            return await governance.ingest(store, get_reader(), conv)
        except governance.UnknownContact:
            raise HTTPException(404, "unknown contact")

    @app.get("/contacts/{contact_id}/memory", dependencies=[service])
    def memory(contact_id: str, purpose: str = Query("support"), as_of: datetime | None = None) -> dict:
        try:
            return store.recall(contact_id, purpose, as_of)
        except NotFound:
            raise HTTPException(404, "unknown contact")
        except ConsentRequired as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))

    @app.get("/entities/{entity_id}/history", dependencies=[staff])
    def history(entity_id: str) -> dict:
        e = store.entity(entity_id)
        if not e:
            raise HTTPException(404, "unknown entity")
        return {"entity": e, "facts": store.history(entity_id)}

    @app.get("/conversations/{conversation_id}/decisions", dependencies=[staff])
    def decisions(conversation_id: str) -> list[dict]:
        return store.decisions(conversation_id)

    @app.get("/holds", dependencies=[staff])
    def holds(status: str = "pending") -> list[dict]:
        return store.holds(status)

    @app.post("/holds/{hold_id}/{verdict}", dependencies=[staff])
    def settle_hold(hold_id: int, verdict: str, body: Decision) -> dict:
        if verdict not in ("approve", "reject"):
            raise HTTPException(404, "use approve or reject")
        try:
            return governance.decide_hold(store, hold_id, verdict == "approve", body.reviewer, clock())
        except LookupError as e:
            raise HTTPException(409, str(e))

    @app.get("/erasure-requests", dependencies=[staff])
    def erasures(status: str = "pending") -> list[dict]:
        return store.erasure_requests(status)

    @app.post("/erasure-requests/{request_id}/{verdict}", dependencies=[staff])
    def settle_erasure(request_id: int, verdict: str, body: Decision) -> dict:
        if verdict not in ("approve", "reject"):
            raise HTTPException(404, "use approve or reject")
        try:
            return governance.decide_erasure(store, request_id, verdict == "approve", body.reviewer, clock())
        except LookupError as e:
            raise HTTPException(409, str(e))

    @app.get("/metrics", dependencies=[staff])
    def metrics() -> dict:
        return store.metrics()

    return app
