"""Monitoring procesů.

POST /api/monitor/ingest          → hlášení ze Sparku (interní token; `data/process_monitor.py`)
GET  /api/admin/monitor/overview  → stav procesů a dat podle kategorií menu (jen admin)
GET  /api/admin/monitor/events    → historie (jen admin)
"""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import User
from app.routers.admin import _verify_token
from app.routers.auth import require_admin
from app.services import monitor_service as svc

router = APIRouter(tags=["monitor"])


class EventIn(BaseModel):
    service: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    kind: Literal["run", "noop", "warn", "error", "start", "stop"]
    message: str = Field(min_length=1, max_length=300)
    at: datetime
    count: int = Field(default=1, ge=1, le=100_000)
    duration_s: float | None = Field(default=None, ge=0)


class ServiceIn(BaseModel):
    service: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    active: str = Field(max_length=20)
    sub: str | None = Field(default=None, max_length=20)
    result: str | None = Field(default=None, max_length=30)
    scheduled: bool = False
    busy: bool = False
    activity: str | None = Field(default=None, max_length=200)
    since: datetime | None = None
    next_run: datetime | None = None
    restarts: int | None = None
    mem_mb: float | None = None


class HostIn(BaseModel):
    load: float | None = None
    mem_used_pct: float | None = None
    disk_used_pct: float | None = None
    gpu_pct: float | None = None
    models: list[str] = Field(default_factory=list, max_length=10)


class ReportIn(BaseModel):
    host: HostIn = HostIn()
    services: list[ServiceIn] = Field(max_length=80)
    events: list[EventIn] = Field(default_factory=list, max_length=svc.MAX_EVENTS_PER_INGEST)


@router.post("/api/monitor/ingest", dependencies=[Depends(_verify_token)])
async def ingest(body: ReportIn, session: AsyncSession = Depends(get_session)):
    snapshot = body.model_dump(mode="json", include={"host", "services"})
    return await svc.ingest(session, snapshot, [e.model_dump() for e in body.events])


@router.get("/api/admin/monitor/overview")
async def overview(response: Response, _: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    response.headers["Cache-Control"] = "no-store"
    return await svc.overview(session)


@router.get("/api/admin/monitor/events")
async def events(response: Response, hours: int = Query(24, ge=1, le=72), service: str | None = None,
                 category: str | None = None, show: Literal["changes", "errors", "all"] = "changes",
                 _: User = Depends(require_admin), session: AsyncSession = Depends(get_session)):
    """changes = běhy se změnou + chyby (bez prázdných průchodů), errors = chyby a varování, all = vše."""
    response.headers["Cache-Control"] = "no-store"
    kinds = {"changes": {"run", "error", "start", "stop"}, "errors": {"error", "warn"}, "all": None}[show]
    return {"events": await svc.events(session, hours, service, category, kinds)}
