"""Client for the Lark-style task API: token caching and refresh, retries with backoff, idempotent creates.

  - The tenant token is cached and refreshed shortly before it expires, or at once when the API says it expired.
  - 429 waits for Retry-After; 5xx and network errors retry with exponential backoff and jitter.
  - Every create carries a client_token derived from the meeting and the action item, so a retry, a crash
    halfway through, or running the sync twice can never create a second task.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import time

import httpx

EXPIRED_CODES = {99991663, 99991661}


class LarkError(Exception):
    pass


def client_token(meeting_id: str, item_key: str) -> str:
    return hashlib.sha256(f"{meeting_id}:{item_key}".encode()).hexdigest()[:32]


class LarkTasks:
    def __init__(self, base_url: str, app_id: str, app_secret: str, *, transport: httpx.AsyncBaseTransport | None = None,
                 max_attempts: int = 6, base_delay_s: float = 0.2, max_in_flight: int = 4, seed: int = 1):
        self.http = httpx.AsyncClient(base_url=base_url, timeout=15, transport=transport)
        self.app_id, self.app_secret = app_id, app_secret
        self.max_attempts, self.base_delay_s = max_attempts, base_delay_s
        self.rng = random.Random(seed)
        self._token: str | None = None
        self._refresh_at = 0.0
        self._lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(max_in_flight)  # stay under the API's rate limit instead of hammering it
        self.stats = {"requests": 0, "retries": 0, "token_refreshes": 0, "rate_limited": 0}

    async def close(self) -> None:
        await self.http.aclose()

    async def _token_value(self, force: bool = False) -> str:
        async with self._lock:
            if force or not self._token or time.monotonic() > self._refresh_at:
                r = await self.http.post("/open-apis/auth/v3/tenant_access_token/internal",
                                         json={"app_id": self.app_id, "app_secret": self.app_secret})
                body = r.json()
                if body.get("code") != 0:
                    raise LarkError(f"auth failed: {body.get('msg')}")
                self._token = body["tenant_access_token"]
                # refresh a little before expiry: 30 s, or a tenth of the lifetime for short-lived tokens
                self._refresh_at = time.monotonic() + body["expire"] - min(30, body["expire"] / 10)
                self.stats["token_refreshes"] += 1
            return self._token

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        async with self._slots:
            return await self._call_once(method, path, **kwargs)

    async def _call_once(self, method: str, path: str, **kwargs) -> dict:
        """Errors and expired tokens use up attempts; waiting out a rate limit does not (bounded separately)."""
        force_refresh, attempt, waits = False, 0, 0
        while True:
            attempt += 1
            token = await self._token_value(force_refresh)
            force_refresh = False
            self.stats["requests"] += 1
            try:
                r = await self.http.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)
                body = r.json()
            except (httpx.TransportError, ValueError):
                r, body = None, {"code": -1, "msg": "network error"}
            if r is not None and r.status_code == 200 and body.get("code") == 0:
                return body["data"]
            if r is not None and r.status_code == 429 and waits < 30:
                self.stats["rate_limited"] += 1
                waits += 1
                attempt -= 1
                await asyncio.sleep(float(r.headers.get("Retry-After", "1")))
                continue
            if attempt >= self.max_attempts:
                raise LarkError(f"{method} {path} failed after {attempt} attempts: {body.get('code')} {body.get('msg')}")
            self.stats["retries"] += 1
            if body.get("code") in EXPIRED_CODES:
                force_refresh = True
                continue
            if r is not None and 400 <= r.status_code < 500:
                raise LarkError(f"{method} {path} refused: {body.get('code')} {body.get('msg')}")
            await asyncio.sleep(self.base_delay_s * 2 ** (attempt - 1) * (0.5 + self.rng.random()))

    async def create_task(self, summary: str, description: str, due: str | None, assignee: str, token: str) -> dict:
        body = {"summary": summary, "description": description, "client_token": token,
                "members": [{"id": assignee, "type": "user", "role": "assignee"}]}
        if due:
            body["due"] = {"date": due, "is_all_day": True}
        return (await self._call("POST", "/open-apis/task/v2/tasks", json=body))["task"]

    async def list_tasks(self, page_size: int = 50) -> list[dict]:
        items, page = [], "0"
        while True:
            data = await self._call("GET", "/open-apis/task/v2/tasks", params={"page_size": page_size, "page_token": page})
            items += data["items"]
            if not data["has_more"]:
                return items
            page = data["page_token"]
