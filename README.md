# Agentic AI Projects

Hands-on projects building AI agents and multi-agent systems, from simple LLM pipelines up to autonomous agents with tools, memory and MCP integrations.

## Projects

| # | Project | Description | Stack |
|---|---|---|---|
| 01 | [LLM Chaining Pipelines](01-llm-chaining-pipelines/) | Multi-step LLM workflows with model routing and LLM-as-a-judge evaluation; designs agentic solutions for real business pain points | Python, OpenAI API |
| 02 | [Refund Ops Agent](02-refund-ops-agent/) | Handles an online store's refund, cancellation and delivery emails end to end: signed webhook, async worker, tool-using triage agent, refund policy in code, guarded refunds, human approval queue, monitoring. 30/30 correct with 0 unsafe actions on a labelled eval set | Python, OpenAI Agents SDK, FastAPI, SQLite |

More projects are on the way, covering tool-using agents, multi-agent orchestration (OpenAI Agents SDK, CrewAI, LangGraph) and MCP.

## Running the projects

Each project folder has its own `README.md`, `requirements.txt` and `.env.example`. API keys go in a local `.env` file, which is git-ignored and never committed.
