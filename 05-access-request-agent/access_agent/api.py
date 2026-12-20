"""HTTP API: the signed webhook the chat platform calls with each access request, and endpoints for approvers and IT.

Run:  uvicorn access_agent.api:app --port 8000
"""

from __future__ import annotations

import hmac
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import config, workflow
from .models import State
from .signing import sign, signature_ok  # noqa: F401  (sign is re-exported for callers that sign requests)
from .store import ActionRefused, InvalidTransition, Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class ChatRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    sender: str = Field(min_length=3, max_length=320, description="The signed-in user, as the chat platform reports it")
    text: str = Field(min_length=1, max_length=5000)


class Decision(BaseModel):
    approver_id: str = Field(min_length=1, max_length=20)
    note: str = Field(default="", max_length=2000)


class ExpiryRun(BaseModel):
    as_of: date = config.TODAY


def create_app(store: Store | None = None, agent=None, identity=None, *, start_worker: bool = True,
               webhook_secret: str = config.WEBHOOK_SECRET, staff_key: str = config.STAFF_API_KEY) -> FastAPI:
    store = store or Store(config.REQUESTS_DB)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            if identity is None:  # the real thing: two MCP connections to the identity system
                from .agent import AccessAgent
                read = await stack.enter_async_context(workflow.mcp_server("read"))
                admin = await stack.enter_async_context(workflow.mcp_server("admin"))
                app.state.agent, app.state.identity = AccessAgent(read), workflow.McpIdentity(admin)
            else:
                app.state.agent, app.state.identity = agent, identity
            app.state.worker = None
            if start_worker:
                app.state.worker = workflow.Worker(store, app.state.agent, app.state.identity)
                app.state.worker.start()
                app.state.worker.resume_unfinished()
            yield
            if app.state.worker:
                await app.state.worker.stop()

    app = FastAPI(title="Access Request Agent", lifespan=lifespan)

    def staff_only(x_api_key: str = Header(default="")) -> None:
        if not staff_key or not hmac.compare_digest(x_api_key, staff_key):
            raise HTTPException(401, "staff API key required")

    def found(request_id: int):
        req = store.get(request_id)
        if req is None:
            raise HTTPException(404, "no such request")
        return req

    @app.post("/webhooks/requests")
    async def receive(request: Request, x_signature: str = Header(default="")):
        raw = await request.body()
        if not signature_ok(raw, x_signature, webhook_secret):
            raise HTTPException(401, "bad signature")
        try:
            msg = ChatRequest.model_validate_json(raw)
        except ValidationError as e:
            raise HTTPException(422, e.errors(include_url=False, include_context=False)) from None
        request_id = store.create(msg.event_id, msg.sender, msg.text)
        if request_id is None:
            existing = store.by_event(msg.event_id)
            return JSONResponse({"status": "duplicate", "request_id": existing.id if existing else None}, 200)
        if app.state.worker:
            app.state.worker.submit(request_id)
        return JSONResponse({"status": "accepted", "request_id": request_id}, 202)

    @app.get("/requests/{request_id}", dependencies=[Depends(staff_only)])
    def get_request(request_id: int):
        r = found(request_id)
        return {"id": r.id, "state": r.state, "sender": r.sender, "text": r.text, "requester_id": r.requester_id,
                "target_id": r.target_id, "plan": r.plan, "decision": r.decision, "approvals": store.approvals(r.id),
                "events": store.events(r.id), "error": r.error, "model": r.model, "latency_ms": r.latency_ms,
                "tool_calls": r.tool_calls, "tokens": {"input": r.input_tokens, "output": r.output_tokens}}

    @app.get("/queues/approvals", dependencies=[Depends(staff_only)])
    def approval_queue(approver: str | None = None):
        out = []
        for r in store.requests([State.AWAITING_APPROVAL]):
            decided = {a["approver_id"] for a in store.approvals(r.id)}
            pending = [a for a in r.decision["approvers"] if a["person_id"] not in decided]
            if approver is None or approver in {a["person_id"] for a in pending}:
                out.append({"id": r.id, "for": r.target_id, "requested_by": r.requester_id,
                            "roles": r.decision["grants"], "why": (r.plan or {}).get("justification"),
                            "signals": (r.plan or {}).get("signals"), "waiting_for": pending})
        return out

    async def act(fn):
        try:
            return await fn()
        except ActionRefused as e:
            raise HTTPException(403, str(e)) from None
        except InvalidTransition as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/requests/{request_id}/approve", dependencies=[Depends(staff_only)])
    async def approve(request_id: int, d: Decision):
        found(request_id)
        state = await act(lambda: workflow.approve(store, app.state.identity, request_id, d.approver_id, d.note))
        return {"id": request_id, "state": state}

    @app.post("/requests/{request_id}/reject", dependencies=[Depends(staff_only)])
    async def reject(request_id: int, d: Decision):
        found(request_id)
        state = await act(lambda: workflow.reject(store, request_id, d.approver_id, d.note))
        return {"id": request_id, "state": state}

    @app.post("/jobs/expire", dependencies=[Depends(staff_only)])
    async def expire(run: ExpiryRun):
        return {"as_of": run.as_of.isoformat(), "revoked": await app.state.identity.revoke_expired(run.as_of.isoformat())}

    @app.get("/people/{person_id}/access", dependencies=[Depends(staff_only)])
    async def access(person_id: str):
        ctx = await app.state.identity.context([person_id])
        return ctx["access"].get(person_id, [])

    @app.get("/metrics", dependencies=[Depends(staff_only)])
    def metrics():
        return store.metrics()

    return app


app = create_app()
