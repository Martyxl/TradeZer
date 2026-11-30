"""Monitoring procesů (Admin → Monitoring). Plní ho Spark (`data/process_monitor.py`).

- `process_snapshots`: jeden řádek = poslední stav všech služeb hostitele (JSON, přepisuje se).
- `process_events`: historie běhů; stejné záznamy po sobě se slučují do jednoho (`count`, `last_at`).
  Drží se jen `RETENTION_H` hodin (monitor_service).
"""
from datetime import datetime

from sqlalchemy import DateTime, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ProcessSnapshot(Base):
    __tablename__ = "process_snapshots"

    host: Mapped[str] = mapped_column(String(20), primary_key=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ProcessEvent(Base):
    __tablename__ = "process_events"
    __table_args__ = (Index("ix_process_events_service_last", "service", "last_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    service: Mapped[str] = mapped_column(String(40), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)      # run | noop | warn | error | start | stop
    message: Mapped[str] = mapped_column(String(300), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)   # první výskyt (UTC)
    last_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    duration_s: Mapped[float | None] = mapped_column(Float)
