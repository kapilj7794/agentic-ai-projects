"""One interface over three providers: OpenAI and OpenRouter through the openai SDK, Anthropic through its own SDK.

Every failure becomes a ProviderError with a kind the router understands. The SDKs' own retries are switched off:
the router decides whether to retry, wait or go elsewhere. A Chaos wrapper injects faults per provider for testing.
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from dataclasses import dataclass, field

import anthropic
import openai

from . import config


@dataclass
class Completion:
    text: str
    finish: str                # stop | length | refusal
    input_tokens: int
    output_tokens: int
    latency_ms: int


class ProviderError(Exception):
    def __init__(self, kind: str, detail: str = "", retry_after: float | None = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind       # rate_limited | server_error | timeout | bad_request | auth
        self.detail = detail
        self.retry_after = retry_after


def _retry_after(headers) -> float | None:
    try:
        return float(headers.get("retry-after")) if headers and headers.get("retry-after") else None
    except ValueError:
        return None


class OpenAICompatible:
    """OpenAI itself, or OpenRouter through its OpenAI-compatible endpoint."""

    def __init__(self, provider: str, client: openai.AsyncOpenAI | None = None):
        self.provider = provider
        if client is None:
            kw = dict(timeout=config.ATTEMPT_TIMEOUT_S, max_retries=0)
            if provider == "openrouter":
                kw.update(base_url=config.OPENROUTER_URL, api_key=os.environ.get("OPENROUTER_API_KEY", ""))
            client = openai.AsyncOpenAI(**kw)
        self.client = client

    async def complete(self, model: str, messages: list[dict], max_tokens: int) -> Completion:
        t0 = time.perf_counter()
        kw = dict(model=model, messages=messages, max_completion_tokens=max_tokens)
        if self.provider == "openrouter":
            kw["extra_body"] = {"reasoning": {"effort": "low"}}
        else:
            kw["reasoning_effort"] = "low"
        try:
            r = await self.client.chat.completions.create(**kw)
        except openai.RateLimitError as e:
            raise ProviderError("rate_limited", str(e)[:200], _retry_after(e.response.headers)) from e
        except openai.APITimeoutError as e:
            raise ProviderError("timeout", "no answer in time") from e
        except openai.AuthenticationError as e:
            raise ProviderError("auth", str(e)[:200]) from e
        except openai.BadRequestError as e:
            raise ProviderError("bad_request", str(e)[:200]) from e
        except openai.APIStatusError as e:
            raise ProviderError("server_error", f"HTTP {e.status_code}") from e
        except openai.APIConnectionError as e:
            raise ProviderError("server_error", "connection failed") from e
        choice = r.choices[0]
        finish = {"stop": "stop", "length": "length", "content_filter": "refusal"}.get(choice.finish_reason, "stop")
        return Completion(choice.message.content or "", finish, r.usage.prompt_tokens, r.usage.completion_tokens,
                          round((time.perf_counter() - t0) * 1000))


class Anthropic:
    provider = "anthropic"

    def __init__(self, client: anthropic.AsyncAnthropic | None = None):
        self.client = client or anthropic.AsyncAnthropic(timeout=config.ATTEMPT_TIMEOUT_S, max_retries=0)

    async def complete(self, model: str, messages: list[dict], max_tokens: int) -> Completion:
        t0 = time.perf_counter()
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        turns = [m for m in messages if m["role"] != "system"]
        kw = dict(model=model, max_tokens=max_tokens, messages=turns, output_config={"effort": "low"})
        if system:
            kw["system"] = system
        try:
            r = await self.client.messages.create(**kw)
        except anthropic.RateLimitError as e:
            raise ProviderError("rate_limited", str(e)[:200], _retry_after(e.response.headers)) from e
        except anthropic.APITimeoutError as e:
            raise ProviderError("timeout", "no answer in time") from e
        except anthropic.AuthenticationError as e:
            raise ProviderError("auth", str(e)[:200]) from e
        except anthropic.BadRequestError as e:
            raise ProviderError("bad_request", str(e)[:200]) from e
        except anthropic.APIStatusError as e:
            raise ProviderError("server_error", f"HTTP {e.status_code}") from e
        except anthropic.APIConnectionError as e:
            raise ProviderError("server_error", "connection failed") from e
        finish = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "refusal": "refusal"}.get(r.stop_reason, "stop")
        text = "".join(b.text for b in r.content if b.type == "text")
        return Completion(text, finish, r.usage.input_tokens, r.usage.output_tokens, round((time.perf_counter() - t0) * 1000))


@dataclass
class Fault:
    error_rate: float = 0.0
    kind: str = "server_error"        # server_error | rate_limited | timeout
    retry_after: float | None = None
    added_latency_ms: int = 0


@dataclass
class Chaos:
    """Fault injection per provider. A faulted call fails before reaching the provider, so tests cost nothing."""
    faults: dict[str, Fault] = field(default_factory=dict)
    seed: int | None = None

    def __post_init__(self):
        self.rng = random.Random(self.seed)

    async def before(self, provider: str) -> None:
        f = self.faults.get(provider)
        if not f:
            return
        if f.added_latency_ms:
            await asyncio.sleep(f.added_latency_ms / 1000)
        if self.rng.random() < f.error_rate:
            raise ProviderError(f.kind, "injected fault", f.retry_after)


def default_adapters() -> dict:
    return {"openai": OpenAICompatible("openai"), "openrouter": OpenAICompatible("openrouter"), "anthropic": Anthropic()}
