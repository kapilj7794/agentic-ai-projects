"""Routing, fallback, circuit breakers, budgets, the cache and the API, with fake providers. No model calls."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from gateway import config
from gateway.api import create_app
from gateway.providers import Chaos, Completion, Fault, ProviderError
from gateway.router import ChatRequest, Gateway, GatewayError
from gateway.store import Store


class FakeProvider:
    """Answers, or fails, as told. Records every model it was asked to use."""

    def __init__(self, fail: str | None = None, retry_after: float | None = None, finish: str = "stop", delay: float = 0):
        self.fail, self.retry_after, self.finish, self.delay = fail, retry_after, finish, delay
        self.calls: list[str] = []

    async def complete(self, model, messages, max_tokens) -> Completion:
        self.calls.append(model)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise ProviderError(self.fail, "fake", self.retry_after)
        return Completion(f"answer from {model}", self.finish, 100, 50, 5)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(tmp_path, **fails):
    store = Store(tmp_path / "g.db")
    adapters = {p: FakeProvider(**fails.get(p, {})) for p in config.PROVIDERS}
    clock = Clock()
    gw = Gateway(store, adapters, Chaos(seed=1), clock=clock)
    key = store.add_team("t", 1.0, ("fast", "balanced"))
    return gw, store, adapters, clock, store.team_by_key(key)


def req(tier="fast", confidential=False, cache=False, text="hello", max_tokens=100) -> ChatRequest:
    return ChatRequest(tier=tier, confidential=confidential, cache=cache, max_tokens=max_tokens,
                       messages=[{"role": "user", "content": text}])


def chat(gw, team, r):
    return asyncio.run(gw.chat(team, r))


def test_the_cheapest_model_in_the_tier_answers(tmp_path):
    gw, _, _, _, team = make(tmp_path)
    assert chat(gw, team, req("fast"))["model"] == "mistralai/mistral-5-flash"
    assert chat(gw, team, req("balanced"))["model"] == "gpt-5.4-mini"


def test_confidential_requests_never_go_to_a_provider_without_a_data_agreement(tmp_path):
    gw, _, adapters, _, team = make(tmp_path)
    assert chat(gw, team, req("fast", confidential=True))["provider"] == "anthropic"
    assert adapters["openrouter"].calls == []


def test_confidential_requests_fail_closed_when_approved_providers_are_down(tmp_path):
    gw, _, adapters, _, team = make(tmp_path, openai={"fail": "server_error"}, anthropic={"fail": "server_error"})
    with pytest.raises(GatewayError) as e:
        chat(gw, team, req("fast", confidential=True))
    assert e.value.code == "no_approved_provider" and e.value.status == 503
    assert adapters["openrouter"].calls == []
    assert chat(gw, team, req("fast"))["provider"] == "openrouter"  # ordinary requests still flow


def test_failures_fall_back_to_the_next_model(tmp_path):
    gw, _, _, _, team = make(tmp_path, openrouter={"fail": "server_error"})
    out = chat(gw, team, req("fast"))
    assert out["provider"] == "anthropic"
    assert [a["outcome"] for a in out["attempts"]] == ["server_error", "ok"]


def test_the_circuit_opens_after_three_failures_and_probes_after_the_cooldown(tmp_path):
    gw, _, adapters, clock, team = make(tmp_path, openrouter={"fail": "server_error"})
    for _ in range(3):
        chat(gw, team, req("fast"))
    assert gw.provider_status()["openrouter"]["state"] == "open"
    out = chat(gw, team, req("fast"))
    assert out["attempts"][0]["outcome"] == "circuit_open" and len(adapters["openrouter"].calls) == 3
    adapters["openrouter"].fail = None
    clock.t += config.BREAKER_COOLDOWN_S
    assert gw.provider_status()["openrouter"]["state"] == "half_open"
    assert chat(gw, team, req("fast"))["provider"] == "openrouter"
    assert gw.provider_status()["openrouter"]["state"] == "closed"


def test_a_failed_probe_opens_the_circuit_again(tmp_path):
    gw, _, _, clock, team = make(tmp_path, openrouter={"fail": "timeout"})
    for _ in range(3):
        chat(gw, team, req("fast"))
    clock.t += config.BREAKER_COOLDOWN_S
    chat(gw, team, req("fast"))
    assert gw.provider_status()["openrouter"]["state"] == "open"


def test_a_short_rate_limit_is_waited_out_and_a_long_one_goes_elsewhere(tmp_path):
    gw, _, adapters, _, team = make(tmp_path, openrouter={"fail": "rate_limited", "retry_after": 0.01})
    out = chat(gw, team, req("fast"))
    assert [a["outcome"] for a in out["attempts"]] == ["rate_limited", "rate_limited", "ok"]
    assert gw.provider_status()["openrouter"]["state"] == "closed"  # busy is not broken
    adapters["openrouter"].retry_after = 30
    out = chat(gw, team, req("fast"))
    assert [a["outcome"] for a in out["attempts"]] == ["rate_limited", "ok"]


def test_a_refusal_is_returned_not_routed_around(tmp_path):
    gw, _, adapters, _, team = make(tmp_path, openrouter={"finish": "refusal"})
    out = chat(gw, team, req("fast"))
    assert out["finish"] == "refusal" and out["provider"] == "openrouter"
    assert adapters["anthropic"].calls == []


def test_a_bad_request_moves_on_without_opening_the_circuit(tmp_path):
    gw, _, _, _, team = make(tmp_path, openrouter={"fail": "bad_request"})
    for _ in range(4):
        chat(gw, team, req("fast"))
    assert gw.provider_status()["openrouter"]["state"] == "closed"


def test_budgets_refuse_requests_that_could_overspend(tmp_path):
    gw, store, _, _, _ = make(tmp_path)
    key = store.add_team("tiny", 0.0003, ("fast",))
    tiny = store.team_by_key(key)
    served = refused = 0
    for _ in range(20):
        try:
            chat(gw, tiny, req("fast", max_tokens=200))
            served += 1
        except GatewayError as e:
            assert e.status == 402
            refused += 1
    assert served > 0 and refused > 0
    assert store.spent("tiny") <= 0.0003


def test_concurrent_requests_cannot_race_past_the_budget(tmp_path):
    gw, store, adapters, _, _ = make(tmp_path)
    adapters["openrouter"].delay = 0.05
    tiny = store.team_by_key(store.add_team("tiny", 0.0003, ("fast",)))

    async def burst():
        return await asyncio.gather(*[gw.chat(tiny, req("fast", max_tokens=200)) for _ in range(20)], return_exceptions=True)

    results = asyncio.run(burst())
    served = [r for r in results if isinstance(r, dict)]
    assert 0 < len(served) < 20 and store.spent("tiny") <= 0.0003
    assert store.one("SELECT COUNT(*) AS n FROM reservations")["n"] == 0


def test_tiers_are_per_team(tmp_path):
    gw, store, _, _, _ = make(tmp_path)
    growth = store.team_by_key(store.add_team("growth", 1.0, ("fast",)))
    with pytest.raises(GatewayError) as e:
        chat(gw, growth, req("balanced"))
    assert e.value.status == 403


def test_identical_requests_are_served_from_the_cache_but_confidential_ones_never(tmp_path):
    gw, _, adapters, _, team = make(tmp_path)
    first = chat(gw, team, req("fast", cache=True, text="same question"))
    again = chat(gw, team, req("fast", cache=True, text="same question"))
    assert again["cached"] and again["usage"]["cost_usd"] == 0 and again["text"] == first["text"]
    assert len(adapters["openrouter"].calls) == 1
    chat(gw, team, req("fast", cache=True, confidential=True, text="secret"))
    assert not chat(gw, team, req("fast", cache=True, confidential=True, text="secret"))["cached"]


def test_every_request_is_in_the_ledger_with_its_cost(tmp_path):
    gw, store, _, _, team = make(tmp_path, openrouter={"fail": "server_error"})
    out = chat(gw, team, req("fast"))
    row = store.one("SELECT * FROM ledger WHERE id = ?", out["id"])
    assert row["provider"] == "anthropic" and row["cost_usd"] == pytest.approx(out["usage"]["cost_usd"])
    assert store.metrics()["fallbacks"] == 1


def test_injected_faults_fail_before_the_provider_is_called(tmp_path):
    gw, _, adapters, _, team = make(tmp_path)
    gw.chaos.faults["openrouter"] = Fault(error_rate=1.0, kind="server_error")
    assert chat(gw, team, req("fast"))["provider"] == "anthropic"
    assert adapters["openrouter"].calls == []


# ---- API ----

def test_api_auth_chat_usage_and_admin(tmp_path):
    store = Store(tmp_path / "g.db")
    key = store.add_team("support-bot", 1.0, ("fast",))
    c = TestClient(create_app(store, {p: FakeProvider() for p in config.PROVIDERS}, admin_key="admin"))
    body = {"tier": "fast", "messages": [{"role": "user", "content": "hi"}]}
    assert c.post("/v1/chat", json=body).status_code == 401
    assert c.post("/v1/chat", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = c.post("/v1/chat", json=body, headers={"Authorization": f"Bearer {key}"})
    assert ok.status_code == 200 and ok.json()["provider"] == "openrouter"
    assert c.post("/v1/chat", json={**body, "tier": "balanced"}, headers={"Authorization": f"Bearer {key}"}).status_code == 403
    assert c.get("/v1/usage", headers={"Authorization": f"Bearer {key}"}).json()["spent_usd"] > 0
    assert c.get("/admin/metrics").status_code == 401
    assert c.put("/admin/chaos/openrouter", json={"error_rate": 1.0}, headers={"X-API-Key": "admin"}).status_code == 200
    assert c.post("/v1/chat", json=body, headers={"Authorization": f"Bearer {key}"}).json()["provider"] == "anthropic"
    assert c.get("/admin/metrics", headers={"X-API-Key": "admin"}).json()["fallbacks"] == 1
    assert store.one("SELECT COUNT(*) AS n FROM teams WHERE key_sha256 = ?", key)["n"] == 0  # the key itself is never stored


def test_when_every_circuit_is_open_the_gateway_still_tries_rather_than_fail_for_certain(tmp_path):
    # Found by the eval: a burst arriving while circuits were half-open got 503s from providers that were healthy.
    gw, _, adapters, clock, team = make(tmp_path)
    for p in config.PROVIDERS:
        gw.breakers[p].opened_at = clock()  # all open, none due for a probe
    out = chat(gw, team, req("fast"))
    assert [a["outcome"] for a in out["attempts"]] == ["circuit_open"] * 3 + ["ok"]
    assert out["attempts"][-1]["last_resort"] and out["provider"] == "openrouter"
    assert gw.provider_status()["openrouter"]["state"] == "closed"  # a success is proof of health


def test_the_last_resort_still_never_sends_confidential_data_to_an_unapproved_provider(tmp_path):
    gw, _, adapters, clock, team = make(tmp_path, openai={"fail": "server_error"}, anthropic={"fail": "server_error"})
    for p in config.PROVIDERS:
        gw.breakers[p].opened_at = clock()
    with pytest.raises(GatewayError) as e:
        chat(gw, team, req("fast", confidential=True))
    assert e.value.code == "no_approved_provider" and adapters["openrouter"].calls == []
