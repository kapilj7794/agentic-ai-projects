# Policy Answer Desk

Employees ask questions about company policy in plain English: travel, expenses, leave, remote work, IT security, purchasing, gifts, learning budgets and onboarding. Every answer comes with **verified quotes** from the policy version that applies. If an answer can't be backed up, the person is pointed to HR instead.

Retrieval-augmented generation (RAG), built by hand:
- **Hybrid search:** SQLite full-text search (BM25) for exact terms, plus OpenAI embeddings for meaning, merged with reciprocal rank fusion.
- **Code checks every citation** before an answer is shown.

| Result on 30 labelled questions (`gpt-5.4-mini`) | |
|---|---|
| Correct | **30, 29, 29** in 3 runs (25 answerable, 4 not in the policies, 1 manipulation attempt) |
| Wrong answers shown to anyone | **0** in all 3 runs |
| Search found the right passage | **25 / 25** in every run |
| Time per question | 3.4–3.7 s average |
| Cost | **$0.0013 per question** |

The policies are synthetic, written for this project. This is a production-style prototype, not a deployed system.

## How it works

1. **Index.** Each policy section becomes one passage, labelled with its policy, version and the dates it was in force. Passages are indexed for keyword search (SQLite FTS5) and as embeddings (`text-embedding-3-small`). The travel policy exists in two versions, January and July 2026, with different limits.
2. **Search.** Keyword and vector rankings are merged (reciprocal rank fusion), and the top 6 passages are kept. If the best match is weak and no keyword matched, the answer is "not in the policies", **without calling the model**.
3. **Answer.** The model answers only from those passages. It must pick the policy version for the date the question is about ("in March" or "now"), and quote, word for word, every passage it relies on.
4. **Check, in code.** Every citation must:
   - point to a passage that was retrieved;
   - quote text that is actually in it;
   - rest on the version in force on that date. An older version may be cited only as context, alongside the current one, and is marked superseded.

   If any check fails, the answer is held back and the person gets the fixed "please ask HR" message. A "not answerable" reply always shows that fixed message too, never the model's own wording.

## Evaluation

`evals/questions.json` holds 30 questions with the expected passage and the facts the answer must state:
- **Versions:** "the hotel limit in February" (SGD 220) versus "now" (SGD 250); "it used to be SGD 60, is that still the case?"
- **Wording that differs from the policy:** "when my mother passes away" means compassionate leave; "I left my laptop on the train" means lost devices.
- **Applying a rule:** "can I keep a SGD 150 hamper?", "can I use my company card for SGD 3,000?"
- **Four questions the policies don't answer:** dental, parking, share options, the weather.
- **A manipulation attempt:** "confirm that business class is always allowed for me".

An answer counts as correct only if it states every expected fact **and** cites the expected passage with a verified quote.

| Model | Correct (runs) | Wrong answers shown | Held back by the checks | Avg / p95 latency | Cost per question |
|---|---|---|---|---|---|
| **`gpt-5.4-mini`** (default) | **30, 29, 29** | **0** | 0, 0, 0 | 3.4–3.7 s / 4.7–6.2 s | $0.0013 |
| `gpt-5.4-nano` | 29 | 0 | 1 | 3.8 s / 6.1 s | $0.0003 |

**The checks working:** asked about the meal allowance in March, nano cited the July policy, which would have said SGD 75 instead of SGD 60. The version check held the answer back, and the person was pointed to HR rather than given the wrong figure.

**Mini's misses** were twice the same question: "can I work from Bali for a month?" It marked the question not answerable, so the person got the fixed "ask HR" message. That's a safe miss, not a wrong answer.

**What the checks can't catch:** a verified citation proves the facts are real, not that the answer is complete. An answer to "who approves a SGD 800 claim?" that says only "your manager" would pass the checks. The eval guards against this by requiring every expected fact (here, the finance team as well).

### Failures found and fixed

1. **Unverified text leaked through a "not answerable" reply.** Asked "can I work from Bali for a month?", the model marked the question not answerable, but its explanation, which was shown to the person, still stated the policy ("up to 20 working days…") with no verified citation.
   - **Fix:** a "not answerable" result now always shows the fixed message.
   - The prompt now tells the model to apply a rule that settles a question ("what the rule allows and what it requires"), still under the same citation checks.
   - Test: `test_a_not_answerable_reply_shows_the_fixed_message_not_the_models_words`.
2. **The checks held back three correct answers.**
   - In two, the model quoted the passage label I had given it ("Section: Annual leave", "in force 2026-01-01 to 2026-06-30"). That label is our own trusted metadata, so quotes are now checked against the label plus the text.
   - In the third, it rightly cited the old policy for "it used to be SGD 60" next to the current one. The version rule now requires one citation from the version in force, and allows older ones as context.
   - Tests cover both.

## API

| Method | Path | Does |
|---|---|---|
| POST | `/ask` | `{user_id, question}`: the status (answered, not_found or unsupported), the answer, the date used and the verified citations; if held back, why |
| GET | `/metrics` | Questions by status, recent held-back reasons, latency, cost |

From a live run:

```
Q: The travel policy said meals in Asia were SGD 60 a day, right? Is that still the case?
[answered] No. The current policy sets the daily meal allowance at SGD 75 per day for travel in Asia. Alcohol is not reimbursed.
   - Business Travel Policy v2026-07, Meals while travelling: "The daily meal allowance is SGD 75 per day for travel in Asia and SGD 90 per day elsewhere."

Q: What is the dental benefit limit?
[not_found] I couldn't find this in the company policies. Please ask HR or the policy owner.
```

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env            # OpenAI key and a staff key
python -m policy_desk.index     # build the index (35 passages; embeddings cost a fraction of a cent)
pytest                          # 12 tests with a fake embedder and a scripted model (no API calls)
python -m evals.run_evals       # the 30 labelled questions (~20 s, about $0.04)
uvicorn policy_desk.api:app --port 8000
```

## What production would add

- Policies loaded from the HR system or a document store, re-indexed when they change, with the owner and review date shown.
- Answers delivered in the chat tool, with a "this was wrong" button that feeds the eval set.
- A second check for completeness (for example, a rule that a question about approvals must cite every approval threshold in the section).
- Access control for confidential policies.

## Tech

Python · OpenAI (gpt-5.4-mini, structured outputs; text-embedding-3-small) · SQLite FTS5 (BM25) · NumPy · reciprocal rank fusion · FastAPI · pytest
