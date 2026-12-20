"""HTTP API: the signed webhook the website form calls, and endpoints for reps and the sales manager.

Run:  uvicorn lead_crm.api:app --port 8000
"""

from __future__ import annotations

import hmac
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import config
from .models import LeadState
from .pipeline import Pipeline
from .signing import sign, signature_ok  # noqa: F401  (sign is re-exported for callers that sign requests)
from .store import ActionRefused, InvalidTransition, Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class Enquiry(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    company: str = Field(default="", max_length=300)
    country: str = Field(default="", max_length=2)
    source: str = Field(default="website_demo", max_length=50)
    message: str = Field(min_length=1, max_length=10_000)


class Approval(BaseModel):
    staff_id: str = Field(min_length=1, max_length=20)
    body: str | None = Field(default=None, max_length=5000)
    note: str = Field(default="", max_length=2000)


def create_app(store: Store | None = None, reader=None, *, checkpoint_path=config.CHECKPOINT_DB,
               process_in_background: bool = True, webhook_secret: str = config.WEBHOOK_SECRET,
               staff_key: str = config.STAFF_API_KEY) -> FastAPI:
    store = store or Store(config.DB_PATH)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if reader is None:
            from .reader import LeadReader  # imported here so tests never need the model client
            app.state.pipeline = Pipeline(store, LeadReader(), checkpoint_path)
        else:
            app.state.pipeline = Pipeline(store, reader, checkpoint_path)
        app.state.pool = ThreadPoolExecutor(max_workers=config.WORKERS)
        if process_in_background:
            app.state.pool.submit(app.state.pipeline.recover)
        yield
        app.state.pool.shutdown(wait=True)
        app.state.pipeline.close()

    app = FastAPI(title="Lead-to-CRM Agent", lifespan=lifespan)

    def staff_only(x_api_key: str = Header(default="")) -> None:
        if not staff_key or not hmac.compare_digest(x_api_key, staff_key):
            raise HTTPException(401, "staff API key required")

    def found(lead_id: int):
        lead = store.get_lead(lead_id)
        if lead is None:
            raise HTTPException(404, "no such lead")
        return lead

    @app.post("/webhooks/leads")
    async def receive(request: Request, x_signature: str = Header(default="")):
        raw = await request.body()
        if not signature_ok(raw, x_signature, webhook_secret):
            raise HTTPException(401, "bad signature")
        try:
            e = Enquiry.model_validate_json(raw)
        except ValidationError as err:
            raise HTTPException(422, err.errors(include_url=False, include_context=False)) from None
        lead_id = store.create_lead(e.event_id, e.name, e.email, e.company, e.country.upper(), e.source, e.message)
        if lead_id is None:
            existing = store.lead_by_event(e.event_id)
            return JSONResponse({"status": "duplicate", "lead_id": existing.id if existing else None}, 200)
        if process_in_background:
            app.state.pool.submit(app.state.pipeline.process, lead_id)
        return JSONResponse({"status": "accepted", "lead_id": lead_id}, 202)

    @app.get("/leads/{lead_id}", dependencies=[Depends(staff_only)])
    def get_lead(lead_id: int):
        lead = found(lead_id)
        return {"id": lead.id, "state": lead.state, "name": lead.name, "email": lead.email, "company": lead.company,
                "facts": lead.facts, "decision": lead.decision, "rep_id": lead.rep_id, "account_id": lead.account_id,
                "draft": lead.draft, "events": store.events(lead.id), "outbox": store.outbox(lead.id),
                "handoff": store.handoff(lead.id), "model": lead.model, "latency_ms": lead.latency_ms,
                "tokens": {"input": lead.input_tokens, "output": lead.output_tokens}}

    @app.get("/queues/approvals", dependencies=[Depends(staff_only)])
    def approvals(rep: str | None = None):
        return [{"id": l.id, "rep_id": l.rep_id, "name": l.name, "company": l.company,
                 "grade": (l.decision or {}).get("grade"), "score": (l.decision or {}).get("score"),
                 "why": (l.decision or {}).get("score_parts"), "need": (l.facts or {}).get("need"), "draft": l.draft}
                for l in store.leads([LeadState.AWAITING_APPROVAL]) if rep in (None, l.rep_id)]

    @app.get("/queues/review", dependencies=[Depends(staff_only)])
    def review():
        return [{"id": l.id, "name": l.name, "email": l.email, "reason": (l.decision or {}).get("reason"),
                 "details": (l.decision or {}).get("details")} for l in store.leads([LeadState.NEEDS_REVIEW])]

    def act(lead_id: int, action: str, a: Approval):
        found(lead_id)
        try:
            store.authorize(lead_id, a.staff_id)
            if action == "decline" and not a.note.strip():
                raise ActionRefused("declining a lead needs a note")
            if action == "edit" and not (a.body or "").strip():
                raise ActionRefused("an edit needs the new email body")
            app.state.pipeline.resume(lead_id, action, a.staff_id, body=a.body, note=a.note)
        except ActionRefused as e:
            raise HTTPException(403, str(e)) from None
        except (InvalidTransition, LookupError) as e:
            raise HTTPException(409, str(e)) from None
        lead = store.get_lead(lead_id)
        return {"id": lead_id, "state": lead.state, "outbox": store.outbox(lead_id)}

    @app.post("/leads/{lead_id}/approve", dependencies=[Depends(staff_only)])
    def approve(lead_id: int, a: Approval):
        return act(lead_id, "approve", a.model_copy(update={"body": None}))

    @app.post("/leads/{lead_id}/edit", dependencies=[Depends(staff_only)])
    def edit(lead_id: int, a: Approval):
        return act(lead_id, "edit", a)

    @app.post("/leads/{lead_id}/decline", dependencies=[Depends(staff_only)])
    def decline(lead_id: int, a: Approval):
        return act(lead_id, "decline", a)

    @app.get("/metrics", dependencies=[Depends(staff_only)])
    def metrics():
        return store.metrics()

    return app


app = create_app()
