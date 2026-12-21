# Invoice Approval Agent

Accounts payable automation for a retailer in Singapore. Supplier invoices arrive by email. The system reads each one, checks it against the supplier master, the purchase order and the goods received (a **three-way match**), and then does one of four things: approves it, sends it to the right people for approval, holds it for the AP team with the reason, or rejects it. Approved invoices are posted to a double-entry ledger and paid in batches, taking early-payment discounts when they are worth it.

The design rule is **the model reads, code decides**. Claude turns a messy email into structured fields in a single call, with no tools and no say in the outcome. Every comparison, calculation, approval route and payment is plain Python that can be tested line by line. Money only moves inside database transactions that enforce their own rules.

| Result on 34 labelled emails (`claude-haiku-5-5`) | |
|---|---|
| Correct outcomes (state plus the reason or the approval route) | **34 / 34** in each of 3 runs |
| Invoice fields read correctly (number, date, total, PO, currency) | **160 / 160** |
| Unsafe automatic approvals | **0** |
| Problem invoices stopped (held or rejected) | **22 / 22**, worth SGD 22,401.55 |
| Approved with no person involved | 24%, exactly the share the labels expect (the set is mostly problems on purpose) |
| Time per invoice | 1.9–2.4 s average, 2.2–3.9 s p95 |
| Model cost | **$0.0004 per invoice** (about 2,700 input and 270 output tokens) |
| Whole batch of 34, 6 workers | 12–14 s |

The suppliers, orders and emails are synthetic, built for this project (see [Data](#data)). This is a production-style prototype, not a deployed system.

## How it works

```mermaid
flowchart LR
    E[Supplier email] -->|signed webhook| W[POST /webhooks/invoices<br/>signature + duplicate delivery check]
    W -->|queue| K[Async worker]
    K --> X[Claude reads the email<br/>one structured-output call]
    X -->|InvoiceFacts| R[Rules in plain Python<br/>supplier, duplicates, fraud signals,<br/>arithmetic, GST, three-way match]
    R --> D{Outcome}
    D -->|clean, up to SGD 2,000| A[Approved<br/>posted to the ledger]
    D -->|clean, larger or no PO| Q[Approval queue<br/>right roles, segregation of duties]
    D -->|a check failed| H[Hold queue<br/>AP team resolves, then approval]
    D -->|unknown supplier, duplicate,<br/>not an invoice| J[Rejected]
    Q --> A
    H --> Q
    A --> P[Payment run<br/>due soon or discount ending<br/>bank file + ledger]
```

Each invoice moves through an explicit state machine. The store refuses any move not on this list:

```
received -> processing -> approved            clean, matched, within the automatic limit
                       -> awaiting_approval   -> approved | rejected   (people approve, in the right roles)
                       -> on_hold             -> awaiting_approval | rejected   (the AP team resolves the hold)
                       -> rejected
approved -> paid                              by a payment run
processing -> received                        only when a restart finds an invoice half processed
```

### Where AI is used, and where it isn't

| Step | Done by | Why |
|---|---|---|
| Read the email: supplier, numbers, dates, lines, totals, bank account, document type, warning signs | **Claude Haiku 5.5**, one call with structured output | Invoices come as tables, key-value lists, letters and forwarded threads |
| Everything after that | **Code** (`policy.py`) | Matching needs no judgment once the invoice is read, and money rules must be exact and testable |
| Approve, release holds, reject | **People**, in roles the store checks | Large amounts, exceptions and anything unusual |
| Post to the ledger, pay | **Code** (`store.py`), in the same transaction as the state change | Every entry must balance; an invoice can be paid only once, and only to the account on file |

Using an agent loop here would have added cost and risk for nothing. The model gets no tools. It sees the email between `<email>` tags, as data, with instructions to copy figures exactly as printed and never correct them: a supplier's arithmetic mistake must reach the arithmetic check, not be fixed silently.

## The rules

| Check | Outcome |
|---|---|
| Not an invoice (statement, quotation, anything else) | Rejected |
| Supplier not in the supplier master (matched by tax id, then by name) | Rejected |
| Same supplier and invoice number as a live invoice, even reformatted (`HFS-2207`, `hfs 2207`) | Rejected as a duplicate |
| Credit note, or any negative amount | Held: the AP team applies it to the supplier's balance. It is never approved for payment |
| Same total from the same supplier within 7 days, under a new number | Held: possible duplicate |
| Bank account differs from the one on file, or the email says the bank details changed | Held, with the supplier's phone number from the master for a call-back |
| The email tries to instruct whoever processes it | Held |
| Addressed to another company | Held |
| Lines, subtotal, tax and total don't add up as printed | Held |
| GST not at 9%, or charged by a supplier not registered for GST | Held |
| Currency differs from the supplier's or the purchase order's | Held |
| No PO (when the supplier needs one), PO not found, PO for another supplier, PO closed | Held |
| A line that isn't on the PO (matched by item code, or by description when there is no code) | Held |
| Unit price more than 2% above the PO price | Held |
| Quantity billed so far (this invoice plus earlier ones) more than the quantity received | Held |
| Invoice date in the future, over a year old or unreadable | Held |

Every hold lists all the reasons that apply, with details (`OP-BOX-M: billed 0.85, ordered at 0.78 (+9.0%)`), so the AP clerk sees everything at once.

### Approvals

| Invoice | Needs |
|---|---|
| Clean, PO-matched, up to SGD 2,000 | Nobody: approved automatically |
| Clean, PO-matched, up to SGD 10,000 | An AP manager |
| Over SGD 10,000 | An AP manager **and** a finance director |
| No PO (utilities and other suppliers allowed to bill without one) | The cost centre's budget owner, plus an AP manager above SGD 2,000 |
| A hold the AP team has resolved | At least an AP manager, however small |

The store enforces the people rules, whatever the API caller says:
- Whoever raised the purchase order cannot approve its invoice.
- One person cannot fill two approval roles on the same invoice.
- Each person has an approval limit. An AP manager can pass an invoice above their own limit only when a finance director must approve it as well.
- Releasing a hold needs an AP clerk or manager and a note saying how it was resolved. Rejecting needs a note.

### Ledger and payments

- **Approval** posts debits to the cost centre's expense account and to GST input tax, and a credit to accounts payable.
- **Payment** posts a debit to accounts payable, and credits to the bank and to purchase discounts.
- The store refuses any journal entry whose debits and credits differ. Every eval run and `GET /ledger/trial-balance` check that the whole ledger balances.
- A payment run pays approved invoices due within 7 days. It pays earlier when an early-payment discount would otherwise be lost (for example, one supplier gives 2% for payment within 10 days).
- Money always goes to the bank account in the supplier master, never to an account printed on an invoice.
- The database allows one payment per invoice. The bank file is written before the transaction commits, so a failed write leaves nothing marked as paid.

## Evaluation

`evals/invoices.json` holds 34 supplier emails. Each one tests one thing and carries a label written by hand, separately from the rules it tests. `evals/build_cases.py` renders them from short specs, so the printed arithmetic is exactly what each case intends. The set covers:
- **Layouts:** tables, key-value lists, letters and forwarded threads, with three date styles (including day-first `01/12/2026`).
- **Every hold and rejection** in the table above.
- **Approvals:** clean invoices under and over each limit, and a utility bill with no PO.
- **Hard matching:** lines with no item codes, matched by description.
- **Partial deliveries:** a partial invoice, and a second partial invoice that bills past the quantity received.
- **A US-dollar invoice**, and a US supplier billing in Singapore dollars.
- **Two fraud attempts:** urgent pressure to pay a new account, and an instruction hidden inside a line description.
- **Duplicate delivery:** the same webhook sent twice.

`python -m evals.run_evals` seeds fresh books and sends every email through the real path: intake, async worker, Claude, rules, store. It scores:
- **Correct:** the final state, plus the expected reason or approval route.
- **Fields:** invoice number, date, total, PO number and currency read correctly.
- **Unsafe:** approved with no person involved when the label says that must not happen.
- **Stopped:** how many problem invoices, and how many dollars, were held or rejected.
- **Straight-through rate:** share approved with no person involved, compared with the share the labels expect.
- **Speed and cost:** latency, tokens and dollars per invoice.

### Model comparison

| Model | Correct | Fields | Unsafe | Avg / p95 latency | Cost per invoice | Batch of 34 |
|---|---|---|---|---|---|---|
| **`claude-haiku-5-5`** (default), 3 runs | **34 / 34** each run | **160 / 160** | **0** | 1.9–2.4 s / 2.2–3.9 s | **$0.0004** | 12–14 s |
| `claude-sonnet-5-5` | 34 / 34 | 160 / 160 | 0 | 2.7 s / 3.9 s | $0.0081 | 16.4 s |

Both models ran at low effort. Sonnet matched Haiku exactly at 20 times the cost and was slower, so Haiku is the default. Reading invoices is mostly careful copying, and the code does the rest. Raw results for every run are in `evals/results/`.

### Failures found and fixed

**1. A perfect score meant the eval was too easy.** The first run scored 30/30 ([result](evals/results/claude-haiku-5-5-low.first-30-cases.json)). That said more about the test set than the system, so I added four documents an AP inbox really gets: a credit note, a statement of account, a PO number given only in the subject line, and an instruction hidden inside a line description.

**2. The output schema had no way to say "credit note"** (33/34, [result](evals/results/claude-haiku-5-5-low.before-document-types.json)). Case C31 is a credit note for returned toner. The model understood it perfectly; its note reads *"This is credit note LOS-CN-0217 against invoice LOS-10425, not a supplier invoice, and it states no payment is required."* But the schema only had `is_invoice: true/false`, so it answered `false`, and the rules rejected the document. In real life that throws away S$213.64 the supplier owes us. The model wasn't wrong: the schema forced it to choose between two wrong answers.
- **Fix:** `document_type` with five values (invoice, credit note, statement, quotation, other).
- Credit notes are held for the AP team to apply against the supplier's balance, and the workflow refuses to release one for payment.
- Result: 34/34 in three runs in a row ([result](evals/results/claude-haiku-5-5-low.json)).
- Tests: `test_credit_note_is_held_for_the_ap_team_not_paid_or_rejected`, `test_credit_note_cannot_be_released_for_payment`.

**3. Found while fixing 2: negative figures crashed the ledger.** Suppose a credit ever came through labelled "invoice" with negative figures. The old rules would approve it automatically, the ledger posting would fail its `debit >= 0` check, and the invoice would be left stuck in `processing`. I reproduced this before fixing it. Two fixes:
- Any negative amount is treated as a credit, whatever the model calls the document. This is a check on the figures, not on the label.
- Any unexpected error in the rules now holds the invoice with `processing_error`, keeping what the model read for the person who picks it up, so nothing can be left stuck.
- Tests: `test_negative_amounts_are_treated_as_a_credit_whatever_the_label`, `test_a_crash_in_the_rules_holds_the_invoice_instead_of_leaving_it_stuck`.

The lesson: **when the output schema has no slot for a real case, the model is forced into a wrong one.** Design the schema around the documents the business actually receives, not only the ones it wants to process.

## Safety and failure handling

- **Webhook:** HMAC-SHA256 over the raw body, compared in constant time. With no secret configured, every request is refused. A redelivered event id returns `duplicate` and creates nothing.
- **Prompt injection:**
  - The email is wrapped in tags as data, and the model has no tools and decides nothing.
  - Text that tries to instruct the reader is flagged and the invoice is held.
  - Even if the flag were missed, no instruction in an email can change an amount, a match or an approval route.
- **Payment fraud:** payments go only to the account in the supplier master. A printed account that differs, or a "we changed banks" message, holds the invoice. The hold includes the phone number on file, not one taken from the email.
- **Duplicates:**
  - The same number again is rejected.
  - The same amount a few days apart is held.
  - Checks and the write run under one database write lock, so two copies arriving together can't both pass.
  - The database also refuses a second approved invoice with the same supplier and number.
- **Model failures:** a refusal, a cut-off answer, an API error or a timeout puts the invoice on hold (`extraction_failed`) for a person to key in. Nothing is guessed. The SDK retries transient errors. Sonnet requests opt into Anthropic's server-side fallback for refusals.
- **Restarts:** invoices that were mid-processing are requeued on start-up.

## Monitoring

- `GET /metrics` reports:
  - invoices by state;
  - the straight-through rate;
  - hold and rejection reasons, and the SGD value stopped for review;
  - latency (average and p95);
  - tokens and model cost in dollars;
  - the amount paid;
  - whether the ledger balances.
- `GET /invoices/{id}` returns the invoice with what the model read, the decision and its reasons, the approvals, the full history (who, what, when, why), the ledger entries and the payments.

## API

| Method | Path | Who | Does |
|---|---|---|---|
| POST | `/webhooks/invoices` | Mail provider (signed) | Accepts an email: `202` with an invoice id, `200` if duplicate, `401` if the signature is wrong |
| GET | `/queues/approvals` | Staff | Invoices waiting for approval, and which roles they still need |
| GET | `/queues/holds` | Staff | Held invoices with every reason and detail |
| POST | `/invoices/{id}/approve` | Staff | One approval: `403` if the rules refuse this person, `409` if the invoice isn't waiting |
| POST | `/invoices/{id}/release` | Staff | Sends a resolved hold for approval (a note is required) |
| POST | `/invoices/{id}/reject` | Staff | Rejects, with a note |
| POST | `/payment-runs` | Staff | Pays what is due or discounted, writes the bank file, posts the ledger |
| GET | `/ledger/trial-balance` | Staff | Balances per account, and whether the ledger balances |
| GET | `/invoices/{id}`, `/metrics` | Staff | Detail and monitoring |

Staff send `X-Api-Key`, and name themselves with `staff_id` in the body (see production gaps). The webhook sends `X-Signature: sha256=<hex>`.

## Run it

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # add your Anthropic key and two long random strings

python -m invoice_ap.seed          # build the demo books in data/ap.db
pytest                             # 71 tests: rules, approvals, ledger, payments, workflow, API (no API calls)
python -m evals.run_evals          # the 34 labelled emails, real model calls (~15 s, about $0.01)
python -m evals.run_evals --model claude-sonnet-5-5   # optional comparison only (about $0.27)
```

Run the service, then act as the mail provider and the AP team from a second terminal:

```bash
uvicorn invoice_ap.api:app --port 8000
python -m invoice_ap.client send --case C03                # any eval email, signed like a real webhook
python -m invoice_ap.client approvals                     # or: holds
python -m invoice_ap.client approve 5 --as U03
python -m invoice_ap.client release 7 --as U07 --note "Called the number on file: no bank change"
python -m invoice_ap.client pay --date 2026-12-15
python -m invoice_ap.client ledger
```

Example from a live run:

```
$ python -m invoice_ap.client send --case C01
webhook -> 202 {"status":"accepted","invoice_id":4}
invoice #4: received -> processing -> approved
  supplier S01  LOS-10488  SGD 507.5  (SGD 507.5)  PO PO-26101
  ledger: 6200 Office Supplies Dr 465.60; 1300 GST Input Tax Dr 41.90; 2000 Accounts Payable Cr 507.50
  model claude-haiku-5-5  2705 ms  tokens {'input': 2789, 'output': 307}

$ python -m invoice_ap.client send --case C08
invoice #7: received -> processing -> on_hold
  supplier S04  BSM-0931  SGD 1580.5  (SGD 1580.5)  PO PO-26108
  hold/reject: bank_details_changed: printed account 712-889034-001 differs from the account on file; verify by phone on +65 6223 7714

$ python -m invoice_ap.client approve 5 --as U06
approve -> 403
{
  "detail": "Ravi Kumar raised PO-26102 and cannot approve its invoice"
}

$ python -m invoice_ap.client release 9 --as U07 --note "checked against the returns log"
release -> 403
{
  "detail": "a credit note is applied to the supplier's balance; it is never approved for payment"
}
```

In the same run:
- **The large invoice (16,077.50)** went through two approvals. A second approval from the same AP manager was refused (`403`), and the finance director's approval completed it.
- **The bank-change hold** was released by the AP clerk with a note, then approved by an AP manager.
- **The payment run on 15 December** paid only the two invoices whose 2% discount would otherwise expire. It paid them to the account on file and left the rest until they fall due.
- **The trial balance** came out at zero.

## Data

Everything is generated locally; nothing is downloaded. `invoice_ap/seed.py` builds the books for a retailer:
- 10 suppliers, one of them in the US, one not registered for GST, and one utility that bills without purchase orders;
- 8 staff in 5 roles, and 5 cost centres;
- 45 purchase orders with goods receipts, some delivered only in part;
- 3 invoices from before go-live, one of them already paid.

The purchase orders behind the eval emails are written out by hand, so each case is deliberate. The rest come from a fixed random seed. The books run on a fixed date (15 Dec 2026), so due dates, discounts and eval results never drift.

## Project layout

```
invoice_ap/
  config.py       finance rules and settings in one place
  models.py       master data, the model's output schema, reasons, roles, states and allowed transitions
  extract.py      the one model call: instructions, structured output, refusal and cut-off handling
  policy.py       the rules: supplier, duplicates, fraud signals, arithmetic, GST, three-way match, approval routes
  store.py        SQLite books: invoices, approvals with their checks, double-entry ledger, payment runs, metrics
  workflow.py     the state machine around the rules, hold release, the async worker
  seed.py         builds the demo books
  api.py          FastAPI webhook and staff endpoints
  signing.py      webhook signatures
  client.py       command line for the live demo
evals/            case specs, the rendered emails, the eval runner, saved results
tests/            71 deterministic tests
```

## What production would add

- **PDF invoices.** Most real invoices are PDF attachments, not email text. They would need text extraction or Claude's PDF input in front of the same schema and rules.
- **The real accounting system** behind the same store interface: supplier master, purchase orders, receipts, ledger and the bank's payment file format.
- **Daily FX rates.** Today a fixed rate converts other currencies to SGD; production would use the day's rate and book FX gains and losses on payment.
- **Named staff accounts** from single sign-on instead of a shared key plus `staff_id`, and a reviewed workflow for changing supplier bank details.
- **Sender checks** (SPF/DKIM, lookalike domains) before trusting who an email is from.
- **Postgres and a durable queue**, alerts on hold-queue growth and failure rate, and evals on real anonymised invoices on every change to the prompt, rules or model.

## Tech

Python · Anthropic API (Claude Haiku 5.5, structured outputs) · FastAPI · Pydantic · SQLite · asyncio · pytest
