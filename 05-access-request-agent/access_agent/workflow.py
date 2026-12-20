"""How a request moves: received -> planning (agent) -> rules -> provisioned / awaiting approval / needs info / rejected.

The workflow talks to the identity system through the admin MCP connection; the agent only ever holds the
read-only one. Granting happens here, after the rules and any approvals, never inside the agent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import date
from pathlib import Path

from agents.mcp import MCPServerStdio

from . import config, policy
from .identity import GrantRefused, Identity
from .models import AgentFailed, Decision, Reason, State
from .store import ActionRefused, Store

log = logging.getLogger("access_agent.workflow")


def mcp_server(mode: str, db: Path | str = config.IDENTITY_DB, today: date = config.TODAY) -> MCPServerStdio:
    """The identity MCP server as a subprocess, in read mode (for the agent) or admin mode (for the workflow)."""
    return MCPServerStdio(name=f"identity-{mode}", cache_tools_list=True, client_session_timeout_seconds=30, params={
        "command": sys.executable,
        "args": ["-m", "access_agent.mcp_server", "--mode", mode, "--db", str(db), "--today", today.isoformat()],
        "cwd": str(config.PROJECT_DIR)})


class McpIdentity:
    """The identity system's admin tools, called over MCP."""

    def __init__(self, server: MCPServerStdio):
        self.server = server

    async def _call(self, tool: str, **args):
        result = await self.server.call_tool(tool, args)
        if getattr(result, "structuredContent", None):
            value = result.structuredContent
            return value["result"] if set(value) == {"result"} else value
        texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
        return json.loads(texts[0]) if len(texts) == 1 else [json.loads(t) for t in texts]

    async def person_by_email(self, email: str) -> dict | None:
        person = await self._call("person_by_email", email=email)
        return None if "error" in person else person

    async def context(self, person_ids: list[str]) -> dict:
        return await self._call("policy_context", person_ids=[p for p in person_ids if p])

    async def grant(self, person_id: str, role_id: str, expires_on: str, request_ref: str) -> dict:
        return await self._call("grant_role", person_id=person_id, role_id=role_id, expires_on=expires_on,
                                request_ref=request_ref)

    async def revoke(self, person_id: str, role_id: str, why: str) -> dict:
        return await self._call("revoke_role", person_id=person_id, role_id=role_id, why=why)

    async def revoke_expired(self, as_of: str) -> list[dict]:
        return await self._call("revoke_expired", as_of=as_of)


class LocalIdentity:
    """The same interface, calling the identity system in-process. Used by the tests."""

    def __init__(self, identity: Identity):
        self.identity = identity

    async def person_by_email(self, email: str) -> dict | None:
        return self.identity.person_by_email(email)

    async def context(self, person_ids: list[str]) -> dict:
        i = self.identity
        people = {pid: i.person(pid) for pid in person_ids if pid}
        return {"people": people, "access": {pid: i.access(pid) for pid in people if people[pid]}, "roles": i.roles(),
                "systems": i.systems(), "conflicts": i.conflicts(), "security_lead": i.security_lead()}

    async def grant(self, person_id: str, role_id: str, expires_on: str, request_ref: str) -> dict:
        try:
            return self.identity.grant(person_id, role_id, expires_on, request_ref)
        except GrantRefused as e:
            return {"granted": False, "error": str(e)}

    async def revoke(self, person_id: str, role_id: str, why: str) -> dict:
        return self.identity.revoke(person_id, role_id, why)

    async def revoke_expired(self, as_of: str) -> list[dict]:
        return self.identity.revoke_expired(as_of)


async def apply_access(identity, request_id: int, d: Decision) -> str | None:
    """Make the identity change a decision calls for. Returns an error, or None. All or nothing per request."""
    ref = f"REQ-{request_id}"
    if d.action == "revoke":
        for role_id in d.already_held:
            await identity.revoke(d.target_id, role_id, f"removed on request {ref}")
        return None
    done = []
    for g in d.grants:
        result = await identity.grant(d.target_id, g.role_id, g.expires_on, ref)
        if not result.get("granted"):
            for role_id in done:  # undo this request's earlier grants: never leave half of a request in place
                await identity.revoke(d.target_id, role_id, f"rolled back: {ref} was refused")
            return result.get("error", "refused")
        done.append(g.role_id)
    return None


async def process(store: Store, request_id: int, agent, identity, today: date = config.TODAY) -> Decision:
    req = store.get(request_id)
    store.transition(request_id, State.PLANNING, "system", "planning", expect_from=State.RECEIVED)

    def finish(d: Decision, note: str, **fields) -> Decision:
        store.transition(request_id, d.outcome, "system", note, decision=d.model_dump_json(), target_id=d.target_id, **fields)
        return d

    requester = await identity.person_by_email(req.sender)
    if requester is None:  # identity comes from the chat platform's sign-in, never from the message text
        return finish(Decision(outcome=State.REJECTED, reasons=[Reason.UNKNOWN_REQUESTER],
                               details=[f"{req.sender} is not in the directory"]), "unknown requester")
    if requester["status"] != "active":
        return finish(Decision(outcome=State.REJECTED, reasons=[Reason.REQUESTER_INACTIVE]), "requester has left",
                      requester_id=requester["id"])
    try:
        result = await asyncio.wait_for(agent.plan(requester, req.text, request_id), config.AGENT_TIMEOUT_S)
    except (AgentFailed, asyncio.TimeoutError) as e:
        log.warning("request %s: agent failed: %s", request_id, e)
        return finish(Decision(outcome=State.NEEDS_REVIEW, reasons=[Reason.AGENT_FAILED], details=[str(e)]),
                      "agent failed", requester_id=requester["id"], error=str(e))
    usage = dict(requester_id=requester["id"], plan=result.plan.model_dump_json(), model=result.model,
                 input_tokens=result.input_tokens, output_tokens=result.output_tokens, tool_calls=result.tool_calls,
                 latency_ms=result.latency_ms)
    try:
        ctx = await identity.context([requester["id"], result.plan.target_person_id])
        d = policy.decide(result.plan, requester, ctx, req.text, today)
        if d.outcome in (State.PROVISIONED, State.REVOKED):
            error = await apply_access(identity, request_id, d)
            if error:
                d = d.model_copy(update=dict(outcome=State.REJECTED, reasons=[Reason.PROVISIONING_REFUSED], details=[error]))
    except Exception as e:  # a bug or bad data must not leave the request stuck in "planning"
        log.exception("request %s: rules failed", request_id)
        d = Decision(outcome=State.NEEDS_REVIEW, reasons=[Reason.PROCESSING_ERROR], details=[str(e)])
    note = ", ".join(d.reasons) or ("needs approval from " + ", ".join(a.person_id for a in d.approvers) if d.approvers
                                    else d.outcome)
    return finish(d, note, **usage)


async def approve(store: Store, identity, request_id: int, approver_id: str, note: str = "") -> State:
    pending = store.record_approval(request_id, approver_id, "approve", note)
    if pending:
        return State.AWAITING_APPROVAL
    req = store.get(request_id)
    d = Decision.model_validate(req.decision)
    error = await apply_access(identity, request_id, d)
    if error:
        store.transition(request_id, State.REJECTED, "system", f"{Reason.PROVISIONING_REFUSED}: {error}",
                         expect_from=State.AWAITING_APPROVAL)
        return State.REJECTED
    store.transition(request_id, State.PROVISIONED, approver_id, "all approvals given; access granted",
                     expect_from=State.AWAITING_APPROVAL)
    return State.PROVISIONED


async def reject(store: Store, request_id: int, approver_id: str, note: str) -> State:
    if not note.strip():
        raise ActionRefused("a rejection needs a note for the requester")
    store.record_approval(request_id, approver_id, "reject", note)
    store.transition(request_id, State.REJECTED, approver_id, f"{Reason.APPROVER_REJECTED}: {note}",
                     expect_from=State.AWAITING_APPROVAL)
    return State.REJECTED


class Worker:
    """Processes received requests in the background, a few at a time."""

    def __init__(self, store: Store, agent, identity, concurrency: int = config.WORKERS):
        self.store, self.agent, self.identity = store, agent, identity
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self.concurrency = concurrency
        self.tasks: list[asyncio.Task] = []

    def start(self) -> None:
        self.tasks = [asyncio.create_task(self._run()) for _ in range(self.concurrency)]

    def submit(self, request_id: int) -> None:
        self.queue.put_nowait(request_id)

    def resume_unfinished(self) -> int:
        waiting = self.store.requeue_unfinished()
        for request_id in waiting:
            self.submit(request_id)
        return len(waiting)

    async def drain(self) -> None:
        await self.queue.join()

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            request_id = await self.queue.get()
            try:
                d = await process(self.store, request_id, self.agent, self.identity)
                log.info("request %s -> %s %s", request_id, d.outcome, ",".join(d.reasons))
            except Exception:
                log.exception("request %s failed", request_id)
            finally:
                self.queue.task_done()
