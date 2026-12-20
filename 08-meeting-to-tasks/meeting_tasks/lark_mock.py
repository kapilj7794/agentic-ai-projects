"""A local stand-in for a Lark/Feishu-style task API, with the failure modes of a real one.

  POST /open-apis/auth/v3/tenant_access_token/internal   app_id + app_secret -> token (expires after TOKEN_TTL_S)
  POST /open-apis/task/v2/tasks                          create a task; a repeated client_token returns the same task
  GET  /open-apis/task/v2/tasks?page_size=&page_token=   list tasks, paginated

Faults it can inject: expired tokens (code 99991663), rate limits (429 with Retry-After) and random 500s.
Like the real API, errors come back in the body as {"code": ..., "msg": ...}.
Run:  uvicorn meeting_tasks.lark_mock:app --port 8020
"""

from __future__ import annotations

import os
import random
import secrets
import threading
import time
import uuid

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse


class Faults:
    def __init__(self, token_ttl_s: float = 7200, rate_per_s: float = 50, error_rate: float = 0.0, seed: int = 7):
        self.token_ttl_s, self.rate_per_s, self.error_rate = token_ttl_s, rate_per_s, error_rate
        self.rng = random.Random(seed)


def create_mock(app_id: str = "cli_demo", app_secret: str = "demo-secret", faults: Faults | None = None) -> FastAPI:
    faults = faults or Faults(float(os.getenv("MOCK_TOKEN_TTL_S", "7200")), float(os.getenv("MOCK_RATE_PER_S", "50")),
                              float(os.getenv("MOCK_ERROR_RATE", "0")))
    app = FastAPI(title="Lark-style task API (local mock)")
    lock = threading.Lock()
    tokens: dict[str, float] = {}
    tasks: list[dict] = []
    by_client_token: dict[str, dict] = {}
    calls: list[float] = []
    app.state.stats = {"created": 0, "replayed": 0, "rate_limited": 0, "server_errors": 0, "expired_tokens": 0}
    app.state.tasks = tasks

    def err(status: int, code: int, msg: str, headers=None):
        return JSONResponse({"code": code, "msg": msg}, status_code=status, headers=headers)

    def gate(authorization: str):
        now = time.monotonic()
        with lock:
            calls[:] = [t for t in calls if now - t < 1.0]
            if len(calls) >= faults.rate_per_s:
                app.state.stats["rate_limited"] += 1
                return err(429, 99991400, "request trigger frequency limit", {"Retry-After": "1"})
            calls.append(now)
            if faults.rng.random() < faults.error_rate:
                app.state.stats["server_errors"] += 1
                return err(500, 1255001, "internal error")
        token = authorization.removeprefix("Bearer ").strip()
        if token not in tokens:
            return err(401, 99991661, "missing or invalid access token")
        if tokens[token] < now:
            app.state.stats["expired_tokens"] += 1
            return err(401, 99991663, "tenant access token expired")
        return None

    @app.post("/open-apis/auth/v3/tenant_access_token/internal")
    async def token(request: Request):
        body = await request.json()
        if body.get("app_id") != app_id or body.get("app_secret") != app_secret:
            return err(400, 10014, "app secret invalid")
        t = "t-" + secrets.token_hex(12)
        tokens[t] = time.monotonic() + faults.token_ttl_s
        return {"code": 0, "msg": "ok", "tenant_access_token": t, "expire": int(faults.token_ttl_s)}

    @app.post("/open-apis/task/v2/tasks")
    async def create(request: Request, authorization: str = Header(default="")):
        if (blocked := gate(authorization)) is not None:
            return blocked
        body = await request.json()
        ct = body.get("client_token")
        with lock:
            if ct and ct in by_client_token:  # idempotent: the same request again returns the same task
                app.state.stats["replayed"] += 1
                return {"code": 0, "msg": "ok", "data": {"task": by_client_token[ct]}}
            task = {"guid": str(uuid.uuid4()), "summary": body.get("summary", ""), "description": body.get("description", ""),
                    "due": body.get("due"), "members": body.get("members", []), "client_token": ct}
            tasks.append(task)
            if ct:
                by_client_token[ct] = task
            app.state.stats["created"] += 1
        return {"code": 0, "msg": "ok", "data": {"task": task}}

    @app.get("/open-apis/task/v2/tasks")
    async def list_tasks(page_size: int = 50, page_token: str = "0", authorization: str = Header(default="")):
        if (blocked := gate(authorization)) is not None:
            return blocked
        start = int(page_token or 0)
        page = tasks[start:start + page_size]
        more = start + page_size < len(tasks)
        return {"code": 0, "msg": "ok", "data": {"items": page, "has_more": more,
                                                  "page_token": str(start + page_size) if more else ""}}

    return app


app = create_mock()
