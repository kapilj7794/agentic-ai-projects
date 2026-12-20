import asyncio
from datetime import datetime

import pytest

from memory_graph import governance, seed
from memory_graph.models import Conversation, ConversationMemory, Extraction, ExtractionFailed, Memory, Signal
from memory_graph.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "memory.db")
    seed.build(s)
    return s


def conv(cid="T1", contact="C101", at="2026-11-01T10:00:00", *turns) -> Conversation:
    turns = turns or (("customer", "Please email me rather than call."),)
    return Conversation(id=cid, contact_id=contact, channel="chat", at=datetime.fromisoformat(at),
                        turns=[{"speaker": s, "text": t} for s, t in turns])


def mem(predicate, value, quote, turn=1, about="customer", same_as=None) -> Memory:
    return Memory(about=about, predicate=predicate, value=value, turn=turn, quote=quote, same_as=same_as)


def sig(kind, quote, turn=1) -> Signal:
    return Signal(kind=kind, turn=turn, quote=quote)


class FakeReader:
    """Stands in for the model: returns a fixed reading, or raises."""

    def __init__(self, memories=(), ended=(), withheld=(), signals=(), error=None):
        self.result = ConversationMemory(memories=list(memories), no_longer_true=list(ended), withheld=list(withheld),
                                         signals=list(signals))
        self.error = error
        self.calls = []

    async def __call__(self, conversation, contact, account, known):
        self.calls.append(known)
        if self.error:
            raise ExtractionFailed(self.error)
        return Extraction(result=self.result, model="claude-haiku-5-5", input_tokens=3000, output_tokens=250,
                          latency_ms=1500)


def ingest(store, conversation, **reader_args) -> dict:
    return asyncio.run(governance.ingest(store, FakeReader(**reader_args), conversation))


def actions(result) -> list[tuple]:
    return [(d["predicate"], d["action"], d["reason"]) for d in result["decisions"]]
