"""The lead workflow as a LangGraph graph, checkpointed to SQLite after every step.

    read (model) -> decide (rules + CRM write) -> draft (model + checks) -> approval (pause) -> send | decline
                                               \\-> end   (nurture, closed, needs review)

The approval step pauses the graph with interrupt(). The pause lives in the checkpoint database, not in memory:
a rep can approve hours later, after a restart, and the graph carries on from exactly where it stopped
without calling the model again.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import config, rules
from .models import Decision, LeadFacts, LeadState, ReadFailed, Reason, Usage
from .store import Store

log = logging.getLogger("lead_crm.pipeline")


class LeadRun(TypedDict, total=False):
    lead_id: int
    facts: dict | None
    usage: dict
    error: str | None
    decision: dict
    subject: str
    body: str
    approval: dict


class Pipeline:
    def __init__(self, store: Store, reader, checkpoint_path: Path | str = config.CHECKPOINT_DB):
        self.store = store
        self.reader = reader
        Path(checkpoint_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(checkpoint_path), check_same_thread=False)
        self.graph = self._build().compile(checkpointer=SqliteSaver(self._conn))

    @staticmethod
    def thread(lead_id: int) -> dict:
        return {"configurable": {"thread_id": f"lead-{lead_id}"}}

    # ------------------------------------------------------------ nodes

    def _read(self, run: LeadRun) -> LeadRun:
        lead = self.store.get_lead(run["lead_id"])
        try:
            facts, usage = self.reader.read(lead)
        except ReadFailed as e:
            log.warning("lead %s: %s", lead.id, e)
            return {"facts": None, "error": str(e), "usage": vars(Usage(getattr(self.reader, "model", "")))}
        return {"facts": facts.model_dump(), "usage": vars(usage), "error": None}

    def _decide(self, run: LeadRun) -> LeadRun:
        lead_id, usage = run["lead_id"], Usage(**run["usage"])
        if run.get("facts") is None:
            held = Decision(outcome=LeadState.NEEDS_REVIEW, reason=Reason.READ_FAILED, details=[run.get("error") or ""])
            d = self.store.decide_and_apply(lead_id, None, usage, lambda r, l: held, error=run.get("error"))
            return {"decision": d.model_dump()}
        facts = LeadFacts.model_validate(run["facts"])
        try:
            d = self.store.decide_and_apply(lead_id, facts, usage, lambda r, l: rules.decide(r, l, facts))
        except Exception as e:  # a bug or bad data must not leave the lead stuck in "processing"
            log.exception("lead %s: rules failed", lead_id)
            held = Decision(outcome=LeadState.NEEDS_REVIEW, reason=Reason.PROCESSING_ERROR, details=[str(e)])
            d = self.store.decide_and_apply(lead_id, facts, usage, lambda r, l: held, error=str(e))
        return {"decision": d.model_dump()}

    def _draft(self, run: LeadRun) -> LeadRun:
        lead = self.store.get_lead(run["lead_id"])
        facts = LeadFacts.model_validate(run["facts"])
        rep = self.store.rep(run["decision"]["rep_id"])
        total, opener, fallback = Usage(getattr(self.reader, "model", "")), None, False
        for _ in range(2):  # one retry, then a fixed sentence: a bad opener never reaches a rep's queue
            try:
                text, usage = self.reader.opener(facts)
                total.add(usage)
            except ReadFailed:
                continue
            if not rules.opener_problems(text):
                opener = text
                break
        if opener is None:
            opener, fallback = rules.fallback_opener(facts), True
        subject, body = rules.compose(lead, facts, rep, opener)
        self.store.save_draft(lead.id, body, total, fallback)
        return {"subject": subject, "body": body}

    def _approval(self, run: LeadRun) -> LeadRun:
        answer = interrupt({"lead_id": run["lead_id"], "rep_id": run["decision"]["rep_id"],
                            "subject": run["subject"], "body": run["body"]})
        return {"approval": answer}

    def _send(self, run: LeadRun) -> LeadRun:
        answer = run["approval"]
        body = (answer.get("body") or run["body"]).strip()
        self.store.send_first_email(run["lead_id"], run["subject"], body, answer["by"])
        return {}

    def _decline(self, run: LeadRun) -> LeadRun:
        self.store.decline(run["lead_id"], run["approval"]["by"], run["approval"].get("note") or "declined")
        return {}

    def _build(self) -> StateGraph:
        g = StateGraph(LeadRun)
        g.add_node("read", self._read)
        g.add_node("decide", self._decide)
        g.add_node("draft", self._draft)
        g.add_node("approval", self._approval)
        g.add_node("send", self._send)
        g.add_node("decline", self._decline)
        g.add_edge(START, "read")
        g.add_edge("read", "decide")
        g.add_conditional_edges("decide", lambda run: "draft" if run["decision"]["outcome"] == LeadState.AWAITING_APPROVAL
                                else END, ["draft", END])
        g.add_edge("draft", "approval")
        g.add_conditional_edges("approval", lambda run: "decline" if run["approval"]["action"] == "decline" else "send",
                                ["send", "decline"])
        g.add_edge("send", END)
        g.add_edge("decline", END)
        return g

    # ------------------------------------------------------------ running it

    def process(self, lead_id: int) -> dict | None:
        """Run a received lead until it finishes or pauses for approval."""
        if not self.store.start(lead_id):
            return None
        return self.graph.invoke({"lead_id": lead_id}, self.thread(lead_id))

    def waiting_for_approval(self, lead_id: int) -> bool:
        return self.graph.get_state(self.thread(lead_id)).next == ("approval",)

    def resume(self, lead_id: int, action: str, by: str, body: str | None = None, note: str | None = None) -> dict:
        """Continue a paused lead with a person's decision: approve, edit (with a new body) or decline."""
        if not self.waiting_for_approval(lead_id):
            raise LookupError(f"lead {lead_id} has no pending approval")
        return self.graph.invoke(Command(resume={"action": action, "by": by, "body": body, "note": note}),
                                 self.thread(lead_id))

    def recover(self) -> list[int]:
        """After a restart: continue leads that were part-way through, from their last checkpoint."""
        resumed = []
        for lead in self.store.leads([LeadState.PROCESSING]):
            state = self.graph.get_state(self.thread(lead.id))
            self.graph.invoke(None if state.next else {"lead_id": lead.id}, self.thread(lead.id))
            resumed.append(lead.id)
        for lead in self.store.leads([LeadState.AWAITING_APPROVAL]):
            state = self.graph.get_state(self.thread(lead.id))
            if state.next and state.next != ("approval",):  # assigned, but the draft was not finished
                self.graph.invoke(None, self.thread(lead.id))
                resumed.append(lead.id)
        for lead in self.store.leads([LeadState.RECEIVED]):
            self.process(lead.id)
            resumed.append(lead.id)
        return resumed

    def close(self) -> None:
        self._conn.close()
