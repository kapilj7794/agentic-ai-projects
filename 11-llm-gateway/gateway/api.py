"""HTTP API. Teams call /v1/chat with their gateway key; the platform team reads metrics and, in test environments,
injects faults.

Run:  uvicorn gateway.api:create_app --factory --port 8010
"""

from __future__ import annotations

import hmac
import logging

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

from . import config
from .providers import Chaos, Fault, default_adapters
from .router import ChatRequest, Gateway, GatewayError
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def create_app(store: Store | None = None, adapters: dict | None = None, *, admin_key: str = config.ADMIN_API_KEY,
               allow_chaos: bool = True) -> FastAPI:
    store = store or Store(config.DB_PATH)
    chaos = Chaos()
    gateway = Gateway(store, adapters or default_adapters(), chaos)
    app = FastAPI(title="LLM Gateway")

    def team(authorization: str = Header(default="")) -> dict:
        key = authorization.removeprefix("Bearer ").strip()
        found = store.team_by_key(key) if key else None
        if not found:
            raise HTTPException(401, "a valid gateway key is required")
        return found

    def admin(x_api_key: str = Header(default="")) -> None:
        if not admin_key or not hmac.compare_digest(x_api_key, admin_key):
            raise HTTPException(401, "admin key required")

    @app.post("/v1/chat")
    async def chat(req: ChatRequest, who: dict = Depends(team)):
        try:
            return await gateway.chat(who, req)
        except GatewayError as e:
            return JSONResponse(status_code=e.status, content={"error": e.code, "detail": e.detail, "attempts": e.attempts})

    @app.get("/v1/usage")
    def usage(who: dict = Depends(team)) -> dict:
        return {"team": who["name"], "daily_budget_usd": who["daily_budget_usd"], **store.usage(who["name"])}

    @app.get("/admin/metrics", dependencies=[Depends(admin)])
    def metrics() -> dict:
        return {**store.metrics(), "circuits": gateway.provider_status()}

    @app.get("/admin/providers", dependencies=[Depends(admin)])
    def providers() -> dict:
        return gateway.provider_status()

    @app.put("/admin/chaos/{provider}", dependencies=[Depends(admin)])
    def set_fault(provider: str, fault: Fault) -> dict:
        if not allow_chaos:
            raise HTTPException(403, "fault injection is switched off here")
        if provider not in config.PROVIDERS:
            raise HTTPException(404, "unknown provider")
        chaos.faults[provider] = fault
        return {"provider": provider, "fault": fault}

    @app.delete("/admin/chaos", dependencies=[Depends(admin)])
    def clear_faults() -> dict:
        chaos.faults.clear()
        return {"faults": {}}

    return app
