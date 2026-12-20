"""HTTP API: the signed webhook the mail provider calls with each invoice email, and endpoints for the AP team.

Run:  uvicorn invoice_ap.api:app --port 8000
"""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from datetime import date

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import config, workflow
from .models import State
from .signing import sign, signature_ok  # noqa: F401  (sign is re-exported for callers that sign requests)
from .store import ActionRefused, InvalidTransition, Store
from .workflow import Extractor, Worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class InvoiceEmail(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    sender: str = Field(min_length=3, max_length=320)
    subject: str = Field(default="", max_length=500)
    body: str = Field(min_length=1, max_length=50_000)


class StaffAction(BaseModel):
    staff_id: str = Field(min_length=1, max_length=20)
    note: str = Field(default="", max_length=2000)


class PaymentRun(BaseModel):
    run_date: date = config.TODAY
    horizon_days: int = Field(default=config.PAYMENT_HORIZON_DAYS, ge=0, le=60)


def create_app(store: Store | None = None, extractor: Extractor | None = None, *, start_worker: bool = True,
               webhook_secret: str = config.WEBHOOK_SECRET, staff_key: str = config.STAFF_API_KEY) -> FastAPI:
    store = store or Store(config.DB_PATH)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker = None
        if start_worker:
            if extractor is None:
                from .extract import ClaudeExtractor  # imported here so tests never need the model client
                worker = Worker(store, ClaudeExtractor())
            else:
                worker = Worker(store, extractor)
            worker.start()
            resumed = worker.resume_unfinished()
            if resumed:
                logging.getLogger("invoice_ap.api").info("requeued %s unfinished invoices", resumed)
        app.state.worker = worker
        yield
        if worker:
            await worker.stop()

    app = FastAPI(title="Invoice Approval Agent", lifespan=lifespan)
    app.state.worker = None

    def staff_only(x_api_key: str = Header(default="")) -> None:
        if not staff_key or not hmac.compare_digest(x_api_key, staff_key):
            raise HTTPException(401, "staff API key required")

    def found(invoice_id: int):
        invoice = store.get_invoice(invoice_id)
        if invoice is None:
            raise HTTPException(404, "no such invoice")
        return invoice

    def view(invoice_id: int) -> dict:
        inv = found(invoice_id)
        return {
            "id": inv.id, "state": inv.state, "supplier_id": inv.supplier_id, "invoice_number": inv.invoice_number,
            "invoice_date": inv.invoice_date, "due_date": inv.due_date, "currency": inv.currency, "total": inv.total,
            "amount_sgd": inv.amount_sgd, "po_number": inv.po_number, "cost_centre": inv.cost_centre,
            "decision": inv.decision, "approvals_required": inv.approvals_required,
            "approvals": store.approvals(inv.id), "events": store.events(inv.id), "error": inv.error,
            "model": inv.model, "latency_ms": inv.latency_ms,
            "tokens": {"input": inv.input_tokens, "output": inv.output_tokens},
            "payments": store.payments_for(inv.id), "journal": store.journal(f"INV-{inv.id}"),
        }

    @app.post("/webhooks/invoices")
    async def receive_invoice(request: Request, x_signature: str = Header(default="")):
        raw = await request.body()
        if not signature_ok(raw, x_signature, webhook_secret):
            raise HTTPException(401, "bad signature")
        try:
            email = InvoiceEmail.model_validate_json(raw)
        except ValidationError as e:
            raise HTTPException(422, e.errors(include_url=False, include_context=False)) from None
        invoice_id = workflow.receive(store, email.event_id, email.sender, email.subject, email.body)
        if invoice_id is None:
            existing = store.invoice_by_event(email.event_id)
            return JSONResponse({"status": "duplicate", "invoice_id": existing.id if existing else None}, 200)
        if app.state.worker:
            app.state.worker.submit(invoice_id)
        return JSONResponse({"status": "accepted", "invoice_id": invoice_id}, 202)

    @app.get("/invoices/{invoice_id}", dependencies=[Depends(staff_only)])
    def get_invoice(invoice_id: int):
        return view(invoice_id)

    @app.get("/queues/approvals", dependencies=[Depends(staff_only)])
    def approval_queue():
        out = []
        for inv in store.invoices([State.AWAITING_APPROVAL]):
            done = {a["role"] for a in store.approvals(inv.id)}
            out.append({"id": inv.id, "supplier_id": inv.supplier_id, "invoice_number": inv.invoice_number,
                        "amount_sgd": inv.amount_sgd, "po_number": inv.po_number,
                        "still_needs": [r for r in inv.approvals_required if r not in done]})
        return out

    @app.get("/queues/holds", dependencies=[Depends(staff_only)])
    def hold_queue():
        return [{"id": inv.id, "supplier_id": inv.supplier_id, "invoice_number": inv.invoice_number,
                 "amount_sgd": inv.amount_sgd, "reasons": (inv.decision or {}).get("reasons", []),
                 "details": (inv.decision or {}).get("details", [])}
                for inv in store.invoices([State.ON_HOLD])]

    def act(fn):
        try:
            return fn()
        except ActionRefused as e:
            raise HTTPException(403, str(e)) from None
        except InvalidTransition as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/invoices/{invoice_id}/approve", dependencies=[Depends(staff_only)])
    def approve(invoice_id: int, action: StaffAction):
        found(invoice_id)
        state = act(lambda: store.approve(invoice_id, action.staff_id, action.note))
        return {"id": invoice_id, "state": state}

    @app.post("/invoices/{invoice_id}/reject", dependencies=[Depends(staff_only)])
    def reject(invoice_id: int, action: StaffAction):
        found(invoice_id)
        act(lambda: store.reject(invoice_id, action.staff_id, action.note))
        return {"id": invoice_id, "state": State.REJECTED}

    @app.post("/invoices/{invoice_id}/release", dependencies=[Depends(staff_only)])
    def release(invoice_id: int, action: StaffAction):
        found(invoice_id)
        roles = act(lambda: workflow.release(store, invoice_id, action.staff_id, action.note))
        return {"id": invoice_id, "state": State.AWAITING_APPROVAL, "needs": roles}

    @app.post("/payment-runs", dependencies=[Depends(staff_only)])
    def payment_run(run: PaymentRun):
        batch = store.run_payments(run.run_date, run.horizon_days)
        return batch or {"status": "nothing to pay"}

    @app.get("/ledger/trial-balance", dependencies=[Depends(staff_only)])
    def trial_balance():
        rows = store.trial_balance()
        return {"accounts": rows, "balanced": abs(sum(r["balance"] for r in rows)) < 0.005}

    @app.get("/metrics", dependencies=[Depends(staff_only)])
    def metrics():
        return store.metrics()

    return app


app = create_app()
