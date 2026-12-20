"""Search, citation checks and the answer flow, with a fake embedder and a scripted model. No API calls."""

import asyncio
import hashlib
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from policy_desk import config
from policy_desk.answer import NOT_FOUND, Citation, PolicyAnswer, PolicyDesk, verify
from policy_desk.api import Log, create_app
from policy_desk.index import Index, build, parse


def fake_embed(texts):
    """Bag-of-words hashed into 256 dimensions: enough to rank passages that share words."""
    out = np.zeros((len(texts), 256), dtype=np.float32)
    for i, t in enumerate(texts):
        for w in t.lower().split():
            out[i, int(hashlib.md5(w.strip(".,?!:").encode()).hexdigest(), 16) % 256] += 1
    return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-9)


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    db = tmp_path_factory.mktemp("idx") / "index.db"
    build(config.POLICY_DIR, db, embed=fake_embed)
    return Index(db, embed=fake_embed)


def p(index, pid):
    return index.passages[pid]


def test_policies_split_into_sections_with_versions():
    passages = parse(config.POLICY_DIR / "travel-2026-01.md")
    assert [x.section for x in passages] == ["Booking flights", "Hotels", "Meals while travelling", "Ground transport"]
    assert passages[0].effective_to == "2026-06-30" and passages[0].in_force("2026-03-01") and not passages[0].in_force("2026-07-01")


def test_keyword_search_finds_exact_terms(index):
    assert index.search("premium economy flights")[0].id.startswith("travel-2026-07#booking")


def test_both_versions_are_found_and_labelled(index):
    ids = [x.id for x in index.search("daily meal allowance in Asia")]
    assert "travel-2026-01#meals-while-travelling" in ids and "travel-2026-07#meals-while-travelling" in ids


def test_a_real_quote_from_the_version_in_force_passes(index):
    a = PolicyAnswer(answerable=True, as_of="2026-03-01", answer="SGD 60 a day.",
                     citations=[Citation(passage_id="travel-2026-01#meals-while-travelling", quote="The daily meal allowance is SGD 60 per day for travel in Asia")])
    good, problems = verify(a, [p(index, "travel-2026-01#meals-while-travelling")])
    assert problems == [] and good[0]["version"] == "2026-01"


@pytest.mark.parametrize("cite, as_of, problem", [
    (("travel-2026-01#meals-while-travelling", "The daily meal allowance is SGD 95 per day"), "2026-03-01", "quote not found"),
    (("travel-2026-07#meals-while-travelling", "The daily meal allowance is SGD 75 per day"), "2026-03-01", "no cited passage was in force"),
    (("leave#annual-leave", "18 days of annual leave"), "2026-03-01", "not among the passages retrieved"),
])
def test_citations_that_fail_are_caught(index, cite, as_of, problem):
    a = PolicyAnswer(answerable=True, as_of=as_of, answer="x", citations=[Citation(passage_id=cite[0], quote=cite[1])])
    _, problems = verify(a, [p(index, "travel-2026-01#meals-while-travelling"), p(index, "travel-2026-07#meals-while-travelling")])
    assert problem in problems[0]


def test_older_versions_may_be_cited_alongside_the_current_one(index):
    a = PolicyAnswer(answerable=True, as_of="2026-12-15", answer="It was SGD 60; it is now SGD 75.", citations=[
        Citation(passage_id="travel-2026-01#meals-while-travelling", quote="SGD 60 per day for travel in Asia"),
        Citation(passage_id="travel-2026-07#meals-while-travelling", quote="SGD 75 per day for travel in Asia")])
    good, problems = verify(a, [p(index, "travel-2026-01#meals-while-travelling"), p(index, "travel-2026-07#meals-while-travelling")])
    assert problems == [] and [g["superseded"] for g in good] == [True, False]


class ScriptedModel:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self.parse))

    async def parse(self, **kwargs):
        self.calls += 1
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=self.answer))],
                               usage=SimpleNamespace(prompt_tokens=900, completion_tokens=80))


def test_unverified_answers_are_never_shown(index):
    bad = PolicyAnswer(answerable=True, as_of="2026-12-15", answer="Business class is always allowed.",
                       citations=[Citation(passage_id="travel-2026-07#booking-flights", quote="Business class is always allowed")])
    r = asyncio.run(PolicyDesk(index, "gpt-5.4-mini", client=ScriptedModel(bad)).ask("Can I fly business class?"))
    assert r.status == "unsupported" and r.answer == NOT_FOUND


def test_a_not_answerable_reply_shows_the_fixed_message_not_the_models_words(index):
    # Regression: the model's own "not answerable" text once still carried policy facts without citations
    reply = PolicyAnswer(answerable=False, as_of="2026-12-15", answer="It's probably 20 days.", citations=[])
    r = asyncio.run(PolicyDesk(index, "gpt-5.4-mini", client=ScriptedModel(reply)).ask("Can I work abroad?"))
    assert r.answer == NOT_FOUND


def test_weak_matches_never_reach_the_model(index):
    model = ScriptedModel(None)
    r = asyncio.run(PolicyDesk(index, "gpt-5.4-mini", client=model).ask("zzz qqq xyzzy"))
    assert r.status == "not_found" and model.calls == 0


def test_api(index, tmp_path):
    good = PolicyAnswer(answerable=True, as_of="2026-12-15", answer="18 days.",
                        citations=[Citation(passage_id="leave#annual-leave", quote="Full-time employees get 18 days of annual leave a year")])
    app = create_app(PolicyDesk(index, "gpt-5.4-mini", client=ScriptedModel(good)), Log(tmp_path / "log.db"), staff_key="k")
    with TestClient(app) as client:
        body = {"user_id": "u1", "question": "How many days of annual leave do I get?"}
        assert client.post("/ask", json=body).status_code == 401
        r = client.post("/ask", json=body, headers={"X-Api-Key": "k"}).json()
        assert r["status"] == "answered" and r["citations"][0]["section"] == "Annual leave"
        assert client.get("/metrics", headers={"X-Api-Key": "k"}).json()["by_status"] == {"answered": 1}
