"""The model reader's request and the cost bookkeeping, checked with a stand-in client (no API calls)."""

import asyncio
from types import SimpleNamespace

import pytest
from conftest import conv, ingest, mem

from memory_graph import config, extract
from memory_graph.models import ConversationMemory


class FakeMessages:
    def __init__(self, usage):
        self.usage = usage
        self.requests = []

    async def parse(self, **request):
        self.requests.append(request)
        return SimpleNamespace(stop_reason="end_turn", usage=self.usage,
                               parsed_output=ConversationMemory(memories=[], no_longer_true=[], withheld=[], signals=[]))


def fake_client(usage):
    messages = FakeMessages(usage)
    return SimpleNamespace(messages=messages, beta=SimpleNamespace(messages=messages)), messages


def usage(input_tokens=900, output_tokens=180, read=2500, write=0):
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens, cache_read_input_tokens=read,
                           cache_creation_input_tokens=write)


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-sonnet-5-5"])
def test_the_fixed_instructions_are_sent_with_a_cache_marker(store, model):
    client, messages = fake_client(usage())
    reader = extract.ClaudeReader(model=model, client=client)
    contact, account = store.entity("C101"), store.entity("A1")
    extraction = asyncio.run(reader(conv(), contact, account, []))

    system = messages.requests[0]["system"]
    assert system == [{"type": "text", "text": extract.INSTRUCTIONS, "cache_control": {"type": "ephemeral"}}]
    # The conversation itself is not part of the cached prefix.
    assert "<conversation>" in messages.requests[0]["messages"][0]["content"]
    assert (extraction.cache_read_tokens, extraction.cache_write_tokens) == (2500, 0)
    assert extraction.prompt_tokens == 900 + 2500


def test_cached_tokens_are_billed_at_the_cache_price():
    uncached = config.model_cost_usd("claude-sonnet-5-5", 3400, 180)
    first = config.model_cost_usd("claude-sonnet-5-5", 900, 180, cache_write_tokens=2500)
    later = config.model_cost_usd("claude-sonnet-5-5", 900, 180, cache_read_tokens=2500)
    assert later < uncached < first
    assert later == pytest.approx((900 * 2.00 + 180 * 10.00 + 2500 * 0.10) / 1_000_000)


def test_the_store_records_cache_use_and_its_cost(store):
    ingest(store, conv(), memories=[mem("preferred_channel", "email", "Please email me")])
    row = store.conversation("T1")
    assert row["cache_read_tokens"] == 0 and row["cost_usd"] == pytest.approx(
        config.model_cost_usd("claude-haiku-5-5", 3000, 250))
    assert store.metrics()["tokens"]["cache_read"] == 0
