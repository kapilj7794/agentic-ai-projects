"""Routing: pick the models a request may use, try them cheapest first, skip providers whose circuit is open,
wait out short rate limits, fall back on failures, and never send confidential data where it may not go.

A refusal from a model is returned as it is: routing around a safety decision to a different provider is not a
reliability feature.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass

from pydantic import BaseModel, Field

from . import config
from .providers import Chaos, ProviderError
from .store import BudgetExceeded, Store


class Message(BaseModel):
    role: str = Field(pattern="^(system|user|assistant)$")
    content: str = Field(min_length=1, max_length=50_000)


class ChatRequest(BaseModel):
    tier: str = Field(pattern="^(fast|balanced)$")
    messages: list[Message] = Field(min_length=1, max_length=50)
    max_tokens: int = Field(default=config.DEFAULT_MAX_TOKENS, ge=16, le=4000)
    confidential: bool = False
    cache: bool = False


class GatewayError(Exception):
    def __init__(self, status: int, code: str, detail: str, attempts: list | None = None):
        super().__init__(detail)
        self.status, self.code, self.detail, self.attempts = status, code, detail, attempts or []


@dataclass
class Breaker:
    """Opens after consecutive failures; after a cooldown lets one request through to test the provider."""
    failures: int = 0
    opened_at: float | None = None
    probing: bool = False

    def state(self, now: float) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if now - self.opened_at >= config.BREAKER_COOLDOWN_S else "open"

    def allow(self, now: float) -> bool:
        s = self.state(now)
        if s == "closed":
            return True
        if s == "half_open" and not self.probing:
            self.probing = True
            return True
        return False

    def success(self) -> None:
        self.failures, self.opened_at, self.probing = 0, None, False

    def failure(self, now: float) -> None:
        self.failures += 1
        if self.probing or self.failures >= config.BREAKER_FAILURES:
            self.opened_at, self.probing = now, False


def estimate_cost(m: config.Model, req: ChatRequest) -> float:
    chars = sum(len(x.content) for x in req.messages)
    tokens_in = chars / config.CHARS_PER_TOKEN + config.MESSAGE_OVERHEAD_TOKENS * len(req.messages)
    return config.cost_usd(m, int(tokens_in) + 1, req.max_tokens)


def candidates(req: ChatRequest) -> list[config.Model]:
    ms = [m for m in config.MODELS if m.tier == req.tier and (m.confidential_ok or not req.confidential)]
    return sorted(ms, key=lambda m: estimate_cost(m, req))


def cache_key(req: ChatRequest) -> str:
    payload = json.dumps({"tier": req.tier, "max_tokens": req.max_tokens, "messages": [m.model_dump() for m in req.messages]},
                         sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


class Gateway:
    def __init__(self, store: Store, adapters: dict, chaos: Chaos | None = None, clock=time.monotonic):
        self.store, self.adapters, self.chaos, self.clock = store, adapters, chaos or Chaos(), clock
        self.breakers = {p: Breaker() for p in config.PROVIDERS}

    async def _attempt(self, m: config.Model, req: ChatRequest, messages: list[dict], attempts: list[dict],
                       deadline: float, last_resort: bool = False):
        """One model, with one wait-and-retry for a short rate limit. Returns the completion, or None."""
        breaker = self.breakers[m.provider]
        for retry in range(2):
            a0 = time.perf_counter()
            try:
                await self.chaos.before(m.provider)
                remaining = max(1.0, deadline - time.perf_counter())
                comp = await asyncio.wait_for(self.adapters[m.provider].complete(m.name, messages, req.max_tokens),
                                              timeout=min(config.ATTEMPT_TIMEOUT_S, remaining))
            except (ProviderError, asyncio.TimeoutError) as e:
                err = e if isinstance(e, ProviderError) else ProviderError("timeout", "attempt deadline")
                attempts.append({"provider": m.provider, "model": m.name, "outcome": err.kind, "last_resort": last_resort,
                                 "ms": round((time.perf_counter() - a0) * 1000)})
                if err.kind == "rate_limited" and retry == 0 and err.retry_after is not None \
                        and err.retry_after <= config.MAX_RETRY_AFTER_S:
                    await asyncio.sleep(err.retry_after)
                    continue  # a short wait on the same model; a busy provider is not a broken one
                if err.kind in ("server_error", "timeout", "auth"):
                    breaker.failure(self.clock())
                elif breaker.probing:
                    breaker.probing = False  # the probe was inconclusive; let the next request probe again
                return None
            breaker.success()
            attempts.append({"provider": m.provider, "model": m.name, "outcome": "ok", "last_resort": last_resort,
                             "ms": comp.latency_ms})
            return comp
        return None

    def _finish(self, base, rid, m, req, comp, attempts, reservation, t0) -> dict:
        cost = config.cost_usd(m, comp.input_tokens, comp.output_tokens)
        latency = round((time.perf_counter() - t0) * 1000)
        self.store.record({**base, "status": "ok", "provider": m.provider, "model": m.name,
                           "input_tokens": comp.input_tokens, "output_tokens": comp.output_tokens, "cost_usd": cost,
                           "latency_ms": latency, "provider_ms": comp.latency_ms, "attempts": attempts}, reservation)
        response = {"id": rid, "text": comp.text, "finish": comp.finish, "provider": m.provider, "model": m.name,
                    "tier": req.tier, "cached": False, "latency_ms": latency, "attempts": attempts,
                    "usage": {"input_tokens": comp.input_tokens, "output_tokens": comp.output_tokens,
                              "cost_usd": round(cost, 8)}}
        if req.cache and not req.confidential and comp.finish == "stop" and comp.text:
            self.store.cache_put(cache_key(req), response)
        return response

    def provider_status(self) -> dict:
        now = self.clock()
        return {p: {"state": b.state(now), "consecutive_failures": b.failures} for p, b in self.breakers.items()}

    async def chat(self, team: dict, req: ChatRequest) -> dict:
        t0 = time.perf_counter()
        rid = uuid.uuid4().hex[:16]
        base = {"id": rid, "team": team["name"], "tier": req.tier, "confidential": int(req.confidential)}
        if req.tier not in team["tiers"]:
            raise GatewayError(403, "tier_not_allowed", f"{team['name']} may not use the {req.tier} tier")
        models = candidates(req)

        if req.cache and not req.confidential:
            hit = self.store.cache_get(cache_key(req))
            if hit:
                latency = round((time.perf_counter() - t0) * 1000)
                self.store.record({**base, "status": "ok", "provider": hit["provider"], "model": hit["model"], "cached": 1,
                                   "latency_ms": latency, "provider_ms": 0})
                return {**hit, "id": rid, "cached": True, "latency_ms": latency, "attempts": [],
                        "usage": {**hit["usage"], "cost_usd": 0.0}}

        try:
            # Reserve the worst case among the models that might answer, since a fallback may land on a dearer one.
            reservation = self.store.reserve(team, max(estimate_cost(m, req) for m in models))
        except BudgetExceeded as e:
            self.store.record({**base, "status": "budget_exceeded"})
            raise GatewayError(402, "budget_exceeded", str(e))

        attempts: list[dict] = []
        messages = [m.model_dump() for m in req.messages]
        deadline = time.perf_counter() + config.REQUEST_DEADLINE_S
        skipped = []
        for m in models:
            if not self.breakers[m.provider].allow(self.clock()):
                attempts.append({"provider": m.provider, "model": m.name, "outcome": "circuit_open", "ms": 0})
                skipped.append(m)
                continue
            comp = await self._attempt(m, req, messages, attempts, deadline)
            if comp:
                return self._finish(base, rid, m, req, comp, attempts, reservation, t0)
            if time.perf_counter() > deadline:
                break
        # Last resort: when every other route has failed, a provider behind an open circuit is still better than a
        # certain failure. (Found by the eval: a burst arriving while circuits were half-open got 503s for nothing.)
        for m in skipped:
            if time.perf_counter() > deadline:
                break
            comp = await self._attempt(m, req, messages, attempts, deadline, last_resort=True)
            if comp:
                return self._finish(base, rid, m, req, comp, attempts, reservation, t0)

        self.store.record({**base, "status": "failed", "attempts": attempts,
                           "latency_ms": round((time.perf_counter() - t0) * 1000)}, reservation)
        if req.confidential and not any(a["outcome"] == "ok" for a in attempts):
            raise GatewayError(503, "no_approved_provider", "no provider approved for confidential data is available; "
                                                            "the request was not sent anywhere else", attempts)
        raise GatewayError(503, "all_providers_failed", "every provider for this tier failed", attempts)
