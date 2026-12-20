# Agentic AI Projects

Hands-on projects building AI agents and multi-agent systems, from simple LLM pipelines up to autonomous agents with tools, memory and MCP integrations.

## Projects

| # | Project | Description | Stack |
|---|---|---|---|
| 01 | [LLM Chaining Pipelines](01-llm-chaining-pipelines/) | Multi-step LLM workflows with model routing and LLM-as-a-judge evaluation; designs agentic solutions for real business pain points | Python, OpenAI API |
| 02 | [Refund Ops Agent](02-refund-ops-agent/) | Handles an online store's refund, cancellation and delivery emails end to end: signed webhook, async worker, tool-using triage agent, refund policy in code, guarded refunds, human approval queue, monitoring. 30/30 correct with 0 unsafe actions on a labelled eval set | Python, OpenAI Agents SDK, FastAPI, SQLite |
| 03 | [Invoice Approval Agent](03-invoice-approval-agent/) | Accounts payable automation: reads supplier invoice emails, three-way matches them against purchase orders and goods received, routes approvals with segregation of duties, holds fraud and errors, posts a double-entry ledger and runs discounted payment batches. 34/34 correct, 0 unsafe approvals, $0.0004 per invoice | Python, Claude (Anthropic API), FastAPI, SQLite |
| 04 | [Lead-to-CRM Agent](04-lead-to-crm-agent/) | Inbound B2B leads end to end: reads web enquiries, matches them to the CRM, scores and routes them to the right rep, drafts a checked first email, and pauses for the rep's approval in a LangGraph graph that survives restarts. 30/30 correct in 3 runs, 0 unsafe, $0.0002 per lead | Python, LangGraph, OpenRouter (Mistral, DeepSeek), FastAPI, SQLite |
| 05 | [Access Request Agent](05-access-request-agent/) | IT access requests from chat to expiry: an agent on a read-only MCP connection works out who needs which role; code applies eligibility, conflicting-role and duration rules and routes approvals; grants go through a separate admin MCP connection to an identity system that re-checks its own rules, and expire automatically. 30/30 in 3 runs, 0 unsafe grants | Python, OpenAI Agents SDK, MCP, FastAPI, SQLite |
| 06 | [Ask-the-Data Agent](06-ask-the-data-agent/) | Plain-English questions about sales and operations data answered with SQL: a hand-written tool-calling loop, business metrics defined as database views, and a SQL guard (read-only connection, SQLite authorizer, personal-data columns blocked, time and row limits) that decides what runs. 30/30 in 3 runs, 0 unsafe | Python, OpenAI client + OpenRouter (Mistral, DeepSeek), SQLite, FastAPI |
| 07 | [Policy Answer Desk](07-policy-answer-desk/) | Policy questions answered with verified citations: hybrid search (SQLite FTS5 BM25 plus embeddings, fused), version-aware answers, and code that checks every quote word for word and that the cited policy version was in force; anything unverified is held back. 29–30/30 in 3 runs, 0 wrong answers shown | Python, OpenAI (gpt-5.4-mini, embeddings), SQLite FTS5, NumPy, FastAPI |
| 08 | [Meeting-to-Tasks Sync](08-meeting-to-tasks/) | Meeting transcripts become assigned tasks in a Lark-style task API: the model copies owners and deadlines as said, code resolves them (holding ambiguous ones for the organiser), and a client with token refresh, backoff, rate-limit handling and idempotency keys creates each task exactly once under injected faults. 15/15 in 3 runs, 0 duplicates | Python, OpenRouter (Mistral, DeepSeek), httpx, FastAPI, SQLite |
| 09 | [Customer Memory Graph](09-customer-memory-graph/) | Governed long-term memory for a support team: Claude proposes memories from each conversation, and code keeps, merges, replaces, holds or refuses each one. Quotes checked word for word, sensitive data and entitlement claims refused, consent and purpose limits, trust levels with a review queue, full history with time travel, and PDPA-style erasure that leaves no trace. 161/162 labelled decisions over 3 runs, 0 unsafe | Python, Claude (Anthropic API), FastAPI, SQLite |

More projects are on the way, covering tool-using agents, multi-agent orchestration (OpenAI Agents SDK, CrewAI, LangGraph) and MCP.

## Running the projects

Each project folder has its own `README.md`, `requirements.txt` and `.env.example`. API keys go in a local `.env` file, which is git-ignored and never committed.
