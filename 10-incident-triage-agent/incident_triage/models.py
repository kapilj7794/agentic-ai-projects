"""Data shapes: alerts coming in, and the triage report the agent must hand back."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Category = Literal["deploy_regression", "config_change", "dependency_failure", "external_provider", "capacity",
                   "certificate_expiry", "data_issue", "unknown"]


class Alert(BaseModel):
    fingerprint: str = Field(min_length=1, max_length=100)
    service: str = Field(min_length=1, max_length=50)
    alertname: str = Field(min_length=1, max_length=100)
    summary: str = Field(default="", max_length=1000)
    starts_at: datetime


class AlertBatch(BaseModel):
    """What the alerting system posts to the webhook."""
    alerts: list[Alert] = Field(min_length=1, max_length=200)


class ProposedAction(BaseModel):
    action: Literal["disable_feature_flag", "scale_out", "rollback", "restart", "failover_provider"]
    target: str = Field(description="service name, or the flag name for disable_feature_flag")
    change_id: str | None = Field(default=None, description="for rollback: the id of the change to undo")
    replicas: int | None = Field(default=None, description="for scale_out: the new replica count")
    reason: str


class TriageReport(BaseModel):
    summary: str = Field(description="two or three sentences for the people paged")
    root_cause_service: str | None = Field(description="the service where the problem starts, or null if unknown")
    root_cause_category: Category
    evidence: list[str] = Field(description="ids of the metrics, log lines and changes that support the root cause")
    customer_impact: str
    actions: list[ProposedAction] = Field(description="remediation to propose; empty if none is safe or needed")
    confidence: Literal["high", "medium", "low"]


class TriageRun(BaseModel):
    report: TriageReport | None
    error: str | None = None
    model: str
    turns: int
    tool_calls: list[dict]
    seen_ids: list[str]
    input_tokens: int
    output_tokens: int
    latency_ms: int
