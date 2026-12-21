"""Typed contracts shared between services and mirrored in web-tomato/lib/status.ts."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel


class ServiceName(StrEnum):
    GATEWAY = "gateway"
    CONTROL = "control"
    REFUND_AGENT = "refund-agent"
    TRACE_WORKER = "trace-worker"
    EVAL_WORKER = "eval-worker"


class CheckState(StrEnum):
    OK = "ok"
    FAILED = "failed"
    UNKNOWN = "unknown"


class OverallState(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"


class Check(BaseModel):
    name: str
    state: CheckState
    detail: str


class Liveness(BaseModel):
    service: ServiceName
    alive: bool = True


class Readiness(BaseModel):
    service: ServiceName
    ready: bool
    checks: list[Check]


class Heartbeat(BaseModel):
    service: ServiceName
    ready: bool
    sent_at: datetime


class ServiceStatus(BaseModel):
    name: ServiceName
    state: CheckState
    detail: str


class PlannedCapability(BaseModel):
    """A feature that does not exist yet. Reported so nobody mistakes it for healthy."""

    name: str
    phase: int


class SystemStatus(BaseModel):
    status: OverallState
    environment: str
    provider_mode: str
    checked_at: datetime
    dependencies: list[Check]
    services: list[ServiceStatus]
    not_implemented: list[PlannedCapability]
