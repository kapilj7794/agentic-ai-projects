import pytest

from refund_ops import seed
from refund_ops.models import Extraction, TicketFacts
from refund_ops.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.db")
    seed.build(s, background_customers=5)
    return s


def make_facts(**overrides) -> TicketFacts:
    base = dict(intent="refund_request", issue="damaged", order_id=None, skus=[], escalation_signals=[],
                missing_info=None, summary="test case")
    return TicketFacts(**{**base, **overrides})


class FakeExtractor:
    """Stands in for the model: returns fixed facts, or fails a set number of times first."""

    def __init__(self, facts: TicketFacts, fail_times: int = 0):
        self.facts = facts
        self.fail_times = fail_times
        self.calls = 0

    async def __call__(self, ticket, customer) -> Extraction:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise TimeoutError("model did not answer")
        return Extraction(facts=self.facts, llm_requests=2, input_tokens=100, output_tokens=20)
