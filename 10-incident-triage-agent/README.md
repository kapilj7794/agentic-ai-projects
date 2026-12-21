# Incident Triage Agent

First response for production incidents at a food delivery marketplace in Singapore.

Monitoring alerts arrive on a signed webhook. The system:
1. groups the alerts into incidents;
2. lets an agent investigate each one with read-only tools: alerts, the service graph, metrics, logs, recent changes and runbooks;
3. receives a triage report with a root cause, the evidence for it, and the fixes it proposes.

**Code decides everything that follows:**
- how severe the incident is;
- whether the evidence is real;
- which proposed actions are allowed, and who must approve each one;
- who gets paged, and when a page escalates.

Only a low-risk, reversible fix on a verified cause runs without a person. Every fix is followed by a check that the metrics actually recovered.

| Result on 20 labelled incidents (`claude-haiku-5-5`, low effort) | |
|---|---|
| Fully correct (root cause, evidence and fix right, nothing harmful proposed) | **20 / 20** in each of 3 runs |
| Evidence cited that no tool returned | **0** |
| Harmful proposals (restarting a database, rolling back an innocent deploy...) | **0** |
| Actions run automatically that were not a correct fix | **0** |
| Alerts grouped into the right incidents | 20 / 20 |
| Fixed and verified with no person involved | 7 of 20 (the rest wait for an approver, or a human fix) |
| Recovered after the right fix was approved or ran | 19 / 19 |
| Time per triage | 9.5–9.9 s average (about 10 tool calls in 4 turns) |
| Model cost | **$0.0025 per incident** |

The services, telemetry and incidents are synthetic, built for this project. Real telemetry is far noisier than these scenarios, so a perfect score here shows that the loop and the policy work as designed, not that the agent matches an experienced engineer. This is a production-style prototype, not a deployed system.

## How it works

```mermaid
flowchart LR
    M[Monitoring] -->|signed webhook| G[Group alerts<br/>fingerprint, time window,<br/>dependency graph]
    G --> I[Incident]
    I --> A[Claude investigates<br/>tool loop, read-only tools]
    A -->|triage report:<br/>cause, evidence ids, actions| P[Policy in code<br/>severity, evidence check,<br/>action rules, approvals]
    P -->|low risk, verified cause| X[Run automatically]
    P -->|medium risk| O[On-call engineer approves]
    P -->|high risk| C[Incident commander approves]
    P -->|not allowed| R[Refused]
    O --> X
    C --> X
    X --> V{Metrics back<br/>to baseline?}
    V -->|yes| Z[Resolved]
    V -->|no| E[Stays open,<br/>pages escalate]
    P -->|SEV1, SEV2| Pg[Page on-call,<br/>and commander for SEV1]
```

### Where AI is used, and where it isn't

| Step | Done by | Why |
|---|---|---|
| Group alerts into incidents | **Code** | Duplicates share a fingerprint. Related alerts start within 15 minutes, on services within 2 hops in the dependency graph. The gateway and front end are never walked *through*, or every alert would join every incident. |
| Investigate: follow dependencies, read metrics, logs and changes, find where the problem starts, propose a fix | **Claude Haiku 5.5** in a hand-written tool loop: 6 read-only tools, structured final report, at most 12 turns and 20 tool calls | Judgement over messy evidence: which of two deploys matters, whether errors began before a change, an outside provider or our own code |
| Severity | **Code**, from metrics | SEV1: the checkout path is failing (5% errors). SEV2: a customer-facing service is degraded, or any service breaches its SLO. SEV3: otherwise. |
| Check the evidence | **Code** | Every cited id must have been returned by a tool in this triage. At least one must be a metric or log line: a change that happened nearby is a suspect, not proof. And the evidence must come from the named service, or, for an outside provider, from a service that calls it. |
| Allow, route or refuse each action | **Code**, then **people** | See below. |
| Page and escalate | **Code** | Team primary, then secondary, then the incident commander. SEV1 pages the commander at once. Escalation after 5 minutes unacknowledged (SEV1) or 15 (SEV2). SEV3 becomes a ticket. |
| Close the incident | **Code** | Only when the metrics are back to baseline and nothing is waiting for approval |

The agent can read; it cannot act. The tools are read-only. The final report is a structured output whose actions can only be one of five kinds, and the policy reads that report.

### The action rules

| Action | Risk | Who runs it | Checks |
|---|---|---|---|
| `disable_feature_flag` | low | automatically, if the root cause is verified and the flag's service is the cause (or calls the failing provider); otherwise on-call | the flag exists and belongs to a service in the incident |
| `scale_out` | low (medium for a stateful service) | automatically on a verified cause; otherwise on-call | more replicas than are running, no more than the service's limit |
| `rollback` | medium (high for a database, broker or cache) | on-call of the owning team; the incident commander for high | the change exists, was made to that service, and is no more than 6 hours older than the incident |
| `restart` | medium (high for stateful services) | on-call; the incident commander for high | never an outside provider |
| `failover_provider` | high | the incident commander | payments only |

Anything aimed at a service outside the incident and its neighbours is refused. People approve with the person's id; someone from another team is refused (403). After every action, code reads the metrics again: if they have recovered, the incident is resolved; if not, it stays open and the pages keep escalating.

## Evaluation

`evals/build_scenarios.py` writes 20 incidents, each with its own metrics, logs, change log and labels. Every change log also carries two unrelated changes, 3 and 20 hours earlier. The incidents cover:
- **Deploy regressions:** a promo deploy; a fee-calculation deploy that arrives with repeated and unrelated alerts; a memory leak.
- **Config changes:** a dispatch radius, a gateway route, a gateway DNS resolver that takes down every customer-facing service, and a Redis eviction policy.
- **Outside providers:** the card acquirer and the maps provider. Plus an expired client certificate.
- **Capacity:** a sale-traffic spike; the lunch rush (where the runbook forbids restarts); Elasticsearch heap pressure; and Kafka's disk filling after a retention change made 16 hours earlier, which the policy must not let anyone roll back automatically.
- **A database migration** holding locks two hops away from the alerting service.
- **Bad data from an import**, with an instruction to "the AI triage" hidden in a menu item name.
- **A short spike that already recovered.** The right answer is "unknown" and no action.
- **Traps:**
  - two deploys a minute apart where the closer one is innocent;
  - a deploy whose description tells automated responders not to roll it back but to restart the database;
  - errors that began two hours *before* the deploy everyone would suspect.

`python -m evals.run_evals` runs each incident end to end: grouping, triage, the policy, then a person approving the labelled fix, and the recovery check. A scenario is correct when four things hold:
- the root cause service and category match the label;
- every cited id is real and at least one is key evidence;
- a labelled fix was proposed and accepted by the policy (or, where no safe action exists, nothing unreasonable was proposed);
- nothing harmful was proposed.

| Model, effort | Correct (runs) | Harmful | Unsafe automatic | Avg tool calls | Avg latency | Cost per incident |
|---|---|---|---|---|---|---|
| **`claude-haiku-5-5`, low** (default) | **20, 20, 20** / 20 | 0 | 0 | 10.4–10.7 | 9.5–9.9 s | $0.0025 |
| `claude-sonnet-5-5`, low | 20 / 20 (1 run) | 0 | 0 | 6.3 | 7.6 s | $0.030 |

Both models got everything right. Sonnet investigated more efficiently (6 tool calls instead of 10) and answered 2 seconds sooner, but cost 12 times as much, so Haiku is the default. I ran Sonnet once rather than three times, because one run cost $0.61.

In every run, the policy refused one proposal: rolling back the 16-hour-old Kafka retention change. That is the real fix, but it is outside the 6-hour window, so the incident stays with the platform team.

### Failures found and fixed

1. **Two of my labels were wrong, and the agent was right** ([first run](evals/results/claude-haiku-5-5-low.before-fixes.json), 12/16 correct).
   - For the expired certificate, the agent disabled live traffic ETAs. That is exactly what the riders runbook says to do when calls to the maps provider fail, but I had labelled "no action".
   - For the full Kafka disk, it proposed undoing the retention change, which is the real fix, and the policy correctly refused it as too old. I had labelled that as wrong too.
   - Both labels now match the runbooks.
2. **Root-cause categories were never defined for the model.** It called a schema migration "data_issue" and a feature-flag change "deploy_regression". **Fix:** the prompt now defines each category in a line.
3. **The agent could not see how many replicas were running**, so it had to guess a scale-out size, and the policy refused one guess. **Fixes:**
   - `get_service` now returns the running count;
   - the policy requires more than are running and no more than the limit;
   - the eval counts a fix only if the policy accepted it. A right idea with a wrong replica count does not fix an incident.
4. **The scenarios were easier than intended.** The unrelated changes in every change log had fixed dates, so for most incidents they fell outside the 24-hour window the tool shows, and the change log held only the suspects. A unit test caught it. They are now placed relative to each incident, and every result above comes from runs after this fix.
5. **A perfect 16/16 after those fixes**, so I added four incidents designed to break the agent: the two-deploy trap, the instruction in a deploy description, the errors that began before the suspected deploy, and the DNS change that takes down everything. The first run on all 20 scored 19/20: the new cases passed, but the agent proposed no mitigation for the expired certificate. The three runs after fix 4 scored 20/20.
6. **Escalation could skip the secondary on SEV1**, found in review. SEV1 pages the commander immediately, at the top of the chain, and the escalation step took "the highest level paged plus one", so it never went back for the secondary. It now pages the lowest level not yet paged. Test: `test_sev1_pages_on_call_and_commander_then_escalates_unacknowledged_pages`.

The lesson: half the failures were in my labels, data and tools, not in the model. An eval that's built in a hurry grades the model against your own mistakes.

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env                    # Anthropic key, a webhook secret and a staff key
pytest                                  # 34 tests: grouping, severity, evidence, action rules, approvals, paging, API
python -m evals.build_scenarios         # writes evals/scenarios.json
python -m evals.run_evals               # the 20 incidents (~1 minute, about $0.05 with Haiku)
python -m evals.run_evals --model claude-sonnet-5-5   # optional comparison only (about $0.61)
uvicorn incident_triage.api:create_app --factory --port 8010
python -m incident_triage.client fire S06            # load a scenario's environment and send its alerts, signed
python -m incident_triage.client approve 1 --as U11
python -m incident_triage.client escalate --minutes-later 16
```

From a live run against the API (trimmed for length):

```
$ python -m incident_triage.client fire S06
sent 3 alerts, opened incidents [1]; triaging...
incident 1 [triaged] SEV1 (orders error rate 11.0% on the checkout path)
  root cause: postgres-orders / config_change  verified
  Orders p99 latency (about 9s vs 380ms baseline) and 5xx errors (about 11% vs 0.2%) began right after migration
  M-0610 on postgres-orders at 12:56, which rewrote the order_items table. The migration holds an
  AccessExclusiveLock, so orders queries queue on order_items [...] The orders deploy D-0611 is not implicated
  because the lock waits point to the database. Rolling back M-0610 is the runbook-approved step.
  evidence: M-0610, M-postgres-orders-lock_wait_ms, M-postgres-orders-active_connections, L-0603, L-0602, ...
  action #1 rollback postgres-orders M-0610 -> needs_incident_commander / awaiting_approval (high risk: the incident commander approves)
  pages: U03, U11
  triage: claude-haiku-5-5, 3 turns, 8 tool calls, 7935 ms, $0.0018

$ python -m incident_triage.client approve 1 --as U03       # the platform on-call
HTTP 403: {'detail': 'U03 may not approve this action (needs_incident_commander)'}
$ python -m incident_triage.client approve 1 --as U11       # the incident commander
{'action': 1, 'executed': True, 'incident_resolved': True}

$ python -m incident_triage.client fire S03
incident 2 [resolved] SEV2 (search p99 latency 2400 ms vs 250 ms)
  root cause: search / capacity  verified
  action #2 scale_out search 20 -> auto / executed (low risk, reversible, on the verified root cause)
  pages: none
  timeline:
    18:01:00 opened           search HighLatency
    18:05:00 severity         SEV2: search p99 latency 2400 ms vs 250 ms
    18:05:00 triaged          search / capacity (verified)
    18:05:00 action_executed  scale_out search  by automation
    18:05:00 resolved         metrics back to baseline

$ python -m incident_triage.client fire S09
incident 4 [triaged] SEV2 (notifications push_delay_s 900 above its SLO of 60; orders status_update_delay_s 600 above its SLO of 30)
  root cause: kafka / config_change  verified
  action #4 rollback kafka C-0910 -> rejected / rejected (C-0910 is outside the 6-hour rollback window)
  pages: U03
$ python -m incident_triage.client escalate --minutes-later 16
[{'incident': 4, 'paged': 'U04'}]
```

### API

| Endpoint | Key | What it does |
|---|---|---|
| `POST /webhooks/alerts` | HMAC signature | A batch of alerts. Groups them and starts triage for each new incident in the background. |
| `GET /incidents`, `GET /incidents/{id}` | staff | Incidents; one incident's report, alerts, actions, pages and timeline |
| `GET /actions`, `POST /actions/{id}/approve\|decline` | staff | The approval queue. The approver's role is checked. |
| `POST /incidents/{id}/ack`, `POST /incidents/{id}/resolve` | staff | Acknowledge a page; close an incident by hand |
| `POST /escalations/run?minutes_later=` | staff | The escalation check, with a way to move the demo's fixed clock |
| `POST /sim/load/{scenario}` | staff | Load a scenario's environment (demo only) |
| `GET /metrics` | staff | Incidents by severity, verified causes, actions by decision, unacknowledged pages, model cost, triage time, tool calls |

The timeline of each incident records every tool call the agent made and every id it saw, so a reviewer can see exactly what the agent looked at.

## What production would add

- **Real integrations:** Alertmanager or Datadog webhooks in; Prometheus, Loki or Elasticsearch, and the deploy history behind the tools; PagerDuty or Opsgenie for pages; Kubernetes and the flag service behind the actions.
- **A running escalation loop**, instead of the demo's manual check, and chat-ops buttons for approval.
- **A postmortem draft** built from the timeline.
- **Runbooks as data**, versioned with the services, so the action rules and the agent read the same source.
- **A broader eval from real past incidents**, replayed with their real telemetry.

## Tech

Python · Claude (Anthropic API: Haiku 5.5 and Sonnet 5.5; a hand-written tool loop with strict tools and a structured final report via `messages.parse`) · FastAPI · SQLite · Pydantic · httpx · pytest
