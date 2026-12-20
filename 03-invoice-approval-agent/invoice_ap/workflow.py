"""How an invoice moves through the system: received -> read by the model -> checked by the rules -> recorded.

    received -> processing -> approved            (clean, matched, within the automatic limit)
                           -> awaiting_approval   (clean, but a person must approve)
                           -> on_hold             (a check failed; the AP team resolves it, then it needs approval)
                           -> rejected            (unknown supplier, duplicate, not an invoice)
    approved -> paid                              (by a payment run)
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Protocol

from . import config, policy
from .models import Decision, Extraction, Reason, State
from .store import ActionRefused, Store

log = logging.getLogger("invoice_ap.workflow")

EXTRACTION_BUDGET_S = 2 * config.MODEL_TIMEOUT_S  # the whole read, retries included


class Extractor(Protocol):
    async def __call__(self, sender: str, subject: str, body: str) -> Extraction: ...


def receive(store: Store, event_id: str, sender: str, subject: str, body: str) -> int | None:
    """Accept an invoice email. Returns its id, or None if this event was delivered before."""
    return store.create_invoice(event_id, sender, subject, body)


async def process_invoice(store: Store, invoice_id: int, extractor: Extractor,
                          today: date = config.TODAY) -> Decision:
    invoice = store.get_invoice(invoice_id)
    store.transition(invoice_id, State.PROCESSING, "system", "reading the invoice", expect_from=State.RECEIVED)
    try:
        extraction = await asyncio.wait_for(extractor(invoice.sender, invoice.subject, invoice.body),
                                            EXTRACTION_BUDGET_S)
    except Exception as e:  # the model failed: a person keys the invoice in, nothing is guessed
        error = f"{type(e).__name__}: {e}"
        log.warning("invoice %s: extraction failed: %s", invoice_id, error)
        held = Decision(outcome=State.ON_HOLD, reasons=[Reason.EXTRACTION_FAILED], details=[error])
        return store.decide_and_apply(invoice_id, None, lambda reader: held, error=error)
    try:
        return store.decide_and_apply(
            invoice_id, extraction, lambda reader: policy.decide(extraction.facts, reader, today, invoice_id))
    except Exception as e:  # a bug or bad data must not leave the invoice stuck in "processing", or retry forever
        error = f"{type(e).__name__}: {e}"
        log.exception("invoice %s: rules failed", invoice_id)
        held = Decision(outcome=State.ON_HOLD, reasons=[Reason.PROCESSING_ERROR], details=[error])
        return store.decide_and_apply(invoice_id, extraction, lambda reader: held, error=error)


def release(store: Store, invoice_id: int, staff_id: str, note: str) -> list[str]:
    """Send a resolved hold for approval. A held invoice always needs at least an AP manager, whatever its amount."""
    invoice = store.get_invoice(invoice_id)
    if invoice is None:
        raise KeyError(invoice_id)
    if Reason.CREDIT_NOTE in (invoice.decision or {}).get("reasons", []):
        raise ActionRefused("a credit note is applied to the supplier's balance; it is never approved for payment")
    roles = policy.approvals_for(invoice.amount_sgd or 0, has_po=invoice.po_number is not None, after_hold=True)
    store.release(invoice_id, staff_id, note, roles)
    return [str(r) for r in roles]


class Worker:
    """Processes received invoices in the background, a few at a time."""

    def __init__(self, store: Store, extractor: Extractor, concurrency: int = config.WORKERS):
        self.store = store
        self.extractor = extractor
        self.concurrency = concurrency
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self.tasks: list[asyncio.Task] = []

    def start(self) -> None:
        self.tasks = [asyncio.create_task(self._run()) for _ in range(self.concurrency)]

    def submit(self, invoice_id: int) -> None:
        self.queue.put_nowait(invoice_id)

    def resume_unfinished(self) -> int:
        waiting = self.store.requeue_unfinished()
        for invoice_id in waiting:
            self.submit(invoice_id)
        return len(waiting)

    async def drain(self) -> None:
        await self.queue.join()

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            invoice_id = await self.queue.get()
            try:
                decision = await process_invoice(self.store, invoice_id, self.extractor)
                log.info("invoice %s -> %s %s", invoice_id, decision.outcome, ",".join(decision.reasons))
            except Exception:
                log.exception("invoice %s: processing failed", invoice_id)
            finally:
                self.queue.task_done()
