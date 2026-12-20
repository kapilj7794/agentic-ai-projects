"""HTTP API: a signed webhook for the alerting system, and endpoints for the people on call.

Run:  uvicorn incident_triage.api:create_app --factory --port 8010
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from datetime import datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from . import config, engine
from .models import AlertBatch
from .sim import Stack, load_scenarios
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("incident_triage.api")


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class Who(BaseModel):
    person: str = Field(min_length=1, max_length=20)
    note: str = Field(default="", max_length=2000)


def create_app(store: Store | None = None, triager=None, *, webhook_secret: str = config.WEBHOOK_SECRET,
               staff_key: str = config.STAFF_API_KEY, clock=None, background: bool = True) -> FastAPI:
    store = store or Store(config.DB_PATH)
    app = FastAPI(title="Incident Triage Agent")
    app.state.stack = None
    app.state.tasks = set()
    scenario_clock = clock or (lambda: datetime.fromisoformat(app.state.stack.scenario["at"]) if app.state.stack else datetime.now())

    def get_triager():
        nonlocal triager
        if triager is None:
            from .agent import ClaudeTriage  # imported here so tests never need the model client
            triager = ClaudeTriage()
        return triager

    def staff(x_api_key: str = Header(default="")) -> None:
        if not staff_key or not hmac.compare_digest(x_api_key, staff_key):
            raise HTTPException(401, "staff API key required")

    async def run_triage(incident_id: int) -> None:
        try:
            out = await engine.triage(store, get_triager(), app.state.stack, incident_id, scenario_clock())
            log.info("incident %s triaged: %s", incident_id, out)
        except Exception:
            log.exception("triage of incident %s failed", incident_id)

    @app.post("/webhooks/alerts")
    async def alerts(request: Request, x_signature: str = Header(default="")) -> dict:
        body = await request.body()
        if not webhook_secret or not hmac.compare_digest(x_signature, sign(webhook_secret, body)):
            raise HTTPException(401, "bad signature")
        try:
            batch = AlertBatch.model_validate_json(body)
        except ValidationError as e:
            raise HTTPException(422, e.errors(include_url=False))
        if app.state.stack is None:
            raise HTTPException(409, "no environment loaded: POST /sim/load first")
        opened = engine.ingest_alerts(store, batch.alerts)
        for incident_id in opened:
            if background:
                task = asyncio.create_task(run_triage(incident_id))
                app.state.tasks.add(task)
                task.add_done_callback(app.state.tasks.discard)
            else:
                await run_triage(incident_id)
        return {"received": len(batch.alerts), "incidents_opened": opened}

    @app.post("/sim/load/{scenario_id}", dependencies=[Depends(staff)])
    def load(scenario_id: str) -> dict:
        scenarios = load_scenarios()
        if scenario_id not in scenarios:
            raise HTTPException(404, "no such scenario")
        app.state.stack = Stack(scenarios[scenario_id])
        return {"loaded": scenario_id, "title": scenarios[scenario_id]["title"]}

    @app.get("/incidents", dependencies=[Depends(staff)])
    def incidents() -> list[dict]:
        return store.q("SELECT id, status, severity, opened_at, root_cause_service, category, verified, summary "
                       "FROM incidents ORDER BY id DESC")

    @app.get("/incidents/{incident_id}", dependencies=[Depends(staff)])
    def incident(incident_id: int) -> dict:
        inc = store.incident(incident_id)
        if not inc:
            raise HTTPException(404, "no such incident")
        return {**inc, "alerts": store.alerts(incident_id), "actions": store.actions(incident_id),
                "pages": store.pages(incident_id), "timeline": store.timeline(incident_id)}

    @app.post("/incidents/{incident_id}/ack", dependencies=[Depends(staff)])
    def ack(incident_id: int, who: Who) -> dict:
        try:
            return engine.acknowledge(store, incident_id, who.person, scenario_clock())
        except LookupError as e:
            raise HTTPException(409, str(e))

    @app.post("/incidents/{incident_id}/resolve", dependencies=[Depends(staff)])
    def resolve(incident_id: int, who: Who) -> dict:
        try:
            return engine.resolve(store, incident_id, who.person, who.note, scenario_clock())
        except LookupError as e:
            raise HTTPException(409, str(e))

    @app.get("/actions", dependencies=[Depends(staff)])
    def actions(status: str = "awaiting_approval") -> list[dict]:
        return store.actions(status=status)

    @app.post("/actions/{action_id}/{verdict}", dependencies=[Depends(staff)])
    def settle(action_id: int, verdict: str, who: Who) -> dict:
        if verdict not in ("approve", "decline"):
            raise HTTPException(404, "use approve or decline")
        try:
            if verdict == "approve":
                return engine.approve(store, app.state.stack, action_id, who.person, scenario_clock())
            return engine.decline(store, action_id, who.person, scenario_clock())
        except LookupError as e:
            raise HTTPException(409, str(e))
        except PermissionError as e:
            raise HTTPException(403, str(e))

    @app.post("/escalations/run", dependencies=[Depends(staff)])
    def run_escalations(minutes_later: int = 0) -> list[dict]:
        """Run the escalation check, optionally as if this many minutes had passed (the demo clock is fixed)."""
        from datetime import timedelta
        return engine.escalate(store, scenario_clock() + timedelta(minutes=minutes_later))

    @app.get("/metrics", dependencies=[Depends(staff)])
    def metrics() -> dict:
        return store.metrics()

    return app
