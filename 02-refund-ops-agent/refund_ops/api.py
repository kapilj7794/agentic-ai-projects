"""HTTP API: the signed webhook that receives customer emails, plus staff endpoints for review and monitoring.

Run:  uvicorn refund_ops.api:app --port 8000
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import config, workflow
from .models import State
from .store import InvalidTransition, Store
from .worker import Worker
from .workflow import Extractor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class TicketEvent(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    from_email: str = Field(min_length=3, max_length=320)
    subject: str = Field(default="", max_length=500)
    body: str = Field(min_length=1, max_length=20_000)


class Review(BaseModel):
    reviewer: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=2000)


def sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def signature_ok(body: bytes, header: str, secret: str) -> bool:
    if not secret:  # fail closed: no secret configured means nothing is trusted
        return False
    return hmac.compare_digest(sign(body, secret), header or "")


def create_app(
    store: Store | None = None,
    extractor: Extractor | None = None,
    *,
    start_worker: bool = True,
    webhook_secret: str = config.WEBHOOK_SECRET,
    staff_key: str = config.STAFF_API_KEY,
) -> FastAPI:
    store = store or Store(config.DB_PATH)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker = None
        if start_worker:
            if extractor is None:
                from .agent import LLMExtractor  # imported here so tests never need the agent library set up
                worker = Worker(store, LLMExtractor(store))
            else:
                worker = Worker(store, extractor)
            worker.start()
            resumed = worker.resume_unfinished()
            if resumed:
                logging.getLogger("refund_ops.api").info("requeued %s unfinished tickets", resumed)
        app.state.worker = worker
        yield
        if worker:
            await worker.stop()

    app = FastAPI(title="Refund Ops Agent", lifespan=lifespan)
    app.state.worker = None

    def staff_only(x_api_key: str = Header(default="")) -> None:
        if not staff_key or not hmac.compare_digest(x_api_key, staff_key):
            raise HTTPException(status_code=401, detail="staff API key required")

    @app.post("/webhooks/tickets", status_code=202)
    async def receive_ticket(request: Request, x_signature: str = Header(default="")):
        raw = await request.body()
        if not signature_ok(raw, x_signature, webhook_secret):
            raise HTTPException(status_code=401, detail="invalid signature")
        try:
            event = TicketEvent.model_validate_json(raw)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors(include_url=False, include_context=False))
        ticket_id = workflow.accept_ticket(store, event.event_id, event.from_email, event.subject, event.body)
        if ticket_id is None:
            return JSONResponse({"status": "duplicate", "event_id": event.event_id}, status_code=200)
        if app.state.worker:
            app.state.worker.submit(ticket_id)
        return {"status": "accepted", "ticket_id": ticket_id}

    @app.get("/tickets/{ticket_id}", dependencies=[Depends(staff_only)])
    def get_ticket(ticket_id: int):
        try:
            ticket = store.get_ticket(ticket_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="ticket not found")
        return {
            "ticket": ticket.model_dump(),
            "events": store.events(ticket_id),
            "refunds": store.refunds_for_ticket(ticket_id),
        }

    @app.get("/reviews", dependencies=[Depends(staff_only)])
    def review_queue():
        return [
            {
                "ticket_id": t.id,
                "from": t.from_email,
                "summary": t.facts.summary if t.facts else None,
                "order_id": t.decision.order_id,
                "refund": t.decision.amount,
                "items": [line.name for line in t.decision.lines],
                "why_review": t.decision.approval_reason,
            }
            for t in store.tickets([State.AWAITING_APPROVAL])
        ]

    @app.post("/reviews/{ticket_id}/approve", dependencies=[Depends(staff_only)])
    def approve(ticket_id: int, review: Review):
        return _review(lambda: workflow.approve(store, ticket_id, review.reviewer), store, ticket_id)

    @app.post("/reviews/{ticket_id}/reject", dependencies=[Depends(staff_only)])
    def reject(ticket_id: int, review: Review):
        return _review(lambda: workflow.reject(store, ticket_id, review.reviewer, review.note), store, ticket_id)

    @app.get("/metrics", dependencies=[Depends(staff_only)])
    def metrics():
        return store.metrics()

    return app


def _review(action, store: Store, ticket_id: int):
    try:
        action()
    except KeyError:
        raise HTTPException(status_code=404, detail="ticket not found")
    except InvalidTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    ticket = store.get_ticket(ticket_id)
    return {"ticket_id": ticket_id, "state": ticket.state, "reply": ticket.reply,
            "refunds": store.refunds_for_ticket(ticket_id)}


app = create_app()
