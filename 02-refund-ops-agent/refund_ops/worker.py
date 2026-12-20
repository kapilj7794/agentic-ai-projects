"""Async worker: processes queued tickets concurrently, with a timeout per attempt and retries with backoff.

A ticket that keeps failing is escalated to a person with the error attached. Nothing is silently dropped.
"""

from __future__ import annotations

import asyncio
import logging

from . import config
from .models import State
from .store import Store
from .workflow import Extractor, process_ticket, record_failure

log = logging.getLogger("refund_ops.worker")


class Worker:
    def __init__(
        self,
        store: Store,
        extractor: Extractor,
        concurrency: int = config.WORKERS,
        timeout_s: float = config.TICKET_TIMEOUT_S,
        max_attempts: int = config.MAX_ATTEMPTS,
        backoff_s: float = config.RETRY_BACKOFF_S,
    ):
        self.store = store
        self.extractor = extractor
        self.concurrency = concurrency
        self.timeout_s = timeout_s
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []

    def submit(self, ticket_id: int) -> None:
        self.queue.put_nowait(ticket_id)

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._run(), name=f"worker-{n}") for n in range(self.concurrency)]

    def resume_unfinished(self) -> int:
        """After a restart, queue tickets that were received or mid-processing when the process stopped."""
        pending = self.store.tickets([State.RECEIVED, State.PROCESSING])
        for ticket in pending:
            if ticket.state == State.PROCESSING:
                self.store.transition(ticket.id, State.RECEIVED, "requeued after restart")
            self.submit(ticket.id)
        return len(pending)

    async def drain(self) -> None:
        await self.queue.join()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            ticket_id = await self.queue.get()
            try:
                await self._handle(ticket_id)
            except Exception:  # never let one ticket kill the worker
                log.exception("ticket %s: unexpected error", ticket_id)
            finally:
                self.queue.task_done()

    async def _handle(self, ticket_id: int) -> None:
        for attempt in range(1, self.max_attempts + 1):
            try:
                state = await asyncio.wait_for(
                    process_ticket(self.store, ticket_id, self.extractor), timeout=self.timeout_s
                )
                log.info("ticket %s -> %s (attempt %s)", ticket_id, state, attempt)
                return
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                final = attempt == self.max_attempts
                log.warning("ticket %s attempt %s failed: %s%s", ticket_id, attempt, error,
                            " (escalating)" if final else "")
                record_failure(self.store, ticket_id, error, final)
                if not final:
                    await asyncio.sleep(self.backoff_s * 2 ** (attempt - 1))
