import pytest

from lead_crm import seed
from lead_crm.models import LeadFacts, ReadFailed, Usage
from lead_crm.pipeline import Pipeline
from lead_crm.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "crm.db")
    seed.build(s, background_accounts=5)
    return s


def make_facts(**overrides) -> LeadFacts:
    """A strong prospect: an operations director at a 300-person Singapore company, live within 75 days, budget approved."""
    base = dict(lead_type="prospect", company_name="Tembusu Logistics Pte Ltd", country="SG", employees=300,
                seniority="vp_director", products=["warehouse"], target_date="2027-02-28", budget_confirmed=True,
                current_tool="spreadsheets", need="Improve pick accuracy across two warehouses.", signals=[])
    return LeadFacts(**{**base, **overrides})


class FakeReader:
    """Stands in for the model: fixed facts and opener texts, or failures."""

    model = "fake-model"

    def __init__(self, facts: LeadFacts | None = None, openers=("Thanks for reaching out about pick accuracy across "
                                                                 "your warehouses. It sounds like growth has outpaced your current process."),
                 fail_read: bool = False):
        self.facts = facts or make_facts()
        self.openers = list(openers)
        self.fail_read = fail_read
        self.read_calls = self.opener_calls = 0

    def read(self, lead):
        self.read_calls += 1
        if self.fail_read:
            raise ReadFailed("model call failed: timeout")
        return self.facts, Usage(self.model, 800, 120, 900)

    def opener(self, facts):
        self.opener_calls += 1
        text = self.openers[min(self.opener_calls - 1, len(self.openers) - 1)]
        return text, Usage(self.model, 200, 40, 400)


def new_lead(store, event="evt-1", email="rachel.goh@tembusu.example", company="Tembusu Logistics", country="SG"):
    return store.create_lead(event, "Rachel Goh", email, company, country, "website_demo", "We need a warehouse system.")


@pytest.fixture
def pipeline_factory(store, tmp_path):
    made = []

    def make(reader=None):
        p = Pipeline(store, reader or FakeReader(), tmp_path / "checkpoints.db")
        made.append(p)
        return p

    yield make
    for p in made:
        p.close()
